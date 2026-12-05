"""
Single-writer file-lock tests (Day 15).

Covers:
  - second Database on the same path in this process → DatabaseLockedError
  - subprocess holding the DB → parent gets DatabaseLockedError
  - subprocess dies with os._exit → parent can open again
  - close then reopen in the same process works
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from pagedb_core.database import Database
from pagedb_core.errors import DatabaseLockedError
from pagedb_core.file_lock import lock_path_for
from pagedb_core.wal import wal_path_for

WORKER = Path(__file__).resolve().parent / "lock_worker.py"
ROOT = Path(__file__).resolve().parents[1]
SUBPROCESS_TIMEOUT = 30


class TestFileLock(unittest.TestCase):
    """Each test gets a fresh temporary database path."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)
        self.lock_path = lock_path_for(self.path)

    def tearDown(self) -> None:
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _worker_env(self) -> dict[str, str]:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            str(ROOT) + (os.pathsep + existing if existing else "")
        )
        env.pop("PAGEDB_CRASH_AT", None)
        return env

    def _wait_ready(self, proc: subprocess.Popen[str]) -> None:
        """Read until the worker prints READY (with an overall timeout)."""
        assert proc.stdout is not None
        # communicate-style read with timeout via wait on the process
        # would consume all output; we only need the first line.
        line = proc.stdout.readline()
        if "READY" not in line:
            # Drain stderr for a useful failure message.
            err = ""
            if proc.stderr is not None:
                try:
                    err = proc.stderr.read()
                except Exception:
                    pass
            self.fail(
                f"worker did not print READY; stdout={line!r} stderr={err!r} "
                f"returncode={proc.poll()}"
            )

    # ------------------------------------------------------------------
    # Same process
    # ------------------------------------------------------------------

    def test_second_open_same_process_raises(self) -> None:
        db = Database(self.path)
        try:
            with self.assertRaises(DatabaseLockedError) as ctx:
                Database(self.path)
            msg = str(ctx.exception).lower()
            self.assertIn("locked", msg)
        finally:
            db.close()

    def test_close_then_reopen_works(self) -> None:
        db = Database(self.path)
        db.execute("CREATE TABLE users (id INT, name TEXT)")
        db.execute("INSERT INTO users VALUES (1, 'Alice')")
        db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db2.close()

    def test_execute_serializes_threads(self) -> None:
        """Two threads on one Database must not interleave statements."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            errors: list[BaseException] = []
            barrier = threading.Barrier(2)

            def worker(start_id: int) -> None:
                try:
                    barrier.wait(timeout=SUBPROCESS_TIMEOUT)
                    for i in range(20):
                        db.execute(
                            f"INSERT INTO t VALUES ({start_id + i}, 'x')"
                        )
                except BaseException as exc:  # noqa: BLE001 — collect for parent
                    errors.append(exc)

            t1 = threading.Thread(target=worker, args=(1,))
            t2 = threading.Thread(target=worker, args=(100,))
            t1.start()
            t2.start()
            t1.join(timeout=SUBPROCESS_TIMEOUT)
            t2.join(timeout=SUBPROCESS_TIMEOUT)
            self.assertFalse(t1.is_alive())
            self.assertFalse(t2.is_alive())
            self.assertEqual(errors, [])

            rows = db.execute("SELECT * FROM t")["rows"]
            self.assertEqual(len(rows), 40)
            ids = sorted(r[0] for r in rows)
            self.assertEqual(ids, list(range(1, 21)) + list(range(100, 120)))
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Cross process
    # ------------------------------------------------------------------

    def test_subprocess_holding_blocks_parent(self) -> None:
        # Seed a file so the child has something to open.
        seed = Database(self.path)
        seed.execute("CREATE TABLE users (id INT, name TEXT)")
        seed.close()

        proc = subprocess.Popen(
            [sys.executable, str(WORKER), self.path, "hold"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._worker_env(),
        )
        try:
            self._wait_ready(proc)
            with self.assertRaises(DatabaseLockedError) as ctx:
                Database(self.path)
            self.assertIn("locked", str(ctx.exception).lower())
        finally:
            if proc.stdin is not None:
                try:
                    proc.stdin.write("\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                proc.wait(timeout=SUBPROCESS_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=SUBPROCESS_TIMEOUT)
                self.fail("lock worker (hold) did not exit within timeout")

    def test_subprocess_os_exit_releases_lock(self) -> None:
        seed = Database(self.path)
        seed.execute("CREATE TABLE users (id INT, name TEXT)")
        seed.execute("INSERT INTO users VALUES (1, 'Alice')")
        seed.close()

        proc = subprocess.Popen(
            [sys.executable, str(WORKER), self.path, "crash"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._worker_env(),
        )
        try:
            self._wait_ready(proc)
            try:
                returncode = proc.wait(timeout=SUBPROCESS_TIMEOUT)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=SUBPROCESS_TIMEOUT)
                self.fail("lock worker (crash) did not exit within timeout")
            self.assertEqual(
                returncode,
                1,
                msg=(
                    f"expected os._exit(1); stderr="
                    f"{proc.stderr.read() if proc.stderr else ''!r}"
                ),
            )
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=SUBPROCESS_TIMEOUT)

        # Lock must be free after the child process died.
        db = Database(self.path)
        try:
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
