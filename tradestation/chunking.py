"""Month-chunk iteration and per-unit inclusion rules (plan 5.3, D13, D17).

A download walks forward in UTC-calendar-month chunks:
``(start, first-of-next-month)``, then whole months, then a final partial
month ``(first-of-month, now)``. The first chunk may begin mid-month
(incremental start; the first full chunk begins at ``start_date`` midnight).

Inclusion rules are EMPIRICAL (T0, ``tests/fixtures/t0_boundaries.json``):

- ``unit="Minute"``: a bar covering ``(t - interval, t]`` is fetched iff
  ``t > firstdate`` and ``t - interval < lastdate``. The bar stamped exactly
  at a month boundary belongs to the EARLIER chunk only — zero overlap.
- ``unit="Daily"/"Weekly"/"Monthly"``: a bar stamped ``t`` covers the UTC
  calendar unit containing ``date(t)`` (day / ISO week / month). It is
  fetched iff ``unit_start < lastdate`` and ``unit_end >= firstdate`` — the
  boundary-straddling bar is fetched by BOTH adjacent chunks. Assembly
  dedupe and file-by-stamp partition filing absorb the duplicate.
"""

import calendar
from collections.abc import Iterator
from datetime import datetime, timedelta

from .errors import ValidationError

_MAX_MONTH_MINUTE_SLOTS = 44_640  # longest UTC month in 1-minute slots


def month_start(t: datetime) -> datetime:
    return t.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def month_end(t: datetime) -> datetime:
    """First instant of the month following ``t``'s month."""
    return month_start(t) + timedelta(days=calendar.monthrange(t.year, t.month)[1])


def iter_month_chunks(start: datetime, now: datetime) -> Iterator[tuple[datetime, datetime]]:
    """Yield ``(firstdate, lastdate)`` per chunk from ``start``'s month to now.

    Chaining is exact: each chunk's ``lastdate`` equals the next chunk's
    ``firstdate``. The final chunk's ``lastdate`` is ``now`` (partial month).
    """
    if start >= now:
        return
    cursor = start
    while True:
        end = month_end(cursor)
        if end >= now:
            yield cursor, now
            return
        yield cursor, end
        cursor = end


def subtract_bar_interval(t: datetime, unit: str, interval: int) -> datetime:
    """``t`` minus one bar interval, per unit (D15 incremental firstdate)."""
    if unit == "Minute":
        return t - timedelta(minutes=interval)
    if unit == "Daily":
        return t - timedelta(days=1)
    if unit == "Weekly":
        return t - timedelta(days=7)
    if unit == "Monthly":
        # First instant of the prior month's last day — under the unit
        # inclusion rule this still re-fetches the last stored monthly bar.
        return month_start(t) - timedelta(days=1)
    raise ValueError(f"unknown unit {unit!r}")


def _week_start(d: datetime) -> datetime:
    """Monday 00:00 of the ISO week containing ``d``."""
    return (d - timedelta(days=d.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


def bar_in_chunk(t: datetime, firstdate: datetime, lastdate: datetime, unit: str, interval: int) -> bool:
    """Whether the API's verified inclusion rule admits a bar stamped ``t``.

    Encodes the T0-pinned per-unit semantics above; used by the integrity
    assertion (D12) — a violation means the chaining math or API behavior
    changed, and must stop the pipeline.
    """
    if unit == "Minute":
        return t > firstdate and t - timedelta(minutes=interval) < lastdate
    if unit == "Daily":
        day = t.replace(hour=0, minute=0, second=0, microsecond=0)
        return day < lastdate and day + timedelta(days=1) >= firstdate
    if unit == "Weekly":
        start = _week_start(t)
        return start < lastdate and start + timedelta(days=7) >= firstdate
    if unit == "Monthly":
        return month_start(t) < lastdate and month_end(t) >= firstdate
    raise ValueError(f"unknown unit {unit!r}")


def chunk_cap(firstdate: datetime, _lastdate: datetime, unit: str, interval: int) -> int:
    """Per-chunk sanity cap (D13), T0-derived for non-minute units.

    Any excess indicates duplication/bug -> hard fail. Daily/weekly/monthly
    caps include the boundary-straddling bar fetched in both chunks.
    """
    if unit == "Minute":
        # Longest UTC month is 44,640 slots. A shifted bar grid (stamps not
        # aligned to month-midnight, e.g. a session open at :30) admits one
        # extra stamp past the boundary — floor + 1 is the exact bound.
        return _MAX_MONTH_MINUTE_SLOTS // interval + 1
    if unit == "Daily":
        # Every UTC day may trade (crypto), plus one leading straddler.
        return (month_end(firstdate) - month_start(firstdate)).days + 1
    if unit == "Weekly":
        # A month spans at most 6 ISO weeks.
        return 6
    if unit == "Monthly":
        # Own month plus the shared boundary bar.
        return 2
    raise ValueError(f"unknown unit {unit!r}")


def assert_chunk_membership(
    stamps: "object",
    firstdate: datetime,
    lastdate: datetime,
    unit: str,
    interval: int,
    symbol: str,
) -> None:
    """Integrity assertion (D12): every bar satisfies its chunk's inclusion.

    Raises ValidationError on the first out-of-window stamp — the chaining
    math or API behavior changed; stop rather than silently work around.
    """
    for t in stamps:
        if not bar_in_chunk(t, firstdate, lastdate, unit, interval):
            raise ValidationError(
                f"{symbol}: bar stamped {t} violates chunk inclusion "
                f"({firstdate} .. {lastdate}, unit={unit}) — API semantics "
                "changed; aborting rather than storing suspect data"
            )


def assert_chunk_cap(
    n_bars: int,
    firstdate: datetime,
    lastdate: datetime,
    unit: str,
    interval: int,
    symbol: str,
) -> None:
    """Per-chunk sanity cap (D13 item 1)."""
    cap = chunk_cap(firstdate, lastdate, unit, interval)
    if n_bars > cap:
        raise ValidationError(
            f"{symbol}: chunk ({firstdate} .. {lastdate}) returned {n_bars} "
            f"bars, exceeding the {unit} cap of {cap} — duplication or API "
            "bug; aborting rather than storing suspect data"
        )
