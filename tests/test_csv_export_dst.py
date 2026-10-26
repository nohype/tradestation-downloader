"""DST characterisation and red tests for plain CSV and TS CSV time basis.

Covers docs/plans/completed/CSV_DST_FIX_PLAN.md section 4 subtask 1.1:

- P1-P3, G1: plain CSV (.txt) stays UTC and attributes.ini SESSION times stay
  exchange-local. These are characterisation tests; they are green on current
  code by design (D1, D3).
- T1-T4: TS CSV (_ts.txt) bar stamps are exchange-local under the default
  ``ts_csv_time_basis`` ("local", TradeStation ASCII spec; D2, D11).
- U1-U3: ``ts_csv_time_basis: utc`` writes UTC stamps with no duplicates.
- L1-L2: explicit ``ts_csv_time_basis: local`` writes the exchange-local output.
"""

import importlib
import json
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from tradestation.csv_format import parse_ts_csv
from tradestation.storage import SingleFileStorage

CSV_EXPORT = importlib.import_module("tradestation.csv_export")

_SYMBOL = "@ES"
_EXCHANGE_TZ = "America/Chicago"

# Fall back 2024-11-03: CDT -> CST at 07:00 UTC (01:00 wall clock repeats).
FALL_BACK_START = "2024-11-03 05:58"
FALL_BACK_END = "2024-11-03 08:02"
FALL_BACK_ROWS = 125
FALL_BACK_DUPLICATES = 60  # 01:00-01:59 occurs in both CDT and CST.

# Spring forward 2024-03-10: CST -> CDT at 08:00 UTC (02:00-02:59 never exists).
SPRING_FORWARD_START = "2024-03-10 06:58"
SPRING_FORWARD_END = "2024-03-10 09:02"

# Shorter spring-forward input for L2: local stamps run 00:58-01:59 CST then
# 03:00-03:02 CDT, matching the plan's characterised first/last stamps.
SPRING_FORWARD_L2_END = "2024-03-10 08:02"

# January bars: one contiguous block 14:30-21:00 UTC = 08:30-15:00 CST.
JANUARY_SESSION_START = "2024-01-15 14:30"
JANUARY_SESSION_END = "2024-01-15 21:00"


def _minute_range(start, end):
    """Inclusive minute range of naive UTC timestamps (storage is UTC naive)."""
    return pd.date_range(start=start, end=end, freq="min")


def _make_df(dates):
    """Create a 1-minute OHLCV DataFrame for the given UTC timestamps."""
    n = len(dates)
    return pd.DataFrame({
        "datetime": pd.to_datetime(dates),
        "open": [100.0] * n,
        "high": [101.0] * n,
        "low": [99.0] * n,
        "close": [100.5] * n,
        "volume": list(range(1000, 1000 + n)),
    })


def _save_symbol(data_dir, symbol, df):
    """Save a DataFrame via the default single-file storage backend."""
    SingleFileStorage(data_dir).save(symbol, df)


def _write_config(temp_data_dir, ts_csv_time_basis=None):
    """Write a minimal config.yaml; optionally set ``ts_csv_time_basis``."""
    lines = [
        "tradestation:",
        '  client_id: "client_id"',
        '  client_secret: "client_secret"',
        '  refresh_token: "refresh_token"',
        f'data_dir: "{temp_data_dir.as_posix()}"',
    ]
    if ts_csv_time_basis is not None:
        lines.append(f'ts_csv_time_basis: "{ts_csv_time_basis}"')
    config_path = temp_data_dir / "config.yaml"
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config_path


@pytest.fixture(autouse=True)
def _metadata_json(temp_data_dir):
    """Write a sufficient metadata.json for @ES (America/Chicago).

    This keeps attributes_ini.ensure_metadata from regenerating metadata, so
    run_metadata (which would hit the TradeStation API) is never invoked.
    """
    metadata = {
        "generated_at": "2024-01-01T00:00:00Z",
        "data_dir": str(temp_data_dir),
        "timezone": "UTC",
        "symbols": {
            _SYMBOL: {
                "symbol": _SYMBOL,
                "api": {
                    "AssetType": "FUTURE",
                    "Exchange": "CME",
                    "Description": "E-mini S&P 500",
                    "PriceFormat": {
                        "Format": "Decimal",
                        "Decimals": "2",
                        "Increment": "0.25",
                        "PointValue": "50",
                    },
                },
                "downloaded_data": {"exchange_timezone": _EXCHANGE_TZ},
            }
        },
    }
    (temp_data_dir / "metadata.json").write_text(
        json.dumps(metadata), encoding="utf-8"
    )


@pytest.fixture(autouse=True)
def _no_api_calls():
    """Make any TradeStation API path blow up instead of touching the network."""
    run_metadata = Mock(side_effect=AssertionError("run_metadata must not be called"))
    auth = Mock(side_effect=AssertionError("TradeStationAuth must not be used"))
    with (
        patch("tradestation.metadata.run_metadata", run_metadata),
        patch("tradestation.metadata.TradeStationAuth", auth),
    ):
        yield


def _run_plain_export(temp_data_dir):
    config_path = _write_config(temp_data_dir)
    return CSV_EXPORT.run_export_csv(str(config_path), symbols=[_SYMBOL])


def _run_ts_export(temp_data_dir, ts_csv_time_basis=None):
    config_path = _write_config(temp_data_dir, ts_csv_time_basis)
    return CSV_EXPORT.run_export_ts_csv(str(config_path), symbols=[_SYMBOL])


def _plain_path(temp_data_dir, symbol=_SYMBOL):
    return temp_data_dir.parent / "plain_data" / f"{symbol}.txt"


def _ts_path(temp_data_dir, symbol=_SYMBOL):
    return temp_data_dir.parent / "plain_data" / f"{symbol}_ts.txt"


def _read_stamps(path):
    """Return the Date/Time columns of an export file as 'MM/DD/YYYY HH:MM'."""
    lines = path.read_text(encoding="utf-8").splitlines()
    stamps = []
    for line in lines[1:]:
        date, time = line.split(",")[:2]
        stamps.append(f"{date} {time}")
    return stamps


def _expected_stamps(dates, tz=None):
    """Expected 'MM/DD/YYYY HH:MM' stamps for UTC ``dates``, optionally shifted to ``tz``."""
    index = pd.to_datetime(dates)
    if tz is not None:
        index = index.tz_localize("UTC").tz_convert(tz)
    return [ts.strftime("%m/%d/%Y %H:%M") for ts in index]


def _read_ini_rows(temp_data_dir):
    """Parse plain_data/attributes.ini into {SYMBOL: row dict}."""
    import csv
    import io

    path = temp_data_dir.parent / "plain_data" / "attributes.ini"
    records = [
        record
        for record in csv.reader(io.StringIO(path.read_text(encoding="utf-8")))
        if record
    ]
    header = records[0]
    return {
        record[0]: dict(zip(header, record, strict=False)) for record in records[1:]
    }


class TestPlainCsvUtcAcrossDst:
    """P1-P3: the plain .txt export writes UTC stamps verbatim (D1)."""

    def test_plain_csv_stamps_are_utc_across_fall_back(self, temp_data_dir):
        """P1: 05:58-08:02 UTC on 2024-11-03 is written verbatim."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_plain_export(temp_data_dir) == 0

        assert _read_stamps(_plain_path(temp_data_dir)) == _expected_stamps(dates)

    def test_plain_csv_has_no_duplicate_stamps_across_fall_back(self, temp_data_dir):
        """P2: no timestamp is duplicated by the fall-back fold."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_plain_export(temp_data_dir) == 0

        stamps = _read_stamps(_plain_path(temp_data_dir))
        assert len(stamps) == FALL_BACK_ROWS
        assert len(set(stamps)) == FALL_BACK_ROWS

    def test_plain_csv_stamps_are_utc_across_spring_forward(self, temp_data_dir):
        """P3: 06:58-09:02 UTC on 2024-03-10 is written verbatim."""
        dates = _minute_range(SPRING_FORWARD_START, SPRING_FORWARD_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_plain_export(temp_data_dir) == 0

        assert _read_stamps(_plain_path(temp_data_dir)) == _expected_stamps(dates)


class TestAttributesSessionLocal:
    """G1: attributes.ini SESSION columns stay exchange-local (D3)."""

    def test_ts_attributes_session_times_stay_exchange_local(self, temp_data_dir):
        """14:30-21:00 UTC in January is 08:30-15:00 CST; SESSION 1 must show that."""
        dates = _minute_range(JANUARY_SESSION_START, JANUARY_SESSION_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir) == 0

        rows = _read_ini_rows(temp_data_dir)
        row = rows["ES_ts"]
        assert row["SESSION 1 START TIME"] == "0830"
        assert row["SESSION 1 END TIME"] == "1500"


class TestTsCsvDefaultLocalBasis:
    """T1-T4: the default ts_csv_time_basis is local (exchange wall clock, D2)."""

    def test_ts_csv_default_stamps_are_local_across_fall_back(self, temp_data_dir):
        """T1: with no config key, _ts.txt stamps are the exchange-local time of the input."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir) == 0

        assert _read_stamps(_ts_path(temp_data_dir)) == _expected_stamps(dates, _EXCHANGE_TZ)

    def test_ts_csv_default_repeats_fall_back_hour(self, temp_data_dir):
        """T2: the local default writes the repeated 01:00-01:59 hour twice (format limit)."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir) == 0

        stamps = _read_stamps(_ts_path(temp_data_dir))
        assert len(stamps) == FALL_BACK_ROWS
        assert len(stamps) - len(set(stamps)) == FALL_BACK_DUPLICATES

    def test_ts_csv_default_stamps_are_local_across_spring_forward(self, temp_data_dir):
        """T3: 06:58-09:02 UTC on 2024-03-10 is written as 00:58-04:02 local (no 02:xx)."""
        dates = _minute_range(SPRING_FORWARD_START, SPRING_FORWARD_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir) == 0

        assert _read_stamps(_ts_path(temp_data_dir)) == _expected_stamps(dates, _EXCHANGE_TZ)

    def test_ts_csv_default_round_trips_through_parse_ts_csv(self, temp_data_dir):
        """T4: parse_ts_csv with the exchange timezone returns the original UTC datetimes.

        Spring-forward input only: a repeated fall-back hour makes the local
        stamps ambiguous, and parse_ts_csv raises on them.
        """
        dates = _minute_range(SPRING_FORWARD_START, SPRING_FORWARD_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir) == 0

        parsed = parse_ts_csv(_ts_path(temp_data_dir), timezone=_EXCHANGE_TZ)
        assert parsed is not None
        assert list(parsed["datetime"]) == list(pd.to_datetime(dates))


class TestTsCsvExplicitUtcBasis:
    """U1-U3: ts_csv_time_basis: utc writes UTC stamps with no duplicates (D2)."""

    def test_ts_csv_utc_basis_stamps_are_utc_across_fall_back(self, temp_data_dir):
        """U1: with basis utc, _ts.txt stamps equal the UTC input."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir, ts_csv_time_basis="utc") == 0

        assert _read_stamps(_ts_path(temp_data_dir)) == _expected_stamps(dates)

    def test_ts_csv_utc_basis_has_no_duplicate_stamps_across_fall_back(
        self, temp_data_dir
    ):
        """U2: the UTC basis cannot produce duplicate stamps across the fold."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir, ts_csv_time_basis="utc") == 0

        stamps = _read_stamps(_ts_path(temp_data_dir))
        assert len(stamps) == FALL_BACK_ROWS
        assert len(set(stamps)) == FALL_BACK_ROWS

    def test_ts_csv_utc_basis_round_trips_through_parse_ts_csv(self, temp_data_dir):
        """U3: parse_ts_csv (no timezone) returns the original UTC datetimes."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir, ts_csv_time_basis="utc") == 0

        parsed = parse_ts_csv(_ts_path(temp_data_dir))
        assert parsed is not None
        assert list(parsed["datetime"]) == list(pd.to_datetime(dates))


class TestTsCsvLocalBasis:
    """L1-L2: explicit ts_csv_time_basis: local writes the exchange-local output (D2)."""

    def test_ts_csv_local_basis_keeps_duplicates_across_fall_back(self, temp_data_dir):
        """L1: local stamps repeat 01:00-01:59; 60 duplicate stamps in total."""
        dates = _minute_range(FALL_BACK_START, FALL_BACK_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir, ts_csv_time_basis="local") == 0

        stamps = _read_stamps(_ts_path(temp_data_dir))
        assert len(stamps) == FALL_BACK_ROWS
        assert len(stamps) - len(set(stamps)) == FALL_BACK_DUPLICATES
        for minute in range(60):
            stamp = f"11/03/2024 01:{minute:02d}"
            assert stamps.count(stamp) == 2

    def test_ts_csv_local_basis_spring_forward_matches_legacy(self, temp_data_dir):
        """L2: local stamps run 00:58-01:59 then 03:00-03:02; no 02:xx."""
        dates = _minute_range(SPRING_FORWARD_START, SPRING_FORWARD_L2_END)
        _save_symbol(temp_data_dir, _SYMBOL, _make_df(dates))

        assert _run_ts_export(temp_data_dir, ts_csv_time_basis="local") == 0

        stamps = _read_stamps(_ts_path(temp_data_dir))
        assert stamps[0] == "03/10/2024 00:58"
        assert stamps[-1] == "03/10/2024 03:02"
        assert not any(" 02:" in stamp for stamp in stamps)
