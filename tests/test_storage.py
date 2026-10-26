"""Tests for storage module."""

from datetime import datetime

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from tradestation.models import StorageFormat
from tradestation.storage import (
    DailyPartitionedStorage,
    MonthlyPartitionedStorage,
    SingleFileStorage,
    create_storage,
    detect_storage_format,
)


def create_sample_df(dates):
    """Create a sample OHLCV DataFrame."""
    return pd.DataFrame({
        "datetime": pd.to_datetime(dates),
        "open": [100.0] * len(dates),
        "high": [101.0] * len(dates),
        "low": [99.0] * len(dates),
        "close": [100.5] * len(dates),
        "volume": [1000] * len(dates),
    })


class TestSingleFileStorage:
    """Tests for SingleFileStorage."""

    def test_save_and_load(self, temp_data_dir):
        storage = SingleFileStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30", "2024-01-01 09:31"])

        storage.save("ES", df)
        loaded = storage.load("ES")

        assert loaded is not None
        assert len(loaded) == 2
        # datetime is the index (datetime_index=True by default)
        assert list(loaded.columns) == ["open", "high", "low", "close", "volume"]
        assert loaded.index.name == "datetime"

    def test_load_nonexistent(self, temp_data_dir):
        storage = SingleFileStorage(temp_data_dir)
        assert storage.load("NONEXISTENT") is None

    def test_list_symbols(self, temp_data_dir):
        storage = SingleFileStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30"])

        storage.save("ES", df)
        storage.save("NQ", df)

        symbols = storage.list_symbols()
        assert set(symbols) == {"ES", "NQ"}

    def test_get_file_size(self, temp_data_dir):
        storage = SingleFileStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30"])

        storage.save("ES", df)
        size = storage.get_file_size("ES")

        assert size > 0


class TestDailyPartitionedStorage:
    """Tests for DailyPartitionedStorage."""

    def test_save_and_load(self, temp_data_dir):
        storage = DailyPartitionedStorage(temp_data_dir)
        df = create_sample_df([
            "2024-01-01 09:30",
            "2024-01-01 09:31",
            "2024-01-02 09:30",
        ])

        storage.save("ES", df)
        loaded = storage.load("ES")

        assert loaded is not None
        assert len(loaded) == 3

    def test_creates_partitions(self, temp_data_dir):
        storage = DailyPartitionedStorage(temp_data_dir)
        df = create_sample_df([
            "2024-01-15 09:30",
            "2024-01-16 09:30",
        ])

        storage.save("ES", df)

        # Check partition directories exist (datetime_index=True adds _index_1 suffix)
        assert (temp_data_dir / "ES_index_1" / "year=2024" / "month=01" / "day=15").exists()
        assert (temp_data_dir / "ES_index_1" / "year=2024" / "month=01" / "day=16").exists()


class TestMonthlyPartitionedStorage:
    """Tests for MonthlyPartitionedStorage."""

    def test_save_and_load(self, temp_data_dir):
        storage = MonthlyPartitionedStorage(temp_data_dir)
        df = create_sample_df([
            "2024-01-15 09:30",
            "2024-02-15 09:30",
        ])

        storage.save("ES", df)
        loaded = storage.load("ES")

        assert loaded is not None
        assert len(loaded) == 2

    def test_creates_partitions(self, temp_data_dir):
        storage = MonthlyPartitionedStorage(temp_data_dir)
        df = create_sample_df([
            "2024-01-15 09:30",
            "2024-02-15 09:30",
        ])

        storage.save("ES", df)

        # Check partition directories exist (datetime_index=True adds _index_1 suffix)
        assert (temp_data_dir / "ES_index_1" / "year_month=2024-01").exists()
        assert (temp_data_dir / "ES_index_1" / "year_month=2024-02").exists()


class TestCreateStorage:
    """Tests for create_storage factory function."""

    def test_creates_single(self, temp_data_dir):
        storage = create_storage(StorageFormat.SINGLE, temp_data_dir)
        assert isinstance(storage, SingleFileStorage)

    def test_creates_daily(self, temp_data_dir):
        storage = create_storage(StorageFormat.DAILY, temp_data_dir)
        assert isinstance(storage, DailyPartitionedStorage)

    def test_creates_monthly(self, temp_data_dir):
        storage = create_storage(StorageFormat.MONTHLY, temp_data_dir)
        assert isinstance(storage, MonthlyPartitionedStorage)


class TestDetectStorageFormat:
    """Tests for detect_storage_format function."""

    def test_detects_single(self, temp_data_dir):
        storage = SingleFileStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30"])
        storage.save("ES", df)

        detected = detect_storage_format(temp_data_dir)
        assert detected == StorageFormat.SINGLE

    def test_detects_daily(self, temp_data_dir):
        storage = DailyPartitionedStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30"])
        storage.save("ES", df)

        detected = detect_storage_format(temp_data_dir)
        assert detected == StorageFormat.DAILY

    def test_detects_monthly(self, temp_data_dir):
        storage = MonthlyPartitionedStorage(temp_data_dir)
        df = create_sample_df(["2024-01-01 09:30"])
        storage.save("ES", df)

        detected = detect_storage_format(temp_data_dir)
        assert detected == StorageFormat.MONTHLY

    def test_empty_directory(self, temp_data_dir):
        detected = detect_storage_format(temp_data_dir)
        assert detected == StorageFormat.SINGLE


STAMPS = ["2024-01-02 14:30", "2024-01-02 14:31"]
NEW_STAMPS = ["2024-01-02 14:32", "2024-01-03 09:30"]


def _write_ns_store(path, stamps):
    """Write a pandas-2 style datetime64[ns] parquet directly with pyarrow."""
    path.parent.mkdir(parents=True, exist_ok=True)
    n = len(stamps)
    table = pa.table({
        "datetime": pa.array(pd.DatetimeIndex(stamps, dtype="datetime64[ns]"), type=pa.timestamp("ns")),
        "open": pa.array([100.0] * n),
        "high": pa.array([101.0] * n),
        "low": pa.array([99.0] * n),
        "close": pa.array([100.5] * n),
        "volume": pa.array([1000] * n),
    })
    pq.write_table(table, path)


class TestNanosecondStoreCompatibility:
    """ns stores written before pandas 3 keep their unit and values through load and append."""

    @pytest.mark.parametrize("cls", [SingleFileStorage, DailyPartitionedStorage, MonthlyPartitionedStorage])
    def test_ns_store_keeps_unit_and_values_through_append(self, temp_data_dir, cls):
        storage = cls(temp_data_dir)
        legacy = (
            storage._get_filepath("ES")
            if cls is SingleFileStorage
            else storage._get_partition_path("ES", datetime(2024, 1, 2))
        )
        _write_ns_store(legacy, STAMPS)

        storage.append("ES", create_sample_df(NEW_STAMPS))
        loaded = storage.load("ES")

        assert loaded.index.dtype == "datetime64[ns]"
        assert loaded.index.tolist() == pd.to_datetime(STAMPS + NEW_STAMPS).tolist()
        assert pq.read_schema(legacy).field("datetime").type == pa.timestamp("ns")


class TestTimezoneAwareAppend:
    """append() accepts tz-aware input: it is converted to UTC-naive ns before merging."""

    @pytest.mark.parametrize("cls", [SingleFileStorage, DailyPartitionedStorage, MonthlyPartitionedStorage])
    def test_tz_aware_append_converts_to_utc_naive_ns(self, temp_data_dir, cls):
        storage = cls(temp_data_dir)
        storage.save("ES", create_sample_df(STAMPS))

        aware = create_sample_df(NEW_STAMPS)
        aware["datetime"] = aware["datetime"].dt.tz_localize("UTC").dt.tz_convert("America/Chicago")
        assert aware["datetime"].dt.tz is not None

        storage.append("ES", aware)
        loaded = storage.load("ES")

        assert loaded.index.dtype == "datetime64[ns]"
        assert loaded.index.tz is None
        assert loaded.index.tolist() == pd.to_datetime(STAMPS + NEW_STAMPS).tolist()


ALL_BACKENDS = [SingleFileStorage, DailyPartitionedStorage, MonthlyPartitionedStorage]


def _snapshot(root):
    """Map of every file under root to its bytes."""
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


class TestEmptyAppend:
    """An empty frame passed to append() is a no-op on every backend."""

    @pytest.mark.parametrize("cls", ALL_BACKENDS)
    def test_empty_append_to_missing_store_writes_nothing(self, temp_data_dir, cls):
        storage = cls(temp_data_dir)
        storage.append("ES", pd.DataFrame())
        assert storage.load("ES") is None
        assert _snapshot(temp_data_dir) == {}

    @pytest.mark.parametrize("cls", ALL_BACKENDS)
    def test_empty_append_leaves_existing_store_unchanged(self, temp_data_dir, cls):
        storage = cls(temp_data_dir)
        storage.save("ES", create_sample_df(STAMPS))
        before = _snapshot(temp_data_dir)
        assert before

        storage.append("ES", pd.DataFrame())

        assert _snapshot(temp_data_dir) == before

    @pytest.mark.parametrize("cls", ALL_BACKENDS)
    def test_empty_schema_append_leaves_existing_store_unchanged(self, temp_data_dir, cls):
        storage = cls(temp_data_dir)
        storage.save("ES", create_sample_df(STAMPS))
        before = _snapshot(temp_data_dir)

        storage.append("ES", create_sample_df([]))

        assert _snapshot(temp_data_dir) == before


class TestUnnamedDatetimeIndex:
    """A frame whose index is an unnamed DatetimeIndex stores its index as a 'datetime' column."""

    @pytest.mark.parametrize("cls", ALL_BACKENDS)
    def test_save_unnamed_index_with_datetime_index_false(self, temp_data_dir, cls):
        storage = cls(temp_data_dir, datetime_index=False)
        df = create_sample_df(STAMPS).set_index("datetime")
        df.index.name = None

        storage.save("ES", df)
        loaded = storage.load("ES")

        assert loaded is not None
        assert "datetime" in loaded.columns
        assert "index" not in loaded.columns
        assert loaded["datetime"].tolist() == pd.to_datetime(STAMPS).tolist()

    @pytest.mark.parametrize("cls", [SingleFileStorage, DailyPartitionedStorage, MonthlyPartitionedStorage])
    def test_save_unnamed_index_with_datetime_index_true_keeps_datetime_name(self, temp_data_dir, cls):
        storage = cls(temp_data_dir, datetime_index=True)
        df = create_sample_df(STAMPS).set_index("datetime")
        df.index.name = None

        storage.save("ES", df)
        loaded = storage.load("ES")

        assert loaded.index.name == "datetime"
        assert loaded.index.tolist() == pd.to_datetime(STAMPS).tolist()

    @pytest.mark.parametrize("cls", ALL_BACKENDS)
    def test_append_unnamed_index_with_datetime_index_false(self, temp_data_dir, cls):
        storage = cls(temp_data_dir, datetime_index=False)
        storage.save("ES", create_sample_df(STAMPS))
        df = create_sample_df(NEW_STAMPS).set_index("datetime")
        df.index.name = None

        storage.append("ES", df)
        loaded = storage.load("ES")

        assert "datetime" in loaded.columns
        assert "index" not in loaded.columns
        assert loaded["datetime"].tolist() == pd.to_datetime(STAMPS + NEW_STAMPS).tolist()
