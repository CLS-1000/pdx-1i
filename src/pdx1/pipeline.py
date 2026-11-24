"""
Pipeline orchestration -- the seven stages, end to end.

    01 Harvest      adapters pull raw payloads
    02 Parse        clean text, extract registry entities
    03 Score        four-gate filter + composite score
    04 Investigate  generate a hypothesis for surviving opportunities
    05 Verify       measure against the rolling baseline
    06 Analyze      assign outcome, priority and confidence tier
    07 Store        dual-write JSONL + SQLite, then assemble a brief if triggered

Each stage is independently fault-tolerant. A failing adapter is recorded and skipped;
the cycle continues and the write still happens.

Run it:

    python -m pdx1.pipeline
    python -m pdx1.pipeline --as-of 2026-05-28T12:00:00+00:00
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

from .anomaly import BaselineRegistry
from .config import ConfigError, Settings
from .gates import FourGateFilter, composite_score
from .graph import ALIASES, NODES
from .ledger import check_ledger, read_ledger
from .models import (
    AnomalyTier,
    Brief,
    ConfidenceTier,
    FeedCoverage,
    IntelligenceRecord,
    Investigation,
    Opportunity,
    Outcome,
    ParsedSignal,
    PipelineRunSummary,
    Priority,
    Signal,
    SourceType,
    content_hash,
    utcnow,
)
from .publication import IssueBuilder
from .resolver import EntityResolver
from .sources import (
    FetchResult,
    OlisAdapter,
    OrestarAdapter,
    PortlandPressAdapter,
    SeiAdapter,
    SourceAdapter,
    WaPdcAdapter,
)
from .sources.base import DEFAULT_HEADERS
from .sources.portland_press import FEEDS as PRESS_FEEDS
from .store import DualWriteStore
from .trigger import TriggerState
from .watch import WATCH_TARGETS, WatchAdapter

logger = logging.getLogger(__name__)

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "tests" / "fixtures"


def _log_stage(
    run_id: str,
    stage: str,
    elapsed_s: float,
    input_count: int,
    output_count: int,
    **details: int | str,
) -> None:
    """Emit an opt-in structured stage event without adding noise to compact runs."""
    detail_text = " ".join(f"{key}={value}" for key, value in sorted(details.items()))
    logger.debug(
        "pipeline stage complete stage=%s run_id=%s elapsed_s=%.3f "
        "input_count=%d output_count=%d%s",
        stage,
        run_id,
        elapsed_s,
        input_count,
        output_count,
        f" {detail_text}" if detail_text else "",
        extra={
            "run_id": run_id,
            "pipeline_stage": stage,
            "elapsed_s": elapsed_s,
            "input_count": input_count,
            "output_count": output_count,
            **details,
        },
    )


#: Filed public records establish a fact directly; press establishes that something was
#: reported. That distinction is what ConfidenceTier encodes.
_TIER_BY_SOURCE: dict[SourceType, ConfidenceTier] = {
    SourceType.ORESTAR: ConfidenceTier.HARD_RECORD,
    SourceType.OLIS: ConfidenceTier.HARD_RECORD,
    SourceType.SEI: ConfidenceTier.HARD_RECORD,
    SourceType.WA_PDC: ConfidenceTier.HARD_RECORD,
    SourceType.PORTLAND_PRESS: ConfidenceTier.REPORTED,
    SourceType.WATCH: ConfidenceTier.REPORTED,
}

_WS = re.compile(r"\s+")


@dataclass
class AdapterOutcome:
    """
    What one adapter did this cycle, as a first-class event.

    Carries `run_id` so a failure is traceable to the run that hit it, the same
    requirement every published record is held to. A dead feed is not a log line that
    scrolls away -- it is the reason a brief is missing a section, and the two have to
    be connectable after the fact.
    """

    run_id: str
    source: str
    ok: bool
    items: int
    #: True when the adapter answered without error and returned nothing.
    empty: bool = False
    #: True when the last-good cache answered after a failed live fetch.
    from_cache: bool = False
    http_status: int | None = None
    elapsed_s: float = 0.0
    attempts: int = 0
    errors: list[str] = field(default_factory=list)

    def describe(self) -> str:
        """One line, measured. Suitable for a run log or the health check."""
        status = "ok" if self.ok else "FAIL"
        if self.ok and self.empty:
            status = "EMPTY"
        bits = [
            f"{self.source} {status}",
            f"items={self.items}",
            f"http={self.http_status if self.http_status is not None else '-'}",
            f"attempts={self.attempts}",
            f"elapsed={self.elapsed_s:.3f}s",
        ]
        if self.from_cache:
            bits.append("served=last-good-cache")
        if self.errors:
            bits.append(f"error={self.errors[0]}")
        return " ".join(bits)


@dataclass
class CycleResult:
    """What one cycle did. Returned by `run_cycle` and summarised on the CLI."""

    run_id: str
    harvested: int = 0
    parsed: int = 0
    opportunities: int = 0
    records: list[IntelligenceRecord] = field(default_factory=list)
    written: int = 0
    brief: Brief | None = None
    dropped: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    #: Audit notes from the observation-only checks. Not failures -- these sections
    #: published. Kept apart from `errors` so a run log does not read as if something
    #: went wrong when nothing did.
    observations: list[str] = field(default_factory=list)
    #: Per-adapter outcomes, one per adapter attempted, in harvest order.
    adapters: list[AdapterOutcome] = field(default_factory=list)
    #: What the harvest reached. Also stored on the brief.
    coverage: FeedCoverage | None = None
    #: Why the trigger fired, or an empty tuple when it did not.
    trigger_reasons: tuple[str, ...] = ()
    #: Why no brief published this cycle; None when one did.
    no_brief_reason: str | None = None
    #: Stored records loaded into the rolling baselines before scoring.
    baseline_seeded: int = 0

    @property
    def stored(self) -> int:
        return self.written


def default_adapters(
    settings: Settings,
    fixture_dir: Path | None = None,
    store: DualWriteStore | None = None,
    bootstrap: bool = False,
) -> list[SourceAdapter]:
    """
    The PDX-1i feeds.

    Fixture mode (default, `settings.live_fetch=False`): adapters read checked-in
    payloads so a cycle is reproducible and CI needs no network.

    Live mode (`PDX1_LIVE=true`): adapters fetch from their registered `feed_url` and
    the watch targets are included. Requires the `live` extra.
    """
    fx = fixture_dir or FIXTURE_DIR
    t = settings.timeouts

    if settings.live_fetch:
        # No fixture paths — adapters fetch from their registered feed_url, writing a
        # last-good cache so the next outage degrades to stale data rather than none.
        cache = settings.cache_dir
        u = settings.urls
        # Every live adapter gets the same bounded retry budget. Passed explicitly
        # rather than left to the adapter default so PDX1_RETRY_* reaches all of them.
        r = {
            "max_attempts": settings.retry.max_attempts,
            "retry_backoff_s": settings.retry.backoff_s,
            "retry_budget_s": settings.retry.budget_s,
        }
        # OLIS needs the store at construction time: it records which procedural
        # transitions it has already emitted, and without that it would re-emit a
        # whole session every cycle. run_cycle builds its own instance over the same
        # two files, which is safe -- DualWriteStore opens a connection per call.
        olis_store = store or DualWriteStore(
            settings.store_path, settings.db_path, settings.briefs_path
        )
        adapters: list[SourceAdapter] = [
            OrestarAdapter(timeout=t.orestar, live=True, cache_dir=cache, feed_url=u.orestar, **r),
            OlisAdapter(
                timeout=t.olis,
                live=True,
                cache_dir=cache,
                feed_url=u.olis,
                sessions=settings.olis_sessions,
                session_lookback_days=settings.olis_session_lookback_days,
                store=olis_store,
                bootstrap=bootstrap,
                **r,
            ),
            SeiAdapter(timeout=t.sei, live=True, cache_dir=cache, feed_url=u.sei, **r),
            WaPdcAdapter(timeout=t.wa_pdc, live=True, cache_dir=cache, feed_url=u.wa_pdc, **r),
            PortlandPressAdapter(
                timeout=30, live=True, cache_dir=cache, feed_url=u.portland_press, **r
            ),
        ]
        for target in WATCH_TARGETS:
            adapters.append(
                WatchAdapter(target, timeout=t.pdx911, live=True, cache_dir=cache, **r)
            )
        return adapters

    return [
        OrestarAdapter(fixture_path=fx / "orestar.json", timeout=t.orestar),
        OlisAdapter(fixture_path=fx / "olis.json", timeout=t.olis),
        SeiAdapter(fixture_path=fx / "sei.json", timeout=t.sei),
        WaPdcAdapter(fixture_path=fx / "wa_pdc.json", timeout=t.wa_pdc),
        PortlandPressAdapter(fixture_path=fx / "portland_press.xml", timeout=30),
    ]


def make_run_id(now: datetime) -> str:
    return f"pdx1_{now:%Y_%m%d_%H%M%S}"


def _outcome(run_id: str, result: FetchResult) -> AdapterOutcome:
    """Bind one adapter's fetch to the run that made it."""
    return AdapterOutcome(
        run_id=run_id,
        source=result.source,
        ok=result.ok,
        items=len(result),
        empty=result.empty,
        from_cache=result.from_cache,
        http_status=result.http_status,
        elapsed_s=result.elapsed_s,
        attempts=result.attempts,
        errors=list(result.errors),
    )


def _coverage(outcomes: list[AdapterOutcome]) -> FeedCoverage:
    """
    Summarise what the harvest reached.

    An adapter counts as having returned only if it produced at least one signal. A
    feed that answered with nothing contributed nothing to the brief, and counting it
    as covered would let a brief built from one live feed and four empty ones describe
    itself as complete.
    """
    return FeedCoverage(
        attempted=len(outcomes),
        returned=sum(1 for o in outcomes if o.ok and o.items),
        failed=[o.source for o in outcomes if not o.ok],
        empty=[o.source for o in outcomes if o.ok and o.empty],
        stale=[o.source for o in outcomes if o.from_cache],
    )


# ── Stage 01: Harvest ────────────────────────────────────────────────────────


def harvest(adapter: object) -> FetchResult:
    """
    Pull signals from one adapter, never raising.

    Accepts both adapter shapes: a `SourceAdapter` subclass, whose `safe_fetch` already
    converts failures into errors on the result, and any duck-typed object exposing
    `fetch() -> Sequence[Signal]`. The second form keeps lightweight adapters -- tests,
    one-off scripts -- usable without subclassing.
    """
    if isinstance(adapter, SourceAdapter):
        return adapter.safe_fetch()

    name = getattr(adapter, "name", type(adapter).__name__)
    try:
        return FetchResult(source=name, signals=list(adapter.fetch()))
    except Exception as exc:  # noqa: BLE001 - no adapter may halt a cycle
        logger.warning("adapter %s failed: %s", name, exc)
        return FetchResult(source=name, errors=[f"{type(exc).__name__}: {exc}"])


# ── Stage 02: Parse ──────────────────────────────────────────────────────────


def parse_signal(signal: Signal, resolver: EntityResolver) -> ParsedSignal:
    """Normalize whitespace and pull registry entities out of the text."""
    clean = _WS.sub(" ", signal.text).strip()
    keywords = [r.node_id for r in resolver.extract(clean)]
    return ParsedSignal(signal=signal, clean_text=clean, keywords=keywords)


# ── Stage 04: Investigate ────────────────────────────────────────────────────


def generate_investigation(opportunity: Opportunity) -> Investigation:
    """
    Build a follow-up for an opportunity.

    The hypothesis is phrased as a question about structure and timing. It is never an
    assertion, because at this stage the engine has one record and no corroboration.
    """
    entities = opportunity.parsed.keywords
    subject = ", ".join(entities) if entities else "no registry entity resolved"

    return Investigation(
        opportunity=opportunity,
        hypothesis=(
            f"Does the {opportunity.signal.source} record intersect with other "
            f"records touching {subject} within the same window?"
        ),
        queries=[
            f"records citing {e} within 90 days" for e in entities[:3]
        ]
        or ["records from the same source within 90 days"],
        analyst_leads=[
            f"Compare against prior {opportunity.signal.source} filings for the same body",
        ],
    )


# ── Stage 06: Analyze ────────────────────────────────────────────────────────


def classify_outcome(score: float, tier: AnomalyTier, entity_count: int) -> Outcome:
    """
    Assign a disposition.

    A TIER_1 baseline deviation escalates on its own. Otherwise the composite score
    decides, with a resolved entity nudging a record up from ARCHIVE -- a record tied to
    a tracked body is worth keeping in view even when it scores low.
    """
    if tier is AnomalyTier.TIER_1:
        return Outcome.ESCALATE
    if score >= 0.75:
        return Outcome.CORROBORATED if entity_count >= 2 else Outcome.INVESTIGATE
    if score >= 0.55:
        return Outcome.INVESTIGATE
    if score >= 0.35 or entity_count:
        return Outcome.MONITOR
    return Outcome.ARCHIVE


def assign_priority(outcome: Outcome) -> Priority:
    if outcome in (Outcome.ESCALATE, Outcome.CORROBORATED):
        return Priority.ELEVATED
    if outcome is Outcome.INVESTIGATE:
        return Priority.STANDARD
    return Priority.MONITOR


def summarize(parsed: ParsedSignal, limit: int = 240) -> str:
    """First sentence or so of the cleaned text, as the record's pattern line."""
    text = parsed.clean_text
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return f"{cut}..."


# ── The cycle ────────────────────────────────────────────────────────────────


def _anchor(settings: Settings, signals: list[Signal]) -> datetime:
    """
    Pick the instant the velocity gate measures against.

    Fixture mode anchors to the newest harvested signal. That exists because the
    checked-in payloads carry fixed dates: against wall-clock time every fixture would
    age out of the velocity window and a replay would publish nothing.

    **Live mode uses the real clock**, which is what the fixture rationale implies and
    what the README has always said live runs should do. Anchoring a live run to its
    own newest signal lets one bad timestamp decide the window for everything else,
    and that is not hypothetical: a single WA PDC record dated nine days in the future
    pulled the anchor forward and the velocity gate dropped 51,028 of 51,029 harvested
    signals. The cycle still "succeeded" -- it wrote a record and published a brief of
    one section -- which is the failure mode worth fearing, because nothing in the run
    log says the morning's brief is empty for a reason that has nothing to do with the
    news.

    An explicit `now` (from `--as-of`) still wins over both.
    """
    if settings.live_fetch:
        return datetime.now(timezone.utc)
    # An undated signal's published_at is fetch time; it must not set the anchor.
    return max(
        (s.published_at for s in signals if not s.date_missing),
        default=datetime.now(timezone.utc),
    )


def _run_cycle(
    settings: Settings | None = None,
    adapters: list[SourceAdapter] | None = None,
    now: datetime | None = None,
    store: DualWriteStore | None = None,
    trigger: TriggerState | None = None,
) -> CycleResult:
    """
    Run one full intelligence cycle.

    `now` anchors the velocity gate. It defaults to the newest harvested signal rather
    than wall-clock time, because the adapters replay fixed fixtures: anchoring a replay
    to real time would drop every record on velocity as the fixtures age. Live adapters
    should pass the real clock.
    """
    settings = settings or Settings.from_env()
    adapters = adapters if adapters is not None else default_adapters(settings)
    store = store or DualWriteStore(
        settings.store_path, settings.db_path, settings.briefs_path
    )

    resolver = EntityResolver(NODES, ALIASES)
    baselines = BaselineRegistry(settings.baseline_window_days)
    # A trigger handed in by the caller carries its own state. One built here starts
    # from the store, so the floor cadence and accumulated weight survive the process
    # -- the scheduler builds a fresh one every morning.
    seed_trigger_from_store = trigger is None
    trigger = trigger or TriggerState(
        weight_threshold=settings.trigger_weight_threshold,
        floor_days=settings.trigger_floor_days,
        publish_tier=settings.publish_anomaly_tier,
    )

    # The first thing in the journal for any run: which world this cycle is describing.
    # Reading a morning's log and being unable to tell whether it fetched anything is
    # the failure mode the explicit PDX1_LIVE switch exists to close.
    logger.info(
        "cycle starting — live=%s environment=%s adapters=%d",
        settings.live_fetch,
        settings.environment,
        len(adapters),
    )

    # ── 01 Harvest ──
    # Each adapter is isolated: `safe_fetch` has already turned any failure into an
    # error on its result, so nothing here can abort the cycle. What this loop adds is
    # that a failure is *recorded* rather than merely survived.
    stage_started = perf_counter()
    signals: list[Signal] = []
    errors: list[str] = []
    fetched: list[FetchResult] = []
    for adapter in adapters:
        fetch_result = harvest(adapter)
        fetched.append(fetch_result)
        signals.extend(fetch_result.signals)
        errors.extend(f"{fetch_result.source}: {e}" for e in fetch_result.errors)

    if now is None:
        now = _anchor(settings, signals)

    run_id = make_run_id(now)
    baseline_seeded = seed_state(
        store, baselines, trigger if seed_trigger_from_store else None,
        settings.baseline_window_days, now,
    )
    outcomes = [_outcome(run_id, f) for f in fetched]
    for outcome in outcomes:
        # Logged at warning when the feed did not deliver, so a partial cycle is
        # visible in the journal without reading the brief.
        level = logging.INFO if (outcome.ok and not outcome.empty) else logging.WARNING
        logger.log(level, "harvest %s", outcome.describe())
    _log_stage(
        run_id,
        "harvest",
        perf_counter() - stage_started,
        len(adapters),
        len(signals),
        failed_adapters=sum(not outcome.ok for outcome in outcomes),
    )

    result = CycleResult(
        run_id=run_id,
        harvested=len(signals),
        errors=errors,
        adapters=outcomes,
        coverage=_coverage(outcomes),
        baseline_seeded=baseline_seeded,
    )

    # ── 02 Parse ──
    stage_started = perf_counter()
    parsed_signals = [parse_signal(s, resolver) for s in signals]
    result.parsed = len(parsed_signals)
    _log_stage(
        run_id, "parse", perf_counter() - stage_started, len(signals), result.parsed
    )

    # ── 03 Score ──
    stage_started = perf_counter()
    gate_filter = FourGateFilter(settings.gates, seen_hashes=store.known_signal_hashes())
    opportunities: list[Opportunity] = []
    dropped: dict[str, int] = {}

    for parsed in parsed_signals:
        gates = gate_filter.evaluate(parsed, now)
        gate_filter.register(parsed)
        if not gates.passed:
            for gate in gates.failed_gates:
                dropped[gate] = dropped.get(gate, 0) + 1
            continue
        opportunities.append(
            Opportunity(
                parsed=parsed,
                gates=gates,
                score=composite_score(parsed, gates, settings.gates, now),
            )
        )

    result.opportunities = len(opportunities)
    result.dropped = dropped
    _log_stage(
        run_id,
        "score",
        perf_counter() - stage_started,
        len(parsed_signals),
        result.opportunities,
        dropped_count=sum(dropped.values()),
    )

    # ── 04 Investigate / 05 Verify / 06 Analyze ──
    stage_started = perf_counter()
    records: list[IntelligenceRecord] = []
    for opportunity in opportunities:
        generate_investigation(opportunity)

        # Verify: measure the opportunity's score against its source's baseline.
        reading = baselines.observe(
            opportunity.signal.source, opportunity.score, opportunity.signal.published_at
        )

        entity_ids = opportunity.parsed.keywords
        outcome = classify_outcome(opportunity.score, reading.tier, len(entity_ids))
        pattern = summarize(opportunity.parsed)

        record = IntelligenceRecord(
            record_id=f"rec_{content_hash(run_id, opportunity.signal.signal_id)}",
            run_id=run_id,
            source=opportunity.signal.source,
            source_type=opportunity.signal.source_type,
            pattern=pattern,
            outcome=outcome,
            priority=assign_priority(outcome),
            confidence=opportunity.score,
            tier=_TIER_BY_SOURCE.get(
                opportunity.signal.source_type, ConfidenceTier.INFERRED
            ),
            gates=opportunity.gates,
            anomaly=reading if reading.tier is not AnomalyTier.NONE else None,
            entity_ids=entity_ids,
            signal_id=opportunity.signal.signal_id,
            dedup_hash=opportunity.signal.dedup_hash,
            url=opportunity.signal.url,
            published_at=opportunity.signal.published_at,
            date_missing=opportunity.signal.date_missing,
            origin=opportunity.signal.origin,
            evidence_url=opportunity.signal.evidence_url,
        )
        records.append(record)

        trigger.add_weight(opportunity.score)
        trigger.note_anomaly(reading.tier, record.record_id)

    result.records = records
    _log_stage(
        run_id,
        "analyze",
        perf_counter() - stage_started,
        len(opportunities),
        len(records),
    )

    # ── 07 Store ──
    stage_started = perf_counter()
    result.written = store.write(records)
    _log_stage(
        run_id, "store", perf_counter() - stage_started, len(records), result.written
    )

    _decide(result, records, run_id, now, settings, store, trigger, errors)
    return result


def _decide(
    result: CycleResult,
    records: list[IntelligenceRecord],
    run_id: str,
    now: datetime,
    settings: Settings,
    store: DualWriteStore,
    trigger: TriggerState,
    errors: list[str],
) -> None:
    """Evaluate the trigger, publish if it fires, and record why when nothing did."""
    stage_started = perf_counter()
    decision = trigger.evaluate(now)
    result.trigger_reasons = decision.reasons
    if not records:
        result.no_brief_reason = "no records cleared the gates"
    elif not decision.should_publish:
        result.no_brief_reason = (
            f"trigger not met: weight {decision.accumulated_weight:.2f} < "
            f"{trigger.weight_threshold:.2f}, no {trigger.publish_tier.value} anomaly, "
            f"floor of {trigger.floor_days}d not reached"
        )
    else:
        _publish(result, records, run_id, now, settings, store, trigger, errors)
        if result.brief is None:
            result.no_brief_reason = "every section was withheld by the attribution gate"
    _log_stage(
        run_id,
        "publish",
        perf_counter() - stage_started,
        len(records),
        len(result.brief.sections) if result.brief else 0,
        published=int(result.brief is not None),
    )


def seed_state(
    store: DualWriteStore,
    baselines: BaselineRegistry,
    trigger: TriggerState | None,
    window_days: int,
    now: datetime,
) -> int:
    """
    Load what earlier cycles stored into this cycle's baselines and trigger.

    Baselines get every stored record whose `published_at` falls inside the window,
    keyed and valued exactly as `run_cycle` observes them (source, composite score), so
    a sigma reading measures against the stated 90 days rather than against whatever
    else arrived in the same run. The trigger, when given, gets the last publication
    time and the weight accrued by records created since then.

    One pass over ground truth. Returns how many records seeded the baselines.
    """
    latest = store.latest_brief() if trigger is not None else None
    if trigger is not None and latest is not None:
        trigger.last_published_at = latest.produced_at

    cutoff = now - timedelta(days=window_days)
    seeded = 0
    for record in store.iter_jsonl():
        if not record.date_missing and cutoff <= record.published_at <= now:
            baselines.baseline(record.source).add(record.confidence, record.published_at)
            seeded += 1
        if latest is not None and record.created_at > latest.produced_at:
            trigger.add_weight(record.confidence)
    return seeded


def run_cycle(
    settings: Settings | None = None,
    adapters: list[SourceAdapter] | None = None,
    now: datetime | None = None,
    store: DualWriteStore | None = None,
    trigger: TriggerState | None = None,
) -> CycleResult:
    """
    Run one full intelligence cycle and write its line to the run ledger.

    `now` anchors the velocity gate. With live fetching it defaults to the real clock;
    with fixture replay, to the newest harvested signal, because anchoring a replay to
    real time would drop every record on velocity as the fixtures age. An explicit
    `now` wins over both.

    The ledger line is written in every case -- a published brief, a quiet day, and a
    cycle that raised -- because those three otherwise leave the same trace.
    """
    settings = settings or Settings.from_env()
    store = store or DualWriteStore(
        settings.store_path, settings.db_path, settings.briefs_path
    )
    started = utcnow()
    try:
        result = _run_cycle(settings, adapters, now, store, trigger)
    except Exception as exc:
        _write_ledger(store, run_ledger_failure(settings, started, exc))
        raise
    _write_ledger(store, run_ledger_line(result, settings, started))
    return result


def _write_ledger(store: DualWriteStore, line: dict) -> None:
    # Never let the ledger take down a cycle that otherwise worked: a failed write is
    # logged loudly, and the next morning's missing line is what the alert catches.
    try:
        store.write_run(line)
    except Exception:  # noqa: BLE001
        logger.exception("run ledger write failed for %s", line.get("run_id"))


def run_ledger_line(result: CycleResult, settings: Settings, started: datetime) -> dict:
    """The ledger line for a cycle that completed."""
    failed = [a.source for a in result.adapters if not a.ok]
    answered = [a for a in result.adapters if a.ok]
    if not answered:
        status = "fail"
    elif failed:
        status = "partial"
    else:
        status = "ok"
    return {
        "run_id": result.run_id,
        "started_at": started.isoformat(),
        "finished_at": utcnow().isoformat(),
        "live": settings.live_fetch,
        "environment": settings.environment,
        "status": status,
        "adapters": [
            {
                "source": a.source,
                "ok": a.ok,
                "items": a.items,
                "from_cache": a.from_cache,
                **({"error": a.errors[0]} if a.errors else {}),
            }
            for a in result.adapters
        ],
        "failed_adapters": failed,
        "harvested": result.harvested,
        "parsed": result.parsed,
        "opportunities": result.opportunities,
        "dropped": dict(sorted(result.dropped.items())),
        "written": result.written,
        "baseline_seeded": result.baseline_seeded,
        "trigger_reasons": list(result.trigger_reasons),
        "brief_id": result.brief.brief_id if result.brief else None,
        "brief_sections": len(result.brief.sections) if result.brief else 0,
        "no_brief_reason": result.no_brief_reason,
        "errors": len(result.errors),
    }


def run_ledger_failure(settings: Settings, started: datetime, exc: BaseException) -> dict:
    """The ledger line for a cycle that raised before it could return."""
    return {
        "run_id": make_run_id(started),
        "started_at": started.isoformat(),
        "finished_at": utcnow().isoformat(),
        "live": settings.live_fetch,
        "environment": settings.environment,
        "status": "fail",
        "brief_id": None,
        "brief_sections": 0,
        "no_brief_reason": f"cycle raised {type(exc).__name__}: {exc}",
    }


def _publish(
    result: CycleResult,
    records: list[IntelligenceRecord],
    run_id: str,
    now: datetime,
    settings: Settings,
    store: DualWriteStore,
    trigger: TriggerState,
    errors: list[str],
) -> None:
    """
    Assemble and persist the brief, and record what the run has to say about it.

    Split out of `run_cycle` to keep that function under the complexity ceiling CI
    enforces; it is one stage of the cycle and reads as one.
    """
    builder = IssueBuilder(
        run_id=run_id, tone_gate=settings.tone_gate, coverage=result.coverage
    )
    result.brief = builder.build(records, date=now.date().isoformat())

    if result.brief is not None:
        # Persist before marking published. A brief that was assembled but not stored
        # would be unrecoverable -- the novelty gate drops these signals on the next
        # cycle, so nothing would regenerate it.
        store.write_brief(result.brief)
        trigger.mark_published(now)

    # Withheld sections are failures; observed ones are not. Keeping them in separate
    # channels is what stops a healthy run reading like a broken one.
    for rejection in builder.rejected:
        errors.append(f"section {rejection.title!r} dropped: {rejection.reason}")
    for note in builder.observed:
        result.observations.append(
            f"section {note.title!r} observation: {note.describe()}"
        )


# ── Object-oriented facade ───────────────────────────────────────────────────


class Pipeline:
    """
    Adapter-holding facade over `run_cycle`.

    `collect` stops after harvest, for callers that only want raw signals. `run` drives
    a full cycle and reports a coarse summary; use `run_cycle` directly when you need
    the records, the gate drops, or the assembled brief.
    """

    def __init__(
        self,
        adapters: list[SourceAdapter] | None = None,
        settings: Settings | None = None,
    ) -> None:
        self.adapters: list[SourceAdapter] = list(adapters or [])
        self.settings = settings or Settings.from_env()

    def add_adapter(self, adapter: SourceAdapter) -> None:
        self.adapters.append(adapter)

    def collect(self) -> list[Signal]:
        """Harvest every adapter. A failing adapter is skipped, not raised."""
        signals: list[Signal] = []
        for adapter in self.adapters:
            signals.extend(harvest(adapter).signals)
        return signals

    def run(self, store: DualWriteStore | None = None) -> PipelineRunSummary:
        """Run a full cycle and summarise it."""
        started_at = utcnow()
        result = run_cycle(
            settings=self.settings, adapters=self.adapters, store=store
        )
        return PipelineRunSummary(
            started_at=started_at,
            finished_at=utcnow(),
            sources_processed=len(self.adapters),
            signals_collected=result.harvested,
        )


# ── CLI ──────────────────────────────────────────────────────────────────────


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m pdx1.pipeline",
        description="Run one PDX-1i intelligence cycle.",
    )
    parser.add_argument(
        "--as-of",
        dest="as_of",
        default=None,
        help=(
            "ISO timestamp anchoring the velocity gate. Defaults to the newest "
            "harvested signal, which is what makes a fixture replay deterministic."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Include per-stage timing and record-count diagnostics in the logs.",
    )
    parser.add_argument(
        "--fixtures",
        dest="fixtures",
        default=None,
        help="Directory of source fixtures (default: tests/fixtures).",
    )
    parser.add_argument(
        "--bootstrap",
        dest="bootstrap",
        action="store_true",
        help=(
            "Replay the OLIS action history, record every procedural transition as "
            "already emitted, and emit no Signals. The first run against a new "
            "session must be a bootstrap run: 2025R1 alone holds 3,466 measures, and "
            "a first cycle against an empty table would push thousands of Signals "
            "through the gates at once. Requires PDX1_LIVE=true."
        ),
    )
    parser.add_argument(
        "--init-store",
        action="store_true",
        help=(
            "Create the JSONL and SQLite store at the configured paths and exit. "
            "The schema is otherwise created implicitly the first time a store is "
            "opened, which is fine in practice and unhelpful on a clean host -- "
            "there is no command to point a deploy document at. This is that command."
        ),
    )
    parser.add_argument(
        "--check-endpoints",
        dest="check_endpoints",
        action="store_true",
        help=(
            "Probe every registered feed URL and report its HTTP status, then exit. "
            "Harvests nothing and writes nothing. Use this to find which endpoints "
            "have moved before correcting them via the PDX1_*_URL settings."
        ),
    )
    parser.add_argument(
        "--check-ledger",
        dest="check_ledger",
        action="store_true",
        help=(
            "Dead-man check: read the run ledger and exit 1 if the newest line is "
            "missing, older than PDX1_LEDGER_MAX_AGE_HOURS, failed, dated in the "
            "future, or a fixture replay. Harvests nothing and writes nothing. Run it "
            "from a schedule other than the cycle's own -- a cycle that never started "
            "cannot report itself."
        ),
    )
    return parser.parse_args(argv)


class _ProbeOnlyStore:
    """Stand-in store for `--check-endpoints`.

    The probe only reads each adapter's `feed_url`, but `default_adapters` builds a
    real `DualWriteStore` for OLIS when given none, and constructing one creates
    directories, runs the SQLite migrations and backfills the OLIS-emitted JSONL --
    writes to the live store from a command documented as read-only. Passing this
    instead keeps the store closed; any attempt to use it is a bug and fails loudly.
    """

    def __getattr__(self, name: str) -> object:
        raise RuntimeError(f"--check-endpoints is read-only; store.{name} was used")


def _endpoint_targets(settings: Settings) -> list[tuple[str, str]]:
    """Every registered (name, url) pair, with Portland Press expanded per outlet."""
    live = replace(settings, live_fetch=True)
    targets: list[tuple[str, str]] = []
    for adapter in default_adapters(live, store=_ProbeOnlyStore()):
        # Portland Press polls a map of feeds rather than its single registered URL,
        # so it is enumerated below instead -- listing both would report one outlet
        # twice and imply the others are not polled.
        if isinstance(adapter, PortlandPressAdapter):
            continue
        url = getattr(adapter, "feed_url", "")
        if url:
            targets.append((adapter.name, url))
    for outlet, url in PRESS_FEEDS.items():
        targets.append((f"PORTLAND_PRESS/{outlet}", url))
    return targets


def _probe(httpx, url: str) -> tuple[str, bool, str]:
    """One-byte GET of `url`; returns (status text, ok, failure kind)."""
    try:
        # Range keeps the probe to one byte. Probe only -- ingest never sends it,
        # so a 206 here is expected and not a truncated harvest.
        # A windowed URL (ORESTAR) is probed over today only. Sent literally, the
        # placeholders make an unbounded search that times out.
        today = datetime.now(timezone.utc).strftime("%m/%d/%Y")
        probe_url = url.replace("{start}", today).replace("{end}", today)
        response = httpx.get(
            probe_url,
            timeout=15,
            follow_redirects=True,
            headers={**DEFAULT_HEADERS, "Range": "bytes=0-0"},
        )
        if response.status_code == 416:
            # 416 rejects the one-byte Range request, not the resource: the endpoint
            # is alive, it just will not serve partial content. Judge it on a plain
            # GET instead -- the Range header is the probe's own optimisation, and a
            # FAIL here would send someone off to "fix" a working URL.
            response = httpx.get(
                probe_url,
                timeout=15,
                follow_redirects=True,
                headers=DEFAULT_HEADERS,
            )
    except Exception as exc:  # noqa: BLE001 - report every failure mode alike
        return type(exc).__name__, False, "network"
    code = response.status_code
    ok = code < 400
    return str(code), ok, "" if ok else _probe_failure_kind(code)


def check_endpoints(settings: Settings) -> int:
    """
    Probe every registered endpoint and print what it answers.

    Feed URLs rot, and the failure is quiet: an adapter that 404s is recorded as an
    error and the cycle carries on, which is right for a cron job and unhelpful when
    you are trying to find out what still works. This does one HEAD-ish GET per
    endpoint and prints the result.

    Returns non-zero when anything is unreachable, so it is usable as a check.
    """
    try:
        import httpx
    except ImportError:  # pragma: no cover - depends on the live extra
        print("--check-endpoints needs the live extra: pip install 'pdx-1i[live]'")
        return 2

    targets = _endpoint_targets(settings)

    failures = 0
    kinds: dict[str, int] = {}
    width = max(len(name) for name, _ in targets)
    for name, url in targets:
        status, ok, kind = _probe(httpx, url)
        if not ok:
            failures += 1
            kinds[kind] = kinds.get(kind, 0) + 1
        print(
            f"  {'ok  ' if ok else 'FAIL'} {name:<{width}}  {status:<20} "
            f"{(kind or ''):<8} {url}"
        )

    print(f"\n{len(targets) - failures}/{len(targets)} endpoints answered.")
    if failures:
        print("  " + ", ".join(f"{k}: {v}" for k, v in sorted(kinds.items())))
        if kinds.get("moved"):
            print("moved   -> override with the matching PDX1_*_URL setting.")
        if kinds.get("blocked"):
            print("blocked -> the server refused the request; check headers or bot walls.")
        if kinds.get("network"):
            print("network -> no connection made; check DNS/proxy/firewall on this host.")
    return 1 if failures else 0


def _probe_failure_kind(code: int) -> str:
    """Name the fix a failed status points at: moved, blocked, or server-side."""
    if code in (404, 410):
        return "moved"
    if code in (401, 403, 429):
        return "blocked"
    if code >= 500:
        return "server"
    return "other"


def bootstrap_olis(settings: Settings) -> int:
    """
    Populate `olis_emitted` without emitting anything.

    Replays every resolved session's action history, records the transitions it
    computes, and returns. The next ordinary cycle then emits only what appears after
    this point, which is the difference between a first run that publishes three
    thousand Signals and one that publishes the day's actual movement.
    """
    if not settings.live_fetch:
        print("--bootstrap needs live mode: set PDX1_LIVE=true")
        return 2

    store = DualWriteStore(settings.store_path, settings.db_path, settings.briefs_path)
    adapter = OlisAdapter(
        timeout=settings.timeouts.olis,
        live=True,
        cache_dir=settings.cache_dir,
        feed_url=settings.urls.olis,
        sessions=settings.olis_sessions,
        session_lookback_days=settings.olis_session_lookback_days,
        store=store,
        bootstrap=True,
    )

    result = adapter.safe_fetch()
    for session in adapter._resolved_sessions:
        print(f"  {session:8} {store.olis_emitted_count(session):6} transition(s) on record")
    # The Measures pass still runs and still builds its per-measure Signals; nothing is
    # written here, so none of them are published either. What matters is that no
    # *transition* Signal was produced -- that is what the recorded rows suppress.
    transitions = [s for s in result.signals if s.meta]
    print(f"  transition signals {len(transitions)} (bootstrap emits none by design)")
    print(f"  measure signals    {len(result.signals) - len(transitions)} (not written)")
    if adapter.last_halts:
        print(f"  halted measures {len(adapter.last_halts)}")
        for mid, why in adapter.last_halts[:10]:
            print(f"    {mid}: {why}")
    for err in result.errors:
        print(f"  [warn] {err}")
    return 1 if result.errors else 0


def init_store(settings: Settings) -> int:
    """
    Create the store at the configured paths and report where they landed.

    `DualWriteStore` creates directories and runs the schema on construction, so
    opening one is the whole operation -- the schema was always created implicitly on
    first use. That works and gives a deploy document nothing to point at, which is
    why this exists as a named command.

    Printing the resolved paths matters as much as creating them: on the VM they must
    land on the persistent SSD rather than the boot disk, and this is how that gets
    confirmed before the first 06:00 run instead of after a reboot loses the store.

    Split out of `main` to keep it under the complexity ceiling CI enforces, the same
    reason `_publish` is not inline in `run_cycle`.
    """
    store = DualWriteStore(settings.store_path, settings.db_path, settings.briefs_path)
    print("store initialised")
    print(f"  jsonl   {store.jsonl_path}")
    print(f"  sqlite  {store.db_path}")
    print(f"  briefs  {store.briefs_path}")
    return 0


def check_ledger_health(settings: Settings, now: datetime | None = None) -> int:
    """
    Print the dead-man verdict as JSON and return 0 when healthy, 1 on any alert.

    Reads the ledger file directly rather than opening a `DualWriteStore`: the check
    must not create a store, so a host where the store path is wrong -- or missing --
    reports ``missing`` instead of quietly initialising an empty one.
    """
    runs_path = settings.store_path.with_name(f"{settings.store_path.stem}_runs.jsonl")
    health = check_ledger(
        read_ledger(runs_path),
        now or utcnow(),
        max_age_hours=settings.ledger_max_age_hours,
    )
    report = health.to_dict()
    report["ledger"] = str(runs_path)
    print(json.dumps(report, indent=2))
    if not health.ok:
        print(f"pdx1: ledger check failed -- {', '.join(health.alerts)}", file=sys.stderr)
    return 0 if health.ok else 1


def _report(result: CycleResult, settings: Settings) -> None:
    """
    Print one cycle's summary.

    Split out of `main` for the complexity ceiling CI enforces -- `main` sat exactly
    at the limit, so adding the `--init-store` branch required giving some of it back.
    This block is pure output and reads as one thing.
    """
    print(f"run {result.run_id}")
    print(f"  harvested     {result.harvested}")
    print(f"  parsed        {result.parsed}")
    print(f"  opportunities {result.opportunities}")
    if result.dropped:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(result.dropped.items()))
        print(f"  dropped by    {detail}")
    print(f"  written       {result.written}")
    print(f"  store         {settings.store_path} + {settings.db_path}")

    if result.brief:
        print(f"  brief         {result.brief.brief_id} ({len(result.brief.sections)} sections)")
        print(f"                {result.brief.headline}")
    else:
        print("  brief         not triggered")


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        # Refusing is the feature. Print the reason rather than a traceback, and exit
        # non-zero so a scheduler or systemd unit registers it as a failed run instead
        # of a quiet one.
        print(f"pdx1: refusing to run -- {exc}", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else getattr(logging, settings.log_level, logging.INFO),
        format="%(levelname)s %(name)s :: %(message)s",
    )

    if args.init_store:
        return init_store(settings)

    if args.check_endpoints:
        return check_endpoints(settings)

    if args.check_ledger:
        return check_ledger_health(settings)

    now = None
    if args.as_of:
        now = datetime.fromisoformat(args.as_of)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

    if args.bootstrap:
        return bootstrap_olis(settings)

    adapters = default_adapters(
        settings, Path(args.fixtures) if args.fixtures else None
    )
    result = run_cycle(settings=settings, adapters=adapters, now=now)

    _report(result, settings)

    for note in result.observations:
        print(f"  [info] {note}")

    for err in result.errors:
        print(f"  [warn] {err}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
