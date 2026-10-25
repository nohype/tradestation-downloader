"""Tests for interval-keyed storage stores.

Spec: docs/plans/completed/INTERVAL_STORAGE_PLAN.md sections 3.2 (naming), 3.3 (storage API), 4.1.
A store is keyed by (interval, unit). The base key (interval 1, Minute) keeps the legacy
names; any other key gets a tag suffix on the file or folder name.
"""

from datetime import datetime

import pandas as pd
import pytest

from tradestation.models import StorageFormat
from tradestation.storage import create_storage

SYMBOL = "@S"
FORMATS = [StorageFormat.SINGLE, StorageFormat.DAILY, StorageFormat.MONTHLY]

# Synthetic bars, same shape as tests/test_storage.py::create_sample_df.
BASE_TIMES = ["2024-01-02 09:30", "2024-01-02 09:31"]
FIVE_TIMES = ["2024-01-02 09:30", "2024-01-02 09:35"]

# Store keys: name -> constructor kwargs (section 3.2 table columns).
CASES = {
    "base": {"interval": 1, "unit": "Minute", "datetime_index": True},
    "n5": {"interval": 5, "unit": "Minute", "datetime_index": True},
    "daily": {"interval": 1, "unit": "Daily", "datetime_index": True},
    "base_noidx": {"interval": 1, "unit": "Minute", "datetime_index": False},
    "n5_noidx": {"interval": 5, "unit": "Minute", "datetime_index": False},
}

# Expected relative path of the single bar-day file for SYMBOL on 2024-01-02 (section 3.2).
PATHS = {
    (StorageFormat.SINGLE, "base"): "@S_index_1_1min.parquet",
    (StorageFormat.SINGLE, "n5"): "@S_index_1_5min.parquet",
    (StorageFormat.SINGLE, "daily"): "@S_index_1_1daily.parquet",
    (StorageFormat.SINGLE, "base_noidx"): "@S_1min.parquet",
    (StorageFormat.SINGLE, "n5_noidx"): "@S_5min.parquet",
    (StorageFormat.DAILY, "base"): "@S_index_1/year=2024/month=01/day=02/@S_index_1.parquet",
    (StorageFormat.DAILY, "n5"): (
        "@S_index_1_5min/year=2024/month=01/day=02/@S_index_1_5min.parquet"
    ),
    (StorageFormat.DAILY, "daily"): (
        "@S_index_1_1daily/year=2024/month=01/day=02/@S_index_1_1daily.parquet"
    ),
    (StorageFormat.DAILY, "base_noidx"): "@S/year=2024/month=01/day=02/@S.parquet",
    (StorageFormat.DAILY, "n5_noidx"): "@S_5min/year=2024/month=01/day=02/@S_5min.parquet",
    (StorageFormat.MONTHLY, "base"): "@S_index_1/year_month=2024-01/data-0.parquet",
    (StorageFormat.MONTHLY, "n5"): "@S_index_1_5min/year_month=2024-01/data-0.parquet",
    (StorageFormat.MONTHLY, "daily"): "@S_index_1_1daily/year_month=2024-01/data-0.parquet",
    (StorageFormat.MONTHLY, "base_noidx"): "@S/year_month=2024-01/data-0.parquet",
    (StorageFormat.MONTHLY, "n5_noidx"): "@S_5min/year_month=2024-01/data-0.parquet",
}


def create_sample_df(dates):
    """Create a sample OHLCV DataFrame (same shape as tests/test_storage.py)."""
    return pd.DataFrame({
        "datetime": pd.to_datetime(dates),
        "open": [100.0] * len(dates),
        "high": [101.0] * len(dates),
        "low": [99.0] * len(dates),
        "close": [100.5] * len(dates),
        "volume": [1000] * len(dates),
    })


def _written(data_dir):
    """Relative POSIX paths of every parquet file under data_dir."""
    return sorted(p.relative_to(data_dir).as_posix() for p in data_dir.rglob("*.parquet"))


def _snapshot(data_dir):
    """Map relative path -> file bytes for every parquet file under data_dir."""
    return {rel: (data_dir / rel).read_bytes() for rel in _written(data_dir)}


def _store(fmt, data_dir, case):
    """Create a backend for a section 3.2 key using the new keyword arguments."""
    kwargs = CASES[case]
    return create_storage(
        fmt,
        data_dir,
        datetime_index=kwargs["datetime_index"],
        interval=kwargs["interval"],
        unit=kwargs["unit"],
    )


class TestIntervalStorePaths:
    """Section 3.2: exact on-disk paths per store key and format."""

    @pytest.mark.parametrize(
        ("fmt", "case"),
        [pytest.param(f, c, id=f"{f.value}-{c}") for f in FORMATS for c in CASES],
    )
    def test_save_writes_exact_path(self, temp_data_dir, fmt, case):
        storage = _store(fmt, temp_data_dir, case)
        storage.save(SYMBOL, create_sample_df(BASE_TIMES))

        assert _written(temp_data_dir) == [PATHS[(fmt, case)]]
        assert len(storage.load(SYMBOL)) == 2


class TestIntervalStoreIsolation:
    """Section 3.3 and 4.1: a 5-min store and the base store share one data_dir."""

    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_five_min_save_keeps_base_bytes_and_bars(self, temp_data_dir, fmt):
        base = _store(fmt, temp_data_dir, "base")
        base.save(SYMBOL, create_sample_df(BASE_TIMES))
        base_before = _snapshot(temp_data_dir)
        assert PATHS[(fmt, "base")] in base_before

        five = _store(fmt, temp_data_dir, "n5")
        five.save(SYMBOL, create_sample_df(FIVE_TIMES))

        base_after = _snapshot(temp_data_dir)
        for rel, data in base_before.items():
            assert rel in base_after
            assert base_after[rel] == data, f"base file changed: {rel}"
        assert PATHS[(fmt, "n5")] in base_after

        assert base.load(SYMBOL).index.tolist() == pd.to_datetime(BASE_TIMES).tolist()
        assert five.load(SYMBOL).index.tolist() == pd.to_datetime(FIVE_TIMES).tolist()


class TestIntervalListSymbols:
    """Section 3.3: list_symbols returns only symbols of the backend's own tag."""

    @pytest.mark.parametrize("datetime_index", [True, False], ids=["index", "noindex"])
    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_listing_is_scoped_to_tag(self, temp_data_dir, fmt, datetime_index):
        base = create_storage(
            fmt, temp_data_dir, datetime_index=datetime_index, interval=1, unit="Minute"
        )
        base.save("@NQ", create_sample_df(BASE_TIMES))
        five = create_storage(
            fmt, temp_data_dir, datetime_index=datetime_index, interval=5, unit="Minute"
        )
        five.save("@S", create_sample_df(FIVE_TIMES))
        daily = create_storage(
            fmt, temp_data_dir, datetime_index=datetime_index, interval=1, unit="Daily"
        )
        daily.save("@D", create_sample_df(BASE_TIMES))

        assert base.list_symbols() == ["@NQ"]
        assert five.list_symbols() == ["@S"]
        assert daily.list_symbols() == ["@D"]


class TestIntervalGetLastTimestamp:
    """Section 3.4: get_last_timestamp reads only the backend's own store."""

    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_each_store_reports_its_own_last_bar(self, temp_data_dir, fmt):
        base = _store(fmt, temp_data_dir, "base")
        base.save(SYMBOL, create_sample_df(BASE_TIMES))
        five = _store(fmt, temp_data_dir, "n5")
        five.save(SYMBOL, create_sample_df(FIVE_TIMES))

        assert base.get_last_timestamp(SYMBOL) == datetime(2024, 1, 2, 9, 31)
        assert five.get_last_timestamp(SYMBOL) == datetime(2024, 1, 2, 9, 35)

    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_five_min_ignores_base_store_when_empty(self, temp_data_dir, fmt):
        base = _store(fmt, temp_data_dir, "base")
        base.save(SYMBOL, create_sample_df(BASE_TIMES))
        five = _store(fmt, temp_data_dir, "n5")

        assert five.get_last_timestamp(SYMBOL) is None


class TestCreateStorageInterval:
    """Section 3.3: create_storage accepts and forwards interval and unit."""

    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_defaults_to_base_key(self, temp_data_dir, fmt):
        storage = create_storage(fmt, temp_data_dir)

        assert storage.interval == 1
        assert storage.unit == "Minute"

    @pytest.mark.parametrize("case", ["n5", "daily"])
    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_forwards_interval_and_unit(self, temp_data_dir, fmt, case):
        kwargs = CASES[case]
        storage = create_storage(
            fmt, temp_data_dir, interval=kwargs["interval"], unit=kwargs["unit"]
        )

        assert storage.interval == kwargs["interval"]
        assert storage.unit == kwargs["unit"]

        storage.save(SYMBOL, create_sample_df(BASE_TIMES))
        assert _written(temp_data_dir) == [PATHS[(fmt, case)]]

    @pytest.mark.parametrize("fmt", FORMATS, ids=lambda f: f.value)
    def test_invalid_unit_raises_value_error(self, temp_data_dir, fmt):
        with pytest.raises(ValueError, match="(?i)unit"):
            create_storage(fmt, temp_data_dir, interval=1, unit="Hourly")
