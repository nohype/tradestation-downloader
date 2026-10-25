# Interval-Keyed Storage Plan (`--interval N` must not write the 1-minute store)

Status: completed; implemented in this change set (see git log). Owner: PM. Planner: subagent (this document is the only deliverable).
Source: docs audit. PM decision: fix in this round.

## 1. Goal and scope

**Goal.** Bars of different bar sizes (and units) never share a stored file. The 1-minute store keeps its current names and content. `--interval N` (N > 1) writes its own N-minute store; incremental update and `--full` use only that store. Session export and every other 1-minute reader always read the 1-minute store.

**In scope:** storage naming and keying (`tradestation/storage.py`), downloader wiring (`downloader.py`), CLI guard and pinning (`cli.py`), 1-minute readers pinned (`csv_export.py`, `metadata.py`), unit validation (`models.py`, `config.py`), docs (README, CLAUDE.md, config template), tests, scratch live checks.

**Out of scope:** API request logic (`_api_request`, `_calc_barsback`), session output naming and resampling (SESSIONS_PLAN, SESSIONS_UTC_PLAN), CSV/TS-CSV output for N > 1 (rejected, see D3 and O1), automatic repair of contaminated stores (D6).

## 2. Problem statement and evidence

### 2.1 Audit claim: verified, and wider than stated

- **Names carry no interval.** Single: `storage.py:131` `return self.data_dir / f"{folder}_1min.parquet"`. Daily: partition path `storage.py:162-170` (`{folder}/year=.../{folder}.parquet`). Monthly: `storage.py:276-282`. The folder comes from `_get_symbol_folder` (`storage.py:56-58`, `symbol_folder` at `41-43`), which takes no interval.
- **The interval never reaches storage.** `downloader.py:85-90` calls `create_storage(...)` without an interval. `StorageBackend.__init__` (`storage.py:49-54`) has no interval parameter. The interval and unit reach only the API: `downloader.py:307-312` (`"interval": self.config.interval`, `"unit": self.config.unit`).
- **Same-stamp rows are replaced.** Base `append` (`storage.py:121-123`) and partition merges (`storage.py:258-260`, `370-372`) use `drop_duplicates(subset=["datetime"], keep="last")`. A bar at an existing stamp overwrites the stored bar.
- **Incremental start reads the store regardless of interval.** `downloader.py:217` `get_last_timestamp(symbol)`; `downloader.py:222` re-fetches that last bar; `downloader.py:250` appends.
- **`--full`** returns the configured start date (`downloader.py:214-215`) and then appends the same way.

### 2.2 Synthetic reproduction (real downloader and storage code; no API)

Script (outside the repo): `C:\Users\jweiss\AppData\Local\Temp\interval_repro\repro_interval.py`. It calls the real `TradeStationDownloader.download_symbol` and the real storage backends. Only `_fetch_bars` is stubbed: it returns 1-minute bars 09:00-10:59 (close 100) or 5-minute bars 09:00-10:30 (close 200), filtered by the start date the downloader computed. The source of each stored row is read from its close value.

| Scenario | single | daily | monthly |
|---|---|---|---|
| A0: 1-min store, 09:00-10:00 (61 rows) | 61 x 1min | 61 x 1min | 61 x 1min |
| A1: `--interval 5 --full` over A0 | 67 rows: 48 x 1min + 19 x 5min. 13 stamps (09:00, 09:05 ... 10:00) overwritten by 5-min values; 6 new 5-min stamps (10:05-10:30) | identical | identical |
| B1: `--interval 5` incremental over A0 | start = 10:00 (last 1-min bar, plus the re-fetch rule). 10:00 overwritten. 67 rows = 60 x 1min + 7 x 5min | identical | identical |
| C1: `--interval 5 --full`, no prior store | 19 rows, all 5-min, under the 1-minute name | identical | identical |
| C2: `--interval 1` incremental over C1 | start = 10:30 (last 5-min bar). 30 x 1min appended; 10:30 overwritten. 48 rows = 30 x 1min + 18 x 5min. 1-min history 09:00-10:29 is never stored as 1-min | identical | identical |
| A2: `--interval 1 --full` over A1 (recovery) | 120 rows, all 1min | identical | identical |

File names observed: single `@S_index_1_1min.parquet`; daily `@S_index_1/year=2024/month=01/day=02/@S_index_1.parquet`; monthly `@S_index_1/year_month=2024-01/data-0.parquet`.

**Conclusion (confirmed):** the bars mix (A1, B1, C2), 1-min bars are overwritten by 5-min bars at equal stamps (A1, B1), and the incremental start is set by the other interval's last bar (B1, C2). The behaviour is identical in all three formats. `list_symbols` cannot tell the bar sizes apart.

### 2.3 Behaviour matrix (all three formats)

| Mode | Behaviour | Evidence |
|---|---|---|
| Incremental, N > 1 | Starts after the last stored bar of any interval; re-fetches that bar and overwrites it | `downloader.py:217-222`, `storage.py:121-123` |
| `--full`, N > 1 | Writes N-min bars over 1-min bars at equal stamps (keep-last) | `storage.py:122`, `:259` |
| `--interval 1` after an N run | Starts after the last N-min stamp; earlier history is never stored as 1-min | C2 |
| Session export (needs interval 1) | `storage.load` reads the shared file, which may now hold N-min bars | `session_resample.py:167`; storage from `cli.py:689-694` |

The session guard (`cli.py:659-662`) checks only `config.interval`, not the file contents. A contaminated store passes it silently.

### 2.4 Other readers and related collisions (code evidence)

- **Plain-text names have no interval:** `csv_export.py:118` `{symbol}.txt`, `csv_export.py:192` `{symbol}_ts.txt`, in `csv_export.py:87` `data_dir.parent / "plain_data"`. A `--csv` or `--ts-csv` run with `--interval 5` overwrites the 1-min files.
- **Standalone readers take the interval from config:** `csv_export.py:48` (`create_storage`) and `metadata.py:290`. With `interval: 5` in config.yaml they would read N-min data as "the" store.
- **Minute-of-day assumptions:** `metadata.py:217-259` (`derive_sessions`) and `attributes_ini.py:201-236` derive session times assuming 1-min bars.
- **Listing:** single globs `*_1min.parquet` (`storage.py:147-149`). Daily and monthly list every folder with `year=` or `year_month=` children (`storage.py:198-204`, `:310-316`). A folder `@S_index_1_5min` would be listed as the symbol `@S_index_1_5min`.
- **`unit` is in no name:** `config.py:173` reads `unit` with no validation; `downloader.py:308-309` sends it. `unit: "Daily"` writes daily bars into the 1-min store by the same mechanism (code evidence; not separately reproduced).
- **Known limitation, already documented:** `README.md:223` and `CLAUDE.md:182` say to use a separate `data_dir` per interval. That workaround keeps working after the fix.

### 2.5 Existing tests

No test pins the collision. `tests/test_storage.py` has no interval case and no `_1min` name assertion. Session output names (`tests/test_session_resolution.py:363, 412, 454`) are unaffected. The session interval rule is tested at `tests/test_session_config_cli.py:441-478`, and interval validation at `tests/test_config.py:131-160`. `tests/test_downloader_volume_fields.py` covers columns only. Nothing checks that `--interval` reaches storage.

## 3. Root cause and decided design

**Root cause.** A stored row's identity is only (symbol, timestamp). The bar size and unit that produced it are in no path, yet the downloader assumes the store holds the bar size currently requested.

### 3.1 Options

| Option | Result | Decision |
|---|---|---|
| A. Key stores by (interval, unit): separate files and folders for non-base keys | Fixes mixing, overwriting and the start date. Base names unchanged | **Chosen** |
| B. `--interval N` never writes a store (API and output only) | No store for N, so no incremental for N; CSV becomes the only output. Breaks the parquet path shown in `README.md:81` | Rejected |
| C. One store with an interval column | Same-stamp collisions remain (keep-last on timestamp); the 1-min file changes shape; existing files need rewriting | Rejected |
| D. Keep the docs warning only | Default `--interval 5` still overwrites 1-min bars silently | Rejected |

Why A: the change is confined to naming and the constructor. The existing `_get_download_start` and `append` logic becomes correct without edits, because each store holds one bar size. Clean 1-minute files stay where they are.

### 3.2 Naming (exact)

`bar_tag(interval, unit)` = `"{N}min"` when unit is `Minute` (so `1min` for the base), otherwise `"{N}{unit.lower()}"` (`1daily`, `2weekly`, `1monthly`). Valid units: `Minute`, `Daily`, `Weekly`, `Monthly` (`models.VALID_UNITS`).

`store_folder(symbol, datetime_index, interval, unit)` = `symbol_folder(...)` for the base key, otherwise `f"{symbol_folder(...)}_{tag}"`.

| Store | Base (interval 1, Minute): unchanged | N-min (`--interval 5`) | Unit Daily, interval 1 |
|---|---|---|---|
| single | `@S_index_1_1min.parquet` | `@S_index_1_5min.parquet` | `@S_index_1_1daily.parquet` |
| daily | `@S_index_1/year=2024/month=01/day=02/@S_index_1.parquet` | `@S_index_1_5min/year=2024/month=01/day=02/@S_index_1_5min.parquet` | `@S_index_1_1daily/...` (same pattern) |
| monthly | `@S_index_1/year_month=2024-01/data-0.parquet` | `@S_index_1_5min/year_month=2024-01/data-0.parquet` | `@S_index_1_1daily/...` (same pattern) |
| no datetime index | `@S_1min.parquet`, `@S/...` | `@S_5min.parquet`, `@S_5min/...` | `@S_1daily.parquet`, `@S_1daily/...` |

Consistency: `{folder}_{N}min` matches the session output `{folder}_{N}min_{session}.parquet` (`session_resample.py:136`). The two cannot collide: a session file always has `_<session>` after `Nmin` and before `.parquet`. The single layout keeps the `_1min` tag for the base, as it does today. Daily and monthly add the tag to the folder only for non-base keys, because their legacy layout has no tag.

### 3.3 Storage API (`tradestation/storage.py`)

- `StorageBackend.__init__(data_dir, compression="zstd", datetime_index=True, interval=1, unit="Minute")` stores `self.interval` and `self.unit`.
- `_get_symbol_folder(symbol)` returns `store_folder(...)`. Daily and monthly paths (`storage.py:159-170`, `:273-282`) follow automatically.
- `SingleFileStorage._get_filepath` (`storage.py:129-131`): `data_dir / f"{symbol_folder(...)}_{bar_tag(...)}.parquet"`.
- `list_symbols` returns only symbols of this backend's tag. Single globs `*_{tag}.parquet` (replaces the hard-coded `*_1min.parquet` at `storage.py:148`). Daily and monthly list only folders whose tag suffix matches this backend. For the base, folders with an interval suffix (`_\d+(min|daily|weekly|monthly)$`) are excluded.
- `create_storage(storage_format, data_dir, compression, datetime_index, interval=1, unit="Minute")` (`storage.py:389-396`).

### 3.4 Incremental and `--full` per interval (`tradestation/downloader.py`)

- `_get_download_start` (`downloader.py:206-222`) is unchanged. `get_last_timestamp` now reads the N-min store because `downloader.py:85-90` passes `interval=config.interval, unit=config.unit`.
- The last-bar re-fetch (`downloader.py:222`) applies within the N-min store only.
- `--full` writes only the N-min store. The 1-min store is not opened.
- Defensive check in `download_all` (`downloader.py:98-130`): raise `ConfigurationError` if plain-text output is requested while (interval, unit) != (1, Minute). The CLI guard (3.6) is the user-facing check.

### 3.5 Session export input

- Session still needs interval 1 (`cli.py:659-662`, unchanged). The storage created at `cli.py:689-694` gets `interval=1` explicitly. This is defence in depth, since `config.interval` is already 1 there.
- `export_sessions` (`session_resample.py:151-192`) is unchanged. `storage.load` reads `@S_index_1_1min.parquet`, or the base partition folder, exactly as today. Session output names (`session_resample.py:132-136`) are unchanged.
- Result: session export can only read the 1-minute store. N-min files are ignored by construction.

### 3.6 Plain-text outputs (CSV, TS-CSV, attributes.ini)

**Decision D3.** CSV and TS-CSV are rejected when (interval, unit) != (1, Minute). The check runs after the interval override (`cli.py:643-645`), before the downloader is constructed, with exit 1. Reason: `plain_data` names (`csv_export.py:118, 192`) and `attributes.ini` rows have no interval, so output would overwrite the 1-min files. This follows the session guard pattern (`cli.py:621-625`). It applies to `--csv`, `--ts-csv`, and `output_formats` from config.yaml. Standalone `--export-csv` and `--export-ts-csv` (`cli.py:574-578`) read the base store, because `csv_export.py:48` pins `interval=1`.

### 3.7 Metadata and attributes

**Decision D4.** `metadata.py:290` pins `interval=1`. `metadata.json` and the `attributes.ini` derivation describe the 1-min store only (`metadata.py:217-259`, `attributes_ini.py:201-236` assume 1-min bars). `--metadata` with `interval: 5` in config.yaml still reads the base store.

### 3.8 Unit validation

**Decision D5.** `models.DownloadConfig.__post_init__` (`models.py:127-134`) and `config.py:153-175` validate `unit in VALID_UNITS`. `ConfigurationError` in config, `ValueError` in the model. Reason: unit becomes part of a file name, so it must come from a fixed safe set. Default stays `Minute` (`config.py:173`); only unknown values are newly rejected.

## 4. Backward compatibility and migration

### 4.1 Clean installs and clean 1-minute stores: nothing changes

- (interval 1, Minute) gives the same names as today: single `_1min.parquet` (`storage.py:131`), and daily and monthly folders with no tag. `store_folder` returns the base for the base key; tests in 1.1 assert these exact paths.
- `list_symbols` for base stores returns the same symbols (1.1).
- Session output names are unchanged (`session_resample.py:136`).
- README examples that read the base file (`README.md:395`, `:480-482`) stay valid.
- No migration script is needed for clean stores. Checked by 5.2 (sha256 of the copied base file before and after).

### 4.2 Contaminated stores (users who ran `--interval N` or `unit != Minute` into the default `data_dir`)

The fix does not repair a file already written. The repair is evidenced by scenario A2: a 1-minute `--full` (interval 1, Minute, same `data_dir`) rewrites every 1-min stamp, and the result is 120 of 120 rows at 1min.

Documented procedure (README, 3.1): (1) back up the base file or folders; (2) confirm `interval: 1` and `unit: Minute` in config; (3) run `tradestation-download --full`.

Residual: stamps the 1-min API does not return (history older than 1-min depth, or the last incomplete bar dropped at `downloader.py:296`) keep their contaminated values. A 5-min bar at a given stamp cannot be told apart from a 1-min bar, so there is no automatic detection (R-2).

## 5. Work breakdown

Role: `implementer` = narrow and mechanical; `subagent_general` = needs judgement. TDD: each red test subtask runs first, then the implementation subtask that makes it green. Scratch outputs go under `%TEMP%\interval_fix\` or `%TEMP%\interval_live\`, never under the repo `data/`.

### STEP 0: Baseline (before any code change)

**0.1** Full pytest on the current tree. Role: implementer. Input: repo as is. Output: `%TEMP%\interval_fix\baseline_pytest.txt` (scratch). Deps: none. Acceptance: only the 11 known failures (section 6); list saved for diffing in 4.1.

**0.2** Pre-fix snapshot on a copy of real data. Role: implementer. Input: `data/@S_index_1_1min.parquet` (read and copy only). Action: copy it to `%TEMP%\interval_live\pre\data\`; record its sha256; run a custom session `19:00-13:20`, N = 50, tz `America/Chicago` through `export_sessions` into the same scratch dir; record the output sha256 and `list_symbols`. Output: scratch files only. Deps: none. Acceptance: hashes and row counts recorded. If SESSIONS_UTC_PLAN lands first, re-take this snapshot on that tree (R-1).

### STEP 1: Red tests

**1.1** New `tests/test_storage_interval.py`. Role: subagent_general. Input: sections 3.2-3.3, 4.1. Content: (a) the exact paths in the 3.2 table for base, N = 5, Daily, and no datetime index, for each format; (b) isolation: a base backend and a 5-min backend on one `data_dir`; each loads only its own bars, both files exist, and the base file bytes are unchanged after the 5-min save; (c) `list_symbols` per tag: no interval folder or file leaks into the base listing, and the 5-min listing returns the symbol; (d) `get_last_timestamp` per backend; (e) `create_storage` accepts and forwards `interval` and `unit`. Output: `tests/test_storage_interval.py` (new). Deps: none. Acceptance: fails (ImportError or TypeError) before 2.1.

**1.2** New `tests/test_downloader_interval.py`. Role: subagent_general. Input: section 2.2 (stub `_fetch_bars` with `types.MethodType`), sections 3.4-3.5. Content: (a) interval 5 incremental passes the 5-min store's last stamp as start, not the base store's last stamp; (b) interval 5 `--full` leaves the base 1-min file byte-identical; (c) the 5-min file exists under the `_5min` name; (d) `download_all` with interval 5 and CSV output raises `ConfigurationError`; (e) session export with a base store and a 5-min store present gives the same output as with the base store alone. Output: `tests/test_downloader_interval.py` (new). Deps: none. Acceptance: red until 2.1-2.3.

**1.3** New `tests/test_interval_cli.py`. Role: implementer. Input: sections 3.6-3.8; the `_args` and monkeypatch pattern in `tests/test_session_config_cli.py:441-478`. Content: (a) `--interval 5 --csv` and `--ts-csv`, and config `output_formats: [csv]` with interval 5: return 1, `TradeStationDownloader` not constructed (monkeypatched to raise); (b) `--interval 5` with parquet output is accepted; (c) `run_metadata` and `run_export_csv` call `create_storage` with `interval=1` (captured kwargs); (d) unit `Daily` accepted, `Hourly` rejected with `ConfigurationError` (config) and `ValueError` (`DownloadConfig`). Output: `tests/test_interval_cli.py` (new). Deps: none. Acceptance: red until 2.2, 2.4, 2.5.

### STEP 2: Core implementation

**2.1** `tradestation/storage.py`: `bar_tag`, `store_folder`, backend `interval` and `unit`, single path and listing, daily and monthly listing filter, `create_storage` kwargs. Role: subagent_general. Input: sections 3.2-3.3; 1.1. Output: `tradestation/storage.py` (edited). Deps: 1.1. Acceptance: all of `tests/test_storage_interval.py` and `tests/test_storage.py` pass with no assertion edits.

**2.2** `tradestation/models.py`: `VALID_UNITS` and the unit check in `DownloadConfig.__post_init__` (`models.py:127-134`). Role: implementer. Input: section 3.8. Output: `tradestation/models.py` (edited). Deps: 1.3. Acceptance: the model case in 1.3(d) passes.

**2.3** `tradestation/downloader.py`: pass `interval=config.interval, unit=config.unit` at `downloader.py:85-90`; defensive plain-text check in `download_all` (`:98-130`). Role: implementer. Input: sections 3.4, 3.6. Output: `tradestation/downloader.py` (edited). Deps: 2.1, 1.2. Acceptance: 1.2 (a)-(e) pass.

**2.4** `tradestation/cli.py`: (a) the CSV and TS-CSV guard after the interval override (`cli.py:643-645`), next to the session guard, with exit 1; (b) the `--interval` help text (`cli.py:143-150`) states that N > 1 is a separate store; (c) `create_storage(..., interval=1)` at `cli.py:689-694`, with a comment. Role: subagent_general (guard placement depends on override order). Input: sections 3.5, 3.6; `cli.py:605-700`. Output: `tradestation/cli.py` (edited). Deps: 1.3, 2.3. Acceptance: 1.3(a)-(b) pass; `tests/test_session_config_cli.py` and `tests/test_session_integration.py` pass unchanged.

**2.5** `tradestation/csv_export.py:48` and `tradestation/metadata.py:290`: pass `interval=1`. Role: implementer. Input: section 3.7. Output: `tradestation/csv_export.py`, `tradestation/metadata.py` (edited). Deps: 2.1. Acceptance: 1.3(c) passes.

### STEP 3: Docs

**3.1** `README.md`: (a) lines 181-188 storage section: one paragraph with the tag rule (the tree example stays); (b) line 223 warning replaced: N > 1 writes a separate `_{N}min` store; `--interval N` never writes the 1-minute store; CSV and TS-CSV need interval 1; repair of a previously written store is `--full` at interval 1, after a backup; (c) line 81 example comment: `# writes @ES_index_1_5min.parquet (separate store)`. Role: implementer. Input: sections 3.2, 4.2. Output: `README.md` (edited). Deps: 2.4. Acceptance: only these lines change; the "`--interval` and file names" warning is gone.

**3.2** `CLAUDE.md`: storage table at lines 113-119 gains N-min rows and the tag rule; `symbol_folder()` mention (line 113) gains `store_folder()` and `bar_tag()`; the gotcha at line 182 is replaced with the same rule. Role: implementer. Input: section 3.2. Output: `CLAUDE.md` (edited). Deps: 2.1. Acceptance: only these lines change.

**3.3** `tradestation/config.py` `create_template_config` (lines 266-274): the `interval` comment states that N > 1 has its own store and that CSV and TS-CSV need interval 1; add one `_5min` example line to the storage comments (lines 271-273). Role: implementer. Input: section 3.2. Output: `tradestation/config.py` (edited). Deps: 2.2. Acceptance: the template still parses (`tests/test_config.py` passes).

### STEP 4: Automated verification

**4.1** `PYTHONIOENCODING=utf-8 python -m pytest -q` and `ruff check` on the touched files. Role: implementer. Input: `tradestation/storage.py`, `tradestation/downloader.py`, `tradestation/cli.py`, `tradestation/csv_export.py`, `tradestation/metadata.py`, `tradestation/models.py`, `tradestation/config.py`, `tests/test_storage_interval.py`, `tests/test_downloader_interval.py`, `tests/test_interval_cli.py`. Output: none (report only). Deps: 3.1-3.3. Acceptance: only the 11 known failures; no new failure against 0.1; ruff clean.

### STEP 5: Live verification (no API; scratch only)

**5.1** Synthetic repro after the fix. Role: implementer. Input: `repro_interval.py`. Action: the report must also load the N-min store (`interval=5`); the script's `report` (which reads the base store by default) needs that one-line extension. Run it. Expected: in A1 and B1 the base store keeps only its 1-min rows (A0 content: 61 rows, all `1min`), and the 5-min store under `_5min` holds 19 and 19 rows respectively. In B1 the 5-min store had no history, so the incremental run fetched from the configured start date; 7 is the number of bars fetched in 10:00-10:30 in the pre-fix behaviour. In C2 the base store holds only 1-min bars. Deps: 4.1. Acceptance: those counts; no file written under `D:\nohype-tradestation-downloader\data\`.

**5.2** Real data copy. Role: implementer. Input: `%TEMP%\interval_live\pre\data\` from 0.2. Action: (a) sha256 of the base file unchanged; (b) run the same session export and compare its sha256 with 0.2; (c) `list_symbols` returns `['@S']`; (d) `run_metadata` with a scratch config that has `interval: 5` writes into the scratch `data_dir` and reads the base store (compare to a run with `interval: 1`). Output: scratch only. Deps: 4.1. Acceptance: all hashes and outputs equal to 0.2 and to each other.

**5.3** CLI guard smoke (no API). Role: implementer. Input: a scratch `config.yaml` with dummy credentials. Action: `python tradestation_downloader.py --interval 5 --csv --config <scratch>` must exit 1 with the guard message, and must make no HTTP call (the guard returns before `TradeStationDownloader` is built). Do not run a parquet download, which would reach auth. Deps: 4.1. Acceptance: exit 1 and the guard message; no file written under `plain_data`.

## 6. Verification plan

- **Full pytest:** `PYTHONIOENCODING=utf-8 python -m pytest -q`. Only these 11 pre-existing failures are allowed: `tests/test_csv_export.py` (x5), `tests/test_csv_export_up_down.py` (x5), and `tests/test_orders.py::TestOrderNormalization::test_iso_strings_become_tz_naive_utc_datetime` (may pass or fail). Any other failure blocks.
- **Ruff:** `ruff check` on the touched files listed in 4.1. Line length 100.
- **Live (no API; scratch only):** 5.1 to 5.3.
- **Not verifiable by agents:** TradeStation behaviour for `unit` values other than Minute, and the real depth of 5-min history relative to 1-min history. Only synthetic data is available for these.

## 7. Risks and open questions

**Decisions made in this plan (the user may override)**

| # | Decision | Reason |
|---|---|---|
| D1 | Key stores by (interval, unit); names `{folder}_{tag}` (3.2) | Makes it impossible for two bar sizes to share a file; base names unchanged |
| D2 | `--interval N` writes its own store; it is not API-and-output-only (3.1 B) | Keeps N-min incremental and parquet output working |
| D3 | CSV and TS-CSV are rejected when (interval, unit) != (1, Minute) (3.6) | Plain-text names have no interval; the output would overwrite 1-min files |
| D4 | Metadata, standalone CSV, and session export are pinned to the 1-min store (3.5, 3.6, 3.7) | These describe base data and assume 1-min bars |
| D5 | `unit` validated to Minute, Daily, Weekly, Monthly (3.8) | Unit becomes part of a file name |
| D6 | No automatic repair of contaminated files; documented `--full` at interval 1 (4.2) | A 5-min bar cannot be told apart from a 1-min bar at the same stamp |

**Open question (one, non-blocking)**

- **O1.** Should CSV and TS-CSV support N > 1 (names such as `@S_5min.txt`)? Default: no; rejected per D3. A PM decision is needed only if N-min plain-text output is wanted later.

**Risks**

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R-1 | Shared edits with SESSIONS_UTC_PLAN: `cli.py` around 689-699 and `session_resample.py` | Merge conflict; 0.2 snapshot taken on the wrong tree | Land this plan's 2.4 after SESSIONS_UTC 2.4, or rebase; re-take 0.2 on the current tree |
| R-2 | Residual contamination after `--full` (stamps outside 1-min history depth, the dropped last bar) | Some stamps keep 5-min values | Documented; backup first; no automatic detection |
| R-3 | A symbol folder whose name ends in `_<digits>(min\|daily\|weekly\|monthly)` is hidden from daily and monthly listing | Symbol not listed | No current symbol matches; test in 1.1 (c); docstring in `storage.py` |
| R-4 | `_calc_barsback` (`downloader.py:257-260`) is minutes-based, so for unit != Minute it requests more bars than needed | Extra API calls | Out of scope here; noted |
| R-5 | An N-min store has its own start date; it cannot be backfilled by a 1-min run | Expected; history per interval | Documented in README (3.1) |
| R-6 | Recovery `--full` re-downloads full history from `start_date` | Long run; rate limits | Documented; users choose when |
| R-7 | Real API content not tested (no API calls allowed) | Unknown real-data edge cases | Synthetic repro (5.1) and copied real base file (5.2) |

## 8. Status checklist

- [x] 0.1 Baseline pytest (only the 11 known failures)
- [x] 0.2 Pre-fix snapshot on a copy of real data (hashes, session output)
- [x] 1.1 `tests/test_storage_interval.py` (red)
- [x] 1.2 `tests/test_downloader_interval.py` (red)
- [x] 1.3 `tests/test_interval_cli.py` (red)
- [x] 2.1 `storage.py`: keyed names, listing, `create_storage` kwargs (green for 1.1)
- [x] 2.2 `models.py`: unit validation (green for the 1.3(d) model case)
- [x] 2.3 `downloader.py`: wiring and defensive check (green for 1.2)
- [x] 2.4 `cli.py`: guard, help text, session storage `interval=1` (green for 1.3(a)-(b))
- [x] 2.5 `csv_export.py` and `metadata.py`: pinned to `interval=1` (green for 1.3(c))
- [x] 3.1 `README.md` storage section, warning, and example comment
- [x] 3.2 `CLAUDE.md` storage table and gotcha
- [x] 3.3 `config.py` template comments
- [x] 4.1 Full pytest (only the 11 known failures) and ruff on touched files
- [x] 5.1 Synthetic repro after the fix (counts as in 5.1)
- [x] 5.2 Real-data copy: base hash unchanged, session output equal to 0.2
- [x] 5.3 CLI guard smoke (exit 1, no API call)
