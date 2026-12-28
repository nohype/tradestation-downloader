"""Atomic write and rename helpers (snapshot plan D4).

Every canonical-store write goes through a ``.tmp`` sibling in the same
directory (a suffix that matches no storage glob) followed by ``os.replace``
— a single rename, atomic for files on Windows and POSIX. Renames get
bounded retry-with-backoff on ``PermissionError`` (Windows AV / indexer /
reader locks). Directories are moved with ``os.rename`` under the same retry
policy for the journaled swap protocol (Step 5).

Failure contract: a final ``PermissionError`` raises ``SwapError``; the
staging/tmp content is left in place for inspection and the canonical path
is untouched.
"""

import logging
import os
import time
from pathlib import Path

import pandas as pd

from .errors import SwapError

logger = logging.getLogger(__name__)

# D4: bounded retry-with-backoff on PermissionError for every rename.
_RENAME_BACKOFF = (1.0, 2.0, 4.0, 8.0, 16.0)


def _fsync(path: Path) -> None:
    """Flush one file's data+metadata to disk."""
    # "r+b": Windows' _commit requires a writable handle; a read-only fd
    # fails with EBADF.
    with open(path, "r+b") as f:
        os.fsync(f.fileno())


def fsync_dir(path: Path) -> None:
    """Best-effort fsync of a directory entry (POSIX; absent semantics on Windows)."""
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def rename_with_retry(src: Path, dst: Path, what: str = "file") -> None:
    """``os.rename``/``os.replace`` with bounded PermissionError backoff (D4).

    Files use ``os.replace`` (atomic overwrite); directories use
    ``os.rename`` (the destination must not exist — the swap protocol
    guarantees that).
    """
    attempts = len(_RENAME_BACKOFF) + 1
    for attempt in range(attempts):
        try:
            if src.is_dir():
                os.rename(src, dst)
            else:
                os.replace(src, dst)
            return
        except PermissionError as e:
            if attempt == attempts - 1:
                raise SwapError(
                    f"could not rename {what} {src} -> {dst} after "
                    f"{attempts} attempts: {e}"
                ) from e
            wait = _RENAME_BACKOFF[attempt]
            logger.warning(
                "Rename of %s blocked (%s); retrying in %.0fs "
                "(attempt %d/%d)...",
                what,
                e,
                wait,
                attempt + 1,
                attempts,
            )
            time.sleep(wait)


def unlink_with_retry(path: Path, what: str = "file") -> None:
    """``unlink`` with bounded PermissionError backoff (D4)."""
    attempts = len(_RENAME_BACKOFF) + 1
    for attempt in range(attempts):
        try:
            path.unlink()
            return
        except FileNotFoundError:
            return
        except PermissionError as e:
            if attempt == attempts - 1:
                raise SwapError(
                    f"could not delete {what} {path} after "
                    f"{attempts} attempts: {e}"
                ) from e
            wait = _RENAME_BACKOFF[attempt]
            logger.warning(
                "Delete of %s blocked (%s); retrying in %.0fs "
                "(attempt %d/%d)...",
                what,
                e,
                wait,
                attempt + 1,
                attempts,
            )
            time.sleep(wait)


def write_parquet_atomic(
    df: pd.DataFrame,
    path: Path,
    *,
    index: bool,
    compression: str | None,
) -> None:
    """Write a parquet file atomically: tmp sibling -> fsync -> os.replace.

    The tmp name carries no ``.parquet`` extension, so no storage glob can
    match it (D4).
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        df.to_parquet(tmp, index=index, compression=compression)
        _fsync(tmp)
        rename_with_retry(tmp, path, what="parquet")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def write_text_atomic(path: Path, text: str) -> None:
    """Write a small text/JSON file atomically (sidecars, journals, manifests)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        _fsync(tmp)
        rename_with_retry(tmp, path, what="metadata file")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def copy_file(src: Path, dst: Path) -> None:
    """Copy a file with fsync; used for single-file archives (D6 copy, not rename)."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".tmp")
    try:
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while chunk := fin.read(1 << 20):
                fout.write(chunk)
        _fsync(tmp)
        rename_with_retry(tmp, dst, what="archive copy")
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
