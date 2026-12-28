"""Snapshot-consistency regression tests (plan section 8, tests 1-18).

All API traffic is mocked. Barchart responses are generated per-request by
a ``bars_fn(firstdate, lastdate)`` so bars can be filtered to each chunk's
pinned inclusion rule; symbol-details responses by ``underlying_fn``.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd
import pytest
import requests

from tradestation.chunking import (
    assert_chunk_cap,
    bar_in_chunk,
    chunk_cap,
)
from tradestation.downloader import _OUTPUT_COLUMNS, TradeStationDownloader
from tradestation.errors import (
    ApiRequestError,
    DownloadError,
    LockHeldError,
    ValidationError,
)
from tradestation.lockfile import DownloadLock
from tradestation.models import DownloadConfig, StorageFormat
from tradestation.sidecar import (
    Sidecar,
    config_hash,
    load_sidecar,
    refusal_sidecar,
    write_sidecar,
)
from tradestation.staging import StagingArea
from tradestation.storage import (
    create_storage,
    detect_storage_format,
)
from tradestation.swap import (
    archive_dir,
    journal_path,
    recover_interrupted_swaps,
    swap_staging_to_canonical,
)

# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _naive(ts):
    """Timestamps: API strings carry Z; stored/computed stamps are naive UTC."""
    t = pd.Timestamp(ts)
    return t.tz_localize(None).to_pydatetime() if t.tz is not None else t.to_pydatetime()


def _make_downloader(tmp_path=None, **overrides):
    kwargs = {
        "client_id": "id",
        "client_secret": "secret",
        "refresh_token": "refresh",
        "data_dir": str(tmp_path or tempfile.mkdtemp()),
        "start_date": "2025-10-01",
        "rate_limit_delay": 0,
    }
    kwargs.update(overrides)
    config = DownloadConfig(**kwargs)
    downloader = TradeStationDownloader(config)
    downloader._auth._access_token = "tok"
    downloader._auth._token_expiry = datetime.now() + timedelta(hours=1)
    return downloader


def _bar(ts, status="Closed", **overrides):
    bar = {
        "TimeStamp": ts,
        "Open": "100",
        "High": "101",
        "Low": "99",
        "Close": "100",
        "TotalVolume": "10",
        "UpVolume": "5",
        "DownVolume": "5",
        "UpTicks": "3",
        "DownTicks": "3",
        "OpenInterest": "7",
        "TotalTicks": "6",
    }
    bar.update(overrides)
    if status is not None:
        bar["BarStatus"] = status
    return bar


def _resp(payload):
    resp = Mock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = payload
    resp.raise_for_status = Mock()
    return resp


def _router(*, bars_fn=None, underlying="ESH25", underlying_fn=None):
    """Route requests.get: /symbols/ -> details entry, else barcharts."""
    def route(url, *_a, **kw):
        if "/symbols/" in url:
            symbol = url.rsplit("/symbols/", 1)[-1]
            u = underlying_fn(symbol) if underlying_fn else underlying
            entry = {"Symbol": symbol}
            if u is not None:
                entry["Underlying"] = u
            return _resp({"Symbols": [entry]})
        params = kw.get("params") or {}
        bars = bars_fn(params.get("firstdate"), params.get("lastdate")) if bars_fn else []
        return _resp({"Bars": bars})

    return route


def _windowed(stamps, unit="Minute", interval=1, status="Closed"):
    """bars_fn that answers each chunk with the members of ``stamps``."""
    parsed = [(_naive(t), t) for t in stamps]

    def fn(firstdate, lastdate):
        fd = _naive(firstdate)
        ld = _naive(lastdate)
        return [
            _bar(s, status=status)
            for t, s in parsed
            if bar_in_chunk(t, fd, ld, unit, interval)
        ]

    return fn


def _run(downloader, route, *args, **kwargs):
    with (
        patch("tradestation.downloader.requests.get") as mock_get,
        patch("tradestation.downloader.time.sleep"),
    ):
        mock_get.side_effect = route
        return downloader.download_all(*args, **kwargs)


def _stamps(downloader, symbol):
    df = downloader._storage.load(symbol)
    if df is None:
        return []
    col = df.index if isinstance(df.index, pd.DatetimeIndex) else df["datetime"]
    return sorted(_naive(t) for t in col)


def _seed(downloader, symbol, stamps, underlying="ESH25"):
    storage = downloader._storage
    df = pd.DataFrame(
        {
            "datetime": pd.to_datetime(list(stamps)),
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 10,
        }
    )
    storage.save(symbol, df)
    if underlying is not None:
        write_sidecar(
            storage,
            Sidecar(
                symbol=symbol,
                interval=downloader.config.interval,
                unit=downloader.config.unit,
                underlying=underlying,
                generation_status="known",
                last_full_completed_at="2025-10-01T00:00:00Z",
            ),
        )


# ---------------------------------------------------------------------------
# Test 1 — stale island (fact 3)
# ---------------------------------------------------------------------------


class TestStaleIsland:
    def test_full_replacement_drops_stale_rows(self):
        dl = _make_downloader()
        keep = [f"2025-10-{d:02d}T12:00:00Z" for d in range(5, 25)]
        stale = ["2025-10-10T06:00:00Z", "2025-10-11T06:00:00Z"]
        _seed(dl, "@ES", keep + stale)
        stats = _run(dl, _router(bars_fn=_windowed(keep)), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        got = {t.strftime("%Y-%m-%dT%H:%M") for t in _stamps(dl, "@ES")}
        want = {_naive(t).strftime("%Y-%m-%dT%H:%M") for t in keep}
        assert got == want

    def test_incremental_appends_without_resurrecting(self):
        dl = _make_downloader()
        old = ["2025-10-20T12:00:00Z", "2025-10-20T12:01:00Z"]
        _seed(dl, "@ES", old)
        new_bars = ["2025-10-20T12:01:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(dl, _router(bars_fn=_windowed(new_bars)), ["@ES"])
        assert stats.outcomes["@ES"] == "appended"
        got = _stamps(dl, "@ES")
        assert got == sorted(_naive(t) for t in old + ["2025-10-21T12:00:00Z"])


# ---------------------------------------------------------------------------
# Test 2 — None-as-end-of-history (fact 4)
# ---------------------------------------------------------------------------


class TestExhaustedRetry:
    def test_exhausted_retry_raises_and_nothing_is_written(self):
        dl = _make_downloader(max_retries=2)
        calls = {"barcharts": 0}

        def route(url, *_a, **_kw):
            if "/symbols/" in url:
                return _resp({"Symbols": [{"Symbol": "@ES", "Underlying": "ESH25"}]})
            calls["barcharts"] += 1
            raise requests.ConnectionError("boom")

        with (
            patch("tradestation.downloader.requests.get") as mock_get,
            patch("tradestation.downloader.time.sleep"),
        ):
            mock_get.side_effect = route
            stats = downloader_stats = dl.download_all(["@ES"], incremental=False)

        assert downloader_stats.errors == 1
        assert stats.outcomes["@ES"].startswith("failed-")
        assert calls["barcharts"] == 3  # initial + 2 retries
        assert dl._storage.load("@ES") is None
        assert not list(Path(dl.config.data_dir).glob("*.parquet"))


# ---------------------------------------------------------------------------
# Test 3 — boundary chaining per storage format
# ---------------------------------------------------------------------------


class TestBoundaryChaining:
    @pytest.mark.parametrize("fmt", ["single", "daily", "monthly"])
    def test_minute_boundary_bar_in_exactly_one_partition(self, tmp_path, fmt):
        dl = _make_downloader(
            tmp_path, storage_format=StorageFormat(fmt), start_date="2025-10-15"
        )
        stamps = [
            "2025-10-30T23:59:00Z",
            "2025-11-01T00:00:00Z",  # exact boundary -> earlier chunk only
            "2025-11-01T00:01:00Z",
        ]
        stats = _run(dl, _router(bars_fn=_windowed(stamps)), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        got = _stamps(dl, "@ES")
        assert got == sorted(_naive(t) for t in stamps)
        assert len(got) == len(set(got)), "boundary bar duplicated"

        if fmt == "daily":
            nov = (
                Path(dl.config.data_dir)
                / "@ES_index_1"
                / "year=2025"
                / "month=11"
                / "day=01"
                / "@ES_index_1.parquet"
            )
            assert nov.exists()
            part = pd.read_parquet(nov)
            # Staged parts must carry the SAME layout save()/append() write —
            # datetime as index when datetime_index=True — or a later
            # incremental's appended part concats into union columns and
            # load() collapses rows to NaT (review 1, HIGH).
            assert isinstance(part.index, pd.DatetimeIndex)
            assert "__index_level_0__" not in part.columns
            assert list(part.index.strftime("%Y-%m-%dT%H:%M")) == [
                "2025-11-01T00:00",
                "2025-11-01T00:01",
            ]
        elif fmt == "monthly":
            nov = (
                Path(dl.config.data_dir)
                / "@ES_index_1"
                / "year_month=2025-11"
                / "data-0.parquet"
            )
            assert nov.exists()
            part_m = pd.read_parquet(nov)
            assert isinstance(part_m.index, pd.DatetimeIndex)
            assert "__index_level_0__" not in part_m.columns

    def test_daily_unit_boundary_straddler_fetched_by_both_chunks_once(self, tmp_path):
        """A daily bar straddling the month boundary is returned by both
        chunks (T0); assembly must still store it exactly once."""
        dl = _make_downloader(
            tmp_path,
            storage_format=StorageFormat("monthly"),
            start_date="2025-10-01",
            interval=1,
            unit="Daily",
        )
        stamps = ["2025-10-15T21:00:00Z", "2025-10-31T21:00:00Z", "2025-11-14T21:00:00Z"]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps, unit="Daily")),
            ["@ES"],
            incremental=False,
        )
        assert stats.outcomes["@ES"] == "replaced"
        got = _stamps(dl, "@ES")
        assert len(got) == len(set(got)) == 3


# ---------------------------------------------------------------------------
# Test 4 — crash-between-renames (journal recovery per state)
# ---------------------------------------------------------------------------


class TestJournalRecovery:
    def _layout(self, tmp_path):
        data_dir = Path(tmp_path)
        staging = data_dir / ".staging" / "@ES_index_1"
        canonical = data_dir / "@ES_index_1"
        archive = archive_dir(data_dir, "@ES_index_1", "20251101T000000.000000Z")
        return data_dir, staging, canonical, archive

    def _write_journal(self, data_dir, staging, canonical, archive, state):
        payload = {
            "schema_version": 1,
            "store": "@ES_index_1",
            "canonical": str(canonical),
            "staging": str(staging),
            "archive": str(archive),
            "state": state,
        }
        journal = journal_path(data_dir, "@ES_index_1")
        journal.parent.mkdir(parents=True, exist_ok=True)
        journal.write_text(json.dumps(payload), encoding="utf-8")
        return journal

    def test_roll_forward_when_canonical_missing(self, tmp_path):
        """started->canonical_archived crash: staging+archive live, canonical
        gone — finish the publish."""
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (staging / "year_month=2025-11").mkdir(parents=True)
        (archive / "year_month=2025-10").mkdir(parents=True)
        journal = self._write_journal(
            data_dir, staging, canonical, archive, "canonical_archived"
        )
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-11").is_dir()
        assert (archive / "year_month=2025-10").is_dir()
        assert not journal.exists()

    def test_roll_back_when_staging_missing(self, tmp_path):
        """staging torn/absent -> restore the archived old generation."""
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (archive / "year_month=2025-10").mkdir(parents=True)
        journal = self._write_journal(
            data_dir, staging, canonical, archive, "canonical_archived"
        )
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-10").is_dir()
        assert not archive.exists()
        assert not journal.exists()

    def test_completed_swap_only_journal_left(self, tmp_path):
        """staging_moved state with canonical in place: just drop the journal."""
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (canonical / "year_month=2025-11").mkdir(parents=True)
        (archive / "year_month=2025-10").mkdir(parents=True)
        journal = self._write_journal(
            data_dir, staging, canonical, archive, "staging_moved"
        )
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-11").is_dir()
        assert (archive / "year_month=2025-10").is_dir()
        assert not journal.exists()

    def test_started_state_redoes_protocol(self, tmp_path):
        """Journal 'started' with canonical+staging present: redo the swap."""
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (staging / "year_month=2025-11").mkdir(parents=True)
        (canonical / "year_month=2025-10").mkdir(parents=True)
        journal = self._write_journal(data_dir, staging, canonical, archive, "started")
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-11").is_dir()
        assert not staging.exists()
        assert (archive / "year_month=2025-10").is_dir()
        assert not journal.exists()

    def test_sole_surviving_archive_restored(self, tmp_path):
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (archive / "year_month=2025-10").mkdir(parents=True)
        journal = self._write_journal(
            data_dir, staging, canonical, archive, "canonical_archived"
        )
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-10").is_dir()
        assert not journal.exists()

    def test_swap_failure_mid_protocol_leaves_recoverable_journal(self, tmp_path):
        """A rename failing between states leaves a journal that the next
        recovery resolves — simulate by crashing between the two renames."""
        data_dir, staging, canonical, archive = self._layout(tmp_path)
        (staging / "year_month=2025-11").mkdir(parents=True)
        (canonical / "year_month=2025-10").mkdir(parents=True)
        calls = {"n": 0}
        real_rename = os.rename

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                # Non-PermissionError: rename_with_retry does not retry it.
                raise OSError("simulated crash at second rename")
            return real_rename(src, dst)

        with (
            patch("tradestation.atomicio.os.rename", side_effect=flaky),
            pytest.raises(OSError),
        ):
            swap_staging_to_canonical(data_dir, "@ES_index_1", canonical, staging)
        # Canonical moved to archive; staging still staged -> roll forward.
        recover_interrupted_swaps(data_dir)
        assert (canonical / "year_month=2025-11").is_dir()
        assert not journal_path(data_dir, "@ES_index_1").exists()


# ---------------------------------------------------------------------------
# Test 5 — empty-snapshot guard / --force-empty
# ---------------------------------------------------------------------------


class TestEmptySnapshotGuard:
    def test_zero_bar_full_refuses_and_preserves_store(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"])
        stats = _run(dl, _router(bars_fn=lambda _fd, _ld: []), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "refused"
        assert stats.errors == 1
        # Canonical untouched; refusal recorded.
        assert _stamps(dl, "@ES") == [_naive("2025-10-20T12:00")]
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.last_refusal is not None

    def test_force_empty_archives_and_removes_store(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"])
        stats = _run(
            dl,
            _router(bars_fn=lambda _fd, _ld: []),
            ["@ES"],
            incremental=False,
            force_empty=True,
        )
        assert stats.outcomes["@ES"] == "cleared"
        canonical = dl._storage.canonical_path("@ES")
        assert not canonical.exists()
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar is not None and sidecar.cleared is True
        assert sidecar.last_refusal is None
        archives = list((Path(dl.config.data_dir) / ".archive" / "@ES_index_1_1min").iterdir())
        assert archives, "prior generation must be archived, not deleted"
        # No empty parquet written anywhere as canonical.
        assert dl._storage.load("@ES") is None


# ---------------------------------------------------------------------------
# Test 6 — BarStatus newest-bar rule (D14)
# ---------------------------------------------------------------------------


class TestBarStatus:
    def test_open_newest_dropped(self, tmp_path):
        dl = _make_downloader(tmp_path)
        stamps = ["2025-10-30T12:00:00Z", "2025-11-14T12:00:00Z"]

        def bars_fn(fd, ld):
            fd_ = _naive(fd)
            ld_ = _naive(ld)
            out = []
            for s in stamps:
                t = _naive(s)
                if bar_in_chunk(t, fd_, ld_, "Minute", 1):
                    out.append(_bar(s, status="Open" if s.endswith("14T12:00:00Z") else "Closed"))
            return out

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        assert _stamps(dl, "@ES") == [_naive("2025-10-30T12:00")]

    def test_closed_newest_kept(self, tmp_path):
        dl = _make_downloader(tmp_path)
        stamps = ["2025-10-30T12:00:00Z", "2025-11-14T12:00:00Z"]
        stats = _run(dl, _router(bars_fn=_windowed(stamps)), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        assert len(_stamps(dl, "@ES")) == 2

    def test_missing_status_dropped(self, tmp_path):
        dl = _make_downloader(tmp_path)
        stamps = ["2025-10-30T12:00:00Z", "2025-11-14T12:00:00Z"]

        def bars_fn(fd, ld):
            fd_ = _naive(fd)
            ld_ = _naive(ld)
            out = []
            for s in stamps:
                t = _naive(s)
                if bar_in_chunk(t, fd_, ld_, "Minute", 1):
                    out.append(_bar(s, status=None if s.endswith("14T12:00:00Z") else "Closed"))
            return out

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        assert _stamps(dl, "@ES") == [_naive("2025-10-30T12:00")]

    def test_intermediate_chunk_bars_never_dropped(self, tmp_path):
        """An Open status on a NON-final non-empty month's last bar must not
        drop anything — only the single global newest bar is gated."""
        dl = _make_downloader(tmp_path, start_date="2025-10-01")
        stamps = [
            "2025-10-30T12:00:00Z",
            "2025-10-31T23:59:00Z",  # Oct's last bar
            "2025-11-14T12:00:00Z",
            "2025-11-14T12:01:00Z",  # global newest
        ]

        def bars_fn(fd, ld):
            fd_ = _naive(fd)
            ld_ = _naive(ld)
            out = []
            for s in stamps:
                t = _naive(s)
                if bar_in_chunk(t, fd_, ld_, "Minute", 1):
                    status = "Open" if s.endswith("23:59:00Z") else "Closed"
                    out.append(_bar(s, status=status))
            return out

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        # Oct's Open last bar is mid-frame -> kept; only a non-Closed GLOBAL
        # newest would be dropped (this one is Closed).
        assert _stamps(dl, "@ES") == sorted(
            _naive(t) for t in stamps
        )


# ---------------------------------------------------------------------------
# Test 7 — roll detection (each D7 rule)
# ---------------------------------------------------------------------------


class TestRollDetection:
    def test_same_generation_incremental(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        new = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(dl, _router(bars_fn=_windowed(new), underlying="ESH25"), ["@ES"])
        assert stats.outcomes["@ES"] == "appended"

    def test_differing_generation_forces_full(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        stamps = [f"2025-10-{d:02d}T12:00:00Z" for d in range(5, 25)]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps), underlying="ESZ25"),
            ["@ES"],
        )
        assert stats.outcomes["@ES"] == "replaced"
        assert len(_stamps(dl, "@ES")) == len(stamps)
        assert load_sidecar(dl._storage, "@ES").underlying == "ESZ25"

    def test_schema_unknown_forces_full_once(self, tmp_path):
        """Sidecar has an underlying; the field vanished from details ->
        one forced full (fail-safe), then detection disabled."""
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        stamps = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps), underlying=None),
            ["@ES"],
        )
        assert stats.outcomes["@ES"] == "replaced"
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.underlying is None
        assert sidecar.generation_status == "unknown"
        # Next run: null sidecar + absent field -> DISABLED -> incremental.
        stats2 = _run(
            dl,
            _router(bars_fn=_windowed(stamps), underlying=None),
            ["@ES"],
        )
        assert stats2.outcomes["@ES"] in ("unchanged", "appended")

    def test_null_sidecar_underlying_provided_forces_full(self, tmp_path):
        """Never-established generation + field present -> forced full."""
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying=None)
        write_sidecar(
            dl._storage,
            Sidecar(symbol="@ES", interval=1, unit="Minute", underlying=None),
        )
        stamps = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps), underlying="ESH25"),
            ["@ES"],
        )
        assert stats.outcomes["@ES"] == "replaced"

    def test_missing_underlying_symbol_downloads_without_detection(self, tmp_path):
        """Field absent for both runs (contract symbols): detection disabled,
        incremental proceeds and never re-triggers a full."""
        dl = _make_downloader(tmp_path)
        _seed(dl, "ESZ25", ["2025-10-20T12:00:00Z"], underlying=None)
        write_sidecar(
            dl._storage,
            Sidecar(symbol="ESZ25", interval=1, unit="Minute", underlying=None),
        )
        new = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(
            dl, _router(bars_fn=_windowed(new), underlying=None), ["ESZ25"]
        )
        assert stats.outcomes["ESZ25"] == "appended"

    def test_details_failure_skips_before_any_append(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")

        def route(url, *_a, **_kw):
            if "/symbols/" in url:
                raise requests.ConnectionError("details down")
            return _resp({"Bars": [_bar("2025-10-21T12:00:00Z")]})

        stats = _run(dl, route, ["@ES"])
        assert stats.outcomes["@ES"] == "skipped-details"
        assert stats.errors == 1
        # Nothing appended.
        assert _stamps(dl, "@ES") == [_naive("2025-10-20T12:00")]


# ---------------------------------------------------------------------------
# Test 8 — discovery invisibility
# ---------------------------------------------------------------------------


class TestDiscoveryInvisibility:
    def test_artifacts_never_discovered(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"])
        data_dir = Path(dl.config.data_dir)
        # Sidecar, lock, journal, staging, archives, stray tmp.
        (data_dir / ".staging" / "@ES_index_1").mkdir(parents=True)
        (data_dir / ".staging" / "@ES_index_1" / "part-2025-10.parquet").write_bytes(b"x")
        (data_dir / ".staging" / "@ES_index_1.manifest.json").write_text("{}")
        (data_dir / ".journal").mkdir()
        (data_dir / ".journal" / "@ES_index_1.json").write_text("{}")
        (data_dir / ".archive" / "@ES_index_1_1min" / "20250101T000000.000000Z").mkdir(
            parents=True
        )
        (
            data_dir
            / ".archive"
            / "@ES_index_1_1min"
            / "20250101T000000.000000Z"
            / "@ES_index_1_1min.parquet"
        ).write_bytes(b"x")
        (data_dir / ".download.lock").write_text("")
        (data_dir / "@ES_index_1_1min.parquet.tmp").write_bytes(b"x")

        assert dl._storage.list_symbols() == ["@ES"]
        assert detect_storage_format(data_dir) == StorageFormat.SINGLE


# ---------------------------------------------------------------------------
# Test 9 — writer lock
# ---------------------------------------------------------------------------


class TestWriterLock:
    def test_second_run_fails_fast(self, tmp_path):
        with DownloadLock(tmp_path), pytest.raises(LockHeldError), DownloadLock(tmp_path):
            pass

    def test_lock_released_after_holder_killed(self, tmp_path):
        """A killed process releases the OS-level lock automatically (D10)."""
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sys,time;"
                    f"sys.path.insert(0, r'{Path(__file__).resolve().parent.parent}');"
                    "from tradestation.lockfile import DownloadLock;"
                    "from pathlib import Path;"
                    f"lock = DownloadLock(Path(r'{tmp_path}'));"
                    "lock.__enter__();"
                    "print('HELD', flush=True);"
                    "time.sleep(60)"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "HELD"
            with pytest.raises(LockHeldError), DownloadLock(tmp_path):
                pass
            proc.kill()
            proc.wait(timeout=15)
            time.sleep(0.3)
            # OS released the byte range when the process died.
            with DownloadLock(tmp_path):
                pass
        finally:
            if proc.poll() is None:
                proc.kill()


# ---------------------------------------------------------------------------
# Test 10 — validation refusals and caps
# ---------------------------------------------------------------------------


class TestValidation:
    def test_count_ratio_refusal(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", [f"2025-10-{d:02d}T12:00:00Z" for d in range(1, 21)])
        small = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]  # 2 < 0.9*20
        stats = _run(dl, _router(bars_fn=_windowed(small)), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "refused"
        assert stats.errors == 1
        assert len(_stamps(dl, "@ES")) == 20  # untouched
        assert load_sidecar(dl._storage, "@ES").last_refusal is not None

    def test_last_timestamp_regression_refusal(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(
            dl,
            "@ES",
            [f"2025-10-{d:02d}T12:00:00Z" for d in range(1, 25)],
        )
        new = [f"2025-10-{d:02d}T12:00:00Z" for d in range(1, 22)]
        stats = _run(dl, _router(bars_fn=_windowed(new)), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "refused"
        assert _stamps(dl, "@ES")[-1] == _naive("2025-10-24T12:00")

    def test_force_overrides_refusals(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", [f"2025-10-{d:02d}T12:00:00Z" for d in range(1, 21)])
        small = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(small)),
            ["@ES"],
            incremental=False,
            force=True,
        )
        assert stats.outcomes["@ES"] == "replaced"
        assert len(_stamps(dl, "@ES")) == 2

    def test_per_interval_cap_arithmetic(self):
        # ⌊44640/N⌋ + 1: a shifted bar grid (e.g. session open at :30)
        # legitimately fills one extra slot past the month boundary.
        for interval, cap in ((1, 44641), (5, 8929), (15, 2977), (60, 745)):
            assert chunk_cap(datetime(2025, 1, 1), None, "Minute", interval) == cap
        fd = datetime(2025, 10, 1)
        ld = datetime(2025, 11, 1)
        with pytest.raises(ValidationError):
            assert_chunk_cap(8930, fd, ld, "Minute", 5, "@ES")
        assert_chunk_cap(8929, fd, ld, "Minute", 5, "@ES")  # at cap -> ok

    def test_shifted_grid_fits_cap(self):
        # Live repro from the final review: 60-min bars stamped at :30 fill
        # 745 slots in a 31-day month — must not trip the cap.
        fd = datetime(2025, 10, 1)
        ld = datetime(2025, 11, 1)
        stamps = []
        t = fd + timedelta(minutes=30)
        while t - timedelta(minutes=60) < ld:
            if t > fd:
                stamps.append(t)
            t += timedelta(minutes=60)
        assert len(stamps) == 745
        assert_chunk_cap(len(stamps), fd, ld, "Minute", 60, "@ES")

    def test_chunk_cap_violation_hard_fails(self, tmp_path):
        dl = _make_downloader(tmp_path, interval=5)
        # Return 3x the plausible bars for the (single partial) chunk.
        def bars_fn(fd, _ld):
            fd_ = _naive(fd)
            out = []
            t = fd_ + timedelta(minutes=5)
            for _ in range(9000):
                out.append(_bar(t.strftime("%Y-%m-%dT%H:%M:%SZ")))
                t += timedelta(minutes=5)
            return out

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"].startswith("failed-")
        assert dl._storage.load("@ES") is None


# ---------------------------------------------------------------------------
# Test 11 — storage round-trips via the new atomic write paths
# ---------------------------------------------------------------------------


class TestStorageRoundTrips:
    @pytest.mark.parametrize("fmt", ["single", "daily", "monthly"])
    def test_save_load_roundtrip_atomic(self, tmp_path, fmt):
        storage = create_storage(StorageFormat(fmt), tmp_path)
        df = pd.DataFrame(
            {
                "datetime": pd.to_datetime(
                    ["2025-10-30T23:59:00Z", "2025-11-01T00:00:00Z"]
                ),
                "open": [1.0, 2.0],
                "high": [1.0, 2.0],
                "low": [1.0, 2.0],
                "close": [1.0, 2.0],
                "volume": [1, 2],
            }
        )
        storage.save("@ES", df)
        loaded = storage.load("@ES")
        col = (
            loaded.index
            if isinstance(loaded.index, pd.DatetimeIndex)
            else loaded["datetime"]
        )
        assert list(pd.DatetimeIndex(col).strftime("%Y-%m-%dT%H:%M")) == [
            "2025-10-30T23:59",
            "2025-11-01T00:00",
        ]
        assert not list(tmp_path.rglob("*.tmp"))


# ---------------------------------------------------------------------------
# Test 12 — schema normalization (fixed 12 columns)
# ---------------------------------------------------------------------------


class TestSchemaNormalization:
    def test_missing_fields_materialize_na_columns(self, tmp_path):
        dl = _make_downloader(tmp_path)

        def bars_fn(fd, ld):
            t = _naive("2025-10-20T12:00:00Z")
            if not bar_in_chunk(t, _naive(fd), _naive(ld), "Minute", 1):
                return []
            return [
                {
                    "TimeStamp": "2025-10-20T12:00:00Z",
                    "Open": "1",
                    "High": "2",
                    "Low": "1",
                    "Close": "2",
                    "TotalVolume": "5",
                    "BarStatus": "Closed",
                }
            ]

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        df = dl._storage.load("@ES")
        expected = set(_OUTPUT_COLUMNS) - {"datetime"}
        assert expected <= set(df.columns)
        for col in ("up_volume", "down_volume", "up_ticks", "down_ticks",
                    "open_interest", "total_ticks"):
            assert df[col].isna().all()


# ---------------------------------------------------------------------------
# Test 13 — staging discipline (D9)
# ---------------------------------------------------------------------------


def _chunk_calls(mock_get):
    return [
        c
        for c in mock_get.call_args_list
        if "/barcharts/" in c[0][0] and c.kwargs.get("params")
    ]


class TestStagingDiscipline:
    def test_deliberate_full_refetches_every_month(self, tmp_path):
        dl = _make_downloader(tmp_path)
        stamps = ["2025-10-20T12:00:00Z", "2025-11-14T12:00:00Z"]
        with (
            patch("tradestation.downloader.requests.get") as mock_get,
            patch("tradestation.downloader.time.sleep"),
        ):
            mock_get.side_effect = _router(bars_fn=_windowed(stamps))
            dl.download_all(["@ES"], incremental=False)
            first = len(_chunk_calls(mock_get))
            assert first >= 2
            mock_get.reset_mock()
            dl.download_all(["@ES"], incremental=False)
            assert len(_chunk_calls(mock_get)) == first  # no reuse

    def test_crashed_run_staging_reused_on_match(self, tmp_path):
        dl = _make_downloader(tmp_path)
        stamps = ["2025-10-20T12:00:00Z", "2025-11-14T12:00:00Z"]
        fn = _windowed(stamps)

        # Crash after the first month by raising on the second chunk.
        calls = {"n": 0}

        def bars_fn(fd, ld):
            calls["n"] += 1
            if calls["n"] > 1:
                raise requests.ConnectionError("crash")
            return fn(fd, ld)

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.errors == 1
        staging_root = Path(dl.config.data_dir) / ".staging"
        assert (staging_root / "@ES_index_1_1min" / "part-2025-10.parquet").exists()

        # Resume: first month skipped, later months fetched.
        stats2 = _run(
            dl, _router(bars_fn=fn), ["@ES"], incremental=False
        )
        assert stats2.outcomes["@ES"] == "replaced"
        assert _stamps(dl, "@ES") == sorted(
            _naive(t) for t in stamps
        )
        assert not (staging_root / "@ES_index_1_1min").exists()

    def test_mismatched_underlying_discards_staging(self, tmp_path):
        dl = _make_downloader(tmp_path)
        data_dir = Path(dl.config.data_dir)
        folder = dl._storage._get_symbol_folder("@ES")
        staging = StagingArea(data_dir, folder, partitioned=False)
        staging.begin(underlying="OLDU", config_hash=config_hash(dl.config))
        assert staging.parts.exists() or staging.manifest_file.exists()
        # Reopen with the new underlying -> wiped.
        staging2 = StagingArea(data_dir, folder, partitioned=False)
        staging2.begin(underlying="NEWU", config_hash=config_hash(dl.config))
        assert staging2.manifest.underlying == "NEWU"
        assert staging2.manifest.months == {}

    def test_completed_staging_never_reused(self, tmp_path):
        dl = _make_downloader(tmp_path)
        data_dir = Path(dl.config.data_dir)
        folder = dl._storage._get_symbol_folder("@ES")
        staging = StagingArea(data_dir, folder, partitioned=False)
        staging.begin(underlying="ESH25", config_hash=config_hash(dl.config))
        staging.mark_completed()
        staging2 = StagingArea(data_dir, folder, partitioned=False)
        staging2.begin(underlying="ESH25", config_hash=config_hash(dl.config))
        assert staging2.manifest.months == {}
        assert staging2.manifest.state == "in_progress"

    def test_missing_part_refetched(self, tmp_path):
        dl = _make_downloader(tmp_path)
        data_dir = Path(dl.config.data_dir)
        folder = dl._storage._get_symbol_folder("@ES")
        staging = StagingArea(data_dir, folder, partitioned=False)
        staging.begin(underlying="ESH25", config_hash=config_hash(dl.config))
        ld = datetime(2025, 11, 1)
        staging.complete_month(
            "2025-10", ["part-2025-10.parquet"], 1, "Closed", ld
        )
        # The manifest claims October done but the part file is gone/torn.
        assert not staging.month_done("2025-10", ld)

    def test_stale_partial_final_month_refetched(self, tmp_path):
        """A month staged as partial (ld=now) never matches the regenerated
        window after the month ends — it always refetches."""
        dl = _make_downloader(tmp_path)
        data_dir = Path(dl.config.data_dir)
        folder = dl._storage._get_symbol_folder("@ES")
        staging = StagingArea(data_dir, folder, partitioned=False)
        staging.begin(underlying="ESH25", config_hash=config_hash(dl.config))
        staging.parts.mkdir(parents=True, exist_ok=True)
        part = staging.parts / "part-2025-10.parquet"
        pd.DataFrame({"datetime": [_naive("2025-10-20T12:00:00Z")]}).to_parquet(part)
        ld_partial = datetime(2025, 10, 25, 12, 0)  # mid-month "now"
        staging.complete_month("2025-10", [part.name], 1, "Closed", ld_partial)
        # Same regenerated window (in-month resume): reused.
        assert staging.month_done("2025-10", ld_partial)
        # Month boundary crossed: regenerated ld is the month end -> refetch.
        assert not staging.month_done("2025-10", datetime(2025, 11, 1))


# ---------------------------------------------------------------------------
# Test 14 — boundary-bar partition filing (D12)
# ---------------------------------------------------------------------------


class TestBoundaryBarFiling:
    def test_boundary_bar_files_by_own_stamp(self, tmp_path):
        """The month-boundary bar lands in the NEW month's partition for
        daily and monthly layouts — row-identical to the single-file store."""
        stamps = ["2025-10-31T23:59:00Z", "2025-11-01T00:00:00Z"]
        outputs = {}
        for fmt in ("single", "daily", "monthly"):
            dl = _make_downloader(
                tmp_path / fmt, storage_format=StorageFormat(fmt), start_date="2025-10-15"
            )
            stats = _run(
                dl, _router(bars_fn=_windowed(stamps)), ["@ES"], incremental=False
            )
            assert stats.outcomes["@ES"] == "replaced"
            outputs[fmt] = _stamps(dl, "@ES")
        assert outputs["single"] == outputs["daily"] == outputs["monthly"]

        daily_root = tmp_path / "daily" / "@ES_index_1"
        boundary = daily_root / "year=2025" / "month=11" / "day=01" / "@ES_index_1.parquet"
        assert boundary.exists(), "boundary bar must file under its own stamp's day"
        monthly_root = tmp_path / "monthly" / "@ES_index_1"
        boundary_m = monthly_root / "year_month=2025-11" / "data-0.parquet"
        assert boundary_m.exists()

    def test_partitioned_store_survives_full_then_incremental(self, tmp_path):
        """Regression (review 1, HIGH): staged canonical parts must share
        append()'s layout — a mixed-layout concat in load() collapses the
        appended rows to NaT."""
        dl = _make_downloader(
            tmp_path,
            storage_format=StorageFormat("monthly"),
            start_date="2025-10-01",
        )
        stamps = ["2025-10-20T12:00:00Z", "2025-10-20T12:01:00Z"]
        stats = _run(
            dl, _router(bars_fn=_windowed(stamps)), ["@ES"], incremental=False
        )
        assert stats.outcomes["@ES"] == "replaced"

        new_stamp = "2025-10-20T12:02:00Z"
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps + [new_stamp])),
            ["@ES"],
            incremental=True,
        )
        assert stats.outcomes["@ES"] == "appended"
        assert _stamps(dl, "@ES") == [_naive(t) for t in stamps + [new_stamp]]
        df = dl._storage.load("@ES")
        col = df.index if isinstance(df.index, pd.DatetimeIndex) else df["datetime"]
        assert not col.isna().any()

    def test_dropped_open_bar_leaves_no_empty_partition(self, tmp_path):
        """When D14 drops a partition's only bar the staged file is deleted —
        a published 0-row parquet would make get_last_timestamp report NaT
        and crash the next incremental."""
        dl = _make_downloader(
            tmp_path,
            storage_format=StorageFormat("daily"),
            start_date="2025-10-01",
        )

        def bars_fn(fd, ld):
            fd_n, ld_n = _naive(fd), _naive(ld)
            out = []
            for ts, status in (
                ("2025-10-20T12:00:00Z", "Closed"),
                ("2025-11-05T12:00:00Z", "Open"),  # global newest, alone in Nov 5
            ):
                if bar_in_chunk(_naive(ts), fd_n, ld_n, "Minute", 1):
                    out.append(_bar(ts, status=status))
            return out

        stats = _run(dl, _router(bars_fn=bars_fn), ["@ES"], incremental=False)
        assert stats.outcomes["@ES"] == "replaced"
        assert _stamps(dl, "@ES") == [_naive("2025-10-20T12:00:00Z")]
        store_root = Path(dl.config.data_dir) / "@ES_index_1"
        assert not [
            f for f in store_root.rglob("*.parquet") if pd.read_parquet(f).empty
        ]
        assert dl._storage.get_last_timestamp("@ES") == _naive("2025-10-20T12:00:00Z")


# ---------------------------------------------------------------------------
# Test 15 — migration anti-loop / refusal lifecycle
# ---------------------------------------------------------------------------


class TestRefusalLifecycle:
    def _migrate_refusal(self, tmp_path):
        """Seed a storeless-sidecar legacy store, run once -> refused."""
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        # Remove sidecar -> legacy store => migration => forced full => refused.
        from tradestation.sidecar import sidecar_path

        sidecar_path(dl._storage, "@ES").unlink()
        stats = _run(
            dl,
            _router(bars_fn=lambda _fd, _ld: []),  # empty -> D5 refusal
            ["@ES"],
        )
        return dl, stats

    def test_refused_migration_writes_last_refusal_then_skips(self, tmp_path):
        dl, stats = self._migrate_refusal(tmp_path)
        assert stats.outcomes["@ES"] == "refused"
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.last_refusal is not None
        # Refusal sidecar claims no generation for an unestablished store:
        assert sidecar.underlying is None
        assert sidecar.generation_status == "unknown"
        assert sidecar.last_refusal.underlying_at_refusal == "ESH25"

        calls = {"n": 0}

        def bars_fn(_fd, _ld):
            calls["n"] += 1
            return []

        stats2 = _run(dl, _router(bars_fn=bars_fn), ["@ES"])
        assert stats2.outcomes["@ES"] == "skipped-refused"
        assert stats2.errors == 0  # exit 0
        assert calls["n"] == 0  # no download attempted
        assert _stamps(dl, "@ES") == [_naive("2025-10-20T12:00")]

    def test_changed_config_retriggers(self, tmp_path):
        dl, _ = self._migrate_refusal(tmp_path)
        dl.config.start_date = "2025-09-01"  # hash change -> refusal stale
        stats = _run(dl, _router(bars_fn=lambda _fd, _ld: []), ["@ES"])
        assert stats.outcomes["@ES"] == "refused"  # re-attempted, refused again

    def test_changed_underlying_retriggers(self, tmp_path):
        dl, _ = self._migrate_refusal(tmp_path)
        stats = _run(
            dl,
            _router(bars_fn=lambda _fd, _ld: [], underlying="ESZ25"),
            ["@ES"],
        )
        assert stats.outcomes["@ES"] == "refused"

    def test_force_retries_immediately_and_clears(self, tmp_path):
        dl, _ = self._migrate_refusal(tmp_path)
        stamps = [f"2025-10-{d:02d}T12:00:00Z" for d in range(5, 25)]
        stats = _run(
            dl,
            _router(bars_fn=_windowed(stamps)),
            ["@ES"],
            force=True,
        )
        assert stats.outcomes["@ES"] == "replaced"
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.last_refusal is None
        # The run after a successful retry proceeds normally.
        stats2 = _run(dl, _router(bars_fn=_windowed(stamps)), ["@ES"])
        assert stats2.outcomes["@ES"] in ("unchanged", "appended")


# ---------------------------------------------------------------------------
# Test 16 — single-file archive ordering (no canonical gap)
# ---------------------------------------------------------------------------


class TestSingleFileArchiveOrdering:
    def test_canonical_exists_continually_through_publish(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"])
        canonical = dl._storage.canonical_path("@ES")
        observations = []

        import tradestation.atomicio as aio
        import tradestation.swap as swap_mod

        real_rename = aio.rename_with_retry
        real_copy = aio.copy_file

        def obs_rename(src, dst, **kw):
            observations.append(("rename", canonical.exists()))
            return real_rename(src, dst, **kw)

        def obs_copy(src, dst):
            observations.append(("archive-copy", canonical.exists()))
            return real_copy(src, dst)

        stamps = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        with (
            patch.object(aio, "rename_with_retry", side_effect=obs_rename),
            patch.object(swap_mod, "rename_with_retry", side_effect=obs_rename),
            patch.object(swap_mod, "copy_file", side_effect=obs_copy),
            patch.object(aio, "copy_file", side_effect=obs_copy),
            patch("tradestation.downloader.requests.get") as mock_get,
            patch("tradestation.downloader.time.sleep"),
        ):
            mock_get.side_effect = _router(bars_fn=_windowed(stamps))
            stats = dl.download_all(["@ES"], incremental=False)

        assert stats.outcomes["@ES"] == "replaced"
        assert observations, "publish steps were not observed"
        assert all(exists for _, exists in observations)


# ---------------------------------------------------------------------------
# Test 17 — mid-incremental roll (mixed_tail remedy)
# ---------------------------------------------------------------------------


class TestMidIncrementalRoll:
    def test_flip_during_incremental_triggers_full_same_run(self, tmp_path):
        dl = _make_downloader(tmp_path)
        old = [f"2025-10-20T12:0{i}:00Z" for i in range(10)]
        _seed(dl, "@ES", old, underlying="ESH25")
        detail_calls = {"n": 0}
        mixed_seen = {"at_full_entry": None}
        post_roll = old + ["2025-10-21T12:00:00Z", "2025-10-21T12:01:00Z"]

        def underlying_fn(_symbol):
            detail_calls["n"] += 1
            return "ESH25" if detail_calls["n"] == 1 else "ESZ25"

        real_full = dl._download_full

        def spy_full(*args, **kwargs):
            sidecar = load_sidecar(dl._storage, "@ES")
            mixed_seen["at_full_entry"] = sidecar.mixed_tail if sidecar else None
            return real_full(*args, **kwargs)

        bars_fn = _windowed(post_roll)
        with patch.object(dl, "_download_full", side_effect=spy_full):
            stats = _run(
                dl, _router(bars_fn=bars_fn, underlying_fn=underlying_fn), ["@ES"]
            )

        # The appended tail was flagged mixed BEFORE the forced full began.
        assert mixed_seen["at_full_entry"] is True
        assert stats.outcomes["@ES"] == "mixed-tail-replaced"
        # Final store is entirely the post-roll generation.
        assert _stamps(dl, "@ES") == sorted(_naive(t) for t in post_roll)
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.mixed_tail is False
        assert sidecar.underlying == "ESZ25"

    def test_failed_remedy_keeps_flag_and_gates_exports(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        detail_calls = {"n": 0}

        def underlying_fn(_symbol):
            detail_calls["n"] += 1
            return "ESH25" if detail_calls["n"] == 1 else "ESZ25"

        def bars_fn(fd, ld):
            # The incremental walk appends one bar; once the post-walk
            # details call has flipped, the remedy full sees zero bars
            # (delisted post-roll series) -> refused -> flag persists.
            if detail_calls["n"] >= 2:
                return []
            t = _naive("2025-10-21T12:00:00Z")
            if bar_in_chunk(t, _naive(fd), _naive(ld), "Minute", 1):
                return [_bar("2025-10-21T12:00:00Z")]
            return []

        stats = _run(
            dl, _router(bars_fn=bars_fn, underlying_fn=underlying_fn), ["@ES"]
        )
        assert stats.outcomes["@ES"] == "mixed-tail-incomplete"
        assert load_sidecar(dl._storage, "@ES").mixed_tail is True

        # Export gate: the symbol is excluded with warning, export-only runs
        # included; a healthy sibling symbol still exports.
        _seed(dl, "@NQ", ["2025-10-20T12:00:00Z"], underlying="NQH25")
        from tradestation.csv_export import _setup_export

        setup = _setup_export(
            "unused.yaml", ["@ES", "@NQ"], config=dl.config, storage=dl._storage
        )
        assert setup is not None
        _, _, targets, _, _ = setup
        assert "@ES" not in targets
        assert "@NQ" in targets

        # A subsequent run skips on the still-applicable refusal — the
        # flagged store is never touched by the incremental path.
        stats2 = _run(
            dl,
            _router(bars_fn=lambda _fd, _ld: [], underlying="ESZ25"),
            ["@ES"],
        )
        assert stats2.outcomes["@ES"] == "skipped-refused"
        assert load_sidecar(dl._storage, "@ES").mixed_tail is True


# ---------------------------------------------------------------------------
# Test 18 — null-sidecar comparison semantics
# ---------------------------------------------------------------------------


class TestNullSidecarSemantics:
    def test_null_sidecar_plus_underlying_field_forces_full(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying=None)
        write_sidecar(
            dl._storage,
            Sidecar(symbol="@ES", interval=1, unit="Minute", underlying=None),
        )
        stamps = ["2025-10-20T12:00:00Z", "2025-10-21T12:00:00Z"]
        stats = _run(
            dl, _router(bars_fn=_windowed(stamps), underlying="ESH25"), ["@ES"]
        )
        assert stats.outcomes["@ES"] == "replaced"  # lapse re-trigger

    def test_permanently_null_detection_disabled(self, tmp_path):
        dl = _make_downloader(tmp_path)
        _seed(dl, "ESZ25", ["2025-10-20T12:00:00Z"], underlying=None)
        write_sidecar(
            dl._storage,
            Sidecar(symbol="ESZ25", interval=1, unit="Minute", underlying=None),
        )
        same = ["2025-10-20T12:00:00Z"]
        stats = _run(
            dl, _router(bars_fn=_windowed(same), underlying=None), ["ESZ25"]
        )
        assert stats.outcomes["ESZ25"] in ("unchanged", "appended")


# ---------------------------------------------------------------------------
# Final-review regressions: shifted-grid cap, unflagged contamination
# window, torn-partition fail-stop, cleared-flag provenance.
# ---------------------------------------------------------------------------


class TestFinalReviewRegressions:
    def test_walk_failure_after_appends_flags_mixed_tail(self, tmp_path):
        # A chunk fetch dies AFTER bars were published to canonical and the
        # underlying meanwhile flipped: the store is contaminated and must
        # be flagged immediately, not left for the next run to discover.
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        calls = {"bars": 0, "details": 0}

        def underlying_fn(_symbol):
            calls["details"] += 1
            return "ESH25" if calls["details"] == 1 else "ESZ25"

        def bars_fn(_fd, _ld):
            calls["bars"] += 1
            if calls["bars"] > 1:
                raise ApiRequestError("simulated API failure mid-walk")
            return [
                _bar("2025-10-20T13:00:00Z"),
                _bar("2025-10-20T13:01:00Z"),
            ]

        stats = _run(
            dl, _router(bars_fn=bars_fn, underlying_fn=underlying_fn), ["@ES"]
        )
        assert stats.outcomes["@ES"] == "failed-apirequesterror"
        sidecar = load_sidecar(dl._storage, "@ES")
        assert sidecar.mixed_tail is True
        # The appended pre-failure tail is in the store, flagged.
        assert _stamps(dl, "@ES") == sorted(
            _naive(t)
            for t in (
                "2025-10-20T12:00:00Z",
                "2025-10-20T13:00:00Z",
            )
        )

    def test_walk_failure_same_underlying_does_not_flag(self, tmp_path):
        # A failure without a generation flip must NOT poison the sidecar —
        # the store is clean, just incomplete.
        dl = _make_downloader(tmp_path)
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        calls = {"bars": 0}

        def bars_fn(_fd, _ld):
            calls["bars"] += 1
            if calls["bars"] > 1:
                raise ApiRequestError("simulated API failure mid-walk")
            return [
                _bar("2025-10-20T13:00:00Z"),
                _bar("2025-10-20T13:01:00Z"),
            ]

        stats = _run(
            dl, _router(bars_fn=bars_fn, underlying="ESH25"), ["@ES"]
        )
        assert stats.outcomes["@ES"] == "failed-apirequesterror"
        assert load_sidecar(dl._storage, "@ES").mixed_tail is False

    def test_torn_partition_append_fails_loudly(self, tmp_path):
        # A partition whose data pages are corrupt must not be overwritten
        # with only the new rows — the symbol fails instead of losing history.
        dl = _make_downloader(tmp_path, storage_format=StorageFormat("monthly"))
        _seed(dl, "@ES", ["2025-10-20T12:00:00Z"], underlying="ESH25")
        parts = dl._storage._get_partition_files("@ES")
        assert len(parts) == 1
        parts[0].write_bytes(b"not-a-parquet-file")

        new_row = pd.DataFrame(
            {
                "datetime": pd.to_datetime(["2025-10-20T13:00:00Z"]),
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.0],
                "volume": [10],
            }
        )
        with pytest.raises(DownloadError):
            dl._storage.append("@ES", new_row)

    def test_refusal_preserves_cleared_flag(self, tmp_path):
        # --force-empty writes cleared=True; a later refused attempt must
        # not silently drop that provenance marker.
        dl = _make_downloader(tmp_path)
        previous = Sidecar(
            symbol="@ES",
            interval=1,
            unit="Minute",
            cleared=True,
            generation_status="known",
            underlying="ESH25",
        )
        sidecar = refusal_sidecar(
            dl._storage,
            "@ES",
            config=dl.config,
            reason="insufficient data",
            underlying_observed="ESZ25",
            previous=previous,
            store_described=False,
        )
        assert sidecar.cleared is True
        assert sidecar.last_refusal is not None
