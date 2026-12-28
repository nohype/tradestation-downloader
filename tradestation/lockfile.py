"""Per-``data_dir`` single-writer lock (plan D10).

``data_dir/.download.lock`` is held with an OS-level byte-range lock:
``msvcrt.locking(LK_NBLCK)`` on Windows, ``fcntl.flock(LOCK_EX|LOCK_NB)`` on
POSIX. Both are released automatically by the OS when the holding process
dies — even on a hard crash — so stale locks are impossible by construction
and no pid-liveness heuristic is needed.

The file is created once and NEVER deleted: deleting it on exit would open
a race (a second process recreating the file while a third still holds a
handle to the old inode). An unlocked leftover file is harmless; only the
byte-range lock state matters. Its content (pid, host, start time) is
informational, used for the conflict message. There is deliberately no
``--break-lock``: a held lock means a live process really holds it.

Documented limitation: byte-range semantics on network shares vary;
multi-host writing to one ``data_dir`` is unsupported.
"""

import json
import logging
import os
import socket
from datetime import UTC, datetime
from pathlib import Path

from .errors import LockHeldError

logger = logging.getLogger(__name__)

LOCK_NAME = ".download.lock"


class DownloadLock:
    """Context manager holding the data_dir writer lock for one run."""

    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.path = self.data_dir / LOCK_NAME
        self._fd: int | None = None

    def _lock_region(self, fd: int) -> None:
        """Attempt the non-blocking OS lock; raises OSError if held."""
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_region(self, fd: int) -> None:
        try:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass

    def _holder_info(self) -> str:
        try:
            # The JSON payload starts at byte 1; byte 0 is the lock region
            # (unreadable while held, and a stray NUL otherwise).
            with open(self.path, "rb") as f:
                f.seek(1)
                data = json.loads(f.read().decode("utf-8"))
            return (
                f"pid {data.get('pid')} on host {data.get('host')} "
                f"since {data.get('started_at')}"
            )
        except Exception:
            return "another process"

    def acquire(self) -> None:
        """Take the lock or raise ``LockHeldError`` naming the holder."""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT)
        try:
            self._lock_region(fd)
        except OSError as e:
            holder = self._holder_info()
            os.close(fd)
            raise LockHeldError(
                f"another download is running ({holder}); wait for it or "
                "investigate that process — staging from any interrupted "
                "earlier run will be reused automatically"
            ) from e
        self._fd = fd
        # Informational content only; the lock itself is what matters.
        payload = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        }
        try:
            os.lseek(fd, 1, os.SEEK_SET)
            os.write(fd, json.dumps(payload).encode())
            os.ftruncate(fd, 1 + len(json.dumps(payload)))
        except OSError:
            pass

    def release(self) -> None:
        """Unlock; the file stays (never deleted — see module docstring)."""
        if self._fd is not None:
            self._unlock_region(self._fd)
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> "DownloadLock":
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()
