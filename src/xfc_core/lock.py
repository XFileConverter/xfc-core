"""A cross-platform exclusive file lock.

The operating system releases the lock when the process that holds it exits or dies, so a lock
that can be taken means its owner is gone. That makes it suitable both for mutual exclusion
(``state/manager.lock``) and for "is this process still running" checks (instance files),
without trusting pids, which get reused.

POSIX uses ``fcntl.flock`` (whole file). Windows uses ``msvcrt.locking`` on one byte at a large
offset, so the lock never blocks reading the file's content.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from .errors import StateError

_WIN_LOCK_OFFSET = 1 << 30


class LockBusy(StateError):
    """The lock is held by another process (or another open handle)."""


class FileLock:
    """An exclusive lock on ``path`` (created if missing).

    ``acquire(timeout=0)`` tries once; a positive timeout retries until then. Two handles in the
    same process exclude each other too.
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def acquire(self, timeout: float = 0.0, poll: float = 0.05) -> FileLock:
        if self._fd is not None:
            raise StateError(f"{self.path} is already locked by this handle")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        while True:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                _lock(fd)
            except OSError:
                os.close(fd)
                if time.monotonic() >= deadline:
                    raise LockBusy(f"{self.path} is locked by another process") from None
                time.sleep(poll)
                continue
            self._fd = fd
            return self

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            _unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> FileLock:
        if self._fd is None:
            self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def is_locked(path: Path | str) -> bool:
    """True if another handle holds the lock on ``path``. A missing file is not locked."""
    p = Path(path)
    if not p.exists():
        return False
    probe = FileLock(p)
    try:
        probe.acquire()
    except LockBusy:
        return True
    except OSError:
        return True  # e.g. no permission to open it: assume someone owns it
    probe.release()
    return False


if sys.platform == "win32":
    import msvcrt

    def _lock(fd: int) -> None:
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
