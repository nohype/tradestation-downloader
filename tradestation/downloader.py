"""
TradeStation market data downloader.
"""

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

import pandas as pd
import requests

from .auth import AuthenticationError, TradeStationAuth
from .config import ConfigurationError
from .models import DownloadConfig, OutputFormat, validate_symbol
from .storage import create_storage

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


@dataclass
class DownloadStats:
    """Statistics for a download session."""

    symbols_processed: int = 0
    symbols_skipped: int = 0
    bars_downloaded: int = 0
    errors: int = 0
    export_errors: int = 0
    failed_symbols: list[str] = field(default_factory=list)
    start_time: datetime | None = None
    end_time: datetime | None = None

    @property
    def elapsed(self) -> timedelta:
        if not self.start_time:
            return timedelta(0)
        return (self.end_time or datetime.now()) - self.start_time


class TradeStationDownloader:
    """
    Downloads historical market data from TradeStation API.

    Features:
    - Automatic token refresh
    - Rate limiting with exponential backoff
    - Incremental updates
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

    @property
    def stats(self) -> DownloadStats:
        return self._stats

    def download_all(
        self,
        symbols: list[str] | None = None,
        incremental: bool = True,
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

        max_workers = self.config.max_workers

        if max_workers <= 1:
            # Sequential download (original behavior)
            self._download_sequential(symbols, incremental)
        else:
            # Parallel download
            self._download_parallel(symbols, incremental, max_workers)

        # Export to requested plain-text formats after the Parquet download is complete.
        if wants_plain_text:
            self._export_to_plain_text(symbols)

        self._stats.end_time = datetime.now()
        self._log_summary()
        return self._stats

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
    ) -> None:
        """Download symbols sequentially."""
        for i, symbol in enumerate(symbols, 1):
            logger.info("[%d/%d] Processing %s...", i, len(symbols), symbol)
            try:
                self.download_symbol(symbol, incremental)
            except Exception as e:
                logger.error("Error processing %s: %s", symbol, e)
                with self._stats_lock:
                    self._stats.errors += 1
                    self._stats.failed_symbols.append(symbol)

            if i < len(symbols):
                time.sleep(0.2)

    def _download_parallel(
        self,
        symbols: list[str],
        incremental: bool,
        max_workers: int,
    ) -> None:
        """Download symbols in parallel using ThreadPoolExecutor."""
        total = len(symbols)

        logger.info("Using %d parallel workers", max_workers)

        def download_one(symbol: str) -> str:
            try:
                self.download_symbol(symbol, incremental)
            except Exception as e:
                logger.error("Error processing %s: %s", symbol, e)
                with self._stats_lock:
                    self._stats.errors += 1
                    self._stats.failed_symbols.append(symbol)
            return symbol

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {executor.submit(download_one, sym): sym for sym in symbols}

            for completed, future in enumerate(as_completed(futures), start=1):
                symbol = future.result()
                logger.info("[%d/%d] Completed %s", completed, total, symbol)

    def _get_download_start(self, symbol: str, incremental: bool) -> tuple[datetime, bool]:
        """
        Determine effective start date for downloading.

        Returns (start_date, has_existing_data).
        """
        config_start = datetime.strptime(self.config.start_date, "%Y-%m-%d")

        if not incremental:
            return config_start, False

        last_timestamp = self._storage.get_last_timestamp(symbol)
        if last_timestamp is None:
            return config_start, False

        logger.info("  [%s] Existing data up to %s", symbol, last_timestamp)
        return last_timestamp, True  # Re-fetch last bar to ensure completeness

    def download_symbol(self, symbol: str, incremental: bool = True) -> None:
        """Download data for a single symbol."""
        validate_symbol(symbol)
        start_date, has_existing = self._get_download_start(symbol, incremental)

        logger.info(
            "  [%s] Downloading from %s...",
            symbol,
            start_date.strftime("%Y-%m-%d %H:%M:%S"),
        )
        new_df = self._fetch_bars(symbol, start_date)

        if new_df.empty and not has_existing:
            logger.warning("  [%s] No data retrieved", symbol)
            with self._stats_lock:
                self._stats.errors += 1
                self._stats.failed_symbols.append(symbol)
            return

        if new_df.empty:
            logger.info("  [%s] Already up to date", symbol)
            with self._stats_lock:
                self._stats.symbols_processed += 1
            return

        # Append to Parquet storage (canonical source of truth)
        self._storage.append(symbol, new_df)

        with self._stats_lock:
            self._stats.symbols_processed += 1
            self._stats.bars_downloaded += len(new_df)
        logger.info("  [%s] Added %d bars", symbol, len(new_df))

    def _calc_barsback(self, start_date: datetime, end_date: datetime) -> int:
        """Calculate optimal bars to request based on time gap (1-min bars)."""
        minutes_gap = int((end_date - start_date).total_seconds() / 60)
        return max(1, min(minutes_gap, self.config.max_bars_per_request))

    def _fetch_bars(self, symbol: str, start_date: datetime) -> pd.DataFrame:
        """Fetch all bars for a symbol from start_date to now."""
        all_bars = []
        current_end = datetime.now(UTC).replace(tzinfo=None)
        batch_num = 0

        while current_end > start_date:
            barsback = self._calc_barsback(start_date, current_end)
            data = self._api_request(symbol, current_end, barsback=barsback)
            if not data or "Bars" not in data or not data["Bars"]:
                break

            bars = data["Bars"]
            all_bars.extend(bars)
            batch_num += 1

            oldest = pd.to_datetime(bars[0]["TimeStamp"]).replace(tzinfo=None)
            newest = pd.to_datetime(bars[-1]["TimeStamp"]).replace(tzinfo=None)
            logger.info(
                "  [%s] Batch %d: %d bars (%s to %s)",
                symbol,
                batch_num,
                len(bars),
                oldest.date(),
                newest.date(),
            )

            if oldest <= start_date:
                break

            current_end = oldest - timedelta(minutes=1)
            time.sleep(self.config.rate_limit_delay)

        df = self._bars_to_dataframe(all_bars, start_date)
        return df.iloc[:-1] if len(df) > 0 else df  # Drop last (incomplete) bar

    def _api_request(
        self,
        symbol: str,
        last_date: datetime,
        barsback: int | None = None,
        retry: int = 0,
    ) -> dict[str, Any] | None:
        """Make API request with retry logic."""
        url = f"{self.BASE_URL}/marketdata/barcharts/{symbol}"
        params = {
            "interval": self.config.interval,
            "unit": self.config.unit,
            "barsback": barsback or self.config.max_bars_per_request,
            "lastdate": last_date.strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        headers = {
            "Authorization": f"Bearer {self._auth.get_access_token()}",
            "Content-Type": "application/json",
        }

        try:
            resp = requests.get(url, headers=headers, params=params, timeout=60)

            if resp.status_code == 429:
                if retry >= self.config.max_retries:
                    logger.error("Rate limited after %d retries", self.config.max_retries)
                    return None
                wait = int(resp.headers.get("Retry-After", 60))
                logger.warning("Rate limited, waiting %ds...", wait)
                time.sleep(wait)
                return self._api_request(symbol, last_date, barsback, retry + 1)

            if resp.status_code == 401:
                if retry >= self.config.max_retries or retry > 0:
                    raise AuthenticationError(
                        f"Authentication failed for {symbol}: "
                        f"access token rejected by TradeStation API"
                    )
                logger.info("Token expired, refreshing...")
                self._auth.invalidate()
                return self._api_request(symbol, last_date, barsback, retry + 1)

            resp.raise_for_status()
            return resp.json()

        except requests.exceptions.RequestException as e:
            if retry < self.config.max_retries:
                wait = 2 ** retry
                logger.warning("Request failed: %s. Retrying in %ds...", e, wait)
                time.sleep(wait)
                return self._api_request(symbol, last_date, barsback, retry + 1)
            logger.error("Request failed after %d retries: %s", self.config.max_retries, e)
            return None

    @staticmethod
    def _bars_to_dataframe(bars: list[dict], start_date: datetime) -> pd.DataFrame:
        """Convert API bars to DataFrame."""
        if not bars:
            return pd.DataFrame(columns=_OUTPUT_COLUMNS)

        df = pd.DataFrame(bars)
        df["TimeStamp"] = pd.to_datetime(df["TimeStamp"])
        if df["TimeStamp"].dt.tz is not None:
            df["TimeStamp"] = df["TimeStamp"].dt.tz_convert(None)

        df = df.rename(columns=_COLUMN_MAP)
        df = df[[c for c in _OUTPUT_COLUMNS if c in df.columns]]

        # Convert OHLCV to numeric types
        numeric_cols = [
            "open", "high", "low", "close", "volume",
            "up_volume", "down_volume", "up_ticks", "down_ticks",
            "open_interest", "total_ticks",
        ]
        for col in numeric_cols:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
                if col in ("open_interest", "total_ticks"):
                    df[col] = df[col].astype("Int64")

        df = df.sort_values("datetime").drop_duplicates(subset=["datetime"], keep="last")
        df = df[df["datetime"] >= start_date]
        return df.reset_index(drop=True)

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
            "Processed: %d | Skipped: %d | Errors: %d",
            self._stats.symbols_processed,
            self._stats.symbols_skipped,
            self._stats.errors,
        )
        logger.info(
            "Bars downloaded: %d | Time: %s",
            self._stats.bars_downloaded,
            self._stats.elapsed,
        )
        if self._stats.failed_symbols:
            logger.info("Failed: %s", ", ".join(self._stats.failed_symbols))
        logger.info("=" * 60)
