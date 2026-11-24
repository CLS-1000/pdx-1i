# Origin backfill (audit record, 2026-11-24)

`backfill_origin.py` is an audit record, not part of the pipeline. Nothing imports
it and no scheduler runs it. It was run once against the production store, which
was then frozen at ffa5f58 and so wrote no `origin` on any record. It produced an
append-only sidecar, `pdx1_origin_backfill.jsonl`, with one line per record:
`{record_id, run_id, origin, rule, evidence, classified_at}`. The store, the run
ledger and the briefs were read and never edited.

## Rules

Rules apply in order; the first match wins. Δ = the run's first `created_at`
minus the run_id time (UTC).

1. A ledger line with `live:false` -> **fixture**
2. A ledger line with `live:true` and 0 <= Δ <= 3h -> **live**; records from a
   source the ledger marks `from_cache:true` -> **cache**
3. No ledger line, a brief exists, 0 <= Δ <= 3h, not a known replay -> **live**
4. Δ > 24h or Δ < 0, and (`live:false` or the run_id is a fixture epoch) -> **fixture**
5. No brief, no ledger line, and the journal shows the invocation was killed -> **live**
6. Anything else -> **unknown**

Three changes to those rules were agreed after reading the code at ffa5f58:

- **A.** A cycle that raised writes its ledger line under `make_run_id(started)`,
  but its records carry `make_run_id(now)`, where `now` is taken after harvest.
  So a run matches a ledger line by exact run_id or by
  `started_at <= run_time <= finished_at`. A failure line has no `adapters`, so
  it can't separate cache from live; those records go to **unknown**.
- **B.** Rule 5 needs journal evidence: a `cycle starting — live=True` line, a
  harvest stage line carrying the run_id, 0 <= Δ <= 3h, and cached sources
  treated as cache. The script does not read the journal, so a rule-5 candidate
  aborts the run instead of being guessed.
- **C.** At ffa5f58 the fixture epoch is the newest fixture timestamp,
  2026-05-27T22:15:00Z, which gives run_id `pdx1_2026_0527_221500`.

## Result

The run covered records through run `pdx1_2026_1123_140341`. All 89 runs with
records matched the ledger exactly.

| origin  | rule | records |
|---|---|---:|
| live    | 2 | 15,959 |
| cache   | 2 | 226 (run `pdx1_2026_1028_160314`, ORESTAR) |
| fixture | 1 | 10 (run `pdx1_2026_0527_221500`) |
| unknown | – | 0 |
| total   |   | 16,195 |

The dry run matched the expected counts above. An independent check confirmed
that the only cache records are the 226 ORESTAR records in
`pdx1_2026_1028_160314`.

The ledger has 107 lines for 89 runs with records and 17 without: the fixture
run_id appears twice, from two smoke-test runs on 2026-10-21 (UTC).

The newsroom importer (`spec1_bridge/pdx1_importer.py`) reads `origin` only from
the store's own lines. It does not read this sidecar until it is changed to join
it by `record_id`.
