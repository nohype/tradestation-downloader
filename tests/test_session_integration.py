"""Red tests for session/run_download integration (SESSIONS_PLAN 3.6, subtask 3.3a).

These tests describe behavior that does not exist yet (subtask 3.3b):
- `session_timezones(data_dir, symbols)` helper in cli.py (3.3 time-zone bullet)
- run_download steps 2-5: fail-fast time-zone lookup before downloader
  construction, session export of the symbols that downloaded, Q4 exit codes

`session_timezones` is imported inside each test (not at module level) so every
test fails on its own ImportError/assertion instead of the module failing at
collection.
"""

import argparse
import json
import logging
from unittest.mock import patch

import pytest

from tradestation.cli import run_download
from tradestation.models import DownloadConfig
from tradestation.sessions import SessionError

METADATA_FIRST_MSG = "tradestation-download --metadata"


def _args(**overrides):
    """argparse Namespace with every download flag at its default, session flags included."""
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


def _session_args(**overrides):
    """Args with an active custom session source (start+end, N=50)."""
    return _args(
        session_start="19:00",
        session_end="13:20",
        session_bar_minutes=50,
        **overrides,
    )


def _make_config(**overrides):
    """DownloadConfig with sensible defaults (same shape as tests/test_cli.py)."""
    defaults = {
        "client_id": "client_id",
        "client_secret": "client_secret",
        "refresh_token": "refresh_token",
        "symbols": [],
        "categories": [],
    }
    defaults.update(overrides)
    return DownloadConfig(**defaults)


def _entry(exchange="CME", exchange_timezone=None):
    """A raw metadata.json symbol entry in the shape load_metadata returns."""
    entry = {"api": {"Exchange": exchange}}
    if exchange_timezone is not None:
        entry["downloaded_data"] = {"exchange_timezone": exchange_timezone}
    return entry


def _write_metadata(data_dir, symbols):
    """Write <data_dir>/metadata.json; symbols maps symbol key -> raw entry dict."""
    metadata = {"symbols": symbols}
    (data_dir / "metadata.json").write_text(json.dumps(metadata), encoding="utf-8")
    return metadata


def _no_network():
    """Patch TradeStationAuth and the metadata network functions to raise if used."""
    def _forbidden(*_args, **_kwargs):
        raise AssertionError("API/network must not be used in session mode")

    return (
        patch("tradestation.downloader.TradeStationAuth", side_effect=_forbidden),
        patch("tradestation.attributes_ini.ensure_metadata", side_effect=_forbidden),
        patch("tradestation.metadata.run_metadata", side_effect=_forbidden),
    )


def _patched_export_sessions():
    """Patch export_sessions at both plausible import sites (impl chooses one)."""
    return (
        patch("tradestation.session_resample.export_sessions", create=True),
        patch("tradestation.cli.export_sessions", create=True),
    )


def _export_call(mocks):
    """Return the single called export_sessions mock from _patched_export_sessions."""
    called = [mock for mock in mocks if mock.called]
    assert len(called) == 1, "export_sessions must be called exactly once"
    return called[0]


class TestSessionTimezones:
    """The session_timezones helper: read-only metadata lookup, three branches (3.3)."""

    def test_missing_metadata_file_raises(self, temp_data_dir):
        """(b) No metadata.json -> SessionError 'run `tradestation-download --metadata` first'."""
        from tradestation.cli import session_timezones

        auth, ensure, run_meta = _no_network()
        with (
            auth as mock_auth,
            ensure as mock_ensure,
            run_meta as mock_run_meta,
            pytest.raises(SessionError, match=METADATA_FIRST_MSG),
        ):
            session_timezones(temp_data_dir, ["@ES"])

        mock_auth.assert_not_called()
        mock_ensure.assert_not_called()
        mock_run_meta.assert_not_called()

    def test_symbol_key_absent_raises_without_base_symbol_fallback(self, temp_data_dir):
        """(c1) Same-base-symbol entries do NOT satisfy the raw exact-key lookup."""
        from tradestation.cli import session_timezones

        _write_metadata(temp_data_dir, {"@MNG=11INC": _entry()})
        with (
            patch("tradestation.attributes_ini.find_metadata_entry") as mock_find,
            pytest.raises(SessionError, match=METADATA_FIRST_MSG),
        ):
            session_timezones(temp_data_dir, ["@MNG=11ORC"])
        mock_find.assert_not_called()

    def test_unmapped_exchange_raises_naming_symbol_and_exchange(self, temp_data_dir):
        """(c2) entry_timezone is None -> SessionError names the symbol and api.Exchange."""
        from tradestation.cli import session_timezones

        _write_metadata(temp_data_dir, {"@ES": _entry(exchange="NO_SUCH_EXCHANGE")})
        with pytest.raises(SessionError) as excinfo:
            session_timezones(temp_data_dir, ["@ES"])
        assert "@ES" in str(excinfo.value)
        assert "NO_SUCH_EXCHANGE" in str(excinfo.value)

    def test_mapped_exchange_returns_timezone(self, temp_data_dir):
        """(c3/d) Mapped api.Exchange -> the EXCHANGE_TIMEZONES value."""
        from tradestation.cli import session_timezones

        _write_metadata(temp_data_dir, {"@ES": _entry(exchange="CME")})
        with patch("tradestation.attributes_ini.ensure_metadata") as mock_ensure:
            result = session_timezones(temp_data_dir, ["@ES"])
        assert result == {"@ES": "America/Chicago"}
        mock_ensure.assert_not_called()

    def test_downloaded_exchange_timezone_wins_over_exchange_map(self, temp_data_dir):
        """(d) entry_timezone prefers downloaded_data.exchange_timezone."""
        from tradestation.cli import session_timezones

        _write_metadata(
            temp_data_dir,
            {"@ES": _entry(exchange="CME", exchange_timezone="Europe/Berlin")},
        )
        assert session_timezones(temp_data_dir, ["@ES"]) == {"@ES": "Europe/Berlin"}


class TestRunDownloadSessionIntegration:
    """run_download session wiring: fail-fast tz lookup, export of symbols_ok, exit codes."""

    def test_missing_metadata_returns_1_before_downloader(self, temp_data_dir):
        """(b2) Session active + no metadata.json -> 1 before any downloader/API client."""
        config = _make_config(symbols=["@ES"], data_dir=str(temp_data_dir))
        args = _session_args()
        auth, ensure, run_meta = _no_network()
        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            auth as mock_auth,
            ensure as mock_ensure,
            run_meta as mock_run_meta,
        ):
            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()
        mock_auth.assert_not_called()
        mock_ensure.assert_not_called()
        mock_run_meta.assert_not_called()

    def test_all_symbols_ok_returns_0_and_exports_all(self, temp_data_dir):
        """(Q4) Every symbol downloaded -> all exported, exit 0, no second metadata load."""
        config = _make_config(symbols=["@ES", "@NQ"], data_dir=str(temp_data_dir))
        _write_metadata(
            temp_data_dir,
            {"@ES": _entry("CME"), "@NQ": _entry("CME")},
        )
        args = _session_args()
        patch_mod, patch_cli = _patched_export_sessions()
        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch_mod as mock_mod,
            patch_cli as mock_cli,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            mock_downloader.return_value.stats.failed_symbols = []
            result = run_download(args)

        assert result == 0
        export_mock = _export_call([mock_mod, mock_cli])
        symbols_arg = export_mock.call_args.args[2]
        assert list(symbols_arg) == ["@ES", "@NQ"]
        tz_arg = export_mock.call_args.args[3]
        assert tz_arg == {"@ES": "America/Chicago", "@NQ": "America/Chicago"}

    def test_failed_symbol_is_not_exported_and_returns_1(self, temp_data_dir):
        """(Q4) Download error for @NQ -> only @ES exported, exit code 1."""
        config = _make_config(symbols=["@ES", "@NQ"], data_dir=str(temp_data_dir))
        _write_metadata(
            temp_data_dir,
            {"@ES": _entry("CME"), "@NQ": _entry("CME")},
        )
        args = _session_args()
        patch_mod, patch_cli = _patched_export_sessions()
        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch_mod as mock_mod,
            patch_cli as mock_cli,
        ):
            mock_downloader.return_value.stats.errors = 1
            mock_downloader.return_value.stats.failed_symbols = ["@NQ"]
            result = run_download(args)

        assert result == 1
        export_mock = _export_call([mock_mod, mock_cli])
        symbols_arg = export_mock.call_args.args[2]
        assert list(symbols_arg) == ["@ES"]

    def test_export_session_error_returns_1_and_logs_symbol(
        self, temp_data_dir, caplog
    ):
        """(3.7/O2) SessionError during export aborts the session export: the
        error is logged naming the symbol, without the generic 'Unexpected
        error' wrapper, run_download returns 1, and download_all ran once."""
        config = _make_config(symbols=["@ES", "@NQ"], data_dir=str(temp_data_dir))
        _write_metadata(
            temp_data_dir,
            {"@ES": _entry("CME"), "@NQ": _entry("CME")},
        )
        args = _session_args()
        patch_mod, patch_cli = _patched_export_sessions()
        error = SessionError(
            "@ES: session start 2024-11-03 01:30 is ambiguous or nonexistent "
            "in America/Chicago (DST transition)"
        )
        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch_mod as mock_mod,
            patch_cli as mock_cli,
            caplog.at_level(logging.ERROR),
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            mock_downloader.return_value.stats.failed_symbols = []
            mock_mod.side_effect = error
            mock_cli.side_effect = error
            result = run_download(args)

        assert result == 1
        mock_downloader.return_value.download_all.assert_called_once()
        assert "@ES" in caplog.text
        assert "01:30" in caplog.text
        assert "Unexpected error" not in caplog.text

    def test_non_session_unexpected_error_returns_1_and_logs(
        self, temp_data_dir, caplog
    ):
        """A non-session run whose download raises an unexpected error
        returns 1 and logs the generic 'Unexpected error' message."""
        config = _make_config(symbols=["@ES"], data_dir=str(temp_data_dir))
        args = _args()
        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            caplog.at_level(logging.ERROR),
        ):
            mock_downloader.return_value.download_all.side_effect = RuntimeError(
                "boom"
            )
            result = run_download(args)

        assert result == 1
        assert "Unexpected error" in caplog.text
        assert "boom" in caplog.text
