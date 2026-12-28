"""Tests for the CLI download command."""

import argparse
import logging
from unittest.mock import patch

import pytest

from tradestation.cli import create_download_parser, run_download
from tradestation.config import ConfigurationError
from tradestation.models import (
    DEFAULT_SYMBOLS,
    DownloadConfig,
    OutputFormat,
    get_symbols_by_categories,
)


def _make_args(**overrides):
    """Build an argparse Namespace with sensible defaults."""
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
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_config(**overrides):
    """Build a DownloadConfig with sensible defaults."""
    defaults = {
        "client_id": "client_id",
        "client_secret": "client_secret",
        "refresh_token": "refresh_token",
        "symbols": [],
        "categories": [],
    }
    defaults.update(overrides)
    return DownloadConfig(**defaults)


class TestRunDownload:
    """Tests for run_download in the CLI."""

    def test_all_categories_expands_and_downloads(self):
        """--all-categories expands configured categories and calls download_all."""
        config = _make_config(categories=["index", "energy"])
        args = _make_args(all_categories=True)

        with (
            patch("tradestation.cli.load_config", return_value=config) as mock_load,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        mock_load.assert_called_once_with("config.yaml")
        assert config.symbols == get_symbols_by_categories(["index", "energy"])
        mock_downloader.assert_called_once_with(config)
        mock_downloader.return_value.download_all.assert_called_once_with(
            incremental=True, force=False, force_empty=False
        )

    def test_all_categories_empty_logs_error_and_returns(self, caplog):
        """--all-categories with no configured categories logs an error and exits."""
        config = _make_config(categories=[])
        args = _make_args(all_categories=True)

        with (
            caplog.at_level(logging.ERROR),
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 1
        assert "no categories are configured" in caplog.text
        mock_downloader.assert_not_called()

    def test_default_downloads_configured_symbols(self):
        """Default run downloads symbols already configured in the config."""
        config = _make_config(symbols=["@ES"])
        args = _make_args()

        with (
            patch("tradestation.cli.load_config", return_value=config) as mock_load,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        mock_load.assert_called_once_with("config.yaml")
        assert config.symbols == ["@ES"]
        mock_downloader.assert_called_once_with(config)
        mock_downloader.return_value.download_all.assert_called_once_with(
            incremental=True, force=False, force_empty=False
        )

    def test_default_no_symbols_logs_error_and_returns(self, caplog):
        """Default with no configured symbols logs an error and exits."""
        config = _make_config(symbols=[])
        args = _make_args()

        with (
            caplog.at_level(logging.ERROR),
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 1
        assert "No symbols are configured" in caplog.text
        mock_downloader.assert_not_called()

    def test_explicit_symbols_override_all_categories(self):
        """-s overrides --all-categories and uses the provided symbols."""
        config = _make_config(categories=["index", "energy"])
        args = _make_args(all_categories=True, symbols=["@NQ", "@CL"])

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        assert config.symbols == ["@NQ", "@CL"]
        mock_downloader.assert_called_once_with(config)
        mock_downloader.return_value.download_all.assert_called_once_with(
            incremental=True, force=False, force_empty=False
        )

    def test_category_override_all_categories(self):
        """--category overrides --all-categories and uses that category's symbols."""
        config = _make_config(categories=["index", "energy"])
        args = _make_args(all_categories=True, category="index")

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        assert config.symbols == DEFAULT_SYMBOLS["index"]
        mock_downloader.assert_called_once_with(config)
        mock_downloader.return_value.download_all.assert_called_once_with(
            incremental=True, force=False, force_empty=False
        )

    def test_use_continuous_default_fallback_flag_is_rejected(self):
        """The removed --use-continuous-default-fallback flag must not parse."""
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--use-continuous-default-fallback"])

    def test_run_download_does_not_set_fallback_attribute(self):
        """run_download must not create use_continuous_default_fallback on the config."""
        config = _make_config(symbols=["@RTY"])
        args = _make_args(use_continuous_default_fallback=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        assert not hasattr(config, "use_continuous_default_fallback")
        mock_downloader.assert_called_once_with(config)

    def test_download_config_has_no_fallback_attribute(self):
        """DownloadConfig no longer has a use_continuous_default_fallback field."""
        config = _make_config()
        assert not hasattr(config, "use_continuous_default_fallback")

    def test_all_categories_invalid_category_logs_error_and_returns(self, caplog):
        """--all-categories logs a config error and returns when a category is invalid."""
        valid = ", ".join(DEFAULT_SYMBOLS.keys())
        error_msg = f"Unknown category: 'indexx'. Valid categories: {valid}"
        args = _make_args(all_categories=True)

        with (
            caplog.at_level(logging.ERROR),
            patch("tradestation.cli.load_config", side_effect=ConfigurationError(error_msg)),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 1
        assert "Unknown category: 'indexx'" in caplog.text
        mock_downloader.assert_not_called()

    def test_export_ts_csv_flag_parsed(self):
        """--export-ts-csv sets export_ts_csv on the parsed namespace."""
        args = create_download_parser().parse_args(["--export-ts-csv"])
        assert args.export_ts_csv is True
        assert args.export_csv is False

    def test_export_ts_csv_routes_to_ts_export(self):
        """--export-ts-csv alone calls run_export_ts_csv and exits."""
        args = _make_args(export_ts_csv=True, symbols=["@ES"])

        with (
            patch("tradestation.csv_export.run_export_csv") as mock_csv,
            patch(
                "tradestation.csv_export.run_export_ts_csv", return_value=0
            ) as mock_ts,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 0
        mock_ts.assert_called_once_with("config.yaml", ["@ES"], time_basis=None)
        mock_csv.assert_not_called()
        mock_downloader.assert_not_called()

    def test_export_ts_csv_failure_returns_1(self):
        """A failing TS export propagates exit code 1."""
        args = _make_args(export_ts_csv=True)

        with patch(
            "tradestation.csv_export.run_export_ts_csv", return_value=1
        ):
            result = run_download(args)

        assert result == 1

    def test_both_export_flags_run_both_exports(self):
        """--export-csv and --export-ts-csv together run both exports."""
        args = _make_args(export_csv=True, export_ts_csv=True, symbols=["@ES"])

        with (
            patch(
                "tradestation.csv_export.run_export_csv", return_value=0
            ) as mock_csv,
            patch(
                "tradestation.csv_export.run_export_ts_csv", return_value=0
            ) as mock_ts,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 0
        mock_csv.assert_called_once_with("config.yaml", ["@ES"])
        mock_ts.assert_called_once_with("config.yaml", ["@ES"], time_basis=None)
        mock_downloader.assert_not_called()

    def test_both_export_flags_failure_still_runs_both(self):
        """When the CSV export fails, the TS export still runs and exit is 1."""
        args = _make_args(export_csv=True, export_ts_csv=True)

        with (
            patch(
                "tradestation.csv_export.run_export_csv", return_value=1
            ) as mock_csv,
            patch(
                "tradestation.csv_export.run_export_ts_csv", return_value=0
            ) as mock_ts,
        ):
            result = run_download(args)

        assert result == 1
        mock_csv.assert_called_once()
        mock_ts.assert_called_once()

    def test_interval_flag_overrides_config(self):
        """--interval overrides the interval from the config file."""
        config = _make_config(symbols=["@ES"], interval=1)
        args = _make_args(interval=5)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        assert config.interval == 5
        mock_downloader.assert_called_once_with(config)

    def test_interval_flag_default_uses_config(self):
        """Without --interval, config interval is preserved."""
        config = _make_config(symbols=["@ES"], interval=15)
        args = _make_args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        assert config.interval == 15

    def test_interval_flag_boundary_values(self):
        """--interval accepts the valid boundaries 1 and 1440."""
        assert create_download_parser().parse_args(["--interval", "1"]).interval == 1
        assert create_download_parser().parse_args(["--interval", "1440"]).interval == 1440

    def test_interval_flag_below_min_rejected(self):
        """--interval 0 is rejected by argparse."""
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--interval", "0"])

    def test_interval_flag_above_max_rejected(self):
        """--interval 1441 is rejected by argparse."""
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--interval", "1441"])

    def test_interval_flag_non_integer_rejected(self):
        """--interval abc is rejected by argparse."""
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--interval", "abc"])

    def test_no_output_format_flags_preserves_config(self):
        """Without output format flags, config.output_formats is preserved."""
        config = _make_config(
            symbols=["@ES"], output_formats=[OutputFormat.CSV, OutputFormat.TS_CSV]
        )
        args = _make_args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.output_formats == [OutputFormat.CSV, OutputFormat.TS_CSV]

    def test_parquet_flag_only(self):
        """--parquet sets config.output_formats to [PARQUET]."""
        config = _make_config(symbols=["@ES"])
        args = _make_args(parquet=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.output_formats == [OutputFormat.PARQUET]

    def test_csv_flag_only(self):
        """--csv sets config.output_formats to [CSV]."""
        config = _make_config(symbols=["@ES"])
        args = _make_args(csv_output=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.output_formats == [OutputFormat.CSV]

    def test_ts_csv_flag_only(self):
        """--ts-csv sets config.output_formats to [TS_CSV]."""
        config = _make_config(symbols=["@ES"])
        args = _make_args(ts_csv_output=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.output_formats == [OutputFormat.TS_CSV]

    def test_multiple_output_format_flags(self):
        """Multiple output format flags are all included."""
        config = _make_config(symbols=["@ES"])
        args = _make_args(parquet=True, csv_output=True, ts_csv_output=True)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.output_formats == [
            OutputFormat.PARQUET,
            OutputFormat.CSV,
            OutputFormat.TS_CSV,
        ]

    def test_default_config_output_formats_is_parquet(self):
        """A fresh DownloadConfig defaults output_formats to [PARQUET]."""
        config = _make_config(symbols=["@ES"])
        assert config.output_formats == [OutputFormat.PARQUET]

    def test_ts_csv_time_basis_flag_overrides_config(self):
        """--ts-csv-time-basis local overrides a config whose basis is UTC."""
        from tradestation.models import TsCsvTimeBasis

        config = _make_config(symbols=["@ES"])
        config.ts_csv_time_basis = TsCsvTimeBasis.UTC
        args = _make_args(ts_csv_time_basis="local")

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.ts_csv_time_basis == TsCsvTimeBasis.LOCAL
        mock_downloader.assert_called_once_with(config)

    def test_ts_csv_time_basis_flag_absent_keeps_config(self):
        """Without --ts-csv-time-basis, the config value is preserved."""
        from tradestation.models import TsCsvTimeBasis

        parser = create_download_parser()
        assert parser.parse_args([]).ts_csv_time_basis is None

        config = _make_config(symbols=["@ES"])
        config.ts_csv_time_basis = TsCsvTimeBasis.LOCAL
        args = _make_args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            run_download(args)

        assert config.ts_csv_time_basis == TsCsvTimeBasis.LOCAL

    def test_ts_csv_time_basis_invalid_value_rejected(self, capsys):
        """--ts-csv-time-basis exchange is rejected by argparse choices."""
        with pytest.raises(SystemExit) as excinfo:
            create_download_parser().parse_args(
                ["--ts-csv-time-basis", "exchange"]
            )

        assert excinfo.value.code == 2
        assert "invalid choice" in capsys.readouterr().err

    def test_export_ts_csv_passes_time_basis(self):
        """--export-ts-csv --ts-csv-time-basis local routes the basis to the export."""
        from tradestation.models import TsCsvTimeBasis

        args = _make_args(
            export_ts_csv=True, symbols=["@ES"], ts_csv_time_basis="local"
        )

        with (
            patch("tradestation.csv_export.run_export_csv") as mock_csv,
            patch(
                "tradestation.csv_export.run_export_ts_csv", return_value=0
            ) as mock_ts,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 0
        mock_ts.assert_called_once_with(
            "config.yaml", ["@ES"], time_basis=TsCsvTimeBasis.LOCAL
        )
        mock_csv.assert_not_called()
        mock_downloader.assert_not_called()
