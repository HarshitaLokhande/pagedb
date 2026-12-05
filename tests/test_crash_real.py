"""
Real crash-recovery tests: kill a subprocess with os._exit(1), then
reopen the database in this process and check what survived.

These tests exercise the same WAL rules as the simulated Day 4 / Day 6
cases, but with a genuine hard exit (no Python cleanup) in a child
process.  See tests/crash_worker.py for the crash scenarios.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pagedb_core.database import Database
from pagedb_core.file_lock import lock_path_for
from pagedb_core.wal import wal_path_for

# Path to the helper script that performs work then hard-exits.
WORKER = Path(__file__).resolve().parent / "crash_worker.py"
# Project root so the worker can import pagedb_core.
ROOT = Path(__file__).resolve().parents[1]

# Every subprocess call must finish (or be killed by pytest) within this.
SUBPROCESS_TIMEOUT = 30


class TestRealCrashRecovery(unittest.TestCase):
    """Launch crash_worker.py, then reopen the DB and assert recovery."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)  # worker creates a fresh database
        self.wal_path = wal_path_for(self.path)
        self.lock_path = lock_path_for(self.path)

    def tearDown(self) -> None:
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _run_worker(self, crash_point: str) -> subprocess.CompletedProcess:
        """
        Run the crash worker for one scenario.

        Always uses a 30-second timeout.  Expects exit code 1 from
        os._exit(1).  PYTHONPATH includes the project root.
        """
        env = os.environ.copy()
        # Make sure the child can `import pagedb_core`.
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            str(ROOT) + (os.pathsep + existing if existing else "")
        )
        # Parent must not accidentally arm crash hooks.
        env.pop("PAGEDB_CRASH_AT", None)

        return subprocess.run(
            [sys.executable, str(WORKER), self.path, crash_point],
            env=env,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )

    # ------------------------------------------------------------------
    # (a) Autocommit work must survive a hard exit
    # ------------------------------------------------------------------

    def test_crash_after_autocommit_survives(self) -> None:
        """
        After INSERTs in autocommit mode have returned, a hard crash
        must not lose the data (WAL + main file already durable).
        """
        result = self._run_worker("after_autocommit")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )

        db = Database(self.path)
        try:
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice"), (2, "Bob")])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # (b) Open transaction must be discarded
    # ------------------------------------------------------------------

    def test_crash_mid_transaction_discards_uncommitted(self) -> None:
        """
        Crash inside BEGIN ... before COMMIT: uncommitted rows gone,
        earlier autocommit rows still present.
        """
        result = self._run_worker("mid_transaction")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )

        db = Database(self.path)
        try:
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # (c) WAL commit marker durable, main file not yet flushed
    # ------------------------------------------------------------------

    def test_crash_after_wal_commit_recovers(self) -> None:
        """
        Crash after the WAL COMMIT marker (and its fsync) but before
        dirty pages are written to the main .db file.  Reopen must
        redo those committed pages from the WAL.
        """
        result = self._run_worker("after_wal_commit")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )

        db = Database(self.path)
        try:
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # (d) Torn (truncated) last WAL record is ignored
    # ------------------------------------------------------------------

    def test_crash_with_torn_wal_record(self) -> None:
        """
        A truncated last WAL record must not corrupt recovery.
        Previously committed rows survive; the torn insert does not.
        """
        result = self._run_worker("torn_wal")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )

        db = Database(self.path)
        try:
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
