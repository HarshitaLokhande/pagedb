"""
bench.py — simple performance numbers for pagedb.

Measures:
  1. 100,000 inserts as single autocommit statements
  2. 100,000 inserts in BEGIN...COMMIT batches of 1,000
  3. 1,000 primary-key point lookups  (WHERE id = n)
  4. 1,000 full-scan filters          (WHERE on a non-key column)
  5. One range query on the primary key

Results are printed as a table and written to benchmarks/results.md.

Run from the repo root:
    python benchmarks/bench.py
"""

from __future__ import annotations

import os
import random
import sys
import time
from pathlib import Path

# Allow `python benchmarks/bench.py` without installing the package.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pagedb_core.database import Database

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

NUM_ROWS = 100_000
BATCH_SIZE = 1_000
NUM_LOOKUPS = 1_000
RANGE_LOW = 40_000
RANGE_HIGH = 40_099  # 100 keys in the range

BENCH_DIR = Path(__file__).resolve().parent
DB_PATH = BENCH_DIR / "bench.db"
RESULTS_PATH = BENCH_DIR / "results.md"


def _remove_db_files(path: Path) -> None:
    """Delete the database and its WAL companion if they exist."""
    for candidate in (path, Path(str(path) + "-wal")):
        if candidate.exists():
            candidate.unlink()


def _fmt_table(headers: list[str], rows: list[list[str]]) -> str:
    """Markdown-friendly aligned table (also readable in a terminal)."""
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def line(cells: list[str]) -> str:
        return "| " + " | ".join(
            cells[i].ljust(widths[i]) for i in range(len(cells))
        ) + " |"

    sep = "|-" + "-|-".join("-" * w for w in widths) + "-|"
    out = [line(headers), sep]
    for row in rows:
        out.append(line(row))
    return "\n".join(out)


def _insert_autocommit(db: Database, n: int) -> float:
    """Insert n rows with one COMMIT per INSERT.  Return elapsed seconds."""
    t0 = time.perf_counter()
    for i in range(1, n + 1):
        db.execute(f"INSERT INTO bench VALUES ({i}, 'u{i}', {i % 1000})")
    return time.perf_counter() - t0


def _insert_batched(db: Database, n: int, batch_size: int) -> float:
    """Insert n rows in BEGIN...COMMIT batches.  Return elapsed seconds."""
    t0 = time.perf_counter()
    for start in range(1, n + 1, batch_size):
        db.execute("BEGIN")
        end = min(start + batch_size - 1, n)
        for i in range(start, end + 1):
            db.execute(f"INSERT INTO bench VALUES ({i}, 'u{i}', {i % 1000})")
        db.execute("COMMIT")
    return time.perf_counter() - t0


def run_benchmark() -> list[tuple[str, str, str]]:
    """
    Run all timed scenarios.

    Returns a list of (name, metric, notes) rows for the results table.
    """
    results: list[tuple[str, str, str]] = []

    # ---- 1. Autocommit bulk insert (before / baseline) ------------------
    _remove_db_files(DB_PATH)
    db = Database(str(DB_PATH))
    try:
        db.execute("CREATE TABLE bench (id INT, name TEXT, score INT)")
        print(
            f"Inserting {NUM_ROWS:,} rows (autocommit, one COMMIT each)...",
            flush=True,
        )
        elapsed = _insert_autocommit(db, NUM_ROWS)
        ips = NUM_ROWS / elapsed if elapsed > 0 else 0.0
        results.append(
            (
                "Bulk insert (autocommit)",
                f"{ips:,.0f} inserts/sec",
                f"{NUM_ROWS:,} rows in {elapsed:.2f}s — one COMMIT per INSERT",
            )
        )
        print(f"  done in {elapsed:.2f}s ({ips:,.0f} inserts/sec)", flush=True)
    finally:
        db.close()

    # ---- 2. Batched transactional insert (after) ------------------------
    _remove_db_files(DB_PATH)
    db = Database(str(DB_PATH))
    try:
        db.execute("CREATE TABLE bench (id INT, name TEXT, score INT)")
        print(
            f"Inserting {NUM_ROWS:,} rows "
            f"(BEGIN...COMMIT batches of {BATCH_SIZE:,})...",
            flush=True,
        )
        elapsed = _insert_batched(db, NUM_ROWS, BATCH_SIZE)
        ips = NUM_ROWS / elapsed if elapsed > 0 else 0.0
        results.append(
            (
                "Bulk insert (batched txn)",
                f"{ips:,.0f} inserts/sec",
                f"{NUM_ROWS:,} rows in {elapsed:.2f}s — "
                f"batches of {BATCH_SIZE:,}",
            )
        )
        print(f"  done in {elapsed:.2f}s ({ips:,.0f} inserts/sec)", flush=True)

        # Lookups run against the batched database (same final data).
        # ---- 3. Primary-key point lookups -------------------------------
        rng = random.Random(42)
        keys = [rng.randint(1, NUM_ROWS) for _ in range(NUM_LOOKUPS)]

        print(f"Running {NUM_LOOKUPS:,} primary-key lookups...", flush=True)
        t0 = time.perf_counter()
        found = 0
        for key in keys:
            res = db.execute(f"SELECT * FROM bench WHERE id = {key}")
            found += len(res["rows"])
        elapsed = time.perf_counter() - t0
        lps = NUM_LOOKUPS / elapsed if elapsed > 0 else 0.0
        results.append(
            (
                "PK lookup (id = n)",
                f"{lps:,.0f} lookups/sec",
                f"{NUM_LOOKUPS:,} queries, {found:,} hits, {elapsed:.3f}s",
            )
        )
        print(f"  done in {elapsed:.3f}s ({lps:,.0f} lookups/sec)", flush=True)

        # ---- 4. Full-scan filter on non-key column ----------------------
        scores = [rng.randint(0, 999) for _ in range(NUM_LOOKUPS)]

        print(
            f"Running {NUM_LOOKUPS:,} full-scan filters (score = n)...",
            flush=True,
        )
        t0 = time.perf_counter()
        hits = 0
        for score in scores:
            res = db.execute(
                f"SELECT * FROM bench WHERE score = {score}"
            )
            hits += len(res["rows"])
        elapsed = time.perf_counter() - t0
        sps = NUM_LOOKUPS / elapsed if elapsed > 0 else 0.0
        results.append(
            (
                "Full scan (score = n)",
                f"{sps:,.1f} lookups/sec",
                f"{NUM_LOOKUPS:,} queries, {hits:,} hits, {elapsed:.2f}s",
            )
        )
        print(f"  done in {elapsed:.2f}s ({sps:,.1f} lookups/sec)", flush=True)

        # ---- 5. Range query on primary key ------------------------------
        print(
            f"Running range query id >= {RANGE_LOW} AND id <= {RANGE_HIGH}...",
            flush=True,
        )
        t0 = time.perf_counter()
        res = db.execute(
            f"SELECT * FROM bench WHERE id >= {RANGE_LOW} "
            f"AND id <= {RANGE_HIGH}"
        )
        elapsed = time.perf_counter() - t0
        n = len(res["rows"])
        results.append(
            (
                "Range query (PK)",
                f"{elapsed * 1000:.2f} ms",
                f"{n} rows (id {RANGE_LOW}..{RANGE_HIGH})",
            )
        )
        print(f"  done in {elapsed * 1000:.2f} ms ({n} rows)", flush=True)

    finally:
        db.close()

    return results


def write_results(rows: list[tuple[str, str, str]]) -> str:
    """Format + save results.md; return the markdown body."""
    table_rows = [[name, metric, notes] for name, metric, notes in rows]
    table = _fmt_table(
        ["Benchmark", "Result", "Notes"],
        table_rows,
    )

    body = f"""# pagedb benchmark results

Generated by `python benchmarks/bench.py`.

Database file: `{DB_PATH.name}` (gitignored).

## Numbers

{table}

## How to read these

- **Bulk insert (autocommit)** — one SQL INSERT per row, each ending in its
  own WAL commit + fsync.  This is the Day 5 baseline ("before").
- **Bulk insert (batched txn)** — same 100,000 rows, but grouped into
  `BEGIN` ... 1,000 inserts ... `COMMIT` batches.  One fsync per batch
  ("after" transactions).
- **PK lookup** — `WHERE id = n` uses the B+ tree search (O(log n) pages).
- **Full scan** — `WHERE score = n` walks every leaf because `score` is not
  the primary key. That is intentionally much slower.
- **Range query** — walks a contiguous leaf chain via `range_scan`.
"""
    RESULTS_PATH.write_text(body, encoding="utf-8")
    return body


def main() -> int:
    print("pagedb benchmark")
    print(f"  db file : {DB_PATH}")
    print(f"  rows    : {NUM_ROWS:,}")
    print(f"  batch   : {BATCH_SIZE:,}")
    print(f"  lookups : {NUM_LOOKUPS:,}")
    print()

    rows = run_benchmark()
    body = write_results(rows)

    print()
    print("Results")
    print("-------")
    # Print the markdown table portion for the terminal.
    for name, metric, notes in rows:
        print(f"  {name:<28} {metric:<22} {notes}")
    print()
    print(f"Wrote {RESULTS_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
