"""Behaviour specification for interval-keyed storage CLI rules (plan 3.6-3.8).

- CSV / TS-CSV are rejected when (interval, unit) != (1, Minute), checked after
  the --interval override and before TradeStationDownloader is constructed (3.6)
- run_metadata and run_export_csv pin create_storage(interval=1) so they always
  read the base 1-minute store (3.7)
- unit validation: VALID_UNITS = {Minute, Daily, Weekly, Monthly}; ConfigurationError
  in config.py, ValueError in DownloadConfig.__post_init__ (3.8)

No API calls: TradeStationDownloader and TradeStationAuth are monkeypatched to
raise, so any construction means the guard under test did not run.
"""

import argparse
from unittest.mock import MagicMock, patch

import pytest

from tradestation.cli import run_download
from tradestation.config import ConfigurationError, _parse_config
from tradestation.models import DownloadConfig, OutputFormat

BASE_CONFIG = {
    "tradestation": {
        "client_id": "client_id",
        "client_secret": "client_secret",
        "refresh_token": "refresh_token",
    }
}


def _args(**overrides):
    """argparse Namespace with every download flag at its default (session flags included)."""
    defaults = {
        "config": "config.yaml",
        "list_symbols": False,
        "list_categories": False,
        "metadata": False,
        "export_csv": False,
        "export_ts_csv": False,
        "rollcheck": False,
        "roll_days": 6,
        "symbols": None,
        "category": None,
        "all_categories": False,
        "full": False,
        "storage_format": None,
        "compression": None,
        "parquet": False,
        "csv_output": False,
        "ts_csv_output": False,
        "ts_csv_time_basis": None,
        "interval": None,
        "no_datetime_index": False,
        "workers": 4,
        "verbose": False,
        "session_file": None,
        "session_start": None,
        "session_end": None,
        "session_days": None,
        "session_bar_minutes": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_config(**overrides):
    """DownloadConfig with sensible defaults (same shape as tests/test_session_config_cli.py)."""
    defaults = {
        "client_id": "client_id",
        "client_secret": "client_secret",
        "refresh_token": "refresh_token",
        "symbols": [],
        "categories": [],
    }
    defaults.update(overrides)
    return DownloadConfig(**defaults)


def _fail_on_api(*_args, **_kwargs):
    raise AssertionError("API-touching object must not be constructed")


# ---------------------------------------------------------------------------
# (a) 3.6: plain-text outputs rejected when interval != 1
# ---------------------------------------------------------------------------


class TestPlainTextRejectedWithInterval:
    """--csv / --ts-csv / config output_formats with interval 5 -> 1 before the downloader."""

    @pytest.mark.parametrize(
        "flag_overrides",
        [
            pytest.param({"csv_output": True}, id="csv"),
            pytest.param({"ts_csv_output": True}, id="ts-csv"),
        ],
    )
    def test_interval_5_with_plaintext_flag_returns_1(self, flag_overrides):
        config = _make_config(symbols=["@ES"])
        args = _args(interval=5, **flag_overrides)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.side_effect = _fail_on_api

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_config_csv_output_with_config_interval_5_returns_1(self):
        """output_formats: [csv] in config.yaml is rejected the same way as --csv."""
        config = _make_config(
            symbols=["@ES"], interval=5, output_formats=[OutputFormat.CSV]
        )
        args = _args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.side_effect = _fail_on_api

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_unit_daily_interval_1_with_csv_flag_returns_1(self):
        """unit Daily + interval 1 + --csv is rejected before the downloader."""
        config = _make_config(symbols=["@ES"], unit="Daily")
        args = _args(csv_output=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.side_effect = _fail_on_api

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()


# ---------------------------------------------------------------------------
# (b) 3.6: interval 5 with Parquet output is accepted
# ---------------------------------------------------------------------------


class TestInterval5ParquetAccepted:
    def test_interval_5_parquet_only_runs_downloader(self):
        config = _make_config(symbols=["@ES"])
        args = _args(interval=5)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        mock_downloader.assert_called_once_with(config)
        assert config.interval == 5
        assert config.output_formats == [OutputFormat.PARQUET]


# ---------------------------------------------------------------------------
# (c) 3.7: run_metadata and run_export_csv pin create_storage(interval=1)
# ---------------------------------------------------------------------------


class TestBaseStorePinned:
    def test_run_metadata_creates_storage_with_interval_1(self, tmp_path):
        """metadata.json describes the 1-minute store, even with interval: 5 in config."""
        from tradestation.metadata import run_metadata

        config = _make_config(interval=5, data_dir=str(tmp_path))
        storage = MagicMock()
        storage.list_symbols.return_value = ["@ES_index_1"]

        with (
            patch("tradestation.metadata.load_config", return_value=config),
            patch("tradestation.metadata.create_storage", return_value=storage) as mock_create,
            patch("tradestation.metadata.TradeStationAuth", side_effect=_fail_on_api),
        ):
            result = run_metadata("config.yaml")

        assert result == 1  # auth patched to raise; storage kwargs already captured
        assert mock_create.call_args.kwargs.get("interval") == 1

    def test_run_export_csv_creates_storage_with_interval_1(self, tmp_path):
        """--export-csv reads the base store, even with interval: 5 in config."""
        from tradestation.csv_export import run_export_csv

        config = _make_config(interval=5, data_dir=str(tmp_path))
        storage = MagicMock()
        storage.list_symbols.return_value = ["@ES_index_1"]
        storage.load.return_value = None

        with patch(
            "tradestation.csv_export.create_storage", return_value=storage
        ) as mock_create:
            result = run_export_csv("config.yaml", config=config)

        assert result == 0
        assert mock_create.call_args.kwargs.get("interval") == 1


# ---------------------------------------------------------------------------
# (d) 3.8: unit validation (VALID_UNITS = Minute, Daily, Weekly, Monthly)
# ---------------------------------------------------------------------------


class TestUnitValidation:
    def test_unit_daily_accepted_by_config(self):
        config = _parse_config({**BASE_CONFIG, "unit": "Daily"})
        assert config.unit == "Daily"

    def test_unit_daily_accepted_by_download_config(self):
        config = _make_config(unit="Daily")
        assert config.unit == "Daily"

    def test_unit_hourly_rejected_by_config(self):
        with pytest.raises(ConfigurationError, match="(?i)unit"):
            _parse_config({**BASE_CONFIG, "unit": "Hourly"})

    def test_unit_hourly_rejected_by_download_config(self):
        with pytest.raises(ValueError, match="(?i)unit"):
            _make_config(unit="Hourly")
