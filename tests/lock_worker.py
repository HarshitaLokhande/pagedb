"""
lock_worker.py — subprocess helper for single-writer file-lock tests.

Modes
-----
hold   — open the database, print READY, wait for a newline on stdin,
         then close cleanly.  Parent can try (and fail) to open while
         we hold the lock.
crash  — open the database, print READY, then hard-exit with os._exit(1).
         Parent waits for us to die, then must be able to open again
         (OS releases the lock when the process dies).

Usage:
  python lock_worker.py <db_path> <mode>
"""

from __future__ import annotations

import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from pagedb_core.database import Database  # noqa: E402


def run_hold(db_path: str) -> None:
    """Keep the database open until the parent writes a newline."""
    db = Database(db_path)
    print("READY", flush=True)
    sys.stdin.readline()
    db.close()


def run_crash(db_path: str) -> None:
    """Open the database, signal ready, then die without cleanup."""
    db = Database(db_path)
    print("READY", flush=True)
    os._exit(1)


def main(argv: list[str]) -> None:
    if len(argv) != 3:
        print(
            f"Usage: {argv[0]} <db_path> <hold|crash>",
            file=sys.stderr,
        )
        sys.exit(2)
    db_path, mode = argv[1], argv[2]
    if mode == "hold":
        run_hold(db_path)
    elif mode == "crash":
        run_crash(db_path)
    else:
        print(f"Unknown mode: {mode!r}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv)
