"""Resumable full-snapshot staging at month granularity (plan D9/D11).

Layout per store under ``data_dir/.staging/``:

- parts tree ``.staging/<store-safe-name>/`` — for single-file stores a
  ``part-YYYY-MM.parquet`` per chunk; for partitioned stores the staged
  canonical tree itself (``year=.../``, ``year_month=.../``);
- manifest ``.staging/<store-safe-name>.manifest.json`` — deliberately
  OUTSIDE the parts tree: for partitioned formats the parts tree is renamed
  into canonical during the swap and would carry an inside manifest into the
  live store.

Durability ordering (pinned): a month's completion is recorded in the
manifest only after its part is durably written (tmp+replace). At resume,
part existence/validity is re-verified — the manifest is a hint, not proof.
``state`` is ``in_progress`` while chunks are fetched; ``completed`` is
written after final validation passes and before the swap. Reuse requires
``in_progress`` + matching ``underlying`` + matching config hash; anything
else is wiped and restarted. Orphaned staging older than 7 days is swept at
startup.
"""

import json
import logging
import shutil
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

from .atomicio import write_text_atomic
from .storage import read_partition_file

logger = logging.getLogger(__name__)

STAGING_DIRNAME = ".staging"
MANIFEST_SUFFIX = ".manifest.json"
ORPHAN_MAX_AGE_SECONDS = 7 * 24 * 3600


def staging_root(data_dir: Path) -> Path:
    return Path(data_dir) / STAGING_DIRNAME


def store_safe_name(store_folder: str) -> str:
    """Filesystem-safe staging/journal name for a store folder name."""
    return store_folder.replace("/", "_").replace("\\", "_")


def parts_dir(data_dir: Path, store_folder: str) -> Path:
    return staging_root(data_dir) / store_safe_name(store_folder)


def manifest_path(data_dir: Path, store_folder: str) -> Path:
    return staging_root(data_dir) / f"{store_safe_name(store_folder)}{MANIFEST_SUFFIX}"


class Manifest:
    """The staging manifest: run identity + per-month completion state."""

    def __init__(
        self,
        *,
        run_id: str,
        underlying: str | None,
        config_hash: str,
        started_at: str | None = None,
        state: str = "in_progress",
        months: dict | None = None,
    ):
        self.run_id = run_id
        self.state = state  # "in_progress" | "completed"
        self.underlying = underlying
        self.config_hash = config_hash
        self.started_at = started_at or datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        self.months: dict = months or {}  # "YYYY-MM" -> {"part": [names], "bars": n, "done": bool, "last_bar_status": str|None}

    @classmethod
    def new(cls, underlying: str | None, config_hash: str) -> "Manifest":
        return cls(run_id=uuid.uuid4().hex, underlying=underlying, config_hash=config_hash)

    @classmethod
    def load(cls, path: Path) -> "Manifest | None":
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(
                run_id=data["run_id"],
                state=data.get("state", "in_progress"),
                underlying=data.get("underlying"),
                config_hash=data.get("config_hash", ""),
                started_at=data.get("started_at"),
                months=data.get("months") or {},
            )
        except Exception as e:
            logger.warning("Ignoring unreadable staging manifest %s: %s", path, e)
            return None

    def write(self, path: Path) -> None:
        write_text_atomic(
            path,
            json.dumps(
                {
                    "schema_version": 1,
                    "run_id": self.run_id,
                    "state": self.state,
                    "underlying": self.underlying,
                    "config_hash": self.config_hash,
                    "started_at": self.started_at,
                    "months": self.months,
                },
                indent=2,
            )
            + "\n",
        )


class StagingArea:
    """One store's staging state: parts tree + manifest.

    Single-file stores stage one parquet part per month chunk
    (``part-YYYY-MM.parquet``); partitioned stores stage the canonical tree
    itself, filing bars by their own stamp per partition (D12).
    """

    def __init__(self, data_dir: Path, store_folder: str, partitioned: bool):
        self.data_dir = Path(data_dir)
        self.store_folder = store_folder
        self.partitioned = partitioned
        self.parts = parts_dir(data_dir, store_folder)
        self.manifest_file = manifest_path(data_dir, store_folder)
        self.manifest: Manifest | None = None

    # -- lifecycle ---------------------------------------------------------

    def begin(
        self,
        *,
        underlying: str | None,
        config_hash: str,
    ) -> None:
        """Open staging: reuse a compatible in-progress manifest or wipe.

        Reuse requires ``state == "in_progress"`` + matching ``underlying`` +
        matching config hash (D9); anything else is wiped and restarted. A
        completed run's staging is cleaned up at publish, so a deliberate
        ``--full`` always starts fresh — staging is crash-recovery only,
        never a cache for deliberate fresh runs.
        """
        self.manifest = Manifest.load(self.manifest_file)
        reusable = (
            self.manifest is not None
            and self.manifest.state == "in_progress"
            and self.manifest.underlying == underlying
            and self.manifest.config_hash == config_hash
        )
        if reusable:
            logger.info(
                "Resuming interrupted download %s (run %s, %d months staged)",
                self.store_folder,
                self.manifest.run_id,
                sum(1 for m in self.manifest.months.values() if m.get("done")),
            )
        else:
            if self.parts.exists() or self.manifest_file.exists():
                logger.info("Discarding stale staging for %s", self.store_folder)
            self.wipe()
            self.manifest = Manifest.new(underlying=underlying, config_hash=config_hash)
            self.manifest.write(self.manifest_file)

    def wipe(self) -> None:
        """Remove the parts tree and the manifest.

        Strict: a partially-failed rmtree would leave stale parts that
        rglob-assembly could publish into canonical — fail loudly rather
        than risk contaminating a store (review 2, HIGH).
        """
        if self.parts.exists():
            shutil.rmtree(self.parts)
        self.manifest_file.unlink(missing_ok=True)
        self.manifest = None

    def month_done(self, month_key: str, lastdate: datetime) -> bool:
        """Whether ``month_key`` may be skipped at resume.

        Requires a done manifest entry whose recorded chunk-window end
        matches this run's regenerated one AND all recorded part files
        present and loadable (the manifest is a hint, not proof —
        re-verify). The final month's ``ld`` is time-dependent (``now``):
        a partial month staged before a month boundary never matches the
        regenerated full-month window, so it always refetches — a stale
        partial would otherwise gap the month tail permanently (D9's crash
        window rationale).
        """
        if self.manifest is None:
            return False
        entry = self.manifest.months.get(month_key)
        if not entry or not entry.get("done"):
            return False
        if entry.get("ld") != lastdate.isoformat():
            return False
        for name in entry.get("part", []):
            part = self.parts / name
            if not part.exists():
                return False
            try:
                read_partition_file(part)
            except Exception:
                return False
        return True

    def complete_month(
        self,
        month_key: str,
        part_names: list[str],
        bars: int,
        last_bar_status: str | None,
        lastdate: datetime,
        last_bar_stamp: str | None = None,
    ) -> None:
        """Record a month's completion — only AFTER its parts are durable.

        ``last_bar_stamp`` is the newest bar's stamp — recorded so the
        partitioned D14 newest-bar drop can be applied idempotently after
        a crash+resume (the partition tail is compared against it, not
        dropped blindly a second time).
        """
        assert self.manifest is not None
        self.manifest.months[month_key] = {
            "done": True,
            "part": part_names,
            "bars": bars,
            "last_bar_status": last_bar_status,
            "last_bar_stamp": last_bar_stamp,
            "ld": lastdate.isoformat(),
        }
        self.manifest.write(self.manifest_file)

    def mark_completed(self) -> None:
        """``completed`` is written post-validation, pre-swap (D9)."""
        assert self.manifest is not None
        self.manifest.state = "completed"
        self.manifest.write(self.manifest_file)

    def cleanup_after_publish(self) -> None:
        """Remove staging after a successful publish (per layout, D9)."""
        if self.partitioned:
            # The parts tree was renamed into canonical; only the manifest remains.
            self.manifest_file.unlink(missing_ok=True)
        else:
            self.wipe()
        self.manifest = None


def sweep_orphaned_staging(data_dir: Path, now: float | None = None) -> None:
    """Delete staging trees/manifests older than 7 days (D9), logged."""
    root = staging_root(data_dir)
    if not root.exists():
        return
    now = time.time() if now is None else now
    for item in sorted(root.iterdir()):
        try:
            age = now - item.stat().st_mtime
        except OSError:
            continue
        if age <= ORPHAN_MAX_AGE_SECONDS:
            continue
        if item.is_dir():
            newest = max(
                (p.stat().st_mtime for p in item.rglob("*") if p.is_file()),
                default=item.stat().st_mtime,
            )
            age = now - newest
            if age <= ORPHAN_MAX_AGE_SECONDS:
                continue
            logger.warning("Sweeping orphaned staging tree %s (%.1f days old)", item, age / 86400)
            try:
                shutil.rmtree(item)
            except OSError as e:
                # Residue here could be picked up by a matching manifest on
                # a later run — loudly report rather than silently leave it.
                logger.error("Could not fully sweep %s: %s", item, e)
        else:
            logger.warning("Sweeping orphaned staging manifest %s (%.1f days old)", item, age / 86400)
            item.unlink(missing_ok=True)
