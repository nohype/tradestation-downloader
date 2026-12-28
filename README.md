# TradeStation Historical Data Downloader

Automated download of 1-minute futures data from TradeStation API with incremental updates, rate limiting, and Parquet storage.

## Features

- **OAuth2 Authentication** - Automatic token refresh
- **Incremental Updates** - Only downloads new bars since last run
- **Parallel Downloads** - Up to 4 concurrent symbol downloads (configurable)
- **Rate Limiting** - Respects API limits with configurable delays
- **Parquet Storage** - Fast, compressed columnar format
- **Resume Capability** - Interrupted downloads can be resumed
- **All US Futures** - Pre-configured list of 57 continuous contracts in 13 categories
- **Plain-text Export** - Optional CSV and TradeStation ASCII files
- **Session Bars (optional)** - Resample 1-minute bars into N-minute bars for explicitly defined sessions (see [Session Output](#session-output))

## Quick Start

### 1. Install

Requirements: **Python 3.13 or newer** (3.14 recommended) and **pandas 3.1 or newer** — pandas 2.x is not supported, because it writes different Parquet timestamp units and the stored data assumes nanosecond precision. Other dependencies (pyarrow, requests, pyyaml) are installed automatically; on Windows the `tzdata` package supplies the `zoneinfo` timezone database.

```bash
# From PyPI (recommended)
pip install tradestation-downloader

# Or from source using uv
pip install uv
uv sync

# Or standard pip from source
pip install -e .

# For development (installs pytest, pytest-cov, ruff, build, twine)
uv sync --extra dev          # or: pip install -e ".[dev]"
```

### 2. Get TradeStation API Credentials

1. Go to [TradeStation Developer Portal](https://developer.tradestation.com/)
2. Create an application
3. Get your `client_id`, `client_secret`, and `refresh_token`

### 3. Configure

Option A - Interactive setup (recommended):
```bash
tradestation-auth
```

Option B - Manual setup:
```bash
cp config.yaml.template config.yaml
# Edit config.yaml with your credentials
```

### 4. Run

After install, CLI commands are available:

```bash
# Download all configured symbols (incremental)
tradestation-download

# Download specific symbols only
tradestation-download -s "@ES" "@NQ" "@CL"

# Full download (ignore existing data)
tradestation-download --full

# Force a replacement even when a refusal guard would skip it
tradestation-download -s "@ES" --full --force

# Accept an empty result and REMOVE the store (archived first); for
# symbols whose history is legitimately gone at the vendor
tradestation-download -s "@ES" --force-empty

# Use daily or monthly partitioned storage
tradestation-download --storage-format daily
tradestation-download --storage-format monthly

# Use different compression (default: zstd)
tradestation-download --compression snappy

# Also write plain CSV / TradeStation ASCII files to plain_data/ (Parquet is still written)
tradestation-download --csv
tradestation-download --ts-csv

# _ts.txt bar stamps are exchange-local by default; 'utc' writes UTC stamps instead
tradestation-download --ts-csv --ts-csv-time-basis utc

# Bar size in minutes, 1-1440 (default: 1). N > 1 is a separate store:
# this writes @ES_index_1_5min.parquet and never touches the 1-minute file
tradestation-download --interval 5

# Fetch symbol metadata (metadata.json: exchange timezone, trading hours), then exit
tradestation-download --metadata

# List all default symbols
tradestation-download --list-symbols

# List symbol categories
tradestation-download --list-categories

# Download specific category
tradestation-download --category index

# Save without datetime index (raw format)
tradestation-download -s @ES --no-datetime-index

# Use more parallel workers for faster downloads (default: 4)
tradestation-download -w 8

# Sequential download (no parallelism)
tradestation-download -w 1

# Check whether each symbol's front contract should roll to the next
tradestation-download --rollcheck

# Roll check with a custom days-to-expiry/first-notice trigger (default: 6)
tradestation-download --rollcheck --roll-days 10
```

#### Rollover check output

`--rollcheck` prints one row per symbol and recommends `ROLL -> <next>` or
`keep <current>`. A roll is recommended when the next contract's open interest
or volume exceeds the current contract's, or when the current contract's
deadline is within `--roll-days` days (default: 6).

The `EXP/FND` column shows the deadline: the earlier of the contract's
**expiration date `{ED}`** and **first notice date `{FND}`** (the day after
which long holders may be assigned physical delivery — important for
physically-delivered contracts like CL or GC). If one date is unavailable —
e.g. cash-settled contracts have no first notice date — the other is used.
`Days` counts down to that deadline.

```
Symbol | Current        | Next           | OI next/cur | Vol next/cur | EXP/FND          | Days | Action
-------+----------------+----------------+-------------+--------------+------------------+------+-------------
@ES    | ESZ25 Dec 2025 | ESH26 Mar 2026 | 10.0%       | 2.0%         | 2025-12-19 {ED}  | 30   | keep ESZ25
@CL    | CLZ25 Dec 2025 | CLF26 Jan 2026 | 45.0%       | 60.0%        | 2025-11-20 {FND} | 5    | ROLL -> CLF26
```

> **Note:** On Windows, the `@` symbol has special meaning in CMD/PowerShell.
> Always quote symbols: `"@ES"` instead of `@ES`.

Or run directly with Python:

```bash
python tradestation_downloader.py
python tradestation_downloader.py -s "@ES" "@NQ" "@CL"
```

## Configuration

Edit `config.yaml`:

```yaml
tradestation:
  client_id: "YOUR_CLIENT_ID"
  client_secret: "YOUR_CLIENT_SECRET"
  refresh_token: "YOUR_REFRESH_TOKEN"

data_dir: "./data"
start_date: "2007-01-01"
interval: 1               # bar size in minutes, 1-1440
unit: "Minute"
storage_format: "single"  # single, daily, or monthly
compression: "zstd"       # zstd, snappy, gzip, lz4, or none
output_formats:           # parquet (default), csv, ts_csv
  - "parquet"
ts_csv_time_basis: "local"  # _ts.txt bar stamps: local (default, exchange wall-clock) or utc
rate_limit_delay: 0.2     # seconds between API requests
max_retries: 3

symbols:
  - "@ES"    # E-mini S&P 500
  - "@NQ"    # E-mini Nasdaq 100
  # ... add more symbols
categories: []            # e.g. ["index", "energy"]; used with --all-categories

# session:               # optional, see "Session Output"
#   start: "19:00"
#   end: "13:20"
#   bar_minutes: 50
```

Notes:
- Parallel workers are set with `-w` / `--workers` (default 4, 1 = sequential). There is no config key for them.
- CLI flags override config values: `-s` (symbols), `--storage-format`, `--compression`, `--interval`, `--csv`/`--ts-csv`/`--parquet` (output formats), `--ts-csv-time-basis` (ts_csv time basis), and the `--session-*` flags.

## Output Format

Data is saved as Parquet files in `data_dir`. The layout depends on `storage_format` (config) or `--storage-format`; `single` is the default. With the default datetime index, folder names carry an `_index_1` suffix (see [DateTime Index Mode](#datetime-index-mode)).

Each bar size is its own store. The 1-minute base names are unchanged (`@ES_index_1_1min.parquet`, or the untagged `@ES_index_1/` partition folders). `--interval N` with N > 1 (or a `unit` other than `Minute`) writes a separate store whose name carries a `_{N}min` or `_{N}{unit}` tag: `@ES_index_1_5min.parquet` for single files, `@ES_index_1_5min/` for daily and monthly partitions. Incremental updates and `--full` read and write only the store for the configured interval and unit.

**Single file (default):**
```
data/
├── @ES_index_1_1min.parquet
├── @NQ_index_1_1min.parquet
└── @CL_index_1_1min.parquet
```

**Daily partitions (`--storage-format daily`):**
```
data/
└── @ES_index_1/
    └── year=2024/month=01/day=15/@ES_index_1.parquet
```

**Monthly partitions (`--storage-format monthly`):**
```
data/
├── @ES_index_1/
│   ├── year_month=2024-01/data-0.parquet
│   ├── year_month=2024-02/data-0.parquet
│   └── ...
└── @NQ_index_1/
    └── ...
```

Each row is one 1-minute bar. Columns (`_OUTPUT_COLUMNS` in `tradestation/downloader.py`):

| Column | Type | Description |
|--------|------|-------------|
| datetime | datetime | Bar timestamp, UTC. The index in default mode; a regular column with `--no-datetime-index` |
| open, high, low, close | float | OHLC prices |
| volume | int | Total volume |
| up_volume, down_volume | int | Volume split by up / down ticks |
| up_ticks, down_ticks | int | Up / down tick counts |
| open_interest | int | Open interest |
| total_ticks | int | Total tick count |

Timestamps are **bar END** stamps: a bar stamped `t` covers the minute `(t-1 min, t]`. The downloader drops the newest bar, which may still be incomplete, so it is stored on a later run.

> **Note: `--interval` stores.** With N > 1, `--interval N` writes a separate `_{N}min` store (e.g. `@ES_index_1_5min.parquet`); it never writes the 1-minute store, and each interval keeps its own incremental progress. `--csv` and `--ts-csv` require interval 1 (plain-text names carry no interval), as does session output. If an older version already wrote N-minute bars into the 1-minute store, repair it with this procedure: (1) back up the affected files or folders; (2) confirm `interval: 1` and `unit: Minute` in config; (3) run `tradestation-download --full`. Note that stamps outside the 1-minute history depth stay contaminated even after a 1-minute `--full`, because the 1-minute API does not return them.

### Plain-text output

- `--csv` (or `output_formats: [csv]`) writes `plain_data/<symbol>.txt`. `--ts-csv` writes `plain_data/<symbol>_ts.txt` and `plain_data/attributes.ini` in TradeStation's third-party ASCII format. `plain_data` is a sibling of `data_dir`. The export runs after the Parquet download, and Parquet is always written too. `<symbol>.txt` bar stamps are always UTC. `<symbol>_ts.txt` bar stamps are exchange-local by default, as TradeStation's ASCII third-party spec requires; `ts_csv_time_basis: "utc"` (or `--ts-csv-time-basis utc`) writes UTC stamps instead. A repeated fall-back hour is written twice with identical stamps in the local output, a limitation of the format. `attributes.ini` SESSION columns are exchange-local in both modes.
- `--export-csv` / `--export-ts-csv` export the existing Parquet data and exit without downloading.
- `--metadata` writes `data_dir/metadata.json`. The ASCII export reads it for `attributes.ini` and regenerates it when it is missing or incomplete. Session output also reads its exchange timezone (see [Session Output](#session-output)).
- The `--csv` / `--ts-csv` / `--export-*` / `--metadata` / `--rollcheck` flags cannot be combined with `--session-*` flags.

## DateTime Index Mode

By default, data is saved with `datetime` as the DataFrame index, enabling pandas time-series operations like `resample()` and time-based slicing. This adds an `_index_1` suffix to folder names.

**Default (recommended):**
```bash
tradestation-download -s @ES
```
→ Creates `@ES_index_1/` folder with datetime as index

**Raw format (datetime as column):**
```bash
tradestation-download -s @ES --no-datetime-index
```
→ Creates `@ES/` folder with datetime as regular column

**Why use datetime index?**
- `df.resample('5min')` works directly
- Time slicing: `df['2024-01':'2024-06']`
- Compatible with pandas time-series functions
- Matches common conventions for OHLCV data

**Folder structure with index (default):**
```
data/
├── @ES_index_1/
│   ├── year_month=2024-01/data-0.parquet
│   └── year_month=2024-02/data-0.parquet
└── @NQ_index_1/
    └── ...
```

## Snapshot Consistency

Each stored bar series is one coherent vendor generation — the downloader
treats every store as a snapshot to be published atomically, never a pile of
incrementally edited files.

**How a download works.** Every run fetches data in UTC calendar-month
chunks walking forward from `start_date` (full) or from just before the
last stored bar (incremental). A full/replacement run stages each month's
bars under `data/.staging/`, validates the assembled snapshot (strictly
increasing stamps, per-chunk caps, no empty snapshot, no large count or
last-timestamp regression versus the current store), then publishes
atomically. Incremental runs append only new bars, bracketed by vendor
generation checks (see below), and the previous store is never modified
until the replacement is fully staged and validated.

**Roll detection.** Continuous symbols (`@ES`, `@NG`, ...) get their
history silently restated by the vendor at every contract roll. Each run
fetches the symbol's details before and after downloading and compares the
`Underlying` field against the sidecar's record. A changed underlying
forces a full replacement; a flip detected mid-download flags the store
`mixed_tail` and immediately re-downloads it. Symbols whose details carry
no `Underlying` (individual contracts, equities, custom continuous) simply
skip detection — they download normally.

**Safety rails.**

- A refused replacement keeps the old store and records `last_refusal` in
  the sidecar; subsequent runs report `skipped-refused` (exit 0) until the
  config or the vendor generation changes — `--force` retries immediately.
- A zero-bar download never replaces a non-empty store. `--force-empty`
  archives then *removes* the canonical store (it does not write an empty
  file) and records `cleared: true`.
- A crashed download resumes next run: months already staged and verified
  are skipped, anything torn or mismatched is re-fetched.
- The previous generation is preserved under
  `data/.archive/<store>/<timestamp>/` before every replacement
  (`archive_retention` controls how many are kept; default 2, 0 keeps
  nothing — dangerous).
- An OS-level lock (`data/.download.lock`) makes simultaneous writer runs
  fail fast instead of corrupting each other.

**Data-dir internals** (all hidden from `list_symbols` / format detection):

| Path | Purpose |
|------|---------|
| `<store>.snapshot.json` / `snapshot.meta.json` | sidecar: generation, refusal, `mixed_tail`, `cleared` |
| `.staging/` | resumable month-part staging + manifests |
| `.archive/` | prior generations, timestamped |
| `.journal/` | interrupted partitioned-swap recovery state |
| `.download.lock` | single-writer lock (never deleted) |

**Mixed-tail gating.** While a store is flagged `mixed_tail` (post-roll
bars were appended onto pre-roll history and the remedy failed), it is
excluded — with a loud warning — from CSV/TS-CSV exports (including
export-only runs) and session output until a successful publish clears
the flag.

**Known limitations** (honest capability framing):

- The vendor can rewrite history at any time; only `Underlying` changes
  are detected, so a same-contract restatement is invisible by design.
- Directory swaps are not atomic on Windows — the journaled two-rename
  protocol plus startup recovery bounds the window to a crash landing
  *between* the two renames, which is detected and completed/rolled back.
- The writer lock is an OS byte-range lock: it is released automatically
  if the holder dies, but it is not reliable across NFS/multi-host mounts —
  keep one writer host per `data_dir`.

## Session Output

Session output resamples the stored 1-minute bars into N-minute bars for sessions you define explicitly. It is optional. Without a session, the downloader writes only the 1-minute data described above.

**Sources (exactly one):**
- A TradeStation `.cst` session file: `--session-file PATH`, or `session: {file: ...}` in config. Both binary `.cst` layouts are read.
- A custom session: `--session-start HH:MM --session-end HH:MM [--session-days ...]`, or `session: {start, end, days}` in config.

`--session-bar-minutes N` (or `bar_minutes:` in config) is required, 1-1440. CLI flags override the config `session:` section field by field. A file source cannot be mixed with a start/end/days source across the CLI and config (exit 1).

```bash
# Custom session 19:00 -> 13:20 (overnight), 50-minute bars
tradestation-download -s @ES --session-start 19:00 --session-end 13:20 --session-bar-minutes 50

# Session from a TradeStation .cst file, 60-minute bars
tradestation-download -s @ES --session-file sessions/1800-1700.cst --session-bar-minutes 60
```

```yaml
# config.yaml: exactly one source, bar_minutes required, interval must be 1
session:
  start: "19:00"
  end: "13:20"
  days: ["sun", "mon", "tue", "wed", "thu", "fri"]   # optional; default sun..fri
  bar_minutes: 50
```

**Rules:**
- **Explicit sessions only.** Bars are grouped only by the sessions you define; hours are never detected from the data for session output. The only thing read from `metadata.json` is the exchange timezone, so run `tradestation-download --metadata` first. A missing symbol entry, or an exchange with no timezone mapping, aborts with exit 1 before any download. The regular-session derivation that feeds `attributes.ini` for `--ts-csv` is separate and does not affect session output.
- **Days.** `--session-days` / `days` take start days from `sun`, `mon`, `tue`, `wed`, `thu`, `fri`. The default is all six. Saturday is not allowed. An overnight session belongs to its start day: `days: [sun]` with 19:00 to 13:20 covers Sunday 19:00 through Monday 13:20.
- **Grid.** Bars are anchored at each session start, using the exchange's local wall-clock time. The last bar of a session is cut at the session end.
- **Timestamps.** Output is naive UTC, like the 1-minute data, and each stamp is the bar END.
- **DST.** A repeated fall-back hour produces separate bars for each pass; they are not merged. Grid points in a skipped spring-forward hour produce no bars. If a session start or end is ambiguous or nonexistent in the exchange timezone, the symbol aborts with exit 1 and no session file is written for it. Symbols processed earlier in the same run keep their files, and the 1-minute download is still saved.
- **Parquet only.** Session output requires `output_formats` to be just `parquet` and `interval` to be 1. It cannot be combined with `--csv`, `--ts-csv`, `--rollcheck`, `--metadata`, `--export-csv`, or `--export-ts-csv`.
- **Input.** Session files are built from the 1-minute Parquet in `data_dir`, in the configured storage format. Symbols that failed to download in the run are skipped, and symbols without 1-minute data are skipped with a warning. Each session file is rewritten in full on every run.
- **Exit codes.** Configuration and session errors exit 1. Ctrl-C exits 130.

**Output file naming:** `<data_dir>/<symbol folder>_<N>min_<session>.parquet`, where the symbol folder is `@ES_index_1` (or `@ES` with `--no-datetime-index`).

| Session | Example file |
|---------|--------------|
| `1800-1700.cst` (session name = file stem, trailing `_1min` removed) | `@ES_index_1_60min_1800-1700.parquet` |
| Custom 19:00-13:20, default days | `@ES_index_1_50min_custom_1900-1320.parquet` |
| Custom 19:00-13:20, `--session-days mon tue` | `@ES_index_1_50min_custom_1900-1320_MT.parquet` |

Each session file's Parquet metadata records `exchange_timezone` (the zone that defines the session's wall clock) and `session_source` (`file` or `custom`). The index itself is always UTC.

The `.cst` end-of-session flag is parsed, but it does not change the output.

## Orders Mode

Download historical orders for the logged-in TradeStation account to a CSV file. `orders` must be the first argument after the program name; only the `tradestation:` credentials section of `config.yaml` is used (symbols, `data_dir`, storage format, etc. are ignored). Orders are cached incrementally as Parquet under `orders/cache/<account_id>/`, so repeat runs only download not-yet-cached data.

```bash
tradestation-download orders                          # all history, auto account
tradestation-download orders -s 2024-01-01 -e 2025-01-31
tradestation-download orders -s 2024 -e 2024-06       # year / year-month forms
tradestation-download orders --full -o my_orders.csv
tradestation-download orders -a 12345678 -s 2025-01-01 -e latest
tradestation-download orders --include-open            # also include still-open orders
```

| Flag | Long | Default | Description |
|------|------|---------|-------------|
| `-c` | `--config` | `config.yaml` | Path to configuration file |
| | `--full` | off | Discard existing local order cache and re-download everything |
| | `--include-open` | off | Include open orders (default: only closed orders are downloaded) |
| `-s` | `--start` | `earliest` (today − 729 days) | Start date: `YYYY-MM-DD`, `YYYY-MM`, `YYYY`, or `earliest` |
| `-e` | `--end` | `latest` (today) | End date: `YYYY-MM-DD`, `YYYY-MM`, `YYYY`, or `latest` |
| `-o` | `--out` | `orders/<account>_<start>_<end>.csv` | Output CSV path |
| `-a` | `--account` | auto (single account) | TradeStation account ID (required with multiple accounts) |
| `-v` | `--verbose` | off | Enable verbose (debug) logging |

**Output and cache layout:**

```
orders/
├── cache/
│   └── <account_id>/
│       ├── orders.parquet        # incremental order cache
│       └── coverage.json         # which span has been fetched
└── <account_id>_<start>_<end>.csv   # e.g. 12345678_2025-01-01_2026-10-17.csv
```

The CSV is generated from the cache for the requested `--start`/`--end` span and always replaced. Note the API only provides roughly the last 730 days of order history.

### Converting orders to TradingDiary Pro

`orders-to-tdpro` converts an orders CSV into the 17-column format TradingDiary Pro's Excel Importer expects — futures only. Each executed leg becomes one trade row: buys are positive quantities, sells are negative. Contract multipliers come from a small built-in table (CME-verified: MES=5, MNG=1000, 1OZ=1) and can be added or overridden with `-m ROOT=VALUE`; an unknown underlying root fails with an error naming the missing roots. `Conversion rate` is left empty so TD Pro applies its own FX rate, unless `--fx BASE` is given (see below). Order datetimes are written as naive UTC (as stored in the orders CSV) — TD Pro will show them as-is, so users in other timezones should be aware.

```bash
uv run orders-to-tdpro orders/<account_id>_<start>_<end>.csv
uv run orders-to-tdpro orders/orders.csv -o tdpro_import.csv
uv run orders-to-tdpro orders/orders.csv -m ES=50 -m MGC=10
uv run orders-to-tdpro orders/orders.csv --fx EUR
```

| Flag | Long | Default | Description |
|------|------|---------|-------------|
| `-o` | `--out` | `<input_stem>_tdpro.csv` next to input | Output CSV path |
| `-m` | `--multiplier` | built-in table only | Add/override a contract point value as `ROOT=VALUE`; repeatable |
| | `--fx` | off (column empty) | Fill Conversion rate with ECB daily reference rates to `BASE` (e.g. `EUR`) |
| | `--fx-date` | `berlin` | Calendar date for the ECB rate lookup: `berlin` = German-local fill date (tax-relevant), `utc` = recorded date. Requires `--fx` |
| `-v` | `--verbose` | off | Enable verbose (debug) logging |

`--fx EUR` writes the official **ECB Euro-Referenzkurs** per leg date into `Conversion rate` — the per-leg conversion mandated for German tax reporting (R 34c Abs. 1 EStR / § 20 Abs. 4 Satz 1 EStG). The ECB publishes around **16:00 CET** on TARGET working days. The cache records each fetch's coverage only through the newest publication the ECB actually returned — a run before (or during a delayed) publication never claims the unpublished day, so re-running after the publication lands refetches once and picks up the same-day rate. A fill needing a rate that isn't published yet gets the last published rate plus a warning to re-run later. Rate dates are the fill's German-local (Europe/Berlin) calendar date by default — e.g. fills late Sunday evening UTC count as Monday fills during CEST but remain Sunday-dated during CET; `--fx-date utc` uses the recorded UTC date instead. Weekend/holiday dates resolve to the last previously published rate.

Rates cache to `orders/fx_cache/<CCY>.json` — human-inspectable files recording both the published rates and the fetched date windows that prove coverage. A currency is only re-fetched when its cached windows cannot cover the needed dates; deleting a currency's file forces a clean re-fetch.

Note on `Commission`: TD Pro treats that column as **base currency** — it never applies `Conversion rate` to it. Under `--fx` the converter therefore writes each fill's fee already converted (USD fee × leg rate), so cost basis and proceeds come out tax-correct; without `--fx` the column carries the order's currency, which is only correct when TD Pro's base currency matches it.

`-m` values are not persisted — repeat the flag on each run that needs them.

## Loading Data

```python
import pandas as pd

# Load one symbol stored as monthly partitions (datetime is the UTC index)
df = pd.read_parquet("data/@ES_index_1")
print(df.head())

# Resample to 5-minute bars (works because datetime is the index)
df_5min = df.resample('5min').agg({
    'open': 'first', 'high': 'max', 'low': 'min', 'close': 'last', 'volume': 'sum'
}).dropna()

# Time-based slicing
df_2024 = df['2024-01':'2024-12']

# Load a single-file symbol (the default storage format)
df = pd.read_parquet("data/@ES_index_1_1min.parquet")
```

## Python API

```bash
pip install tradestation-downloader
```

Use programmatically in your project:

```python
from tradestation import TradeStationDownloader, DownloadConfig, StorageFormat, Compression

config = DownloadConfig(
    client_id="your_client_id",
    client_secret="your_client_secret",
    refresh_token="your_refresh_token",
    symbols=["@ES"],
    data_dir="./data",
    start_date="2020-01-01",
    storage_format=StorageFormat.SINGLE,
    compression=Compression.ZSTD,  # or SNAPPY, GZIP, LZ4, NONE
    max_workers=4,  # parallel downloads (1 = sequential)
)

downloader = TradeStationDownloader(config)
# download_all() returns a DownloadStats object; data is written to data_dir as Parquet
stats = downloader.download_all()
print(f"Downloaded {stats.bars_downloaded} bars")
print(f"Processed {stats.symbols_processed} symbols")
print(f"Errors: {stats.errors}, failed: {stats.failed_symbols}")

# Load a symbol back with the storage backend (default single-file layout)
from pathlib import Path
from tradestation import StorageFormat, create_storage

storage = create_storage(StorageFormat.SINGLE, Path("./data"))
es_df = storage.load("@ES")
print(es_df.head())
```

Or load from config file:

```python
from tradestation import TradeStationDownloader, load_config

config = load_config("config.yaml")
config.symbols = ["@ES", "@NQ"]  # Override symbols

downloader = TradeStationDownloader(config)
downloader.download_all()
```

## Scheduling Daily Updates

### Linux/Mac (cron)

```bash
# Edit crontab
crontab -e

# Add line to run daily at 6 AM
0 6 * * * cd /path/to/tradestation_downloader && python tradestation_downloader.py >> logs/download.log 2>&1
```

### Windows (Task Scheduler)

1. Open Task Scheduler
2. Create Basic Task
3. Set trigger: Daily at 6:00 AM
4. Action: Start a program
5. Program: `python`
6. Arguments: `C:\path\to\tradestation_downloader.py`
7. Start in: `C:\path\to\tradestation_downloader`

## Data Validation

```python
import pandas as pd
from pathlib import Path

data_dir = Path("./data")

# Single-file layout (default); datetime is the UTC index
for f in data_dir.glob("*_index_1_1min.parquet"):
    df = pd.read_parquet(f)
    symbol = f.stem.replace("_index_1_1min", "")
    
    print(f"{symbol}:")
    print(f"  Date range: {df.index.min()} to {df.index.max()}")
    print(f"  Total bars: {len(df):,}")
    print(f"  Gaps over 2 min (includes weekends/holidays): {df.index.to_series().diff().gt(pd.Timedelta(minutes=2)).sum()}")
    print()
```

## Troubleshooting

### "401 Unauthorized" Error

Your refresh token may have expired. Run `tradestation-auth` to get a new one.

### "429 Rate Limited" Error

The script handles this automatically, but if persistent:
- Reduce the number of workers (e.g., `-w 2`)
- Increase `rate_limit_delay` in config
- Reduce number of symbols per run

TradeStation allows 500 requests per 5-minute window for bar chart data. The default settings (4 workers, 0.2s delay) stay well within these limits.

### Missing Data

Some symbols may not have data going back to 2007. Check TradeStation's data availability for specific contracts.

### Large Download Size

1-minute data from 2007 is ~500MB-1GB per symbol. Total for all US futures: ~30-50GB.

## Default Symbols

Run `tradestation-download --list-symbols` to see all 57 default symbols, or `--list-categories` for the category names. Use `--category NAME` to download one category.

- **index**: @ES, @NQ, @YM, @RTY, @EMD, @SMC
- **micro_index**: @MES, @MNQ, @MYM, @M2K
- **energy**: @CL, @NG, @RB, @HO
- **micro_energy**: @MCL, @MNG
- **metals**: @GC, @SI, @HG, @PL, @PA
- **micro_metals**: @MGC, @SIL, @MHG
- **treasuries**: @US, @TY, @FV, @TU, @UB, @TEN
- **grains**: @C, @S, @W, @KW, @BO, @SM
- **softs**: @KC, @SB, @CT, @CC, @OJ, @LBR
- **meats**: @LC, @LH, @FC
- **currencies**: @EC, @JY, @BP, @AD, @CD, @SF, @DX
- **volatility**: @VX
- **crypto**: @BTC, @ETH, @MBT, @MET

## License

MIT License - Free to use and modify.

## Support

For TradeStation API issues: [TradeStation Developer Support](https://developer.tradestation.com/)
