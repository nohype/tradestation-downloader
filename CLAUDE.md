# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

TradeStation Historical Data Downloader: a Python library and CLI that downloads 1-minute futures bars from the TradeStation API and stores them as Parquet. It also has an orders mode (account order history to CSV), an orders-to-TradingDiary-Pro converter, and optional session-based bar output.

**Key features:**
- OAuth2 authentication with automatic token refresh
- Incremental updates (only new bars are downloaded)
- Storage layouts: single file, daily or monthly Hive-style partitions
- Optional CSV and TradeStation ASCII exports in `plain_data/`
- Session output: N-minute bars per explicitly defined session (see below)
- Rate limiting: HTTP 429 waits the Retry-After header (default 60 s); exponential backoff (2**retry) only for RequestException

## Project Structure

```
tradestation/
├── __init__.py          # Package exports and version
├── models.py            # StorageFormat, OutputFormat, Compression, DownloadConfig,
│                        #   SessionSettings, DEFAULT_SYMBOLS, validate_symbol
├── auth.py              # TradeStationAuth: OAuth2 handling
├── auth_setup.py        # Interactive OAuth2 setup wizard (tradestation-auth)
├── config.py            # YAML loading/validation, session section, create_template_config
├── downloader.py        # TradeStationDownloader: download logic, _OUTPUT_COLUMNS
├── storage.py           # StorageBackend ABC + Single/Daily/Monthly implementations
├── errors.py            # DownloadError hierarchy; EmptyChunk result marker (not an exception)
├── atomicio.py          # tmp+replace writes, rename_with_retry (Windows backoff)
├── chunking.py          # iter_month_chunks, per-unit boundary inclusion, caps, asserts
├── sidecar.py           # per-store snapshot sidecars (generation/refusal/mixed_tail/cleared)
├── staging.py           # resumable .staging/ month parts + manifest state machine
├── swap.py              # single-file publish, journaled dir swap, archives, recovery
├── lockfile.py          # .download.lock OS byte-range single-writer lock
├── generation.py        # strict symbol-details fetch + Underlying comparison (D7)
├── cli.py               # argparse entry points (download, orders, tdpro, auth)
├── sessions.py          # .cst parser (two formats), custom sessions, occurrence expansion
├── session_resample.py  # DST-aware resampling of 1-min bars per session; session export
├── metadata.py          # --metadata: metadata.json (exchange timezone, derived hours)
├── attributes_ini.py    # attributes.ini for the TradeStation ASCII export
├── csv_export.py        # --csv / --ts-csv / --export-* writers into plain_data/
├── csv_format.py        # Shared CSV formatting and parsing for plain and ASCII output
├── rollcheck.py         # --rollcheck: front-contract roll recommendation
├── orders.py            # Orders mode: fetch, incremental Parquet cache, CSV export
├── tdpro.py             # orders-to-tdpro: orders CSV -> TradingDiary Pro import format
├── fx.py                # ECB daily reference rates + JSON cache for tdpro --fx
└── py.typed

tradestation_downloader.py  # Entry point wrapper
setup_auth.py               # Entry point wrapper
docs/tdpro_csv_format.txt   # TradingDiary Pro import column reference
docs/plans/                 # Design plans (historical; may be stale)
```

## Commands

Entry points (pyproject.toml): `tradestation-download`, `tradestation-auth`, `orders-to-tdpro`.

```bash
# Install
pip install uv && uv sync --extra dev   # or: pip install -e ".[dev]"; Python >=3.13, pandas >=3.1 (pandas 2.x unsupported — stored data assumes ns timestamps)

# OAuth2 setup (interactive)
tradestation-auth

# Download (main command)
tradestation-download                          # incremental update of configured symbols
tradestation-download -s "@ES" "@NQ"           # specific symbols (quote @ on Windows)
tradestation-download --full                   # ignore existing data
tradestation-download --force                  # retry a refused/skipped store immediately
tradestation-download --force-empty            # accept zero bars: archive + REMOVE the store
tradestation-download --storage-format daily   # single | daily | monthly
tradestation-download --compression snappy     # zstd | snappy | gzip | lz4 | none
tradestation-download --interval 5            # bar size 1-1440 min (see Gotchas)
tradestation-download --no-datetime-index      # folders without the _index_1 suffix
tradestation-download -w 8                     # parallel workers (default 4; 1 = sequential)
tradestation-download --parquet --csv --ts-csv # output formats (Parquet always written)
tradestation-download --ts-csv-time-basis utc  # _ts.txt stamps: local (default) | utc; overrides config
tradestation-download --export-csv --export-ts-csv   # export existing Parquet, then exit
tradestation-download --metadata               # write metadata.json, then exit
tradestation-download --rollcheck [--roll-days N]    # roll check, then exit
tradestation-download --list-symbols           # list all default symbols and exit
tradestation-download --list-categories        # list symbol categories and exit
tradestation-download --category index         # download one category
tradestation-download --all-categories         # all categories from config
tradestation-download -v                       # verbose (debug) logging

# Session output (needs interval 1, Parquet only; see "Session output")
tradestation-download -s "@ES" --session-start 19:00 --session-end 13:20 --session-bar-minutes 50
tradestation-download -s "@ES" --session-file sessions/1800-1700.cst --session-bar-minutes 60
#   --session-days sun mon ...   (subset of sun..fri; default sun..fri)

# Orders mode (account order history to CSV)
tradestation-download orders [-s START] [-e END] [-a ACCOUNT] [-o OUT] [--full] [--include-open]
tradestation-download orders -s 2024-01-01 -e 2025-01-31

# Convert orders CSV to TradingDiary Pro import format (futures)
orders-to-tdpro orders/<file>.csv
orders-to-tdpro orders/<file>.csv -m ES=50 -o out.csv
orders-to-tdpro orders/<file>.csv --fx EUR [--fx-date berlin|utc]

# Tests (pyproject addopts add coverage; --no-cov skips it). Dev tools come from `uv sync --extra dev`.
uv run pytest tests --no-cov -q -p no:cacheprovider
uv run ruff check tradestation
```

## Architecture

**Design patterns:**
- **Strategy:** `StorageBackend` ABC with `SingleFileStorage`, `DailyPartitionedStorage`, `MonthlyPartitionedStorage`
- **Factory:** `create_storage()` picks the backend from `StorageFormat`
- **Dependency injection:** `TradeStationDownloader` receives its storage backend, which makes testing easy

**Data flow:**
```
TradeStation API -> TradeStationAuth (OAuth2) -> TradeStationDownloader -> StorageBackend -> Parquet
                                                                       -> csv_export (plain_data/)
                                                                       -> session_resample (session Parquet)
```

**Snapshot consistency model** (docs/plans/SNAPSHOT_CONSISTENCY_PLAN.md is normative):
- Fetches walk forward in UTC calendar-month chunks; every bar must satisfy the chunk's
  pinned inclusion rule (`chunking.bar_in_chunk` — strict overlap for Minute, unit-period
  overlap for Daily/Weekly/Monthly so the boundary-straddling bar lands in both chunks and
  is deduped). Violations raise ValidationError and stop the run.
- A full/replacement run stages month parts under `data/.staging/<store>/`, validates
  (D5 empty guard, D13 count/last-ts guards), marks the manifest `completed`, then publishes:
  single-file via tmp+fsync+copy-archive+os.replace; partitioned via the journaled
  two-rename swap (`data/.journal/`, recovered at startup, roll-forward biased).
- A per-store sidecar (`<stem>.snapshot.json` or `snapshot.meta.json`) records the vendor
  generation (`Underlying`), `last_refusal` (anti-loop: matching hash+underlying =>
  `skipped-refused`, exit 0, until config/generation changes or `--force`), `mixed_tail`
  (mid-walk roll marker; blocks incremental + exports until a publish clears it), `cleared`.
- `data/.download.lock` is an OS byte-range lock held for the whole run; a second writer
  fails fast. Startup housekeeping recovers interrupted swaps and sweeps stray `.tmp`
  files and >7-day orphaned staging.
- `--force` bypasses the refusal check and D13 comparisons; `--force-empty` archives then
  REMOVES the canonical store when the download produced zero bars (writes `cleared: true`).

## Storage Formats

`@ES` below is a symbol. With the default datetime index (`symbol_folder()` in storage.py) the folder is `@ES_index_1`; with `--no-datetime-index` it is `@ES`.

Tag rule (`store_folder()` / `bar_tag()` in storage.py): `bar_tag(interval, unit)` is `"{N}min"` for unit `Minute` (so `1min` for the base), else `"{N}{unit.lower()}"` (`1daily`, `2weekly`, `1monthly`). `store_folder(...)` is `symbol_folder(...)` for the base key, else `{symbol_folder}_{tag}` — so each bar size gets its own store under one `data_dir`.

| Format | Base (interval 1, Minute) | N-min (e.g. `--interval 5`) |
|--------|----------------------------|------------------------------|
| `single` (default) | `data/@ES_index_1_1min.parquet` | `data/@ES_index_1_5min.parquet` |
| `daily` | `data/@ES_index_1/year=2024/month=01/day=15/@ES_index_1.parquet` | `data/@ES_index_1_5min/year=2024/month=01/day=15/@ES_index_1_5min.parquet` |
| `monthly` | `data/@ES_index_1/year_month=2024-01/data-0.parquet` | `data/@ES_index_1_5min/year_month=2024-01/data-0.parquet` |

## Compression

| Algorithm | Description |
|-----------|-------------|
| `zstd` | Best compression ratio, good speed (default) |
| `snappy` | Fast, moderate compression |
| `gzip` | Good compression, slower |
| `lz4` | Fastest, lower compression |
| `none` | No compression |

## Configuration

`config.yaml` holds API credentials and settings. `config.py` `create_template_config()` writes the commented template; the repo's `config.yaml.template` is the hand-maintained example.

```yaml
tradestation:
  client_id: "..."
  client_secret: "..."
  refresh_token: "..."

data_dir: "./data"
start_date: "2007-01-01"
interval: 1                  # 1-1440 minutes
unit: "Minute"
storage_format: "single"     # single | daily | monthly (Parquet layout)
output_formats: ["parquet"]  # parquet | csv | ts_csv
ts_csv_time_basis: "local"   # _ts.txt stamps: local (default) | utc
compression: "zstd"
rate_limit_delay: 0.2
max_retries: 3
symbols: ["@ES", "@NQ"]
categories: []               # used with --all-categories
# session:                   # optional; see "Session output"
```

Config keys parsed by `config._parse_config`: `tradestation`, `data_dir`, `start_date`, `symbols`, `categories`, `storage_format`, `compression`, `output_formats`, `interval`, `unit`, `max_bars_per_request` (deprecated — downloads always chunk by month), `rate_limit_delay`, `max_retries`, `archive_retention`, `session`, `ts_csv_time_basis`. Workers and the datetime-index flag are CLI-only (`-w`, `--no-datetime-index`).

## Session output

- **Explicit sessions only.** Bars are grouped only by the session the user defines (a TradeStation `.cst` file, or custom start/end/days). Regular-session detection is not used for session output. (`attributes_ini.derive_regular_session` exists only for the `attributes.ini` of the TS ASCII export.)
- **Timestamps:** output index is **UTC naive**, bar-END stamps (a bar stamped `t` covers `(t-1, t]`), the same convention as the 1-minute data.
- **Grids are exchange-local wall clock.** Bars are anchored at each session start in the exchange timezone. The timezone comes from `metadata.json` (run `--metadata` first). Missing entries abort before download.
- **DST:** a repeated fall-back hour yields separate bars per pass. Skipped-hour grid points yield no bars. Ambiguous or nonexistent session boundaries raise `SessionError` (exit 1).
- **Days:** start days are `sun..fri`, default all six. Overnight intervals belong to their start day.
- **Parquet only:** `output_formats` must be `["parquet"]`; `interval` must be 1; not combinable with `--csv`, `--ts-csv`, `--rollcheck`, `--metadata`, or the export flags.
- **Output file:** `<data_dir>/<symbol folder>_<N>min_<session>.parquet`, e.g. `@ES_index_1_50min_custom_1900-1320.parquet`. File metadata carries `exchange_timezone` and `session_source`.
- **End-of-session marker:** parsed from `.cst` into `SessionInterval.end_of_session`, but not applied to output.
- **Modules:** `sessions.py` (parse and expand), `session_resample.py` (resample and export), `cli.py` (`resolve_session_settings`, `session_timezones`, wiring in `run_download`).

## Key Classes

- `StorageFormat`, `OutputFormat`, `Compression`, `TsCsvTimeBasis` (Enums, models.py)
- `DownloadConfig`, `SessionSettings` (dataclasses, models.py)
- `SessionInterval`, `SessionDefinition`, `Occurrence`, `SessionError` (sessions.py)
- `ConfigurationError` (config.py)
- `TradeStationAuth`, `AuthenticationError` (auth.py)
- `StorageBackend` (ABC) with `SingleFileStorage`, `DailyPartitionedStorage`, `MonthlyPartitionedStorage` (storage.py)
- `TradeStationDownloader`, `DownloadStats` (downloader.py)
- `OrdersError`, `AccountResolutionError` (orders.py); `TdproError` (tdpro.py)

## Gotchas

- **`--interval N` writes a separate store.** `bar_tag()` / `store_folder()` in storage.py give each bar size its own file or folder (`@ES_index_1_5min...`); the base key (interval 1, Minute) keeps the legacy untagged/`_1min` names. No separate `data_dir` is needed.
- **Bar timestamps are bar END** (see Session output).
- **`_ts.txt` time basis:** the TradeStation ASCII export writes exchange-local stamps by default (`ts_csv_time_basis: local`); `utc` is the alternative. The plain `.txt` export is always UTC, and `attributes.ini` SESSION columns are always exchange-local.
- **Config keys vs CLI flags:** there is no `max_workers` config key; `-w` is the only way to set workers.
- The `plain_data/` directory is a sibling of `data_dir`, not inside it.
- **Timezone handling uses the stdlib `zoneinfo`** (no `pytz`); on Windows the `tzdata` package supplies the IANA database. Stored datetimes are normalized to `datetime64[ns]` at the storage and session-write boundaries (pandas 3 default unit is ns).
