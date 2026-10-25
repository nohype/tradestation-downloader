"""Tests for the session resampler (Red phase, subtask 1.3).

Written before tradestation/session_resample.py exists (subtask 2.3). All bars are
synthetic exchange-local 1-minute bars with bar-END stamps (SESSIONS_PLAN 2.5, 3.1).

Occurrences are passed as (start, end, end_of_session) stand-ins instead of
tradestation.sessions.Occurrence. resample_occurrences reads only start and end, so the
stand-in keeps the resampler tests independent of 2.1/2.2; end_of_session is carried so
the flag-independence test (TestEndOfSessionFlag) can flip it. The test that needs the real
definitions (TestDaySemantics) imports tradestation.sessions inside the test body.
"""

from collections import namedtuple

import pandas as pd

Occurrence = namedtuple("Occurrence", ["start", "end", "end_of_session"], defaults=[False])

OUTPUT_COLUMNS = [
    "open", "high", "low", "close", "volume", "up_volume", "down_volume",
    "up_ticks", "down_ticks", "open_interest", "total_ticks",
]

SUNDAY = "2024-01-14"
MONDAY = "2024-01-15"

# Acceptance C: bucket ends of the Sun 19:00 -> Mon 13:20 occurrence at 50 minutes.
SUNDAY_OCCURRENCE_STAMPS = [
    "2024-01-14 19:50",
    "2024-01-14 20:40",
    "2024-01-14 21:30",
    "2024-01-14 22:20",
    "2024-01-14 23:10",
    "2024-01-15 00:00",
    "2024-01-15 00:50",
    "2024-01-15 01:40",
    "2024-01-15 02:30",
    "2024-01-15 03:20",
    "2024-01-15 04:10",
    "2024-01-15 05:00",
    "2024-01-15 05:50",
    "2024-01-15 06:40",
    "2024-01-15 07:30",
    "2024-01-15 08:20",
    "2024-01-15 09:10",
    "2024-01-15 10:00",
    "2024-01-15 10:50",
    "2024-01-15 11:40",
    "2024-01-15 12:30",
    "2024-01-15 13:20",
]


TEST_TZ = "America/Chicago"


def _resample(df_local, occurrences, bar_minutes):
    """Call resample_occurrences; imported here so this file collects before 2.3 exists."""
    from tradestation.session_resample import resample_occurrences

    df_utc = df_local.copy()
    if "datetime" in df_utc.columns:
        df_utc["datetime"] = (
            df_utc["datetime"].dt.tz_localize(TEST_TZ).dt.tz_convert("UTC").dt.tz_localize(None)
        )
    else:
        df_utc.index = df_utc.index.tz_localize(TEST_TZ).tz_convert("UTC").tz_localize(None)
    out = resample_occurrences(df_utc, occurrences, bar_minutes, TEST_TZ)
    out.index = out.index.tz_localize("UTC").tz_convert(TEST_TZ).tz_localize(None)
    out.index.name = "datetime"
    return out


def _minutes(start, end):
    """Bar-END stamps, one per minute, from start to end inclusive."""
    return pd.date_range(start, end, freq="min")


def _bars(stamps):
    """Synthetic 1-min bars (one row per stamp) with a 'datetime' column."""
    n = len(stamps)
    return pd.DataFrame({
        "datetime": pd.DatetimeIndex(stamps),
        "open": [100.0 + i for i in range(n)],
        "high": [101.0 + i for i in range(n)],
        "low": [99.0 + i for i in range(n)],
        "close": [100.5 + i for i in range(n)],
        "volume": [1] * n,
        "up_volume": [0] * n,
        "down_volume": [0] * n,
        "up_ticks": [1] * n,
        "down_ticks": [0] * n,
        "open_interest": [1000 + i for i in range(n)],
        "total_ticks": [1] * n,
    })


def _stamps(out):
    """Output index as 'YYYY-MM-DD HH:MM' strings."""
    return [t.strftime("%Y-%m-%d %H:%M") for t in out.index]


def _midnight_to_midnight_mon_fri():
    """24 Hour.cst as-is: Mon-Fri 00:00 to next-day 00:00, no Sunday (2.2)."""
    starts = pd.date_range(MONDAY, periods=5, freq="D")
    return [Occurrence(s, s + pd.Timedelta(days=1)) for s in starts]


def _custom_1900_1320_sun_fri():
    """Custom 19:00-13:20 with days omitted: Sun..Fri starts, 1100 minutes each."""
    starts = pd.date_range(SUNDAY, periods=6, freq="D") + pd.Timedelta(hours=19)
    return [Occurrence(s, s + pd.Timedelta(hours=18, minutes=20)) for s in starts]


class TestAcceptanceA:
    """A) 24-hour session (Mon-Fri 00:00-00:00), 50-minute bars."""

    def _bars_around_gap_and_midnight(self):
        return _bars(
            _minutes("2024-01-15 13:01", "2024-01-15 13:20")
            .append(_minutes("2024-01-15 19:01", "2024-01-15 19:10"))
            .append(_minutes("2024-01-15 23:01", "2024-01-16 00:50"))
        )

    def test_output_stamps_around_midnight_and_1320_to_1910_gap(self):
        """Bars end 13:20, then 19:10 (14:10..18:20 empty, dropped); 23:20, 00:00, 00:50."""
        out = _resample(
            self._bars_around_gap_and_midnight(), _midnight_to_midnight_mon_fri(), 50
        )
        assert _stamps(out) == [
            "2024-01-15 13:20",
            "2024-01-15 19:10",
            "2024-01-15 23:20",
            "2024-01-16 00:00",
            "2024-01-16 00:50",
        ]

    def test_1910_bar_covers_only_1900_1910_trading(self):
        """The 19:10 bar aggregates only the 19:01-19:10 trading bars (10 bars)."""
        out = _resample(
            self._bars_around_gap_and_midnight(), _midnight_to_midnight_mon_fri(), 50
        )
        assert out.loc[pd.Timestamp("2024-01-15 19:10"), "volume"] == 10

    def test_bucket_volumes_around_midnight(self):
        """Volumes per bucket: 13:20=20, 19:10=10, 23:20=20, 00:00 (Tue)=40, 00:50=50."""
        out = _resample(
            self._bars_around_gap_and_midnight(), _midnight_to_midnight_mon_fri(), 50
        )
        assert out["volume"].tolist() == [20, 10, 20, 40, 50]


class TestAcceptanceB:
    """B) 24-hour session (Mon-Fri 00:00-00:00), 60-minute bars."""

    def test_bar_ending_1400_is_followed_by_bar_ending_2000(self):
        """Bar ending 14:00 covers the 13:01-13:20 trading; next output is 20:00."""
        bars = _bars(
            _minutes("2024-01-15 13:01", "2024-01-15 13:20")
            .append(_minutes("2024-01-15 19:01", "2024-01-15 19:10"))
        )
        out = _resample(bars, _midnight_to_midnight_mon_fri(), 60)
        assert _stamps(out) == ["2024-01-15 14:00", "2024-01-15 20:00"]
        assert out["volume"].tolist() == [20, 10]


class TestAcceptanceC:
    """C) Custom session 19:00-13:20 (days omitted = Sun..Fri), 50-minute bars."""

    def test_first_occurrence_bars_end_on_grid_with_no_partial_bucket(self):
        """Sun 19:00 -> Mon 13:20: 22 full 50-min buckets, last stamped exactly 13:20."""
        bars = _bars(_minutes("2024-01-14 19:01", "2024-01-15 13:20"))
        out = _resample(bars, _custom_1900_1320_sun_fri(), 50)
        assert _stamps(out) == SUNDAY_OCCURRENCE_STAMPS
        assert out["volume"].tolist() == [50] * 22

    def test_each_occurrence_grid_restarts_at_1900(self):
        """Every Sun..Fri occurrence repeats the Sunday pattern shifted by its day offset."""
        bars = _bars(_minutes("2024-01-14 19:01", "2024-01-20 13:20"))
        out = _resample(bars, _custom_1900_1320_sun_fri(), 50)

        base = [pd.Timestamp(s) for s in SUNDAY_OCCURRENCE_STAMPS]
        expected = [t + pd.Timedelta(days=k) for k in range(6) for t in base]
        assert len(out) == 6 * 22
        assert list(out.index) == expected

    def test_friday_occurrence_runs_into_saturday_morning(self):
        """Fri 19:00 -> Sat 13:20 is one occurrence starting Friday; last stamp Sat 13:20."""
        friday = [Occurrence(pd.Timestamp("2024-01-19 19:00"), pd.Timestamp("2024-01-20 13:20"))]
        bars = _bars(_minutes("2024-01-19 19:01", "2024-01-20 13:20"))
        out = _resample(bars, friday, 50)
        assert out.index[0] == pd.Timestamp("2024-01-19 19:50")
        assert out.index[-1] == pd.Timestamp("2024-01-20 13:20")
        assert len(out) == 22

    def test_60_minute_bars_end_with_partial_bucket_stamped_1320(self):
        """60-min: grid restarts at 19:00 (20:00 .. 13:00), then partial bucket stamped 13:20."""
        bars = _bars(_minutes("2024-01-14 19:01", "2024-01-15 13:20"))
        out = _resample(bars, _custom_1900_1320_sun_fri()[:1], 60)
        start = pd.Timestamp("2024-01-14 19:00")
        expected = [start + pd.Timedelta(minutes=60 * k) for k in range(1, 19)]
        expected.append(pd.Timestamp("2024-01-15 13:20"))
        assert list(out.index) == expected
        assert out["volume"].tolist() == [60] * 18 + [20]


class TestBucketRules:
    """Bucket membership, empty buckets, clipping, and interval scoping (3.1)."""

    def test_bucket_bounds_are_left_open_right_closed(self):
        """Bucket (lo, hi]: stamp lo excluded, stamp hi included."""
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 10:00"))]
        bars = _bars(pd.DatetimeIndex([
            "2024-01-15 09:00",  # == S, outside the occurrence
            "2024-01-15 09:50",  # == hi of first bucket, included in it
            "2024-01-15 09:51",  # first stamp of second bucket
            "2024-01-15 10:00",  # == E, included in second bucket
            "2024-01-15 10:01",  # after E, outside
        ]))
        bars["volume"] = [1000, 10, 20, 30, 40]
        out = _resample(bars, occ, 50)
        assert _stamps(out) == ["2024-01-15 09:50", "2024-01-15 10:00"]
        assert out["volume"].tolist() == [10, 50]

    def test_interval_end_clips_last_bucket(self):
        """Occurrence 09:00-09:40 with N=50: a single bucket stamped 09:40, not 09:50."""
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 09:40"))]
        out = _resample(_bars(_minutes("2024-01-15 09:01", "2024-01-15 09:40")), occ, 50)
        assert _stamps(out) == ["2024-01-15 09:40"]
        assert out["volume"].tolist() == [40]

    def test_bars_outside_occurrences_are_ignored(self):
        """Bars before S and after E of the only occurrence do not contribute."""
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 09:40"))]
        bars = _bars(_minutes("2024-01-15 08:55", "2024-01-15 10:30"))
        out = _resample(bars, occ, 50)
        assert _stamps(out) == ["2024-01-15 09:40"]
        assert out["volume"].tolist() == [40]

    def test_zero_bar_buckets_are_dropped(self):
        """Only the bucket holding bars is emitted; the 23 empty buckets of the day are not."""
        occ = [Occurrence(pd.Timestamp("2024-01-15 00:00"), pd.Timestamp("2024-01-16 00:00"))]
        out = _resample(_bars(_minutes("2024-01-15 12:01", "2024-01-15 12:10")), occ, 50)
        # Grid from 00:00 at 50 min: 12:01-12:10 lies in (11:40, 12:30].
        assert _stamps(out) == ["2024-01-15 12:30"]
        assert out["volume"].tolist() == [10]

    def test_multiple_intervals_same_day_each_anchor_own_grid(self):
        """Split day 08:29-15:59 and 17:29-23:59: each interval has its own 50-min grid."""
        occ = [
            Occurrence(pd.Timestamp("2024-01-15 08:29"), pd.Timestamp("2024-01-15 15:59")),
            Occurrence(pd.Timestamp("2024-01-15 17:29"), pd.Timestamp("2024-01-15 23:59")),
        ]
        # Every minute 08:29-23:59. The 08:29 and 17:29 bars are the excluded interval starts.
        bars = _bars(_minutes("2024-01-15 08:29", "2024-01-15 23:59"))
        out = _resample(bars, occ, 50)
        assert _stamps(out) == [
            "2024-01-15 09:19",
            "2024-01-15 10:09",
            "2024-01-15 10:59",
            "2024-01-15 11:49",
            "2024-01-15 12:39",
            "2024-01-15 13:29",
            "2024-01-15 14:19",
            "2024-01-15 15:09",
            "2024-01-15 15:59",
            "2024-01-15 18:19",
            "2024-01-15 19:09",
            "2024-01-15 19:59",
            "2024-01-15 20:49",
            "2024-01-15 21:39",
            "2024-01-15 22:29",
            "2024-01-15 23:19",
            "2024-01-15 23:59",
        ]
        # 08:29 and 17:29 bars are excluded, so the first bucket of each interval has 50 bars.
        assert out["volume"].tolist() == [50] * 9 + [50] * 7 + [40]

    def test_datetime_index_input_matches_datetime_column_input(self):
        """df_local may carry stamps in a 'datetime' column or as a DatetimeIndex."""
        bars = _bars(_minutes("2024-01-14 19:01", "2024-01-15 13:20"))
        by_column = _resample(bars, _custom_1900_1320_sun_fri()[:1], 50)
        by_index = _resample(
            bars.set_index("datetime"), _custom_1900_1320_sun_fri()[:1], 50
        )
        pd.testing.assert_frame_equal(by_column, by_index)


class TestOutputShape:
    """Output index and columns (3.2)."""

    def test_index_is_named_datetime_and_columns_are_output_columns(self):
        bars = _bars(_minutes("2024-01-15 09:01", "2024-01-15 09:50"))
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 10:00"))]
        out = _resample(bars, occ, 50)
        assert isinstance(out.index, pd.DatetimeIndex)
        assert out.index.name == "datetime"
        assert list(out.columns) == OUTPUT_COLUMNS

    def test_empty_input_returns_empty_frame_with_output_columns(self):
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 10:00"))]
        out = _resample(_bars(pd.DatetimeIndex([])), occ, 50)
        assert len(out) == 0
        assert list(out.columns) == OUTPUT_COLUMNS


class TestOhlcvAggregation:
    """OHLCV rules (3.1, Q3): open first, high max, low min, close last, sums, OI last."""

    def test_ohlc_sums_and_last_open_interest(self):
        occ = [Occurrence(pd.Timestamp("2024-01-15 09:00"), pd.Timestamp("2024-01-15 09:50"))]
        stamps = _minutes("2024-01-15 09:01", "2024-01-15 09:50")
        n = len(stamps)  # 50 bars, bucket (09:00, 09:50]
        bars = pd.DataFrame({
            "datetime": stamps,
            "open": [100.0 + i for i in range(n)],
            "high": [101.0 + i for i in range(n)],
            "low": [99.0 + i for i in range(n)],
            "close": [100.5 + i for i in range(n)],
            "volume": [i + 1 for i in range(n)],          # sum 1..50 = 1275
            "up_volume": [2] * n,                          # sum 100
            "down_volume": [3] * n,                        # sum 150
            "up_ticks": [4] * n,                           # sum 200
            "down_ticks": [5] * n,                         # sum 250
            "open_interest": [1000 + i for i in range(n)], # last = 1049, NOT summed
            "total_ticks": [9] * n,                        # sum 450
        })
        bars.loc[19, "high"] = 150.0   # 09:20 spike: bucket high = 150
        bars.loc[32, "low"] = 10.0     # 09:33 crash: bucket low = 10

        out = _resample(bars, occ, 50)
        assert len(out) == 1
        row = out.iloc[0]
        assert row["open"] == 100.0          # first bar's open
        assert row["high"] == 150.0          # max
        assert row["low"] == 10.0            # min
        assert row["close"] == 100.5 + (n - 1)  # last bar's close
        assert row["volume"] == 1275
        assert row["up_volume"] == 100
        assert row["down_volume"] == 150
        assert row["up_ticks"] == 200
        assert row["down_ticks"] == 250
        assert row["total_ticks"] == 450
        assert row["open_interest"] == 1000 + (n - 1)


class TestEndOfSessionFlag:
    """end_of_session is stored on SessionInterval but not applied by the resampler (3.2)."""

    def test_output_identical_with_end_of_session_flipped(self):
        bars = _bars(_minutes("2024-01-15 08:30", "2024-01-15 23:59"))
        starts_ends = [
            (pd.Timestamp("2024-01-15 08:29"), pd.Timestamp("2024-01-15 15:59")),
            (pd.Timestamp("2024-01-15 17:29"), pd.Timestamp("2024-01-15 23:59")),
        ]
        flagged = [Occurrence(s, e, True) for s, e in starts_ends]
        unflagged = [Occurrence(s, e, False) for s, e in starts_ends]
        out_flagged = _resample(bars, flagged, 50)
        assert len(out_flagged) > 0  # guard against a vacuous equality
        pd.testing.assert_frame_equal(out_flagged, _resample(bars, unflagged, 50))


class TestDaySemantics:
    """Days omitted in a custom session is the same as explicit sun..fri (3.1, 3.3)."""

    def test_days_omitted_produces_same_bars_as_explicit_sun_to_fri(self):
        from tradestation.sessions import build_custom_session, expand_occurrences

        omitted = build_custom_session("19:00", "13:20")
        explicit = build_custom_session("19:00", "13:20", ["sun", "mon", "tue", "wed", "thu", "fri"])
        range_start, range_end = pd.Timestamp(SUNDAY), pd.Timestamp("2024-01-21")
        occ_omitted = expand_occurrences(omitted, range_start, range_end)
        occ_explicit = expand_occurrences(explicit, range_start, range_end)
        bars = _bars(_minutes("2024-01-14 19:01", "2024-01-20 13:20"))
        out = _resample(bars, occ_omitted, 50)
        assert len(out) > 0  # guard against a vacuous equality
        pd.testing.assert_frame_equal(out, _resample(bars, occ_explicit, 50))
