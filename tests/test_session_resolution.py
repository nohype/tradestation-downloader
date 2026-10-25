"""Tests for session resolution, output naming, and session export (SESSIONS_PLAN 1.5).

Written before tradestation/sessions.py and tradestation/session_resample.py exist (red
phase). New symbols are imported inside each test, so every test fails on its own missing
symbol (ImportError or AttributeError) instead of the whole file failing to collect.

Coverage:
  (i)   .cst file -> definition as encoded (name, source, intervals, end_of_session)
  (ii)  custom start/end with overnight interval and days omitted (Sun..Fri)
  (iii) custom with explicit days
  (iv)  resolve_session source rules
  (v)   naming (suffixes, _1min strip, sanitization) and output_path
  (vi)  export: UTC -> local across CST/CDT, parquet metadata, source, empty result

Session time-zone lookup and run_download integration live in test_session_integration.py.

No network: TradeStationAuth.__init__ and the metadata writers are patched to raise.
"""

import logging
import shutil
from datetime import datetime
from fnmatch import fnmatch
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq
import pytest

from tradestation.models import Compression, DownloadConfig
from tradestation.storage import SingleFileStorage

SESSION_FIXTURES = Path(__file__).parent / "fixtures" / "sessions"

# 2024-03-10 is the US DST start (02:00 CST = 08:00 UTC = 03:00 CDT) and a Sunday.
DST_DAY_UTC_STAMPS = ["2024-03-10 07:59", "2024-03-10 08:00", "2024-03-10 08:01"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _offline_only(monkeypatch):
    """Session mode is offline and read-only: fail if any API client or metadata writer runs."""
    from tradestation import attributes_ini, metadata
    from tradestation.auth import TradeStationAuth

    def _forbidden(name):
        def _raise(*_args, **_kwargs):
            raise AssertionError(f"{name} must not be called in session mode")

        return _raise

    monkeypatch.setattr(TradeStationAuth, "__init__", _forbidden("TradeStationAuth()"))
    monkeypatch.setattr(attributes_ini, "ensure_metadata", _forbidden("ensure_metadata"))
    monkeypatch.setattr(attributes_ini, "find_metadata_entry", _forbidden("find_metadata_entry"))
    monkeypatch.setattr(metadata, "run_metadata", _forbidden("run_metadata"))


def _session_settings(**kwargs):
    from tradestation.models import SessionSettings

    return SessionSettings(**kwargs)


def _resolve(**kwargs):
    from tradestation.sessions import resolve_session

    return resolve_session(_session_settings(**kwargs))


def _config(data_dir, session):
    config = DownloadConfig(
        client_id="client_id",
        client_secret="client_secret",
        refresh_token="refresh_token",
        data_dir=str(data_dir),
    )
    config.session = session
    return config


def _base_bars(utc_stamps, closes=None):
    """Synthetic 1-minute bars in the base-data layout (UTC naive, bar-END stamps)."""
    n = len(utc_stamps)
    closes = list(closes) if closes is not None else [100.0 + i for i in range(n)]
    return pd.DataFrame(
        {
            "datetime": pd.to_datetime(utc_stamps),
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": [10] * n,
            "up_volume": [6] * n,
            "down_volume": [4] * n,
            "up_ticks": [3] * n,
            "down_ticks": [2] * n,
            "open_interest": [1000] * n,
            "total_ticks": [5] * n,
        }
    )


def _write_base(data_dir, symbol, utc_stamps, closes=None):
    """Write base 1-minute data with the real single-file layout (@S -> @S_index_1_1min.parquet)."""
    storage = SingleFileStorage(data_dir, compression="zstd", datetime_index=True)
    storage.save(symbol, _base_bars(utc_stamps, closes))
    return storage


def _export(config, storage, symbols, tz_by_symbol):
    from tradestation.session_resample import export_sessions

    return export_sessions(config, storage, symbols, tz_by_symbol)


# ---------------------------------------------------------------------------
# (i) .cst file -> definition, as encoded
# ---------------------------------------------------------------------------


def test_cst_1800_1700_intervals_as_encoded():
    definition = _resolve(file=str(SESSION_FIXTURES / "1800-1700.cst"))

    assert definition.name == "1800-1700"
    assert definition.source == "file"
    # Sun..Thu 18:00 start, 23h duration, flag 1. Five intervals: no Sun-Fri default is applied.
    assert [iv.start_of_week for iv in definition.intervals] == [1080, 2520, 3960, 5400, 6840]
    assert all(iv.duration_minutes == 1380 for iv in definition.intervals)
    assert all(iv.end_of_session is True for iv in definition.intervals)


def test_cst_split_session_end_of_session_flag_on_2359_interval_only():
    definition = _resolve(file=str(SESSION_FIXTURES / "0829-2359-SPLIT.cst"))

    assert definition.name == "0829-2359-SPLIT"
    assert definition.source == "file"
    assert len(definition.intervals) == 10
    first_day = definition.intervals[0]
    assert first_day.start_day == "mon"
    assert first_day.start_of_week == 1440 + 509  # Mon 08:29
    assert (first_day.duration_minutes, first_day.end_of_session) == (450, False)  # to 15:59
    evening = definition.intervals[1]
    assert evening.start_of_week == 1440 + 1049  # Mon 17:29
    assert (evening.duration_minutes, evening.end_of_session) == (390, True)  # to 23:59


def test_cst_0040_1600_used_as_encoded_not_renamed():
    definition = _resolve(file=str(SESSION_FIXTURES / "0040-1600.cst"))

    # File name says 00:40, the encoded start is Mon 04:00 (known mismatch, section 2.3).
    assert definition.intervals[0].start_day == "mon"
    assert definition.intervals[0].start_of_week == 1440 + 240
    assert definition.intervals[0].duration_minutes == 720
    assert len(definition.intervals) == 5


def test_cst_247_keeps_saturday_start_interval():
    definition = _resolve(file=str(SESSION_FIXTURES / "247.cst"))

    # The Sun-Fri default is NOT applied to .cst files: the Saturday-start interval is kept.
    assert definition.name == "247"
    assert definition.intervals[0].start_day == "sat"
    assert definition.intervals[0].start_of_week == 6 * 1440
    assert definition.intervals[0].duration_minutes == 1439
    assert definition.intervals[0].end_of_session is False
    assert len(definition.intervals) == 7


def test_cst_24_hour_format_b_has_no_sunday_interval_and_sanitized_name():
    definition = _resolve(file=str(SESSION_FIXTURES / "24 Hour.cst"))

    # Format B file: stem "24 Hour" -> sanitized "24-Hour" (3.5).
    assert definition.name == "24-Hour"
    assert definition.source == "file"
    assert len(definition.intervals) == 5
    assert {iv.start_day for iv in definition.intervals} == {"mon", "tue", "wed", "thu", "fri"}
    assert all(iv.duration_minutes == 1440 for iv in definition.intervals)
    assert all(iv.end_of_session is True for iv in definition.intervals)


# ---------------------------------------------------------------------------
# (ii) custom start/end, overnight, days omitted
# ---------------------------------------------------------------------------


def test_custom_overnight_days_omitted_gives_sun_to_fri_intervals():
    definition = _resolve(start="19:00", end="13:20")

    assert definition.source == "custom"
    assert [iv.start_day for iv in definition.intervals] == [
        "sun",
        "mon",
        "tue",
        "wed",
        "thu",
        "fri",
    ]
    assert [iv.start_of_week for iv in definition.intervals] == [
        d * 1440 + 19 * 60 for d in range(6)
    ]
    # (end - start) % 1440 = 18h20m, the overnight duration.
    assert all(iv.duration_minutes == 1100 for iv in definition.intervals)
    assert all(iv.end_of_session is False for iv in definition.intervals)
    assert definition.name == "custom_1900-1320"


def test_custom_same_day_interval_duration_and_day_anchoring():
    definition = _resolve(start="08:00", end="13:20")

    assert [iv.start_of_week for iv in definition.intervals] == [
        d * 1440 + 8 * 60 for d in range(6)
    ]
    assert all(iv.duration_minutes == 320 for iv in definition.intervals)
    assert all(iv.end_of_session is False for iv in definition.intervals)


# ---------------------------------------------------------------------------
# (iii) custom with explicit days
# ---------------------------------------------------------------------------


def test_custom_explicit_days_gives_exactly_those_intervals():
    definition = _resolve(start="19:00", end="13:20", days=("mon", "wed", "fri"))

    assert sorted(iv.start_of_week for iv in definition.intervals) == [
        1 * 1440 + 1140,
        3 * 1440 + 1140,
        5 * 1440 + 1140,
    ]
    assert all(iv.duration_minutes == 1100 for iv in definition.intervals)
    assert all(iv.end_of_session is False for iv in definition.intervals)
    assert definition.name == "custom_1900-1320_MWF"


# ---------------------------------------------------------------------------
# (iv) source rules: exactly one source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {},  # no source
        {"file": str(SESSION_FIXTURES / "1800-1700.cst"), "start": "19:00", "end": "13:20"},
        {"start": "19:00"},  # start without end
        {"end": "13:20"},  # end without start
        {"days": ("mon",)},  # days without start/end (Q2)
        {"file": str(SESSION_FIXTURES / "1800-1700.cst"), "days": ("mon",)},
        {"start": "19:00", "end": "19:00"},  # start == end
    ],
)
def test_resolve_session_rejects_zero_or_mixed_sources(kwargs):
    from tradestation.sessions import SessionError

    with pytest.raises(SessionError):
        _resolve(**kwargs)


# ---------------------------------------------------------------------------
# (v) naming and output paths
# ---------------------------------------------------------------------------


def test_custom_name_has_no_days_suffix_when_days_omitted():
    from tradestation.sessions import build_custom_session, custom_session_name

    assert custom_session_name("19:00", "13:20", None) == "custom_1900-1320"
    assert build_custom_session("19:00", "13:20").name == "custom_1900-1320"
    assert _resolve(start="19:00", end="13:20").name == "custom_1900-1320"


def test_custom_name_zero_pads_hhmm():
    from tradestation.sessions import custom_session_name

    assert custom_session_name("08:05", "09:00", None) == "custom_0805-0900"


def test_custom_name_days_suffix_in_week_order_not_input_order():
    from tradestation.sessions import custom_session_name

    assert (
        custom_session_name("19:00", "13:20", ("fri", "mon", "tue", "wed", "thu"))
        == "custom_1900-1320_MTWRF"
    )
    # Explicit sun..fri keeps the suffix (accepted consequence, 3.5).
    assert (
        custom_session_name("19:00", "13:20", ("sun", "mon", "tue", "wed", "thu", "fri"))
        == "custom_1900-1320_UMTWRF"
    )


def test_output_path_with_datetime_index():
    from tradestation.session_resample import output_path

    path = output_path(Path("data"), "@S", 50, "custom_1900-1320", True)
    assert path == Path("data") / "@S_index_1_50min_custom_1900-1320.parquet"


def test_output_path_without_datetime_index():
    from tradestation.session_resample import output_path

    path = output_path(Path("data"), "@S", 50, "custom_1900-1320", False)
    assert path == Path("data") / "@S_50min_custom_1900-1320.parquet"


def test_cst_name_sanitization_replaces_unsafe_characters():
    definition = _resolve(file=str(SESSION_FIXTURES / "US Stock with Pre & Post Market.cst"))

    assert definition.name == "US-Stock-with-Pre---Post-Market"


@pytest.mark.parametrize(
    ("stem", "expected"),
    [
        ("X_1min", "X"),
        ("X_1min_1min", "X"),  # repeated strip (L1)
        ("X_1MIN_1min", "X"),  # case-insensitive
    ],
)
def test_cst_trailing_1min_is_stripped_repeatedly_and_output_never_matches_base_glob(
    temp_data_dir, stem, expected
):
    from tradestation.session_resample import output_path

    path = temp_data_dir / f"{stem}.cst"
    shutil.copy(SESSION_FIXTURES / "1800-1700.cst", path)

    definition = _resolve(file=str(path))

    assert definition.name == expected
    # storage.py:143-144 lists symbols with the glob "*_1min.parquet"; a session file must not match it.
    for datetime_index in (True, False):
        out = output_path(temp_data_dir, "@S", 50, definition.name, datetime_index)
        assert not fnmatch(out.name, "*_1min.parquet"), out.name


@pytest.mark.parametrize("stem", ["_1min", "_1min_1min"])
def test_cst_stem_empty_after_repeated_1min_strip_raises(temp_data_dir, stem):
    from tradestation.sessions import SessionError

    path = temp_data_dir / f"{stem}.cst"
    shutil.copy(SESSION_FIXTURES / "1800-1700.cst", path)

    with pytest.raises(SessionError):
        _resolve(file=str(path))


# ---------------------------------------------------------------------------
# (vi) export: real SingleFileStorage on a temp data dir
# ---------------------------------------------------------------------------


def test_export_index_is_utc_across_cst_to_cdt(temp_data_dir):
    storage = _write_base(temp_data_dir, "@S", DST_DAY_UTC_STAMPS, closes=[101.0, 102.0, 103.0])
    config = _config(temp_data_dir, _session_settings(start="00:00", end="23:59", bar_minutes=1))

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    expected = temp_data_dir / "@S_index_1_1min_custom_0000-2359.parquet"
    assert paths == [expected]
    out = pd.read_parquet(expected)
    # The index is UTC naive (base-data convention): 07:59 UTC = 01:59 CST,
    # 08:00 UTC = 03:00 CDT (02:xx local does not exist that day).
    assert out.index.tz is None
    assert list(out.index) == [
        datetime(2024, 3, 10, 7, 59),
        datetime(2024, 3, 10, 8, 0),
        datetime(2024, 3, 10, 8, 1),
    ]
    assert list(out["close"]) == [101.0, 102.0, 103.0]


def test_export_parquet_metadata_marks_exchange_timezone_and_custom_source(temp_data_dir):
    storage = _write_base(temp_data_dir, "@S", DST_DAY_UTC_STAMPS)
    config = _config(temp_data_dir, _session_settings(start="00:00", end="23:59", bar_minutes=1))

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    key_values = pq.read_schema(paths[0]).metadata
    assert key_values[b"exchange_timezone"] == b"America/Chicago"
    assert key_values[b"session_source"] == b"custom"


def test_export_file_source_uses_cst_as_is_and_records_file_source(temp_data_dir):
    # Sunday 2024-01-14 19:00 CST (UTC-6) = 2024-01-15 01:00 UTC; 1800-1700 Sun interval.
    storage = _write_base(temp_data_dir, "@S", ["2024-01-15 01:00"], closes=[200.0])
    config = _config(
        temp_data_dir,
        _session_settings(file=str(SESSION_FIXTURES / "1800-1700.cst"), bar_minutes=60),
    )

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    expected = temp_data_dir / "@S_index_1_60min_1800-1700.parquet"
    assert paths == [expected]
    out = pd.read_parquet(expected)
    assert datetime(2024, 1, 15, 1, 0) in list(out.index)
    assert pq.read_schema(expected).metadata[b"session_source"] == b"file"


def test_export_only_processes_symbols_it_is_given(temp_data_dir):
    storage = _write_base(temp_data_dir, "@S", DST_DAY_UTC_STAMPS)
    _write_base(temp_data_dir, "@NQ", DST_DAY_UTC_STAMPS)
    config = _config(temp_data_dir, _session_settings(start="00:00", end="23:59", bar_minutes=1))

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago", "@NQ": "America/Chicago"})

    assert paths == [temp_data_dir / "@S_index_1_1min_custom_0000-2359.parquet"]
    assert not list(temp_data_dir.glob("@NQ_*_custom_*"))


def test_export_empty_result_writes_nothing_and_logs_warning(temp_data_dir, caplog):
    # Bars are on Wednesday 2024-01-17; the session only runs on Monday 00:00-01:00.
    storage = _write_base(temp_data_dir, "@S", ["2024-01-17 16:00", "2024-01-17 16:01"])
    config = _config(
        temp_data_dir,
        _session_settings(start="00:00", end="01:00", days=("mon",), bar_minutes=5),
    )

    with caplog.at_level(logging.WARNING):
        paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    assert paths == []
    assert not list(temp_data_dir.glob("*_5min_*"))
    assert any(record.levelno == logging.WARNING for record in caplog.records)


class _FakeStorage:
    """Stand-in for a StorageBackend: serves one symbol's base data, rejects writes of base data."""

    def __init__(self, data_dir, frame):
        self.data_dir = Path(data_dir)
        self.datetime_index = True
        self._frame = frame

    def load(self, symbol):
        return self._frame.copy() if symbol == "@S" else None

    def save(self, _symbol, _df):
        raise AssertionError("session export must not write base 1-minute data")


def test_export_with_fake_storage_converts_utc_and_writes_to_data_dir(temp_data_dir):
    frame = _base_bars(DST_DAY_UTC_STAMPS, closes=[101.0, 102.0, 103.0]).set_index("datetime")
    storage = _FakeStorage(temp_data_dir, frame)
    config = _config(temp_data_dir, _session_settings(start="00:00", end="23:59", bar_minutes=1))

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    assert paths == [temp_data_dir / "@S_index_1_1min_custom_0000-2359.parquet"]
    out = pd.read_parquet(paths[0])
    # UTC naive index: the input UTC stamps pass through unchanged.
    assert list(out.index) == [
        datetime(2024, 3, 10, 7, 59),
        datetime(2024, 3, 10, 8, 0),
        datetime(2024, 3, 10, 8, 1),
    ]


# ---------------------------------------------------------------------------
# 3.2a export cases beyond (vi)
# ---------------------------------------------------------------------------


def test_export_each_symbol_uses_its_own_timezone(temp_data_dir):
    # Sunday 2024-03-10 (US spring-forward). Session 00:00-06:00 local, N=60.
    # Both indexes are UTC, so identical stamps cannot discriminate the tz; the
    # difference is which bars fall inside each symbol's local session.
    # Chicago: 00:00 CST = 06:00 UTC (S); the 05:30 bar is before the session and
    # the 06:30 bar lands in the (06:00, 07:00] UTC bucket -> [07:00].
    # New York: 00:00 EST = 05:00 UTC (S); 05:30 -> 06:00, 06:30 -> 07:00 -> [06:00, 07:00].
    stamps = ["2024-03-10 05:30", "2024-03-10 06:30"]
    storage = _write_base(temp_data_dir, "@S", stamps)
    _write_base(temp_data_dir, "@NQ", stamps)
    config = _config(temp_data_dir, _session_settings(start="00:00", end="06:00", bar_minutes=60))

    paths = _export(
        config, storage, ["@S", "@NQ"], {"@S": "America/Chicago", "@NQ": "America/New_York"}
    )

    assert paths == [
        temp_data_dir / "@S_index_1_60min_custom_0000-0600.parquet",
        temp_data_dir / "@NQ_index_1_60min_custom_0000-0600.parquet",
    ]
    assert list(pd.read_parquet(paths[0]).index) == [datetime(2024, 3, 10, 7, 0)]
    assert list(pd.read_parquet(paths[1]).index) == [
        datetime(2024, 3, 10, 6, 0),
        datetime(2024, 3, 10, 7, 0),
    ]
    assert pq.read_schema(paths[0]).metadata[b"exchange_timezone"] == b"America/Chicago"
    assert pq.read_schema(paths[1]).metadata[b"exchange_timezone"] == b"America/New_York"


def test_export_writes_with_config_compression(temp_data_dir):
    storage = _write_base(temp_data_dir, "@S", DST_DAY_UTC_STAMPS)
    config = _config(temp_data_dir, _session_settings(start="00:00", end="23:59", bar_minutes=1))
    config.compression = Compression.NONE

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    codec = pq.ParquetFile(paths[0]).metadata.row_group(0).column(0).compression
    assert codec == "UNCOMPRESSED"


def test_export_days_suffix_in_output_filename(temp_data_dir):
    # Bars on Monday 2024-01-15; session runs Mon/Wed/Fri only, name carries the days suffix.
    storage = _write_base(temp_data_dir, "@S", ["2024-01-15 14:30", "2024-01-15 15:00"])
    config = _config(
        temp_data_dir,
        _session_settings(start="08:00", end="10:00", days=("mon", "wed", "fri"), bar_minutes=60),
    )

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    assert paths == [temp_data_dir / "@S_index_1_60min_custom_0800-1000_MWF.parquet"]


def test_export_resamples_and_drops_bars_outside_session(temp_data_dir):
    # Chicago CST = UTC-6 on 2024-01-15 (Mon). Session 08:00-10:00 local = 14:00-16:00 UTC.
    # bar-END convention: stamp 08:00 falls outside bucket (08:00, 09:00].
    storage = _write_base(
        temp_data_dir,
        "@S",
        [
            "2024-01-15 13:30",  # 07:30 local, before the session
            "2024-01-15 14:30",  # 08:30 local -> bucket ending 09:00
            "2024-01-15 15:00",  # 09:00 local -> bucket ending 09:00
            "2024-01-15 15:30",  # 09:30 local -> bucket ending 10:00
            "2024-01-15 16:00",  # 10:00 local -> bucket ending 10:00
            "2024-01-15 16:30",  # 10:30 local, after the session
        ],
        closes=[1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
    )
    config = _config(temp_data_dir, _session_settings(start="08:00", end="10:00", bar_minutes=60))

    paths = _export(config, storage, ["@S"], {"@S": "America/Chicago"})

    out = pd.read_parquet(paths[0])
    # UTC naive bucket ends: 09:00 CST = 15:00 UTC, 10:00 CST = 16:00 UTC.
    assert list(out.index) == [datetime(2024, 1, 15, 15, 0), datetime(2024, 1, 15, 16, 0)]
    first, second = out.iloc[0], out.iloc[1]
    assert (first["open"], first["high"], first["low"], first["close"]) == (2.0, 3.0, 2.0, 3.0)
    assert first["volume"] == 20
    assert (second["open"], second["high"], second["low"], second["close"]) == (4.0, 5.0, 4.0, 5.0)


def test_export_empty_result_for_one_symbol_does_not_block_others(temp_data_dir, caplog):
    # @S has bars inside the session; @NQ's bars fall outside it -> warning, no file, still
    # returns the @S path.
    storage = _write_base(temp_data_dir, "@S", ["2024-01-15 14:30", "2024-01-15 15:00"])
    _write_base(temp_data_dir, "@NQ", ["2024-01-17 16:00", "2024-01-17 16:01"])
    config = _config(
        temp_data_dir,
        _session_settings(start="08:00", end="10:00", days=("mon",), bar_minutes=60),
    )

    with caplog.at_level(logging.WARNING):
        paths = _export(
            config, storage, ["@S", "@NQ"], {"@S": "America/Chicago", "@NQ": "America/Chicago"}
        )

    assert paths == [temp_data_dir / "@S_index_1_60min_custom_0800-1000_M.parquet"]
    assert not list(temp_data_dir.glob("@NQ_index_1_60min_*"))
    assert any(record.levelno == logging.WARNING for record in caplog.records)
