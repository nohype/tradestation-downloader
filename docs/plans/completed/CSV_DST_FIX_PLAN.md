# Plain Export DST Fix Plan (TS CSV time basis: UTC default, configurable)

> **Superseded (default):** the TS CSV (`_ts.txt`) default is now **exchange-local**, not UTC. The user's final decision changed it, citing the TradeStation ASCII third-party spec ("All times need to be in exchange time") and TS Desktop exports. `ts_csv_time_basis: utc` / `--ts-csv-time-basis utc` remains available. The UTC-default statements below are historical.

Status: completed; implemented in 89ad0a9 and a0abb82 (TS default changed to exchange-local in a0abb82). Owner: PM. Planner: subagent (this document is the only deliverable).
Builds on `docs/plans/completed/SESSIONS_UTC_PLAN.md` (session output, commit 43f73b9). Follows its section 5 format.

**PM decision (FINAL):** the TradeStation ASCII export (`plain_data/<SYM>_ts.txt`) time basis defaults to UTC and is configurable, through a config key and a CLI flag. Plain `.txt` CSV stays UTC (no change). `attributes.ini` SESSION columns stay exchange-local (no change, byte-identical).

## 1. Goal and scope

**Goal.** Plain exports carry UTC naive bar stamps, like base 1-minute data (`README.md:213`, "Bar timestamp, UTC"). The TradeStation ASCII export defaults to UTC as well. The user can switch it to `local` (exchange wall-clock, today's output, byte-identical) with a config key or a CLI flag.

**Finding that changes the brief.** The plain CSV (`.txt`) export does NOT convert at all. Only the TradeStation ASCII export (`_ts.txt`) converts to exchange-local time, and it drops the fold. The defect is confined to `ts_csv`. Plain CSV needs regression locks, not a fix.

**Option names (decided here, see D7).**
- Config key: `ts_csv_time_basis`, top level of `config.yaml`. Values `"utc"` (default) and `"local"`.
- CLI flag: `--ts-csv-time-basis {utc,local}` on the download parser. It overrides the config key, and it is also honoured by `--export-ts-csv`.
- Model: `TsCsvTimeBasis` enum (`UTC = "utc"`, `LOCAL = "local"`) in `tradestation/models.py`. Field: `DownloadConfig.ts_csv_time_basis`.

**In scope**
- `tradestation/models.py`: `TsCsvTimeBasis`, `DownloadConfig.ts_csv_time_basis`.
- `tradestation/config.py`: `_parse_config` parse and validation; `create_template_config` text.
- `tradestation/cli.py`: flag on the download parser; override in `run_download`; pass-through to the `--export-ts-csv` route.
- `tradestation/csv_export.py`: basis resolution in `run_export_ts_csv`; `_setup_export` returns config; docstring.
- `tradestation/csv_format.py`: `parse_ts_csv` docstring only (149-154).
- Tests: new `tests/test_csv_export_dst.py`; flips in `tests/test_csv_export_ts.py`; additions to `tests/test_config.py`, `tests/test_models.py`, `tests/test_cli.py`.
- Docs: `README.md`, `config.yaml.template` (tracked, `git ls-files`), `create_template_config`, pointers in `docs/plans/completed/SESSIONS_UTC_PLAN.md`.
- Live verification on local `@S` 1-minute data and a synthetic DST series, scratch dirs only, no API.

**Out of scope**
- Session export (fixed in 43f73b9).
- Orders mode and `orders-to-tdpro` (already naive UTC, section 2.1).
- Base download and storage (already UTC, section 2.1).
- `convert_df_timezone` itself (`tradestation/metadata.py:58-72`). It stays, because `attributes.ini` and `metadata.json` use it. Its fold drop is recorded as R4.
- The `attributes.ini` SESSION columns (always exchange-local, D3).
- Plain CSV `.txt` output (UTC, unchanged, D1).
- Pre-existing unrelated failures (section 2.8).

## 2. Verified facts (evidence, current working tree)

Line numbers were re-checked in this revision. Corrections from revision 1 are marked "(corrected)".

### 2.1 Status of every export and storage path

| Path | Bar stamp zone | Conversion and location | Fold dropped? |
|---|---|---|---|
| Plain CSV `plain_data/<SYM>.txt` | **UTC naive** (no conversion) | Writes `storage.load()` output: `csv_export.py:111` (load), `:116` (build), `:118-121` (write). No `convert_df_timezone`. | n/a |
| TS CSV `plain_data/<SYM>_ts.txt` | **Basis-dependent.** Default `utc` (new): UTC naive. `local` (legacy): exchange-local naive | Legacy path: `csv_export.py:189` `convert_df_timezone(df, timezone)`, `:190` build. | Only in `local` |
| `attributes.ini` (in `plain_data/`) | Exchange-local SESSION columns (unchanged) | `csv_export.py:200` `build_row(symbol, api, local_df)`; `attributes_ini.py:239`; `derive_sessions` (`metadata.py:217`) uses hour/minute only | Harmless for minute-of-day sets |
| Base download parquet | UTC naive | `downloader.py:358-361` `tz_convert(None)` only | n/a |
| Parquet save | UTC naive | `storage.py:17-38` (`tz_convert(None)` at `:24`, `:34`) | n/a |
| Session parquet | UTC naive (fixed) | `session_resample.py` has no `convert_df_timezone` (43f73b9) | n/a |
| Orders CSV and cache | UTC naive | `orders.py:346` `dt.tz_convert(None)` | n/a |
| `orders-to-tdpro` output | UTC naive | No tz call in `tdpro.py`; `README.md:352` documents naive UTC (corrected from 259) | n/a |
| `metadata.json` session fields | Exchange-local (analysis) | `metadata.py:345` feeds `session_times`/`sessions` only | **Yes** (not a plain export; R4) |

### 2.2 Every tz conversion call site in `tradestation/` (classified)

| Call site | Operation | Class |
|---|---|---|
| `metadata.py:58-72` | `convert_df_timezone` definition: `tz_localize("UTC").tz_convert(zone).tz_localize(None)` (`:64`, `:68-70`) | definition |
| `csv_export.py:189` | `convert_df_timezone(df, timezone)` | plain TS CSV bars, **used only when basis = `local`** (changed by this plan) |
| `csv_export.py:200` (via `local_df`) | `attributes.ini` row | plain export (attributes); kept local (D3), used for both bases |
| `metadata.py:345` | `convert_df_timezone(canon_df, tz)` for session fields | metadata/analysis; fold dropped; R4 |
| `metadata.py:93` | `select_standard_time_bars`: `tz_convert(ZoneInfo)` kept tz-aware | metadata/analysis; no drop |
| `session_resample.py:44-50, 96-99, 173-174` | UTC edges, `tz_localize(ambiguous="raise")` | session export; already fixed |
| `csv_format.py:171-178` | `parse_ts_csv(timezone=...)`: `tz_localize(ZoneInfo)`, `tz_convert("UTC")`, `tz_localize(None)` | reader (no callers; 2.4) |
| `storage.py:24, 34` | `tz_convert(None)` (to UTC naive) | storage; no local |
| `downloader.py:361` | `tz_convert(None)` (to UTC naive) | base download; no local |
| `orders.py:346` | `tz_convert(None)` (to UTC naive) | orders; no local |

After this plan, `csv_export.py:189` runs on the bars only when the basis is `local`. For `utc` it runs only to feed `build_row` (attributes).

### 2.3 Synthetic DST probe (current code, observed before any change)

Script: `C:\Users\jweiss\AppData\Local\Temp\dst_probe_script.py` (outside the repo; it stubs `run_metadata` to raise, so no API call can happen). Input: UTC naive 1-minute bars `2024-11-03 05:58` to `08:02` (125 rows). Fall-back at 07:00 UTC (CDT to CST). Symbol `@ES`, `America/Chicago`.

- **`@ES.txt` (plain CSV):** 125 rows, `11/03/2024 05:58` to `08:02` verbatim UTC. **0 duplicate stamps.** Unchanged by this plan.
- **`@ES_ts.txt` (TS CSV, legacy `local`):** 125 rows, `00:58` to `02:02` local. Sequence `00:58, 00:59`, `01:00..01:59` (CDT), `01:00..01:59` again (CST), `02:00, 02:01, 02:02`. **60 duplicate stamps.** The fold is lost.
- After the change, default (`utc`) must give stamps `05:58` to `08:02` with 0 duplicates (5.3). `local` must reproduce the 60 duplicates (characterised by L1).

### 2.4 Existing tests that assert the current behaviour

- **Flip (TS CSV, local expectations):** `tests/test_csv_export_ts.py::test_fallback_to_same_base_metadata_entry` (def line 479; assert line 510 `"03:30"`; comment line 509). `tests/test_csv_export_ts.py::test_exact_entry_preferred_and_fallback_is_deterministic` (def line 515; line 541 asserts `"09:30"` for the UTC entry, unchanged; line 552 asserts `"03:30"`, flips to `"09:30"`). Both are methods of `class TestExportTsCsv` (line 157).
- **Only Chicago fixtures in that file:** lines 490 and 526. Every other test uses the `exchange_timezone "UTC"` fixture (line 103, `_write_ts_metadata` at line 125).
- **Stale comments:** `tests/test_csv_export_ts.py:82-83` (autouse `_metadata_json` docstring: "exchange-local conversion an identity so the UTC clock-time assertions keep working"). The attributes.ini part is still true; the bar-stamp part is not. Line 509 is stale as well.
- **Unaffected:** `tests/test_csv_export.py` and `tests/test_csv_export_up_down.py` (plain CSV, UTC). `tests/test_attributes_ini.py` and `tests/test_metadata.py` (`convert_df_timezone` and session derivation; function unchanged). `tests/test_downloader_output_formats.py` mocks `run_export_csv` and `run_export_ts_csv`. Check whether it asserts exact call arguments; if it does, the new `config=` path must match.
- **Reader:** `parse_plain_csv` (`csv_format.py:87`) and `parse_ts_csv` (`csv_format.py:149`) have **no callers** in the repo.

### 2.5 Evidence on what TradeStation's ASCII import expects

- No bar-stamp specification exists in the repo. `docs/example_data/` holds only `.cst` session files. No example `*_ts.txt` bars file is present.
- Indirect evidence for exchange-local: `example_attributes.INI:2` (`NYMEX` SESSION 1700-1600, Eastern) and the `csv_export.py:156-157` docstring ("Date/Time are written in the exchange timezone"). These show the author's intent, not the importer's spec.
- Evidence for UTC: the user's explicit rule ("plain data is always UTC").
- Conclusion: the repo cannot settle what TradeStation Desktop expects. The PM has chosen UTC as default and made it switchable, so the risk is carried by R2, not by an open question.

### 2.6 API risk on the TS path (not changed by this plan)

- `csv_export.py:166` `attributes_ini.ensure_metadata(...)` runs on every TS export. It calls `run_metadata` (lazy import, `attributes_ini.py:170-171`) when `metadata.json` is missing or insufficient (`attributes_ini.py:161`, `:166-176`).
- `run_metadata` (`metadata.py:274`) calls the TradeStation API (`TradeStationAuth` at `:306`; `fetch_symbol_details` `:312`; `fetch_quote_snapshots` `:313`) and overwrites `metadata.json` (`:385-386`).
- Plain CSV never calls `ensure_metadata`. Live checks must stub `run_metadata`.

### 2.7 Wiring facts for the new option (verified this revision)

- `cli.py` download parser: `--compression` `:116-121` (choices pattern), `--csv` `:128-134` (`dest=csv_output`), `--ts-csv` `:135-141` (`dest=ts_csv_output`), `--export-ts-csv` `:220-225`.
- `cli.py run_download` (def `:543`): conflict list `:545-559`; export-only route `:574-581` calls `run_export_ts_csv(args.config, args.symbols)` with **no config object**; output-format override `:611-619`; storage override `:636-637`; compression override `:640-641`.
- `downloader.py:139-143` passes `config=self.config` (CLI overrides included). The flag reaches an in-run export with no change there.
- `csv_export.py`: `_setup_export` (`:22-90`) loads config at `:32-37` when none is passed and returns a 4-tuple at `:90`. Unpacked in `_run_export` (`:107`) and `run_export_ts_csv` (`:164`).
- `config.py` `_parse_config` (`:108-183`): compression parse with `ConfigurationError` wrap (`:135-141`); `output_formats` (`:142-151`); `DownloadConfig(...)` build (`:164-181`).
- `models.py`: `StorageFormat` (`:10-24`), `Compression` (`:27-43`, the `from_string` pattern to copy), `OutputFormat` (`:46-60`), `DownloadConfig` (`:89-134`; `output_formats` at `:111`; `__post_init__` `:115-134`).
- `tests/test_cli.py`: `_make_args` dict (lines ~20-40; `ts_csv_output` at `:38`). A new argument needs a default there, or the tests raise AttributeError. Export-route tests at `:222-290` (`test_export_ts_csv_routes_to_ts_export` at `:228`).
- **Working tree is dirty.** `git status` shows uncommitted edits to `README.md`, `CLAUDE.md`, `tradestation/cli.py`, `tradestation/config.py`. Line numbers above are for that tree. Implementers must not revert those edits.

### 2.8 Baseline (measured by planner, current tree, no code changed)

- `python -m pytest -q --no-cov` (full suite): **11 failed, 895 passed** (906 total). The 11 failures are the pre-existing set: `tests/test_csv_export.py` (`test_csv_with_data_fields`, `test_csv_with_data_fields_na`, `test_csv_data_fields_all_storage_backends` x3), `tests/test_csv_export_up_down.py` (`test_csv_up_down_with_data_fields`, `..._na`, `..._all_storage_backends` x3), and `tests/test_orders.py::TestOrderNormalization::test_iso_strings_become_tz_naive_utc_datetime`.
- Causes (not DST): header casing (`OpenInterest` vs `open_interest`) and the pandas 3 datetime unit. Not fixed here.
- `tests/test_csv_export_ts.py` passes entirely on the current tree.

## 3. Decisions

- **D1 Plain CSV (`.txt`): keep UTC, no output change.** Evidence: 2.1, 2.3. Locked by characterisation tests P1-P3 (green on current code by design).
- **D2 TS CSV bars: basis from config or flag, default `utc`.** Resolution order: CLI flag, then config key `ts_csv_time_basis`, then `utc`. `local` is the exact current behaviour (`convert_df_timezone(df, timezone)` on the bars). Replaces revision 1's module constant `TS_CSV_TIME_BASIS` and open question O1 (resolved by PM).
- **D3 `attributes.ini` SESSION columns: always exchange-local, both bases.** `build_row(symbol, api, local_df)` (`csv_export.py:200`) keeps the converted frame. Output must stay byte-identical (acceptance 5.1b).
- **D4 No code is removed.** `convert_df_timezone` stays (`csv_export.py:189` and `metadata.py:345`). The UTC-direction `tz_convert` calls stay.
- **D5 `parse_ts_csv` keeps its signature.** Docstring: stamps are UTC naive by default; `timezone` is the legacy local path (default `ambiguous="raise"`). No callers, so T4 is the only behaviour test.
- **D6 No API-path change.** `run_export_ts_csv` keeps `ensure_metadata` (2.6). Stubbing is a test concern only.
- **D7 Names.** Config key `ts_csv_time_basis` (top level, `"utc"` or `"local"`, default `"utc"`). Flag `--ts-csv-time-basis {utc,local}` (download parser, dest `ts_csv_time_basis`). Reason: the flag maps one-to-one to the key, as the existing pairs do (`--storage-format` / `storage_format`, `--compression` / `compression`). The PM's example was `--ts-csv-time`; this plan uses the full name for that one-to-one mapping. Renaming it is a one-line change in 2.4 and 1.3 if the PM prefers the short form.
- **D8 Typed model, not a raw string.** `TsCsvTimeBasis(Enum)` in `models.py`, with `from_string` copied from `Compression` (`models.py:36-43`), case-insensitive. Invalid values raise `ConfigurationError` in config (like compression, `config.py:135-141`) and are rejected by argparse `choices` on the CLI (like `--compression`, exit 2).
- **D9 Precedence and plumbing.** The CLI flag overrides the config key (same as `--storage-format`). The `--export-ts-csv` route has no config object, so the flag is passed as `time_basis=` to `run_export_ts_csv`. `_setup_export` also returns the loaded config, so the basis is resolved in one place.
- **D10 Flag without TS output is accepted and ignored.** `--ts-csv-time-basis local` without `--ts-csv` or `--export-ts-csv` raises no error; the help text says it applies to `_ts.txt` only. Judgement call; the PM may ask for an error instead.
- **D11 Bar conversion by basis.** `utc`: bars are the loaded frame. Storage returns UTC naive (`storage.py:17-38`), so no zone conversion is needed. The implementer may write it as `tz_localize("UTC").tz_convert("UTC").tz_localize(None)` to make the no-fold-drop explicit; this never touches a local zone. Pass a copy (`df.copy()`) into `build_ts_csv_output` on this branch so the storage frame is not mutated. `local`: `convert_df_timezone(df, timezone)` as today.
- **D12 No new dependencies.** The flag and key are the only user-facing additions.

## 4. Work breakdown

Role: `implementer` = narrow and mechanical; `subagent_general` = needs judgement. TDD: every red subtask runs first (must fail on current code, on assertions, not on collection or import errors), then the implementation subtask that makes it green. Where a test module would fail to collect, import the new names inside each test.

### STEP 0: Baseline (before any code change)

**0.1** Snapshot the current (legacy `local`) output for `@S`. Role: implementer. Input: copy only `data/@S_index_1_1min.parquet` and `data/metadata.json` into `%TEMP%\csvdst_base\data\`; scratch `config.yaml` pointing there; `run_metadata` monkeypatched to raise (as the probe). Output: `%TEMP%\csvdst_base\plain_data\@S.txt`, `@S_ts.txt`, `attributes.ini`. Deps: none. Acceptance: three files exist; row counts reported; stub never fired; nothing written under the repo `data/` or `plain_data/`.

### STEP 1: Red tests

**1.1** New `tests/test_csv_export_dst.py`. Role: subagent_general. Input: sections 2.3, D1-D3, D11. Fixture pattern: `temp_data_dir` plus a `metadata.json` as in `tests/test_csv_export_ts.py:78-107` (`exchange_timezone` `America/Chicago` for `@ES`); `run_metadata` stub that raises. T-cases use the default config (no key). Cases:
- P1 `test_plain_csv_stamps_are_utc_across_fall_back`: 05:58-08:02 UTC, output verbatim. **Green now.**
- P2 `test_plain_csv_has_no_duplicate_stamps_across_fall_back`. **Green now.**
- P3 `test_plain_csv_stamps_are_utc_across_spring_forward`: 2024-03-10 06:58-09:02 UTC, verbatim. **Green now.**
- G1 `test_ts_attributes_session_times_stay_exchange_local`: Chicago entry, January UTC bars 14:30-21:00 (local 08:30-15:00 CST); SESSION START/END must be local. **Green now.**
- T1 `test_ts_csv_default_stamps_are_utc_across_fall_back`: same input as P1; output equals UTC input. **Red now.**
- T2 `test_ts_csv_default_has_no_duplicate_stamps_across_fall_back`. **Red now** (60 duplicates).
- T3 `test_ts_csv_default_stamps_are_utc_across_spring_forward`. **Red now.**
- T4 `test_ts_csv_default_round_trips_through_parse_ts_csv`: read with `csv_format.parse_ts_csv(path)` (no timezone); index equals the UTC input. **Red now.**
- L1 `test_ts_csv_local_basis_keeps_duplicates_across_fall_back`: config `ts_csv_time_basis: local`; asserts 60 duplicate `01:00`-`01:59` stamps (characterises the legacy path). **Passes now** only because the key is ignored and current code is local-only; must still pass after 2.3.
- L2 `test_ts_csv_local_basis_spring_forward_matches_legacy`: same key; asserts first and last stamps `00:58` and `03:02`, no `02:xx` stamps. **Passes now** for the same reason.

Output: `tests/test_csv_export_dst.py` (new). Deps: none. Acceptance: P1-P3, G1, L1, L2 pass on current code; T1-T4 fail on assertions. No existing file changes.

**1.2** Config and model tests in `tests/test_config.py` and `tests/test_models.py`. Role: implementer. Input: D7, D8. Cases:
- `ts_csv_time_basis` absent gives `TsCsvTimeBasis.UTC` on `load_config`.
- `"local"` gives `LOCAL`; `"UTC"` (upper case) gives `UTC`.
- `"exchange"` raises `ConfigurationError` whose message names the valid values.
- `TsCsvTimeBasis.from_string("local")` gives `LOCAL`; `TsCsvTimeBasis.from_string("bogus")` raises `ValueError`; `DownloadConfig(..., ts_csv_time_basis="local")` coerces to the enum.
- Note: `ts_csv_time_basis:` with an empty YAML value is treated as the default (`or "utc"`, like `output_formats` at `config.py:143`). Add this as a case.

Output: `tests/test_config.py` and `tests/test_models.py` (edited). Deps: none. Acceptance: new cases fail on current code (assertions or AttributeError, not collection errors); existing cases unchanged and green. Count: 5 config cases plus 3 model cases = 8 new cases (counted in 4.1).

**1.3** CLI tests in `tests/test_cli.py`. Role: implementer. Input: D9, D10, `_make_args` (2.7). First add `ts_csv_time_basis=None` to the `_make_args` defaults. Cases, following the existing `run_download` pattern (`tests/test_cli.py:62-170`):
- `--ts-csv-time-basis local` overrides a config whose `ts_csv_time_basis` is `UTC`; the config passed to the downloader or export has `LOCAL`.
- No flag keeps the config value (`LOCAL` in config stays `LOCAL`).
- `create_download_parser().parse_args(["--ts-csv-time-basis", "exchange"])` raises `SystemExit` (argparse choices).
- `--export-ts-csv --ts-csv-time-basis local` routes to `run_export_ts_csv` with `time_basis=TsCsvTimeBasis.LOCAL` (patch as in `:228-240`).

Output: `tests/test_cli.py` (edited). Deps: none. Acceptance: the four new cases fail on current code; existing cases unchanged and green.

**1.4** Flip `tests/test_csv_export_ts.py` to the UTC default. Role: implementer. Input: 2.4. Edits: line 510 `"03:30"` to `"09:30"`; line 552 `"03:30"` to `"09:30"`; rewrite comment line 509 (the found entry's timezone now feeds `attributes.ini` only; bar stamps are UTC by default); rewrite docstring lines 82-83 (the UTC fixture keeps `attributes.ini` stable; it is no longer about bar stamps). Line 541 stays. Output: `tests/test_csv_export_ts.py` (edited). Deps: none. Acceptance: lines 510 and 552 fail on current code; no other assertion changes; test count in the file unchanged.

### STEP 2: Implementation (green)

**2.1** `tradestation/models.py`. Role: implementer. Input: D8, 1.2. Changes: add `class TsCsvTimeBasis(Enum)` with `UTC = "utc"` (default; bar stamps UTC naive) and `LOCAL = "local"` (exchange wall-clock, legacy), and `from_string` copied from `Compression.from_string`. Add `ts_csv_time_basis: TsCsvTimeBasis = TsCsvTimeBasis.UTC` after `output_formats` (`:111`). In `__post_init__`, coerce a `str` with `from_string`. Output: `models.py`. Deps: 1.2. Acceptance: model cases in 1.2 green.

**2.2** `tradestation/config.py` `_parse_config`. Role: implementer. Input: D7, D8, 1.2, 2.1. Changes: import `TsCsvTimeBasis`; parse `data.get("ts_csv_time_basis") or "utc"` with `from_string` inside `try`/`except ValueError` raising `ConfigurationError`, as compression does (`:135-141`); pass `ts_csv_time_basis=` into `DownloadConfig(...)` (`:164-181`). Do not edit `create_template_config` here (3.2). Output: `config.py`. Deps: 2.1. Acceptance: config cases in 1.2 green; other config tests unchanged.

**2.3** `tradestation/csv_export.py`. Role: subagent_general. Input: D2, D9, D11, 1.1, 1.4, 2.1, 2.2. Changes:
1. `_setup_export` returns `(storage, output_dir, targets, data_dir, config)`. Update the unpack in `_run_export` (`:107`) and `run_export_ts_csv` (`:164`).
2. `run_export_ts_csv(config_path, symbols=None, config=None, storage=None, time_basis: TsCsvTimeBasis | None = None)`. Resolve once: `basis = time_basis or config.ts_csv_time_basis`.
3. Replace `:189-190`: keep `local_df = convert_df_timezone(df, timezone)` (used by `build_row`, `:200`). Then `bars = local_df if basis is TsCsvTimeBasis.LOCAL else df.copy()` (for `utc`, the UTC-naive frame; an explicit `tz_localize("UTC").tz_convert("UTC").tz_localize(None)` is acceptable, D11). Then `out_df, output_columns = build_ts_csv_output(bars)`.
4. Rewrite the docstring (`:154-160`): stamps are UTC naive by default (`ts_csv_time_basis: utc`); `local` writes exchange wall-clock time (a repeated fall-back hour is duplicated); `attributes.ini` SESSION columns are always exchange-local; `metadata.json` is regenerated only when needed.
5. No module constant.

Output: `tradestation/csv_export.py`. Deps: 1.1, 1.4, 2.1, 2.2. Acceptance: T1-T4, L1, L2, G1 green; `tests/test_csv_export_ts.py` fully green; `tests/test_attributes_ini.py` green; `tests/test_csv_export.py` only its 5 pre-existing failures; `tests/test_downloader_output_formats.py` green.

**2.4** `tradestation/cli.py`. Role: implementer. Input: D7, D9, D10, 1.3, 2.1, 2.3. Changes:
1. Download parser, after `--ts-csv` (`:135-141`): `--ts-csv-time-basis`, `choices=["utc", "local"]`, `metavar="BASIS"`, default `None`, help: "Time basis for TradeStation _ts.txt bar stamps: utc (default, UTC) or local (exchange wall-clock; repeated fall-back hour duplicated). Applies only to ts_csv output; overrides ts_csv_time_basis in config."
2. `run_download`, after the compression override (`:640-641`): if `args.ts_csv_time_basis` is set, `config.ts_csv_time_basis = TsCsvTimeBasis.from_string(...)`.
3. Export-only route (`:574-581`): pass `time_basis=` (the enum when the flag is set, else `None`) to `run_export_ts_csv`.

Output: `tradestation/cli.py`. Deps: 1.3, 2.1, 2.3. Acceptance: 1.3 cases green; existing `tests/test_cli.py` green; `tradestation-download --help` lists the flag with its choices.

**2.5** `tradestation/csv_format.py` `parse_ts_csv` docstring (`:149-154`). Role: implementer. Change: docstring only. Stamps are UTC naive by default (`ts_csv_time_basis: utc`). When `timezone` is given, the stamps are treated as exchange-local and converted (legacy `local` files; default `ambiguous="raise"`, so repeated-hour stamps raise). Code at `:171-178` unchanged. Output: `csv_format.py`. Deps: 2.3. Acceptance: T4 green; no behaviour change.

**2.6** Confirm, no edit. Role: implementer. Check: `downloader.py:139-143` passes `config=self.config` (no change needed); `convert_df_timezone` is still imported and called in `csv_export.py` and `metadata.py` (grep). Output: none (report). Deps: 2.3. Acceptance: grep shows the live call sites.

### STEP 3: Docs (user-facing; executed after STEP 2)

Standard text used in 3.1-3.3 (adapt length to the location): "`ts_csv_time_basis` sets the time basis of TradeStation `_ts.txt` bar stamps: `utc` (default) gives UTC naive bar-end stamps, the same as the other data, and keeps a repeated fall-back hour distinct; `local` gives exchange wall-clock stamps (legacy), and a repeated fall-back hour is written twice with identical stamps. `attributes.ini` SESSION columns are exchange-local in both modes. The `--ts-csv-time-basis` flag overrides the key."

**3.1** `README.md`. Role: implementer. Input: standard text, 2.4. Changes: (a) Quick Start (`:76-78`): add `tradestation-download --ts-csv --ts-csv-time-basis local` with a one-line comment. (b) Configuration block (`:146-173`): add `ts_csv_time_basis: "utc"` after `output_formats:` (`:158-159`) with a comment (utc default or local; `_ts.txt` only). (c) Notes (`:177`): add `--ts-csv-time-basis` to the CLI override list. (d) Output section bullet (`:227`): add the two bases and the default. The `README.md:213` table stays. Output: `README.md`. Deps: 2.4. Acceptance: README names the key, the flag, the default, and both bases; no other content change.

**3.2** `tradestation/config.py` `create_template_config` (`:249-325`). Role: implementer. Input: standard text, 2.2. Change: add an active `ts_csv_time_basis: "utc"` line with a two-line comment after the Output Formats block (`:276-281`). Output: `config.py`. Deps: 2.2. Acceptance: the generated template loads with `load_config` to `UTC`; a copy with `local` loads to `LOCAL` (scratch files only).

**3.3** `config.yaml.template` (tracked: `git ls-files` lists it). Role: implementer. Change: same key block after `output_formats` (`:24-29`), with the same comment style as the rest of that file. Output: `config.yaml.template`. Deps: none (may run with 3.2). Acceptance: `git diff` shows only that block.

**3.4** `docs/plans/completed/SESSIONS_UTC_PLAN.md`. Role: implementer. Changes: pointer at line 19 (`convert_df_timezone` "stays as is for CSV and `metadata.json`"): add "CSV: plain CSV was never converted; TS CSV defaults to UTC (`ts_csv_time_basis`), see `CSV_DST_FIX_PLAN.md`." Correct line 291 (R-A says `csv_export.py:189` serves "CSV and TS-CSV output"): only the TS CSV `local` basis uses it now; pointer to this plan. Output: `docs/plans/completed/SESSIONS_UTC_PLAN.md`. Deps: 2.3. Acceptance: both pointers present; no other content change.

### STEP 4: Automated verification

**4.1** Run `PYTHONIOENCODING=utf-8 python -m pytest -q --no-cov` and `ruff check` on the touched files: `tradestation/models.py`, `config.py`, `cli.py`, `csv_export.py`, `csv_format.py`; `tests/test_csv_export_dst.py`, `test_csv_export_ts.py`, `test_config.py`, `test_models.py`, `test_cli.py`. Role: implementer. Deps: 2.1-2.5, 3.1-3.4. Acceptance: only the 11 pre-existing failures (section 5); ruff clean on touched files. Expected totals: baseline 906 (895 passed + 11 failed) plus new cases: 10 (1.1) + 8 (1.2) + 4 (1.3) = 22, giving **928 collected, 917 passed, 11 failed**. If the actual count differs, report it and reconcile per case; the failure set must not change.

### STEP 5: Live verification (local data; no API; scratch output only)

Harness: run the CLI export (`tradestation-download --export-ts-csv ...`, or `python -m` on the entry point) with a scratch `config.yaml` that points at `%TEMP%\csvdst_base\data`, and with `run_metadata` patched to raise. Never write under the repo `data/` or `plain_data/`.

**5.1** Default run (no key, no flag) into `%TEMP%\csvdst_utc`. Role: implementer. Input: 0.1 snapshots. Acceptance:
- (a) `@S.txt` byte-identical to baseline (plain UTC unchanged, D1).
- (b) `attributes.ini` byte-identical to baseline (D3).
- (c) `@S_ts.txt`: for every baseline row, convert the baseline local `Date Time` with `pd.Timestamp(...).tz_localize("America/Chicago", ambiguous="raise", nonexistent="raise").tz_convert("UTC").tz_localize(None)`. Conversion must succeed (no DST-hour bars in `@S`, `completed/SESSIONS_UTC_PLAN.md` 2.4). The result must equal the new file's `Date Time` row by row; OHLCV and Volume must match.
- (d) The `run_metadata` stub never fired.

**5.2** Legacy runs. Role: implementer. Run A: `--export-ts-csv --ts-csv-time-basis local` into `%TEMP%\csvdst_local`. Run B: config key `ts_csv_time_basis: local`, no flag, into `%TEMP%\csvdst_localcfg`. Acceptance: `@S_ts.txt` byte-identical to the 0.1 baseline in both runs; `attributes.ini` byte-identical; `@S.txt` byte-identical.

**5.3** Probe rerun (`dst_probe_script.py`, section 2.3), with the new code. Role: implementer. Acceptance: default run gives `@ES.txt` unchanged (0 duplicates, UTC `05:58`-`08:02`) and `@ES_ts.txt` stamps equal UTC `05:58`-`08:02` with 0 duplicates; `attributes.ini` exists. With the key set to `local`: `@ES_ts.txt` has 60 duplicates (characterised, matches L1).

**5.4** Report plain CSV and TS CSV row counts, and the first and last stamps for `@S` (default run). Role: implementer. Deps: 5.1. Acceptance: report line present in the final message.

## 5. Verification plan

- **Full pytest:** `PYTHONIOENCODING=utf-8 python -m pytest -q --no-cov`. Only these 11 pre-existing failures are allowed (2.8): `tests/test_csv_export.py` (x5), `tests/test_csv_export_up_down.py` (x5), and `tests/test_orders.py::TestOrderNormalization::test_iso_strings_become_tz_naive_utc_datetime`. Any other failure blocks.
- **Ruff:** `ruff check` on the files listed in 4.1.
- **Live (no API; scratch):** 5.1 to 5.4.
- **Not verifiable by agents:** whether TradeStation Desktop imports `_ts.txt` bar stamps as UTC or local. No reference exists in the repo (2.5). Covered by R2 (manual import check before release).

## 6. Risks and open questions

**Decisions in this plan** (the PM may override): D1 to D12 (section 3).

**Open questions:** none. O1 (TS CSV time basis) is resolved by the PM: UTC default, configurable through `ts_csv_time_basis` and `--ts-csv-time-basis`.

**Risks**

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| R1 | The default changes from local to UTC. Existing users of `_ts.txt` see shifted stamps after upgrade. | Downstream imports change by 5-6 h without any user action. | Documented in README (3.1). `ts_csv_time_basis: local` or `--ts-csv-time-basis local` restores the old output byte-for-byte (5.2). |
| R2 | TradeStation Desktop may expect exchange-local bar stamps in the ASCII format. | If it does, UTC bars import shifted. | Switchable without a code change (D7). Manual import check of a small `_ts.txt` in TradeStation Desktop before release (not verifiable by agents). |
| R3 | UTC bars with exchange-local `attributes.ini` SESSION columns (D3) may be inconsistent if the importer couples them. | Session window mismatch on import. | Guard test G1. A UTC SESSION option would be a follow-up plan, not this one. |
| R4 | `convert_df_timezone` still drops the fold for `attributes.ini` (minute-of-day only, harmless) and `metadata.json` session fields (`metadata.py:345`). | Wrong session summaries on DST-hour data. No bar impact. | Out of scope; record as follow-up. The data has no DST-hour bars (`completed/SESSIONS_UTC_PLAN.md` 2.4). |
| R5 | `run_export_ts_csv` still calls `ensure_metadata` (`csv_export.py:166`), which may call the API and overwrite `metadata.json` (`metadata.py:306-313`, `:385-386`). | Unexpected network call and file overwrite on TS export. | Unchanged (D6). Live checks stub `run_metadata`. Note to the user. |
| R6 | `parse_ts_csv` `timezone` path (`csv_format.py:175`, default `ambiguous="raise"`) cannot read repeated-hour local files. | Legacy read path fails on DST-hour `local` files. | D5 docstring; T4 covers the default path. |
| R7 | DST proof for TS bars is synthetic only (local data has no DST-hour bars, `completed/SESSIONS_UTC_PLAN.md` 2.4). | Live data cannot show the fall-back. | Probe (2.3), T1-T3, L1, and the 5.1(c) equality check. |
| R8 | The 11 pre-existing failures are unrelated (header casing, pandas datetime unit). | None for this plan. | Explicitly allowed (section 5); not fixed here. |

## 7. Status checklist

- [ ] 0.1 Baseline snapshot of `@S` legacy output (scratch, outside repo; `run_metadata` stubbed)
- [ ] 1.1 New `tests/test_csv_export_dst.py`: P1-P3, G1, L1, L2 green on current code; T1-T4 red
- [ ] 1.2 `tests/test_config.py` and `tests/test_models.py`: key parse, validation, enum (red)
- [ ] 1.3 `tests/test_cli.py`: flag overrides config, flag absent keeps config, argparse rejects invalid, export route passes `time_basis` (red)
- [ ] 1.4 Flip `tests/test_csv_export_ts.py` lines 510 and 552 to UTC; fix comments 82-83 and 509 (red)
- [ ] 2.1 `models.py`: `TsCsvTimeBasis`, `DownloadConfig.ts_csv_time_basis` (green for 1.2 model cases)
- [ ] 2.2 `config.py` `_parse_config`: parse and validate the key (green for 1.2 config cases)
- [ ] 2.3 `csv_export.py`: basis resolution, UTC bars, legacy `local`, `_setup_export` returns config, docstring (green for T1-T4, L1, L2, G1)
- [ ] 2.4 `cli.py`: `--ts-csv-time-basis` flag, override, export-route pass-through (green for 1.3)
- [ ] 2.5 `csv_format.py` `parse_ts_csv` docstring
- [ ] 2.6 Confirm no change needed in `downloader.py`; `convert_df_timezone` still used
- [ ] 3.1 `README.md`: Quick Start, Configuration, Notes, Output section
- [ ] 3.2 `create_template_config` key block (`config.py`)
- [ ] 3.3 `config.yaml.template` key block (tracked file)
- [ ] 3.4 Pointers in `completed/SESSIONS_UTC_PLAN.md` (lines 19, 291)
- [ ] 4.1 Full pytest (only the 11 pre-existing failures; expected 928 collected, 917 passed) and ruff on touched files
- [ ] 5.1 `@S` default run: plain and attributes byte-identical; TS equals baseline converted to UTC
- [ ] 5.2 `@S` legacy runs (flag and key): TS byte-identical to baseline
- [ ] 5.3 Probe rerun: default 0 duplicates UTC; `local` 60 duplicates
- [ ] 5.4 Row counts and first and last stamps reported
