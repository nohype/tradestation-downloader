"""Synthetic DST acceptance tests for UTC session output (SESSIONS_UTC_PLAN 1.3, 3.8, 4).

Written before the UTC edge helpers exist (subtasks 2.1/2.2). All implementation names
(boundary_utc, repeat_instant_utc, occurrence_edges_utc, resample_occurrences,
export_sessions) are imported lazily inside helpers/tests so this file collects before
the implementation lands; every test must fail red until then.

All bars are synthetic UTC-naive 1-minute bars with bar-END stamps (the base-data
convention). Occurrences are naive exchange-local (start, end) stand-ins; the helpers
read only .start and .end. US transitions (plan 2.3): fall 2024-11-03 07:00 UTC
(02:00 CDT -> 01:00 CST), spring 2024-03-10 08:00 UTC (02:00 CST -> 03:00 CDT).
"""

from collections import namedtuple
from pathlib import Path

import pandas as pd
import pytest

Occurrence = namedtuple("Occurrence", ["start", "end"])

TEST_TZ = "America/Chicago"

FALL_DAY = "2024-11-03"   # Sunday, CST/CDT fall-back
SPRING_DAY = "2024-03-10"  # Sunday, spring-forward
FALL_TRANSITION_UTC = pd.Timestamp("2024-11-03 07:00")


def _edges(occ, bar_minutes):
    """occurrence_edges_utc on a naive local occurrence; lazy import keeps collection alive."""
    from tradestation.session_resample import occurrence_edges_utc

    return occurrence_edges_utc(occ, TEST_TZ, bar_minutes)


def _resample(df_utc, occurrences, bar_minutes):
    """resample_occurrences on UTC-naive bars; output index stays UTC naive."""
    from tradestation.session_resample import resample_occurrences

    return resample_occurrences(df_utc, occurrences, bar_minutes, TEST_TZ)


def _minutes(start, end):
    """Bar-END stamps, one per minute, from start to end inclusive."""
    return pd.date_range(start, end, freq="min")


def _bars(stamps):
    """Synthetic 1-min bars in UTC with a DatetimeIndex of bar-END stamps."""
    n = len(stamps)
    return pd.DataFrame(
        {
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
        },
        index=pd.DatetimeIndex(stamps, name="datetime"),
    )


def _stamps(out):
    """Output index as 'YYYY-MM-DD HH:MM' strings."""
    return [t.strftime("%Y-%m-%d %H:%M") for t in out.index]


def _wall_clocks(index):
    """Render a UTC-naive index in exchange-local wall clock."""
    return index.tz_localize("UTC").tz_convert(TEST_TZ).tz_localize(None)


class _FakeStorage:
    """Stand-in for a StorageBackend: serves one symbol's base data, rejects base writes."""

    def __init__(self, data_dir, frame):
        self.data_dir = Path(data_dir)
        self.datetime_index = True
        self._frame = frame

    def load(self, symbol):
        return self._frame.copy() if symbol == "@S" else None

    def save(self, _symbol, _df):
        raise AssertionError("session export must not write base 1-minute data")


def _config(data_dir, **session_kwargs):
    from tradestation.models import DownloadConfig, SessionSettings

    config = DownloadConfig(
        client_id="client_id",
        client_secret="client_secret",
        refresh_token="refresh_token",
        data_dir=str(data_dir),
    )
    config.session = SessionSettings(**session_kwargs)
    return config


def _export(config, storage):
    from tradestation.session_resample import export_sessions

    return export_sessions(config, storage, ["@S"], {"@S": TEST_TZ})


# ---------------------------------------------------------------------------
# (e) boundary_utc: raise on ambiguous/nonexistent, accept unambiguous
# ---------------------------------------------------------------------------


class TestBoundaryUtc:
    """boundary_utc wraps tz_localize errors as SessionError (3.4)."""

    def test_ambiguous_start_raises_and_names_moment_and_tz(self):
        from tradestation.session_resample import boundary_utc
        from tradestation.sessions import SessionError

        with pytest.raises(SessionError) as excinfo:
            boundary_utc(pd.Timestamp("2024-11-03 01:30"), TEST_TZ, "start")
        message = str(excinfo.value)
        assert "start" in message
        assert "2024-11-03 01:30" in message
        assert TEST_TZ in message
        assert "ambiguous or nonexistent" in message

    def test_nonexistent_end_raises_and_names_moment(self):
        from tradestation.session_resample import boundary_utc
        from tradestation.sessions import SessionError

        with pytest.raises(SessionError) as excinfo:
            boundary_utc(pd.Timestamp("2024-03-10 02:30"), TEST_TZ, "end")
        message = str(excinfo.value)
        assert "end" in message
        assert "2024-03-10 02:30" in message
        assert TEST_TZ in message

    def test_unambiguous_fall_boundary_accepted(self):
        """02:00 on fall-back day is unambiguous CST -> 08:00 UTC."""
        from tradestation.session_resample import boundary_utc

        stamp = boundary_utc(pd.Timestamp("2024-11-03 02:00"), TEST_TZ, "start")
        assert stamp == pd.Timestamp("2024-11-03 08:00")
        assert stamp.tz is None

    def test_unambiguous_spring_boundary_accepted(self):
        """03:00 on spring-forward day exists as CDT (UTC-5) -> 08:00 UTC."""
        from tradestation.session_resample import boundary_utc

        stamp = boundary_utc(pd.Timestamp("2024-03-10 03:00"), TEST_TZ, "end")
        assert stamp == pd.Timestamp("2024-03-10 08:00")
        assert stamp.tz is None


# ---------------------------------------------------------------------------
# repeat_instant_utc (3.3 step 4, R-b)
# ---------------------------------------------------------------------------


class TestRepeatInstantUtc:
    """First whole-minute instant where the UTC offset decreases; else None."""

    def test_fall_back_window_returns_transition_instant(self):
        from tradestation.session_resample import repeat_instant_utc

        instant = repeat_instant_utc(
            TEST_TZ, pd.Timestamp("2024-11-03 05:00"), pd.Timestamp("2024-11-03 09:00")
        )
        assert instant == pd.Timestamp("2024-11-03 07:00")

    def test_spring_forward_window_returns_none(self):
        from tradestation.session_resample import repeat_instant_utc

        assert (
            repeat_instant_utc(
                TEST_TZ, pd.Timestamp("2024-03-10 06:00"), pd.Timestamp("2024-03-10 10:00")
            )
            is None
        )

    def test_overnight_sunday_session_window_returns_none(self):
        """19:00-13:20 DST-Sunday occurrence spans no transition (2.5)."""
        from tradestation.session_resample import repeat_instant_utc

        assert (
            repeat_instant_utc(
                TEST_TZ, pd.Timestamp("2024-11-04 01:00"), pd.Timestamp("2024-11-04 19:20")
            )
            is None
        )


# ---------------------------------------------------------------------------
# occurrence_edges_utc: exact edge lists (3.8)
# ---------------------------------------------------------------------------


class TestOccurrenceEdgesUtc:
    def test_fall_back_60min_edges_split_repeated_hour(self):
        """3.8(a): repeated-hour wall grid point maps to both folds; T=07:00 is an edge."""
        occ = Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 03:00"))
        edges = _edges(occ, 60)
        assert _stamps(pd.DataFrame(index=edges)) == [
            "2024-11-03 05:00",
            "2024-11-03 06:00",
            "2024-11-03 07:00",
            "2024-11-03 08:00",
            "2024-11-03 09:00",
        ]

    def test_fall_back_50min_edges(self):
        """3.8(a2): wall grid 00:00, 00:50, 01:40, 02:30, 03:00 plus T."""
        occ = Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 03:00"))
        edges = _edges(occ, 50)
        assert _stamps(pd.DataFrame(index=edges)) == [
            "2024-11-03 05:00",
            "2024-11-03 05:50",
            "2024-11-03 06:40",
            "2024-11-03 07:00",  # T: the fall-back transition instant (R-b)
            "2024-11-03 07:40",
            "2024-11-03 08:30",
            "2024-11-03 09:00",
        ]

    def test_spring_forward_60min_edges_skip_02xx_and_no_split(self):
        """3.8(b): the skipped-hour grid point maps to no instant; no split edge."""
        occ = Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 05:00"))
        edges = _edges(occ, 60)
        assert _stamps(pd.DataFrame(index=edges)) == [
            "2024-03-10 06:00",
            "2024-03-10 07:00",
            "2024-03-10 08:00",
            "2024-03-10 09:00",
            "2024-03-10 10:00",
        ]

    def test_spring_forward_50min_edges(self):
        """3.8(b2): (07:40, 08:20] is one 40-physical-minute bucket over the skipped hour."""
        occ = Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 05:00"))
        edges = _edges(occ, 50)
        assert _stamps(pd.DataFrame(index=edges)) == [
            "2024-03-10 06:00",
            "2024-03-10 06:50",
            "2024-03-10 07:40",
            "2024-03-10 08:20",
            "2024-03-10 09:10",
            "2024-03-10 10:00",
        ]

    def test_overnight_1900_1320_spring_sunday_no_split(self):
        """3.8(c) spring: Sun 19:00 CDT -> Mon 13:20 CDT is 00:00-18:20 UTC, 22 buckets."""
        occ = Occurrence(pd.Timestamp("2024-03-10 19:00"), pd.Timestamp("2024-03-11 13:20"))
        edges = _edges(occ, 50)
        assert len(edges) == 23  # S plus 22 bucket ends
        assert edges[0] == pd.Timestamp("2024-03-11 00:00")
        assert edges[-1] == pd.Timestamp("2024-03-11 18:20")
        assert list(edges.to_series().diff().dropna().unique()) == [pd.Timedelta(minutes=50)]

    def test_overnight_1900_1320_fall_sunday_no_split(self):
        """3.8(c) fall: Sun 19:00 CST -> Mon 13:20 CST is 01:00-19:20 UTC, 22 buckets."""
        occ = Occurrence(pd.Timestamp("2024-11-03 19:00"), pd.Timestamp("2024-11-04 13:20"))
        edges = _edges(occ, 50)
        assert len(edges) == 23
        assert edges[0] == pd.Timestamp("2024-11-04 01:00")
        assert edges[-1] == pd.Timestamp("2024-11-04 19:20")
        assert list(edges.to_series().diff().dropna().unique()) == [pd.Timedelta(minutes=50)]

    def test_overnight_0000_1320_sunday_split_at_fallback(self):
        """3.8(c-split): Sunday 00:00-13:20 spans the fall-back; T=07:00 splits the hour."""
        occ = Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 13:20"))
        edges = _edges(occ, 60)
        expected = [f"2024-11-03 {h:02d}:00" for h in range(5, 20)] + ["2024-11-03 19:20"]
        assert _stamps(pd.DataFrame(index=edges)) == expected


# ---------------------------------------------------------------------------
# resample_occurrences on UTC bars (4 a-c)
# ---------------------------------------------------------------------------


class TestResampleDst:
    def test_fall_back_passes_do_not_merge_60min(self):
        """4(a)/3.8(a): bars from both 01:xx passes land in distinct buckets."""
        occ = [Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 03:00"))]
        bars = _bars(_minutes("2024-11-03 05:01", "2024-11-03 09:00"))
        out = _resample(bars, occ, 60)
        assert _stamps(out) == [
            "2024-11-03 06:00",
            "2024-11-03 07:00",  # (06,07] holds first pass 01:00-02:00 CDT
            "2024-11-03 08:00",  # (07,08] holds second pass 01:00-02:00 CST
            "2024-11-03 09:00",
        ]
        assert out["volume"].tolist() == [60, 60, 60, 60]

    def test_fall_back_no_bucket_crosses_transition(self):
        """4(a) invariant: every bucket (lo, hi] is entirely <=07:00 or entirely >07:00."""
        occ = Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 03:00"))
        edges = _edges(occ, 60)
        assert FALL_TRANSITION_UTC in set(edges)
        for lo, hi in zip(edges[:-1], edges[1:], strict=True):
            assert hi <= FALL_TRANSITION_UTC or lo >= FALL_TRANSITION_UTC

    def test_fall_back_50min_four_scattered_bars_get_four_stamps(self):
        """4(a)/3.8(a2): 06:30, 06:50, 07:10, 07:50 UTC -> four distinct bucket ends."""
        occ = [Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 03:00"))]
        bars = _bars(pd.DatetimeIndex(
            ["2024-11-03 06:30", "2024-11-03 06:50",
             "2024-11-03 07:10", "2024-11-03 07:50"]
        ))
        out = _resample(bars, occ, 50)
        assert _stamps(out) == [
            "2024-11-03 06:40",
            "2024-11-03 07:00",
            "2024-11-03 07:40",
            "2024-11-03 08:30",
        ]
        assert out["volume"].tolist() == [1, 1, 1, 1]

    def test_spring_forward_0730_bar_maps_to_0800(self):
        """4(b)/3.8(b): a bar inside the skipped hour maps to the merged bucket end 08:00."""
        occ = [Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 05:00"))]
        bars = _bars(pd.DatetimeIndex(["2024-03-10 07:30"]))
        out = _resample(bars, occ, 60)
        assert _stamps(out) == ["2024-03-10 08:00"]

    def test_spring_forward_full_day_stamps_have_no_wall_02xx(self):
        """4(b): output stamps 07,08,09,10 UTC; none renders as wall 02:00-02:59."""
        occ = [Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 05:00"))]
        bars = _bars(_minutes("2024-03-10 06:01", "2024-03-10 10:00"))
        out = _resample(bars, occ, 60)
        assert _stamps(out) == [
            "2024-03-10 07:00",
            "2024-03-10 08:00",
            "2024-03-10 09:00",
            "2024-03-10 10:00",
        ]
        wall = _wall_clocks(out.index)
        assert not (wall.hour == 2).any()
        assert out["volume"].tolist() == [60, 60, 60, 60]

    def test_spring_forward_50min_merged_bucket_is_40_minutes(self):
        """3.8(b2): the bucket spanning the skipped hour holds 40 physical minutes."""
        occ = [Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 05:00"))]
        bars = _bars(_minutes("2024-03-10 06:01", "2024-03-10 10:00"))
        out = _resample(bars, occ, 50)
        assert _stamps(out) == [
            "2024-03-10 06:50",
            "2024-03-10 07:40",
            "2024-03-10 08:20",
            "2024-03-10 09:10",
            "2024-03-10 10:00",
        ]
        assert out["volume"].tolist() == [50, 50, 40, 50, 50]

    def test_overnight_1900_1320_across_fall_sunday_22_buckets(self):
        """4(c): the DST-Sunday 19:00-13:20 occurrence resamples like any other day."""
        occ = [Occurrence(pd.Timestamp("2024-11-03 19:00"), pd.Timestamp("2024-11-04 13:20"))]
        bars = _bars(_minutes("2024-11-04 01:01", "2024-11-04 19:20"))
        out = _resample(bars, occ, 50)
        assert len(out) == 22
        assert out.index[-1] == pd.Timestamp("2024-11-04 19:20")
        assert out["volume"].tolist() == [50] * 22
        assert not (out.index == FALL_TRANSITION_UTC).any()  # no split edge

    def test_overnight_0000_1320_sunday_splits_at_fallback(self):
        """4(c-split): 00:00-13:20 Sunday session emits 15 stamps incl. the split 07:00."""
        occ = [Occurrence(pd.Timestamp("2024-11-03 00:00"), pd.Timestamp("2024-11-03 13:20"))]
        bars = _bars(_minutes("2024-11-03 05:01", "2024-11-03 19:20"))
        out = _resample(bars, occ, 60)
        expected = [f"2024-11-03 {h:02d}:00" for h in range(6, 20)] + ["2024-11-03 19:20"]
        assert _stamps(out) == expected
        assert out["volume"].tolist() == [60] * 14 + [20]

    def test_boundary_error_fires_even_when_occurrence_has_no_bars(self):
        """4(e): occurrence_edges_utc runs for every occurrence before the bar window."""
        from tradestation.sessions import SessionError

        occ = [Occurrence(pd.Timestamp("2024-11-03 01:30"), pd.Timestamp("2024-11-03 03:00"))]
        bars = _bars(pd.DatetimeIndex(["2024-11-02 12:00", "2024-11-04 12:00"]))
        with pytest.raises(SessionError, match="01:30"):
            _resample(bars, occ, 50)

    def test_nonexistent_end_raises_even_with_no_bars(self):
        """4(e): end 02:30 on the spring-forward Sunday raises, naming the boundary."""
        from tradestation.sessions import SessionError

        occ = [Occurrence(pd.Timestamp("2024-03-10 00:00"), pd.Timestamp("2024-03-10 02:30"))]
        bars = _bars(pd.DatetimeIndex(["2024-03-09 12:00", "2024-03-11 12:00"]))
        with pytest.raises(SessionError, match="02:30"):
            _resample(bars, occ, 50)


# ---------------------------------------------------------------------------
# export_sessions level (4 d, e)
# ---------------------------------------------------------------------------


class TestExportDst:
    def _utc_series(self, start, end):
        return _bars(_minutes(start, end))

    # First UTC bar 2024-03-08 00:01 = Thu 18:01 CST, inside the Thu occurrence:
    # bucket end 18:20/19:00 CST -> 00:20/01:00 UTC.
    @pytest.mark.parametrize(
        ("bar_minutes", "first_stamp"), [(50, "2024-03-08 00:20"), (60, "2024-03-08 01:00")]
    )
    def test_export_index_unique_and_monotonic_across_spring(
        self, temp_data_dir, bar_minutes, first_stamp
    ):
        """4(d): UTC output stays unique and increasing over the spring-forward Sunday."""
        frame = self._utc_series("2024-03-08 00:01", "2024-03-12 23:59")
        assert frame.index.is_unique  # UTC input has no duplicate stamps
        storage = _FakeStorage(temp_data_dir, frame)
        config = _config(temp_data_dir, start="00:00", end="23:59", bar_minutes=bar_minutes)

        paths = _export(config, storage)

        assert len(paths) == 1
        out = pd.read_parquet(paths[0])
        assert out.index.tz is None
        assert out.index[0] == pd.Timestamp(first_stamp)  # UTC, not local wall clock
        assert out.index.is_unique
        assert out.index.is_monotonic_increasing

    # First UTC bar 2024-11-01 00:01 = Thu Oct 31 19:01 CDT, inside the Thu occurrence:
    # bucket end 19:10/20:00 CDT -> 00:10/01:00 UTC.
    @pytest.mark.parametrize(
        ("bar_minutes", "first_stamp"), [(50, "2024-11-01 00:10"), (60, "2024-11-01 01:00")]
    )
    def test_export_index_unique_and_monotonic_across_fall(
        self, temp_data_dir, bar_minutes, first_stamp
    ):
        """4(d): UTC output stays unique and increasing over the fall-back Sunday."""
        frame = self._utc_series("2024-11-01 00:01", "2024-11-05 23:59")
        assert frame.index.is_unique
        storage = _FakeStorage(temp_data_dir, frame)
        config = _config(temp_data_dir, start="00:00", end="23:59", bar_minutes=bar_minutes)

        paths = _export(config, storage)

        assert len(paths) == 1
        out = pd.read_parquet(paths[0])
        assert out.index.tz is None
        assert out.index[0] == pd.Timestamp(first_stamp)
        assert out.index.is_unique
        assert out.index.is_monotonic_increasing

    def test_export_ambiguous_start_error_names_symbol_and_boundary(self, temp_data_dir):
        """4(e): SessionError is re-raised with the symbol prefix (3.4, D3)."""
        from tradestation.sessions import SessionError

        # Bars on Nov 2 and Nov 4 only: the failing Nov 3 occurrence has no bars.
        frame = _bars(pd.DatetimeIndex(["2024-11-02 12:00", "2024-11-04 12:00"]))
        storage = _FakeStorage(temp_data_dir, frame)
        config = _config(
            temp_data_dir, start="01:30", end="03:00", days=("sun",), bar_minutes=50
        )

        with pytest.raises(SessionError) as excinfo:
            _export(config, storage)
        message = str(excinfo.value)
        assert message.startswith("@S:")
        assert "2024-11-03 01:30" in message
        assert not list(temp_data_dir.glob("*_50min_*"))

    def test_export_nonexistent_end_error_names_symbol_and_boundary(self, temp_data_dir):
        """4(e): a session end inside the skipped hour fails the whole symbol export."""
        from tradestation.sessions import SessionError

        frame = _bars(pd.DatetimeIndex(["2024-03-09 12:00", "2024-03-11 12:00"]))
        storage = _FakeStorage(temp_data_dir, frame)
        config = _config(
            temp_data_dir, start="00:00", end="02:30", days=("sun",), bar_minutes=50
        )

        with pytest.raises(SessionError) as excinfo:
            _export(config, storage)
        message = str(excinfo.value)
        assert message.startswith("@S:")
        assert "2024-03-10 02:30" in message
        assert not list(temp_data_dir.glob("*_50min_*"))
