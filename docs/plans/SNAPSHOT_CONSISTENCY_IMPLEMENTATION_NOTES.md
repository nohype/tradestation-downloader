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

## Adversarial review — round 3 findings (roll/generation state machine) — resolved

Review of the D7/D8 state machine (verdict: faithful; findings below fixed):

- **Torn non-tail partition blind spot (MEDIUM)**: `has_store` now requires
  `bar_count` (parquet-footer scan of EVERY partition) in addition to
  `last_ts`, so a torn mid-history partition routes to replacement instead of
  proceeding to an incremental whose `load()` would fail silently forever.
- **Double-tag sidecar/store_safe (MEDIUM)**: `store_folder()` already embeds
  the bar tag for non-base intervals, so `f"{folder}_{tag}"` produced
  `@ES_index_1_5min_5min.*`. `SingleFileStorage.store_safe` is now the
  canonical file stem, and `sidecar_path` derives from `canonical_path` —
  pinned `<stem>.snapshot.json` restored (e.g. `@ES_index_1_5min.snapshot.json`).
- **`export_errors` invisible to exit code (MEDIUM-LOW)**: `run_download`
  returns 1 when `export_errors > 0`; `_log_summary` prints the count.
- **`store_described`** now also requires `has_store` — a sidecar cannot
  describe a torn/absent canonical.
- **Disk pre-flight** uses `store_present` (physical bytes), so a torn but
  large store is still pre-flighted.
- **Assembly `ValidationError`** (corrupt staged parts) now wipes staging
  before propagating — the next run re-fetches rather than resuming bad
  parts; it does NOT write a refusal (corruption != vendor refusal).
- **Remedy exceptions** (`DownloadError` from the forced full) now also
  produce `mixed-tail-incomplete`, matching the pinned "failure of any
  kind"; `mixed-tail-replaced` carries the published bar count.
- **`last_bar_status`** attributes the status to the max-TimeStamp bar, not
  the raw last element of the response.
- **`fetch_details_strict`** retries once on 429 (Retry-After) and once on
  401 (token invalidate) before raising `DetailsUnavailable`, mirroring the
  bar-fetch policy.
- **`load_sidecar`** rejects a sidecar whose recorded symbol differs from
  the requested one (corrupt sidecar cannot redirect lifecycle decisions).
- **`mixed_tail_sidecar`** clears a stale `last_refusal` — if it still
  applied, the run would have skipped before walking.
- **`skipped-details`** removed from the skip-label tuple (it is always an
  error outcome; listing it as a skip was dead code).
- **Refusal check hoisted above store probing** — a refused symbol skips
  before `get_last_timestamp` pays a full single-file read every run.

Not adopted (documented): `RollDuringDownload` remains in `errors.py` as
part of the typed-error surface even though nothing raises it today.

## Adversarial review — rounds 1 & 2 findings (fetch pipeline + swap/staging) — resolved

- **Partitioned staged parts wrote the wrong schema (HIGH/CRITICAL)**:
  `_stage_month_parts` wrote `group` (datetime column + RangeIndex) with
  `index=True`, producing `__index_level_0__` files where append() writes a
  DatetimeIndex. A later incremental's mixed-layout concat collapsed
  appended rows to a single NaT — silent data loss on every `load()`.
  Staged parts now `set_index("datetime")` before write, matching
  save()/append() byte-layout; the boundary-filing test pins the layout.
- **Hive partition-key poisoning (CRITICAL, defensive)**: all partition-file
  reads now go through `read_partition_file()` — a `pq.ParquetFile` read
  that cannot apply hive partitioning inference (pandas/pyarrow version
  dependent for `pd.read_parquet` on `key=value` paths) and drops any
  *stored* `year`/`month`/`day`/`year_month` column, healing poisoned files.
  Applied to `load()`, `append()` merges, `get_last/first_timestamp`,
  `_stage_month_parts` merges, `_assemble_staged`, and `month_done`.
- **Journal recovery matrix completed (HIGH)**: roll-forward now covers the
  first-publish crash (`staging_ok`, no archive — `had_canonical=False`
  creates none); `canonical_ok && !staging_ok` (with or without archive)
  just deletes the leftover journal; all-absent journals are deleted as
  vacuous; malformed journals (bad JSON/missing keys) are deleted with a
  warning instead of aborting every startup; one journal's recovery failure
  no longer kills the whole scan.
- **`wipe()`/`sweep` strictness (HIGH)**: `StagingArea.wipe()` uses strict
  `shutil.rmtree` — a partial wipe could leave stale parts that rglob
  assembly would publish into canonical; the orphan sweep logs loudly on
  failure instead of ignoring it.
- **`_holder_info` now reads from byte 1 (MEDIUM)**: byte 0 is the locked
  region — unreadable while held and a NUL otherwise; the pinned
  pid/host/start-time conflict message now works.
- **Non-idempotent D14 drop on partitioned staging (MEDIUM)**: the manifest
  records `last_bar_stamp` per month; the newest-bar drop fires only while
  the partition tail still IS that bar — a crash+resume can't eat a second
  tail bar.
- **Stale partial-final-month reused on resume (MEDIUM, both reviews)**:
  manifest entries record the chunk's `lastdate`; `month_done` requires it
  to equal the regenerated window's — a partial month staged before a month
  boundary always refetches, closing the permanent month-tail gap.
- **`get_last/first_timestamp` walk back past 0-row partitions (MEDIUM-LOW)**:
  an emptied last partition no longer reports NaT (which crashed the
  incremental walk); the D14 drop also deletes rather than publishes a
  0-row part.
- **`_clear_store` honors `archive_retention` (MEDIUM)**: prune runs after a
  clear; `keep=0` skips the archive write entirely (also on publish).
- **Deterministic dedupe (LOW)**: sort-then-dedupe swapped to dedupe-then-
  sort in `_prepare_dataframe` and `_bars_to_dataframe` — keep="last" now
  deterministically prefers the last input row (matches append()'s merge).
- **Typed failure hygiene**: `Retry-After` parse guarded (shared
  `retry_after_seconds`); malformed `Bars` payloads (non-list, non-dict or
  TimeStamp-less entries) raise `ApiRequestError` instead of leaking
  KeyError or a false empty; `start_date` coerced through `str()` so
  date-typed YAML can't TypeError; canonical unlink in `_clear_store` gets
  the PermissionError retry (`unlink_with_retry`); `*.tmp` residue inside a
  staged tree is swept before the dir rename; `_fsync` imported top-level
  in swap.py.

Not adopted (documented): exports still don't hold the writer lock (pinned
two-rename gap is documented); archives under a retired `store_safe` name
aren't pruned; `get_last_timestamp` on single-file loads the whole file
(needed by D13 anyway).

## Live verification evidence

- **Single-file smoke (market open)**: 2× back-to-back full @NG (~6 min,
  3,680,731 bars) + incremental. Run 2's prefix at run-1's last stamp was
  verified row-identical (assert_frame_equal, 3.68M rows) against the
  archived run-1 bytes; run-1 file archived byte-identical; incremental
  appended 11 post-ts1 bars only. `tools/smoke_snapshot.py`.
- **Partitioned smoke (live, monthly)**: full @NG (Nov 2025-now, 377,400
  bars) published with DatetimeIndex parts (no __index_level_0__), zero
  empty partitions; incremental appended cleanly; post-incremental prefix
  row-identical. `tools/smoke_partitioned.py`.

## Final adversarial review (round 4, whole implementation)

Reviewer (`general` profile — `adversarial-reviewer` quota exhausted) read all
modules against the plan and ran live repros in %TEMP%. Findings and fixes:

- **HIGH — `chunk_cap` off-by-one** (`chunking.py`): cap was `ceil(44640/N)`
  but a shifted bar grid (stamps not month-aligned) legitimately fills
  `floor(44640/N) + 1` slots — e.g. 60-min bars stamped at :30 produce 745
  bars in a 31-day month vs cap 744, and no flag bypassed it. Fixed to
  `floor + 1`; verified exact bound for divisor and non-divisor intervals
  with minute-aligned stamps. Regression test `test_shifted_grid_fits_cap`.
- **LOW — unflagged contamination window**: an incremental walk failing
  after appends left possibly post-roll bars in canonical with no
  `mixed_tail` flag until the next download run (exports could ship it).
  Walk loop now does a best-effort details fetch on failure after appends
  and flags `mixed_tail` if the underlying provably differs; same-underlying
  failures do not flag. Both directions regression-tested.
- **LOW — `refusal_sidecar` dropped `cleared`**: rebuild branch now
  preserves the `--force-empty` provenance flag. Regression-tested.
- **LOW — torn-partition merge silently dropped history** (`storage.append`
  both partitioned backends): unreadable merge source was warned then
  overwritten with only new rows. Now fails stop with `DownloadError`;
  regression-tested.
- Nits fixed: dead elif in `recover_interrupted_swaps` (sole-archive case
  was already covered by the roll-back branch), unused `RollDuringDownload`
  and `fsync_dir` removed, `AuthenticationError` now subclasses
  `DownloadError` (typed `failed-authenticationerror` outcome),
  `fetch_details_strict` raises `DetailsUnavailable` on malformed payloads
  (non-dict body, non-list `Symbols`, non-dict entries), `_clear_store` no
  longer stamps `last_full_completed_at` for a clear that never completed
  a full.
- Verified correct by reviewer (no change): full journal 8-combo recovery,
  sidecar lifecycle vs D8, D14 pending-bar rule + idempotent partitioned
  drop, D7 pre/post-walk detection, mixed_tail blocking + export gates,
  exit codes per §7, torn-store probing, `read_partition_file`, boundary
  semantics, lockfile protocol, migration anti-loop.

Suite: 1093 passed (test_snapshot_consistency.py now 60 tests), ruff clean.
