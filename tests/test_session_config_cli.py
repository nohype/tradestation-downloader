"""Red tests for session config and CLI rules (plan section 3.4, subtask 1.4).

These tests describe behavior that does not exist yet (subtasks 2.4 and 2.5):
- config.py `session:` section parsing and validation (`_parse_config`)
- DownloadConfig.session
- CLI session flags (`--session-file`, `--session-start`, `--session-end`,
  `--session-days`, `--session-bar-minutes`)
- `resolve_session_settings(args, config_session)` merge helper in cli.py
- incompatible-flag (M1) check at the start of `run_download`
- post-load config-session check and the `--interval` rule in `run_download`

Helpers that do not exist yet are imported inside the tests, not at module
level, so each test fails on its own assertion instead of the whole module
failing at collection.
"""

import argparse
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from tradestation.cli import create_download_parser, run_download
from tradestation.config import ConfigurationError, _parse_config, load_config
from tradestation.models import DownloadConfig

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sessions"
SESSION_FILE = str(FIXTURE_DIR / "24 Hour.cst")
OTHER_SESSION_FILE = str(FIXTURE_DIR / "1800-1700.cst")

BASE_CONFIG = {
    "tradestation": {
        "client_id": "client_id",
        "client_secret": "client_secret",
        "refresh_token": "refresh_token",
    }
}

FILE_SESSION = {"file": SESSION_FILE, "bar_minutes": 50}
CUSTOM_SESSION = {"start": "19:00", "end": "13:20", "bar_minutes": 50}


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


def _settings(**kwargs):
    """Build a SessionSettings (imported lazily: subtask 2.4 creates it)."""
    from tradestation.models import SessionSettings

    return SessionSettings(**kwargs)


def _config_with_session(**session_kwargs):
    """Config as returned by load_config, with a config `session:` section set."""
    config = _make_config(symbols=["@ES"])
    config.session = _settings(**session_kwargs)
    return config


def _write_and_load(temp_data_dir, data):
    config_path = temp_data_dir / "config.yaml"
    with open(config_path, "w", encoding="utf-8") as f:
        yaml.safe_dump(data, f)
    return load_config(str(config_path))


def _find_action(parser, flag):
    """Return the argparse action registered for an option string."""
    for action in parser._actions:
        if flag in action.option_strings:
            return action
    raise AssertionError(f"{flag} is not a registered CLI option")


# ---------------------------------------------------------------------------
# config.py: `session:` section parsing and validation (3.4)
# ---------------------------------------------------------------------------


class TestConfigSessionParsing:
    """Valid session sections are parsed into DownloadConfig.session."""

    def test_no_session_section_means_no_session(self):
        config = _parse_config(BASE_CONFIG)
        assert config.session is None

    def test_file_session_parsed(self):
        config = _parse_config({**BASE_CONFIG, "session": dict(FILE_SESSION)})
        assert config.session.file == SESSION_FILE
        assert config.session.bar_minutes == 50
        assert config.session.start is None
        assert config.session.end is None
        assert config.session.days is None

    def test_custom_session_parsed_days_omitted(self):
        config = _parse_config({**BASE_CONFIG, "session": dict(CUSTOM_SESSION)})
        assert config.session.file is None
        assert config.session.start == "19:00"
        assert config.session.end == "13:20"
        assert config.session.days is None
        assert config.session.bar_minutes == 50

    def test_custom_session_days_parsed(self):
        data = {**CUSTOM_SESSION, "days": ["mon", "tue", "wed"]}
        config = _parse_config({**BASE_CONFIG, "session": data})
        assert tuple(config.session.days) == ("mon", "tue", "wed")

    def test_session_loaded_from_yaml_file(self, temp_data_dir):
        config = _write_and_load(
            temp_data_dir, {**BASE_CONFIG, "session": dict(FILE_SESSION)}
        )
        assert config.session.file == SESSION_FILE
        assert config.session.bar_minutes == 50

    @pytest.mark.parametrize("bar_minutes", [1, 1440])
    def test_bar_minutes_boundaries_accepted(self, bar_minutes):
        session = {**FILE_SESSION, "bar_minutes": bar_minutes}
        config = _parse_config({**BASE_CONFIG, "session": session})
        assert config.session.bar_minutes == bar_minutes

    def test_session_default_is_none_on_plain_config(self):
        assert _make_config().session is None


class TestConfigSessionValidation:
    """Invalid session sections raise ConfigurationError (3.4 validation list)."""

    @pytest.mark.parametrize(
        "session",
        [
            pytest.param({"file": SESSION_FILE, "start": "19:00", "end": "13:20",
                          "bar_minutes": 50}, id="file+start+end"),
            pytest.param({"file": SESSION_FILE, "start": "19:00", "bar_minutes": 50},
                          id="file+start"),
            pytest.param({"file": SESSION_FILE, "end": "13:20", "bar_minutes": 50},
                          id="file+end"),
            pytest.param({"file": SESSION_FILE, "days": ["mon"], "bar_minutes": 50},
                          id="file+days"),
            pytest.param({"file": "", "bar_minutes": 50}, id="file-empty-string"),
            pytest.param({"file": 5, "bar_minutes": 50}, id="file-not-string"),
            pytest.param({"start": "19:00", "bar_minutes": 50}, id="start-without-end"),
            pytest.param({"end": "13:20", "bar_minutes": 50}, id="end-without-start"),
            pytest.param({"start": "19:00", "end": "19:00", "bar_minutes": 50},
                          id="start-equals-end"),
            pytest.param({"days": ["mon"], "bar_minutes": 50},
                          id="days-without-start-end"),
            pytest.param({"start": "19:00", "end": "13:20", "days": [],
                          "bar_minutes": 50}, id="days-empty-list"),
            pytest.param({"start": "19:00", "end": "13:20", "days": ["sat"],
                          "bar_minutes": 50}, id="days-sat-rejected"),
            pytest.param({"start": "19:00", "end": "13:20", "days": ["funday"],
                          "bar_minutes": 50}, id="days-unknown-name"),
            pytest.param({"start": "7pm", "end": "13:20", "bar_minutes": 50},
                          id="start-not-hhmm"),
            pytest.param({"file": SESSION_FILE}, id="bar-minutes-missing-file"),
            pytest.param(dict(CUSTOM_SESSION, bar_minutes=None),
                          id="bar-minutes-missing-custom"),
            pytest.param({"file": SESSION_FILE, "bar_minutes": 0}, id="bar-minutes-zero"),
            pytest.param({"file": SESSION_FILE, "bar_minutes": 1441},
                          id="bar-minutes-1441"),
            pytest.param({"file": SESSION_FILE, "bar_minutes": "50"},
                          id="bar-minutes-string"),
            pytest.param({"file": SESSION_FILE, "bar_minutes": True},
                          id="bar-minutes-bool"),
            pytest.param({"bar_minutes": 50}, id="fields-without-source"),
        ],
    )
    def test_invalid_session_section_raises(self, session):
        data = {**BASE_CONFIG, "session": session}
        with pytest.raises(ConfigurationError, match="(?i)session"):
            _parse_config(data)

    def test_session_must_be_a_mapping(self):
        data = {**BASE_CONFIG, "session": "24 Hour.cst"}
        with pytest.raises(ConfigurationError, match="(?i)session"):
            _parse_config(data)

    @pytest.mark.parametrize(
        "output_formats",
        [["csv"], ["ts_csv"], ["parquet", "csv"]],
        ids=["csv", "ts_csv", "parquet-and-csv"],
    )
    def test_session_rejects_non_parquet_output_formats(self, output_formats):
        data = {
            **BASE_CONFIG,
            "output_formats": output_formats,
            "session": dict(FILE_SESSION),
        }
        with pytest.raises(ConfigurationError, match="(?i)session|output"):
            _parse_config(data)


# ---------------------------------------------------------------------------
# cli.py: flag parsing (3.4 CLI flags)
# ---------------------------------------------------------------------------


class TestSessionFlagParsing:
    def test_session_flags_default_to_none(self):
        args = create_download_parser().parse_args([])
        assert args.session_file is None
        assert args.session_start is None
        assert args.session_end is None
        assert args.session_days is None
        assert args.session_bar_minutes is None

    def test_session_file_flag_parsed(self):
        args = create_download_parser().parse_args(["--session-file", "a.cst"])
        assert args.session_file == "a.cst"

    def test_custom_session_flags_parsed(self):
        args = create_download_parser().parse_args(
            [
                "--session-start", "19:00",
                "--session-end", "13:20",
                "--session-days", "MON", "Fri",
                "--session-bar-minutes", "50",
            ]
        )
        assert args.session_start == "19:00"
        assert args.session_end == "13:20"
        assert args.session_days == ["mon", "fri"]
        assert args.session_bar_minutes == 50

    @pytest.mark.parametrize("value", ["1", "1440"])
    def test_session_bar_minutes_boundaries_accepted(self, value):
        args = create_download_parser().parse_args(["--session-bar-minutes", value])
        assert args.session_bar_minutes == int(value)

    @pytest.mark.parametrize("value", ["0", "1441", "abc"])
    def test_session_bar_minutes_invalid_rejected(self, value):
        # Assert the flag exists first so a missing flag fails here, not as a SystemExit.
        _find_action(create_download_parser(), "--session-bar-minutes")
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--session-bar-minutes", value])

    def test_session_days_sat_rejected_by_parser(self):
        _find_action(create_download_parser(), "--session-days")
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--session-days", "sat"])

    def test_session_days_unknown_name_rejected_by_parser(self):
        _find_action(create_download_parser(), "--session-days")
        with pytest.raises(SystemExit):
            create_download_parser().parse_args(["--session-days", "funday"])

    @pytest.mark.parametrize(
        "flag",
        ["--session-file", "--session-start", "--session-end",
         "--session-days", "--session-bar-minutes"],
    )
    def test_session_help_mentions_config_override(self, flag):
        action = _find_action(create_download_parser(), flag)
        assert action.help is not None
        assert "config.yaml" in action.help
        assert "session" in action.help.lower()


# ---------------------------------------------------------------------------
# cli.py: incompatible flags (M1, 3.4) checked at the START of run_download
# ---------------------------------------------------------------------------

INCOMPATIBLE_FLAGS = [
    pytest.param({"metadata": True}, "--metadata", id="metadata"),
    pytest.param({"export_csv": True}, "--export-csv", id="export-csv"),
    pytest.param({"export_ts_csv": True}, "--export-ts-csv", id="export-ts-csv"),
    pytest.param({"rollcheck": True}, "--rollcheck", id="rollcheck"),
    pytest.param({"csv_output": True}, "--csv", id="csv"),
    pytest.param({"ts_csv_output": True}, "--ts-csv", id="ts-csv"),
]

CLI_SOURCES = [
    pytest.param({"session_file": SESSION_FILE}, id="cli-file"),
    pytest.param({"session_start": "19:00", "session_end": "13:20"}, id="cli-custom"),
]


class TestIncompatibleSessionFlags:
    """Session CLI source + incompatible flag -> return 1 before anything runs."""

    @pytest.mark.parametrize("source", CLI_SOURCES)
    @pytest.mark.parametrize("flag_overrides, flag_name", INCOMPATIBLE_FLAGS)
    def test_session_source_with_incompatible_flag_returns_1(
        self, source, flag_overrides, flag_name, caplog
    ):
        args = _args(**flag_overrides, **source)

        with (
            caplog.at_level(logging.ERROR),
            patch("tradestation.cli.load_config") as mock_load,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch("tradestation.metadata.run_metadata", return_value=0) as mock_meta,
            patch("tradestation.csv_export.run_export_csv", return_value=0) as mock_csv,
            patch(
                "tradestation.csv_export.run_export_ts_csv", return_value=0
            ) as mock_ts,
            patch("tradestation.rollcheck.run_rollcheck", return_value=0) as mock_roll,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        assert flag_name in caplog.text
        assert "--session-" in caplog.text
        mock_load.assert_not_called()
        mock_downloader.assert_not_called()
        mock_meta.assert_not_called()
        mock_csv.assert_not_called()
        mock_ts.assert_not_called()
        mock_roll.assert_not_called()

    def test_parsed_session_file_with_metadata_flag_returns_1(self):
        """Same rule end to end through the real parser (no hand-built Namespace)."""
        args = create_download_parser().parse_args(
            ["--metadata", "--session-file", SESSION_FILE]
        )

        with (
            patch("tradestation.cli.load_config") as mock_load,
            patch("tradestation.metadata.run_metadata", return_value=0) as mock_meta,
        ):
            result = run_download(args)

        assert result == 1
        mock_load.assert_not_called()
        mock_meta.assert_not_called()


class TestConfigSessionWithOutputFlags:
    """Config `session:` + --rollcheck/--csv/--ts-csv -> 1 right after load_config."""

    @pytest.mark.parametrize(
        "flag_overrides",
        [
            pytest.param({"rollcheck": True}, id="rollcheck"),
            pytest.param({"csv_output": True}, id="csv"),
            pytest.param({"ts_csv_output": True}, id="ts-csv"),
        ],
    )
    def test_config_session_with_flag_rejected_after_load_config(self, flag_overrides):
        config = _config_with_session(file=SESSION_FILE, bar_minutes=50)
        args = _args(**flag_overrides)

        with (
            patch("tradestation.cli.load_config", return_value=config) as mock_load,
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch("tradestation.rollcheck.run_rollcheck", return_value=0) as mock_roll,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_load.assert_called_once()
        mock_downloader.assert_not_called()
        mock_roll.assert_not_called()


# ---------------------------------------------------------------------------
# cli.py: run_download validation of the merged session (3.4, 3.6 step 1)
# ---------------------------------------------------------------------------


class TestRunDownloadSessionValidation:
    def test_no_session_flags_and_no_config_session_is_normal_run(self):
        """No session section and no session flags -> normal download, session is None."""
        config = _make_config(symbols=["@ES"])
        args = _args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 0
        mock_downloader.assert_called_once_with(config)
        assert config.session is None

    @pytest.mark.parametrize(
        "interval_source",
        [
            pytest.param({"session_file": SESSION_FILE, "session_bar_minutes": 50},
                          id="cli-file"),
            pytest.param(
                {"session_start": "19:00", "session_end": "13:20",
                 "session_bar_minutes": 50},
                id="cli-custom",
            ),
        ],
    )
    def test_interval_5_with_cli_session_rejected_before_downloader(self, interval_source):
        """--interval 5 (post-override) with a session fails before downloader construction."""
        config = _make_config(symbols=["@ES"])
        args = _args(interval=5, **interval_source)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_config_interval_5_with_config_session_rejected_before_downloader(self):
        """interval from config (not the flag) is also checked after the override block."""
        config = _config_with_session(file=SESSION_FILE, bar_minutes=50)
        config.interval = 5
        args = _args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_config_unit_daily_with_config_session_rejected_before_downloader(self):
        """unit Daily (interval 1) with a session fails before downloader construction."""
        config = _config_with_session(file=SESSION_FILE, bar_minutes=50)
        config.unit = "Daily"
        args = _args()

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_config_interval_5_with_cli_interval_1_is_accepted(self):
        """--interval 1 repairs config interval 5: rule is checked post-override."""
        config = _config_with_session(file=SESSION_FILE, bar_minutes=50)
        config.interval = 5
        args = _args(interval=1)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
            patch(
                "tradestation.cli.session_timezones",
                return_value={"@ES": "America/Chicago"},
            ),
            patch("tradestation.session_resample.export_sessions", create=True),
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0
            mock_downloader.return_value.stats.failed_symbols = []

            result = run_download(args)

        assert result == 0
        mock_downloader.assert_called_once_with(config)

    def test_missing_session_file_returns_1_before_downloader(self, tmp_path):
        """A session file that does not exist fails fast before the downloader."""
        config = _make_config(symbols=["@ES"])
        args = _args(
            session_file=str(tmp_path / "no-such.cst"), session_bar_minutes=50
        )

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    @pytest.mark.parametrize(
        "session_flags",
        [
            pytest.param({"session_file": SESSION_FILE}, id="file-without-bar-minutes"),
            pytest.param({"session_start": "19:00", "session_end": "13:20"},
                          id="custom-without-bar-minutes"),
            pytest.param({"session_start": "19:00", "session_end": "13:20",
                          "session_days": ["sat"], "session_bar_minutes": 50},
                          id="days-sat-run-level"),
            pytest.param({"session_start": "19:00", "session_bar_minutes": 50},
                          id="start-without-end"),
            pytest.param({"session_end": "13:20", "session_bar_minutes": 50},
                          id="end-without-start"),
            pytest.param({"session_days": ["mon"], "session_bar_minutes": 50},
                          id="days-without-start-end"),
            pytest.param({"session_bar_minutes": 50}, id="bar-minutes-without-source"),
            pytest.param({"session_start": "19:00", "session_end": "19:00",
                          "session_bar_minutes": 50}, id="start-equals-end"),
            pytest.param({"session_start": "25:00", "session_end": "13:20",
                          "session_bar_minutes": 50}, id="start-not-hhmm"),
            pytest.param({"session_file": SESSION_FILE, "session_start": "19:00",
                          "session_end": "13:20", "session_bar_minutes": 50},
                          id="cli-file-plus-cli-custom"),
            pytest.param({"session_file": SESSION_FILE, "session_days": ["mon"],
                          "session_bar_minutes": 50}, id="cli-file-plus-cli-days"),
        ],
    )
    def test_invalid_cli_session_returns_1_before_downloader(self, session_flags):
        config = _make_config(symbols=["@ES"])
        args = _args(**session_flags)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    @pytest.mark.parametrize(
        "cli_flags",
        [
            pytest.param({"session_start": "18:00"}, id="cli-start"),
            pytest.param({"session_end": "14:00"}, id="cli-end"),
            pytest.param({"session_days": ["mon"]}, id="cli-days"),
        ],
    )
    def test_config_file_with_cli_custom_field_is_source_conflict(self, cli_flags):
        """Config FILE + CLI start/end/days is a source conflict, not a merge (3.4)."""
        config = _config_with_session(file=SESSION_FILE, bar_minutes=50)
        args = _args(**cli_flags)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()

    def test_config_custom_with_cli_file_is_source_conflict(self):
        """Config start/end + CLI --session-file is a source conflict (3.4)."""
        config = _config_with_session(start="19:00", end="13:20", bar_minutes=50)
        args = _args(session_file=OTHER_SESSION_FILE)

        with (
            patch("tradestation.cli.load_config", return_value=config),
            patch("tradestation.cli.TradeStationDownloader") as mock_downloader,
        ):
            mock_downloader.return_value.stats.errors = 0
            mock_downloader.return_value.stats.export_errors = 0

            result = run_download(args)

        assert result == 1
        mock_downloader.assert_not_called()


# ---------------------------------------------------------------------------
# cli.py: resolve_session_settings(args, config_session) merge helper (3.4)
# ---------------------------------------------------------------------------


def _resolve(args, config_session):
    """Call the merge helper (subtask 2.5 creates it)."""
    from tradestation.cli import resolve_session_settings

    return resolve_session_settings(args, config_session)


class TestResolveSessionSettings:
    """Field-by-field merge: each CLI flag overrides only its own field."""

    def test_no_cli_flags_no_config_session_returns_none(self):
        assert _resolve(_args(), None) is None

    def test_no_cli_flags_keeps_config_session(self):
        config_session = _settings(file=SESSION_FILE, bar_minutes=50)
        result = _resolve(_args(), config_session)
        assert result == config_session

    def test_cli_file_only_without_config(self):
        result = _resolve(_args(session_file=SESSION_FILE, session_bar_minutes=50), None)
        assert result.file == SESSION_FILE
        assert result.bar_minutes == 50
        assert result.start is None
        assert result.end is None

    def test_cli_custom_only_without_config(self):
        result = _resolve(
            _args(session_start="19:00", session_end="13:20", session_bar_minutes=50),
            None,
        )
        assert result.start == "19:00"
        assert result.end == "13:20"
        assert result.bar_minutes == 50
        assert result.file is None
        assert result.days is None

    def test_cli_bar_minutes_overrides_only_bar_minutes_on_file(self):
        config_session = _settings(file=SESSION_FILE, bar_minutes=50)
        result = _resolve(_args(session_bar_minutes=60), config_session)
        assert result.file == SESSION_FILE
        assert result.bar_minutes == 60

    def test_cli_file_overrides_file_and_keeps_bar_minutes(self):
        config_session = _settings(file=SESSION_FILE, bar_minutes=50)
        result = _resolve(_args(session_file=OTHER_SESSION_FILE), config_session)
        assert result.file == OTHER_SESSION_FILE
        assert result.bar_minutes == 50

    def test_cli_bar_minutes_overrides_only_bar_minutes_on_custom(self):
        config_session = _settings(
            start="19:00", end="13:20", days=("mon", "tue"), bar_minutes=50
        )
        result = _resolve(_args(session_bar_minutes=60), config_session)
        assert result.start == "19:00"
        assert result.end == "13:20"
        assert tuple(result.days) == ("mon", "tue")
        assert result.bar_minutes == 60

    def test_cli_start_overrides_start_and_keeps_end(self):
        config_session = _settings(start="19:00", end="13:20", bar_minutes=50)
        result = _resolve(_args(session_start="18:00"), config_session)
        assert result.start == "18:00"
        assert result.end == "13:20"
        assert result.bar_minutes == 50

    def test_cli_days_added_to_config_custom_session(self):
        config_session = _settings(start="19:00", end="13:20", bar_minutes=50)
        result = _resolve(_args(session_days=["fri"]), config_session)
        assert tuple(result.days) == ("fri",)
        assert result.start == "19:00"
        assert result.end == "13:20"

    @pytest.mark.parametrize(
        "cli_flags",
        [
            pytest.param({"session_start": "18:00"}, id="cli-start"),
            pytest.param({"session_end": "14:00"}, id="cli-end"),
            pytest.param({"session_days": ["mon"]}, id="cli-days"),
        ],
    )
    def test_config_file_with_cli_custom_field_raises(self, cli_flags):
        config_session = _settings(file=SESSION_FILE, bar_minutes=50)
        with pytest.raises(ConfigurationError):
            _resolve(_args(**cli_flags), config_session)

    def test_config_custom_with_cli_file_raises(self):
        config_session = _settings(start="19:00", end="13:20", bar_minutes=50)
        with pytest.raises(ConfigurationError):
            _resolve(_args(session_file=SESSION_FILE), config_session)

    def test_source_conflict_message_names_both_sources(self):
        config_session = _settings(file=SESSION_FILE, bar_minutes=50)
        with pytest.raises(ConfigurationError) as excinfo:
            _resolve(_args(session_start="18:00"), config_session)
        message = str(excinfo.value).lower()
        assert "file" in message
        assert "start" in message
