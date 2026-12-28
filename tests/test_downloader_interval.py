"""Behaviour specification for interval-keyed storage in the downloader
(INTERVAL_STORAGE_PLAN 1.2).

Covers cases (a)-(e) for `--interval N` with N > 1:
(a) the incremental start comes from the N-min store, not from the 1-min store;
(b) `--full` leaves the 1-min store byte-identical;
(c) the N-min store is written under the `_{N}min` name;
(d) plain-text output with N > 1 raises ConfigurationError;
(e) session export is unchanged when an N-min store is present.

No TradeStation API is called. TradeStationAuth, requests.get and run_metadata are
replaced by stubs that raise, and `_fetch_bars` is replaced per test with a synthetic
source. Every file lives under pytest's tmp_path.

Specified behaviour (pre-fix behaviour noted where it differed):
(a) the start is the 5-min store's last stamp (10:30); pre-fix it was the 1-min
    store's last stamp (10:00);
(b) the 1-min store's bytes are unchanged; pre-fix 5-min bars overwrote it;
(c) a store exists under the `_5min` name; pre-fix none did;
(d) download_all raises ConfigurationError; pre-fix it raised nothing;
(e) the session export is unchanged; pre-fix 5-min bars overwrote 1-min bars at
    equal stamps.
"""

import types
from pathlib import Path

import pandas as pd
import pytest

from tradestation.chunking import bar_in_chunk
from tradestation.config import ConfigurationError
from tradestation.downloader import Chunk, TradeStationDownloader
from tradestation.errors import EmptyChunk
from tradestation.models import DownloadConfig, OutputFormat, SessionSettings, StorageFormat
from tradestation.session_resample import export_sessions
from tradestation.sidecar import Sidecar, write_sidecar
from tradestation.storage import create_storage

SYMBOL = "@ES"
DAY = "2024-06-03"
TZ = "America/Chicago"
FORMATS = [StorageFormat.SINGLE, StorageFormat.DAILY, StorageFormat.MONTHLY]
FORMAT_PARAMS = pytest.mark.parametrize("fmt", FORMATS, ids=["single", "daily", "monthly"])

# Base (1-min) and 5-min layouts from INTERVAL_STORAGE_PLAN 3.2.
BASE_FILE = "@ES_index_1_1min.parquet"  # single
BASE_DIR = "@ES_index_1"  # daily / monthly
FIVE_FILE = "@ES_index_1_5min.parquet"  # single
FIVE_DIR = "@ES_index_1_5min"  # daily / monthly


@pytest.fixture(autouse=True)
def _no_api(monkeypatch):
    """Any call into the TradeStation API or the metadata run raises."""

    class _NoAuth:
        def __init__(self, *args, **kwargs):
            pass

        def get_access_token(self):
            raise AssertionError("TradeStation API must not be called in tests")

        def invalidate(self):
            raise AssertionError("TradeStation API must not be called in tests")

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("TradeStation API / run_metadata must not be called in tests")

    monkeypatch.setattr("tradestation.downloader.TradeStationAuth", _NoAuth)
    monkeypatch.setattr("tradestation.downloader.requests.get", _forbidden)
    monkeypatch.setattr("tradestation.metadata.run_metadata", _forbidden)
    # The strict generation/details fetch is stubbed: every download_symbol
    # fetches it before and after the walk (D7).
    monkeypatch.setattr(
        "tradestation.downloader.fetch_details_strict",
        lambda _auth, symbol: {"Symbol": symbol, "Underlying": "ESH25"},
    )


def _at(hhmm: str) -> pd.Timestamp:
    return pd.Timestamp(f"{DAY} {hhmm}")


def _minutes(start: str, end: str, step: int) -> list[pd.Timestamp]:
    """Bar-END stamps from start to end inclusive, every `step` minutes."""
    return list(pd.date_range(_at(start), _at(end), freq=f"{step}min"))


def _bars(stamps: list[pd.Timestamp], close: float) -> pd.DataFrame:
    """Synthetic bars with the downloader's output columns; every bar has `close`."""
    n = len(stamps)
    return pd.DataFrame(
        {
            "datetime": pd.DatetimeIndex(stamps),
            "open": [close] * n,
            "high": [close + 1] * n,
            "low": [close - 1] * n,
            "close": [close] * n,
            "volume": [1] * n,
            "up_volume": [0] * n,
            "down_volume": [0] * n,
            "up_ticks": [1] * n,
            "down_ticks": [0] * n,
            "open_interest": [0] * n,
            "total_ticks": [1] * n,
        }
    )


def _config(data_dir: Path, fmt: StorageFormat, **overrides) -> DownloadConfig:
    params = {
        "client_id": "id",
        "client_secret": "secret",
        "refresh_token": "refresh",
        "data_dir": str(data_dir),
        "storage_format": fmt,
        "start_date": DAY,
        "interval": 1,
        "unit": "Minute",
        "max_workers": 1,
        "rate_limit_delay": 0,
    }
    params.update(overrides)
    return DownloadConfig(**params)


def _write_base(data_dir: Path, fmt: StorageFormat, stamps, close: float = 100.0) -> None:
    """Write the 1-min store through the real backend (current behaviour, no interval)."""
    create_storage(fmt, data_dir).save(SYMBOL, _bars(stamps, close))


def _write_five_min_store(data_dir: Path, fmt: StorageFormat, stamps, close: float = 200.0):
    """Write a 5-min store at its 3.2 path, mirroring the real backend's layout."""
    df = _bars(stamps, close).set_index("datetime")
    if fmt is StorageFormat.SINGLE:
        df.to_parquet(data_dir / FIVE_FILE, index=True, compression="zstd")
        return
    if fmt is StorageFormat.DAILY:
        for day, part in df.groupby(df.index.date):
            day = pd.Timestamp(day)
            folder = data_dir / FIVE_DIR / f"year={day.year}" / f"month={day.month:02d}"
            folder = folder / f"day={day.day:02d}"
            folder.mkdir(parents=True, exist_ok=True)
            part.to_parquet(folder / f"{FIVE_DIR}.parquet", index=True, compression="zstd")
        return
    for period, part in df.groupby(df.index.to_period("M")):
        folder = data_dir / FIVE_DIR / f"year_month={period}"
        folder.mkdir(parents=True, exist_ok=True)
        part.to_parquet(folder / "data-0.parquet", index=True, compression="zstd")


def _store_files(data_dir: Path, fmt: StorageFormat, store: str) -> list[Path]:
    """Parquet files of the 'base' or '5min' store; empty list if none exist."""
    if fmt is StorageFormat.SINGLE:
        path = data_dir / (BASE_FILE if store == "base" else FIVE_FILE)
        return [path] if path.exists() else []
    root = data_dir / (BASE_DIR if store == "base" else FIVE_DIR)
    if not root.exists():
        return []
    pattern = "year=*/month=*/day=*/*.parquet" if fmt is StorageFormat.DAILY else (
        "year_month=*/*.parquet"
    )
    return sorted(root.glob(pattern))


def _read_store(files: list[Path]) -> pd.DataFrame:
    return pd.concat([pd.read_parquet(f) for f in files]).sort_index()


def _snapshot(data_dir: Path) -> dict[str, bytes]:
    return {
        p.relative_to(data_dir).as_posix(): p.read_bytes()
        for p in data_dir.rglob("*")
        if p.is_file()
    }


def _write_sidecar(data_dir: Path, fmt: StorageFormat, interval: int, underlying="ESH25") -> None:
    """Establish a store generation — a sidecar existing BEFORE this run means
    the store is not migration-flagged (section 6), so incremental may run."""
    storage = create_storage(fmt, data_dir, interval=interval)
    write_sidecar(
        storage,
        Sidecar(
            symbol=SYMBOL,
            interval=interval,
            unit="Minute",
            underlying=underlying,
            generation_status="known",
        ),
    )


def _use_source(downloader, calls: list | None, stamps, close: float) -> None:
    """Replace `_fetch_chunk` with a synthetic source honoring the chunk window.

    Bars satisfy the same inclusion rule the pinned convention asserts —
    ``bar_in_chunk`` — and each chunk gets its firstdate recorded in ``calls``.
    """

    def fake_chunk(_self, _symbol, firstdate, lastdate):
        if calls is not None:
            calls.append(firstdate)
        kept = [
            s for s in stamps
            if bar_in_chunk(s, firstdate, lastdate, _self.config.unit, _self.config.interval)
        ]
        if not kept:
            return EmptyChunk()
        return Chunk(df=_bars(kept, close), last_bar_status="Closed")

    downloader._fetch_chunk = types.MethodType(fake_chunk, downloader)


def _export_session_frame(data_dir: Path, fmt: StorageFormat, config: DownloadConfig):
    storage = create_storage(fmt, data_dir)
    paths = export_sessions(config, storage, [SYMBOL], {SYMBOL: TZ})
    assert len(paths) == 1, f"expected one session file, got {paths}"
    return pd.read_parquet(paths[0])


# ---------------------------------------------------------------------------
# (a) incremental start is the last stamp of the N-min store
# ---------------------------------------------------------------------------


@FORMAT_PARAMS
def test_a_incremental_start_is_last_stamp_of_five_min_store(tmp_path, fmt):
    _write_base(tmp_path, fmt, _minutes("09:00", "10:00", 1))  # 1-min store ends 10:00
    _write_five_min_store(tmp_path, fmt, _minutes("09:00", "10:30", 5))  # 5-min ends 10:30
    _write_sidecar(tmp_path, fmt, interval=5)  # generation established (else migration -> full)

    downloader = TradeStationDownloader(_config(tmp_path, fmt, interval=5))
    calls: list = []
    _use_source(downloader, calls, [], 200.0)

    downloader.download_symbol(SYMBOL, incremental=True)

    # D15: the first chunk's firstdate is last stamp - one bar interval (10:30 - 5min).
    assert calls[0] == _at("10:25"), (
        f"incremental start should be the 5-min store's last stamp minus one "
        f"interval (10:30 - 5min = 10:25), got {calls[0] if calls else calls}"
    )


# ---------------------------------------------------------------------------
# (b) --full with interval 5 leaves the 1-min store byte-identical
# ---------------------------------------------------------------------------


@FORMAT_PARAMS
def test_b_full_five_min_leaves_one_minute_store_byte_identical(tmp_path, fmt):
    _write_base(tmp_path, fmt, _minutes("09:00", "10:00", 1))
    before = _snapshot(tmp_path)
    assert before, "precondition: the 1-min store must exist before the run"

    downloader = TradeStationDownloader(_config(tmp_path, fmt, interval=5))
    _use_source(downloader, None, _minutes("09:00", "10:30", 5), 200.0)

    downloader.download_symbol(SYMBOL, incremental=False)

    after = _snapshot(tmp_path)
    changed = sorted(p for p in before if after.get(p) != before[p])
    assert changed == [], f"1-min store files changed by a --full interval 5 run: {changed}"


# ---------------------------------------------------------------------------
# (c) the 5-min store is written under the _5min name
# ---------------------------------------------------------------------------


@FORMAT_PARAMS
def test_c_full_five_min_writes_store_under_five_min_name(tmp_path, fmt):
    five_stamps = _minutes("09:00", "10:30", 5)
    downloader = TradeStationDownloader(_config(tmp_path, fmt, interval=5))
    _use_source(downloader, None, five_stamps, 200.0)

    downloader.download_symbol(SYMBOL, incremental=False)

    files = _store_files(tmp_path, fmt, "5min")
    assert files, (
        f"no 5-min store written for {fmt.value}; expected {FIVE_FILE} (single) "
        f"or {FIVE_DIR}/... (daily, monthly)"
    )
    stored = _read_store(files)
    assert len(stored) == len(five_stamps)
    assert set(stored["close"]) == {200.0}


# ---------------------------------------------------------------------------
# (d) plain-text output with interval 5 raises ConfigurationError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("output_format", [OutputFormat.CSV, OutputFormat.TS_CSV])
def test_d_plain_text_output_with_interval_5_raises_configuration_error(
    tmp_path, output_format
):
    config = _config(
        tmp_path,
        StorageFormat.SINGLE,
        interval=5,
        output_formats=[output_format],
    )
    downloader = TradeStationDownloader(config)
    calls: list = []
    _use_source(downloader, calls, _minutes("09:00", "10:30", 5), 200.0)
    # Keep any plain-text export from touching the filesystem; the test only checks the raise.
    downloader._export_to_plain_text = types.MethodType(lambda _self, _symbols: None, downloader)

    with pytest.raises(ConfigurationError):
        downloader.download_all([SYMBOL], incremental=False)

    assert calls == [], f"no download should happen before the rejection, got {calls}"


@pytest.mark.parametrize("output_format", [OutputFormat.CSV, OutputFormat.TS_CSV])
def test_d_plain_text_output_with_unit_daily_raises_configuration_error(
    tmp_path, output_format
):
    """unit Daily + interval 1 + plain-text output is also rejected, before any download."""
    config = _config(
        tmp_path,
        StorageFormat.SINGLE,
        interval=1,
        unit="Daily",
        output_formats=[output_format],
    )
    downloader = TradeStationDownloader(config)
    calls: list = []
    _use_source(downloader, calls, _minutes("09:00", "10:30", 5), 200.0)
    # Keep any plain-text export from touching the filesystem; the test only checks the raise.
    downloader._export_to_plain_text = types.MethodType(lambda _self, _symbols: None, downloader)

    with pytest.raises(ConfigurationError):
        downloader.download_all([SYMBOL], incremental=False)

    assert calls == [], f"no download should happen before the rejection, got {calls}"


# ---------------------------------------------------------------------------
# (e) session export is unchanged when a 5-min store is present
# ---------------------------------------------------------------------------


@FORMAT_PARAMS
def test_e_session_export_same_with_and_without_five_min_store(tmp_path, fmt):
    _write_base(tmp_path, fmt, _minutes("09:00", "10:00", 1))
    session_config = _config(
        tmp_path,
        fmt,
        session=SessionSettings(start="19:00", end="13:20", bar_minutes=50),
    )
    baseline = _export_session_frame(tmp_path, fmt, session_config)
    assert not baseline.empty, "precondition: base store must produce a session bar"

    # Same data_dir: a 5-min run over the same window, then export again.
    downloader = TradeStationDownloader(_config(tmp_path, fmt, interval=5))
    _use_source(downloader, None, _minutes("09:00", "10:30", 5), 200.0)
    downloader.download_symbol(SYMBOL, incremental=False)

    after = _export_session_frame(tmp_path, fmt, session_config)
    pd.testing.assert_frame_equal(after, baseline)
