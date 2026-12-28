"""T0 live probes for the snapshot-consistency plan (section 8, task T0).

Verifies the pinned strict-overlap boundary convention (plan 5.3) against the
live TradeStation API for each bar unit, and the Underlying field behaviour of
the symbol-details endpoint (D7). Results are pinned in
tests/fixtures/t0_boundaries.json; the regression tests consume them.

Run:  uv run python tools/t0_boundary_probes.py
Requires config.yaml credentials. Small, polite: ~12 requests total.
"""

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tradestation.auth import TradeStationAuth
from tradestation.config import load_config

import requests

BASE_URL = "https://api.tradestation.com/v3"
SYMBOL = "@ES"  # liquid, nearly 24h
# Two adjacent month chunks. Both boundaries land mid-session for @ES
# (2024-11-01T00:00Z = Thu 19:00 CT; 2024-12-01T00:00Z = Sat 18:00 CT, closed —
# but the strict-overlap question is which chunk *would* own a bar there, and
# the daily/weekly/monthly bars stamped on those dates are real).
CHUNKS = [
    ("2024-10-01T00:00:00Z", "2024-11-01T00:00:00Z"),
    ("2024-11-01T00:00:00Z", "2024-12-01T00:00:00Z"),
]
UNITS = ["Minute", "Daily", "Weekly", "Monthly"]
DETAIL_SYMBOLS = ["@NG", "@NG=105XN", "NGF26", "@ES", "ESZ25"]
OUT = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "t0_boundaries.json"


def bars(auth, symbol, unit, firstdate, lastdate):
    resp = requests.get(
        f"{BASE_URL}/marketdata/barcharts/{symbol}",
        headers={
            "Authorization": f"Bearer {auth.get_access_token()}",
            "Content-Type": "application/json",
        },
        params={
            "interval": 1,
            "unit": unit,
            "firstdate": firstdate,
            "lastdate": lastdate,
        },
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json().get("Bars", [])


def details(auth, symbol):
    resp = requests.get(
        f"{BASE_URL}/marketdata/symbols/{symbol}",
        headers={
            "Authorization": f"Bearer {auth.get_access_token()}",
            "Content-Type": "application/json",
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def main() -> int:
    config = load_config("config.yaml")
    auth = TradeStationAuth(
        config.client_id, config.client_secret, config.refresh_token
    )
    result = {"probed_at": datetime.now(UTC).isoformat(), "symbol": SYMBOL, "units": {}}

    for unit in UNITS:
        unit_result = []
        for firstdate, lastdate in CHUNKS:
            bs = bars(auth, SYMBOL, unit, firstdate, lastdate)
            stamps = [b["TimeStamp"] for b in bs]
            statuses = sorted({b.get("BarStatus") for b in bs})
            unit_result.append({
                "firstdate": firstdate,
                "lastdate": lastdate,
                "count": len(bs),
                "first_stamp": stamps[0] if stamps else None,
                "last_stamp": stamps[-1] if stamps else None,
                "stamps": stamps if unit != "Minute" else None,
                "bar_statuses_seen": statuses,
                "sample_bar_keys": sorted(bs[0].keys()) if bs else [],
            })
            time.sleep(0.5)
        result["units"][unit] = unit_result
        print(
            f"{unit:8s} chunk1: n={unit_result[0]['count']:>6} "
            f"{unit_result[0]['first_stamp']} .. {unit_result[0]['last_stamp']}"
        )
        print(
            f"{unit:8s} chunk2: n={unit_result[1]['count']:>6} "
            f"{unit_result[1]['first_stamp']} .. {unit_result[1]['last_stamp']}"
        )

    result["details"] = {}
    for symbol in DETAIL_SYMBOLS:
        data = details(auth, symbol)
        entry = {"raw_keys": sorted(data.keys())}
        for s in data.get("Symbols", []):
            entry["symbol_returned"] = s.get("Symbol")
            entry["has_underlying_field"] = "Underlying" in s
            entry["underlying"] = s.get("Underlying")
            entry["asset_type"] = s.get("AssetType")
            entry["root"] = s.get("Root")
        for e in data.get("Errors", []):
            entry.setdefault("errors", []).append(e)
        result["details"][symbol] = entry
        print(
            f"details {symbol:10s} -> {entry.get('symbol_returned')!r} "
            f"Underlying={entry.get('underlying')!r} "
            f"(field present: {entry.get('has_underlying_field')}) "
            f"errors={entry.get('errors')}"
        )
        time.sleep(0.5)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
