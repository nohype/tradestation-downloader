"""Per-store snapshot sidecars (plan D8).

A sidecar records which vendor generation a store holds and the refusal /
mixed-tail lifecycle state. It is written only AFTER a store swap/append
completes — the sidecar never claims a generation newer than the store.

Placement:
- single-file stores: ``<data_dir>/<store_file_stem>.snapshot.json``
  (e.g. ``@NG_index_1_1min.snapshot.json`` — ends ``.json``, cannot match
  the ``*_1min.parquet`` glob);
- partitioned stores: inside the store directory root, e.g.
  ``@NG_index_1/snapshot.meta.json``.
"""

import hashlib
import json
import logging
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .atomicio import write_text_atomic

if TYPE_CHECKING:
    from .models import DownloadConfig
    from .storage import StorageBackend

logger = logging.getLogger(__name__)

SIDECAR_SCHEMA_VERSION = 1
SIDECAR_SUFFIX = ".snapshot.json"
PARTITIONED_SIDECAR_NAME = "snapshot.meta.json"


def _utcnow_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def config_hash(config: "DownloadConfig") -> str:
    """One shared definition (D8/D9): start_date/interval/unit/storage_format/datetime_index."""
    payload = "|".join(
        [
            str(config.start_date),
            str(config.interval),
            str(config.unit),
            config.storage_format.value,
            str(bool(config.datetime_index)),
        ]
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


@dataclass
class Refusal:
    """``last_refusal`` payload (D8)."""

    reason: str
    at: str
    config_hash: str
    underlying_at_refusal: str | None

    def applies(self, current_config_hash: str, current_underlying: str | None) -> bool:
        """The refusal still reflects the store: same config, same generation."""
        return (
            self.config_hash == current_config_hash
            and self.underlying_at_refusal == current_underlying
        )


@dataclass
class Sidecar:
    """Snapshot sidecar contents (D8)."""

    symbol: str
    interval: int
    unit: str
    underlying: str | None = None
    generation_status: str = "unknown"  # "known" | "unknown"
    last_full_completed_at: str | None = None
    last_incremental_at: str | None = None
    last_refusal: Refusal | None = None
    mixed_tail: bool = False
    cleared: bool = False
    schema_version: int = SIDECAR_SCHEMA_VERSION

    def to_dict(self) -> dict:
        data = asdict(self)
        # Field order for human readers of the JSON.
        order = [
            "schema_version", "symbol", "interval", "unit", "underlying",
            "generation_status", "last_full_completed_at", "last_incremental_at",
            "last_refusal", "mixed_tail", "cleared",
        ]
        return {k: data[k] for k in order}

    @classmethod
    def from_dict(cls, data: dict) -> "Sidecar":
        refusal = data.get("last_refusal")
        return cls(
            symbol=data["symbol"],
            interval=data["interval"],
            unit=data["unit"],
            underlying=data.get("underlying"),
            generation_status=data.get("generation_status", "unknown"),
            last_full_completed_at=data.get("last_full_completed_at"),
            last_incremental_at=data.get("last_incremental_at"),
            last_refusal=Refusal(**refusal) if isinstance(refusal, dict) else None,
            mixed_tail=bool(data.get("mixed_tail", False)),
            cleared=bool(data.get("cleared", False)),
            schema_version=data.get("schema_version", SIDECAR_SCHEMA_VERSION),
        )


def sidecar_path(storage: "StorageBackend", symbol: str) -> Path:
    """The sidecar path for ``symbol``'s store under ``storage``."""
    canonical = storage.canonical_path(symbol)
    from .storage import SingleFileStorage

    if isinstance(storage, SingleFileStorage):
        # <canonical file stem>.snapshot.json (e.g. @ES_index_1_5min.snapshot.json)
        return canonical.parent / f"{canonical.stem}{SIDECAR_SUFFIX}"
    return canonical / PARTITIONED_SIDECAR_NAME


def load_sidecar(storage: "StorageBackend", symbol: str) -> Sidecar | None:
    """Read the sidecar; ``None`` if absent or unreadable (warned)."""
    path = sidecar_path(storage, symbol)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sidecar = Sidecar.from_dict(data)
    except Exception as e:
        logger.warning("Ignoring unreadable sidecar %s: %s", path, e)
        return None
    if sidecar.symbol != symbol:
        # A sidecar claiming a different symbol is corrupt — never let it
        # redirect lifecycle decisions for this store.
        logger.warning(
            "Ignoring sidecar %s: records symbol %r, expected %r",
            path,
            sidecar.symbol,
            symbol,
        )
        return None
    return sidecar


def write_sidecar(storage: "StorageBackend", sidecar: Sidecar) -> Path:
    """Persist a sidecar atomically."""
    path = sidecar_path(storage, sidecar.symbol)
    write_text_atomic(path, json.dumps(sidecar.to_dict(), indent=2) + "\n")
    return path


def publish_sidecar(
    storage: "StorageBackend",
    symbol: str,
    *,
    config: "DownloadConfig",
    underlying: str | None,
    full: bool,
    previous: Sidecar | None = None,
) -> Sidecar:
    """Build+write the sidecar for a successful publish (D8 clearing rule).

    Any successful publish (replacement or append) writes the sidecar
    WITHOUT ``last_refusal`` and clears ``mixed_tail`` — the store it now
    describes is coherent. ``underlying=None`` records an unknown generation.
    """
    now = _utcnow_iso()
    sidecar = Sidecar(
        symbol=symbol,
        interval=config.interval,
        unit=config.unit,
        underlying=underlying,
        generation_status="known" if underlying is not None else "unknown",
        last_full_completed_at=now if full else (previous.last_full_completed_at if previous else None),
        last_incremental_at=(previous.last_incremental_at if previous else None) if full else now,
    )
    write_sidecar(storage, sidecar)
    return sidecar


def refusal_sidecar(
    storage: "StorageBackend",
    symbol: str,
    *,
    config: "DownloadConfig",
    reason: str,
    underlying_observed: str | None,
    previous: Sidecar | None,
    store_described: bool,
) -> Sidecar:
    """Build+write the sidecar for a refused/empty-rejected attempt (D8).

    A refusal claims no new generation: the prior sidecar values are
    preserved when it already describes the untouched store
    (``store_described``); otherwise the store's generation was never
    established and the sidecar records ``underlying: null`` / ``unknown``.
    Any existing ``mixed_tail: true`` is preserved — only a successful
    publish clears it.
    """
    if store_described and previous is not None:
        sidecar = previous
    else:
        sidecar = Sidecar(
            symbol=symbol,
            interval=config.interval,
            unit=config.unit,
            underlying=None,
            generation_status="unknown",
            last_full_completed_at=previous.last_full_completed_at if previous else None,
            last_incremental_at=previous.last_incremental_at if previous else None,
            mixed_tail=previous.mixed_tail if previous else False,
            cleared=previous.cleared if previous else False,
        )
    sidecar.last_refusal = Refusal(
        reason=reason,
        at=_utcnow_iso(),
        config_hash=config_hash(config),
        underlying_at_refusal=underlying_observed,
    )
    write_sidecar(storage, sidecar)
    return sidecar


def mixed_tail_sidecar(
    storage: "StorageBackend",
    symbol: str,
    *,
    config: "DownloadConfig",
    previous: Sidecar | None,
) -> Sidecar:
    """Write ``mixed_tail: true`` — the store holds a post-roll tail merged
    onto pre-roll-scale history (D7 mid-walk remedy). Written BEFORE the
    forced full starts so the marker survives whatever happens next. While
    set, the incremental path is structurally blocked and exports exclude
    the symbol.
    """
    sidecar = previous or Sidecar(
        symbol=symbol, interval=config.interval, unit=config.unit
    )
    sidecar.mixed_tail = True
    sidecar.underlying = None
    sidecar.generation_status = "unknown"
    # A stale refusal must not shadow the contaminated store: if it still
    # applied this run would have skipped before the walk began.
    sidecar.last_refusal = None
    write_sidecar(storage, sidecar)
    return sidecar
