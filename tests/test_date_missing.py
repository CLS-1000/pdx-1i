"""
Undated feed items are never fresh.

Portland press and watch feeds can carry entries with no publish or update date.
The adapter keeps the item but stamps fetch time as a placeholder and sets
`meta["date_missing"]`. These tests pin what that flag must mean downstream: the
item fails the velocity gate, adds no recency to the composite score, does not set
the replay anchor or seed baselines, and sorts below every dated row in the store.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from conftest import EPOCH, make_signal
from pdx1.gates import FourGateFilter, composite_score
from pdx1.models import (
    DATE_MISSING_KEY,
    ConfidenceTier,
    GateResult,
    IntelligenceRecord,
    Outcome,
    ParsedSignal,
    Priority,
    SourceType,
)
from pdx1.pipeline import _anchor
from pdx1.sources.portland_press import PortlandPressAdapter
from pdx1.store import DualWriteStore
from pdx1.watch import WatchAdapter, WatchTarget

_RSS = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>Outlet</title>
<item><title>Dated item</title><link>https://example.org/a</link>
<description>Something happened.</description>
<pubDate>Wed, 27 May 2026 08:00:00 GMT</pubDate></item>
<item><title>Undated item</title><link>https://example.org/b</link>
<description>Something else happened.</description></item>
</channel></rss>"""


def _undated(**kwargs):
    signal = make_signal(age_hours=0.0, **kwargs)
    return signal.model_copy(update={"meta": {DATE_MISSING_KEY: True}})


def _parsed(signal) -> ParsedSignal:
    return ParsedSignal(signal=signal, clean_text=signal.text, keywords=[])


# ── Adapters flag undated entries ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "adapter",
    [
        PortlandPressAdapter(),
        WatchAdapter(WatchTarget(name="TestBody", endpoint="https://example.com/rss")),
    ],
    ids=["portland_press", "watch"],
)
def test_adapter_flags_only_the_undated_entry(adapter):
    by_url = {s.url: s for s in adapter.parse(_RSS)}
    assert by_url["https://example.org/a"].date_missing is False
    assert by_url["https://example.org/a"].published_at == datetime(
        2026, 5, 27, 8, 0, tzinfo=timezone.utc
    )
    assert by_url["https://example.org/b"].date_missing is True
    assert by_url["https://example.org/b"].meta == {DATE_MISSING_KEY: True}


# ── Freshness gate ────────────────────────────────────────────────────────────


def test_undated_item_fails_the_velocity_gate():
    # published_at == now: a dated item this fresh passes; the undated one must not.
    gates = FourGateFilter().evaluate(_parsed(_undated()), EPOCH)
    assert gates.velocity is False
    assert gates.passed is False
    assert "date_missing" in gates.detail["velocity"]


def test_same_item_with_a_date_passes():
    gates = FourGateFilter().evaluate(_parsed(make_signal(age_hours=0.0)), EPOCH)
    assert gates.velocity is True


# ── Velocity / recency ────────────────────────────────────────────────────────


def test_undated_item_adds_no_recency():
    all_pass = GateResult(credibility=True, volume=True, velocity=True, novelty=True)
    dated = composite_score(_parsed(make_signal(age_hours=0.0)), all_pass, now=EPOCH)
    undated = composite_score(_parsed(_undated()), all_pass, now=EPOCH)
    # Recency is 30% of the score; the undated item gets none of it.
    assert dated - undated == pytest.approx(0.3, abs=1e-4)


def test_undated_signal_does_not_set_the_replay_anchor():
    class _Replay:
        live_fetch = False

    dated = make_signal(age_hours=10.0)
    undated = _undated().model_copy(
        update={"published_at": EPOCH + timedelta(days=30)}
    )
    assert _anchor(_Replay(), [dated, undated]) == dated.published_at


# ── Sorting in the store ──────────────────────────────────────────────────────


def _record(n: int, *, published_at: datetime, date_missing: bool) -> IntelligenceRecord:
    return IntelligenceRecord(
        record_id=f"rec_dm_{n}",
        run_id="pdx1_test_run",
        source="PORTLAND_PRESS",
        source_type=SourceType.PORTLAND_PRESS,
        pattern=f"pattern {n}",
        outcome=Outcome.INVESTIGATE,
        priority=Priority.STANDARD,
        confidence=0.5,
        tier=ConfidenceTier.REPORTED,
        gates=GateResult(credibility=True, volume=True, velocity=True, novelty=True),
        entity_ids=["pge"],
        signal_id=f"sig_dm_{n}",
        dedup_hash=f"hash_dm_{n}",
        published_at=published_at,
        date_missing=date_missing,
    )


@pytest.fixture
def store(tmp_path) -> DualWriteStore:
    store = DualWriteStore(tmp_path / "signals.jsonl", tmp_path / "pdx1.db")
    # The undated row carries the latest timestamp (fetch time) -- it must still
    # sort below every dated row.
    store.write(
        [
            _record(1, published_at=EPOCH - timedelta(days=3), date_missing=False),
            _record(2, published_at=EPOCH + timedelta(days=1), date_missing=True),
            _record(3, published_at=EPOCH - timedelta(days=1), date_missing=False),
        ]
    )
    return store


def test_undated_record_sorts_below_dated_in_query(store):
    assert [r.record_id for r in store.query()] == ["rec_dm_3", "rec_dm_1", "rec_dm_2"]


def test_undated_record_sorts_below_dated_in_leads(store):
    assert [r.record_id for r in store.query_leads()] == [
        "rec_dm_3",
        "rec_dm_1",
        "rec_dm_2",
    ]


def test_undated_record_sorts_below_dated_for_an_entity(store):
    assert [r.record_id for r in store.records_for_entity("pge")] == [
        "rec_dm_3",
        "rec_dm_1",
        "rec_dm_2",
    ]


def test_date_missing_round_trips_and_defaults_false(store):
    by_id = {r.record_id: r for r in store.query()}
    assert by_id["rec_dm_2"].date_missing is True
    assert by_id["rec_dm_1"].date_missing is False
