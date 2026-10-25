# Custom Sessions Plan (TS Desktop-compatible N-minute bars)

Status: planned (no code written). Owner: PM. Companion docs: `ORDERS_MODE_PLAN.md`, `TDPRO_CONVERTER_PLAN.md`.
Revision note: session detection from data or metadata is removed (user decision, FINAL). Every session is explicit: a `.cst` file, or custom start/end (+ optional days).

**Superseded (output time convention only) by `SESSIONS_UTC_PLAN.md`.** Session output is UTC naive, the same convention as the base 1-minute data and all plain exports. Occurrences and the bucket grid stay exchange-local wall clock; each wall-clock grid point maps to UTC edges. On a fall-back transition the repeated hour yields separate buckets (one per pass); on spring-forward the skipped hour simply has no edges. A session boundary that is ambiguous or nonexistent in the exchange zone raises `SessionError` and aborts the export (exit 1). The `exchange_timezone` parquet metadata is the zone that defines the wall clock, not the index zone. One-line pointers are placed at 3.1, 3.2, 3.5, R2, and R7 below.

## 1. Goal and scope

**Goal.** Reproduce TradeStation Desktop (TS Desktop) futures bar behavior for explicitly specified sessions: resample 1-min bars into N-minute bars per session interval, anchored at each interval's start, truncated at the interval's end, timestamped as bucket end in exchange-local time.

**Network use.** Session export is offline: it reads local 1-minute parquet and `metadata.json` (read-only) and never calls the API. A CLI session run first checks the session time-zone metadata (3.6 step 2, before any download), then performs the normal incremental download (3.6 step 3), so that run needs network and credentials.

**In scope**
- Session definition from a TS Desktop `.cst` file (path), used as-is, or from an explicit custom start/end (+ optional days).
- Session from `config.yaml` (`session:` section) with CLI override.
- Parsing and storing the `.cst` end-of-session marker on the interval model.
- Resampling into `<SYMBOL>_<N>min_<session>.parquet` in `data_dir`.

**Explicitly out of scope (this iteration)**
- Detecting sessions of any kind from local 1-minute data, `metadata.json`, or any API. A session is never inferred. `metadata.json` is read only (never written, refreshed, or regenerated), and only for the exchange time zone.
- Applying the end-of-session marker in any way to the output (parsed and stored only).
- CSV / TS-CSV output in session mode (error, YAGNI).
- Holiday, early-close, or weekend knowledge of any kind (non-trading time is simply absent).
- Any change to how 1-minute base data is downloaded or stored.
- Fixing the known `.cst` mismatches listed in section 2.3 (documented, not corrected).

## 2. Verified facts (evidence)

### 2.1 Existing code paths investigated

| Topic | Location | Fact |
|---|---|---|
| Timezone lookup | `tradestation/metadata.py:32-55` `EXCHANGE_TIMEZONES`, `get_exchange_timezone` | CME/CBOT = `America/Chicago`, COMEX/NYMEX = `America/New_York`, etc. Returns `None` for unknown exchanges. |
| Timezone per symbol | `tradestation/attributes_ini.py:102-109` `entry_timezone(entry)` | `metadata.json` `downloaded_data.exchange_timezone`, falling back to the Exchange mapping (`api.Exchange`). Entry shape: top-level `symbols[<symbol>]` (`attributes_ini.py:143`) with `api` and `downloaded_data` dicts. Used ONLY to obtain the exchange time zone; `metadata.json` is not used to define sessions. |
| UTC -> local conversion | `tradestation/metadata.py:58-72` `convert_df_timezone(df, to_tz)` | `tz_localize("UTC").tz_convert(ZoneInfo).tz_localize(None)`: DST-aware per bar, returns naive local wall-clock time. Accepts DatetimeIndex or `datetime` column. |
| Existing timezone pipeline | `tradestation/csv_export.py:160-200` (`run_export_ts_csv`) | `ensure_metadata` (line 166) -> `entry_timezone` (181) -> `convert_df_timezone(df, tz)` (189). Session mode reuses only the `entry_timezone` -> `convert_df_timezone` steps. It reads `metadata.json` read-only via `attributes_ini.load_metadata` (line 41) and the RAW entry `symbols[<symbol>]` (NOT `find_metadata_entry`, line 134; see 3.3 C1), and never calls `ensure_metadata` (line 161), `run_metadata`, or any API (3.3, R5). |
| Metadata-to-config cycle | `tradestation/metadata.py:15` imports `config.load_config`; `attributes_ini.py:16` imports `metadata` | Import-cycle risk. `sessions.py` must not import `config`, `metadata`, or `attributes_ini` (3.2, R4). |
| Stored timestamps | `tradestation/downloader.py:353-380` `_bars_to_dataframe` | API `TimeStamp` converted to **UTC naive** (`tz_convert(None)`, lines 360-361). `README.md:181` documents "Bar timestamp (UTC)". `_fetch_bars` uses `datetime.now(UTC)` (line 265). Conclusion: base 1-min data is **UTC naive**. |
| Column set | `tradestation/downloader.py:24-41` | `_COLUMN_MAP` / `_OUTPUT_COLUMNS`: `datetime, open, high, low, close, volume, up_volume, down_volume, up_ticks, down_ticks, open_interest, total_ticks`. Numeric coercion at 366-376; `open_interest`, `total_ticks` are `Int64`. |
| Storage naming | `tradestation/storage.py:51-53` `_get_symbol_folder` -> `f"{symbol}_index_1"` when `datetime_index`; `storage.py:124-126` `SingleFileStorage._get_filepath` -> `{folder}_1min.parquet`; `storage.py:143-144` `list_symbols` globs `*_1min.parquet` | Existing base file on disk: `data/@S_index_1_1min.parquet` (confirmed present). A file named `@S_index_1_50min_...parquet` does not match `*_1min.parquet`, so it is not mistaken for a symbol. Session names must also never end in `_1min` (the sanitizer strips trailing `_1min` repeatedly from the `.cst` stem, 3.5, L1); otherwise `X_1min.cst` would yield `@S_index_1_50min_X_1min.parquet`, a phantom symbol. |
| Storage compression | `tradestation/storage.py:44-49` | `"none"` is mapped to `None` for pandas. Reuse the same mapping. |
| Config parsing | `tradestation/config.py:99-171` `_parse_config` | Validates interval (144-153), output_formats (133-142), builds `DownloadConfig` (155-171). No `session` key exists yet. |
| Dataclass | `tradestation/models.py:63-107` `DownloadConfig` | Fields 67-86; `__post_init__` 88-107 validates interval and output formats. `config_path` already exists (line 86). |
| CLI | `tradestation/cli.py:49-194` `create_download_parser`; `-s/--symbols` at line 77; `--interval` at 119-123 (sets the **API download interval**); `--csv`/`--ts-csv` at 105-117; `run_download` at 431-533 | `-s` is taken by `--symbols`. `-e` is only used by the separate `orders` parser. **No existing flag contains "session".** `--interval` must not be reused for N (it changes the API request). |
| Download-then-export hook | `tradestation/downloader.py:98-134` `download_all` | Plain-text export runs after the download at lines 124-126 (`_export_to_plain_text`). Session export should run at the same stage, from `cli.run_download`. |
| Test setup | `tests/conftest.py:9-13` | Only `temp_data_dir` fixture. Test files are per-feature (`test_metadata.py`, `test_csv_export*.py`, `test_cli.py`, `test_config.py`). |
| Tooling | `pyproject.toml` | `requires-python >=3.13`; `ruff` line-length 100, rules E,W,F,I,B (+ others); pytest `testpaths=["tests"]`, addopts include `--cov`. |
| Local data state | `data/` | Contains `@S_index_1_1min.parquet`, `metadata.json`, and 29 other 1-min parquet files (30 `*_1min.parquet` in total; verified by directory listing: 31 entries incl. `metadata.json`); `config.yaml` exists at repo root (credentials present; not validated here). `metadata.json` is used only for the exchange time zone. |

### 2.2 `.cst` file formats (decoded in a prior investigation; cite, do not re-decode)

Files: `docs/example_data/Sessions/*.cst` (23 files). Copy to `tests/fixtures/sessions/` (subtask 1.1).

**Format A: "SessionExtVer001"** (19 files, including `247.cst`). Little-endian.
- Starts with `FF FE FF`, `u8 n`, `n` UTF-16LE chars `SessionExtVer001`.
- Then `FF FE FF`, `u8 n`, `n` UTF-16LE chars: the template. Structure: one brace block per template, with the `<N:...>` groups concatenated inside it, e.g. `{v1}{255}{<2:...;...><2:...>...(*-*)}`.
- Then `i32 R` = total number of intervals.
- Then `R` records, each: `FF FE FF`, `u8 n`, `n` UTF-16LE chars (label, may be empty), `f64 start_tod`, `f64 end_tod` (redundant), `i32 startDOW`, `i32 endDOW`, `i32 flag`, `i32 zero`. File ends after the last record.
- Template group `<N:f0,f1,f2,f3,f4,f5>`: `N` = number of `;`-separated intervals in the group.
  - `f0` = START in minutes from Sunday 00:00 (Sun=0, Mon=1440, ..., Sat=8640).
  - `f1` = DURATION in minutes (not an end time; end = `f0 + f1`).
  - `f2`, `f3`, `f5` always 0 (meaning unknown).
  - `f4` = flag: 0 on earlier intervals of a multi-interval group, 1 on the last interval of the group.
- Example: `<1:1980,260,0,0,1,0>` = Mon 09:00 to 13:20. `<1:1080,1380,...>` = Sun 18:00 + 23h = Mon 17:00.

**Format B: "CSTMP001"** (4 files: `24 Hour.cst`, `US Stock with Pre-market.cst`, `US Stock with Post-market.cst`, `US Stock with Pre & Post Market.cst`). No BOM.
- `u8 8`, ASCII `CSTMP001`.
- `u8 n` + ASCII `N:s,e,0,0,flag;...`. `N` = TOTAL interval count. `s` and `e` are ABSOLUTE minutes from Sunday 00:00, and `e` is an END (duration = `e - s`). `flag` has the same meaning as in Format A.
- `i32 R` (= N), then `R` records: `u8 n`, ASCII label, `f64`, `f64`, then 3 `i32` `[startDOW, endDOW, flag]` (no fourth int).
- `24 Hour.cst` = Mon-Fri 00:00 to next-day 00:00 (5 intervals, **no Sunday interval**). US Stock files are Mon-Fri only.

**Verified examples**
- `0829-2359-SPLIT.cst`: Mon-Fri 08:29-15:59 (flag 0) and 17:29-23:59 (flag 1). The marker sits on the 23:59 interval only, matching TS Desktop, which shows end-of-session at 23:59.
- `1800-1700.cst`: Sun-Thu 18:00 to next-day 17:00 (overnight).

### 2.3 Known mismatches (documented facts; do NOT "fix" them)
- `0040-1600.cst` encodes 04:00-16:00 (file name says 00:40; embedded label says 0400-1600). The interval is used as encoded.
- `0700-1557.cst`: Monday is 07:00-15:00 (flag 0) plus 15:01-16:00 (flag 1). Used as encoded.
- `247.cst` has a 1-minute gap Sat 23:59 to Sun 00:00. Used as encoded.

### 2.4 Reference behavior (TS Desktop, verified by user)
Bucket algorithm and acceptance examples A-C are in sections 3 and 4. Interpretation of the examples is final.

### 2.5 Live data check (bar-end timestamp convention)

Scratch script (read-only, outside the repo) on `data/@S_index_1_1min.parquet`: 2,637,128 rows, UTC naive, 2015-01-02 14:31 to 2026-08-14 18:19. Converted with `metadata.convert_df_timezone(df, "America/Chicago")` (`get_exchange_timezone("CBOT")`), exactly as `csv_export.py` does. Overnight occurrences grouped by `date(stamp - 14h)`.

- **Timestamp convention = BAR-END (verified).** No stamp `19:00` exists in any occurrence. 2,885 occurrences first-stamp at `19:01`. `13:20` is the last stamp in 2,770 occurrences; `13:19` is present 2,771 times; `13:21` never occurs. Example 2026-08-11 -> 08-12: first stamps `19:01, 19:02, 19:03, 19:04`, last stamps `13:17, 13:18, 13:19, 13:20` (938 bars). A bar-open reading would need a 19:00 bar (absent) and a bar 13:20-13:21 after the CBOT close (impossible).
- This fact is used for bucket membership only (3.1). It says nothing about which sessions to use; sessions are always explicit.

## 3. Design

### 3.1 Semantics (final)

- **Interval:** `[S, E)` with `S` = occurrence start (exchange-local), `E = S + duration`.
  - Custom: `E` is the explicit `end` the user gave (on the start day, or the next day if the interval is overnight). Taken verbatim from the user.
  - `.cst`: `E = S + duration` from the file, as encoded.
- **Occurrences:** every recurring interval produces one occurrence per START day (an overnight interval yields one occurrence spanning two calendar days), even without trades. Intervals never overlap.
- **Bar-end convention (DECIDED; verified in 2.5):** a 1-min bar with stamp `t` covers `(t-1, t]`. Stored and API `TimeStamp` are bar END.
- **Bucketing per occurrence:** for `k = 0, 1, 2, ...`: `lo = S + k*N min`, `hi = min(lo + N, E)`, stop when `lo >= E`. Bucket `(lo, hi]` holds the bars with `lo < t <= hi`.
- **Occurrence bar membership:** an occurrence `[S, E)` holds the bars with `S < t <= E`. Its first bar is stamped `S+1min`; its last bar is stamped `E`. A bar stamped `E+1min` is outside it.
- **OHLCV (Q3 ruling, final):** from 1-min bars with stamp in `(lo, hi]`. `open` = first, `high` = max, `low` = min, `close` = last. Sum `volume`, `up_volume`, `down_volume`, `up_ticks`, `down_ticks`, `total_ticks`. `open_interest` = LAST value in the bucket (not summed). Column list verified from `tradestation/downloader.py:24-41` (`_OUTPUT_COLUMNS`): `datetime, open, high, low, close, volume, up_volume, down_volume, up_ticks, down_ticks, open_interest, total_ticks`. Output has `datetime` as index plus the other 11 columns.
- **Empty buckets dropped.** No bar is cut at trading gaps; only the interval end clips a bucket.
- **Output timestamp** = `hi` (bucket end, clipped to `E`), UTC naive (superseded: was exchange-local naive; see `SESSIONS_UTC_PLAN.md`). Already bar-end, so no shift is applied.
- **Minute bars outside every interval are ignored.**
- **End-of-session marker** (`end_of_session: bool`, Q5 ruling, final): parsed and stored on `SessionInterval`. It is `False` for custom intervals and comes from the `.cst` flag for file intervals. It MUST NOT change output in this iteration. A test asserts identical output with the flag flipped.
- **Trading-time boundaries:** a bar stamped exactly `S` (covering `(S-1, S]`) is outside the occurrence. A bar stamped exactly `E` is inside it.
- **Session source rules:** see 3.4 (exactly one source; no default).
- **Days omitted in custom mode (user decision, FINAL; supersedes Q1):** days = Sunday through Friday. No local data is used.
- **Session with `days` but no start/end (Q2 ruling, final):** error.
- **Export after download failure (Q4 ruling, final):** see 3.6.

### 3.2 Public interfaces (contract for parallel implementers)

`tradestation/models.py` (dependency-free helpers; no imports from other tradestation modules):
```python
DAY_NAMES: tuple[str, ...] = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
SESSION_START_DAYS: tuple[str, ...] = ("sun", "mon", "tue", "wed", "thu", "fri")
# sat not selectable. This tuple is also the default when custom days are omitted.
DAY_LETTERS: dict[str, str] = {"sun": "U", "mon": "M", "tue": "T", "wed": "W", "thu": "R", "fri": "F", "sat": "S"}
# same letter order as attributes_ini.py:30 (UMTWRFS), defined locally to avoid importing attributes_ini

def parse_hhmm(value: str) -> int:
    """'HH:MM' -> minute of day (0..1439). Raises ValueError."""

@dataclass(frozen=True)
class SessionSettings:
    file: str | None = None              # path to .cst (mode a)
    start: str | None = None             # 'HH:MM' (mode b; required together with end)
    end: str | None = None               # 'HH:MM' (mode b; required together with start)
    days: tuple[str, ...] | None = None  # subset of SESSION_START_DAYS; None = Sun..Fri
    bar_minutes: int | None = None       # N, 1..1440

# DownloadConfig gains:
#   session: SessionSettings | None = None
```

`tradestation/sessions.py` (imports only `models.py`; never `config`, `metadata`, or `attributes_ini`):
```python
class SessionError(ValueError): ...

@dataclass(frozen=True)
class SessionInterval:
    start_of_week: int        # minutes from Sunday 00:00, 0..10079
    duration_minutes: int     # 1..10080
    end_of_session: bool      # .cst flag for file intervals; False for custom; stored, NOT applied
    label: str = ""

    @property
    def start_day(self) -> str: ...  # 'sun'..'sat' from start_of_week // 1440

@dataclass(frozen=True)
class SessionDefinition:
    name: str                          # output-name part, see 3.5
    source: str                        # 'file' | 'custom'
    intervals: tuple[SessionInterval, ...]

@dataclass(frozen=True)
class Occurrence:
    start: datetime   # exchange-local naive
    end: datetime     # exclusive

def parse_cst(path: Path) -> SessionDefinition                 # dispatch on magic (A/B)
def parse_cst_bytes(data: bytes, name: str) -> SessionDefinition
def build_custom_session(start: str, end: str, days: Sequence[str] | None = None) -> SessionDefinition
    # days None -> SESSION_START_DAYS (Sun..Fri)
def custom_session_name(start: str, end: str, days: Sequence[str] | None) -> str
    # days None -> no suffix (see 3.5)
def expand_occurrences(session: SessionDefinition, range_start: datetime, range_end: datetime) -> list[Occurrence]
def resolve_session(settings: SessionSettings) -> SessionDefinition
    # exactly one source (file, or start+end with optional days); SessionError otherwise. No storage, no tz, no detection.
```

`tradestation/session_resample.py`:
```python
def resample_occurrences(df_local: pd.DataFrame, occurrences: Sequence[Occurrence], bar_minutes: int) -> pd.DataFrame
    # Superseded signature: resample_occurrences(df_utc, occurrences, bar_minutes, tz) -> UTC naive output (SESSIONS_UTC_PLAN 3.4).
    # df_local: exchange-local naive 1-min bars (DatetimeIndex or 'datetime' column), bar-END stamps.
    # Bucket (lo, hi] holds stamps lo < t <= hi (section 3.1).
    # Returns DatetimeIndex named 'datetime' (bucket end), columns: open, high, low, close, volume,
    # up_volume, down_volume, up_ticks, down_ticks, open_interest, total_ticks
    # (= downloader._OUTPUT_COLUMNS minus 'datetime'; open_interest = last, others per 3.1).

def output_path(data_dir: Path, symbol: str, bar_minutes: int, session_name: str, datetime_index: bool) -> Path

def export_sessions(config: DownloadConfig, storage: StorageBackend, symbols: list[str], tz_by_symbol: dict[str, str]) -> list[Path]
```

### 3.3 Session resolution

A session always has an explicit source. There is no default session and nothing is detected.

- **File (mode a):** `parse_cst(Path(file))`. Name = file stem (sanitized, 3.5). Source `file`.
  - Intervals are used AS-IS: start, duration, and days are not changed. The Sun-Fri default is NOT applied to `.cst` files. A Saturday-start interval in a file is kept.
  - `end_of_session` from the `.cst` flag (stored only).
- **Custom (mode b):** `build_custom_session(start, end, days)`. Source `custom`. `end_of_session = False`.
  - `start` and `end` both required. `start == end` -> `SessionError`.
  - Duration = `(end_min - start_min) % 1440`. `end < start` in clock time is overnight: one occurrence on its start day that runs into the next day. `end > start` is a same-day interval.
  - Day = START day. The interval may run into the next calendar day.
  - `days` omitted -> `SESSION_START_DAYS` (Sunday, Monday, Tuesday, Wednesday, Thursday, Friday). `days` given -> exactly those days; `sat` is rejected.
  - One interval per start day: `start_of_week = day_index*1440 + start_min`.
  - Consequence (R10): a Friday start runs into Saturday (e.g., Fri 19:00 -> Sat 13:20 for `19:00-13:20`). No Saturday start is ever created.
  - `days` given without start/end -> error (Q2).
- **Expansion:** `expand_occurrences` walks Sunday-anchored weeks from `range_start` (minus 7 days) to `range_end`, and emits `[S, E)` pairs sorted by start. It raises `SessionError` if two occurrences overlap.
- **Time zone (not a session input; read-only, F1, C1):** the exchange time zone comes from the symbol's RAW metadata entry, not from `find_metadata_entry`:
  1. `metadata = attributes_ini.load_metadata(data_dir)` (`attributes_ini.py:41`; reads `metadata.json` only, read-only; returns the top-level dict, or `None` if the file is missing or unreadable).
  2. `entry = ((metadata or {}).get("symbols") or {}).get(symbol)`: exact requested key only (`symbols` is the key used at `attributes_ini.py:143`). No base-symbol fallback and no sufficiency check.
  3. `tz = attributes_ini.entry_timezone(entry)` (`attributes_ini.py:102-109`): `downloaded_data.exchange_timezone` if set, else the `api.Exchange` value mapped through `EXCHANGE_TIMEZONES`.
  - **Why not `find_metadata_entry` (`attributes_ini.py:134-151`):** it returns `None` for any entry that fails the sufficiency check and falls back to same-base-symbol entries. The sufficiency filter would drop exactly the entries that branch (2) must report (an entry with an unmapped exchange is not "sufficient"), so the error could not name the symbol and exchange. The raw lookup returns that entry, so branch (2) can fire.
  - **Three branches (each raises `SessionError`, all checked before any download):**
    - (1) `metadata.json` missing or unreadable, OR the symbol key is absent from `symbols` -> `SessionError` with the message "run `tradestation-download --metadata` first". In `run_download` this is a configuration error: return 1, and no download starts (3.6 step 2). A same-base-symbol entry (e.g. `@MNG=11INC` present when `@MNG=11ORC` is requested) does NOT satisfy the lookup.
    - (2) Entry exists, but `entry_timezone(entry)` returns `None` (no `downloaded_data.exchange_timezone` and `api.Exchange` is not in `EXCHANGE_TIMEZONES`) -> `SessionError` naming the symbol and its exchange, i.e. the value of `api.Exchange` (`(missing)` if the key is absent).
    - (3) Entry exists and `entry_timezone(entry)` returns a string -> that string is the time zone.
  - Session mode never calls `ensure_metadata`, `run_metadata`, or any API client.
  - The three-branch lookup is done by a helper `session_timezones(data_dir: Path, symbols: list[str]) -> dict[str, str]` in `cli.py` (new; defined here so the red tests can import it). It runs in `cli.run_download` BEFORE the downloader is constructed, for all requested symbols (3.6 step 2). The same resolved mapping is passed to `export_sessions` after the download (3.6 step 4); it is not loaded a second time. `resolve_session` does not use it (R5).

### 3.4 Config and CLI

**Rule:** exactly one session source per session: (a) `file`, OR (b) `start` + `end` (+ optional `days`). Nothing else is a source.

**config.yaml** (new section):
```yaml
session:
  file: "docs/example_data/Sessions/24 Hour.cst"   # mode a: used as-is
  # start: "19:00"                                 # mode b: start and end both required
  # end: "13:20"
  # days: [sun, mon, tue, wed, thu, fri]          # optional; omitted = sun..fri
  bar_minutes: 50          # N (name decided, Q7); required whenever a session is active
```

**Activation:** a session is active iff the merged result (config + CLI) has a source. No `session:` section and no session CLI flags -> normal download, no session export. Session fields present (config or CLI) but no source -> error. There is no default session.

**Validation** in `config.py` (`_parse_session`, called from `_parse_config`), also re-run on the merged result:
- `session` must be a mapping.
- Exactly one source. `file` combined with `start`, `end`, or `days` -> error.
- `file` must be a non-empty string.
- Custom: `start` and `end` are BOTH required (neither alone is a source). Only one of them -> error. `start == end` -> `ConfigurationError`.
- `days` without `start` and `end` -> `ConfigurationError` (Q2).
- `days`, when given, is non-empty and its entries are in `SESSION_START_DAYS`. `sat` -> error. When omitted, Sun..Fri applies.
- `bar_minutes` int, 1..1440, required when a session is active.
- `output_formats` must be `["parquet"]` when a session is active (else error).
- `interval` must be 1 when a session is active (base data must be 1-minute). Checked on the post-override `config.interval` in `cli.run_download` (3.6 step 1).

**CLI flags** (in `create_download_parser`, placed next to `--interval`):
- `--session-file PATH`
- `--session-start HH:MM`, `--session-end HH:MM`
- `--session-days {sun,mon,tue,wed,thu,fri} [...]` (`nargs="+"`, `type=str.lower`, validated; `sat` -> error; omitted = Sun..Fri)
- `--session-bar-minutes MINUTES` (name decided, Q7; `type=_interval_type`-style, 1..1440)

**Rules:**
- `--session-file` is mutually exclusive with `--session-start/--session-end/--session-days`. argparse groups cannot express this (start+days is allowed, file+start is not), so validate in code in `cli.py`.
- **Merge (PM ruling, final; field-by-field, like the other config overrides in `cli.py`):** each CLI session flag overrides only its own field of the config `session:` section (`file`, `start`, `end`, `days`, `bar_minutes`); unspecified fields keep the config value. Example: config `file` + `bar_minutes: 50`, CLI `--session-file other.cst` -> file replaced, N stays 50. Example: config `start`/`end`/`days`, CLI `--session-bar-minutes 60` -> only N changes. Example: config `start`/`end`, CLI `--session-start 18:00` -> start replaced, end kept.
- **Source selection is mutually exclusive between CLI and config (PM ruling, final):** a CLI FILE field (`--session-file`) combined with a config CUSTOM field (`start`, `end`, `days`), or the reverse (CLI `--session-start/--session-end/--session-days` with config `file`), is an error that names both sources. It is not merged. `bar_minutes` belongs to neither source and always merges.
- The merged result is validated with the config rules above.
- **Help text:** each session flag's `help=` string states that it overrides only its own field of the `session:` section in `config.yaml`, and that a file source and a start/end/days source cannot be mixed across CLI and config.
- **Incompatible flags (M1; enforcement point, final):** any CLI session flag (`--session-file`, `--session-start`, `--session-end`, `--session-days`, `--session-bar-minutes`) combined with `--metadata`, `--export-csv`, `--export-ts-csv`, `--rollcheck`, `--csv`, or `--ts-csv` is an error. `--parquet` is compatible and not restricted. The check runs at the START of `cli.run_download` (`cli.py:431`), before the early-return branches at `cli.py:442-444` (`--metadata`), `446-453` (`--export-*`), and `496-499` (`--rollcheck`). It logs a clear message naming the conflicting flags and returns 1. Nothing else runs (no config load, no downloader, no export, no rollcheck).
- **Config `session:` section vs. these flags:** the config is not loaded until `cli.py:456-460`, so a config session cannot be seen at START. A config session combined with `--rollcheck`, `--csv`, or `--ts-csv` is rejected right after `load_config` (before `cli.py:494` and `496`). `--metadata` and `--export-*` return before the config load and never produce session output, so a config session section does not affect them.
- `--interval` other than 1 together with a session: error (base data must be 1-minute). Checked on the post-override interval in `cli.run_download`, after the override block and before downloader construction (3.6 step 1; red test in 1.4).

### 3.5 Output and naming

- **Session name:**
  - `.cst` source: file stem, with trailing `_1min` removed REPEATEDLY (while the stem ends with `_1min`, case-insensitive; L1; so `X_1min_1min.cst` -> `X`), then sanitized (characters outside `[A-Za-z0-9_.-]` become `-`; so `US Stock with Pre & Post Market` -> `US-Stock-with-Pre---Post-Market`). The `_1min` strip guarantees that no session output name ends in `_1min.parquet`, so the `storage.py:143-144` glob `*_1min.parquet` never picks up a session file as a phantom symbol (`X_1min.cst` -> `X`). If the stem is empty after repeated stripping (e.g. `_1min_1min.cst`), `SessionError`.
  - Custom source: `custom_<HHMM>-<HHMM>` (start, then end).
  - Days suffix: `_<letters>` ONLY when days are given explicitly, using `DAY_LETTERS` in week order (e.g. `custom_1900-1320_MTWRF`). When days are omitted, NO suffix is added (the Sun-Fri default is not an explicit user choice).
  - Known consequence: explicit `sun..fri` gives `custom_1900-1320_UMTWRF` with the same output as `custom_1900-1320`. Accepted; the name reflects how the user specified the session.
- File: `{folder}_{N}min_{session}.parquet`, where `folder = storage._get_symbol_folder(symbol)` (so `@S_index_1` when `datetime_index`). Example: `data/@S_index_1_50min_custom_1900-1320.parquet`. Single file regardless of `storage_format` (YAGNI).
- Parquet: `datetime` index as UTC naive (superseded: was exchange-local naive; see `SESSIONS_UTC_PLAN.md` 3.6). Add parquet key-value metadata `exchange_timezone` (the zone defining the session wall clock, not the index zone) and `session_source` (`file` | `custom`).
- Compression: `config.compression.value`, with `"none"` -> `None`.
- Writing an empty result: write nothing and log a warning (not an error).

### 3.6 Integration point

`tradestation/cli.py:run_download` (line ~431):
1. **Merge and validation point (F4, exact):** in `cli.run_download` (`cli.py:431`), insert after the CLI override block (`cli.py:509-519`, which applies `--interval` at lines 510-511 and the other overrides) and before the `try:` at `cli.py:522` that constructs `TradeStationDownloader` (`cli.py:523`). If a session is active (3.4), merge CLI and config session settings (field-by-field and source rules, 3.4; Q2 rule) and validate the merged result. The rule "interval must be 1 when a session is active" is checked against the post-override `config.interval`. Any violation fails before any download (non-zero exit). This step is validation only; the metadata time-zone lookup is step 2.
2. **Time-zone resolution (fail fast, before any download):** if a session is active, `tz_by_symbol = session_timezones(data_dir, symbols)` for ALL requested symbols (not only those that will download). It reads `metadata.json` read-only via the C1 raw-entry lookup (F1, 3.3; `find_metadata_entry`, `ensure_metadata`, `run_metadata`, and any API client are NOT called). It runs after step 1 and before the `try:` that constructs `TradeStationDownloader`. A `SessionError` here (missing `metadata.json`, missing symbol key, unmapped exchange; the three branches of 3.3) is a configuration error: report it and return 1. No downloader is constructed and no download starts.
3. Existing `downloader.download_all(...)` runs unchanged (keeps base 1-min data current). Symbols that failed to download are read from `DownloadStats.failed_symbols` (`downloader.py:54`).
4. If a session is active (Q4 ruling, final): `symbols_ok = [s for s in symbols if s not in failed_symbols]`. Build `storage = create_storage(config.storage_format, data_dir, compression, datetime_index)`, then `export_sessions(config, storage, symbols_ok, tz_by_symbol)`, where `tz_by_symbol` is the mapping from step 2 (no second metadata load). A symbol with a download error is NOT resampled, even if older local data exists. There is no export on local data after a failed download.
5. Return code (Q4 ruling, final): non-zero (1, the existing error return path of `run_download`) if ANY symbol had a download error or the export failed, or if step 2 raised `SessionError`. Exit 0 only when every symbol downloaded and exported.

## 4. Acceptance tests (TS Desktop reference behavior)

All resampler tests use synthetic exchange-local 1-min bars.

- **A) 24-hour session, Mon-Fri 00:00-00:00 (`24 Hour.cst`, used as-is), 50-min bars.** Bars around midnight end at `23:20`, `00:00`, `00:50`. A bar ending `13:20` is followed by one ending `19:10`, because the 13:20-19:00 gap is absent from output. The `19:10` bar covers only 19:00-19:10 trading.
- **B) 24-hour session, 60-min bars.** A bar ending `14:00` (covering 13:00-13:20 trading) is followed by one ending `20:00`.
- **C) Custom session 19:00-13:20 (explicit start 19:00, end 13:20; days omitted = Sun-Fri), 50-min bars.** Occurrences: Sun 19:00 -> Mon 13:20, ..., Fri 19:00 -> Sat 13:20. Bars end `19:50, 20:40, 21:30, 22:20, 23:10, 00:00, 00:50, ..., 13:20`. Each occurrence's grid restarts at 19:00. Its 22 full 50-min buckets (1100 min) end exactly at 13:20, so there is no partial bucket.
- **Day-semantics checks (synthetic, no Saturday start):** a Sunday 19:00 occurrence ends Monday 13:20; no occurrence starts on Saturday when days are omitted; a Friday 19:00 occurrence ends Saturday 13:20 (rule 4, R10); `sat` in days is rejected.

Other resampler tests: bar-END bucket bounds `(lo, hi]` (stamp `lo` excluded, stamp `hi` included; synthetic stamps must follow the bar-end convention, 2.5); zero-bar buckets dropped; interval end clips the last bucket; bars outside intervals ignored; identical output with `end_of_session` flipped; multiple intervals on the same day each anchor their own grid; overnight custom interval belongs to its start day; days omitted produces the same bars as explicit `sun..fri`; OHLCV aggregation rules.

## 5. Work breakdown

Role legend: `implementer` = mechanical/simple, `subagent_general` = complex. TDD: every test subtask is separate and runs (red) before the implementation subtask that makes it green.

### STEP 1: Fixtures and red tests (all parallel)

**1.1** Copy `.cst` fixtures. Role: implementer. Input: `docs/example_data/Sessions/*.cst` (23 files; formats per 2.2). Output: `tests/fixtures/sessions/<name>.cst`, one per input file with the same file name (23 files, exact paths). Deps: none. Acceptance: 23 files, byte-identical (`cmp`).

**1.2** Parser and custom-builder tests (red). Role: subagent_general. Input: `tests/fixtures/sessions/*.cst` (from 1.1); sections 2.2 and 2.3 (expected decoded values); section 3.2 interfaces (`parse_cst`, `build_custom_session`, `expand_occurrences`); section 3.3 (custom and expansion rules); R3 (count-only cross-check). Output: `tests/test_sessions_parser.py` (exact). Deps: 1.1. Content: Format A and B decoding with exact expectations (e.g. `1800-1700.cst` -> Sun start 18:00 dur 1380; `0829-2359-SPLIT.cst` -> flags 0,1 with 23:59 interval flagged; `24 Hour.cst` -> 5 intervals, no Sunday; `0040-1600.cst` -> start 04:00 as encoded; `247.cst` loads, and its record DOW/flag disagreements with the template are not rejected (R3)); record/template count mismatch -> `SessionError`; bad magic -> `SessionError`; `build_custom_session` (start==end rejected; start or end missing rejected; `sat` rejected; days omitted -> Sun..Fri; days given -> exactly those); `expand_occurrences` (overnight spill; overlap error). Acceptance: fails (ImportError or assertion) before 2.1.

**1.3** Resampler tests (red). Role: subagent_general. Input: section 3.1 (bucket, OHLCV, and boundary rules); section 2.5 (bar-END convention); section 3.2 (`resample_occurrences` signature); section 4 (acceptance A-C; synthetic bars, no fixtures). Output: `tests/test_session_resample.py` (exact). Deps: none (interface in 3.2). Content: acceptance A, B, C plus the rules in section 4. Acceptance: fails before 2.3.

**1.4** Config and CLI tests (red). Role: subagent_general. Input: section 3.4 (activation, validation, flags, merge, source-conflict rules); section 3.6 step 1; section 3.2 (`SessionSettings`); `tradestation/config.py:99-171`; `tradestation/cli.py:49-194` (parser) and `cli.py:431-533` (`run_download`, override block at 509-519); existing `tests/test_cli.py` and `tests/test_config.py` patterns. Output: `tests/test_session_config_cli.py` (exact). Deps: none. Content: section 3.4 validation rules (config and CLI); exactly-one-source rule; session section or flags with no source -> error; no session section and no flags -> normal run (no session export); field-by-field merge (config `file` + CLI `--session-bar-minutes` keeps the file; config `file` + CLI `--session-start` -> source-conflict error; config `file` + CLI `--session-days` -> source-conflict error); start without end (config or CLI) -> error; `days` without start/end -> error (Q2; config and CLI); `sat` rejected; csv/ts_csv error; `interval != 1` error; `--interval 5` with a session source (file or custom) fails in `run_download` after the override block (cli.py:509-519) and before downloader construction (mock asserts `TradeStationDownloader` is not called; post-override check, 3.6 step 1; step 1 runs before the metadata lookup in step 2, so this test needs no `metadata.json`); `bar_minutes` required. M1 red cases: for each of `--metadata`, `--export-csv`, `--export-ts-csv`, `--rollcheck`, `--csv`, `--ts-csv`, one case with a CLI file source (`--session-file`) and one with a CLI custom source (`--session-start` + `--session-end`), 12 cases in total; each returns 1 at the START check of `run_download` (3.4), and the mock asserts that `load_config`, `TradeStationDownloader`, `run_metadata`, `run_export_csv`/`run_export_ts_csv`, and `run_rollcheck` are not called. Config `session:` section + `--rollcheck`, `--csv`, or `--ts-csv` -> 1 right after `load_config` (3.4; 3 cases). Acceptance: fails before 2.4/2.5.

**1.5** Resolution and export tests (red). Role: subagent_general. Input: section 3.1, 3.2, 3.3, 3.5; `.cst` fixtures in `tests/fixtures/sessions/` (from 1.1); `tests/conftest.py:9-13` (`temp_data_dir`); section 2.5 (bar-END convention). Output: `tests/test_session_resolution.py` (exact). Deps: 1.1 (fixtures for case (i)). Content:
  (i) `.cst` file -> definition: name = stem, source `file`, intervals as encoded (no Sun-Fri default applied; a Saturday-start interval is kept), `end_of_session` from the flag;
  (ii) custom with days omitted -> six intervals Sun..Fri, `start_of_week = d*1440 + start_min`, duration `(end-start) % 1440`, `end_of_session = False`;
  (iii) custom with explicit days -> exactly those intervals;
  (iv) `resolve_session` with no source -> `SessionError`; with both file and custom -> `SessionError`;
  (v) naming: no suffix when days omitted; `_<letters>` in week order when explicit; `output_path`; sanitization; `datetime_index` on/off; L1 red test: a file `X_1min.cst` gives stem `X`; a file `X_1min_1min.cst` also gives stem `X` (repeated strip); for both, the output name does not match `*_1min.parquet` (`fnmatch`, same pattern as `storage.py:143-144`), so the test checks the multi-suffix case `X_1min_1min.cst` explicitly; a stem that is empty after repeated stripping (e.g. `_1min_1min.cst`) -> `SessionError`;
  (vi) export with a fake `storage` object and explicit tz: UTC -> local across a CST/CDT transition; empty result -> no file written.
  No network. Acceptance: fails before 3.1 (cases i-v) and before 3.2b (case vi).

### STEP 2: Core implementation (parallel where marked)

**2.1** `parse_cst` / `parse_cst_bytes`, `SessionInterval`, `SessionDefinition`, `SessionError`. Role: subagent_general. Input: 1.2 red tests (`tests/test_sessions_parser.py`); fixtures `tests/fixtures/sessions/`; sections 2.2, 2.3, 3.2 (interfaces), R3. Output: `tradestation/sessions.py` (exact; created). Deps: 1.2. Acceptance: parser tests green. Constraint: imports only `models.py`.

**2.2** `build_custom_session`, `custom_session_name`, `expand_occurrences`. Role: implementer (after 2.1, same file). Input: 1.2 red tests (custom-builder and expansion cases in `tests/test_sessions_parser.py`); section 3.2 (interfaces); section 3.3 (custom and expansion rules); `tradestation/sessions.py` from 2.1. Output: `tradestation/sessions.py` (exact; extended in place). Deps: 2.1. Acceptance: custom/expansion tests from 1.2 green.

**2.3** `resample_occurrences`, `output_path` (pure parts only; `export_sessions` comes in subtask 3.2b). Role: subagent_general. Input: 1.3 red tests (`tests/test_session_resample.py`); section 3.1 (bucket and OHLCV rules); section 3.2 (signatures); section 3.5 (output naming); `tradestation/storage.py:51-53` (`_get_symbol_folder`); `tradestation/downloader.py:24-41` (`_OUTPUT_COLUMNS`). Output: `tradestation/session_resample.py` (exact; created). Deps: 1.3. Parallel with 2.1/2.2 (takes `Occurrence` as a plain dataclass with `start`/`end`; the final import from `sessions.py` happens once 2.1 lands). Acceptance: 1.3 green.

**2.4** `SessionSettings`, `parse_hhmm`, `DAY_NAMES`, `SESSION_START_DAYS`, `DAY_LETTERS` in `models.py`; `DownloadConfig.session`; `_parse_session` in `config.py`. Role: implementer. Input: 1.4 red tests (config cases in `tests/test_session_config_cli.py`); section 3.2 (`SessionSettings` and `models.py` helpers); section 3.4 (config rules); `tradestation/models.py:63-107` (`DownloadConfig`); `tradestation/config.py:99-171` (`_parse_config`). Outputs: `tradestation/models.py`, `tradestation/config.py` (exact; edited in place). Deps: 1.4. Parallel with 2.1-2.3. Acceptance: config tests from 1.4 green.

**2.5** CLI flags and conflict validation: `--session-file`, `--session-start`, `--session-end`, `--session-days`, `--session-bar-minutes`; `resolve_session_settings(args, config_session)` helper in `cli.py` implementing the field-by-field merge and source-conflict rules (3.4), plus the START-of-`run_download` incompatible-flag check (3.4, M1) and the post-`load_config` config-session check (3.4). Role: subagent_general. Input: 1.4 red tests (CLI cases in `tests/test_session_config_cli.py`); section 3.4 (CLI flags, merge, source-conflict rules); section 3.6 step 1; `tradestation/cli.py:49-194` (`create_download_parser`), `cli.py:431-533` (`run_download`); 2.4 outputs. Output: `tradestation/cli.py` (exact; edited in place). Deps: 2.4, 1.4. Acceptance: CLI portion of 1.4 green; existing `tests/test_cli.py` still green.

### STEP 3: Resolution, export, integration

**3.1** `resolve_session` (file and custom only). Role: subagent_general. Input: 1.5 red tests (cases i-v in `tests/test_session_resolution.py`); section 3.3 (source rules); section 3.2 (`resolve_session`, `SessionSettings`); `tradestation/sessions.py` from 2.1-2.2. Output: `tradestation/sessions.py` (exact; extended in place). Deps: 2.2, 1.5. Acceptance: 1.5 cases (i)-(v) green. No storage, tz, or metadata access in this module.

**3.2a** Export red tests. Role: implementer. Input: section 3.2 (`export_sessions` signature); section 3.5 (output naming, parquet metadata, empty result); section 3.6 step 4; `tradestation/session_resample.py` from 2.3 (resample call); a fake `storage` object (as 1.5 (vi)). Output: `tests/test_session_resolution.py` (exact; extended in place with export cases beyond 1.5 (vi); red). Deps: 3.1, 2.3. Acceptance: new export cases fail before 3.2b (ImportError or assertion); 1.5 cases unchanged.

**3.2b** `export_sessions` (per symbol in the list it receives: load base -> convert to local with the given tz -> resolve -> occurrences over the data range -> `resample_occurrences` -> write parquet with metadata). Role: subagent_general. Input: 3.2a red tests in `tests/test_session_resolution.py`; section 3.2 (signature); section 3.5 (naming, parquet metadata, compression, empty result); `tradestation/session_resample.py` from 2.3; `tradestation/storage.py:44-49` (compression mapping). Output: `tradestation/session_resample.py` (exact; `export_sessions` added). Deps: 3.2a, 3.1. Acceptance: all export cases in `tests/test_session_resolution.py` green; full suite green.

**3.3a** Integration red tests. Role: implementer. Input: section 3.6 (steps 1-5); section 3.3 time-zone bullet (read-only metadata path, F1; resolved before download, 3.6 step 2); section 3.4 (activation and merge rules); `tests/test_cli.py` (mock pattern for `TradeStationDownloader`); `tradestation/cli.py:431-533`; `tradestation/attributes_ini.py:41` (`load_metadata`), `:102-109` (`entry_timezone`), `:134` (`find_metadata_entry`, must NOT be called by the tz lookup, C1), `:161` (`ensure_metadata`, must NOT be called); `temp_data_dir` fixture (`tests/conftest.py`). Output: `tests/test_session_integration.py` (exact; red). Deps: 2.5, 3.2b. Content:
  (a) Q4: download error for one symbol -> no session parquet for that symbol, other symbols still exported, exit code 1;
  (b) F1: `session_timezones(data_dir, symbols)` (new helper in `cli.py`, 3.3b) with `metadata.json` missing in `temp_data_dir` -> `SessionError` with the message "run `tradestation-download --metadata` first"; no `TradeStationAuth` or `TradeStationDownloader` is constructed (mocks assert not called), and `ensure_metadata` and `run_metadata` are not called;
  (b2) Fail-fast ordering: `run_download` with a session active and `metadata.json` missing returns 1 BEFORE any downloader is constructed (assert the `TradeStationDownloader` constructor is not called; the no-API-client assertion in (b) still applies);
  (c) C1, raw-entry lookup, three cases for `session_timezones` (all before any download; the lookup reads `load_metadata(data_dir)["symbols"][symbol]` by exact key, not `find_metadata_entry`; mock asserts `find_metadata_entry` is not called):
    - case 1: `metadata.json` present, symbol key absent -> `SessionError` with the message "run `tradestation-download --metadata` first". Also assert that a same-base-symbol entry (e.g. `@MNG=11INC` present when `@MNG=11ORC` is requested) is NOT used;
    - case 2: entry present whose `api.Exchange` is unmapped and with no `downloaded_data.exchange_timezone` -> `SessionError` naming the symbol and that exchange;
    - case 3: entry present with a mapped exchange -> the mapped time zone is returned;
  (d) F1: valid `metadata.json` in `temp_data_dir` -> `session_timezones` returns `entry_timezone(raw entry)` (the case-3 value), read via `load_metadata` only.
  Acceptance: all cases fail before 3.3b (ImportError or assertion).

**3.3b** Integration in `cli.run_download` (section 3.6) plus helper `session_timezones` (3.3 time-zone bullet). `session_timezones` is called before downloader construction for ALL requested symbols (3.6 step 2); the mapping is reused after the download for the symbols that downloaded successfully (3.6 step 4), with no second metadata load. Role: subagent_general. Input: 3.3a red tests in `tests/test_session_integration.py`; section 3.6 (steps 1-5); section 3.4 (merge and validation); 2.5 (`resolve_session_settings`); `tradestation/cli.py:431-533`; read-only functions in `tradestation/attributes_ini.py` (`load_metadata`, `entry_timezone` on the raw `symbols[<symbol>]` entry; `find_metadata_entry` is NOT used for the tz lookup, 3.3 C1). Output: `tradestation/cli.py` (exact; edited in place). Deps: 3.3a. Acceptance: integration tests green; `tests/test_cli.py` still green.

**3.4** Full-suite green and lint. Role: implementer. Input: all test files from 1.2-1.5 and 3.2a/3.3a (`tests/test_sessions_parser.py`, `tests/test_session_resample.py`, `tests/test_session_config_cli.py`, `tests/test_session_resolution.py`, `tests/test_session_integration.py`); all touched source files. Commands: `uv run pytest` (or `python -m pytest`); `uv run ruff check tradestation tests` restricted to touched files, no new warnings. Output: no new file; pytest and ruff run results recorded in the final report. Deps: 3.3b. Acceptance: full pytest and ruff green on touched files.

### STEP 4: Live verification on local data (section 6; no API call)

**4.1** Custom session live check, acceptance C, at 50 and 60 minutes. Role: implementer. Input: `data/@S_index_1_1min.parquet`; time zone passed explicitly as `America/Chicago` (CBOT; section 2.5), so `metadata.json` is not read and no API call is made. Action: a one-off Python call (outside the repo; `PYTHONIOENCODING=utf-8` for printing) that builds `SessionSettings(start="19:00", end="13:20", days=None, bar_minutes=N)` and calls `export_sessions` with local storage, for N = 50 and N = 60. Outputs: `data/@S_index_1_50min_custom_1900-1320.parquet`, `data/@S_index_1_60min_custom_1900-1320.parquet`. Deps: 3.4. Acceptance: report lists output timestamps. 50-min: `19:50, 20:40, 21:30, 22:20, 23:10, 00:00, 00:50, ..., 13:20` (example C), no partial bucket. 60-min: each occurrence's grid restarts at 19:00 (`20:00, 21:00, ..., 13:00`), then a partial final bucket stamped `13:20`. Marked "verified" only after the user confirms the TS Desktop reference.

**4.2** `.cst` input live check, acceptance A and B. Role: implementer. Input: `docs/example_data/Sessions/24 Hour.cst` (used as-is); `data/@S_index_1_1min.parquet`; time zone `America/Chicago` passed explicitly; no API call. Action: same one-off call with the file source, N = 50 and N = 60. Outputs: `data/@S_index_1_50min_24-Hour.parquet`, `data/@S_index_1_60min_24-Hour.parquet`. Deps: 3.4. Acceptance: report lists output timestamps for A (50-min: `23:20, 00:00, 00:50`; `13:20` followed by `19:10`) and B (60-min: `14:00` followed by `20:00`). Marked "verified" only after the user confirms the TS Desktop reference.

## 6. Verification plan

- **Unit and integration:** full `pytest` suite; new tests in the five files above (`test_sessions_parser.py`, `test_session_resample.py`, `test_session_config_cli.py`, `test_session_resolution.py`, `test_session_integration.py`). Existing tests must stay green (especially `test_cli.py`, `test_config.py`, `test_metadata.py`, `test_attributes_ini.py`). Session-mode metadata behavior (read-only `metadata.json`, missing-file `SessionError`, no API client constructed) is covered by 3.3a (b), (b2), (c), and (d); (b2) asserts that the failure happens before the downloader is constructed.
- **Lint:** `ruff check` on touched files, line-length 100, no new warnings.
- **Live (local data only, no API):** `data/@S_index_1_1min.parquet` and `docs/example_data/Sessions/24 Hour.cst`. Steps 4.1 and 4.2 call `export_sessions` directly with the time zone passed explicitly, so no download, network, or credentials are needed.
  - C (4.1): custom `start 19:00`, `end 13:20`, days omitted, N = 50 and 60. Expected output as in 4.1.
  - A and B (4.2): `24 Hour.cst`, N = 50 and 60. Expected output as in 4.2.
  - Report the output timestamps from each produced parquet and compare them with the user's TS Desktop reference. If no reference is available for an example, say so; the PM must not treat the example as verified until the user confirms.
  - Optional, not required: the CLI form of the same runs (e.g. `tradestation-download -s @S --session-start 19:00 --session-end 13:20 --session-bar-minutes 50`). It runs a download first, so it needs network and credentials, and it is not part of this plan's acceptance.
- **Not verifiable by agents:** the TS Desktop reference itself. Only the three examples given in the brief are available.

## 7. Risks and open questions

**Decisions (resolved)**

| # | Item | Impact | Resolution |
|---|---|---|---|
| Q1 | Custom start+end with **days omitted**. | Output days | **SUPERSEDED (user decision, FINAL).** Days omitted = Sunday through Friday. No local data used. Rules in 3.3; tests in 1.2, 1.5. |
| Q2 | `days` given **without** start/end. | Ambiguous | **RESOLVED (PM, final).** Error (`ConfigurationError` / CLI error). Rules in 3.4; test in 1.4. |
| Q3 | `open_interest` aggregation. Open interest is a level, not a flow. | Output values | **RESOLVED (PM, final).** `open_interest` = LAST value per bucket; volume and tick counts summed; OHLC standard (3.1). |
| Q4 | Export after download failure. | Live testing and offline use | **RESOLVED (PM, final).** Symbols with a download error are not resampled; any symbol error -> non-zero exit (3.6; red test in subtask 3.3a). No export on local data after a failed download. |
| Q5 | `end_of_session` marker: stored on the interval dataclass. | Output | **RESOLVED (PM, final).** `end_of_session: bool`; `False` for custom intervals; from the flag for `.cst` intervals; not applied to output (3.1, 3.3). |
| Q6 | Session source. | Scope | **RESOLVED (user, FINAL).** Explicit only: `.cst` file (as-is), or custom start + end (+ optional days, default Sun..Fri). No detection from data or metadata. No default session. |
| Q7 | Name of N (bars per bucket): `--session-bar-minutes` / config `session.bar_minutes`. | Public CLI/config name | **RESOLVED (decided, final).** Used throughout 3.4, 2.4, 2.5. |

**Open items**

| # | Item | Impact | Status |
|---|---|---|---|
| — | None. O1 (name of N) is closed and decided (Q7). | — | **CLOSED.** No open items remain. |

**Risks**

| # | Item | Impact | Proposed resolution |
|---|---|---|---|
| R1 | Bar timestamp semantics (open vs close). | Bucket membership | **RESOLVED (2.5).** Bar-END convention. Bucket `(lo, hi]`. |
| R2 | DST: wall-clock sessions. On fall-back night a repeated local hour merges (convert_df_timezone drops ambiguity), so a 24-hour session may produce 25 hours on that night. Spring-forward gap produces a 23-hour day. | Bars on DST transition days | Superseded by `SESSIONS_UTC_PLAN.md` 3.2: fall-back passes become separate UTC buckets; skipped spring-forward grid points are dropped; ambiguous/nonexistent session boundaries raise `SessionError`. |
| R3 | `.cst` flag semantics beyond the marker (`f2`, `f3`, `f5` are always 0; records' `start_tod`/`end_tod` are redundant). | Parser correctness | Parser uses the template as authoritative for times, durations, and flags of the interval model; records supply labels only. Cross-check the record COUNT only (R from the header). Record DOW and per-record flag fields are informational and may disagree with the template (verified: `247.cst` record 1 has startDOW=0, endDOW=1 while its template interval starts Saturday; record 7 has flag 0 while its template interval has flag 1). Do not reject files for these disagreements. `f2`, `f3`, `f5`, `start_tod`/`end_tod`, and the zero field are ignored. |
| R4 | Import cycle: `config` <-> `metadata` <-> `attributes_ini`. | Import errors | `sessions.py` imports only `models.py`. Time-zone wiring stays in `cli.py` / `export_sessions` arguments. |
| R5 | Time zone source is `metadata.json`, read-only (`attributes_ini.load_metadata` and the raw `symbols[<symbol>]` entry through `entry_timezone`, which falls back to the static `EXCHANGE_TIMEZONES` mapping; `find_metadata_entry` is NOT used, C1). Session mode never calls `ensure_metadata`, `run_metadata`, or any API. Used for the exchange time zone only, never to define sessions. | Session mode fails if `metadata.json` is missing, lacks the symbol key, or the exchange is unmapped | Missing file or missing symbol key: `SessionError` with the message "run `tradestation-download --metadata` first" (3.3 branch 1). Unmapped exchange: `SessionError` naming the symbol and exchange (3.3 branch 2). All three are checked before any download starts (3.6 step 2): `run_download` returns 1 and no downloader is constructed (red test 3.3a (b2)). Live checks pass the tz explicitly. |
| R6 | Relative `session.file` paths resolve against the CWD (same as `data_dir`). | Path surprises | Document; consistent with existing behavior. |
| R7 | Session parquet is exchange-local naive, while base data is UTC naive. Mixing them silently is a bug. | Downstream misreads | Superseded by `SESSIONS_UTC_PLAN.md` 3.6: session parquet is now UTC naive like base data; `exchange_timezone` remains and names the zone that defines the session wall clock, not the index zone. |
| R8 | Overlapping occurrences (e.g. malformed `.cst`) would double-count bars. | Wrong output | `expand_occurrences` raises `SessionError`. |
| R9 | `247.cst` 1-minute gap and `0040-1600.cst` naming mismatch are known and not corrected. | None for this iteration | Documented in 2.3; used as encoded. |
| R10 | Sun-Fri default and overnight intervals: a Friday start runs into Saturday (e.g. Fri 19:00 -> Sat 13:20), so Saturday-morning bars appear in output. No Saturday start is created. | Output includes Saturday-morning bars | Consequence of rule 4 (day = start day). Accepted; tested in 4 (day-semantics checks). |

## 8. Status tracking

- [ ] 1.1 Copy `.cst` fixtures to `tests/fixtures/sessions/` (pending)
- [ ] 1.2 Parser and custom-builder tests, red (pending)
- [ ] 1.3 Resampler tests, red (pending)
- [ ] 1.4 Config and CLI tests, red incl. 12 incompatible-flag cases and 3 config-session cases (pending)
- [ ] 1.5 Resolution and export tests, red (pending)
- [ ] 2.1 `parse_cst` and interval model in `sessions.py` (pending)
- [ ] 2.2 Custom session builder and `expand_occurrences` (pending)
- [ ] 2.3 `resample_occurrences` and `output_path` in `session_resample.py` (pending)
- [ ] 2.4 `SessionSettings`, `parse_hhmm`, config validation (pending)
- [ ] 2.5 CLI flags and conflict validation (pending)
- [ ] 3.1 `resolve_session` (file and custom) (pending)
- [ ] 3.2a Export red tests in `tests/test_session_resolution.py` (pending)
- [ ] 3.2b `export_sessions` in `tradestation/session_resample.py` (pending)
- [ ] 3.3a Integration red tests in `tests/test_session_integration.py`, incl. Q4 download-error case, F1/C1 raw-entry metadata cases (c: three branches), and pre-download fail-fast case (b2) (pending)
- [ ] 3.3b Integration in `cli.run_download` plus `session_timezones` helper in `cli.py` (pending)
- [ ] 3.4 Full pytest and ruff green (pending)
- [ ] 4.1 Live custom check, 19:00-13:20 at 50 and 60 min on local data (pending; requires user confirmation of TS Desktop reference)
- [ ] 4.2 Live `.cst` check, `24 Hour.cst` at 50 and 60 min on local data (pending; requires user confirmation of TS Desktop reference)
- [x] Decisions Q1-Q7 resolved (Q1 superseded by user decision; Q7 = N flag name, decided); no open items (O1 closed)
