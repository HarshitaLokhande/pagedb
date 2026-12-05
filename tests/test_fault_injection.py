"""
Fault-injection tests for WAL recovery (Day 14).

These tests never pull the power cord.  They wrap the real .db / .db-wal
file objects so a test can pretend:

  (a) writes after the last fsync never reached durable storage
  (b) only the first half of a page made it into the main file
  (c) the WAL ends with a truncated (partial) record
  (d) the WAL COMMIT marker is durable, but only some dirty pages
      were copied into the main file
  (+) recovery itself is interrupted, then run again (idempotent)

No production code is required for these hooks — the wrapper lives here.
"""

from __future__ import annotations

import builtins
import os
import tempfile
import unittest
from typing import Any, BinaryIO

from pagedb_core.database import Database
from pagedb_core.file_lock import lock_path_for
from pagedb_core.pager import PAGE_SIZE
from pagedb_core.wal import (
    PAGE_RECORD_SIZE,
    encode_page_record,
    wal_path_for,
)


class SimulatedCrash(Exception):
    """Raised when a fault injector decides the 'process' has crashed."""


class FaultyFile:
    """
    Wrap a real binary file and optionally lie about durability.

    Mental model (two layers)
    -------------------------
    live     — what read/write/seek see right now (includes unsynced data)
    durable  — what would survive a crash (last successful fsync)

    write() updates *live* only.
    flush() does not make data durable (like a real OS page cache).
    fsync() copies live → durable and pushes durable bytes to the real file.
    crash_lose_unsynced() restores durable onto the real file (scenario a).

    Extra knobs (one test arms one knob):
      tear_next_full_page_write — next PAGE_SIZE write keeps only half,
                                  forces it onto durable storage, crashes
      tear_next_wal_write       — next large WAL append keeps only half,
                                  syncs, crashes
      max_main_page_writes      — when armed, allow only N full page writes
                                  to the main file, persist them, then crash
    """

    def __init__(self, real: BinaryIO, label: str, controller: "FaultController"):
        self._real = real
        self.label = label  # "main" or "wal"
        self.controller = controller

        real.seek(0)
        existing = real.read()
        self._live = bytearray(existing)
        self._durable = bytearray(existing)
        self._pos = 0
        self.closed = False

        self.tear_next_full_page_write = False
        self.tear_next_wal_write = False
        self.max_main_page_writes: int | None = None
        self._main_page_writes = 0
        self._limit_armed = False

    # -- file API used by pager.py / wal.py ---------------------------------

    def fileno(self) -> int:
        return self._real.fileno()

    def seek(self, pos: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_SET:
            self._pos = pos
        elif whence == os.SEEK_CUR:
            self._pos += pos
        elif whence == os.SEEK_END:
            self._pos = len(self._live) + pos
        else:
            raise ValueError(f"unsupported whence: {whence}")
        return self._pos

    def tell(self) -> int:
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if size < 0:
            data = bytes(self._live[self._pos :])
            self._pos = len(self._live)
            return data
        end = self._pos + size
        data = bytes(self._live[self._pos : end])
        self._pos = min(end, len(self._live))
        return data

    def write(self, data: bytes) -> int:
        data = bytes(data)

        # (b) Torn page in the main file.
        if (
            self.label == "main"
            and self.tear_next_full_page_write
            and len(data) == PAGE_SIZE
        ):
            self.tear_next_full_page_write = False
            half = data[: PAGE_SIZE // 2]
            self._apply_write(half)
            self._sync_to_durable()
            raise SimulatedCrash("torn main page write")

        # (c) Partial WAL record at end of log.
        if (
            self.label == "wal"
            and self.tear_next_wal_write
            and len(data) >= PAGE_RECORD_SIZE // 2
        ):
            self.tear_next_wal_write = False
            half = data[: max(1, len(data) // 2)]
            self._apply_write(half)
            self._sync_to_durable()
            raise SimulatedCrash("partial WAL record")

        # (d) / recovery: only some full pages reach the main file.
        if (
            self.label == "main"
            and self._limit_armed
            and self.max_main_page_writes is not None
            and len(data) == PAGE_SIZE
        ):
            if self._main_page_writes >= self.max_main_page_writes:
                # Keep pages already written; this one never arrives.
                self._sync_to_durable()
                raise SimulatedCrash("partial main page flush")
            self._main_page_writes += 1

        self._apply_write(data)
        return len(data)

    def flush(self) -> None:
        return None

    def truncate(self, size: int | None = None) -> int:
        if size is None:
            size = self._pos
        if size < len(self._live):
            self._live = self._live[:size]
        else:
            self._live.extend(b"\x00" * (size - len(self._live)))
        return size

    def close(self) -> None:
        # Orderly close: push live → durable (normal db.close() path).
        if not self.closed:
            self._sync_to_durable()
            self._real.close()
            self.closed = True

    # -- helpers ------------------------------------------------------------

    def _apply_write(self, data: bytes) -> None:
        end = self._pos + len(data)
        if end > len(self._live):
            self._live.extend(b"\x00" * (end - len(self._live)))
        self._live[self._pos : end] = data
        self._pos = end

    def _sync_to_durable(self) -> None:
        """fsync semantics: live becomes durable on the real file."""
        self._durable = bytearray(self._live)
        self._real.seek(0)
        self._real.truncate(0)
        self._real.write(self._durable)
        self._real.flush()
        # Must use the *real* fsync — the patched one would recurse here.
        self.controller._real_fsync(self._real.fileno())
        if self.label == "wal":
            self.controller.on_wal_fsync()

    def discard_unsynced(self) -> None:
        """Lose every write since the last fsync; rewrite the real file."""
        self._live = bytearray(self._durable)
        self._real.seek(0)
        self._real.truncate(0)
        self._real.write(self._durable)
        self._real.flush()
        self._pos = 0


class FaultController:
    """
    Owns FaultyFile wrappers plus temporary open/fsync monkeypatches.

        with FaultController(db_path) as fc:
            db = Database(db_path)
            ...
            fc.crash_lose_unsynced()
    """

    def __init__(self, db_path: str):
        self.db_path = db_path
        self.wal_path = wal_path_for(db_path)
        self.files: dict[str, FaultyFile] = {}
        self._real_open = builtins.open
        self._real_fsync = os.fsync
        self._active = False

        self.tear_next_main_page = False
        self.tear_next_wal_record = False
        self.max_main_pages_after_wal_sync: int | None = None
        self._arm_main_limit_on_next_wal_sync = False
        # When True, every new main FaultyFile starts with a page-write limit
        # already armed (used by the recovery-idempotency test).
        self.arm_main_limit_immediately = False
        self.immediate_main_page_limit: int | None = None

    def __enter__(self) -> "FaultController":
        self.install()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.uninstall()
        return False

    def install(self) -> None:
        if self._active:
            return
        controller = self

        def patched_open(path, mode="r", *args, **kwargs):
            path_str = str(path)
            real = controller._real_open(path_str, mode, *args, **kwargs)
            if "b" in mode and (
                path_str == controller.db_path or path_str == controller.wal_path
            ):
                label = "wal" if path_str == controller.wal_path else "main"
                wrapped = FaultyFile(real, label, controller)
                controller._apply_knobs(wrapped)
                controller.files[label] = wrapped
                return wrapped
            return real

        def patched_fsync(fd: int) -> None:
            for faulty in controller.files.values():
                if not faulty.closed and faulty.fileno() == fd:
                    faulty._sync_to_durable()
                    return
            controller._real_fsync(fd)

        builtins.open = patched_open  # type: ignore[assignment]
        os.fsync = patched_fsync  # type: ignore[assignment]
        self._active = True

    def uninstall(self) -> None:
        if not self._active:
            return
        builtins.open = self._real_open  # type: ignore[assignment]
        os.fsync = self._real_fsync  # type: ignore[assignment]
        self._active = False

    def _apply_knobs(self, faulty: FaultyFile) -> None:
        if faulty.label == "main":
            faulty.tear_next_full_page_write = self.tear_next_main_page
            if self.arm_main_limit_immediately and self.immediate_main_page_limit is not None:
                faulty.max_main_page_writes = self.immediate_main_page_limit
                faulty._limit_armed = True
                faulty._main_page_writes = 0
            elif self.max_main_pages_after_wal_sync is not None:
                faulty.max_main_page_writes = self.max_main_pages_after_wal_sync
        if faulty.label == "wal":
            faulty.tear_next_wal_write = self.tear_next_wal_record

    def on_wal_fsync(self) -> None:
        """After a WAL fsync, optionally arm the main-file page-write limit."""
        if self._arm_main_limit_on_next_wal_sync:
            self._arm_main_limit_on_next_wal_sync = False
            main = self.files.get("main")
            if main is not None:
                main._limit_armed = True
                main._main_page_writes = 0
                main.max_main_page_writes = self.max_main_pages_after_wal_sync

    def arm_torn_main_page(self) -> None:
        self.tear_next_main_page = True
        main = self.files.get("main")
        if main is not None:
            main.tear_next_full_page_write = True

    def arm_torn_wal_record(self) -> None:
        self.tear_next_wal_record = True
        wal = self.files.get("wal")
        if wal is not None:
            wal.tear_next_wal_write = True

    def arm_partial_main_flush(self, max_pages: int) -> None:
        """
        After the *next* WAL fsync (COMMIT marker), allow only `max_pages`
        full-page writes to the main file, then crash.
        """
        self.max_main_pages_after_wal_sync = max_pages
        self._arm_main_limit_on_next_wal_sync = True

    def arm_recovery_page_limit(self, max_pages: int) -> None:
        """Limit main-file page writes starting immediately (for redo tests)."""
        self.arm_main_limit_immediately = True
        self.immediate_main_page_limit = max_pages

    def crash_lose_unsynced(self) -> None:
        """Scenario (a): discard every file's writes since the last fsync."""
        for faulty in list(self.files.values()):
            if not faulty.closed:
                faulty.discard_unsynced()
        raise SimulatedCrash("lost writes since last fsync")


def _cleanup(*paths: str) -> None:
    for p in paths:
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def _rows(db: Database) -> list[tuple[Any, ...]]:
    return list(db.execute("SELECT * FROM users")["rows"])


def _check_all_trees(db: Database) -> None:
    for tree in db.trees.values():
        tree.check_invariants()


def _abandon(db: Database | None) -> None:
    """Drop handles after a crash without syncing live → durable again."""
    if db is None:
        return
    try:
        pager = db.pager
        for handle in (getattr(pager, "_file", None), getattr(pager._wal, "_file", None)):
            if handle is None:
                continue
            try:
                if isinstance(handle, FaultyFile):
                    if not handle.closed:
                        handle._real.close()
                        handle.closed = True
                elif not getattr(handle, "closed", True):
                    handle.close()
            except Exception:
                pass
    except Exception:
        pass
    # Process death would release the OS file lock and clear this
    # process's lock registry — simulate that so reopen can succeed.
    try:
        lock = getattr(db, "_file_lock", None)
        if lock is not None:
            lock.release()
    except Exception:
        pass


class TestFaultInjection(unittest.TestCase):
    """Each test uses a fresh temp path and a FaultController wrapper."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)

    def tearDown(self) -> None:
        _cleanup(self.path, self.wal_path, lock_path_for(self.path))

    def _reopen_and_assert(
        self,
        *,
        expect_present: list[tuple[Any, ...]],
        expect_absent_ids: list[int],
    ) -> None:
        """Open cleanly (no injector) and check rows + invariants."""
        db = Database(self.path)
        try:
            rows = _rows(db)
            self.assertEqual(rows, expect_present)
            present_ids = {r[0] for r in rows}
            for bad_id in expect_absent_ids:
                self.assertNotIn(bad_id, present_ids)
            _check_all_trees(db)
        finally:
            db.close()

    # ------------------------------------------------------------------
    # (a) Dropped writes since last fsync
    # ------------------------------------------------------------------

    def test_a_dropped_writes_since_last_fsync(self) -> None:
        """
        Committed work fsync'd the WAL; uncommitted work did not.
        A crash that drops unsynced bytes must keep Alice and lose Bob.
        """
        db = None
        with FaultController(self.path) as fc:
            db = Database(self.path)
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("COMMIT")  # WAL commit marker + fsync

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            # No COMMIT — Bob's WAL pages were appended with sync=False.

            try:
                fc.crash_lose_unsynced()
            except SimulatedCrash:
                pass
            _abandon(db)
            db = None

        self._reopen_and_assert(
            expect_present=[(1, "Alice")],
            expect_absent_ids=[2],
        )

    # ------------------------------------------------------------------
    # (b) Torn page write to the main file
    # ------------------------------------------------------------------

    def test_b_torn_main_page_write(self) -> None:
        """
        WAL has a full committed page image; the main file only got half.
        Recovery must rewrite the full page.  Uncommitted Bob stays out.
        """
        db = None
        with FaultController(self.path) as fc:
            db = Database(self.path)
            db.execute("CREATE TABLE users (id INT, name TEXT)")

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            fc.arm_torn_main_page()
            try:
                db.execute("COMMIT")
            except SimulatedCrash:
                pass
            _abandon(db)
            db = None

        # Uncommitted PAGE record after the commit marker — must be ignored.
        with open(self.wal_path, "ab") as f:
            f.write(encode_page_record(1, b"B" * PAGE_SIZE))
            f.flush()
            os.fsync(f.fileno())

        self._reopen_and_assert(
            expect_present=[(1, "Alice")],
            expect_absent_ids=[2],
        )

    # ------------------------------------------------------------------
    # (c) Partial WAL record at end of file
    # ------------------------------------------------------------------

    def test_c_partial_wal_record(self) -> None:
        """
        Alice is fully committed.  Bob's WAL append is torn in half.
        Recovery ignores the truncated tail; Alice remains.
        """
        db = None
        with FaultController(self.path) as fc:
            db = Database(self.path)
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("COMMIT")

            fc.arm_torn_wal_record()
            try:
                db.execute("INSERT INTO users VALUES (2, 'Bob')")
            except SimulatedCrash:
                pass
            _abandon(db)
            db = None

        self._reopen_and_assert(
            expect_present=[(1, "Alice")],
            expect_absent_ids=[2],
        )

    # ------------------------------------------------------------------
    # (d) WAL commit durable, only some main pages flushed
    # ------------------------------------------------------------------

    def test_d_partial_main_flush_after_wal_commit(self) -> None:
        """
        After the COMMIT marker is fsynced, only one dirty page reaches
        the main file before the crash.  Recovery redos the whole
        committed transaction.  An uncommitted Carol tail must not appear.
        """
        db = None
        with FaultController(self.path) as fc:
            db = Database(self.path)
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")  # durable

            # Capture uncommitted Carol WAL bytes, then roll them back so
            # we can splice them on after Bob's crash.
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            wal_file = db.pager._wal._file
            assert isinstance(wal_file, FaultyFile)
            carol_tail = bytes(wal_file._live[db.pager._txn_wal_pos :])
            db.execute("ROLLBACK")

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            fc.arm_partial_main_flush(max_pages=1)
            try:
                db.execute("COMMIT")
            except SimulatedCrash:
                pass
            _abandon(db)
            db = None

        self.assertGreater(len(carol_tail), 0)
        with open(self.wal_path, "ab") as f:
            f.write(carol_tail)
            f.flush()
            os.fsync(f.fileno())

        self._reopen_and_assert(
            expect_present=[(1, "Alice"), (2, "Bob")],
            expect_absent_ids=[3],
        )

    # ------------------------------------------------------------------
    # (+) Recovery is idempotent
    # ------------------------------------------------------------------

    def test_recovery_is_idempotent(self) -> None:
        """
        Crash halfway through redo, open again, get the same final state.
        """
        # Build Alice+Bob committed, then leave main stale with WAL intact.
        db = Database(self.path)
        db.execute("CREATE TABLE users (id INT, name TEXT)")
        db.execute("INSERT INTO users VALUES (1, 'Alice')")
        db.close()

        db = Database(self.path)
        db.execute("BEGIN")
        db.execute("INSERT INTO users VALUES (2, 'Bob')")
        with open(self.path, "rb") as f:
            main_before = f.read()
        db.execute("COMMIT")
        with open(self.wal_path, "rb") as f:
            wal_bytes = f.read()
        db.close()

        # Disk looks like: WAL commit finished, main flush did not.
        with open(self.path, "wb") as f:
            f.write(main_before)
            f.flush()
            os.fsync(f.fileno())
        with open(self.wal_path, "wb") as f:
            f.write(wal_bytes)
            f.flush()
            os.fsync(f.fileno())
        self.assertGreater(len(wal_bytes), 0)

        # First recovery: redo one page, then crash before checkpoint.
        crashed = False
        with FaultController(self.path) as fc:
            fc.arm_recovery_page_limit(max_pages=1)
            try:
                Database(self.path)
            except SimulatedCrash:
                crashed = True
            # Leave durable partial redo on disk; close real fds only.
            for faulty in list(fc.files.values()):
                if not faulty.closed:
                    try:
                        faulty._real.close()
                    except Exception:
                        pass
                    faulty.closed = True

        self.assertTrue(crashed, "first recovery should have crashed")
        self.assertTrue(os.path.exists(self.wal_path))
        self.assertGreater(os.path.getsize(self.wal_path), 0)

        # Second recovery finishes; same answer as a third clean open.
        db2 = Database(self.path)
        try:
            self.assertEqual(_rows(db2), [(1, "Alice"), (2, "Bob")])
            _check_all_trees(db2)
        finally:
            db2.close()

        db3 = Database(self.path)
        try:
            self.assertEqual(_rows(db3), [(1, "Alice"), (2, "Bob")])
            _check_all_trees(db3)
        finally:
            db3.close()


if __name__ == "__main__":
    unittest.main()
