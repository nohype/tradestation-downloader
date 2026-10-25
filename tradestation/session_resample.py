"""Resample exchange-local 1-minute bars into N-minute bars per session occurrence."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .downloader import _OUTPUT_COLUMNS
from .metadata import convert_df_timezone
from .sessions import expand_occurrences, resolve_session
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


def resample_occurrences(
    df_local: pd.DataFrame, occurrences: Sequence[Occurrence], bar_minutes: int
) -> pd.DataFrame:
    step = pd.Timedelta(minutes=bar_minutes)
    bars = df_local.set_index("datetime") if "datetime" in df_local.columns else df_local
    bars = bars.sort_index()
    frames = []
    for occ in occurrences:
        lo = bars.index.searchsorted(occ.start, side="right")
        hi = bars.index.searchsorted(occ.end, side="right")
        window = bars.iloc[lo:hi]
        if window.empty:
            continue
        ceil_steps = -((occ.start - window.index) // step)
        ends = occ.start + ceil_steps * step
        ends = ends.where(ends < occ.end, occ.end)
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
    session = resolve_session(config.session)
    compression = None if config.compression.value == "none" else config.compression.value
    paths = []
    for symbol in symbols:
        df = storage.load(symbol)
        local = convert_df_timezone(df, tz_by_symbol[symbol]) if df is not None else None
        if local is None or local.empty:
            logger.warning("No 1-minute data for %s; session export skipped", symbol)
            continue
        stamps = local.index if isinstance(local.index, pd.DatetimeIndex) else local["datetime"]
        occurrences = expand_occurrences(
            session, stamps.min().to_pydatetime(), stamps.max().to_pydatetime()
        )
        resampled = resample_occurrences(local, occurrences, config.session.bar_minutes)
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
