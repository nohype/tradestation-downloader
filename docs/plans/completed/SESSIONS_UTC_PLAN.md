# Session Output in UTC Plan (DST-correct bucket edges)

Status: completed; implemented in 43f73b9. Owner: PM. Planner: subagent (this document is the only deliverable).
Supersedes, for the output time convention only, in `docs/plans/SESSIONS_PLAN.md` (later removed as superseded; recoverable from git history): section 3.1 "Output timestamp", the section 3.2 `resample_occurrences` signature, the section 3.5 Parquet paragraph, and risks R2 and R7. Everything else in SESSIONS_PLAN stands.

## 1. Goal and scope

**Goal.** Session parquet output is UTC naive (the convention of base 1-minute data and of all plain exports). Occurrences and the bucket grid stay in exchange-local wall-clock time (user decision). Bars are bucketed in UTC against UTC edges derived from the local grid. Ambiguous or nonexistent session boundaries fail with `SessionError`; nothing is guessed.

**In scope**
- `tradestation/session_resample.py`: UTC edge construction, resampling on UTC bars, UTC index, error wrapping with the symbol name.
- `tradestation/cli.py` (`run_download`, around the export call at line 692): handle `SessionError` from the export.
- Tests: update the expectations that flip, add DST acceptance tests and boundary tests.
- `docs/plans/SESSIONS_PLAN.md` (later removed): supersession pointers only.
- Live verification on local data (no API, scratch output only).

**Out of scope**
- Base download, storage, and naming (`output_path` is unchanged; `SYMBOL_index_1_Nmin_session.parquet`).
- `convert_df_timezone` itself (`tradestation/metadata.py:58-72`). It stays as is for CSV and `metadata.json`. Its silent repeated-hour merge is recorded as risk R-A, not fixed here. CSV: plain CSV was never converted; TS CSV defaults to exchange-local (`ts_csv_time_basis`); `utc` remains available, see `CSV_DST_FIX_PLAN.md`.
- `end_of_session` (still parsed and stored, never applied).
- Holiday logic; CSV or TS-CSV session output (still an error).
- `sessions.py` (the occurrence model stays naive exchange-local).
- Any new Parquet metadata key (section 3.6).

## 2. Verified facts (evidence, current code)

### 2.1 Current export path

| Fact | Location |
|---|---|
| Import of the local converter | `tradestation/session_resample.py:15` |
| Resample: `searchsorted(occ.start/occ.end, side="right")` | `session_resample.py:43-44` |
| Grid is naive arithmetic from `occ.start`: `ceil_steps`, `ends = occ.start + ceil_steps*step`, clipped with `where(ends < occ.end, occ.end)` | `session_resample.py:48-50` |
| UTC to local conversion per symbol: `local = convert_df_timezone(df, tz)` | `session_resample.py:87` |
| Expansion range taken from the local stamps `stamps.min()/max()` | `session_resample.py:91-94` |
| Parquet metadata `exchange_timezone`, `session_source` | `session_resample.py:71-72` (`_write_session_parquet`, lines 66-73) |
| Occurrence is naive: `start: datetime`, `end: datetime` | `tradestation/sessions.py:164-167` |
| `expand_occurrences` is naive week arithmetic, raises on overlap | `sessions.py:193-209` (overlap at 206-208) |
| `SessionError(ValueError)` | `sessions.py:24-25` |

### 2.2 DST behaviour of `convert_df_timezone` (the defect)

- `tradestation/metadata.py:64` and `:70`: `tz_convert(ZoneInfo(...)).tz_localize(None)` drops the tz and the fold. The repeated hour is emitted twice with the same wall-clock stamp.
- Reproduced (read-only scratch run): UTC `2024-11-03 06:30` (01:30 CDT) and `07:30` (01:30 CST) both become `2024-11-03 01:30`; `duplicated() = True`.
- Consequence today: bars from both passes fall into the same local buckets. This is the R2/R4 mechanism.

### 2.3 pandas and zoneinfo primitives (pandas 3.0.2, Python 3.14.4; verified)

- `DatetimeIndex.tz_localize("America/Chicago", ambiguous=True|False, nonexistent="NaT")`, then `tz_convert("UTC")`:
  - `2024-11-03 01:00` gives 06:00 UTC (fold 0, CDT) and 07:00 UTC (fold 1, CST).
  - `2024-11-03 01:40` gives 06:40 and 07:40. `2024-11-03 02:00` gives 08:00 under both folds.
  - `2024-03-10 02:30` (skipped hour) gives NaT under both.
- Scalar `Timestamp.tz_localize(tz, ambiguous="raise", nonexistent="raise")` raises `ValueError` for `01:30` on 2024-11-03 and for `02:30` on 2024-03-10. Wrap it.
- Chicago transitions: fall `2024-11-03 07:00 UTC` (02:00 CDT to 01:00 CST); spring `2024-03-10 08:00 UTC` (02:00 CST to 03:00 CDT).
- Offsets: `datetime.replace(tzinfo=UTC).astimezone(ZoneInfo(tz)).utcoffset()`.

### 2.4 Local data never has bars in a DST-affected hour (read-only scan, all 30 symbols)

- Scan: every `data/*_index_1_1min.parquet` (30 files), UTC windows of plus or minus 2 h around each US transition from 2007 to 2026 (07:00 and 08:00 UTC). Result: **0 bars for every symbol**, including `@BTC` and `@ETH`. `@S` has 2,637,128 rows, unique and monotonic.
- Reason (inference, consistent with the scan): the CME weekend closure (Sat 16:00 to Sun 17:00 CT) covers Sunday 01:00-02:00 local.
- **Consequence A:** the local data cannot show a fall-back split. The brief's live check ("show bars in both 01:xx occurrences are distinct") cannot be met with real bars. The DST proof is the synthetic acceptance set (section 4), and the live check is a regression equality (5.1).
- **Consequence B:** no session output files exist yet in `data/` (only `*_1min.parquet` and `metadata.json`), so there is nothing to migrate.

### 2.5 Occurrence geometry against transitions

- US transitions happen Sunday at 02:00 local. The occurrences of a `19:00-13:20` session with days omitted are `[Sun 19:00, Mon 13:20]` through `[Fri 19:00, Sat 13:20]`. Sunday 02:00 lies in the gap `[Sat 13:20, Sun 19:00]`, so **no transition falls inside any 19:00-13:20 occurrence**. The brief's case (c) is therefore tested two ways: as a no-split check on the DST Sundays (3.8c), and as a split check with a Sunday-start session that spans 02:00 (`00:00-13:20`, days `sun`, 3.8c-split).
- `24 Hour.cst` (Mon-Fri 00:00 to 00:00): no occurrence contains a Sunday 02:00 transition.
- `test_export_converts_utc_to_exchange_local_across_cst_to_cdt` (session 00:00-23:59 on Sunday) does contain one.

### 2.6 Existing tests

- Baseline: the five session test files pass, 233 tests, 2.53 s (`test_session_resample.py`, `test_session_resolution.py`, `test_session_integration.py`, `test_session_config_cli.py`, `test_sessions_parser.py`).
- **Tests that flip** (they assert local wall-clock index values; all in `tests/test_session_resolution.py`):

| Test (file:line) | Current expectation | New expectation |
|---|---|---|
| `test_export_converts_utc_to_exchange_local_across_cst_to_cdt` (357-373) | local `01:59, 03:00, 03:01` | UTC `07:59, 08:00, 08:01`; rename to `test_export_index_is_utc_across_cst_to_cdt` |
| `test_export_file_source_uses_cst_as_is_and_records_file_source` (387-401) | `datetime(2024,1,14,19,0)` in index | `datetime(2024,1,15,1,0)` |
| `test_export_with_fake_storage_converts_utc_and_writes_to_data_dir` (446-459) | local `01:59, 03:00, 03:01` | UTC `07:59, 08:00, 08:01` |
| `test_export_each_symbol_uses_its_own_timezone` (467-484) | CDT `03:00` and EDT `04:00` | both `08:00` UTC: assertions no longer discriminate the tz; rewrite (task 1.1) |
| `test_export_resamples_and_drops_bars_outside_session` (511-536) | local `09:00`, `10:00` | UTC `15:00`, `16:00`; OHLCV values unchanged |

- **Tests that do not flip:** `test_export_parquet_metadata_marks_local_time_and_custom_source` (376-384; assertions on `exchange_timezone` and `session_source` unchanged, rename only); `test_export_only_processes_symbols_it_is_given` (404-412); `test_export_empty_result_writes_nothing_and_logs_warning` (415-428); `test_export_writes_with_config_compression` (487-495); `test_export_days_suffix_in_output_filename` (498-508); `test_export_empty_result_for_one_symbol_does_not_block_others` (539-556).
- **Resampler helper:** `tests/test_session_resample.py:54-58` `_resample(df_local, occurrences, bar_minutes)` passes local stamps to `resample_occurrences`. Expectations stay local at lines 172, 179-180, 190, 283-284 and must stay unchanged. Only the helper changes (task 1.2).
- `tests/test_session_integration.py` checks only the `tz` argument of `export_sessions` (lines 234-235); no index assertions (grep-verified). `tests/test_session_config_cli.py`: no output assertions.
- `convert_df_timezone` is unchanged, so `tests/test_metadata.py` is unaffected.

### 2.7 CLI call site

- `tradestation/cli.py:677-693`: download, then `export_sessions(config, storage, symbols_ok, tz_by_symbol)` at line 692, with no `SessionError` handler. The generic `except Exception` at line 697 would log "Unexpected error" and return 1. An explicit handler is needed (task 2.4).

## 3. Design

### 3.1 Fixed by the user

- Occurrences `[S, E)` and the bucket grid are exchange-local wall clock: edges are `S + k*N` clipped to `E`.
- Bucket membership `(lo, hi]`, empty-bucket drop, OHLCV rules, and bucket-end stamp are unchanged from SESSIONS_PLAN 3.1.
- Output index: UTC naive, named `datetime`.
- Ambiguous or nonexistent boundary: `SessionError` naming the symbol and the boundary.

### 3.2 Two refinements required for case (a) (not in the brief)

The brief's rule ("convert each wall edge to UTC") is underspecified in the repeated hour, and a single-fold mapping merges the two passes. Two refinements fix this.

- **R-a. Every wall-clock grid point maps to all of its physical instants.** Normally 1 instant. In the repeated hour 2 (fold 0 and fold 1). In the skipped hour 0, so the point is dropped and no edge is emitted.
  - Counter-example with one fold: N=50, S=00:00 CDT, E=03:00 CST on 2024-11-03. Single-fold edges are 05:00, 05:50, 06:40, 08:30, 09:00 UTC. Bucket `(06:40, 08:30]` then holds 01:40-02:00 CDT bars together with 01:00-02:30 CST bars, so the passes merge.
  - Two-fold edges are 05:00, 05:50, 06:40, 07:40, 08:30, 09:00, which keep them apart.
- **R-b. Every fall-back transition inside the occurrence is an extra edge.** Without it, a bucket crosses the transition and holds both passes (N=60: `(06:00, 08:00]` would contain both 01:xx passes). A spring-forward transition is **not** split: there are no duplicate wall times, the skipped hour just has no bars, and a split would create a stub bucket with no wall-clock counterpart. Dropping the skipped-hour grid points makes the adjacent wall-clock buckets merge into one physical UTC bucket on spring-forward days. This is decision D1 (section 7).

### 3.3 Algorithm (exact; per occurrence `occ = (S, E)` naive local, tz, N)

1. `S_utc = boundary_utc(S, tz, "start")`; `E_utc = boundary_utc(E, tz, "end")`. Each is `pd.Timestamp(x).tz_localize(tz, ambiguous="raise", nonexistent="raise")`, with a `ValueError` converted to `SessionError`. Result is UTC naive.
2. `wall = pd.date_range(S, E, freq=f"{N}min", inclusive="left").append(pd.DatetimeIndex([E]))`. This is the grid `S + kN < E`, clipped to `E`.
3. `cands = (wall.tz_localize(tz, ambiguous=True, nonexistent="NaT") ∪ wall.tz_localize(tz, ambiguous=False, nonexistent="NaT")).tz_convert("UTC").tz_localize(None)`, with NaT dropped. This is R-a.
4. `T = repeat_instant_utc(tz, S_utc, E_utc)`: if `utcoffset(E_utc) < utcoffset(S_utc)` (offset decreased, fall-back), bisect on whole minutes between `S_utc` (offset `o_S`) and `E_utc` (offset `o_E`) for the first instant whose offset is `o_E`. Return it, otherwise `None`. At most about 14 steps, only on transition occurrences. Assumes at most one offset change per occurrence (occurrences are at most one week long; real zones satisfy this). This is R-b.
5. `edges = sorted unique({S_utc, E_utc} ∪ cands ∪ {T})`, restricted to `[S_utc, E_utc]`. `edges[0] = S_utc`, `edges[-1] = E_utc`.
6. Bars for each occurrence are selected from the UTC 1-minute index with the same `(lo, hi]` convention as the current code (`session_resample.py` around lines 43-45): bars with `S_utc < t <= E_utc`, using `searchsorted(side="right")` on both bounds. Within that window a stamp `t` with `edges[0] < t <= edges[-1]` belongs to bucket `i` where `edges[i-1] < t <= edges[i]` (`pos = edges.searchsorted(stamps, side="left")`, `ends = edges[pos]`, then `groupby(ends).agg(_AGGREGATION)`, aggregation unchanged). Empty buckets are never created.

### 3.4 Interfaces (`tradestation/session_resample.py`; `sessions.py` unchanged)

```python
def boundary_utc(moment: datetime, tz: str, role: str) -> pd.Timestamp
    # role in {"start", "end"}. Naive UTC Timestamp. Raises SessionError if ambiguous or nonexistent.
    # Message: "session {role} {moment:%Y-%m-%d %H:%M} is ambiguous or nonexistent in {tz} (DST transition)"

def repeat_instant_utc(tz: str, start_utc: pd.Timestamp, end_utc: pd.Timestamp) -> pd.Timestamp | None
    # First whole-minute instant in (start_utc, end_utc] where the UTC offset decreases (fall-back); else None.

def occurrence_edges_utc(occ: Occurrence, tz: str, bar_minutes: int) -> pd.DatetimeIndex
    # UTC naive, sorted, unique. edges[0] = S_utc, edges[-1] = E_utc. Calls boundary_utc for S and E.

def resample_occurrences(df_utc: pd.DataFrame, occurrences: Sequence[Occurrence],
                         bar_minutes: int, tz: str) -> pd.DataFrame
    # df_utc: UTC naive bars (DatetimeIndex or 'datetime' column), bar-END stamps.
    # Calls occurrence_edges_utc for EVERY occurrence before the window is examined,
    # so boundary errors fire even when the occurrence has no bars.
    # Returns DatetimeIndex named 'datetime' (UTC naive bucket ends); columns unchanged (11 OHLCV columns).

def export_sessions(config, storage, symbols, tz_by_symbol) -> list[Path]   # signature unchanged
    # Per symbol: UTC index from the index or 'datetime' column (no conversion).
    # Expansion range: the local values of utc.min() and utc.max(), via two scalar tz conversions.
    # SessionError from resample is re-raised as SessionError(f"{symbol}: {exc}") from exc.
    # _write_session_parquet(path, resampled, tz_by_symbol[symbol], session.source, compression) unchanged.
```

- `convert_df_timezone` is no longer imported by `session_resample.py`.
- `resample_occurrences` takes `tz` as a required positional argument. The old 3-argument call form no longer exists; the test helper is updated (task 1.2).

### 3.5 Where the boundary check runs (decision D3)

- **Per occurrence, inside `occurrence_edges_utc`, for every occurrence returned by `expand_occurrences`.** Whether a boundary lands in a DST hour depends on the date, and the definition is minute-of-week, so a check over the definition alone is impossible. The check does not depend on whether the occurrence has bars.
- **Not before download.** The data range is known only after download, and a pre-flight over all dates would reject dates that are not in the data. Consequence: the base download completes, then the session export fails with exit 1 (3.7).
- **Only S and E raise.** Grid points never raise (see R-a).
- **Failure policy (decision D3, open question O2):** the first failing symbol aborts the session export. `SessionError` propagates out of `export_sessions`. No file is written for that symbol; files for earlier symbols stay.

### 3.6 Output and metadata (decisions D4 and D5)

- **Index:** UTC naive, the same convention as base data (`downloader.py:353-380`, `README.md:181` "Bar timestamp (UTC)"). Bar-END stamps as before.
- **`exchange_timezone` keeps its value:** the exchange time zone that defines the session wall clock, not the index zone.
- **`session_source` is kept** (`file` or `custom`).
- **No `index_timezone` key (YAGNI).** The index now uses the base-data convention, which base files encode with no metadata key. No legacy session files exist (2.4). A new key would create a second convention that can drift.
- **Documentation:** docstrings of `export_sessions` and `_write_session_parquet`, plus the supersession note in SESSIONS_PLAN 3.5.
- **Reader impact:** `exchange_timezone` no longer implies a local index. Readers treat the index as UTC.

### 3.7 CLI (`cli.py:677-693`)

Around the call at line 692, add `except SessionError as e: logger.error(str(e)); return 1` (import `SessionError` from `.sessions`). This sits before the generic handler at line 697, so there is no traceback and no "Unexpected error" message. Exit code 1. The base download is already complete.

### 3.8 Worked examples (exact UTC; primitives verified in 2.3)

Notation: `wall -> physical` lists the instants each wall grid point maps to.

**(a) Fall-back, repeated hour.** `S = 2024-11-03 00:00`, `E = 03:00` (local, CDT start), `N = 60`.
- Wall grid 00:00, 01:00, 02:00, 03:00. Physical: 00:00 to 05:00; 01:00 to 06:00 and 07:00; 02:00 to 08:00; 03:00 to 09:00.
- T = 07:00 (equals the fold-1 instant of 01:00).
- Edges 05:00, 06:00, 07:00, 08:00, 09:00 UTC. Buckets `(06,07]` (first pass 01:00-02:00 CDT), `(07,08]` (second pass 01:00-02:00 CST), `(08,09]`.
- Output stamps: `06:00`, `07:00`, `08:00`, `09:00` UTC.

**(a2) Same day, `N = 50`.** Wall grid 00:00, 00:50, 01:40, 02:30, 03:00.
- Edges: 05:00, 05:50, 06:40, 07:00 (T), 07:40, 08:30, 09:00 UTC.
- Bars stamped 06:30, 06:50, 07:10, 07:50 UTC map to stamps 06:40, 07:00, 07:40, 08:30 (four distinct buckets).

**(b) Spring-forward, skipped hour.** `S = 2024-03-10 00:00`, `E = 05:00`, `N = 60`.
- Wall grid 00:00, 01:00, 02:00 (skipped: no instant), 03:00, 04:00, 05:00.
- Physical: 06:00, 07:00, [none], 08:00, 09:00, 10:00 UTC. No split (R-b).
- Bucket `(07:00, 08:00]` is 60 physical minutes and spans the skipped hour. A bar stamped 07:30 UTC goes to stamp 08:00 (03:00 CDT).
- Output stamps 07, 08, 09, 10 UTC, i.e. 01:00 CST, 03:00, 04:00, 05:00 CDT when rendered back. No stamp is a wall time in 02:00-02:59.

**(b2) Spring, `N = 50`, same S and E.** Wall grid 00:00, 00:50, 01:40, [02:30 skipped], 03:20, 04:10, 05:00. Edges 06:00, 06:50, 07:40, 08:20, 09:10, 10:00 UTC. The bucket `(07:40, 08:20]` is 40 physical minutes.

**(c) 19:00-13:20, days omitted, `N = 50`, DST Sundays (no transition inside).**
- Sunday 2024-03-10 occurrence: `S = 2024-03-11 00:00 UTC` (19:00 CDT), `E = 2024-03-11 18:20 UTC` (13:20 CDT). 22 full buckets. Last edge 18:20 UTC. No split.
- Sunday 2024-11-03 occurrence: `S = 2024-11-04 01:00 UTC` (19:00 CST), `E = 2024-11-04 19:20 UTC`. 22 full buckets. No split.

**(c-split) Overnight across the Sunday transition.** `days = (sun,)`, `00:00-13:20`, `N = 60`, occurrence 2024-11-03.
- `S = 05:00 UTC` (00:00 CDT), `E = 19:20 UTC` (13:20 CST). Wall grid 00:00 to 13:00 plus E=13:20.
- T = 07:00. Edges 05:00, 06:00, 07:00, 08:00, ..., 19:00, 19:20 UTC.
- Stamps 06:00, 07:00, 08:00, ..., 19:00, 19:20 UTC. The last bucket is the partial 13:00-13:20 bucket.

**(d) Base data and output stamps.** Base data is UTC naive; `@S` is unique and monotonic (2.4). Output stamps must be strictly increasing and unique across both transitions (synthetic series, section 4d).

## 4. DST acceptance cases (explicit; all synthetic, in `tests/test_session_dst.py`)

- **(a) Fall-back repeated hour.** Case 3.8(a) and (a2): all edges match. Bars stamped 06:30, 06:50, 07:10, 07:50 UTC give four distinct stamps. Invariant checked on every output bucket: its UTC interval `(lo, hi]` lies entirely at or before 07:00 UTC (first pass) or entirely after 07:00 UTC (second pass). No bucket crosses the transition instant, so no bucket holds bars from both passes.
- **(b) Spring-forward skipped hour.** Case 3.8(b) and (b2): no output stamp renders as a wall time in 02:00-02:59 CST. The grid stays anchored at S (edges are the wall grid mapped to UTC; the skipped points are simply absent). A bar at 07:30 UTC maps to 08:00.
- **(c) 19:00-13:20 across DST dates.** Case 3.8(c): 22 buckets, last edge exact, no split on 2024-03-10 and 2024-11-03. Case 3.8(c-split): the Sunday `00:00-13:20` session across the fall-back, with the split edge present.
- **(d) Stamp integrity.** Synthetic 1-minute UTC series covering 2024-03-08 to 2024-03-12 and 2024-11-01 to 2024-11-05 (no weekend gaps needed). Export with `N = 50` and `N = 60`. Assert `index.is_unique` and `index.is_monotonic_increasing` for each result. Assert that `storage.load` output has no duplicate stamps (UTC input).
- **(e) Boundaries.**
  - Start `01:30` on 2024-11-03: `SessionError` naming `@S` and `01:30`.
  - End `02:30` on 2024-03-10: `SessionError` naming `02:30`.
  - Start `02:00` on 2024-11-03: accepted (unambiguous CST).
  - End `03:00` on 2024-03-10: accepted (CDT).
  - The error fires even when the occurrence has no bars. The test needs bars on 2024-11-02 and 2024-11-04 (inside the expansion range) but none inside `[Nov 3 01:30, 03:00]`.
  - Grid points in the skipped hour do not raise.

## 5. Work breakdown

Role: `implementer` = narrow and mechanical; `subagent_general` = needs judgement. TDD: every red test subtask runs first, then the implementation subtask that makes it green.

### STEP 0: Baseline (before any code change)

**0.1** Snapshot the current output. Role: implementer. Input: `data/@S_index_1_1min.parquet`; the current (old) `export_sessions`; a fake storage object (same shape as `_FakeStorage`, `tests/test_session_resolution.py:431-443`) with `data_dir = %TEMP%\sess_baseline`. Tz `America/Chicago` passed explicitly. Configs: custom `19:00-13:20` with `N = 50` and `N = 60`; `docs/example_data/Sessions/24 Hour.cst` with `N = 50` and `N = 60`. Output: 4 files in `%TEMP%\sess_baseline`, never under the repo `data/`. Deps: none. Acceptance: 4 files; row counts reported.

### STEP 1: Red tests

**1.1** Flip the expectations in `tests/test_session_resolution.py` listed in section 2.6. Change lines 357-373, 387-401, 446-459, and 511-536 to UTC. Rename the function at 357 to `test_export_index_is_utc_across_cst_to_cdt`, and the function at 376 to `test_export_parquet_metadata_marks_exchange_timezone_and_custom_source` (assertions unchanged). Rewrite `test_export_each_symbol_uses_its_own_timezone` (467-484) as follows. Session `00:00-06:00`, `N = 60`, days omitted, bars stamped 05:30 and 06:30 UTC on Sunday 2024-03-10. Chicago output is exactly `[07:00]` (bar 05:30 is before S = 06:00 UTC). New York output is exactly `[06:00, 07:00]`. Role: implementer. Input: section 2.6, section 3.8, section 3.4. Output: `tests/test_session_resolution.py` (edited). Deps: none. Acceptance: the edited tests fail against the old code for index reasons; no other test in the file changes.

**1.2** Change the helper in `tests/test_session_resample.py:54-58`. `_resample(df_local, occurrences, bar_minutes)` converts local stamps (`datetime` column or index) to UTC with `TEST_TZ = "America/Chicago"`, calls `resample_occurrences(df_utc, occurrences, bar_minutes, TEST_TZ)`, and renders the output index back to naive local. The output index name stays `datetime`. Expectations are unchanged. Role: implementer. Input: the helper at `tests/test_session_resample.py:54-58`; the new signature in section 3.4. Output: `tests/test_session_resample.py` (edited, helper only). Deps: none. Acceptance: the helper is the only change; all tests in the file fail red (TypeError) until 2.2 and pass after it with no expectation edits.

**1.3** New file `tests/test_session_dst.py`. Role: subagent_general. Input: sections 3.2-3.4 (signatures), 3.8 (exact numbers), section 4 (a-e), section 2.3 (pandas facts). Content: exact edge lists for 3.8(a), (a2), (b), (b2), (c), (c-split); `boundary_utc` raise and accept cases with message checks; `repeat_instant_utc` returns `07:00 UTC` for the fall-back window and `None` for the spring window and the Sunday 19:00-13:20 window; `resample_occurrences` bar tests (distinct passes, four stamps, 07:30 to 08:00, no wall 02:xx stamp); export-level checks through `export_sessions` with a fake storage (section 4d, e). Acceptance: every test fails (ImportError, AttributeError, or TypeError) before 2.1 and 2.2.

**1.4** Add a case to `tests/test_session_integration.py`: `export_sessions` raises `SessionError` (mocked). Expected: `run_download` returns 1, the error is logged, and `download_all` was called once. Role: implementer. Input: section 3.7; `tests/test_session_integration.py`. Output: `tests/test_session_integration.py` (edited). Deps: none. Acceptance: red until 2.4.

### STEP 2: Core implementation

**2.1** Add `boundary_utc`, `repeat_instant_utc`, and `occurrence_edges_utc` to `tradestation/session_resample.py` (section 3.3 steps 1-5; section 3.4). Role: subagent_general. Input: 1.3 tests; sections 3.2-3.4. Output: `tradestation/session_resample.py` (edited). Deps: 1.3. Acceptance: the edge and boundary tests in `tests/test_session_dst.py` pass.

**2.2** Replace `resample_occurrences` with the UTC version (section 3.3 step 6; section 3.4); remove the `convert_df_timezone` import. Role: implementer (algorithm given in full). Input: 2.1 output; section 3.4. Output: `tradestation/session_resample.py` (edited). Deps: 2.1, 1.2. Acceptance: all of `tests/test_session_resample.py` passes with the 1.2 helper and no expectation edits; the resample-level tests in `test_session_dst.py` pass.

**2.3** Update `export_sessions` (UTC index input; local range via two scalar conversions; `SessionError` wrapped with the symbol name) and the docstrings (index UTC; `exchange_timezone` meaning). Role: implementer. Input: section 3.4, 3.5, 3.6. Output: `tradestation/session_resample.py` (edited). Deps: 2.2, 1.1. Acceptance: all of `tests/test_session_resolution.py` passes (the 1.1 edits included), and the export-level tests in `tests/test_session_dst.py` pass.

**2.4** Add the `SessionError` handler around the export call in `tradestation/cli.py` (around line 692; section 3.7). Role: implementer. Input: section 3.7; `cli.py:677-699`. Output: `tradestation/cli.py` (edited). Deps: 1.4. Acceptance: 1.4 passes; `tests/test_cli.py` still passes.

### STEP 3: Docs

**3.1** Add a supersession note at the top of `docs/plans/SESSIONS_PLAN.md` (file later removed as superseded), with one-line pointers at 3.1 (output timestamp), 3.2 (`resample_occurrences` signature), 3.5 (Parquet paragraph), R2 and R7. Do not rewrite history. Role: implementer. Input: this plan, section 1. Output: `docs/plans/SESSIONS_PLAN.md` (edited; file later removed). Deps: 2.3. Acceptance: the note exists; no other content changes. No README change is needed: the README has no session section, and README:181 already documents UTC bar stamps.

### STEP 4: Automated verification

**4.1** Run `PYTHONIOENCODING=utf-8 python -m pytest -q` and `ruff check` on touched files. Role: implementer. Input: the touched files listed in section 6 (`tradestation/session_resample.py`, `tradestation/cli.py`, `tests/test_session_dst.py`, `tests/test_session_resolution.py`, `tests/test_session_resample.py`, `tests/test_session_integration.py`). Output: none (verification only; results reported). Deps: 3.1, 2.4. Acceptance: only the 11 pre-existing failures (section 6); ruff clean on touched files.

### STEP 5: Live verification (local data only; no API; scratch output only)

**5.1** Regression equality on the four baseline configs (acceptance C and A/B). Role: implementer. Input: the 0.1 snapshots; new code; tz `America/Chicago` passed explicitly. Action: rerun the same four configs into `%TEMP%\sess_new`. For each pair, convert the baseline local stamps to UTC with `tz_localize("America/Chicago", ambiguous="raise", nonexistent="raise")`, which must succeed (no DST-hour stamps, 2.4). Compare the new index with the converted baseline index, and the OHLCV values. Render the new index to local wall clock and report: acceptance C at 50 min (`19:50, 20:40, 21:30, 22:20, 23:10, 00:00, 00:50, ..., 13:20`); acceptance A (`23:20, 00:00, 00:50`, `13:20` followed by `19:10`); acceptance B (`14:00` followed by `20:00`). Expected: identical, because no occurrence in the data contains a transition (2.5). Deps: 0.1, 4.1. Acceptance: all four pairs equal; rendered examples match.

**5.2** Boundary live check. Role: implementer. Input: `data/@S_index_1_1min.parquet`; tz `America/Chicago`; scratch dir `%TEMP%\sess_new`. Output: none (verification only; no file written under `%TEMP%\sess_new`). Action: with `@S` data and tz `America/Chicago`, run custom `start 01:30 end 03:00 N=50` and custom `start 00:00 end 02:30 N=50`. Expected: `SessionError` messages beginning `@S:` and naming `2024-11-03 01:30` and `2024-03-10 02:30`, with no file written under `%TEMP%\sess_new`. Deps: 4.1. Acceptance: both raise as expected; no file written.

**5.3** DST evidence report. Role: implementer. Input: `data/@S_index_1_1min.parquet`; the scan spec in section 2.4. Output: none (verification only; report line). Action: rerun the 2.4 scan for `@S` (repeated and skipped hour, 2007-2026) and report the count. Expected: 0. State explicitly that the live data cannot show a fall-back split, and that the proof is 1.3 plus 5.1. Deps: none. Acceptance: report line with the count.

**5.4** Performance. Role: implementer. Input: `data/@S_index_1_1min.parquet` (year 2024); `docs/example_data/Sessions/24 Hour.cst`. Output: none (verification only; timings reported). Action: time `export_sessions` on the year 2024 of `@S`: custom `19:00-13:20` with `N = 50` and `N = 60`, and `24 Hour.cst` with `N = 50`. Target: about 1 s per year (SESSIONS_PLAN section 6 and the brief). Deps: 4.1. Acceptance: timings reported. If above 2 s, report the likely cost (per-occurrence edge construction, about 313 occurrences per year) and propose caching offsets per tz; do not optimise in this iteration.

## 6. Verification plan

- **Full pytest:** `PYTHONIOENCODING=utf-8 python -m pytest -q`. Only these 11 pre-existing failures are allowed: `tests/test_csv_export.py` (x5), `tests/test_csv_export_up_down.py` (x5), `tests/test_orders.py::TestOrderNormalization::test_iso_strings_become_tz_naive_utc_datetime`. Any other failure blocks.
- **Ruff:** `ruff check` on `tradestation/session_resample.py`, `tradestation/cli.py`, `tests/test_session_dst.py`, `tests/test_session_resolution.py`, `tests/test_session_resample.py`, `tests/test_session_integration.py`. Line length 100.
- **Live (no API; scratch dirs only):** 5.1 to 5.4.
- **Not verifiable by agents:** TradeStation Desktop behaviour on DST days. No reference exists for it; examples A-C are the only references, and they are checked outside DST days.

## 7. Risks and open questions

**Decisions made in this plan (the user may override; none were fixed by the brief)**

| # | Decision | Reason |
|---|---|---|
| D1 | Split at fall-back transitions only; not at spring-forward (3.2 R-b). Dropping skipped-hour grid points makes the adjacent wall-clock buckets merge into one physical UTC bucket on spring-forward days. | Spring-forward has no duplicate wall times; a split would create a stub bucket with no wall-clock counterpart. |
| D2 | Repeated-hour grid points map to both folds; skipped-hour points are dropped (3.2 R-a). | A single-fold mapping merges the two passes (3.2 counter-example). |
| D3 | Boundary check per occurrence, inside `occurrence_edges_utc`, run for every occurrence in range; post-download; first failing symbol aborts the export; exit 1 (3.5). | The check depends on the date, so it cannot run on the definition alone. Pre-download checking would need the data range. |
| D4 | No `index_timezone` metadata key (3.6). | The index matches base-data convention, which has no key; no legacy files; a second convention would drift. |
| D5 | `exchange_timezone` keeps the exchange (source) time zone meaning (3.6). | Avoids changing the meaning of an existing key; the index zone is documented as UTC. |
| D6 | Brief case (c) cannot cross a transition for Sunday-to-Friday 19:00-13:20 occurrences (2.5). It is tested as a no-split check plus a Sunday `00:00-13:20` split case (3.8). | Sunday 02:00 lies in the Saturday-13:20 to Sunday-19:00 gap. |

**Open questions (non-blocking)**

- **O1.** Confirm D1 and D2 when a TradeStation Desktop DST reference exists. The user's examples A-C are unaffected (no DST days).
- **O2.** Failure policy: abort the whole session export on the first ambiguous boundary (plan), or skip that symbol and continue? Plan: abort, exit 1.

**Risks**

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R-A | `convert_df_timezone` silently merges the repeated hour (`metadata.py:64,70`). It is still used by `csv_export.py:189` (CSV and TS-CSV output). | CSV output on DST-hour bars would merge. Latent: 0 bars in DST hours in current data (2.4). | Out of scope here; record as a follow-up for CSV exports. Update: only the TS CSV `local` basis uses it now; TS CSV defaults to exchange-local (`ts_csv_time_basis`); `utc` remains available, see `CSV_DST_FIX_PLAN.md`. |
| R-B | Assumes minute-aligned offset changes and at most one offset change per occurrence (occurrences are at most one week). | Wrong edges only if a zone breaks these rules. | Docstring assumption in `repeat_instant_utc`; EXCHANGE_TIMEZONES zones satisfy it. |
| R-C | A boundary in the DST hour fails the whole symbol's session export on that date (e.g. a 02:30 start). | Export failure by design. | Documented; the user's rule. |
| R-D | Performance (5.4). | Possible slowdown from per-occurrence localisation. | Measured in 5.4; caching is the fallback. |
| R-E | Readers may assume `exchange_timezone` means a local index. | Misread of old assumptions. | 3.6 documentation; no legacy files exist. |
| R-F | Synthetic-only proof of the DST split, because local data has no DST-hour bars (2.4). | Live data cannot show it. | Section 4 synthetic set; 5.1 regression equality. |

## 8. Status checklist

- [ ] 0.1 Baseline snapshot of current output (scratch, outside repo)
- [ ] 1.1 Flip local-time expectations in `tests/test_session_resolution.py` (red)
- [ ] 1.2 Resampler helper converts local to UTC in `tests/test_session_resample.py` (red)
- [ ] 1.3 New `tests/test_session_dst.py`: DST acceptance (a-d) and boundary (e) (red)
- [ ] 1.4 Integration: `SessionError` from export returns 1 (red)
- [ ] 2.1 `boundary_utc`, `repeat_instant_utc`, `occurrence_edges_utc` (green for edge tests)
- [ ] 2.2 `resample_occurrences` on UTC bars with `tz` (green for resampler tests)
- [ ] 2.3 `export_sessions`: UTC index, symbol-wrapped `SessionError` (green for export tests)
- [ ] 2.4 `cli.py` handler for export `SessionError` (green for 1.4)
- [ ] 3.1 Supersession note in `SESSIONS_PLAN.md` (file later removed)
- [ ] 4.1 Full pytest (only 11 pre-existing failures) and ruff on touched files
- [ ] 5.1 Regression equality, 4 configs, vs baseline (UTC-converted), plus A/B/C rendered
- [ ] 5.2 Boundary live check (`@S`, 2024-11-03 01:30 and 2024-03-10 02:30)
- [ ] 5.3 DST evidence report (0 bars in DST hours on `@S`)
- [ ] 5.4 Performance timings (one year, 2024)
