# Implementation notes — Snapshot Consistency Plan

Working notes for the implementation. The plan
(`SNAPSHOT_CONSISTENCY_PLAN.md`) remains the normative spec; this file records
T0 results, plan-anticipated adjustments (D17), and resolutions of
notes-level ambiguities (section 10, round 8).

## T0 probe results (2026-12-28, live API, `@ES`)

Raw fixture: `tests/fixtures/t0_boundaries.json`.

- **Minute (interval 1 and 5): pinned 5.3 convention confirmed exactly.**
  Chunk `(Oct-01, Nov-01]` ends with the bar stamped `2024-11-01T00:00:00Z`;
  chunk `(Nov-01, Dec-01]` starts `2024-11-01T00:01:00Z` (interval 1) /
  `00:05:00Z` (interval 5). The boundary bar is owned solely by the earlier
  chunk — zero overlap, zero gaps.
- **Daily/Weekly/Monthly: semantics differ (the D17 case).** A bar stamped `t`
  covers the UTC calendar unit-period containing `date(t)`:
  - Daily: the bar's UTC day. Stamps are ~21:00/22:00 UTC (≈16:00 CT).
    Inclusion: `unit_start < lastdate AND unit_end >= firstdate` — the
    leading-edge touch is **inclusive** (a bar whose day ends at `firstdate`
    is fetched). Observed: Oct chunk = stamps `2024-09-30T21:00` ..
    `2024-10-31T21:00`; Nov chunk = `2024-10-31T21:00` .. `2024-11-29T22:00`.
  - Weekly: the ISO week of the stamp's date (stamps are Fridays ~21:00/22:00
    UTC). The week ending `Nov-01` straddles the boundary: fetched by both
    chunks. The week ending `Dec-06` (starting `Dec-02`) is excluded from the
    Nov chunk — `unit_start < lastdate` is strict.
  - Monthly: the stamp's calendar month. Oct chunk = `2024-09-30`,
    `2024-10-31`; Nov chunk = `2024-10-31`, `2024-11-29`.
  - Consequence: for non-minute units the **boundary-straddling bar is fetched
    by BOTH adjacent chunks** (unlike minute bars' zero-overlap). Assembly
    dedupe and file-by-stamp partition filing absorb this; the per-chunk caps
    below allow it.
- **Per-chunk caps (T0-derived, replacing D13's provisional values):**
  Minute `ceil(44640 / interval)` (unchanged); **Daily `days_in_month + 1`**
  (max 32 — a fully-traded month incl. crypto can yield 31 + 1 straddler);
  **Weekly 6** (a month spans at most 6 ISO weeks); **Monthly 2** (own month
  + one straddler). The plan's provisional `daily <= 31` / `monthly <= 1`
  were marked "T0 derives and confirms" — these are the confirmed values.
- **`Underlying` field (D7 model confirmed):** present with a value for plain
  continuous (`@NG` → `NGG27`, `@ES` → `ESH27`); **entirely absent** from the
  response object for custom continuous (`@NG=105XN`) and individual
  contracts (`NGF26`, `ESZ25`). `has_underlying_field` in the fixture records
  this — the "field omitted" vs "value null" distinction is observable.
- Every response bar carries `BarStatus` ("Closed" for all historical bars),
  `IsEndOfHistory`, `IsRealtime`, `Epoch` fields in addition to OHLCV.

## Deviations / resolutions forced by reality

- Non-minute per-chunk caps adjusted per above (plan-anticipated via D17's
  "adjust the boundary math and pin it in tests").
- Non-minute "one bar interval" for the incremental `firstdate` (D15) is
  interpreted as the bar's covering unit: Daily −1 day, Weekly −7 days,
  Monthly −1 calendar month, Minute −`interval` minutes. This re-fetches the
  last stored bar under the observed inclusion rule.

## Module map (implementation choice; the plan pins behavior not layout)

- `tradestation/errors.py` — typed exceptions (Step 1).
- `tradestation/atomicio.py` — tmp+replace / rename-retry / fsync (D4).
- `tradestation/sidecar.py` — snapshot sidecar schema + lifecycle (D8).
- `tradestation/staging.py` — month-part staging + manifest + sweep (D9/D11).
- `tradestation/swap.py` — archive + journaled directory swap + recovery
  (D4/D6/Step 5).
- `tradestation/lockfile.py` — OS byte-range single-writer lock (D10).
- `tradestation/generation.py` — strict details fetch + comparison rules (D7).
- `tradestation/chunking.py` — month iterator + per-unit inclusion/caps
  (5.3/D13/D17).
- `downloader.py` — orchestration of both write paths (D1/D15).

## Resolutions from implementation (session 2)

- **Store-safe identity**: staging/archive/journal paths key off
  `StorageBackend.store_safe(symbol)` — for partitioned stores the store
  directory name (`@ES_index_1`), for single-file stores the canonical file
  stem (`@ES_index_1_1min`). Prevents `.archive` collisions between a
  same-symbol partitioned store and a single-file store.
- **`os.rename` needs the destination parent to exist**: the swap and the
  roll-back paths now create `.archive/<store>/` explicitly before renaming
  canonical into it (found by self-review; covered by journal-recovery tests).
- **`EmptyChunk` vs missing `Bars`**: a 200 response whose body lacks a
  `Bars` field (or is not a dict) raises `ApiRequestError` — schema drift is
  a hard failure, not a silent empty.
- **Remedy-full failure outcomes**: when the mixed-tail remedy's forced full
  returns an error outcome (refused/failed), the symbol reports
  `mixed-tail-incomplete` and the flag persists; exceptions propagate as
  `failed-*` — either way the store stays gated from exports.
- **`skipped-details` counts as an error outcome** (exit 1) per section 7,
  not as a skip.
