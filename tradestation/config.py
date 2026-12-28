"""
Configuration loading and validation.
"""

import logging
from pathlib import Path

import yaml

from .models import (
    DEFAULT_SYMBOLS,
    SESSION_START_DAYS,
    VALID_UNITS,
    Compression,
    DownloadConfig,
    OutputFormat,
    SessionSettings,
    StorageFormat,
    TsCsvTimeBasis,
    parse_hhmm,
)

logger = logging.getLogger(__name__)


class ConfigurationError(Exception):
    """Raised when configuration is invalid or missing."""


def load_config(config_path: str = "config.yaml") -> DownloadConfig:
    """
    Load configuration from a YAML file.

    Args:
        config_path: Path to the configuration file

    Returns:
        DownloadConfig instance

    Raises:
        ConfigurationError: If the config file is missing or invalid
    """
    config_file = Path(config_path)

    if not config_file.exists():
        raise ConfigurationError(
            f"Configuration file not found: {config_path}\n"
            "Please create a config.yaml file with your TradeStation API credentials.\n"
            "See config.yaml.template for an example."
        )

    try:
        with open(config_file, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigurationError(f"Invalid YAML in {config_path}: {e}") from e

    return _parse_config(data)


def load_credentials(config_path: str = "config.yaml") -> DownloadConfig:
    """
    Load only TradeStation API credentials from a YAML file.

    Unlike load_config(), this validates only the 'tradestation' section;
    all other fields keep their DownloadConfig defaults and the user's
    market-data settings are neither validated nor read.

    Args:
        config_path: Path to the configuration file

    Returns:
        DownloadConfig instance with credentials populated and defaults elsewhere

    Raises:
        ConfigurationError: If the config file is missing or credentials are invalid
    """
    config_file = Path(config_path)

    if not config_file.exists():
        raise ConfigurationError(
            f"Configuration file not found: {config_path}\n"
            "Please create a config.yaml file with your TradeStation API credentials.\n"
            "See config.yaml.template for an example."
        )

    try:
        with open(config_file, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except yaml.YAMLError as e:
        raise ConfigurationError(f"Invalid YAML in {config_path}: {e}") from e

    client_id, client_secret, refresh_token = _parse_tradestation_credentials(data)
    return DownloadConfig(
        client_id=client_id, client_secret=client_secret, refresh_token=refresh_token
    )


def _parse_tradestation_credentials(data: dict | None) -> tuple[str, str, str]:
    """Validate and return credentials from the 'tradestation' section."""
    if not isinstance(data, dict) or "tradestation" not in data:
        raise ConfigurationError("Missing 'tradestation' section in config")
    ts_config = data["tradestation"]
    if not isinstance(ts_config, dict):
        raise ConfigurationError("'tradestation' section must be a mapping")
    required_fields = ["client_id", "client_secret", "refresh_token"]
    missing = [f for f in required_fields if f not in ts_config]
    if missing:
        raise ConfigurationError(f"Missing required fields in tradestation config: {missing}")
    return (ts_config["client_id"], ts_config["client_secret"], ts_config["refresh_token"])


def _parse_archive_retention(data: dict) -> int:
    """Parse ``archive_retention`` (D6): archives kept per store after a
    replacement. Default 2; 0 = keep nothing (dangerous — no rollback)."""
    value = data.get("archive_retention", 2)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ConfigurationError(
            f"archive_retention must be a non-negative integer, got {value!r}"
        )
    if value == 0:
        logger.warning(
            "archive_retention: 0 keeps NO archives — a published replacement "
            "can never be rolled back"
        )
    return value


def _parse_config(data: dict) -> DownloadConfig:
    """Parse configuration dictionary into DownloadConfig."""
    client_id, client_secret, refresh_token = _parse_tradestation_credentials(data)

    # Get symbols and categories
    symbols = data.get("symbols") or []
    categories = data.get("categories") or []

    # Validate types
    if not isinstance(symbols, list):
        raise ConfigurationError(f"symbols must be a list, got {type(symbols).__name__}")
    if not isinstance(categories, list):
        raise ConfigurationError(f"categories must be a list, got {type(categories).__name__}")

    # Validate category names
    for category in categories:
        if category not in DEFAULT_SYMBOLS:
            valid = ", ".join(DEFAULT_SYMBOLS.keys())
            raise ConfigurationError(f"Unknown category: '{category}'. Valid categories: {valid}")

    # Parse storage format
    storage_format_str = data.get("storage_format", "single")
    try:
        storage_format = StorageFormat.from_string(storage_format_str)
    except ValueError as e:
        raise ConfigurationError(str(e)) from e

    # Parse compression
    compression_str = data.get("compression", "zstd")
    try:
        compression = Compression.from_string(compression_str)
    except ValueError as e:
        raise ConfigurationError(str(e)) from e

    # Parse output formats
    output_formats_raw = data.get("output_formats") or ["parquet"]
    if not isinstance(output_formats_raw, list):
        raise ConfigurationError(
            f"output_formats must be a list, got {type(output_formats_raw).__name__}"
        )
    try:
        output_formats = [OutputFormat.from_string(fmt) for fmt in output_formats_raw]
    except ValueError as e:
        raise ConfigurationError(str(e)) from e

    # Parse ts_csv_time_basis (empty/missing defaults to local)
    ts_csv_time_basis_str = data.get("ts_csv_time_basis") or "local"
    try:
        ts_csv_time_basis = TsCsvTimeBasis.from_string(ts_csv_time_basis_str)
    except ValueError as e:
        raise ConfigurationError(str(e)) from e

    # Validate interval
    interval = data.get("interval", 1)
    if not isinstance(interval, int) or isinstance(interval, bool):
        raise ConfigurationError(
            f"interval must be an integer, got {type(interval).__name__}"
        )
    if not 1 <= interval <= 1440:
        raise ConfigurationError(
            f"interval must be between 1 and 1440 minutes, got {interval}"
        )

    # Validate unit
    unit = data.get("unit", "Minute")
    if unit not in VALID_UNITS:
        valid = ", ".join(VALID_UNITS)
        raise ConfigurationError(f"unit must be one of: {valid}, got {unit!r}")

    config = DownloadConfig(
        client_id=client_id,
        client_secret=client_secret,
        refresh_token=refresh_token,
        data_dir=data.get("data_dir", "./data"),
        start_date=data.get("start_date", "2007-01-01"),
        symbols=symbols,
        categories=categories,
        interval=interval,
        unit=unit,
        max_bars_per_request=data.get("max_bars_per_request", 57600),
        rate_limit_delay=data.get("rate_limit_delay", 0.2),
        max_retries=data.get("max_retries", 3),
        archive_retention=_parse_archive_retention(data),
        storage_format=storage_format,
        compression=compression,
        output_formats=output_formats,
        ts_csv_time_basis=ts_csv_time_basis,
        session=_parse_session(data.get("session")),
    )
    validate_session(config)
    return config


def _parse_session(raw: object) -> SessionSettings | None:
    """Parse the optional 'session' section into SessionSettings (validated by validate_session)."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ConfigurationError(f"session must be a mapping, got {type(raw).__name__}")
    days = raw.get("days")
    if days is not None and not isinstance(days, list):
        raise ConfigurationError(f"session days must be a list, got {type(days).__name__}")
    return SessionSettings(
        file=raw.get("file"),
        start=raw.get("start"),
        end=raw.get("end"),
        days=None if days is None else tuple(days),
        bar_minutes=raw.get("bar_minutes"),
    )


def validate_session(config: DownloadConfig) -> None:
    """Check config.session against the session rules (plan 3.4). No-op when no session is set."""
    session = config.session
    if session is None:
        return
    if session.file is not None:
        if not isinstance(session.file, str) or not session.file.strip():
            raise ConfigurationError("session file must be a non-empty string")
        if session.start is not None or session.end is not None or session.days is not None:
            raise ConfigurationError("session: 'file' cannot be combined with start, end, or days")
    elif session.start is None and session.end is None:
        if session.days is not None:
            raise ConfigurationError("session: days requires start and end")
        raise ConfigurationError("session needs a source: 'file', or 'start' and 'end'")
    elif session.start is None or session.end is None:
        raise ConfigurationError("session: start and end must both be set")
    else:
        if _session_time(session.start, "start") == _session_time(session.end, "end"):
            raise ConfigurationError("session: start and end must differ")
        if session.days is not None and (
            not session.days or any(day not in SESSION_START_DAYS for day in session.days)
        ):
            raise ConfigurationError(
                f"session days must be a non-empty list of {', '.join(SESSION_START_DAYS)}, "
                f"got {list(session.days)!r}"
            )
    bar_minutes = session.bar_minutes
    is_int = isinstance(bar_minutes, int) and not isinstance(bar_minutes, bool)
    if not is_int or not 1 <= bar_minutes <= 1440:
        raise ConfigurationError(
            f"session bar_minutes must be an integer 1..1440 (required with a session), "
            f"got {bar_minutes!r}"
        )
    if set(config.output_formats) != {OutputFormat.PARQUET}:
        raise ConfigurationError("session requires output_formats to be only 'parquet'")


def _session_time(value: object, name: str) -> int:
    """Minute of day for a session start/end; quoting hint covers YAML's sexagesimal parsing."""
    try:
        return parse_hhmm(value)
    except ValueError as e:
        raise ConfigurationError(f"session {name}: {e} (quote times in YAML)") from e


def create_template_config(output_path: str = "config.yaml.template") -> None:
    """Create a template configuration file."""
    categories = ", ".join(DEFAULT_SYMBOLS.keys())
    template = f"""# TradeStation Historical Data Downloader Configuration
# =====================================================
# Copy this file to config.yaml and fill in your credentials

# TradeStation API Credentials
# Get these from: https://developer.tradestation.com/
tradestation:
  client_id: "YOUR_CLIENT_ID"
  client_secret: "YOUR_CLIENT_SECRET"
  refresh_token: "YOUR_REFRESH_TOKEN"

# Data Settings
data_dir: "./data"           # Where to save downloaded data
start_date: "2007-01-01"     # How far back to download
interval: 1                   # Bar size in minutes, 1-1440. N > 1 writes its own _Nmin store;
                              # CSV, TS-CSV, and session output need interval 1
unit: "Minute"               # Bar unit sent to the API: Minute, Daily, Weekly

# Storage Format (applies to Parquet output)
# Folder names get an "_index_1" suffix by default (--no-datetime-index drops it).
# "single"  - One parquet file per symbol (e.g., @ES_index_1_1min.parquet)
# "daily"   - Hive-style partitioned by day (e.g., @ES_index_1/year=2024/month=01/day=15/@ES_index_1.parquet)
# "monthly" - Hive-style partitioned by month (e.g., @ES_index_1/year_month=2024-01/data-0.parquet)
# interval: 5 uses a separate store (e.g., @ES_index_1_5min.parquet or @ES_index_1_5min/...)
storage_format: "single"

# Output Formats
# "parquet" - Native Parquet files (default; always written as canonical storage)
# "csv"     - Plain CSV .txt files in a plain_data sibling directory
# "ts_csv"  - TradeStation third-party ASCII files in plain_data
output_formats:
  - "parquet"

# Time basis for ts_csv (*_ts.txt) bar timestamps (CLI flag: --ts-csv-time-basis {{utc,local}})
# "local" writes exchange-local time (default, TradeStation ASCII spec; DST fall-back repeats an hour)
# "utc" writes UTC stamps
ts_csv_time_basis: "local"

# Compression Algorithm
# "zstd"   - Best compression ratio, good speed (recommended)
# "snappy" - Fast, moderate compression
# "gzip"   - Good compression, slower
# "lz4"    - Fastest, lower compression
# "none"   - No compression
compression: "zstd"

# Rate Limiting (be careful not to exceed API limits)
rate_limit_delay: 0.2        # Seconds between API requests
max_retries: 3               # Retries on failed requests
# Parallel download workers: CLI flag -w/--workers (default 4); not a config key.

# Archive Retention
# Every replacement download preserves the prior generation under
# data/.archive/<store>/<timestamp>/ before publishing the new snapshot.
# archive_retention controls how many past generations are kept per store.
#   2 (default) - keep the two most recent archives
#   0           - keep NOTHING: no rollback path exists; dangerous
archive_retention: 2

# Symbols to Download
# Specify exactly which symbols you want:
# symbols:
#   - "@ES"     # E-Mini S&P 500
#   - "@NQ"     # E-Mini Nasdaq 100
#   - "@CL"     # Crude Oil

# Categories to Download
# Instead of or in addition to symbols, specify categories.
# Available categories: {categories}
# categories:
#   - "index"
#   - "energy"
#   - "metals"

# Session output (optional; needs interval: 1; Parquet only, so output_formats must be ["parquet"]).
# Resamples 1-minute bars into bars per explicit session, in exchange-local wall-clock time.
# Give exactly one source: a TradeStation .cst file, or start + end (+ optional days).
# Quote times ("19:00") or YAML reads them as numbers. Uncomment ONE of the two forms below.
# Session file (path relative to the working directory; cannot combine with start/end/days):
# session:
#   file: "sessions/1800-1700.cst"
#   bar_minutes: 60                     # bar size in minutes, 1-1440, required
# Custom session (start later than end spans midnight; session grid is exchange-local, output timestamps are UTC):
# session:
#   start: "19:00"
#   end: "13:20"
#   days: ["sun", "mon", "tue", "wed", "thu", "fri"]   # optional; omit for sun..fri
#   bar_minutes: 50                     # bar size in minutes, 1-1440, required
"""
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(template)
