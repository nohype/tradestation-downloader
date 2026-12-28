"""
TradeStation market data downloader.

Store consistency model (docs/plans/SNAPSHOT_CONSISTENCY_PLAN.md): every stored
bar series is one coherent vendor generation. Downloads walk forward in UTC
calendar-month chunks (D2). A full/replacement download stages month parts and
publishes atomically — never unioned with prior content (D1). An incremental
walk union-merges only within the re-fetched window, bracketed by vendor
generation checks (D7). Partial or failed downloads never touch the canonical
store.
"""

import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

import pandas as pd
import requests

from .atomicio import unlink_with_retry, write_parquet_atomic
from .auth import AuthenticationError, TradeStationAuth
from .chunking import (
    assert_chunk_cap,
    assert_chunk_membership,
    iter_month_chunks,
    subtract_bar_interval,
)
from .config import ConfigurationError
from .errors import (
    ApiRequestError,
    DetailsUnavailable,
    DownloadError,
    EmptyChunk,
    LockHeldError,
    ValidationError,
)
from .generation import (
    GenerationCheck,
    compare_generation,
    fetch_details_strict,
    retry_after_seconds,
    underlying_of,
)
from .lockfile import DownloadLock
from .models import DownloadConfig, OutputFormat, validate_symbol
from .sidecar import (
    Sidecar,
    config_hash,
    load_sidecar,
    mixed_tail_sidecar,
    publish_sidecar,
    refusal_sidecar,
    write_sidecar,
)
from .staging import StagingArea, sweep_orphaned_staging
from .storage import (
    SingleFileStorage,
    _prepare_dataframe,
    create_storage,
    read_partition_file,
)
from .swap import (
    archive_canonical_file,
    archive_dir,
    prune_archives,
    publish_single_file,
    recover_interrupted_swaps,
    rename_with_retry,
    swap_staging_to_canonical,
    sweep_stray_tmp,
)

logger = logging.getLogger(__name__)

# Column mapping from API response to output
_COLUMN_MAP = {
    "TimeStamp": "datetime",
    "Open": "open",
    "High": "high",
    "Low": "low",
    "Close": "close",
    "TotalVolume": "volume",
    "UpVolume": "up_volume",
    "DownVolume": "down_volume",
    "UpTicks": "up_ticks",
    "DownTicks": "down_ticks",
    "OpenInterest": "open_interest",
    "TotalTicks": "total_ticks",
}
_OUTPUT_COLUMNS = [
    "datetime", "open", "high", "low", "close", "volume",
    "up_volume", "down_volume", "up_ticks", "down_ticks",
    "open_interest", "total_ticks",
]
# D12 fixed schema: every chunk normalizes to these columns and dtypes.
_FLOAT_COLUMNS = ("open", "high", "low", "close")
_INT_COLUMNS = (
    "volume", "up_volume", "down_volume", "up_ticks", "down_ticks",
    "open_interest", "total_ticks",
)


@dataclass
class Chunk:
    """One month's normalized bars plus the status of its newest raw bar."""

    df: pd.DataFrame
    last_bar_status: str | None


@dataclass
class SymbolOutcome:
    """Per-symbol outcome for the run summary and exit code (section 7)."""

    label: str
    error: bool = False
    archive: Path | None = None
    bars: int = 0


@dataclass
class DownloadStats:
    """Statistics for a download session."""

    symbols_processed: int = 0
    symbols_skipped: int = 0
    bars_downloaded: int = 0
    errors: int = 0
    export_errors: int = 0
    failed_symbols: list[str] = field(default_factory=list)
    outcomes: dict[str, str] = field(default_factory=dict)
    archives: dict[str, str] = field(default_factory=dict)
    start_time: datetime | None = None
    end_time: datetime | None = None

    @property
    def elapsed(self) -> timedelta:
        if not self.start_time:
            return timedelta(0)
        return (self.end_time or datetime.now()) - self.start_time


def _utcnow() -> datetime:
    """Naive UTC now — the same convention as stored bar stamps."""
    return datetime.now(UTC).replace(tzinfo=None)


class TradeStationDownloader:
    """
    Downloads historical market data from TradeStation API.

    Features:
    - Automatic token refresh
    - Rate limiting with exponential backoff
    - Incremental updates with roll/generation protection
    - Atomic full-store replacement with archives
    - Multiple storage formats
    """

    BASE_URL = "https://api.tradestation.com/v3"

    def __init__(self, config: DownloadConfig):
        self.config = config
        self._auth = TradeStationAuth(
            config.client_id,
            config.client_secret,
            config.refresh_token,
        )
        self._storage = create_storage(
            config.storage_format,
            Path(config.data_dir),
            compression=config.compression.value,
            datetime_index=config.datetime_index,
            interval=config.interval,
            unit=config.unit,
        )
        self._stats = DownloadStats()
        self._stats_lock = Lock()  # Thread-safe stats updates
        if config.max_bars_per_request != DownloadConfig.__dataclass_fields__[
            "max_bars_per_request"
        ].default:
            logger.warning(
                "max_bars_per_request is deprecated: downloads use forward "
                "monthly date-range chunks and this setting has no effect "
                "(it will be removed in a future release)"
            )

    @property
    def stats(self) -> DownloadStats:
        return self._stats

    # ------------------------------------------------------------------
    # Entry points
    # ------------------------------------------------------------------

    def download_all(
        self,
        symbols: list[str] | None = None,
        incremental: bool = True,
        force: bool = False,
        force_empty: bool = False,
    ) -> DownloadStats:
        """Download data for all configured symbols (parallel or sequential)."""
        # Plain-text files (plain_data) carry no interval in their names, so any
        # key other than (1, Minute) would overwrite the 1-minute files. Reject
        # before any download work happens.
        plain_text_formats = (OutputFormat.CSV, OutputFormat.TS_CSV)
        wants_plain_text = any(
            fmt in plain_text_formats for fmt in self.config.output_formats
        )
        if wants_plain_text and (
            self.config.interval != 1 or self.config.unit != "Minute"
        ):
            raise ConfigurationError(
                "Plain-text output (csv, ts_csv) requires interval 1 and "
                f"unit 'Minute', got interval={self.config.interval}, "
                f"unit={self.config.unit!r}"
            )

        symbols = symbols or self.config.symbols
        for symbol in symbols:
            validate_symbol(symbol)
        if not symbols:
            logger.error("No symbols configured")
            return self._stats

        self._stats = DownloadStats(start_time=datetime.now())
        self._log_start(symbols, incremental)

        data_dir = Path(self.config.data_dir)
        try:
            with DownloadLock(data_dir):
                # Startup housekeeping (Step 5 item 6 / D9): resolve interrupted
                # swaps, sweep orphaned staging and stray tmp residue.
                recover_interrupted_swaps(data_dir)
                sweep_orphaned_staging(data_dir)
                sweep_stray_tmp(data_dir)
                self._log_migration_notice(symbols)

                if self.config.max_workers <= 1:
                    self._download_sequential(symbols, incremental, force, force_empty)
                else:
                    self._download_parallel(
                        symbols, incremental, force, force_empty, self.config.max_workers
                    )
        except LockHeldError as e:
            logger.error(str(e))
            with self._stats_lock:
                self._stats.errors += 1
            self._stats.end_time = datetime.now()
            self._log_summary()
            return self._stats

        # Export to requested plain-text formats after the Parquet download is complete.
        if wants_plain_text:
            self._export_to_plain_text(symbols)

        self._stats.end_time = datetime.now()
        self._log_summary()
        return self._stats

    def _log_migration_notice(self, symbols: list[str]) -> None:
        """Prominent notice for stores lacking a sidecar (section 6 item 1).

        Logged before anything is downloaded; each such store is replaced by
        one full download this run (minutes each, proportional to history).
        """
        unmigrated = [
            s
            for s in symbols
            if self._storage.store_exists(s) and load_sidecar(self._storage, s) is None
        ]
        if not unmigrated:
            return
        logger.warning("=" * 60)
        logger.warning(
            "SNAPSHOT MIGRATION: %d store(s) predate snapshot tracking and will "
            "be replaced by a full download each (previous content archived):",
            len(unmigrated),
        )
        for s in unmigrated:
            logger.warning("  - %s", s)
        logger.warning(
            "Expected cost: one full download per symbol, minutes each "
            "(roughly proportional to history length). Ctrl-C and re-run "
            "symbol-by-symbol with -s to spread the cost."
        )
        logger.warning("=" * 60)

    def _export_to_plain_text(self, symbols: list[str]) -> None:
        """Export downloaded Parquet data to requested plain-text formats.

        Uses the in-memory config and storage so CLI overrides take effect.
        """
        config_path = self.config.config_path or "config.yaml"

        if OutputFormat.TS_CSV in self.config.output_formats:
            from .csv_export import run_export_ts_csv
            result = run_export_ts_csv(
                config_path, symbols, config=self.config, storage=self._storage
            )
            if result != 0:
                logger.error("TS CSV export failed")
                with self._stats_lock:
                    self._stats.export_errors += 1

        if OutputFormat.CSV in self.config.output_formats:
            from .csv_export import run_export_csv
            result = run_export_csv(
                config_path, symbols, config=self.config, storage=self._storage
            )
            if result != 0:
                logger.error("CSV export failed")
                with self._stats_lock:
                    self._stats.export_errors += 1

    def _download_sequential(
        self,
        symbols: list[str],
        incremental: bool,
        force: bool,
        force_empty: bool,
    ) -> None:
        """Download symbols sequentially."""
        for i, symbol in enumerate(symbols, 1):
            logger.info("[%d/%d] Processing %s...", i, len(symbols), symbol)
            self._download_guarded(symbol, incremental, force, force_empty)
            if i < len(symbols):
                time.sleep(0.2)

    def _download_parallel(
        self,
        symbols: list[str],
        incremental: bool,
        force: bool,
        force_empty: bool,
        max_workers: int,
    ) -> None:
        """Download symbols in parallel using ThreadPoolExecutor."""
        total = len(symbols)
        logger.info("Using %d parallel workers", max_workers)

        def download_one(symbol: str) -> str:
            self._download_guarded(symbol, incremental, force, force_empty)
            return symbol

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(download_one, sym): sym for sym in symbols}
            for completed, future in enumerate(as_completed(futures), start=1):
                symbol = future.result()
                logger.info("[%d/%d] Completed %s", completed, total, symbol)

    def _download_guarded(
        self,
        symbol: str,
        incremental: bool,
        force: bool,
        force_empty: bool,
    ) -> None:
        """Run one symbol and record its outcome; unexpected errors count."""
        try:
            outcome = self.download_symbol(symbol, incremental, force, force_empty)
        except DownloadError as e:
            logger.error("  [%s] failed: %s", symbol, e)
            outcome = SymbolOutcome(f"failed-{type(e).__name__.lower()}", error=True)
        except Exception as e:
            logger.error("Error processing %s: %s", symbol, e)
            outcome = SymbolOutcome("failed-error", error=True)

        with self._stats_lock:
            self._stats.outcomes[symbol] = outcome.label
            self._stats.bars_downloaded += outcome.bars
            if outcome.archive is not None:
                self._stats.archives[symbol] = str(outcome.archive)
            if outcome.error:
                self._stats.errors += 1
                self._stats.failed_symbols.append(symbol)
            elif outcome.label in ("skipped-roll", "skipped-refused"):
                self._stats.symbols_skipped += 1
            else:
                self._stats.symbols_processed += 1

    # ------------------------------------------------------------------
    # Per-symbol orchestration (D1/D7/D8)
    # ------------------------------------------------------------------

    def download_symbol(
        self,
        symbol: str,
        incremental: bool = True,
        force: bool = False,
        force_empty: bool = False,
    ) -> SymbolOutcome:
        """Download data for a single symbol and report its outcome."""
        validate_symbol(symbol)
        storage = self._storage
        cfg = self.config
        chash = config_hash(cfg)

        # D7: the pre-update symbol-details fetch is strict and unconditional.
        try:
            details = fetch_details_strict(self._auth, symbol)
        except DetailsUnavailable as e:
            logger.error("  [%s] %s", symbol, e)
            return SymbolOutcome("skipped-details", error=True)
        current_underlying = underlying_of(details)
        if current_underlying is None:
            logger.info(
                "  [%s] details provide no Underlying — roll detection "
                "disabled for this symbol",
                symbol,
            )

        sidecar = load_sidecar(storage, symbol)
        store_present = storage.store_exists(symbol)

        # D8 ordering: the refusal check evaluates first — before any store
        # probing or forced-full trigger. --force bypasses it (immediate
        # retry); --force-empty bypasses too (the retry for an empty
        # refusal). Checking first also spares a refused store the load.
        if (
            not (force or force_empty)
            and sidecar is not None
            and sidecar.last_refusal is not None
            and sidecar.last_refusal.applies(chash, current_underlying)
        ):
            logger.warning(
                "  [%s] skipped-refused: prior refusal still applies "
                "(%s at %s) — resolve with --force or a config change",
                symbol,
                sidecar.last_refusal.reason,
                sidecar.last_refusal.at,
            )
            return SymbolOutcome("skipped-refused")

        last_ts = storage.get_last_timestamp(symbol) if store_present else None
        bar_n = storage.bar_count(symbol) if store_present else None
        # A torn store is treated as no-store and routed to the replacement
        # path (D1). bar_count footers every partition, catching torn
        # non-tail parts that get_last_timestamp's last-part-only read
        # would miss.
        has_store = last_ts is not None and bool(bar_n)

        # D7: while mixed_tail is set the incremental path is structurally
        # blocked — the only forward paths are a full replacement or explicit
        # user action.
        if sidecar is not None and sidecar.mixed_tail:
            incremental = False

        generation = (
            compare_generation(
                sidecar.underlying if sidecar else None, current_underlying
            )
            if has_store
            else None
        )
        triggers_full = (
            force
            or force_empty
            or not incremental
            or not has_store
            or (store_present and sidecar is None)  # migration (section 6)
            or generation in (GenerationCheck.DIFFERS, GenerationCheck.SCHEMA_UNKNOWN)
        )
        if triggers_full:
            if store_present and sidecar is None:
                logger.info(
                    "  [%s] no snapshot sidecar (pre-migration store): forcing "
                    "full replacement; prior content will be archived",
                    symbol,
                )
            elif generation in (GenerationCheck.DIFFERS, GenerationCheck.SCHEMA_UNKNOWN):
                logger.warning(
                    "  [%s] vendor generation changed (%s -> %s): forcing "
                    "full replacement",
                    symbol,
                    sidecar.underlying if sidecar else None,
                    current_underlying,
                )
            return self._download_full(
                symbol,
                current_underlying,
                sidecar,
                store_present,
                has_store,
                force,
                force_empty,
            )
        return self._download_incremental(
            symbol, current_underlying, last_ts, sidecar
        )

    # ------------------------------------------------------------------
    # Full / replacement path (D1, D9, D13)
    # ------------------------------------------------------------------

    def _download_full(
        self,
        symbol: str,
        underlying_before: str | None,
        sidecar: Sidecar | None,
        store_present: bool,
        has_store: bool,
        force: bool,
        force_empty: bool,
    ) -> SymbolOutcome:
        """Fetch a complete snapshot and publish it as an atomic replacement."""
        storage = self._storage
        cfg = self.config
        safe = storage.store_safe(symbol)
        partitioned = not isinstance(storage, SingleFileStorage)
        data_dir = Path(cfg.data_dir)

        # D11 disk pre-flight — before downloading, not just a warning.
        # Sized off the physical store on disk (store_present), so a torn
        # store that still occupies bytes is pre-flighted too.
        if store_present:
            store_size = storage.get_file_size(symbol)
            multiplier = 2 if partitioned else 3
            free = shutil.disk_usage(data_dir).free
            if free < store_size * multiplier:
                logger.error(
                    "  [%s] insufficient disk space: %d bytes free, need ~%d "
                    "(%dx current store) — aborting before download",
                    symbol,
                    free,
                    store_size * multiplier,
                    multiplier,
                )
                return SymbolOutcome("failed-disk", error=True)

        staging = StagingArea(data_dir, safe, partitioned=partitioned)
        # Reuse requires an in-progress manifest with matching generation and
        # config hash; anything else is wiped and restarted (D9).
        staging.begin(underlying=underlying_before, config_hash=config_hash(cfg))

        # YAML may parse an unquoted start_date into datetime.date — str()
        # normalizes both representations to the ISO string.
        start = datetime.strptime(str(cfg.start_date), "%Y-%m-%d")
        now = _utcnow()
        chunks = list(iter_month_chunks(start, now))
        manifest = staging.manifest
        bars_so_far = sum(
            m.get("bars", 0) for m in manifest.months.values() if m.get("done")
        )
        t0 = time.monotonic()
        skipped = 0
        for i, (fd, ld) in enumerate(chunks, 1):
            key = f"{fd:%Y-%m}"
            if staging.month_done(key, ld):
                skipped += 1
                continue
            chunk = self._fetch_chunk(symbol, fd, ld)
            time.sleep(cfg.rate_limit_delay)
            if isinstance(chunk, EmptyChunk):
                staging.complete_month(key, [], 0, None, ld, None)
                continue
            assert_chunk_cap(len(chunk.df), fd, ld, cfg.unit, cfg.interval, symbol)
            assert_chunk_membership(
                chunk.df["datetime"], fd, ld, cfg.unit, cfg.interval, symbol
            )
            part_names = self._stage_month_parts(staging, chunk.df, key, symbol)
            staging.complete_month(
                key,
                part_names,
                len(chunk.df),
                chunk.last_bar_status,
                ld,
                chunk.df["datetime"].max().isoformat(),
            )
            bars_so_far += len(chunk.df)
            logger.info(
                "  [%s] month %d/%d (%s): +%d bars (%d total, %.0fs)",
                symbol,
                i,
                len(chunks),
                key,
                len(chunk.df),
                bars_so_far,
                time.monotonic() - t0,
            )
        if skipped:
            logger.info("  [%s] resumed with %d months already staged", symbol, skipped)

        # D7: the before/after comparison is unconditional on the full path.
        try:
            underlying_after = underlying_of(fetch_details_strict(self._auth, symbol))
        except DetailsUnavailable as e:
            logger.error("  [%s] %s", symbol, e)
            return SymbolOutcome("skipped-details", error=True)
        if underlying_after != underlying_before:
            logger.warning(
                "  [%s] rolled during download (%s -> %s); will retry next run",
                symbol,
                underlying_before,
                underlying_after,
            )
            staging.wipe()
            return SymbolOutcome("skipped-roll")

        try:
            bars, last_ts_new, n_bars = self._assemble_staged(staging, symbol)
        except ValidationError:
            # Corrupt staged snapshot (stale/damaged parts) — wipe so the
            # next run re-fetches cleanly rather than resuming bad parts.
            staging.wipe()
            raise
        try:
            return self._publish_snapshot(
                symbol, staging, bars, last_ts_new, n_bars, has_store,
                force=force, force_empty=force_empty,
                underlying=underlying_after, sidecar=sidecar,
            )
        except ValidationError as e:
            # Refusals (D5/D13) keep the previous store and record last_refusal.
            staging.wipe()
            refusal_sidecar(
                storage,
                symbol,
                config=cfg,
                reason=str(e),
                underlying_observed=underlying_after,
                previous=sidecar,
                store_described=sidecar is not None
                and has_store
                and not sidecar.mixed_tail,
            )
            return SymbolOutcome("refused", error=True)

    def _stage_month_parts(
        self, staging: StagingArea, df: pd.DataFrame, month_key: str, symbol: str
    ) -> list[str]:
        """Write one chunk's staged parts; return manifest part names (D9/D12)."""
        storage = self._storage
        if not staging.partitioned:
            name = f"part-{month_key}.parquet"
            write_parquet_atomic(
                df,
                staging.parts / name,
                index=storage.datetime_index,
                compression=storage.compression,
            )
            return [name]
        # Partitioned: file bars by their own stamp into the staged canonical
        # tree — never filtered to the chunk's calendar month (D12). The
        # on-disk layout must match save()/append() byte-for-byte (datetime
        # as index when datetime_index=True) — the staged tree becomes the
        # canonical verbatim and load() concats it with appended parts.
        names: list[str] = []
        for relpath, group in storage.partition_groups(symbol, df):
            part = staging.parts / relpath
            if part.exists():
                # ParquetFile-based read: hive-key columns must never leak
                # into the merge and be persisted (review 2, CRITICAL).
                existing = read_partition_file(part)
                if isinstance(existing.index, pd.DatetimeIndex):
                    existing = existing.reset_index(names=["datetime"])
                group = (
                    pd.concat([existing, group], ignore_index=True)
                    .drop_duplicates(subset=["datetime"], keep="last")
                    .sort_values("datetime")
                    .reset_index(drop=True)
                )
            if storage.datetime_index:
                group = group.set_index("datetime")
            write_parquet_atomic(
                group,
                part,
                index=storage.datetime_index,
                compression=storage.compression,
            )
            names.append(relpath.as_posix())
        return names

    def _assemble_staged(
        self, staging: StagingArea, symbol: str
    ) -> tuple[pd.DataFrame | None, datetime | None, int]:
        """Assemble+prepare the staged snapshot for validation/publish.

        Returns ``(df, newest_stamp, bar_count)`` — ``df`` is only populated
        for the single-file layout (partitioned publishes the staged tree
        itself). Applies the D14 newest-bar rule: the single newest bar of
        the whole download is persisted only when the API reported it
        Closed (missing -> drop).
        """
        manifest = staging.manifest
        # Newest-bar status comes from the last non-empty completed month —
        # manifest-tracked, so it survives staging reuse after a crash.
        non_empty = sorted(
            k for k, m in manifest.months.items() if m.get("done") and m.get("bars")
        )
        newest_status = (
            manifest.months[non_empty[-1]].get("last_bar_status") if non_empty else None
        )
        # The newest bar's stamp, recorded at fetch time — the partitioned
        # drop below only fires while the partition tail still IS this bar,
        # so a crash+resume can never apply the drop twice.
        newest_stamp = (
            manifest.months[non_empty[-1]].get("last_bar_stamp") if non_empty else None
        )
        if not staging.partitioned:
            part_names = [
                manifest.months[k]["part"][0] for k in non_empty
            ]
            frames = [pd.read_parquet(staging.parts / name) for name in part_names]
            df = (
                pd.concat(frames, ignore_index=True)
                if frames
                else pd.DataFrame(columns=_OUTPUT_COLUMNS)
            )
            if "datetime" not in df.columns and isinstance(df.index, pd.DatetimeIndex):
                df = df.reset_index(names=["datetime"])
            df = (
                df.drop_duplicates(subset=["datetime"], keep="last")
                .sort_values("datetime")
                .reset_index(drop=True)
            )
            if len(df) and not df["datetime"].is_monotonic_increasing:
                raise ValidationError(
                    f"{symbol}: assembled timestamps not strictly increasing"
                )
            if len(df) and newest_status != "Closed":
                logger.info(
                    "  [%s] newest bar status %r — not persisting (D14)",
                    symbol,
                    newest_status,
                )
                df = df.iloc[:-1]
            last_ts = df["datetime"].max().to_pydatetime() if len(df) else None
            return df, last_ts, len(df)

        # Partitioned: validate each staged part; the newest bar lives in the
        # last partition (bars are filed by their own stamp, D12).
        part_files = sorted(staging.parts.rglob("*.parquet"))
        stats: dict[Path, tuple[int, pd.Timestamp | None]] = {}
        for part in part_files:
            frame = read_partition_file(part)
            col = (
                frame.index
                if isinstance(frame.index, pd.DatetimeIndex)
                else frame["datetime"]
            )
            if not col.is_monotonic_increasing or col.duplicated().any():
                raise ValidationError(
                    f"{symbol}: staged partition {part.name} not strictly increasing"
                )
            stats[part] = (len(frame), col.max() if len(frame) else None)
        total = sum(n for n, _ in stats.values())
        if total and newest_status != "Closed" and part_files:
            last_part = part_files[-1]
            frame = read_partition_file(last_part)
            col = (
                frame.index
                if isinstance(frame.index, pd.DatetimeIndex)
                else frame["datetime"]
            )
            on_disk_newest = col.max() if len(frame) else None
            already_dropped = (
                on_disk_newest is None
                or (
                    newest_stamp is not None
                    and on_disk_newest.isoformat() != newest_stamp
                )
            )
            if already_dropped:
                # A crashed run already removed the recorded newest bar —
                # do not eat into the partition tail a second time.
                pass
            else:
                logger.info(
                    "  [%s] newest bar status %r — not persisting (D14)",
                    symbol,
                    newest_status,
                )
                trimmed = frame.iloc[:-1]
                if len(trimmed):
                    write_parquet_atomic(
                        trimmed,
                        last_part,
                        index=self._storage.datetime_index,
                        compression=self._storage.compression,
                    )
                else:
                    # The partition held only the newest bar — drop the file
                    # rather than publish a 0-row parquet into canonical.
                    last_part.unlink()
                col = (
                    trimmed.index
                    if isinstance(trimmed.index, pd.DatetimeIndex)
                    else trimmed["datetime"]
                )
                stats[last_part] = (len(trimmed), col.max() if len(trimmed) else None)
                total -= 1
        last_ts = max(
            (ts for _, ts in stats.values() if ts is not None), default=None
        )
        last_ts = last_ts.to_pydatetime() if last_ts is not None else None
        return None, last_ts, total

    def _publish_snapshot(
        self,
        symbol: str,
        staging: StagingArea,
        bars: pd.DataFrame | None,
        last_ts_new: datetime | None,
        n_bars: int,
        has_store: bool,
        *,
        force: bool,
        force_empty: bool,
        underlying: str | None,
        sidecar: Sidecar | None,
    ) -> SymbolOutcome:
        """Validate (D13/D5), mark completed, swap, sidecar, prune archives."""
        storage = self._storage
        cfg = self.config

        # D5: never replace a non-empty store with an empty snapshot — and a
        # zero-bar snapshot is an error even with no prior store.
        if n_bars == 0:
            if not force_empty:
                raise ValidationError(
                    f"{symbol}: download produced a zero-bar snapshot; refusing "
                    "to publish (--force-empty clears the store deliberately)"
                )
            return self._clear_store(symbol, staging, underlying, sidecar)

        # D13 comparisons against the previous store (skipped for force/torn).
        if has_store and not force:
            old_count = storage.bar_count(symbol)
            old_last = storage.get_last_timestamp(symbol)
            if old_count is not None and n_bars < 0.9 * old_count:
                raise ValidationError(
                    f"{symbol}: new snapshot has {n_bars} bars < 90% of the "
                    f"current {old_count} — refusing replacement (--force to "
                    "override; shrinking start_date legitimately shrinks "
                    "coverage)"
                )
            if (
                old_last is not None
                and last_ts_new is not None
                and last_ts_new < old_last
            ):
                raise ValidationError(
                    f"{symbol}: new snapshot's last stamp {last_ts_new} predates "
                    f"the store's {old_last} — refusing replacement (--force "
                    "to override)"
                )

        staging.mark_completed()

        if staging.partitioned:
            canonical = storage.canonical_path(symbol)
            archive = swap_staging_to_canonical(
                Path(cfg.data_dir), staging.store_folder, canonical, staging.parts
            )
            staging.cleanup_after_publish()
        else:
            canonical = storage.canonical_path(symbol)
            archive = publish_single_file(
                _prepare_dataframe(bars, storage.datetime_index),
                canonical,
                index=storage.datetime_index,
                compression=storage.compression,
                store_safe=staging.store_folder,
                keep=cfg.archive_retention,
            )
            staging.cleanup_after_publish()

        publish_sidecar(
            storage,
            symbol,
            config=cfg,
            underlying=underlying,
            full=True,
            previous=sidecar,
        )
        prune_archives(Path(cfg.data_dir), staging.store_folder, cfg.archive_retention)
        logger.info(
            "  [%s] published snapshot: %d bars, first %s, last %s%s",
            symbol,
            n_bars,
            (bars["datetime"].min() if bars is not None and len(bars) else "—"),
            last_ts_new,
            f" (archived -> {archive})" if archive else "",
        )
        return SymbolOutcome("replaced", archive=archive, bars=n_bars)

    def _clear_store(
        self,
        symbol: str,
        staging: StagingArea,
        underlying: str | None,
        sidecar: Sidecar | None,
    ) -> SymbolOutcome:
        """``--force-empty``: archive then REMOVE the canonical store (D5)."""
        storage = self._storage
        cfg = self.config
        canonical = storage.canonical_path(symbol)
        archive = None
        keep = cfg.archive_retention
        if staging.partitioned:
            if canonical.exists():
                if keep > 0:
                    archive = archive_dir(Path(cfg.data_dir), staging.store_folder)
                    archive.parent.mkdir(parents=True, exist_ok=True)
                    rename_with_retry(canonical, archive, what="canonical store")
                else:
                    shutil.rmtree(canonical)
            staging.wipe()
        else:
            if keep > 0:
                archive = archive_canonical_file(canonical, staging.store_folder)
            unlink_with_retry(canonical, what="canonical store")
            staging.wipe()
        # A clear still honors archive_retention (keep=0 keeps nothing —
        # including any archives from earlier publishes).
        prune_archives(Path(cfg.data_dir), staging.store_folder, keep)

        cleared = sidecar or Sidecar(symbol=symbol, interval=cfg.interval, unit=cfg.unit)
        cleared.cleared = True
        cleared.underlying = underlying
        cleared.generation_status = "known" if underlying else "unknown"
        cleared.last_refusal = None
        cleared.mixed_tail = False
        write_sidecar(storage, cleared)
        logger.warning(
            "  [%s] empty snapshot accepted via --force-empty: canonical store "
            "removed%s — remove the symbol from config to stop re-attempts",
            symbol,
            f" (archived -> {archive})" if archive else "",
        )
        return SymbolOutcome("cleared", archive=archive)

    # ------------------------------------------------------------------
    # Incremental path (D15)
    # ------------------------------------------------------------------

    def _download_incremental(
        self,
        symbol: str,
        underlying_before: str | None,
        last_ts: datetime,
        sidecar: Sidecar | None,
    ) -> SymbolOutcome:
        """Walk forward from the last stored bar, appending per partition."""
        storage = self._storage
        cfg = self.config
        start = subtract_bar_interval(last_ts, cfg.unit, cfg.interval)
        now = _utcnow()
        chunks = list(iter_month_chunks(start, now))
        t0 = time.monotonic()
        appended = 0
        appended_any = False
        pending: pd.DataFrame | None = None
        pending_status: str | None = None

        logger.info("  [%s] incremental from %s...", symbol, start.strftime("%Y-%m-%d %H:%M"))
        try:
            for fd, ld in chunks:
                result = self._fetch_chunk(symbol, fd, ld)
                time.sleep(cfg.rate_limit_delay)
                if isinstance(result, EmptyChunk):
                    continue
                df = result.df
                assert_chunk_cap(len(df), fd, ld, cfg.unit, cfg.interval, symbol)
                assert_chunk_membership(df["datetime"], fd, ld, cfg.unit, cfg.interval, symbol)
                newest = df.iloc[[-1]]
                rest = df.iloc[:-1]
                if pending is not None:
                    rest = pd.concat([pending, rest], ignore_index=True)
                if not rest.empty:
                    storage.append(symbol, rest)
                    appended_any = True
                    appended += len(rest)
                pending, pending_status = newest, result.last_bar_status

            # D14: the single newest bar of the whole download is persisted only
            # when Closed; missing status drops it (conservative, as before).
            if pending is not None and pending_status == "Closed":
                storage.append(symbol, pending)
                appended_any = True
                appended += 1
            elif pending is not None:
                logger.info(
                    "  [%s] newest bar status %r — not persisting (D14)",
                    symbol,
                    pending_status,
                )
        except Exception:
            # The walk died after bars were already published to canonical.
            # If the underlying flipped mid-walk the appended tail is
            # contaminated — flag it now, or exports would ship a mixed
            # store until the next download run heals it.
            if appended_any:
                try:
                    ua = underlying_of(fetch_details_strict(self._auth, symbol))
                except Exception:
                    ua = None  # can't tell — next download run self-heals
                if ua is not None and ua != underlying_before:
                    logger.warning(
                        "  [%s] walk failed after appends and underlying "
                        "flipped (%s -> %s): flagging mixed_tail",
                        symbol, underlying_before, ua,
                    )
                    mixed_tail_sidecar(storage, symbol, config=cfg, previous=sidecar)
            raise
        if appended:
            logger.info("  [%s] appended %d bars (%.0fs)", symbol, appended, time.monotonic() - t0)

        # D7: the post-walk comparison is unconditional — the appended tail is
        # already published, so a flip triggers the pinned same-run remedy.
        try:
            underlying_after = underlying_of(fetch_details_strict(self._auth, symbol))
        except DetailsUnavailable as e:
            logger.error("  [%s] %s", symbol, e)
            return SymbolOutcome("skipped-details", error=True)
        if underlying_after == underlying_before:
            publish_sidecar(
                storage,
                symbol,
                config=cfg,
                underlying=underlying_after,
                full=False,
                previous=sidecar,
            )
            if not appended_any:
                logger.info("  [%s] already up to date", symbol)
            return SymbolOutcome(
                "appended" if appended_any else "unchanged", bars=appended
            )

        logger.warning(
            "  [%s] generation changed mid-walk (%s -> %s): appended tail is "
            "mixed-generation — flagging and running immediate full replacement",
            symbol,
            underlying_before,
            underlying_after,
        )
        if appended_any:
            sidecar = mixed_tail_sidecar(storage, symbol, config=cfg, previous=sidecar)
        try:
            outcome = self._download_full(
                symbol,
                underlying_after,
                sidecar,
                store_present=True,
                has_store=True,
                force=False,
                force_empty=False,
            )
        except DownloadError as e:
            if not appended_any:
                raise  # uncontaminated store — report the failure as-is
            # The store is contaminated and the remedy failed: pinned
            # composite outcome for failure of any kind.
            logger.error("  [%s] mixed-tail remedy failed: %s", symbol, e)
            return SymbolOutcome("mixed-tail-incomplete", error=True)
        if not appended_any:
            return outcome  # uncontaminated store; report the full's own outcome
        if outcome.label == "replaced":
            return SymbolOutcome(
                "mixed-tail-replaced", archive=outcome.archive, bars=outcome.bars
            )
        return SymbolOutcome("mixed-tail-incomplete", error=outcome.error)

    # ------------------------------------------------------------------
    # Fetch pipeline (D2, D3, D12, D16)
    # ------------------------------------------------------------------

    def _fetch_chunk(self, symbol: str, firstdate: datetime, lastdate: datetime) -> Chunk | EmptyChunk:
        """Fetch one month chunk: strict request -> EmptyChunk or normalized bars."""
        data = self._api_request(symbol, firstdate, lastdate)
        bars = data.get("Bars") if isinstance(data, dict) else None
        if bars is None:
            raise ApiRequestError(
                f"{symbol}: response for {firstdate}..{lastdate} has no 'Bars' field"
            )
        if not isinstance(bars, list) or any(
            not isinstance(b, dict) or "TimeStamp" not in b for b in bars
        ):
            # Schema drift inside the payload — hard failure, not a silent
            # empty or a KeyError crash (D3).
            raise ApiRequestError(
                f"{symbol}: malformed 'Bars' payload for {firstdate}..{lastdate}"
            )
        if not bars:
            return EmptyChunk()  # legitimate empty — never an error (D16)
        # Attribute the status to the max-stamp bar, not the raw last element —
        # API ordering is chronological in practice but not contractually.
        last_status = max(
            bars, key=lambda b: b.get("TimeStamp", "")
        ).get("BarStatus")
        df = self._bars_to_dataframe(bars)
        return Chunk(df=df, last_bar_status=last_status)

    def _api_request(
        self,
        symbol: str,
        firstdate: datetime,
        lastdate: datetime,
        retry: int = 0,
    ) -> dict[str, Any]:
        """Make an API request with retry logic; failures raise ApiRequestError."""
        url = f"{self.BASE_URL}/marketdata/barcharts/{symbol}"
        params = {
            "interval": self.config.interval,
            "unit": self.config.unit,
            "firstdate": firstdate.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "lastdate": lastdate.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        headers = {
            "Authorization": f"Bearer {self._auth.get_access_token()}",
            "Content-Type": "application/json",
        }

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=60)

            if resp.status_code == 429:
                if retry >= self.config.max_retries:
                    raise ApiRequestError(
                        f"{symbol}: rate limited after {self.config.max_retries} retries"
                    )
                wait = retry_after_seconds(resp)
                logger.warning("Rate limited, waiting %ds...", wait)
                time.sleep(wait)
                return self._api_request(symbol, firstdate, lastdate, retry + 1)

            if resp.status_code == 401:
                if retry >= self.config.max_retries or retry > 0:
                    raise AuthenticationError(
                        f"Authentication failed for {symbol}: "
                        f"access token rejected by TradeStation API"
                    )
                logger.info("Token expired, refreshing...")
                self._auth.invalidate()
                return self._api_request(symbol, firstdate, lastdate, retry + 1)

            if 400 <= resp.status_code < 500:
                # Permanent client error — fail fast, do not burn retries.
                raise ApiRequestError(
                    f"{symbol}: request rejected with {resp.status_code}: "
                    f"{resp.text[:200]}"
                )
            resp.raise_for_status()  # 5xx -> HTTPError -> retried below
            try:
                return resp.json()
            except ValueError as e:
                raise ApiRequestError(f"{symbol}: invalid JSON response: {e}") from e

        except ApiRequestError:
            raise
        except requests.exceptions.RequestException as e:
            if retry < self.config.max_retries:
                wait = 2 ** retry
                logger.warning("Request failed: %s. Retrying in %ds...", e, wait)
                time.sleep(wait)
                return self._api_request(symbol, firstdate, lastdate, retry + 1)
            raise ApiRequestError(
                f"{symbol}: request failed after {self.config.max_retries} retries: {e}"
            ) from e

    @staticmethod
    def _bars_to_dataframe(bars: list[dict]) -> pd.DataFrame:
        """Normalize API bars to the fixed 12-column output schema (D12).

        Absent columns are materialized with their fixed dtype (float64 for
        OHLC, Int64 for counts) so every staged chunk has identical schema.
        """
        if not bars:
            return pd.DataFrame(columns=_OUTPUT_COLUMNS)

        df = pd.DataFrame(bars)
        df["TimeStamp"] = pd.to_datetime(df["TimeStamp"])
        if df["TimeStamp"].dt.tz is not None:
            df["TimeStamp"] = df["TimeStamp"].dt.tz_convert(None)
        df = df.rename(columns=_COLUMN_MAP)

        out = pd.DataFrame({"datetime": df["datetime"].dt.as_unit("ns")})
        for col in _FLOAT_COLUMNS:
            out[col] = (
                pd.to_numeric(df[col], errors="coerce").astype("float64")
                if col in df.columns
                else pd.Series(pd.NA, index=df.index, dtype="float64")
            )
        for col in _INT_COLUMNS:
            out[col] = (
                pd.to_numeric(df[col], errors="coerce").astype("Int64")
                if col in df.columns
                else pd.Series(pd.NA, index=df.index, dtype="Int64")
            )
        # Dedupe on input (response) order before sorting — a stable sort of
        # equal stamps would make the keep="last" winner nondeterministic.
        out = out.drop_duplicates(subset=["datetime"], keep="last").sort_values("datetime")
        return out.reset_index(drop=True)

    # ------------------------------------------------------------------
    # Logging
    # ------------------------------------------------------------------

    def _log_start(self, symbols: list[str], incremental: bool) -> None:
        formats = ", ".join(fmt.value for fmt in self.config.output_formats)
        logger.info("")
        logger.info("#" * 60)
        logger.info("Starting download: %d symbols", len(symbols))
        logger.info("Data directory: %s", Path(self.config.data_dir).absolute())
        logger.info("Output formats: %s", formats)
        logger.info("Storage format: %s", self.config.storage_format.value)
        logger.info("Compression: %s", self.config.compression.value)
        logger.info("Incremental: %s", incremental)
        logger.info("Parallel workers: %d", self.config.max_workers)
        logger.info("#" * 60)

    def _log_summary(self) -> None:
        logger.info("")
        logger.info("=" * 60)
        logger.info("DOWNLOAD COMPLETE")
        logger.info(
            "Processed: %d | Skipped: %d | Errors: %d | Export errors: %d",
            self._stats.symbols_processed,
            self._stats.symbols_skipped,
            self._stats.errors,
            self._stats.export_errors,
        )
        for symbol, outcome in self._stats.outcomes.items():
            archive = self._stats.archives.get(symbol)
            logger.info(
                "  %-12s %s%s", symbol, outcome, f" | archive: {archive}" if archive else ""
            )
        logger.info(
            "Bars downloaded: %d | Time: %s",
            self._stats.bars_downloaded,
            self._stats.elapsed,
        )
        if self._stats.failed_symbols:
            logger.info("Failed: %s", ", ".join(self._stats.failed_symbols))
        logger.info("=" * 60)
