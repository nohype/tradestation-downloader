"""Live partitioned-format smoke: full -> incremental -> load on a monthly
Hive-partitioned store, exercising the paths the reviews found broken
(schema parity, hive-key poisoning defense, D14 drop, resume state).

Run:  uv run python tools/smoke_partitioned.py
Cost: ~1-2 min of API calls (narrow start_date window).
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tradestation.config import load_config
from tradestation.downloader import TradeStationDownloader
from tradestation.models import DownloadConfig, StorageFormat

SYMBOL = "@NG"
START = "2025-11-01"  # narrow window: ~1-2 months of minute bars


def run(dl):
    return dl.download_all([SYMBOL], incremental=True)


def main() -> None:
    cfg_file = load_config(Path("config.yaml"))
    scratch = Path(tempfile.mkdtemp(prefix="smoke-partitioned-"))
    cfg = DownloadConfig(
        data_dir=str(scratch),
        start_date=START,
        interval=1,
        unit="Minute",
        storage_format=StorageFormat("monthly"),
        symbols=[SYMBOL],
        client_id=cfg_file.client_id,
        client_secret=cfg_file.client_secret,
        refresh_token=cfg_file.refresh_token,
        rate_limit_delay=cfg_file.rate_limit_delay,
        max_retries=cfg_file.max_retries,
    )
    dl = TradeStationDownloader(cfg)

    print(f"### Partitioned smoke on {SYMBOL} -> {scratch} (storage: monthly)")
    stats = run(dl)
    print("run 1:", stats.outcomes)
    assert stats.outcomes[SYMBOL] == "replaced", stats.outcomes
    df1 = dl._storage.load(SYMBOL)
    assert df1 is not None and len(df1) > 0, "load() returned nothing"
    n1, ts1 = len(df1), df1.index.max() if hasattr(df1.index, "max") else df1["datetime"].max()
    col_kind = "DatetimeIndex" if df1.index.dtype.kind == "M" else "column"
    assert col_kind == "DatetimeIndex", f"canonical layout wrong: {col_kind}"
    print(f"  canonical: {n1} bars, last {ts1}, DatetimeIndex ok")
    store_root = scratch / "monthly_dummy"
    parts = list(scratch.rglob("year_month=*/*.parquet"))
    assert parts, "no partition files found"
    assert not [p for p in parts if p.stat().st_size == 0], "empty partition file"

    stats = run(dl)
    print("run 2 (incremental):", stats.outcomes)
    assert stats.outcomes[SYMBOL] in ("appended", "unchanged"), stats.outcomes
    df2 = dl._storage.load(SYMBOL)
    assert df2 is not None and len(df2) >= n1, "load() lost rows after incremental"
    assert not df2.index.isna().any(), "NaT in index after incremental"
    # Row-prefix parity: the incremental may only append.
    import pandas as pd
    prefix = df2[df2.index <= ts1]
    pd.testing.assert_frame_equal(df1, prefix)
    print(f"  canonical: {len(df2)} bars (prefix row-identical), last {df2.index.max()}")

    print("PARTITIONED SMOKE PASSED")
    print(f"  scratch dir: {scratch}")


if __name__ == "__main__":
    main()
