"""Single-writer process lock based on a separate ``<db>.lock`` file.

The lock is an OS byte-range lock on the first byte of the lock file,
held for as long as the database is open:

* the lock does not depend on the file merely *existing* - a stale lock
  file left behind by a crashed process is harmless;
* when the owning process dies, the operating system releases the lock
  automatically, so a crash never leaves the database locked;
* a second process (or a second handle in the same process) gets a clear
  :class:`~minidb.errors.DatabaseLockedError`.

On Windows ``msvcrt.locking`` is used.  On other systems (only so the
project also runs there) the equivalent ``fcntl.flock`` is loaded lazily.
"""

from __future__ import annotations

import importlib
import os
from typing import IO, Optional

from minidb.errors import DatabaseLockedError

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - non-Windows fallback
    msvcrt = None  # type: ignore[assignment]


class FileLock:
    """Exclusive, non-blocking lock tied to an open file handle."""

    def __init__(self, db_path: str) -> None:
        self.path = db_path + ".lock"
        self._file: Optional[IO[bytes]] = None

    @property
    def locked(self) -> bool:
        return self._file is not None

    def acquire(self) -> None:
        if self._file is not None:
            return
        f = open(self.path, "a+b")
        try:
            if msvcrt is not None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - exercised only on non-Windows systems
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise DatabaseLockedError(
                f"database is locked: {os.path.basename(self.path[:-5])} is already open in another process"
            ) from None
        self._file = f

    def release(self) -> None:
        f = self._file
        if f is None:
            return
        self._file = None
        try:
            if msvcrt is not None:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:  # pragma: no cover - closing the handle releases it anyway
            pass
        finally:
            f.close()
