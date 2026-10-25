"""Red tests for the .cst parser and the custom session builder (plan sections 2.2, 2.3, 3.2, 3.3; subtask 1.2).

These tests describe behavior that does not exist yet (subtasks 2.1 and 2.2):
- tradestation/sessions.py: parse_cst, parse_cst_bytes, build_custom_session,
  expand_occurrences, SessionError, SessionInterval, SessionDefinition, Occurrence

Expected values were decoded from tests/fixtures/sessions/*.cst (byte-identical
copies of docs/example_data/Sessions/). Minute values are relative to Sunday 00:00:
start_of_week = day_index * 1440 + minute_of_day, with Sun=0, Mon=1, ..., Sat=6.

Imports are inside each test so every test fails on its own assertion or ImportError,
not the whole module at collection (same approach as test_session_config_cli.py).
"""

import struct
from datetime import datetime, timedelta
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sessions"
FIXTURE_FILES = sorted(FIXTURE_DIR.glob("*.cst"))

MIN_PER_DAY = 1440
MIN_PER_WEEK = 10080

# 2024-01-07 is a Sunday; the 2024-01-07..2024-01-14 window covers one Sunday-anchored week.
SUNDAY = datetime(2024, 1, 7)
NEXT_SUNDAY = datetime(2024, 1, 14)


def _load(name: str):
    from tradestation.sessions import parse_cst

    return parse_cst(FIXTURE_DIR / name)


def _tuples(definition):
    """Interval model in file order: (start_of_week, duration_minutes, end_of_session)."""
    return [(i.start_of_week, i.duration_minutes, i.end_of_session) for i in definition.intervals]


def _sorted_tuples(definition):
    return sorted(_tuples(definition))


def _expand(session, range_start: datetime, range_end: datetime):
    from tradestation.sessions import expand_occurrences

    return expand_occurrences(session, range_start, range_end)


def _window(occurrences, window_start: datetime, window_end: datetime):
    """(start, end) pairs whose start falls in [window_start, window_end), sorted by start."""
    return sorted(
        (o.start, o.end) for o in occurrences if window_start <= o.start < window_end
    )


def _format_a_record_count_offset(data: bytes) -> int:
    """Byte offset of the i32 record count in a Format A file (plan 2.2)."""
    assert data[:3] == b"\xff\xfe\xff"
    p = 4 + 2 * data[3]  # magic block: FF FE FF, u8 n, n UTF-16LE chars
    assert data[p : p + 3] == b"\xff\xfe\xff"
    return p + 4 + 2 * data[p + 3]  # template block: FF FE FF, u8 n, n UTF-16LE chars


def _format_b_record_count_offset(data: bytes) -> int:
    """Byte offset of the i32 record count in a Format B file (plan 2.2)."""
    assert data[:9] == b"\x08CSTMP001"
    return 10 + data[9]  # magic block (9 bytes), then u8 n + n ASCII template chars


# ---------------------------------------------------------------------------
# Every fixture parses (both formats)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", FIXTURE_FILES, ids=lambda p: p.name)
def test_every_fixture_parses_to_a_file_session(path):
    from tradestation.sessions import SessionDefinition, parse_cst

    definition = parse_cst(path)

    assert isinstance(definition, SessionDefinition)
    assert definition.source == "file"
    assert definition.intervals
    for interval in definition.intervals:
        assert 0 <= interval.start_of_week < MIN_PER_WEEK
        assert 1 <= interval.duration_minutes <= MIN_PER_WEEK
        assert isinstance(interval.end_of_session, bool)


def test_parse_cst_bytes_matches_parse_cst_for_both_formats():
    from tradestation.sessions import parse_cst_bytes

    for name in ("0829-2359-SPLIT.cst", "US Stock with Pre-market.cst"):
        path = FIXTURE_DIR / name
        from_bytes = parse_cst_bytes(path.read_bytes(), name)

        assert _tuples(from_bytes) == _tuples(_load(name))


# ---------------------------------------------------------------------------
# Format A ("SessionExtVer001") decoding, verified values (plan 2.2, 2.3)
# ---------------------------------------------------------------------------


def test_1800_1700_is_sun_to_thu_18_00_for_1380_minutes_overnight():
    # Sun 18:00 + 1380 min = Mon 17:00. Flag 1 on each interval.
    assert _tuples(_load("1800-1700.cst")) == [
        (1080, 1380, True),  # Sun 18:00
        (2520, 1380, True),  # Mon 18:00
        (3960, 1380, True),  # Tue 18:00
        (5400, 1380, True),  # Wed 18:00
        (6840, 1380, True),  # Thu 18:00
    ]


def test_0000_2300_is_mon_to_fri_00_00_for_1380_minutes_no_sunday():
    assert _tuples(_load("0000-2300.cst")) == [
        (day * MIN_PER_DAY, 1380, True) for day in range(1, 6)
    ]


def test_0829_2359_single_interval_is_mon_to_fri_0829_to_2359():
    # 08:29 + 930 min = 23:59.
    assert _tuples(_load("0829-2359.cst")) == [
        (day * MIN_PER_DAY + 509, 930, True) for day in range(1, 6)
    ]


def test_split_file_has_0829_1559_flag0_and_1729_2359_flag1_each_weekday():
    expected = []
    for day in range(1, 6):  # Mon..Fri
        expected.append((day * MIN_PER_DAY + 509, 450, False))  # 08:29 -> 15:59, flag 0
        expected.append((day * MIN_PER_DAY + 1049, 390, True))  # 17:29 -> 23:59, flag 1
    assert _tuples(_load("0829-2359-SPLIT.cst")) == expected


def test_split_file_labels_come_from_records_in_file_order():
    split = _load("0829-2359-SPLIT.cst")

    assert [i.label for i in split.intervals[:2]] == ["0829-1559", "1729-2359"]


def test_0040_1600_is_used_as_encoded_04_00_to_16_00_not_00_40():
    # File name says 0040, the template encodes 04:00 + 720 min = 16:00. Used as-is (plan 2.3).
    assert _tuples(_load("0040-1600.cst")) == [
        (day * MIN_PER_DAY + 240, 720, True) for day in range(1, 6)
    ]


def test_0700_1557_monday_has_0700_1500_flag0_and_1501_1600_flag1():
    # Monday 07:00 + 480 = 15:00 (flag 0); Monday 15:01 + 59 = 16:00 (flag 1).
    # Tuesday..Friday 07:00 + 537 = 15:57.
    expected = [
        (1 * MIN_PER_DAY + 420, 480, False),
        (1 * MIN_PER_DAY + 901, 59, True),
    ]
    expected += [(day * MIN_PER_DAY + 420, 537, True) for day in range(2, 6)]

    assert _tuples(_load("0700-1557.cst")) == expected


def test_0700_1557_second_monday_interval_has_empty_label():
    monday = _load("0700-1557.cst")

    assert [i.label for i in monday.intervals[:2]] == ["0700-1557", ""]


def test_1700_1558_is_sun_to_thu_17_00_for_1378_minutes():
    assert _tuples(_load("1700-1558.cst")) == [
        (1020, 1378, True),
        (2460, 1378, True),
        (3900, 1378, True),
        (5340, 1378, True),
        (6780, 1378, True),
    ]


def test_247_is_seven_intervals_including_saturday_start_kept_as_encoded():
    # Template: Sat 00:00 + 1439 (flag 0), Sun 00:00 + 1440 (flag 1), Mon..Fri 00:00 + 1440.
    expected = [(8640, 1439, False), (0, 1440, True)]
    expected += [(day * MIN_PER_DAY, 1440, True) for day in range(1, 6)]

    definition = _load("247.cst")

    assert _tuples(definition) == expected
    assert definition.intervals[0].start_day == "sat"


def test_247_leaves_one_minute_gap_between_sat_2359_and_sun_0000():
    intervals = _load("247.cst").intervals
    sat_end = intervals[0].start_of_week + intervals[0].duration_minutes  # 10079 = Sat 23:59

    assert sat_end == MIN_PER_WEEK - 1
    assert intervals[1].start_of_week == 0  # Sun 00:00 wraps to week start


def test_247_record_dow_and_flag_disagreements_do_not_reject_and_template_wins():
    # Record 1 says startDOW=0 (Sun) while its template interval starts Saturday; record 7
    # says flag 0 while its template interval has flag 1 (plan R3). The file must load, and
    # the template values must be used.
    definition = _load("247.cst")

    assert definition.intervals[0].start_day == "sat"
    assert definition.intervals[-1].end_of_session is True


# ---------------------------------------------------------------------------
# Format B ("CSTMP001") decoding, verified values (plan 2.2)
# ---------------------------------------------------------------------------


def test_24_hour_format_b_is_mon_to_fri_midnight_to_midnight_with_no_sunday():
    definition = _load("24 Hour.cst")

    assert _tuples(definition) == [(day * MIN_PER_DAY, 1440, True) for day in range(1, 6)]
    assert {i.start_day for i in definition.intervals} == {"mon", "tue", "wed", "thu", "fri"}


def test_us_stock_pre_market_format_b_pre_flag0_primary_flag1():
    expected = []
    for day in range(1, 6):
        expected.append((day * MIN_PER_DAY + 480, 90, False))  # Pre-market 08:00-09:30, flag 0
        expected.append((day * MIN_PER_DAY + 570, 390, True))  # Primary 09:30-16:00, flag 1

    assert _tuples(_load("US Stock with Pre-market.cst")) == expected


def test_us_stock_post_market_format_b_primary_flag0_post_flag1():
    expected = []
    for day in range(1, 6):
        expected.append((day * MIN_PER_DAY + 570, 390, False))  # Primary 09:30-16:00, flag 0
        expected.append((day * MIN_PER_DAY + 960, 240, True))  # Post-market 16:00-20:00, flag 1

    assert _tuples(_load("US Stock with Post-market.cst")) == expected


def test_us_stock_pre_and_post_format_b_has_three_intervals_per_weekday():
    expected = []
    for day in range(1, 6):
        expected.append((day * MIN_PER_DAY + 480, 90, False))  # Pre-market
        expected.append((day * MIN_PER_DAY + 570, 390, False))  # Primary
        expected.append((day * MIN_PER_DAY + 960, 240, True))  # Post-market, flag 1

    assert _tuples(_load("US Stock with Pre & Post Market.cst")) == expected


# ---------------------------------------------------------------------------
# Format-level errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("delta", [-1, 1])
def test_format_a_record_count_mismatch_with_template_raises(delta):
    from tradestation.sessions import SessionError, parse_cst_bytes

    data = bytearray((FIXTURE_DIR / "0000-2300.cst").read_bytes())
    offset = _format_a_record_count_offset(bytes(data))
    assert struct.unpack_from("<i", data, offset)[0] == 5  # self-check: header says 5 records

    struct.pack_into("<i", data, offset, 5 + delta)

    with pytest.raises(SessionError):
        parse_cst_bytes(bytes(data), "count-mismatch")


@pytest.mark.parametrize("delta", [-1, 1])
def test_format_b_record_count_mismatch_with_template_raises(delta):
    from tradestation.sessions import SessionError, parse_cst_bytes

    data = bytearray((FIXTURE_DIR / "24 Hour.cst").read_bytes())
    offset = _format_b_record_count_offset(bytes(data))
    assert struct.unpack_from("<i", data, offset)[0] == 5  # self-check: header says 5 records

    struct.pack_into("<i", data, offset, 5 + delta)

    with pytest.raises(SessionError):
        parse_cst_bytes(bytes(data), "count-mismatch")


@pytest.mark.parametrize(
    "data",
    [b"", b"not a cst file at all", b"\xff\xfe\xff\x03abc"],
    ids=["empty", "plain-text", "utf16-prefix-wrong-magic"],
)
def test_unknown_magic_raises_session_error(data):
    from tradestation.sessions import SessionError, parse_cst_bytes

    with pytest.raises(SessionError):
        parse_cst_bytes(data, "bad-magic")


# ---------------------------------------------------------------------------
# build_custom_session (plan 3.3 custom rules)
# ---------------------------------------------------------------------------


def test_custom_overnight_19_00_to_13_20_has_start_day_intervals_of_1100_minutes():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")

    # duration = (800 - 1140) % 1440 = 1100; one interval per start day, starting 19:00 that day.
    assert _sorted_tuples(session) == sorted(
        (day * MIN_PER_DAY + 1140, 1100, False) for day in range(6)
    )


def test_custom_days_omitted_gives_sun_to_fri_starts_only():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")

    assert {i.start_of_week // MIN_PER_DAY for i in session.intervals} == {0, 1, 2, 3, 4, 5}


def test_custom_days_omitted_has_no_saturday_start():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")

    assert all(i.start_of_week // MIN_PER_DAY != 6 for i in session.intervals)


def test_custom_days_omitted_is_identical_to_explicit_sun_to_fri():
    from tradestation.sessions import build_custom_session

    omitted = build_custom_session("19:00", "13:20")
    explicit = build_custom_session(
        "19:00", "13:20", days=("sun", "mon", "tue", "wed", "thu", "fri")
    )
    none_given = build_custom_session("19:00", "13:20", days=None)

    assert _sorted_tuples(omitted) == _sorted_tuples(explicit)
    assert _sorted_tuples(none_given) == _sorted_tuples(explicit)


def test_custom_explicit_days_are_exactly_those_days():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("09:30", "16:00", days=("wed", "mon"))

    assert _sorted_tuples(session) == [
        (1 * MIN_PER_DAY + 570, 390, False),  # Mon 09:30-16:00
        (3 * MIN_PER_DAY + 570, 390, False),  # Wed 09:30-16:00
    ]


def test_custom_end_of_session_is_false_for_every_interval():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")

    assert all(i.end_of_session is False for i in session.intervals)


def test_custom_start_equal_to_end_raises_session_error():
    from tradestation.sessions import SessionError, build_custom_session

    with pytest.raises(SessionError):
        build_custom_session("19:00", "19:00")


@pytest.mark.parametrize(
    "start, end",
    [("", "13:20"), ("19:00", ""), (None, "13:20"), ("19:00", None)],
    ids=["start-empty", "end-empty", "start-none", "end-none"],
)
def test_custom_start_and_end_are_both_required(start, end):
    from tradestation.sessions import SessionError, build_custom_session

    with pytest.raises(SessionError):
        build_custom_session(start, end)


@pytest.mark.parametrize("days", [("sat",), ("sun", "sat")], ids=["sat-only", "sun-and-sat"])
def test_custom_saturday_in_days_is_rejected(days):
    from tradestation.sessions import SessionError, build_custom_session

    with pytest.raises(SessionError):
        build_custom_session("19:00", "13:20", days=days)


# ---------------------------------------------------------------------------
# expand_occurrences (plan 3.3 expansion rules)
# ---------------------------------------------------------------------------


def test_overnight_custom_occurrence_spills_from_previous_sunday_into_monday_range():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")

    # Range starts Monday 00:00. The Sunday 19:00 occurrence (ending Monday 13:20) must be
    # included because the walk starts one week before range_start.
    occurrences = _expand(session, datetime(2024, 1, 8), datetime(2024, 1, 9))

    assert (datetime(2024, 1, 7, 19, 0), datetime(2024, 1, 8, 13, 20)) in [
        (o.start, o.end) for o in occurrences
    ]


def test_custom_occurrence_belongs_to_start_day_and_friday_runs_into_saturday():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")
    occurrences = _expand(session, SUNDAY, NEXT_SUNDAY)

    assert _window(occurrences, SUNDAY, NEXT_SUNDAY) == [
        (datetime(2024, 1, day, 19, 0), datetime(2024, 1, day + 1, 13, 20))
        for day in range(7, 13)  # Sun 7 .. Fri 12, each ending the next morning
    ]
    assert (datetime(2024, 1, 12, 19, 0), datetime(2024, 1, 13, 13, 20)) in [
        (o.start, o.end) for o in occurrences
    ]


def test_no_custom_occurrence_starts_on_saturday_when_days_omitted():
    from tradestation.sessions import build_custom_session

    session = build_custom_session("19:00", "13:20")
    occurrences = _expand(session, SUNDAY, NEXT_SUNDAY)

    starts = [o.start for o in occurrences if SUNDAY <= o.start < NEXT_SUNDAY]
    assert 5 not in [s.weekday() for s in starts]  # Monday=0 ... Saturday=5
    assert len(starts) == 6


def test_24_hour_file_occurrences_are_mon_to_fri_midnight_to_midnight():
    occurrences = _expand(_load("24 Hour.cst"), SUNDAY, NEXT_SUNDAY)

    assert _window(occurrences, SUNDAY, NEXT_SUNDAY) == [
        (datetime(2024, 1, day), datetime(2024, 1, day + 1)) for day in range(8, 13)
    ]


def test_247_saturday_occurrence_kept_and_one_minute_gap_before_sunday():
    occurrences = _expand(_load("247.cst"), datetime(2024, 1, 13), datetime(2024, 1, 15))
    pairs = _window(occurrences, datetime(2024, 1, 13), datetime(2024, 1, 15))

    assert pairs[0] == (datetime(2024, 1, 13, 0, 0), datetime(2024, 1, 13, 23, 59))
    assert pairs[1] == (datetime(2024, 1, 14, 0, 0), datetime(2024, 1, 15, 0, 0))
    assert pairs[1][0] - pairs[0][1] == timedelta(minutes=1)


def test_split_file_gives_two_non_overlapping_occurrences_on_monday():
    occurrences = _expand(_load("0829-2359-SPLIT.cst"), datetime(2024, 1, 8), datetime(2024, 1, 9))

    assert _window(occurrences, datetime(2024, 1, 8), datetime(2024, 1, 9)) == [
        (datetime(2024, 1, 8, 8, 29), datetime(2024, 1, 8, 15, 59)),
        (datetime(2024, 1, 8, 17, 29), datetime(2024, 1, 8, 23, 59)),
    ]


def test_1800_1700_file_occurrences_run_sun_to_thu_only():
    occurrences = _expand(_load("1800-1700.cst"), SUNDAY, NEXT_SUNDAY)

    assert _window(occurrences, SUNDAY, NEXT_SUNDAY) == [
        (datetime(2024, 1, day, 18, 0), datetime(2024, 1, day + 1, 17, 0))
        for day in range(7, 12)  # Sun 7 .. Thu 11
    ]


def test_0040_1600_occurrence_starts_at_encoded_04_00():
    occurrences = _expand(_load("0040-1600.cst"), datetime(2024, 1, 8), datetime(2024, 1, 9))

    assert _window(occurrences, datetime(2024, 1, 8), datetime(2024, 1, 9)) == [
        (datetime(2024, 1, 8, 4, 0), datetime(2024, 1, 8, 16, 0)),
    ]


def test_occurrences_are_sorted_by_start_and_never_overlap():
    occurrences = _expand(
        _load("0829-2359-SPLIT.cst"), datetime(2024, 1, 1), datetime(2024, 2, 1)
    )
    ordered = sorted(occurrences, key=lambda o: o.start)

    assert [(o.start, o.end) for o in occurrences] == [(o.start, o.end) for o in ordered]
    for previous, current in zip(ordered, ordered[1:], strict=False):
        assert previous.end <= current.start


def test_overlapping_intervals_in_a_definition_raise_session_error():
    from tradestation.sessions import SessionDefinition, SessionError, SessionInterval

    overlapping = SessionDefinition(
        name="overlap",
        source="custom",
        intervals=(
            SessionInterval(start_of_week=0, duration_minutes=600, end_of_session=False),
            SessionInterval(start_of_week=300, duration_minutes=600, end_of_session=False),
        ),
    )

    with pytest.raises(SessionError):
        _expand(overlapping, SUNDAY, NEXT_SUNDAY)
