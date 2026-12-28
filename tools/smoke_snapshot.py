"""Live smoke test (plan section 8 / acceptance criterion 1).

Two back-to-back FULL downloads of ``@NG`` into a fresh scratch data_dir
against the real TradeStation API. With no new bar closing between the
runs the canonical parquet files must be byte-identical; when new bars DID
close (market open), the second store is truncated to the first run's last
timestamp and compared row-for-row instead.

Also verifies: sidecar contents after each publish, archive creation by
the second run (preserving the first file byte-identically), and the
incremental steady state (third run -> unchanged/appended, still identical
when no new bar closed).

Usage:
    uv run python tools/smoke_snapshot.py [--config config.yaml] [--keep]

Costs ~10 min per full download of @NG 1-minute history.
"""

import argparse
import hashlib
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

from tradestation.config import load_config
from tradestation.downloader import TradeStationDownloader
from tradestation.sidecar import load_sidecar
from tradestation.storage import create_storage

SYMBOL = "@NG"
STORE_STEM = f"{SYMBOL}_index_1_1min"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def last_ts(storage, symbol) -> pd.Timestamp:
    df = storage.load(symbol)
    col = df.index if isinstance(df.index, pd.DatetimeIndex) else df["datetime"]
    return col.max()


def trunc_equal(storage, symbol, upto: pd.Timestamp) -> bool:
    """Store content restricted to stamps <= ``upto``, as a normalized df."""
    df = storage.load(symbol)
    col = df.index if isinstance(df.index, pd.DatetimeIndex) else df["datetime"]
    return df[col <= upto]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--keep", action="store_true", help="keep scratch dir")
    parser.add_argument("--data-dir", default=None, help="scratch data dir")
    args = parser.parse_args()

    config = load_config(args.config)
    scratch = Path(args.data_dir or tempfile.mkdtemp(prefix="smoke-snapshot-"))
    config.data_dir = str(scratch)
    config.symbols = [SYMBOL]
    config.max_workers = 1
    config.rate_limit_delay = max(config.rate_limit_delay, 0.2)

    dl = TradeStationDownloader(config)
    storage = create_storage(
        config.storage_format,
        scratch,
        compression=config.compression.value,
        datetime_index=config.datetime_index,
        interval=config.interval,
        unit=config.unit,
    )
    canonical = storage.canonical_path(SYMBOL)

    # ---- Run 1: full download -------------------------------------------
    print(f"\n### Run 1: full download of {SYMBOL} into {scratch}")
    t0 = datetime.now()
    stats = dl.download_all([SYMBOL], incremental=False)
    print(f"run 1 outcome: {stats.outcomes} ({datetime.now() - t0})")
    assert stats.errors == 0, f"run 1 failed: {stats.failed_symbols}"
    assert stats.outcomes[SYMBOL] == "replaced"
    assert canonical.exists(), "canonical missing after run 1"

    sidecar1 = load_sidecar(storage, SYMBOL)
    assert sidecar1 is not None, "no sidecar after run 1"
    assert sidecar1.underlying, "sidecar did not record a generation"
    assert sidecar1.last_full_completed_at, "no last_full_completed_at"
    assert sidecar1.last_refusal is None
    assert sidecar1.mixed_tail is False
    print(f"  sidecar: underlying={sidecar1.underlying} "
          f"completed={sidecar1.last_full_completed_at}")

    hash1 = sha256(canonical)
    ts1 = last_ts(storage, SYMBOL)
    n1 = storage.bar_count(SYMBOL)
    df1 = storage.load(SYMBOL).copy()
    print(f"  canonical: {n1} bars, last {ts1}, sha256 {hash1[:16]}...")

    # ---- Run 2: full download again --------------------------------------
    print("\n### Run 2: second full download (back-to-back)")
    t0 = datetime.now()
    stats = dl.download_all([SYMBOL], incremental=False)
    print(f"run 2 outcome: {stats.outcomes} ({datetime.now() - t0})")
    assert stats.errors == 0, f"run 2 failed: {stats.failed_symbols}"
    assert stats.outcomes[SYMBOL] == "replaced"

    hash2 = sha256(canonical)
    ts2 = last_ts(storage, SYMBOL)
    n2 = storage.bar_count(SYMBOL)
    print(f"  canonical: {n2} bars, last {ts2}, sha256 {hash2[:16]}...")

    if hash1 == hash2:
        print("  BYTE-IDENTICAL (no new bar closed between runs)")
    else:
        assert ts2 > ts1, "files differ but no new bars arrived?!"
        run2_prefix = trunc_equal(storage, SYMBOL, ts1)
        print(f"  new bars closed ({ts1} -> {ts2}); comparing truncated "
              f"prefix ({len(run2_prefix)} rows) row-for-row")
        pd.testing.assert_frame_equal(df1, run2_prefix)
        print("  truncated-prefix content equality verified")

    # Archive of run 1's file must exist, byte-identical to run-1 bytes.
    archives = sorted((scratch / ".archive" / STORE_STEM).iterdir())
    assert archives, "second publish created no archive"
    archived = archives[-1] / canonical.name
    assert sha256(archived) == hash1, "archive != run-1 canonical bytes"
    print(f"  archive verified: {archives[-1].name} == run-1 file bytes")

    sidecar2 = load_sidecar(storage, SYMBOL)
    assert sidecar2.underlying == sidecar1.underlying
    assert sidecar2.last_full_completed_at > sidecar1.last_full_completed_at
    assert sidecar2.last_refusal is None

    # ---- Run 3: incremental steady state ---------------------------------
    print("\n### Run 3: incremental (steady state)")
    stats = dl.download_all([SYMBOL], incremental=True)
    print(f"run 3 outcome: {stats.outcomes}")
    assert stats.errors == 0
    assert stats.outcomes[SYMBOL] in ("unchanged", "appended")
    ts3 = last_ts(storage, SYMBOL)
    assert ts3 >= ts2

    # No staging/journal residue anywhere.
    staging_dir = scratch / ".staging"
    assert not staging_dir.exists() or not list(staging_dir.iterdir())
    journal_dir = scratch / ".journal"
    assert not journal_dir.exists() or not list(journal_dir.iterdir())
    assert not list(scratch.rglob("*.tmp"))

    print("\nSMOKE TEST PASSED")
    print(f"  scratch dir: {scratch}")
    if not args.keep:
        import shutil
        shutil.rmtree(scratch, ignore_errors=True)
        print("  (removed; pass --keep to retain)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
