"""Canonical-store publish machinery: archives and the journaled swap
(plan D4/D6, Step 5 items 3-6).

Single-file stores publish with one atomic ``os.replace`` — no journal
needed. The previous generation is preserved by COPYING canonical ->
archive immediately before the replace, so the canonical path never ceases
to exist (no reader-visible gap; a crash before the replace leaves the old
canonical fully intact).

Partitioned stores cannot atomically replace a non-empty directory on
Windows, so they publish via the journaled two-rename protocol:

1. staging complete + validated;
2. write journal (canonical, staging, archive paths; state=started), fsync;
3. rename canonical -> archive, update journal in place;
4. rename staging -> canonical, update journal in place;
5. delete journal.

The journal lives in ``data_dir/.journal/`` — outside BOTH the staging and
canonical trees, because the staging directory itself is renamed
mid-protocol; a journal inside it would be carried into the live store.

Recovery (startup scan), pinned: ROLL FORWARD (complete the swap) whenever
the staging tree and archive both exist and canonical is missing; roll
back (restore archive -> canonical) only when the staging tree is missing
or torn. A ``started``-state journal with canonical still in place is
resolved by redoing the protocol — the staged snapshot was fully validated,
so finishing the publish is strictly better than keeping the older
generation.
"""

import json
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path

from .atomicio import _fsync, copy_file, rename_with_retry, write_text_atomic

logger = logging.getLogger(__name__)

ARCHIVE_DIRNAME = ".archive"
JOURNAL_DIRNAME = ".journal"


def _utc_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")


def journal_dir(data_dir: Path) -> Path:
    return Path(data_dir) / JOURNAL_DIRNAME


def journal_path(data_dir: Path, store_safe: str) -> Path:
    return journal_dir(data_dir) / f"{store_safe}.json"


def archive_dir(data_dir: Path, store_safe: str, stamp: str | None = None) -> Path:
    """Archive location for a store's prior generation at ``stamp``."""
    return Path(data_dir) / ARCHIVE_DIRNAME / store_safe / (stamp or _utc_stamp())


# -- single-file publish ----------------------------------------------------


def archive_canonical_file(canonical: Path, store_safe: str) -> Path | None:
    """Copy ``canonical`` into its archive location; None when absent (D6).

    Plain copy: the canonical path must never cease to exist. Called after
    the replacement tmp is fully written and validated, immediately before
    the atomic rename.
    """
    if not canonical.exists():
        return None
    dest = archive_dir(canonical.parent, store_safe) / canonical.name
    copy_file(canonical, dest)
    return dest


def publish_single_file(
    prepared_df,
    canonical: Path,
    *,
    index: bool,
    compression: str | None,
    store_safe: str,
    keep: int = 2,
) -> Path | None:
    """Publish one prepared DataFrame as the canonical parquet file (D4).

    Write tmp -> fsync -> copy-archive canonical -> os.replace(tmp, canonical).
    The archive copy sits between the completed tmp write and the rename so
    the canonical path never ceases to exist and the previous generation is
    preserved before it is overwritten. Returns the archive path (or None
    for a first publish or ``keep == 0``). ``prepared_df`` must already be
    in storage DataFrame form (``_prepare_dataframe`` applied).
    """
    canonical = Path(canonical)
    canonical.parent.mkdir(parents=True, exist_ok=True)
    tmp = canonical.with_name(canonical.name + ".tmp")
    try:
        prepared_df.to_parquet(tmp, index=index, compression=compression)
        _fsync(tmp)
        # keep == 0 keeps nothing — skip the archive copy entirely.
        archive = archive_canonical_file(canonical, store_safe) if keep > 0 else None
        rename_with_retry(tmp, canonical, what="parquet")
        return archive
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


# -- partitioned publish: journaled two-rename swap -------------------------


def _write_journal(path: Path, payload: dict) -> None:
    write_text_atomic(path, json.dumps(payload, indent=2) + "\n")


def swap_staging_to_canonical(
    data_dir: Path,
    store_safe: str,
    canonical: Path,
    staging: Path,
) -> Path | None:
    """Journaled directory swap (Step 5 item 4).

    Returns the archive path when a previous store existed, else None.
    """
    canonical = Path(canonical)
    staging = Path(staging)
    # Crash residue inside the staged tree (aborted atomic writes) must not
    # be carried into canonical by the rename.
    for tmp in staging.rglob("*.tmp"):
        tmp.unlink(missing_ok=True)
    archive = archive_dir(data_dir, store_safe)
    journal = journal_path(data_dir, store_safe)
    payload = {
        "schema_version": 1,
        "store": store_safe,
        "canonical": str(canonical),
        "staging": str(staging),
        "archive": str(archive),
        "state": "started",
    }
    _write_journal(journal, payload)

    had_canonical = canonical.exists()
    if had_canonical:
        # os.rename needs the .archive/<store> parent to exist.
        archive.parent.mkdir(parents=True, exist_ok=True)
        rename_with_retry(canonical, archive, what="canonical store")
        payload["state"] = "canonical_archived"
        _write_journal(journal, payload)

    rename_with_retry(staging, canonical, what="staged store")
    payload["state"] = "staging_moved"
    _write_journal(journal, payload)

    journal.unlink(missing_ok=True)
    return archive if had_canonical else None


def recover_interrupted_swaps(data_dir: Path) -> None:
    """Resolve leftover journals deterministically at startup (Step 5 item 4).

    Roll forward (finish the swap) whenever a validated staging tree is
    present — including the first-publish case where no archive exists
    because ``had_canonical`` was false. A malformed journal is deleted:
    an unparseable journal cannot describe a swap, and leaving it aborts
    every subsequent run. One bad journal never kills the whole scan.
    """
    root = journal_dir(data_dir)
    if not root.exists():
        return
    for journal in sorted(root.glob("*.json")):
        try:
            _recover_one_journal(journal)
        except Exception as e:
            logger.error("Failed to recover swap journal %s: %s", journal, e)


def _recover_one_journal(journal: Path) -> None:
    try:
        payload = json.loads(journal.read_text(encoding="utf-8"))
        canonical = Path(payload["canonical"])
        staging = Path(payload["staging"])
        archive = Path(payload["archive"])
    except Exception as e:
        # A journal we cannot parse protects no recoverable swap — delete it
        # rather than abort every startup (it may be hand-seeded garbage).
        logger.warning("Deleting unreadable swap journal %s: %s", journal, e)
        journal.unlink(missing_ok=True)
        return
    store = payload.get("store", canonical.name)
    logger.warning(
        "Recovering interrupted store swap for %s (journal state %s)",
        store,
        payload.get("state"),
    )
    staging_ok = staging.is_dir() and any(staging.iterdir())
    canonical_ok = canonical.is_dir()
    archive_ok = archive.is_dir()

    if staging_ok and not canonical_ok:
        # Roll forward, covering BOTH cases: archive holds the old
        # generation, OR this was a first publish (had_canonical=False —
        # no archive is ever created). The staged tree was validated.
        if archive_ok:
            logger.warning("Roll forward: moving staged store %s into canonical", staging)
        else:
            logger.warning(
                "Roll forward (first publish, no archive): moving staged "
                "store %s into canonical",
                staging,
            )
        rename_with_retry(staging, canonical, what="staged store")
        journal.unlink(missing_ok=True)
    elif not staging_ok and archive_ok and not canonical_ok:
        # Roll back: staging missing/torn — restore the previous generation.
        logger.warning("Roll back: restoring archive %s to canonical", archive)
        rename_with_retry(archive, canonical, what="archived store")
        journal.unlink(missing_ok=True)
    elif canonical_ok and not staging_ok:
        # Swap already completed (or the journal is stale on a healthy
        # store) — only the journal deletion was lost.
        journal.unlink(missing_ok=True)
    elif canonical_ok and staging_ok:
        # Crashed before the first rename (or partial state): redo the
        # whole protocol — the staged snapshot was validated.
        logger.warning("Completing interrupted swap for %s", store)
        if archive_ok:
            shutil.rmtree(archive, ignore_errors=True)
        archive.parent.mkdir(parents=True, exist_ok=True)
        rename_with_retry(canonical, archive, what="canonical store")
        rename_with_retry(staging, canonical, what="staged store")
        journal.unlink(missing_ok=True)
    elif not canonical_ok and not staging_ok and archive_ok:
        # Only the archive survives — restoring is strictly better than nothing.
        logger.warning("Restoring sole surviving archive %s to canonical", archive)
        rename_with_retry(archive, canonical, what="archived store")
        journal.unlink(missing_ok=True)
    else:
        # Nothing exists to recover (canonical/staging/archive all absent) —
        # the journal records nothing publishable; delete it.
        logger.warning("Deleting vacuous swap journal %s (nothing to recover)", journal)
        journal.unlink(missing_ok=True)


def prune_archives(data_dir: Path, store_safe: str, keep: int) -> None:
    """Keep the ``keep`` most recent archives per store (D6)."""
    if keep <= 0:
        root = Path(data_dir) / ARCHIVE_DIRNAME / store_safe
        if root.exists():
            shutil.rmtree(root, ignore_errors=True)
        return
    root = Path(data_dir) / ARCHIVE_DIRNAME / store_safe
    if not root.exists():
        return
    stamps = sorted(p for p in root.iterdir() if p.is_dir())
    for old in stamps[:-keep]:
        logger.info("Pruning old archive %s (retention %d)", old, keep)
        shutil.rmtree(old, ignore_errors=True)


def sweep_stray_tmp(data_dir: Path) -> None:
    """Delete stray ``*.tmp`` residue under canonical store locations (Step 5.6)."""
    for tmp in Path(data_dir).rglob("*.tmp"):
        if tmp.is_file():
            logger.warning("Removing stray tmp file %s (crash residue)", tmp)
            tmp.unlink(missing_ok=True)
