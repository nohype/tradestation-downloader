"""Roll/generation detection (plan D7).

The vendor restates continuous-futures history at every roll; the restated
series is a new "generation". The symbol-details endpoint exposes the
current generation through ``Underlying`` (e.g. ``NGG27`` for ``@NG``).
T0-verified: the field is present for plain continuous symbols and entirely
absent for custom continuous (``@NG=105XN``), individual contracts and
equities — see ``tests/fixtures/t0_boundaries.json``.

The fetcher is STRICT: any failure (network, non-200, invalid JSON, missing
symbol entry) raises ``DetailsUnavailable`` — the symbol is skipped, never
appended unprotected. The shared ``metadata.fetch_symbol_details`` helper is
unsuitable here: it swallows per-batch failures.
"""

import logging
import time

import requests

from .auth import TradeStationAuth
from .errors import DetailsUnavailable

logger = logging.getLogger(__name__)

BASE_URL = "https://api.tradestation.com/v3"


def retry_after_seconds(resp: requests.Response, default: int = 60) -> int:
    """Parse the Retry-After header; malformed values get ``default``."""
    try:
        return max(0, int(resp.headers.get("Retry-After", default)))
    except (TypeError, ValueError):
        return default


def fetch_details_strict(auth: TradeStationAuth, symbol: str) -> dict:
    """Fetch one symbol's detail entry; any failure raises DetailsUnavailable.

    One retry is granted for the two recoverable statuses, mirroring the
    bar-fetch policy: 429 waits the Retry-After header; 401 invalidates the
    token once so the retry can re-authenticate.
    """
    url = f"{BASE_URL}/marketdata/symbols/{symbol}"
    retried_429 = False
    retried_401 = False
    while True:
        headers = {
            "Authorization": f"Bearer {auth.get_access_token()}",
            "Content-Type": "application/json",
        }
        try:
            resp = requests.get(url, headers=headers, timeout=30)
        except requests.RequestException as e:
            raise DetailsUnavailable(f"symbol details fetch failed for {symbol}: {e}") from e
        if resp.status_code == 429 and not retried_429:
            retried_429 = True
            wait = retry_after_seconds(resp)
            logger.warning(
                "Rate limited fetching details for %s; waiting %ds", symbol, wait
            )
            time.sleep(wait)
            continue
        if resp.status_code == 401 and not retried_401:
            retried_401 = True
            logger.warning("401 fetching details for %s; refreshing token", symbol)
            auth.invalidate()
            continue
        break
    if resp.status_code != 200:
        raise DetailsUnavailable(
            f"symbol details request for {symbol} failed: "
            f"{resp.status_code} {resp.text[:200]}"
        )
    try:
        data = resp.json()
    except ValueError as e:
        raise DetailsUnavailable(f"invalid JSON in symbol details for {symbol}: {e}") from e
    if not isinstance(data, dict):
        raise DetailsUnavailable(
            f"malformed symbol details payload for {symbol}: expected object"
        )
    entries = data.get("Symbols")
    if not isinstance(entries, list):
        raise DetailsUnavailable(
            f"malformed symbol details payload for {symbol}: 'Symbols' missing or not a list"
        )
    for entry in entries:
        if isinstance(entry, dict) and entry.get("Symbol") == symbol:
            return entry
    errors = data.get("Errors") or []
    detail = "; ".join(
        f"{e.get('Symbol')}: {e.get('Error')} {e.get('Message')}"
        for e in errors
        if isinstance(e, dict)
    )
    raise DetailsUnavailable(
        f"no symbol details returned for {symbol}"
        + (f" ({detail})" if detail else "")
    )


def underlying_of(details: dict) -> str | None:
    """The generation marker: ``Underlying`` when the response provides a
    non-empty value; ``None`` when the field is omitted or empty (individual
    contracts, equities, custom continuous — detection disabled for them)."""
    value = details.get("Underlying")
    return str(value) if value else None


class GenerationCheck:
    """Outcome of comparing a sidecar's generation to the live details."""

    SAME = "same"                    # same generation -> incremental append is safe
    DIFFERS = "differs"              # generation changed -> forced full
    DISABLED = "disabled"            # details omit Underlying -> no detection
    SCHEMA_UNKNOWN = "schema_unknown"  # sidecar non-null but field omitted -> forced full once


def compare_generation(sidecar_underlying: str | None, current_underlying: str | None) -> str:
    """Pinned comparison (D7 incl. the null-comparison rule).

    - ``current is None``: the field was omitted. A non-null sidecar then
      counts as SCHEMA_UNKNOWN -> one forced full (API schema change
      fail-safe); a null sidecar means detection was never possible ->
      DISABLED (no comparison, no re-trigger).
    - ``current`` provided + sidecar ``null``/``unknown`` -> DIFFERS
      (the lapse re-trigger: a never-established generation must not
      receive unprotected appends forever).
    """
    if current_underlying is None:
        return GenerationCheck.SCHEMA_UNKNOWN if sidecar_underlying is not None else GenerationCheck.DISABLED
    if sidecar_underlying is None:
        return GenerationCheck.DIFFERS
    return GenerationCheck.SAME if sidecar_underlying == current_underlying else GenerationCheck.DIFFERS
