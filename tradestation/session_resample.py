"""Resample UTC 1-minute bars into N-minute bars per session occurrence."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytz

from .downloader import _OUTPUT_COLUMNS
from .sessions import SessionError, expand_occurrences, resolve_session
from .storage import symbol_folder

if TYPE_CHECKING:
    from .models import DownloadConfig
    from .sessions import Occurrence
    from .storage import StorageBackend

logger = logging.getLogger(__name__)

_AGGREGATION = dict.fromkeys(_OUTPUT_COLUMNS[1:], "sum") | {
    "open": "first",
    "high": "max",
    "low": "min",
    "close": "last",
    "open_interest": "last",
}


def boundary_utc(moment: datetime, tz: str, role: str) -> pd.Timestamp:
    """Convert a naive local session boundary to a naive UTC Timestamp.

    Raises SessionError when the wall time is ambiguous or nonexistent (a DST
    transition hour), never guessing a fold.
    """
    try:
        stamp = pd.Timestamp(moment).tz_localize(tz, ambiguous="raise", nonexistent="raise")
    except (ValueError, pytz.exceptions.InvalidTimeError) as exc:
        raise SessionError(
            f"session {role} {moment:%Y-%m-%d %H:%M} is ambiguous or nonexistent "
            f"in {tz} (DST transition)"
        ) from exc
    return stamp.tz_convert("UTC").tz_localize(None)


def _utc_offset(instant: pd.Timestamp, zone: ZoneInfo) -> pd.Timedelta:
    return instant.tz_localize("UTC").tz_convert(zone).utcoffset()


def repeat_instant_utc(
    tz: str, start_utc: pd.Timestamp, end_utc: pd.Timestamp
) -> pd.Timestamp | None:
    """First whole-minute instant in (start_utc, end_utc] where the UTC offset
    decreases (a fall-back transition); None otherwise.

    Assumes minute-aligned offset changes and at most one offset change per
    occurrence (occurrences are at most one week long).
    """
    zone = ZoneInfo(tz)
    start_offset = _utc_offset(start_utc, zone)
    end_offset = _utc_offset(end_utc, zone)
    if end_offset >= start_offset:
        return None
    lo, hi = 1, int((end_utc - start_utc) / pd.Timedelta(minutes=1))
    while lo < hi:
        mid = (lo + hi) // 2
        if _utc_offset(start_utc + pd.Timedelta(minutes=mid), zone) == end_offset:
            hi = mid
        else:
            lo = mid + 1
    return start_utc + pd.Timedelta(minutes=lo)


def occurrence_edges_utc(
    occ: Occurrence, tz: str, bar_minutes: int
) -> pd.DatetimeIndex:
    """UTC-naive bucket edges for one local occurrence; edges[0]=S, edges[-1]=E.

    Every wall-clock grid point maps to all of its physical instants (two folds
    in the repeated hour, none in the skipped hour), and a fall-back transition
    inside the occurrence adds an extra edge so no bucket spans both passes.
    """
    start_utc = boundary_utc(occ.start, tz, "start")
    end_utc = boundary_utc(occ.end, tz, "end")
    wall = pd.date_range(
        occ.start, occ.end, freq=f"{bar_minutes}min", inclusive="left"
    ).append(pd.DatetimeIndex([occ.end]))
    candidates = (
        wall.tz_localize(tz, ambiguous=True, nonexistent="NaT")
        .union(wall.tz_localize(tz, ambiguous=False, nonexistent="NaT"))
        .tz_convert("UTC")
        .tz_localize(None)
        .dropna()
    )
    points = candidates.append(pd.DatetimeIndex([start_utc, end_utc]))
    transition = repeat_instant_utc(tz, start_utc, end_utc)
    if transition is not None:
        points = points.append(pd.DatetimeIndex([transition]))
    edges = points.unique().sort_values()
    return edges[(edges >= start_utc) & (edges <= end_utc)]


def resample_occurrences(
    df_utc: pd.DataFrame, occurrences: Sequence[Occurrence], bar_minutes: int, tz: str
) -> pd.DataFrame:
    bars = df_utc.set_index("datetime") if "datetime" in df_utc.columns else df_utc
    bars = bars.sort_index()
    frames = []
    for occ in occurrences:
        edges = occurrence_edges_utc(occ, tz, bar_minutes)
        lo = bars.index.searchsorted(edges[0], side="right")
        hi = bars.index.searchsorted(edges[-1], side="right")
        window = bars.iloc[lo:hi]
        if window.empty:
            continue
        ends = edges[edges.searchsorted(window.index, side="left")]
        frames.append(window.groupby(ends).agg(_AGGREGATION))
    if not frames:
        return pd.DataFrame(
            columns=_OUTPUT_COLUMNS[1:], index=pd.DatetimeIndex([], name="datetime")
        )
    return pd.concat(frames).rename_axis("datetime")


def output_path(
    data_dir: Path, symbol: str, bar_minutes: int, session_name: str, datetime_index: bool
) -> Path:
    folder = symbol_folder(symbol, datetime_index)
    return Path(data_dir) / f"{folder}_{bar_minutes}min_{session_name}.parquet"


def _write_session_parquet(
    path: Path, df: pd.DataFrame, tz: str, source: str, compression: str | None
) -> None:
    """Write a session file. df index is UTC naive; tz is the exchange zone
    that defined the session wall clock, recorded as `exchange_timezone`."""
    table = pa.Table.from_pandas(df, preserve_index=True)
    metadata = dict(table.schema.metadata or {})
    metadata[b"exchange_timezone"] = tz.encode()
    metadata[b"session_source"] = source.encode()
    pq.write_table(table.replace_schema_metadata(metadata), path, compression=compression)


def export_sessions(
    config: DownloadConfig,
    storage: StorageBackend,
    symbols: list[str],
    tz_by_symbol: dict[str, str],
) -> list[Path]:
    """Export session-resampled Parquet per symbol.

    Input bars are UTC naive 1-minute bars as stored; the output index is UTC
    naive (bar-END stamps). `exchange_timezone` metadata records the exchange
    zone that defined the session wall clock, not the index zone (which is UTC).
    """
    session = resolve_session(config.session)
    compression = None if config.compression.value == "none" else config.compression.value
    paths = []
    for symbol in symbols:
        df = storage.load(symbol)
        if df is None or df.empty:
            logger.warning("No 1-minute data for %s; session export skipped", symbol)
            continue
        tz = tz_by_symbol[symbol]
        utc = df.index if isinstance(df.index, pd.DatetimeIndex) else df["datetime"]
        lo = utc.min().tz_localize("UTC").tz_convert(tz).to_pydatetime().replace(tzinfo=None)
        hi = utc.max().tz_localize("UTC").tz_convert(tz).to_pydatetime().replace(tzinfo=None)
        occurrences = expand_occurrences(session, lo, hi)
        try:
            resampled = resample_occurrences(df, occurrences, config.session.bar_minutes, tz)
        except SessionError as exc:
            raise SessionError(f"{symbol}: {exc}") from exc
        if resampled.empty:
            logger.warning("Empty session result for %s; nothing written", symbol)
            continue
        path = output_path(
            storage.data_dir,
            symbol,
            config.session.bar_minutes,
            session.name,
            storage.datetime_index,
        )
        _write_session_parquet(path, resampled, tz_by_symbol[symbol], session.source, compression)
        paths.append(path)
    return paths
