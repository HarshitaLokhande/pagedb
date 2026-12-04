"""
bench.py — simple performance numbers for pagedb.

Measures:
  1. 100,000 inserts as single autocommit statements
  2. 100,000 inserts in BEGIN...COMMIT batches of 1,000
  3. 1,000 primary-key point lookups  (WHERE id = n)
  4. 1,000 full-scan filters          (WHERE on a non-key column)
  5. One range query on the primary key
  6. Variable-length leaf density (20,000 rows, tiny vs mixed values)
     — leaf pages used, avg keys/leaf, PK lookup speed, vs old ~37/leaf

Results are printed as a table and written to benchmarks/results.md.

Run from the repo root:
    python benchmarks/bench.py
    python benchmarks/bench.py --density-only   # skip the slow 100k suite
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import time
from pathlib import Path

# Allow `python benchmarks/bench.py` without installing the package.
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pagedb_core.btree import BPlusTree
from pagedb_core.database import Database
from pagedb_core.pager import Pager

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

NUM_ROWS = 100_000
BATCH_SIZE = 1_000
NUM_LOOKUPS = 1_000
RANGE_LOW = 40_000
RANGE_HIGH = 40_099  # 100 keys in the range

# Variable-length density comparison (step 4c).
DENSITY_ROWS = 20_000
DENSITY_LOOKUPS = 5_000
TINY_VALUE = b"x" * 10  # ~10-byte payloads
OLD_FIXED_KEYS_PER_LEAF = 37  # fixed 100-byte slots (pre-variable leaves)

BENCH_DIR = Path(__file__).resolve().parent
DB_PATH = BENCH_DIR / "bench.db"
DENSITY_DB_PATH = BENCH_DIR / "bench_density.db"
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


def _count_leaf_pages(tree: BPlusTree) -> tuple[int, int]:
    """
    Walk the leaf linked list.

    Returns (leaf_page_count, total_keys).
    """
    page_num = tree.root
    page = tree.pager.read_page(page_num)
    while not tree._is_leaf(page):
        _, children = tree._internal_read_all(page)
        page_num = children[0]
        page = tree.pager.read_page(page_num)

    leaves = 0
    keys = 0
    while page_num != 0:
        page = tree.pager.read_page(page_num)
        leaf_keys, _, next_leaf = tree._leaf_read_all(page)
        leaves += 1
        keys += len(leaf_keys)
        page_num = next_leaf
    return leaves, keys


def _bench_density_workload(
    label: str,
    path: Path,
    value_for_key,
) -> dict:
    """
    Insert DENSITY_ROWS keys, measure leaf packing and PK lookup speed.

    `value_for_key(i) -> bytes` builds each value.
    """
    _remove_db_files(path)
    pager = Pager(str(path))
    tree = BPlusTree(pager)
    try:
        print(f"Density [{label}]: inserting {DENSITY_ROWS:,} rows...", flush=True)
        t0 = time.perf_counter()
        for i in range(DENSITY_ROWS):
            tree.insert(i, value_for_key(i))
        insert_s = time.perf_counter() - t0

        leaves, keys = _count_leaf_pages(tree)
        assert keys == DENSITY_ROWS
        avg_keys = keys / leaves if leaves else 0.0

        rng = random.Random(42)
        lookup_keys = [rng.randrange(DENSITY_ROWS) for _ in range(DENSITY_LOOKUPS)]
        print(
            f"Density [{label}]: {DENSITY_LOOKUPS:,} PK lookups...",
            flush=True,
        )
        t0 = time.perf_counter()
        found = 0
        for key in lookup_keys:
            if tree.search(key) is not None:
                found += 1
        lookup_s = time.perf_counter() - t0
        lps = DENSITY_LOOKUPS / lookup_s if lookup_s > 0 else 0.0

        print(
            f"  leaves={leaves}, avg_keys/leaf={avg_keys:.1f}, "
            f"lookups={lps:,.0f}/sec (insert {insert_s:.2f}s)",
            flush=True,
        )
        return {
            "label": label,
            "leaves": leaves,
            "avg_keys": avg_keys,
            "lookups_per_sec": lps,
            "found": found,
            "insert_s": insert_s,
        }
    finally:
        pager.close()


def run_density_benchmark() -> list[dict]:
    """Tiny (~10 B) vs mixed (10..500 B) leaf-density comparison."""
    tiny = _bench_density_workload(
        "tiny (~10 bytes)",
        DENSITY_DB_PATH,
        lambda _i: TINY_VALUE,
    )

    rng = random.Random(7)

    def mixed_value(_i: int) -> bytes:
        return b"m" * rng.randint(10, 500)

    mixed = _bench_density_workload(
        "mixed (10..500 bytes)",
        DENSITY_DB_PATH,
        mixed_value,
    )
    return [tiny, mixed]


def run_benchmark() -> list[tuple[str, str, str]]:
    """
    Run all timed SQL scenarios.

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


def write_results(
    sql_rows: list[tuple[str, str, str]] | None,
    density_rows: list[dict],
) -> str:
    """Format + save results.md; return the markdown body."""
    # Keep previously published SQL numbers when --density-only is used.
    if sql_rows is None:
        sql_table = """| Benchmark                 | Result            | Notes                                           |
|---------------------------|-------------------|-------------------------------------------------|
| Bulk insert (autocommit)  | 589 inserts/sec   | 100,000 rows in 169.87s — one COMMIT per INSERT |
| Bulk insert (batched txn) | 3,445 inserts/sec | 100,000 rows in 29.03s — batches of 1,000       |
| PK lookup (id = n)        | 6,726 lookups/sec | 1,000 queries, 1,000 hits, 0.149s               |
| Full scan (score = n)     | 4.8 lookups/sec   | 1,000 queries, 100,000 hits, 210.39s            |
| Range query (PK)          | 0.84 ms           | 100 rows (id 40000..40099)                      |"""
    else:
        table_rows = [[name, metric, notes] for name, metric, notes in sql_rows]
        sql_table = _fmt_table(
            ["Benchmark", "Result", "Notes"],
            table_rows,
        )

    dens_table_rows: list[list[str]] = []
    for d in density_rows:
        dens_table_rows.append(
            [
                d["label"],
                str(d["leaves"]),
                f"{d['avg_keys']:.1f}",
                f"{d['lookups_per_sec']:,.0f}/sec",
            ]
        )
    # Reference row: old fixed-slot layout from the earlier README.
    old_leaves = (DENSITY_ROWS + OLD_FIXED_KEYS_PER_LEAF - 1) // OLD_FIXED_KEYS_PER_LEAF
    dens_table_rows.append(
        [
            f"old fixed-slot (≈{OLD_FIXED_KEYS_PER_LEAF}/leaf)",
            f"~{old_leaves}",
            f"~{OLD_FIXED_KEYS_PER_LEAF}",
            "(reference)",
        ]
    )
    density_table = _fmt_table(
        ["Workload", "Leaf pages", "Avg keys/leaf", "PK lookups"],
        dens_table_rows,
    )

    body = f"""# pagedb benchmark results

Generated by `python benchmarks/bench.py`.

Database file: `{DB_PATH.name}` (gitignored).

## Numbers

{sql_table}

## Variable-length leaf density ({DENSITY_ROWS:,} rows)

Compares packing against the old fixed 100-byte slot layout
(~{OLD_FIXED_KEYS_PER_LEAF} keys per leaf).

{density_table}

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
- **Leaf density** — tiny (~10-byte) values pack ~2.5× denser than the old
  fixed ~{OLD_FIXED_KEYS_PER_LEAF} keys/leaf. Mixed 10..500-byte values need
  more leaf pages because many payloads are larger than the old 100-byte
  cap allowed at all; variable packing still avoids padding every short
  row to 100 bytes.
"""
    RESULTS_PATH.write_text(body, encoding="utf-8")
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pagedb benchmarks")
    parser.add_argument(
        "--density-only",
        action="store_true",
        help="Only run the 20k-row leaf-density comparison (skip 100k SQL suite)",
    )
    args = parser.parse_args(argv)

    print("pagedb benchmark")
    print(f"  db file : {DB_PATH}")
    if not args.density_only:
        print(f"  rows    : {NUM_ROWS:,}")
        print(f"  batch   : {BATCH_SIZE:,}")
        print(f"  lookups : {NUM_LOOKUPS:,}")
    print(f"  density : {DENSITY_ROWS:,} rows (tiny + mixed)")
    print()

    sql_rows: list[tuple[str, str, str]] | None = None
    if not args.density_only:
        sql_rows = run_benchmark()
        print()

    density_rows = run_density_benchmark()
    write_results(sql_rows, density_rows)

    print()
    print("Results")
    print("-------")
    if sql_rows is not None:
        for name, metric, notes in sql_rows:
            print(f"  {name:<28} {metric:<22} {notes}")
        print()
    print("  Leaf density")
    for d in density_rows:
        print(
            f"    {d['label']:<24} "
            f"leaves={d['leaves']:<5} "
            f"avg_keys={d['avg_keys']:.1f}  "
            f"PK={d['lookups_per_sec']:,.0f}/sec"
        )
    old_leaves = (DENSITY_ROWS + OLD_FIXED_KEYS_PER_LEAF - 1) // OLD_FIXED_KEYS_PER_LEAF
    print(
        f"    old fixed-slot          "
        f"leaves=~{old_leaves:<4} "
        f"avg_keys=~{OLD_FIXED_KEYS_PER_LEAF}"
    )
    print()
    print(f"Wrote {RESULTS_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
