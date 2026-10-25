import re
import struct
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from tradestation.models import (
    DAY_LETTERS,
    DAY_NAMES,
    SESSION_START_DAYS,
    SessionSettings,
    parse_hhmm,
)

MIN_PER_DAY = 1440
MIN_PER_WEEK = 10080
_BOM = b"\xff\xfe\xff"
_FORMAT_A_MAGIC = "SessionExtVer001"
_FORMAT_B_MAGIC = b"\x08CSTMP001"
_GROUP = re.compile(r"<(\d+):([^>]*)>")


class SessionError(ValueError):
    pass


@dataclass(frozen=True)
class SessionInterval:
    start_of_week: int
    duration_minutes: int
    end_of_session: bool
    label: str = ""

    def __post_init__(self) -> None:
        if not (
            0 <= self.start_of_week < MIN_PER_WEEK and 1 <= self.duration_minutes <= MIN_PER_WEEK
        ):
            raise SessionError(
                f"interval out of range: start={self.start_of_week} duration={self.duration_minutes}"
            )

    @property
    def start_day(self) -> str:
        return DAY_NAMES[self.start_of_week // MIN_PER_DAY]


@dataclass(frozen=True)
class SessionDefinition:
    name: str
    source: str
    intervals: tuple[SessionInterval, ...]


class _Reader:
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def take(self, size: int) -> bytes:
        end = self._pos + size
        if end > len(self._data):
            raise SessionError("truncated data")
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk

    def u8(self) -> int:
        return self.take(1)[0]

    def utf16_text(self) -> str:
        return self.take(2 * self.u8()).decode("utf-16-le")

    def ascii_text(self) -> str:
        return self.take(self.u8()).decode("ascii")


def parse_cst(path: Path) -> SessionDefinition:
    return parse_cst_bytes(path.read_bytes(), path.name)


def parse_cst_bytes(data: bytes, name: str) -> SessionDefinition:
    reader = _Reader(data)
    try:
        if data.startswith(_BOM):
            intervals = _parse_format_a(reader)
        elif data.startswith(_FORMAT_B_MAGIC):
            intervals = _parse_format_b(reader)
        else:
            raise SessionError("unknown .cst format")
    except (SessionError, UnicodeDecodeError, ValueError) as exc:
        raise SessionError(f"{name}: invalid .cst file: {exc}") from exc
    return SessionDefinition(
        name=_file_session_name(name), source="file", intervals=tuple(intervals)
    )


def _file_session_name(name: str) -> str:
    stem = Path(name).stem
    while stem.lower().endswith("_1min"):
        stem = stem[: -len("_1min")]
    stem = re.sub(r"[^A-Za-z0-9_.-]", "-", stem)
    if not stem:
        raise SessionError(f"{name}: empty session name")
    return stem


def _read_block(reader: _Reader) -> str:
    if reader.take(len(_BOM)) != _BOM:
        raise SessionError("expected UTF-16 block")
    return reader.utf16_text()


def _parse_format_a(reader: _Reader) -> list[SessionInterval]:
    if _read_block(reader) != _FORMAT_A_MAGIC:
        raise SessionError("unknown magic")
    template = _read_block(reader)
    spec = []
    for declared, body in _GROUP.findall(template):
        items = body.split(";")
        if int(declared) != len(items):
            raise SessionError("template group count mismatch")
        for item in items:
            start, duration, _, _, flag, _ = map(int, item.split(","))
            spec.append((start, duration, bool(flag)))
    return _read_records(reader, spec, _read_record_a)


def _read_record_a(reader: _Reader) -> str:
    if reader.take(len(_BOM)) != _BOM:
        raise SessionError("expected record marker")
    label = reader.utf16_text()
    reader.take(struct.calcsize("<ddiiii"))
    return label


def _parse_format_b(reader: _Reader) -> list[SessionInterval]:
    reader.take(len(_FORMAT_B_MAGIC))
    declared, _, body = reader.ascii_text().partition(":")
    items = body.split(";")
    if int(declared) != len(items):
        raise SessionError("template count mismatch")
    spec = []
    for item in items:
        start, end, _, _, flag = map(int, item.split(","))
        spec.append((start, end - start, bool(flag)))
    return _read_records(reader, spec, _read_record_b)


def _read_record_b(reader: _Reader) -> str:
    label = reader.ascii_text()
    reader.take(struct.calcsize("<ddiii"))
    return label


def _read_records(
    reader: _Reader, spec: list[tuple[int, int, bool]], read_label
) -> list[SessionInterval]:
    if struct.unpack("<i", reader.take(4))[0] != len(spec):
        raise SessionError("record count does not match template")
    return [SessionInterval(s, d, f, read_label(reader)) for s, d, f in spec]


@dataclass(frozen=True)
class Occurrence:
    start: datetime
    end: datetime


def build_custom_session(
    start: str, end: str, days: Sequence[str] | None = None
) -> SessionDefinition:
    start_min, end_min = _minute_of_day(start), _minute_of_day(end)
    if start_min == end_min:
        raise SessionError(f"custom session start and end must differ: {start}")
    duration = (end_min - start_min) % MIN_PER_DAY
    intervals = tuple(
        SessionInterval(DAY_NAMES.index(day) * MIN_PER_DAY + start_min, duration, False)
        for day in _start_days(days)
    )
    return SessionDefinition(
        name=custom_session_name(start, end, days), source="custom", intervals=intervals
    )


def custom_session_name(start: str, end: str, days: Sequence[str] | None) -> str:
    name = f"custom_{_hhmm_digits(start)}-{_hhmm_digits(end)}"
    if days is None:
        return name
    return name + "_" + "".join(DAY_LETTERS[day] for day in _start_days(days))


def expand_occurrences(
    session: SessionDefinition, range_start: datetime, range_end: datetime
) -> list[Occurrence]:
    occurrences = []
    week = _week_start(range_start) - timedelta(days=7)
    while week < range_end:
        for interval in session.intervals:
            start = week + timedelta(minutes=interval.start_of_week)
            end = start + timedelta(minutes=interval.duration_minutes)
            if end >= range_start and start < range_end:
                occurrences.append(Occurrence(start, end))
        week += timedelta(days=7)
    occurrences.sort(key=lambda o: o.start)
    for previous, current in zip(occurrences, occurrences[1:], strict=False):
        if previous.end > current.start:
            raise SessionError(f"{session.name}: overlapping occurrences at {current.start}")
    return occurrences


def _minute_of_day(value: str | None) -> int:
    try:
        return parse_hhmm(value)
    except ValueError as exc:
        raise SessionError(str(exc)) from exc


def _hhmm_digits(value: str) -> str:
    minutes = _minute_of_day(value)
    return f"{minutes // 60:02d}{minutes % 60:02d}"


def _start_days(days: Sequence[str] | None) -> tuple[str, ...]:
    if days is None:
        return SESSION_START_DAYS
    if not days or not set(days) <= set(SESSION_START_DAYS):
        raise SessionError(f"custom days must be a non-empty subset of Sun..Fri: {list(days)}")
    return tuple(day for day in SESSION_START_DAYS if day in days)


def resolve_session(settings: SessionSettings) -> SessionDefinition:
    has_file = settings.file is not None
    has_custom = (
        settings.start is not None or settings.end is not None or settings.days is not None
    )
    if has_file and not has_custom:
        return parse_cst(Path(settings.file))
    if not has_file and settings.start is not None and settings.end is not None:
        return build_custom_session(settings.start, settings.end, settings.days)
    raise SessionError("session needs exactly one source: file, or start and end")


def _week_start(moment: datetime) -> datetime:
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=(midnight.weekday() + 1) % 7)
