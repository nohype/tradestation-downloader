"""Red-phase tests for the new up/down volume and tick fields in _bars_to_dataframe."""

import pandas as pd
import pandas.api.types as ptypes

from tradestation.downloader import _OUTPUT_COLUMNS, TradeStationDownloader

SAMPLE_BARS = [
    {
        "High": "6370",
        "Low": "6368.75",
        "Open": "6369.75",
        "Close": "6370",
        "TimeStamp": "2025-02-05T11:56:00Z",
        "TotalVolume": "213",
        "DownTicks": 71,
        "DownVolume": 103,
        "OpenInterest": "0",
        "IsRealtime": False,
        "IsEndOfHistory": False,
        "TotalTicks": 162,
        "UpTicks": 91,
        "UpVolume": 110,
        "Epoch": 1738756560000,
        "BarStatus": "Closed",
    },
    {
        "High": "6370",
        "Low": "6369.25",
        "Open": "6369.75",
        "Close": "6370",
        "TimeStamp": "2025-02-05T11:57:00Z",
        "TotalVolume": "175",
        "DownTicks": 67,
        "DownVolume": 88,
        "OpenInterest": "0",
        "IsRealtime": False,
        "IsEndOfHistory": False,
        "TotalTicks": 113,
        "UpTicks": 46,
        "UpVolume": 87,
        "Epoch": 1738756620000,
        "BarStatus": "Closed",
    },
]

BASE_COLUMNS = ["datetime", "open", "high", "low", "close", "volume"]
NEW_COLUMNS = ["up_volume", "down_volume", "up_ticks", "down_ticks"]
DATA_COLUMNS = ["open_interest", "total_ticks"]
EXPECTED_COLUMNS = BASE_COLUMNS + NEW_COLUMNS + DATA_COLUMNS


class TestBarsToDataFrameVolumeFields:
    """Tests for up/down volume and tick field handling in _bars_to_dataframe."""

    def test_bars_contain_up_down_volume(self):
        """All expected columns, including the new volume/tick fields, are present."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        assert list(df.columns) == EXPECTED_COLUMNS, (
            f"Expected columns {EXPECTED_COLUMNS}, got {list(df.columns)}"
        )

    def test_up_down_volume_values_correct(self):
        """The new fields contain the exact sample values from the API response."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        for col in NEW_COLUMNS + ["volume"]:
            assert col in df.columns, f"Missing column: {col}"
        assert df["up_volume"].iloc[0] == 110
        assert df["down_volume"].iloc[0] == 103
        assert df["up_ticks"].iloc[0] == 91
        assert df["down_ticks"].iloc[0] == 71
        assert df["volume"].iloc[0] == 213

    def test_volume_still_present(self):
        """Aggregate volume (TotalVolume) is kept when the new fields are added."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        assert "volume" in df.columns, "Aggregate volume column was removed"
        assert df["volume"].iloc[0] == 213, "Aggregate volume value is incorrect"
        for col in NEW_COLUMNS:
            assert col in df.columns, (
                f"Expected new column {col} alongside the aggregate volume"
            )

    def test_up_plus_down_equals_total(self):
        """UpVolume + DownVolume equals TotalVolume for every bar."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        for col in NEW_COLUMNS + ["volume"]:
            assert col in df.columns, f"Missing column: {col}"
        assert (df["up_volume"] + df["down_volume"] == df["volume"]).all()

    def test_bars_without_up_down_volume(self):
        """Missing fields produce all-NA columns — the output schema is FIXED
        (D12: every chunk normalizes to the same 12 columns and dtypes)."""
        bars = [
            {
                "High": "6370",
                "Low": "6368.75",
                "Open": "6369.75",
                "Close": "6370",
                "TimeStamp": "2025-02-05T11:56:00Z",
                "TotalVolume": "213",
            }
        ]
        df = TradeStationDownloader._bars_to_dataframe(bars)
        assert list(df.columns) == EXPECTED_COLUMNS, (
            f"Expected fixed schema {EXPECTED_COLUMNS}, got {list(df.columns)}"
        )
        for col in NEW_COLUMNS:
            assert col in df.columns, (
                f"Missing fixed-schema column {col} when new fields are absent"
            )
            assert df[col].isna().all(), (
                f"Column {col} should be all-NA when the field is absent"
            )
            assert ptypes.is_numeric_dtype(df[col])

        # The output schema must declare the new fields so they are used when provided.
        for col in NEW_COLUMNS:
            assert col in _OUTPUT_COLUMNS, (
                f"Expected {col} to be declared in _OUTPUT_COLUMNS"
            )

    def test_up_down_volume_numeric_type(self):
        """The new fields are returned as numeric types, not strings."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        for col in NEW_COLUMNS:
            assert col in df.columns, f"Missing column: {col}"
            assert ptypes.is_numeric_dtype(df[col]), (
                f"Column {col} should be numeric, got {df[col].dtype}"
            )


class TestBarsToDataFrameDataFields:
    """Tests for the additional data fields in _bars_to_dataframe."""

    def test_data_fields_present_and_ordered(self):
        """The 2 data fields are present and appended after down_ticks."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        assert list(df.columns) == EXPECTED_COLUMNS, (
            f"Expected columns {EXPECTED_COLUMNS}, got {list(df.columns)}"
        )
        assert list(df.columns)[-2:] == DATA_COLUMNS

    def test_data_field_values_correct(self):
        """The 2 new fields contain the exact sample values from the API response."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        for col in DATA_COLUMNS:
            assert col in df.columns, f"Missing column: {col}"
        assert df["open_interest"].iloc[0] == 0
        assert df["total_ticks"].iloc[0] == 162
        assert df["open_interest"].iloc[1] == 0
        assert df["total_ticks"].iloc[1] == 113

    def test_data_fields_numeric_type(self):
        """The new data fields are returned as numeric types, not strings."""
        df = TradeStationDownloader._bars_to_dataframe(SAMPLE_BARS)
        for col in DATA_COLUMNS:
            assert col in df.columns, f"Missing column: {col}"
            assert ptypes.is_numeric_dtype(df[col]), (
                f"Column {col} should be numeric, got {df[col].dtype}"
            )

    def test_open_interest_nullable(self):
        """OpenInterest may be None or missing from the API and is handled as NA."""
        bars = [
            {
                "High": "6370",
                "Low": "6368.75",
                "Open": "6369.75",
                "Close": "6370",
                "TimeStamp": "2025-02-05T11:58:00Z",
                "TotalVolume": "150",
                "DownTicks": 50,
                "DownVolume": 70,
                "OpenInterest": None,
                "TotalTicks": 100,
                "UpTicks": 50,
                "UpVolume": 80,
                "Epoch": 1738756680000,
                "BarStatus": "Closed",
            },
            {
                "High": "6370",
                "Low": "6369.25",
                "Open": "6369.75",
                "Close": "6370",
                "TimeStamp": "2025-02-05T11:59:00Z",
                "TotalVolume": "120",
                "DownTicks": 40,
                "DownVolume": 50,
                "TotalTicks": 80,
                "UpTicks": 40,
                "UpVolume": 70,
                "Epoch": 1738756740000,
                "BarStatus": "Closed",
            },
        ]
        df = TradeStationDownloader._bars_to_dataframe(bars)
        for col in DATA_COLUMNS:
            assert col in df.columns, f"Missing column: {col}"
        assert pd.isna(df["open_interest"].iloc[0])
        assert pd.isna(df["open_interest"].iloc[1])
        assert ptypes.is_numeric_dtype(df["open_interest"])

    def test_data_fields_in_output_columns(self):
        """The new fields must be declared in _OUTPUT_COLUMNS."""
        for col in DATA_COLUMNS:
            assert col in _OUTPUT_COLUMNS, (
                f"Expected {col} to be declared in _OUTPUT_COLUMNS"
            )

    def test_data_fields_appended_after_down_ticks(self):
        """The new columns appear at the end of the output column list."""
        assert EXPECTED_COLUMNS.index("down_ticks") == 9
        assert EXPECTED_COLUMNS[10:] == DATA_COLUMNS

    def test_data_fields_missing_do_not_crash(self):
        """Missing data fields produce all-NA columns — the schema is FIXED (D12)."""
        bars = [
            {
                "High": "6370",
                "Low": "6368.75",
                "Open": "6369.75",
                "Close": "6370",
                "TimeStamp": "2025-02-05T11:56:00Z",
                "TotalVolume": "213",
                "UpTicks": 91,
                "UpVolume": 110,
                "DownTicks": 71,
                "DownVolume": 103,
            }
        ]
        df = TradeStationDownloader._bars_to_dataframe(bars)
        for col in DATA_COLUMNS:
            assert col in df.columns, (
                f"Missing fixed-schema column {col} when data fields are absent"
            )
            assert df[col].isna().all(), (
                f"Column {col} should be all-NA when the field is absent"
            )
            assert col in _OUTPUT_COLUMNS, (
                f"Expected {col} to be declared in _OUTPUT_COLUMNS"
            )
