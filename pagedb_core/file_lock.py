"""
Cross-platform exclusive lock on a companion file (path + "-lock").

Windows uses msvcrt.locking; Linux/macOS use fcntl.flock.  Both are
released automatically when the process exits (or the lock file handle
is closed), so a crash cannot leave the database locked forever.

An in-process registry also blocks a second Database on the same path
inside one process (OS locks alone are not portable for that case).
"""

from __future__ import annotations

import os
import sys
import threading
from typing import BinaryIO

from pagedb_core.errors import DatabaseLockedError

# Absolute db path -> FileLock still held in this process.
_held: dict[str, "FileLock"] = {}
_held_guard = threading.Lock()


def lock_path_for(db_path: str) -> str:
    """Companion lock file next to the database (e.g. mydb.db-lock)."""
    return db_path + "-lock"


def _locked_message(db_path: str) -> str:
    return (
        f"database is locked: {db_path!r} is already open in another "
        f"process or connection (single-writer lock)"
    )


class FileLock:
    """
    Non-blocking exclusive lock on the companion lock file.

    acquire() raises DatabaseLockedError if the lock cannot be taken.
    release() is idempotent and safe to call after a failed acquire.
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.abs_path = os.path.abspath(db_path)
        self.lock_path = lock_path_for(db_path)
        self._file: BinaryIO | None = None
        self._registered = False

    def acquire(self) -> None:
        """Take the OS lock and register this path in-process."""
        with _held_guard:
            if self.abs_path in _held:
                raise DatabaseLockedError(_locked_message(self.db_path))

            # Create / open the companion file, then lock one byte.
            self._file = open(self.lock_path, "a+b")
            try:
                self._lock_byte(self._file)
            except DatabaseLockedError:
                self._file.close()
                self._file = None
                raise

            _held[self.abs_path] = self
            self._registered = True

    def release(self) -> None:
        """Unlock and close the companion file; clear the registry entry."""
        with _held_guard:
            if self._registered and _held.get(self.abs_path) is self:
                del _held[self.abs_path]
            self._registered = False

            fh = self._file
            self._file = None

        if fh is None:
            return
        try:
            self._unlock_byte(fh)
        except OSError:
            pass
        try:
            fh.close()
        except OSError:
            pass

    # ------------------------------------------------------------------
    # Platform helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _ensure_one_byte(fh: BinaryIO) -> None:
        """msvcrt.locking needs at least one byte present to lock."""
        fh.seek(0, os.SEEK_END)
        if fh.tell() < 1:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)

    def _lock_byte(self, fh: BinaryIO) -> None:
        if sys.platform == "win32":
            import msvcrt

            self._ensure_one_byte(fh)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise DatabaseLockedError(_locked_message(self.db_path)) from exc
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                raise DatabaseLockedError(_locked_message(self.db_path)) from exc

    def _unlock_byte(self, fh: BinaryIO) -> None:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
