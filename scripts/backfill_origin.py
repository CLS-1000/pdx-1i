"""Write pdx1_origin_backfill.jsonl: one origin per stored pdx-1i record.

Read-only on the store, run ledger and briefs. Appends only to --out.
Rules 1-6 as agreed 2026-11-24, with proposals A (ledger match by run_id or by
started_at..finished_at; failure lines give no from_cache), B (rule 5 needs
journal evidence -- not read here, so a rule-5 candidate aborts) and
C (fixture epoch = newest fixture timestamp at ffa5f58).
"""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

RID = re.compile(r"^pdx1_(\d{4})_(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})$")
FIXTURE_EPOCH_IDS = frozenset({"pdx1_2026_0527_221500"})  # proposal C
LIVE_WINDOW = timedelta(hours=3)
FIXTURE_GAP = timedelta(hours=24)
THROUGH = "pdx1_2026_1123_140341"
EXPECTED = {("live", 2): 15959, ("cache", 2): 226, ("fixture", 1): 10}


def run_time(run_id):
    m = RID.match(run_id or "")
    return datetime(*map(int, m.groups()), tzinfo=timezone.utc) if m else None


def ts(value):
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def read_jsonl(path):
    """(line_number, object) for every non-blank line. A torn line raises."""
    out = []
    with path.open(encoding="utf-8") as fh:
        for n, raw in enumerate(fh, 1):
            if raw.strip():
                out.append((n, json.loads(raw)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--store-dir", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--through", default=THROUGH)
    ap.add_argument("--write", action="store_true",
                    help="append to --out; without it, print counts only")
    args = ap.parse_args()
    d, limit = args.store_dir, run_time(args.through)
    if limit is None:
        sys.exit(f"--through {args.through!r} is not a run_id")

    ledger = read_jsonl(d / "pdx1_signals_runs.jsonl")
    by_id = defaultdict(list)
    for n, line in ledger:
        by_id[line["run_id"]].append((n, line))
    briefs = {b.get("run_id") for _, b in read_jsonl(d / "pdx1_signals_briefs.jsonl")}
    records = [r for _, r in read_jsonl(d / "pdx1_signals.jsonl")]

    first = {}
    for r in records:
        c = ts(r["created_at"])
        first[r["run_id"]] = min(first.get(r["run_id"], c), c)

    def ledger_for(run_id, t):
        if run_id in by_id:
            return "exact", by_id[run_id]
        hits = [(n, l) for n, l in ledger
                if ts(l["started_at"]) <= t <= ts(l["finished_at"])]
        return ("window", hits) if hits else ("none", [])

    needs_journal = set()

    def classify(r):
        run_id = r["run_id"]
        t = run_time(run_id)
        ev = {"source": r["source"], "run_time": t.isoformat() if t else None,
              "first_created_at": first[run_id].isoformat()}
        if t is None:
            return "unknown", 6, {**ev, "why": "run_id does not parse"}
        delta = first[run_id] - t
        ev["delta_s"] = round(delta.total_seconds(), 3)
        kind, lines = ledger_for(run_id, t)
        ev["ledger_match"] = kind
        ev["ledger_lines"] = [n for n, _ in lines]
        lives = {l.get("live") for _, l in lines}
        if len(lives) > 1:
            return "unknown", 6, {**ev, "why": "ledger lines disagree on live"}
        live = next(iter(lives)) if lines else None
        ev["ledger_live"] = live
        in_window = timedelta(0) <= delta <= LIVE_WINDOW

        # Rule 1: a ledger line with live:false.
        if live is False:
            return "fixture", 1, ev
        # Rule 2: live:true and 0 <= delta <= 3h; cached sources -> cache.
        if live is True and in_window:
            if any("adapters" not in l for _, l in lines):
                return "unknown", 6, {**ev, "why": "failure ledger line records no "
                                                   "from_cache (proposal A)"}
            cache = sorted({a["source"] for _, l in lines for a in l["adapters"]
                            if a.get("from_cache")})
            ev["cache_sources"] = cache
            return ("cache" if r["source"] in cache else "live"), 2, ev
        has_brief = run_id in briefs
        ev["brief"] = has_brief
        # Rule 3: no ledger line, a brief, in window, not a known replay.
        if not lines and has_brief and in_window and run_id not in FIXTURE_EPOCH_IDS:
            return "live", 3, ev
        # Rule 4: delta > 24h or < 0, and live:false or a fixture epoch.
        # (live:false is already rule 1; kept so the rule reads as agreed.)
        if (delta > FIXTURE_GAP or delta < timedelta(0)) and (
                live is False or run_id in FIXTURE_EPOCH_IDS):
            return "fixture", 4, ev
        # Rule 5: needs journal evidence (proposal B), which this script does not read.
        if not lines and not has_brief:
            needs_journal.add(run_id)
            return None
        # Rule 6.
        return "unknown", 6, ev

    in_scope, deferred = [], 0
    for r in records:
        t = run_time(r["run_id"])
        if t is not None and t > limit:
            deferred += 1
            continue
        in_scope.append(r)

    classified = [(r, classify(r)) for r in in_scope]
    if needs_journal:
        sys.exit("rule 5 candidates need journal evidence; nothing written: "
                 + ", ".join(sorted(needs_journal)))

    counts = Counter((c[0], c[1]) for _, c in classified)
    for (origin, rule), n in sorted(counts.items()):
        print(f"{origin:8} rule {rule}  {n}")
    print(f"total {len(classified)}  deferred (after {args.through}) {deferred}")
    if dict(counts) != EXPECTED:
        sys.exit(f"counts differ from the agreed expectation {EXPECTED}; nothing written")

    existing = {}
    if args.out.exists():
        for _, line in read_jsonl(args.out):
            existing[line["record_id"]] = line["origin"]
    clash = [r["record_id"] for r, c in classified
             if r["record_id"] in existing and existing[r["record_id"]] != c[0]]
    if clash:
        sys.exit(f"{len(clash)} record(s) already in {args.out} with a different "
                 f"origin, e.g. {clash[:3]}; nothing written")
    pending = [(r, c) for r, c in classified if r["record_id"] not in existing]
    print(f"already in sidecar {len(classified) - len(pending)}  to append {len(pending)}")
    if not args.write:
        print("dry run: pass --write to append")
        return

    classified_at = datetime.now(timezone.utc).isoformat()
    with args.out.open("a", encoding="utf-8") as fh:
        for r, (origin, rule, ev) in pending:
            fh.write(json.dumps({
                "record_id": r["record_id"], "run_id": r["run_id"],
                "origin": origin, "rule": rule, "evidence": ev,
                "classified_at": classified_at,
            }) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    print(f"appended {len(pending)} line(s) to {args.out}")


if __name__ == "__main__":
    main()
