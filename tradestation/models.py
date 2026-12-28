"""
Data models and configuration for TradeStation downloader.
"""

import re
from dataclasses import dataclass, field
from enum import Enum


class StorageFormat(Enum):
    """Storage format for downloaded market data."""

    SINGLE = "single"    # One file per symbol: ES_1min.parquet
    DAILY = "daily"      # Partitioned by day: ES/year=2024/month=01/day=15/ES.parquet
    MONTHLY = "monthly"  # Partitioned by month: ES/year_month=2024-01/data-0.parquet

    @classmethod
    def from_string(cls, value: str) -> "StorageFormat":
        """Create StorageFormat from string value."""
        try:
            return cls(value.lower())
        except ValueError as err:
            valid = ", ".join(f"'{f.value}'" for f in cls)
            raise ValueError(f"Invalid storage format: '{value}'. Must be one of: {valid}") from err


class Compression(Enum):
    """Parquet compression algorithm."""

    ZSTD = "zstd"        # Best compression ratio, good speed (recommended)
    SNAPPY = "snappy"    # Fast, moderate compression
    GZIP = "gzip"        # Good compression, slower
    LZ4 = "lz4"          # Fastest, lower compression
    NONE = "none"        # No compression

    @classmethod
    def from_string(cls, value: str) -> "Compression":
        """Create Compression from string value."""
        try:
            return cls(value.lower())
        except ValueError as err:
            valid = ", ".join(f"'{c.value}'" for c in cls)
            raise ValueError(f"Invalid compression: '{value}'. Must be one of: {valid}") from err


class OutputFormat(Enum):
    """Output format for downloaded market data."""

    PARQUET = "parquet"    # Native Parquet files (default)
    CSV = "csv"            # Plain CSV .txt files in plain_data
    TS_CSV = "ts_csv"      # TradeStation third-party ASCII format in plain_data

    @classmethod
    def from_string(cls, value: str) -> "OutputFormat":
        """Create OutputFormat from string value."""
        try:
            return cls(value.lower())
        except ValueError as err:
            valid = ", ".join(f"'{f.value}'" for f in cls)
            raise ValueError(f"Invalid output format: '{value}'. Must be one of: {valid}") from err


class TsCsvTimeBasis(Enum):
    """Time basis for TradeStation ASCII (_ts.txt) bar timestamps."""

    UTC = "utc"      # UTC naive stamps, like base 1-minute data
    LOCAL = "local"  # Exchange-local naive stamps (default, TradeStation ASCII spec)

    @classmethod
    def from_string(cls, value: str) -> "TsCsvTimeBasis":
        """Create TsCsvTimeBasis from string value."""
        try:
            return cls(value.lower())
        except ValueError as err:
            valid = ", ".join(f"'{b.value}'" for b in cls)
            raise ValueError(f"Invalid ts_csv_time_basis: '{value}'. Must be one of: {valid}") from err


VALID_UNITS: tuple[str, ...] = ("Minute", "Daily", "Weekly", "Monthly")

DAY_NAMES: tuple[str, ...] = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
SESSION_START_DAYS: tuple[str, ...] = ("sun", "mon", "tue", "wed", "thu", "fri")
DAY_LETTERS: dict[str, str] = {
    "sun": "U", "mon": "M", "tue": "T", "wed": "W", "thu": "R", "fri": "F", "sat": "S",
}


def parse_hhmm(value: str) -> int:
    """'HH:MM' -> minute of day (0..1439). Raises ValueError."""
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"Invalid time: {value!r}. Must be 'HH:MM' (00:00-23:59).")
    return int(match[1]) * 60 + int(match[2])


@dataclass(frozen=True)
class SessionSettings:
    """Session export settings: one source, either a .cst file or start + end (+ optional days)."""

    file: str | None = None
    start: str | None = None
    end: str | None = None
    days: tuple[str, ...] | None = None
    bar_minutes: int | None = None


@dataclass
class DownloadConfig:
    """Configuration for the TradeStation data downloader."""

    client_id: str
    client_secret: str
    refresh_token: str
    data_dir: str = "./data"
    start_date: str = "2007-01-01"
    symbols: list[str] = field(default_factory=list)
    categories: list[str] = field(default_factory=list)
    interval: int = 1
    unit: str = "Minute"
    max_bars_per_request: int = 57600  # ~40 days of 1-min bars
    rate_limit_delay: float = 0.2  # Delay between API batches (seconds)
    max_retries: int = 3
    max_workers: int = 4  # Parallel download workers (1 = sequential)
    # Archives kept per store after a replacement (D6; 0 = keep none — dangerous)
    archive_retention: int = 2
    storage_format: StorageFormat = StorageFormat.SINGLE
    compression: Compression = Compression.ZSTD
    datetime_index: bool = True  # Save with datetime as index (adds _index_1 suffix)
    # --rollcheck: roll when the front contract's expiration/first-notice is within N days
    roll_days: int = 6
    output_formats: list[OutputFormat] = field(default_factory=lambda: [OutputFormat.PARQUET])
    ts_csv_time_basis: TsCsvTimeBasis = TsCsvTimeBasis.LOCAL
    config_path: str | None = None
    session: SessionSettings | None = None

    def __post_init__(self):
        """Validate and convert fields after initialization."""
        if isinstance(self.storage_format, str):
            self.storage_format = StorageFormat.from_string(self.storage_format)
        if isinstance(self.compression, str):
            self.compression = Compression.from_string(self.compression)
        if self.output_formats is None:
            self.output_formats = [OutputFormat.PARQUET]
        self.output_formats = [
            fmt if isinstance(fmt, OutputFormat) else OutputFormat.from_string(fmt)
            for fmt in self.output_formats
        ]
        if isinstance(self.ts_csv_time_basis, str):
            self.ts_csv_time_basis = TsCsvTimeBasis.from_string(self.ts_csv_time_basis)
        if not isinstance(self.interval, int) or isinstance(self.interval, bool):
            raise ValueError(
                f"interval must be an integer, got {type(self.interval).__name__}"
            )
        if not 1 <= self.interval <= 1440:
            raise ValueError(
                f"interval must be between 1 and 1440 minutes, got {self.interval}"
            )
        if self.unit not in VALID_UNITS:
            valid = ", ".join(VALID_UNITS)
            raise ValueError(
                f"unit must be one of: {valid}, got {self.unit!r}"
            )


def validate_symbol(symbol: str) -> None:
    """Validate that a symbol does not contain path or URL injection characters."""
    if not isinstance(symbol, str):
        raise ValueError(f"Invalid symbol: {symbol!r}. Symbol must be a string.")
    if ".." in symbol:
        raise ValueError(f"Invalid symbol: {symbol!r}. Symbol must not contain '..'.")
    if any(ord(c) < 32 or c in "/\\?# %" for c in symbol):
        raise ValueError(
            f"Invalid symbol: {symbol!r}. Symbol contains control or URL/path injection characters."
        )


def base_symbol(symbol: str) -> str:
    """Reduce a symbol to the root shared by its variations.

    Strips the optional leading '@', everything from '=' on, and a trailing
    futures month code + 1-2 digit year ('@MNG=11ORC' -> 'MNG', 'ESZ25' -> 'ES').
    """
    base = symbol.lstrip("@").split("=", 1)[0]
    return re.sub(r"[FGHJKMNQUVXZ]\d{1,2}$", "", base)


# Default US Futures symbols organized by category
DEFAULT_SYMBOLS = {
    "index": [
        "@ES",    # E-Mini S&P 500
        "@NQ",    # E-Mini Nasdaq 100
        "@YM",    # E-Mini DJIA ($5)
        "@RTY",   # E-mini Russell 2000
        "@EMD",   # E-Mini S&P Mid Cap 400
        "@SMC",   # E-Mini S&P Small Cap 600
    ],
    "micro_index": [
        "@MES",   # Micro E-mini S&P 500
        "@MNQ",   # Micro E-mini Nasdaq-100
        "@MYM",   # Micro E-mini Dow
        "@M2K",   # Micro E-mini Russell 2000
    ],
    "energy": [
        "@CL",    # Light Sweet Crude Oil
        "@NG",    # Natural Gas
        "@RB",    # RBOB Gasoline
        "@HO",    # Heating Oil
    ],
    "micro_energy": [
        "@MCL",   # Micro Crude Oil
        "@MNG",   # Micro Henry Hub Natural Gas
    ],
    "metals": [
        "@GC",    # Gold (COMEX)
        "@SI",    # Silver (COMEX)
        "@HG",    # Copper (COMEX)
        "@PL",    # Platinum
        "@PA",    # Palladium
    ],
    "micro_metals": [
        "@MGC",   # E-Micro Gold
        "@SIL",   # E-Micro Silver
        "@MHG",   # Micro Copper
    ],
    "treasuries": [
        "@US",    # 30 Year US Treasury Bond
        "@TY",    # 10 Year US Treasury Note
        "@FV",    # 5 Year US Treasury Note
        "@TU",    # 2 Year US Treasury Note
        "@UB",    # Ultra T-Bond
        "@TEN",   # Ultra 10-Year Treasury Note
    ],
    "grains": [
        "@C",     # Corn
        "@S",     # Soybeans
        "@W",     # Wheat
        "@KW",    # KC Wheat (Hard Red Winter)
        "@BO",    # Soybean Oil
        "@SM",    # Soybean Meal
    ],
    "softs": [
        "@KC",    # Coffee "C"
        "@SB",    # Sugar No. 11
        "@CT",    # Cotton No. 2
        "@CC",    # Cocoa
        "@OJ",    # FCOJ-A (Orange Juice)
        "@LBR",   # Lumber
    ],
    "meats": [
        "@LC",    # Live Cattle
        "@LH",    # Lean Hogs
        "@FC",    # Feeder Cattle
    ],
    "currencies": [
        "@EC",    # Euro / US Dollar
        "@JY",    # Japanese Yen / US Dollar
        "@BP",    # British Pound / US Dollar
        "@AD",    # Australian Dollar / US Dollar
        "@CD",    # Canadian Dollar / US Dollar
        "@SF",    # Swiss Franc / US Dollar
        "@DX",    # U.S. Dollar Index
    ],
    "volatility": [
        "@VX",    # CBOE Volatility Index (VIX)
    ],
    "crypto": [
        "@BTC",   # CME Bitcoin Futures
        "@ETH",   # CME Ether Futures
        "@MBT",   # CME Micro Bitcoin Futures
        "@MET",   # CME Micro Ether Futures
    ],
}


def get_all_symbols() -> list[str]:
    """Get flat list of all default symbols."""
    return [symbol for symbols in DEFAULT_SYMBOLS.values() for symbol in symbols]


def get_symbols_by_category(category: str) -> list[str]:
    """Get symbols for a specific category."""
    if category not in DEFAULT_SYMBOLS:
        valid = ", ".join(DEFAULT_SYMBOLS.keys())
        raise ValueError(f"Unknown category: '{category}'. Valid categories: {valid}")
    return DEFAULT_SYMBOLS[category]


def get_symbols_by_categories(categories: list[str]) -> list[str]:
    """Get combined list of symbols for multiple categories, removing duplicates while preserving first-seen order."""
    symbols = []
    seen = set()
    for category in categories:
        if category not in DEFAULT_SYMBOLS:
            valid = ", ".join(DEFAULT_SYMBOLS.keys())
            raise ValueError(f"Unknown category: '{category}'. Valid categories: {valid}")
        for symbol in DEFAULT_SYMBOLS[category]:
            validate_symbol(symbol)
            if symbol not in seen:
                seen.add(symbol)
                symbols.append(symbol)
    return symbols
