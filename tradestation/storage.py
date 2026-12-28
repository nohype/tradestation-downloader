"""
Storage backends for market data persistence.
"""

import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

from .atomicio import write_parquet_atomic
from .errors import DownloadError
from .models import VALID_UNITS, StorageFormat

logger = logging.getLogger(__name__)

BASE_TAG = "1min"
_TAG_SUFFIX = re.compile(
    r"_(\d+(?:"
    + "|".join("min" if unit == "Minute" else unit.lower() for unit in VALID_UNITS)
    + r"))$"
)


def _prepare_dataframe(df: pd.DataFrame, datetime_index: bool = True) -> pd.DataFrame:
    """Prepare DataFrame for storage (UTC-naive datetime64[ns], sort, dedupe, optionally set index).

    The ns unit is explicit because pandas 3 infers microseconds from strings and datetimes.
    """
    df = df.copy()

    # Handle case where datetime is already the index (loaded from parquet with datetime_index=True)
    if "datetime" not in df.columns and isinstance(df.index, pd.DatetimeIndex):
        if df.index.tz is not None:
            df.index = df.index.tz_convert(None)
        df.index = df.index.as_unit("ns")
        df = df[~df.index.duplicated(keep="last")]
        df = df.sort_index()
        # An unnamed DatetimeIndex is the datetime: name it so reset_index() yields a
        # "datetime" column (not "index"). A named index keeps its name.
        if df.index.name is None:
            df = df.rename_axis("datetime")
        if not datetime_index:
            df = df.reset_index()
        return df

    # Normal case: datetime is a column
    df["datetime"] = pd.to_datetime(df["datetime"])
    if df["datetime"].dt.tz is not None:
        df["datetime"] = df["datetime"].dt.tz_convert(None)
    df["datetime"] = df["datetime"].dt.as_unit("ns")
    df = df.drop_duplicates(subset=["datetime"], keep="last")
    df = df.sort_values("datetime")
    df = df.set_index("datetime") if datetime_index else df.reset_index(drop=True)
    return df


_PARTITION_KEY_COLUMNS = {"year", "month", "day", "year_month"}


def read_partition_file(path: Path) -> pd.DataFrame:
    """Read one canonical/staged partition file without hive inference.

    ``pd.read_parquet`` on a path under ``key=value`` directories applies
    hive partitioning and returns the keys as extra category columns —
    which merge paths would then persist into the file. A stored
    ``year_month``/``year`` column then conflicts with path inference on
    every subsequent read (ArrowTypeError), permanently poisoning the file.
    ``ParquetFile`` reads only the physical file. Any *stored*
    partition-key column (a previously poisoned file) is dropped so the
    next rewrite heals it.
    """
    df = pq.ParquetFile(path).read().to_pandas()
    drop = _PARTITION_KEY_COLUMNS.intersection(df.columns)
    if drop:
        df = df.drop(columns=list(drop))
    return df


def symbol_folder(symbol: str, datetime_index: bool) -> str:
    """Folder name for a symbol, with optional _index_1 suffix."""
    return f"{symbol}_index_1" if datetime_index else symbol


def bar_tag(interval: int, unit: str) -> str:
    """Store tag for a bar size: '1min' for the base key, else e.g. '5min' or '1daily'."""
    return f"{interval}min" if unit == "Minute" else f"{interval}{unit.lower()}"


def store_folder(symbol: str, datetime_index: bool, interval: int, unit: str) -> str:
    """Store folder name; non-base stores get the bar tag as a suffix."""
    folder = symbol_folder(symbol, datetime_index)
    tag = bar_tag(interval, unit)
    return folder if tag == BASE_TAG else f"{folder}_{tag}"


class StorageBackend(ABC):
    """Abstract base class for data storage backends."""

    # Single-file backends publish one canonical file; partitioned backends
    # publish a staged tree via the journaled directory swap (D4).
    partitioned = False

    def __init__(
        self,
        data_dir: Path,
        compression: str = "zstd",
        datetime_index: bool = True,
        interval: int = 1,
        unit: str = "Minute",
    ):
        if unit not in VALID_UNITS:
            valid = ", ".join(VALID_UNITS)
            raise ValueError(f"unit must be one of: {valid}, got {unit!r}")
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # Convert "none" to None for pandas (no compression)
        self.compression = None if compression == "none" else compression
        self.datetime_index = datetime_index
        self.interval = interval
        self.unit = unit
        self.tag = bar_tag(interval, unit)

    def _get_symbol_folder(self, symbol: str) -> str:
        """Get store folder name for this backend's bar size."""
        return store_folder(symbol, self.datetime_index, self.interval, self.unit)

    def _symbol_of(self, name: str) -> str | None:
        """Symbol for a store folder or file stem of this backend's tag, else None.

        A name without a tag suffix belongs to the base store.
        """
        match = _TAG_SUFFIX.search(name)
        if (match.group(1) if match else BASE_TAG) != self.tag:
            return None
        stem = name[: match.start()] if match else name
        return stem.removesuffix("_index_1")

    @abstractmethod
    def save(self, symbol: str, df: pd.DataFrame) -> None:
        """Save data for a symbol."""

    @abstractmethod
    def load(self, symbol: str) -> pd.DataFrame | None:
        """Load all data for a symbol."""

    @abstractmethod
    def list_symbols(self) -> list[str]:
        """List all symbols with stored data."""

    @abstractmethod
    def get_file_size(self, symbol: str) -> int:
        """Get total file size in bytes for a symbol."""

    @abstractmethod
    def store_exists(self, symbol: str) -> bool:
        """Cheap existence check (no data load) for the canonical store."""

    @abstractmethod
    def canonical_path(self, symbol: str) -> Path:
        """Path of the canonical store — the file, or the store directory."""

    def store_safe(self, symbol: str) -> str:
        """Collision-safe identity for staging/archive/journal paths.

        Partitioned stores identify by their store directory name; the
        single-file backend overrides with the canonical file stem so a
        same-symbol partitioned store can never collide with it under
        ``.staging``/``.archive``/``.journal``.
        """
        return self._get_symbol_folder(symbol)

    @abstractmethod
    def bar_count(self, symbol: str) -> int | None:
        """Row count from parquet metadata without loading data; None if absent."""

    def partition_groups(self, symbol: str, df: pd.DataFrame):
        """Yield ``(partition relpath, group_df)`` for a normalized frame.

        Only partitioned backends implement this; the single-file backend
        stages one part per calendar month instead.
        """
        raise NotImplementedError(f"{type(self).__name__} is not partitioned")

    def get_last_timestamp(self, symbol: str) -> datetime | None:
        """Get the last timestamp for a symbol without loading all data.

        Default implementation loads all data. Subclasses can override for efficiency.
        """
        df = self.load(symbol)
        if df is None or df.empty:
            return None
        if isinstance(df.index, pd.DatetimeIndex):
            return df.index.max().to_pydatetime()
        if "datetime" in df.columns:
            return df["datetime"].max().to_pydatetime()
        return None

    def get_first_timestamp(self, symbol: str) -> datetime | None:
        """Get the first timestamp for a symbol without loading all data.

        Default implementation loads all data. Subclasses can override for efficiency.
        """
        df = self.load(symbol)
        if df is None or df.empty:
            return None
        if isinstance(df.index, pd.DatetimeIndex):
            return df.index.min().to_pydatetime()
        if "datetime" in df.columns:
            return df["datetime"].min().to_pydatetime()
        return None

    def append(self, symbol: str, new_df: pd.DataFrame) -> None:
        """Append new data to existing data.

        Default implementation loads all data, merges, and saves.
        Subclasses can override for efficiency.
        """
        if new_df.empty:
            return
        # Normalize new data (tz-aware -> UTC naive, ns) before any comparison or merge
        if "datetime" not in new_df.columns and isinstance(new_df.index, pd.DatetimeIndex):
            new_df = new_df.reset_index(names=["datetime"])
        new_df = _prepare_dataframe(new_df, datetime_index=False)

        existing_df = self.load(symbol)
        if existing_df is None or existing_df.empty:
            self.save(symbol, new_df)
            return

        # Ensure datetime is a column for merging
        if "datetime" not in existing_df.columns and isinstance(existing_df.index, pd.DatetimeIndex):
            existing_df = existing_df.reset_index(names=["datetime"])

        merged = pd.concat([existing_df, new_df], ignore_index=True)
        merged = merged.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime")
        self.save(symbol, merged)


class SingleFileStorage(StorageBackend):
    """Store all data for each symbol in a single Parquet file."""

    def _get_filepath(self, symbol: str) -> Path:
        folder = symbol_folder(symbol, self.datetime_index)
        return self.data_dir / f"{folder}_{self.tag}.parquet"

    def save(self, symbol: str, df: pd.DataFrame) -> None:
        df = _prepare_dataframe(df, self.datetime_index)
        write_parquet_atomic(
            df,
            self._get_filepath(symbol),
            index=self.datetime_index,
            compression=self.compression,
        )

    def load(self, symbol: str) -> pd.DataFrame | None:
        filepath = self._get_filepath(symbol)
        if not filepath.exists():
            return None
        try:
            return _prepare_dataframe(pd.read_parquet(filepath), self.datetime_index)
        except Exception as e:
            logger.warning("Failed to load %s: %s", filepath, e)
            return None

    def list_symbols(self) -> list[str]:
        files = self.data_dir.glob(f"*_{self.tag}.parquet")
        return sorted(self._symbol_of(f.stem) for f in files)

    def get_file_size(self, symbol: str) -> int:
        filepath = self._get_filepath(symbol)
        return filepath.stat().st_size if filepath.exists() else 0

    def store_exists(self, symbol: str) -> bool:
        return self._get_filepath(symbol).exists()

    def canonical_path(self, symbol: str) -> Path:
        return self._get_filepath(symbol)

    def store_safe(self, symbol: str) -> str:
        return self._get_filepath(symbol).stem

    def bar_count(self, symbol: str) -> int | None:
        filepath = self._get_filepath(symbol)
        if not filepath.exists():
            return None
        try:
            return pq.read_metadata(filepath).num_rows
        except Exception:
            return None


class DailyPartitionedStorage(StorageBackend):
    """Store data partitioned by day (Hive-style: symbol/year=YYYY/month=MM/day=DD/)."""

    partitioned = True

    def _get_symbol_dir(self, symbol: str) -> Path:
        return self.data_dir / self._get_symbol_folder(symbol)

    def partition_relpath(self, symbol: str, dt: datetime) -> Path:
        """Partition path relative to the store root — used by staging too."""
        folder = self._get_symbol_folder(symbol)
        return (
            Path(f"year={dt.year}")
            / f"month={dt.month:02d}"
            / f"day={dt.day:02d}"
            / f"{folder}.parquet"
        )

    def _get_partition_path(self, symbol: str, dt: datetime) -> Path:
        return self._get_symbol_dir(symbol) / self.partition_relpath(symbol, dt)

    def partition_groups(self, symbol: str, df: pd.DataFrame):
        for date, group in df.groupby(df["datetime"].dt.date):
            relpath = self.partition_relpath(
                symbol, datetime.combine(date, datetime.min.time())
            )
            yield relpath, group

    def _get_partition_files(self, symbol: str) -> list[Path]:
        symbol_dir = self._get_symbol_dir(symbol)
        if not symbol_dir.exists():
            return []
        return sorted(symbol_dir.glob("year=*/month=*/day=*/*.parquet"))

    def save(self, symbol: str, df: pd.DataFrame) -> None:
        df = _prepare_dataframe(df, datetime_index=False)  # Keep datetime as column for groupby
        for relpath, group in self.partition_groups(symbol, df):
            filepath = self._get_symbol_dir(symbol) / relpath
            if self.datetime_index:
                group = group.set_index("datetime")
            write_parquet_atomic(
                group,
                filepath,
                index=self.datetime_index,
                compression=self.compression,
            )

    def load(self, symbol: str) -> pd.DataFrame | None:
        files = self._get_partition_files(symbol)
        if not files:
            return None
        try:
            df = pd.concat([read_partition_file(f) for f in files], ignore_index=not self.datetime_index)
            return _prepare_dataframe(df, self.datetime_index)
        except Exception as e:
            logger.warning("Failed to load partitions for %s: %s", symbol, e)
            return None

    def list_symbols(self) -> list[str]:
        symbols = []
        for item in self.data_dir.iterdir():
            symbol = self._symbol_of(item.name)
            if symbol and item.is_dir() and list(item.glob("year=*")):
                symbols.append(symbol)
        return sorted(symbols)

    def get_file_size(self, symbol: str) -> int:
        return sum(f.stat().st_size for f in self._get_partition_files(symbol))

    def get_last_timestamp(self, symbol: str) -> datetime | None:
        """Get last timestamp from the latest non-empty partition file.

        Sorted files are scanned newest-first; a 0-row partition is skipped
        rather than reporting NaT (a NaT ``last_ts`` would crash the
        incremental walk). An unreadable file reports None — a torn store
        routes to the replacement path (D1).
        """
        files = self._get_partition_files(symbol)
        for f in reversed(files):
            try:
                df = read_partition_file(f)
            except Exception as e:
                logger.warning("Failed to get last timestamp for %s: %s", symbol, e)
                return None
            if df.empty:
                continue
            col = df.index if isinstance(df.index, pd.DatetimeIndex) else df.get("datetime")
            if col is None:
                continue
            ts = col.max()
            if pd.isna(ts):
                continue
            return pd.Timestamp(ts).to_pydatetime()
        return None

    def get_first_timestamp(self, symbol: str) -> datetime | None:
        """Get first timestamp from the earliest non-empty partition file."""
        files = self._get_partition_files(symbol)
        for f in files:
            try:
                df = read_partition_file(f)
            except Exception as e:
                logger.warning("Failed to get first timestamp for %s: %s", symbol, e)
                return None
            if df.empty:
                continue
            col = df.index if isinstance(df.index, pd.DatetimeIndex) else df.get("datetime")
            if col is None:
                continue
            ts = col.min()
            if pd.isna(ts):
                continue
            return pd.Timestamp(ts).to_pydatetime()
        return None

    def append(self, symbol: str, new_df: pd.DataFrame) -> None:
        """Append new data by only updating affected partitions."""
        if new_df.empty:
            return  # before normalization: an empty frame has no datetime column to prepare
        new_df = _prepare_dataframe(new_df, datetime_index=False)

        for relpath, group in self.partition_groups(symbol, new_df):
            filepath = self._get_symbol_dir(symbol) / relpath

            # If partition exists, merge with existing data
            if filepath.exists():
                try:
                    existing = _prepare_dataframe(read_partition_file(filepath), datetime_index=False)
                    merged = pd.concat([existing, group], ignore_index=True)
                    merged = merged.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime")
                    group = merged
                except Exception as e:
                    # Fail-stop: overwriting the partition with only the new
                    # rows would silently drop its stored history.
                    raise DownloadError(
                        f"{symbol}: cannot merge partition {filepath.name}: {e}"
                    ) from e

            if self.datetime_index:
                group = group.set_index("datetime")
            write_parquet_atomic(
                group,
                filepath,
                index=self.datetime_index,
                compression=self.compression,
            )

    def store_exists(self, symbol: str) -> bool:
        return bool(self._get_partition_files(symbol))

    def canonical_path(self, symbol: str) -> Path:
        return self._get_symbol_dir(symbol)

    def bar_count(self, symbol: str) -> int | None:
        files = self._get_partition_files(symbol)
        if not files:
            return None
        try:
            return sum(pq.read_metadata(f).num_rows for f in files)
        except Exception:
            return None


class MonthlyPartitionedStorage(StorageBackend):
    """Store data partitioned by month (Hive-style: symbol/year_month=YYYY-MM/)."""

    partitioned = True

    def _get_symbol_dir(self, symbol: str) -> Path:
        return self.data_dir / self._get_symbol_folder(symbol)

    def partition_relpath(self, _symbol: str, dt: datetime) -> Path:
        """Partition path relative to the store root — used by staging too."""
        return Path(f"year_month={dt.strftime('%Y-%m')}") / "data-0.parquet"

    def _get_partition_path(self, symbol: str, dt: datetime) -> Path:
        return self._get_symbol_dir(symbol) / self.partition_relpath(symbol, dt)

    def partition_groups(self, symbol: str, df: pd.DataFrame):
        for period, group in df.groupby(df["datetime"].dt.to_period("M")):
            yield self.partition_relpath(symbol, period.to_timestamp()), group

    def _get_partition_files(self, symbol: str) -> list[Path]:
        symbol_dir = self._get_symbol_dir(symbol)
        if not symbol_dir.exists():
            return []
        return sorted(symbol_dir.glob("year_month=*/*.parquet"))

    def save(self, symbol: str, df: pd.DataFrame) -> None:
        df = _prepare_dataframe(df, datetime_index=False)  # Keep datetime as column for groupby
        for relpath, group in self.partition_groups(symbol, df):
            filepath = self._get_symbol_dir(symbol) / relpath
            if self.datetime_index:
                group = group.set_index("datetime")
            write_parquet_atomic(
                group,
                filepath,
                index=self.datetime_index,
                compression=self.compression,
            )

    def load(self, symbol: str) -> pd.DataFrame | None:
        files = self._get_partition_files(symbol)
        if not files:
            return None
        try:
            df = pd.concat([read_partition_file(f) for f in files], ignore_index=not self.datetime_index)
            return _prepare_dataframe(df, self.datetime_index)
        except Exception as e:
            logger.warning("Failed to load partitions for %s: %s", symbol, e)
            return None

    def list_symbols(self) -> list[str]:
        symbols = []
        for item in self.data_dir.iterdir():
            symbol = self._symbol_of(item.name)
            if symbol and item.is_dir() and list(item.glob("year_month=*")):
                symbols.append(symbol)
        return sorted(symbols)

    def get_file_size(self, symbol: str) -> int:
        return sum(f.stat().st_size for f in self._get_partition_files(symbol))

    def get_last_timestamp(self, symbol: str) -> datetime | None:
        """Get last timestamp from the latest non-empty partition file.

        Sorted files are scanned newest-first; a 0-row partition is skipped
        rather than reporting NaT (a NaT ``last_ts`` would crash the
        incremental walk). An unreadable file reports None — a torn store
        routes to the replacement path (D1).
        """
        files = self._get_partition_files(symbol)
        for f in reversed(files):
            try:
                df = read_partition_file(f)
            except Exception as e:
                logger.warning("Failed to get last timestamp for %s: %s", symbol, e)
                return None
            if df.empty:
                continue
            col = df.index if isinstance(df.index, pd.DatetimeIndex) else df.get("datetime")
            if col is None:
                continue
            ts = col.max()
            if pd.isna(ts):
                continue
            return pd.Timestamp(ts).to_pydatetime()
        return None

    def get_first_timestamp(self, symbol: str) -> datetime | None:
        """Get first timestamp from the earliest non-empty partition file."""
        files = self._get_partition_files(symbol)
        for f in files:
            try:
                df = read_partition_file(f)
            except Exception as e:
                logger.warning("Failed to get first timestamp for %s: %s", symbol, e)
                return None
            if df.empty:
                continue
            col = df.index if isinstance(df.index, pd.DatetimeIndex) else df.get("datetime")
            if col is None:
                continue
            ts = col.min()
            if pd.isna(ts):
                continue
            return pd.Timestamp(ts).to_pydatetime()
        return None

    def append(self, symbol: str, new_df: pd.DataFrame) -> None:
        """Append new data by only updating affected partitions."""
        if new_df.empty:
            return  # before normalization: an empty frame has no datetime column to prepare
        new_df = _prepare_dataframe(new_df, datetime_index=False)

        for relpath, group in self.partition_groups(symbol, new_df):
            filepath = self._get_symbol_dir(symbol) / relpath

            # If partition exists, merge with existing data
            if filepath.exists():
                try:
                    existing = _prepare_dataframe(read_partition_file(filepath), datetime_index=False)
                    merged = pd.concat([existing, group], ignore_index=True)
                    merged = merged.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime")
                    group = merged
                except Exception as e:
                    # Fail-stop: overwriting the partition with only the new
                    # rows would silently drop its stored history.
                    raise DownloadError(
                        f"{symbol}: cannot merge partition {filepath.name}: {e}"
                    ) from e

            if self.datetime_index:
                group = group.set_index("datetime")
            write_parquet_atomic(
                group,
                filepath,
                index=self.datetime_index,
                compression=self.compression,
            )

    def store_exists(self, symbol: str) -> bool:
        return bool(self._get_partition_files(symbol))

    def canonical_path(self, symbol: str) -> Path:
        return self._get_symbol_dir(symbol)

    def bar_count(self, symbol: str) -> int | None:
        files = self._get_partition_files(symbol)
        if not files:
            return None
        try:
            return sum(pq.read_metadata(f).num_rows for f in files)
        except Exception:
            return None


_BACKENDS = {
    StorageFormat.SINGLE: SingleFileStorage,
    StorageFormat.DAILY: DailyPartitionedStorage,
    StorageFormat.MONTHLY: MonthlyPartitionedStorage,
}


def create_storage(
    storage_format: StorageFormat,
    data_dir: Path,
    compression: str = "zstd",
    datetime_index: bool = True,
    interval: int = 1,
    unit: str = "Minute",
) -> StorageBackend:
    """Create the appropriate storage backend."""
    return _BACKENDS[storage_format](
        data_dir,
        compression=compression,
        datetime_index=datetime_index,
        interval=interval,
        unit=unit,
    )


def detect_storage_format(data_dir: Path) -> StorageFormat:
    """Auto-detect storage format based on directory structure."""
    data_dir = Path(data_dir)
    if not data_dir.exists():
        return StorageFormat.SINGLE

    for item in data_dir.iterdir():
        # Skip internal dirs (.staging/.archive/.journal) — their contents must
        # never influence format detection (D11).
        if item.name.startswith("."):
            continue
        if item.is_dir() and not item.name.endswith(".parquet"):
            if list(item.glob("year=*/month=*/day=*")):
                return StorageFormat.DAILY
            # Check for new year_month=YYYY-MM format first
            if list(item.glob("year_month=*")):
                return StorageFormat.MONTHLY
            # Also check legacy year=/month= format
            if list(item.glob("year=*/month=*")):
                return StorageFormat.MONTHLY

    return StorageFormat.SINGLE
