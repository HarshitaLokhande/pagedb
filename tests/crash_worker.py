"""
crash_worker.py — subprocess helper for real crash-recovery tests.

This script opens a Database, runs a little SQL, then hard-exits with
os._exit(1) at a chosen point.  os._exit skips Python cleanup (no
flush-on-close, no atexit handlers), which is closer to a real crash
than db.close().

Usage:
  python crash_worker.py <db_path> <crash_point>

Crash points
------------
after_autocommit  — CREATE + INSERT (autocommit), then hard-exit.
                    Committed rows must survive reopen.
mid_transaction   — CREATE + INSERT, BEGIN + more INSERTs, then hard-exit
                    before COMMIT.  Uncommitted rows must disappear.
after_wal_commit  — BEGIN + INSERT + COMMIT, but PAGEDB_CRASH_AT tells
                    the pager to die after the WAL commit marker and
                    before flushing dirty pages to the main .db file.
                    Recovery must redo the committed pages on reopen.
torn_wal          — After some durable rows exist, set PAGEDB_CRASH_AT
                    so the next WAL append writes only half a record and
                    exits.  Recovery must ignore the torn tail.
after_drop_table  — CREATE two tables, DROP one (autocommit), hard-exit.
                    Dropped table must stay gone; other table survives.
mid_drop_table    — BEGIN, DROP TABLE, hard-exit before COMMIT.
                    Uncommitted DROP must be undone on reopen.
"""

from __future__ import annotations

import os
import sys

# Make sure the project root (parent of tests/) is importable when this
# script is launched as a plain file by subprocess.
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from pagedb_core.database import Database  # noqa: E402


def _die() -> None:
    """Hard-exit: no Python cleanup, no closing file objects."""
    os._exit(1)


def run_after_autocommit(db_path: str) -> None:
    """Crash point (a): durable autocommit work, then kill the process."""
    db = Database(db_path)
    db.execute("CREATE TABLE users (id INT, name TEXT)")
    db.execute("INSERT INTO users VALUES (1, 'Alice')")
    db.execute("INSERT INTO users VALUES (2, 'Bob')")
    # INSERTs have returned; WAL + main file should already be durable.
    _die()


def run_mid_transaction(db_path: str) -> None:
    """Crash point (b): die inside an open transaction (no COMMIT)."""
    db = Database(db_path)
    db.execute("CREATE TABLE users (id INT, name TEXT)")
    db.execute("INSERT INTO users VALUES (1, 'Alice')")
    db.execute("BEGIN")
    db.execute("INSERT INTO users VALUES (2, 'Bob')")
    db.execute("INSERT INTO users VALUES (3, 'Carol')")
    # No COMMIT — recovery must discard Bob and Carol.
    _die()


def run_after_wal_commit(db_path: str) -> None:
    """
    Crash point (c): die after WAL COMMIT marker, before main-file flush.

    The test-only hook in pager.commit_transaction() watches
    PAGEDB_CRASH_AT=after_wal_commit.
    """
    db = Database(db_path)
    db.execute("CREATE TABLE users (id INT, name TEXT)")
    # Arm the hook only for the explicit COMMIT we are about to run.
    os.environ["PAGEDB_CRASH_AT"] = "after_wal_commit"
    db.execute("BEGIN")
    db.execute("INSERT INTO users VALUES (1, 'Alice')")
    db.execute("COMMIT")  # should never return — hook calls os._exit(1)
    # If we get here the hook did not fire.
    sys.stderr.write("ERROR: expected crash at after_wal_commit\n")
    sys.exit(2)


def run_torn_wal(db_path: str) -> None:
    """
    Crash point (d): leave a truncated last WAL record on disk.

    First write some durable rows.  Then arm PAGEDB_CRASH_AT=torn_wal so
    the next WAL append writes only half a record and hard-exits.
    """
    db = Database(db_path)
    db.execute("CREATE TABLE users (id INT, name TEXT)")
    db.execute("INSERT INTO users VALUES (1, 'Alice')")
    # Arm the hook; the next INSERT will tear its first WAL page record.
    os.environ["PAGEDB_CRASH_AT"] = "torn_wal"
    db.execute("INSERT INTO users VALUES (2, 'Bob')")  # should not return
    sys.stderr.write("ERROR: expected crash at torn_wal\n")
    sys.exit(2)


def run_after_drop_table(db_path: str) -> None:
    """Crash after a durable DROP TABLE (and a surviving sibling table)."""
    db = Database(db_path)
    db.execute("CREATE TABLE keep (id INT, name TEXT)")
    db.execute("INSERT INTO keep VALUES (1, 'ok')")
    db.execute("CREATE TABLE doomed (id INT, name TEXT)")
    db.execute("INSERT INTO doomed VALUES (1, 'x')")
    db.execute("DROP TABLE doomed")
    _die()


def run_mid_drop_table(db_path: str) -> None:
    """Crash inside an open transaction that DROPs a table (no COMMIT)."""
    db = Database(db_path)
    db.execute("CREATE TABLE doomed (id INT, name TEXT)")
    db.execute("INSERT INTO doomed VALUES (1, 'x')")
    db.execute("BEGIN")
    db.execute("DROP TABLE doomed")
    _die()


_HANDLERS = {
    "after_autocommit": run_after_autocommit,
    "mid_transaction": run_mid_transaction,
    "after_wal_commit": run_after_wal_commit,
    "torn_wal": run_torn_wal,
    "after_drop_table": run_after_drop_table,
    "mid_drop_table": run_mid_drop_table,
}


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        sys.stderr.write(
            "Usage: crash_worker.py <db_path> <crash_point>\n"
            f"  crash_point one of: {', '.join(_HANDLERS)}\n"
        )
        sys.exit(2)

    db_path = argv[1]
    crash_point = argv[2]
    handler = _HANDLERS.get(crash_point)
    if handler is None:
        sys.stderr.write(f"Unknown crash_point: {crash_point!r}\n")
        sys.exit(2)

    # Clear any leftover hook from the parent environment.
    os.environ.pop("PAGEDB_CRASH_AT", None)
    handler(db_path)


if __name__ == "__main__":
    main(sys.argv)
