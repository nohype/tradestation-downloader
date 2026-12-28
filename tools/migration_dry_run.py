"""Dry-run the snapshot migration path against a COPY of a real data dir.

Copies the production store to a scratch dir, then drives the real
``download_all`` with the HTTP layer stubbed — no API calls are made.

Two phases:
1. Plain run (no --force): every store lacks a sidecar -> migration notice +
   forced full. The stub returns a few synthetic bars, far below each real
   store's row count, so D13 correctly REFUSES each replacement. Asserts the
   anti-loop: refusals write ``last_refusal`` sidecars; the old canonical
   files are byte-identical afterwards; a second plain run yields
   ``skipped-refused`` without touching the stores.
2. Forced run (--force): bypasses the refusal. Asserts each canonical is
   replaced by the snapshot, the ORIGINAL file is preserved under
   ``.archive/<store>/<stamp>/``, and a sidecar recording the generation is
   written. Staging dirs and journals are gone afterwards.

Usage:
    uv run python tools/migration_dry_run.py [prod_data_dir] [scratch_dir]
"""

import shutil
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tradestation.downloader import TradeStationDownloader
from tradestation.models import DownloadConfig, StorageFormat
from tradestation.sidecar import load_sidecar
from tradestation.storage import create_storage

# Synthetic post-migration snapshot: a couple of well-formed bars inside the
# first chunk window; every other month chunk returns empty.
BARS = [
    {
        "TimeStamp": "2007-01-15T12:00:00Z",
        "Open": "100",
        "High": "101",
        "Low": "99",
        "Close": "100",
        "TotalVolume": "10",
        "BarStatus": "Closed",
    },
    {
        "TimeStamp": "2007-01-15T12:01:00Z",
        "Open": "100",
        "High": "101",
        "Low": "99",
        "Close": "101",
        "TotalVolume": "11",
        "BarStatus": "Closed",
    },
]


def _resp(payload):
    resp = Mock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = payload
    resp.raise_for_status = Mock()
    return resp


def _router(url, *a, **kw):
    if "/symbols/" in url:
        symbol = url.rsplit("/symbols/", 1)[-1]
        return _resp({"Symbols": [{"Symbol": symbol, "Underlying": "GENX"}]})
    params = kw.get("params") or {}
    firstdate = params.get("firstdate", "")
    bars = BARS if firstdate.startswith("2007-01-01") else []
    return _resp({"Bars": bars})


def main() -> int:
    prod = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")
    scratch = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(
        tempfile.mkdtemp(prefix="migration-dry-run-")
    )
    scratch_data = scratch / "data"

    print(f"Copying {prod} -> {scratch_data} ...")
    shutil.copytree(prod, scratch_data)

    storage = create_storage(
        StorageFormat.SINGLE, scratch_data, datetime_index=True, interval=1, unit="Minute"
    )
    symbols = storage.list_symbols()
    print(f"{len(symbols)} unmigrated stores: {symbols}")
    originals = {
        s: (scratch_data / f"{s}_index_1_1min.parquet").read_bytes()
        for s in symbols
    }

    config = DownloadConfig(
        client_id="x",
        client_secret="x",
        refresh_token="x",
        data_dir=str(scratch_data),
        start_date="2007-01-01",
        rate_limit_delay=0,
        max_workers=1,
    )
    dl = TradeStationDownloader(config)
    dl._auth._access_token = "tok"
    dl._auth._token_expiry = datetime.now() + timedelta(hours=1)

    # --- Phase 1: plain run -> migration notice + forced full -> refused ---
    print("\n=== Phase 1: plain run (expect refusals — mock data < 90% of real) ===")
    with (
        patch("tradestation.downloader.requests.get") as mock_get,
        patch("tradestation.downloader.time.sleep"),
    ):
        mock_get.side_effect = _router
        stats = dl.download_all(symbols, incremental=True)

    refusals = sum(1 for v in stats.outcomes.values() if v == "refused")
    print(f"outcomes: {dict(stats.outcomes)}")
    assert refusals == len(symbols), f"expected all refused, got {stats.outcomes}"

    for s in symbols:
        sidecar = load_sidecar(dl._storage, s)
        assert sidecar is not None, f"{s}: no refusal sidecar written"
        assert sidecar.last_refusal is not None, f"{s}: no last_refusal"
        assert sidecar.underlying is None
        current = (scratch_data / f"{s}_index_1_1min.parquet").read_bytes()
        assert current == originals[s], f"{s}: canonical mutated on refusal!"

    print("Phase 1 OK: all refused, last_refusal sidecars, canonicals untouched")

    # Second plain run -> skipped-refused anti-loop, no barchart calls
    print("\n=== Phase 1b: second run (expect skipped-refused, zero API calls) ===")
    barchart_calls = []

    def counting_router(url, *a, **kw):
        if "/barcharts/" in url:
            barchart_calls.append(url)
        return _router(url, *a, **kw)

    with (
        patch("tradestation.downloader.requests.get") as mock_get,
        patch("tradestation.downloader.time.sleep"),
    ):
        mock_get.side_effect = counting_router
        stats = dl.download_all(symbols, incremental=True)

    skipped = sum(1 for v in stats.outcomes.values() if v == "skipped-refused")
    assert skipped == len(symbols), f"expected skipped-refused, got {stats.outcomes}"
    assert not barchart_calls, f"re-download attempted: {barchart_calls[:3]}"
    print("Phase 1b OK: anti-loop holds (no API work, exit-0 outcomes)")

    # --- Phase 2: --force run -> replace + archive + sidecar ---------------
    print("\n=== Phase 2: --force run (expect replaced + archived) ===")
    with (
        patch("tradestation.downloader.requests.get") as mock_get,
        patch("tradestation.downloader.time.sleep"),
    ):
        mock_get.side_effect = _router
        stats = dl.download_all(symbols, incremental=True, force=True)

    replaced = sum(1 for v in stats.outcomes.values() if v == "replaced")
    assert replaced == len(symbols), f"expected replaced, got {stats.outcomes}"

    for s in symbols:
        sidecar = load_sidecar(dl._storage, s)
        assert sidecar is not None, f"{s}: sidecar missing after publish"
        assert sidecar.underlying == "GENX", f"{s}: generation not recorded"
        assert sidecar.last_refusal is None, f"{s}: refusal survived a publish"
        archive_root = scratch_data / ".archive" / f"{s}_index_1_1min"
        stamps = list(archive_root.iterdir())
        assert stamps, f"{s}: no archive created"
        archived = (stamps[0] / f"{s}_index_1_1min.parquet").read_bytes()
        assert archived == originals[s], f"{s}: archive content != original!"
        df = dl._storage.load(s)
        assert df is not None and len(df) == len(BARS)

    assert not list((scratch_data / ".staging").iterdir()), "staging residue"
    journal_dir = scratch_data / ".journal"
    assert not journal_dir.exists() or not list(journal_dir.iterdir())

    print("Phase 2 OK: all replaced, originals archived byte-identically, "
          "sidecars record generation GENX, no staging/journal residue")
    print(f"\nScratch dir kept at: {scratch}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
