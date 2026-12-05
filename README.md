# pagedb

A small **educational database engine** written in Python. It stores rows in a
single file using a pager, a B+ tree index, a tiny SQL layer, and a write-ahead
log (WAL) for crash recovery. The goal is to show how these pieces fit together
— not to compete with SQLite.

## Features

- **Pager** — fixed 4 KiB pages, in-memory cache, allocate/grow; defers
  main-file writes inside a transaction
- **B+ tree** — integer primary keys; point lookup, range scan, delete with
  borrow/merge; byte-based leaf splits; `export_structure()` for the UI
- **Variable-length records** — slot-directory leaves; values up to 1,000
  bytes (tiny rows pack denser than the old fixed-slot layout)
- **SQL** — `CREATE TABLE`, `DROP TABLE`, `ALTER TABLE ADD COLUMN`,
  `INSERT`, `SELECT`, `UPDATE`, `DELETE`, `CREATE INDEX` / `DROP INDEX`,
  `BEGIN` / `COMMIT` / `ROLLBACK`, `EXPLAIN`
- **Types** — `INT`, `TEXT`, `REAL`, `BOOLEAN`, plus `NULL` with
  `IS NULL` / `IS NOT NULL` and SQL-style unknown comparisons
- **Constraints** — `NOT NULL`, `DEFAULT <literal>`, `UNIQUE` (auto
  secondary index `uq_table_column`); PK is implicitly NOT NULL + unique
- **SELECT extras** — column lists and `AS` aliases, literal constants
  (`1`, `'x'`, `NULL`, `TRUE` / `FALSE`; output name is the literal or
  its alias), `DISTINCT`, `ORDER BY` (ASC/DESC, NULLs first for ASC;
  aliases and aggregate expressions), `LIMIT`, `GROUP BY` / `HAVING`,
  aggregates (`COUNT(*)` / `COUNT(col)` / `COUNT(DISTINCT col)`, `MIN`,
  `MAX`, `SUM`, `AVG`; column aggregates ignore NULL; empty `SUM`/`AVG`
  → NULL), scalar subqueries in the select list
- **JOINs** — `INNER JOIN` / `JOIN` and `LEFT JOIN` with `ON`, table
  aliases, qualified columns (`u.name`), ambiguous-column errors;
  chains of up to 3 joins. Planner picks `INDEX_NESTED_LOOP` (PK /
  secondary index on the inner join key), `HASH_JOIN` (equality, no
  usable index; build the smaller side), or `NESTED_LOOP` (otherwise).
  WHERE can push down to a single table’s scan; LEFT JOIN fills
  unmatched right columns with NULL. `EXPLAIN` shows join order,
  per-table access, algorithm, and separate scan / group estimates
- **INSERT extras** — optional column list (reorder / omit with DEFAULT
  or NULL), multi-row `VALUES` (atomic: all rows or none, including in
  autocommit)
- **WHERE expressions** — `= != <> < <= > >=`, `IS NULL` / `IS NOT NULL`,
  `AND` / `OR` / `NOT`, parentheses, `IN` / `NOT IN` (literal list or
  subquery), `BETWEEN`, `LIKE` (`%` / `_` on TEXT); INT↔REAL promotion
  in comparisons; same WHERE for `SELECT` / `UPDATE` / `DELETE`
- **Subqueries** — scalar `(SELECT …)` in WHERE, the SELECT list, and
  HAVING (one column; >1 row → error; 0 rows → NULL); `IN` / `NOT IN
  (SELECT …)` with SQL NULL semantics; `EXISTS` / `NOT EXISTS`
  (true if any row; stop at first; select-list value ignored, so
  `SELECT 1` / `SELECT NULL` / etc. are fine; NULLs do not matter).
  Uncorrelated subqueries run once and are cached; correlated ones
  (inner WHERE may reference outer `table.col` / alias) run per outer
  row. Equality on an inner PK or secondary index uses
  `PK_POINT_LOOKUP` / `INDEX_LOOKUP`. Works in SELECT / UPDATE / DELETE
  (match rows first, then modify). `EXPLAIN` marks each subquery
  `uncorrelated, cached` or `correlated, per outer row` with its
  access method (same plan object)
- **Secondary indexes** — hash+PK packed keys in a separate B+ tree per
  indexed column; equality `INDEX_LOOKUP` with collision re-check
- **WAL** — log pages before writing the main file; redo on open; one
  fsync per COMMIT batch
- **Transactions** — explicit `BEGIN`…`COMMIT` / `ROLLBACK`; autocommit
  outside a transaction; dirty-page cap
- **Planner / EXPLAIN** — rule-based access paths (`PK_POINT_LOOKUP`,
  `PK_RANGE_SCAN`, `INDEX_LOOKUP`, `FULL_TABLE_SCAN`, plus aggregate
  shortcuts); keeps PK/index paths when a top-level `AND` allows it;
  same plan object for EXPLAIN and execute
- **File lock** — companion `*.db-lock` so only one process opens a given
  database; in-process registry + per-`Database` thread lock
- **CLI** — interactive SQL shell (`python -m pagedb_core.cli`)
- **Web UI** — Flask single-page app: run SQL, show results / EXPLAIN, SVG
  B+ tree view, five themes (Lavender, Ocean, Sunset, Forest, Midnight)

## Architecture

```text
         ┌────────────────┐    ┌────────────────┐
         │  CLI shell     │    │  Web UI (Flask)│
         │  pagedb_core   │    │  pagedb_core   │
         │  .cli          │    │  .web + SVG    │
         └───────┬────────┘    └───────┬────────┘
                 │ SQL text            │ HTTP + SQL
                 └──────────┬──────────┘
                            ▼
                 ┌─────────────────────┐
                 │      Database       │
                 │  tokenize → parse   │
                 │  → plan → execute   │
                 │  (+ file lock)      │
                 └──────────┬──────────┘
                            │
         ┌──────────────────┼──────────────────┐
         ▼                  ▼                  ▼
    Catalog +          Planner            B+ trees
    row counts      (EXPLAIN path)     (table + indexes)
    free-list             │                  │
         └────────────────┼──────────────────┘
                          ▼
                   ┌─────────────┐         ┌──────────┐
                   │    Pager    │◄───────►│   WAL    │
                   │  4 KiB pages│  log    │ *.db-wal │
                   └──────┬──────┘  first  └──────────┘
                          ▼
                   ┌─────────────┐
                   │  mydb.db    │
                   └─────────────┘
```

| Layer | Role |
|-------|------|
| **CLI** | Interactive SQL shell |
| **Web UI** | Single-page Flask UI: run SQL, show results / EXPLAIN, draw the B+ tree as SVG, theme picker |
| **Database / SQL** | Tokenize, parse, plan, and run `CREATE` / `DROP TABLE` / `ALTER TABLE ADD COLUMN` / `CREATE INDEX` / `DROP INDEX` / `INSERT` (column list / defaults / multi-row) / `SELECT` (columns / aliases / `DISTINCT` / `ORDER BY` / `LIMIT` / `GROUP BY` / `HAVING` / aggregates / `JOIN` / subqueries) / `DELETE` / `UPDATE` / full `WHERE` (incl. NULL, `IN`/`NOT IN`/`EXISTS`, correlated) / `EXPLAIN` / `BEGIN` / `COMMIT` / `ROLLBACK` |
| **Planner** | Rule-based access path (PK / index when a top-level AND allows it); join algorithms (`INDEX_NESTED_LOOP` / `HASH_JOIN` / `NESTED_LOOP`); plans subqueries (`uncorrelated, cached` or `correlated, per outer row` in `EXPLAIN`, with PK/index lookup when a correlated equality allows it); `EXPLAIN` shows join order, GROUP (hash aggregate), SORT / no sort, Distinct, Having, estimated rows and groups; same plan object drives the executor |
| **Secondary indexes** | Hash+PK packed keys in a separate B+ tree per indexed column; equality `INDEX_LOOKUP` with collision re-check (PK must fit in 31 bits) |
| **B+ tree** | Primary-key index; variable-length leaf records; point lookup, range scan, byte-based leaf splits, delete with borrow/merge |
| **Pager** | Fixed-size pages, cache, allocate; shared free-list reuse; defers main-file writes inside a transaction |
| **WAL** | Log pages before writing the main file; redo on open; one fsync per COMMIT batch |
| **File lock** | OS lock on `path-lock`; blocks a second process (and a second open in-process) |

![B+ tree visualization](docs/tree.png)

*(Add a screenshot of the web UI tree view at `docs/tree.png`.)*

## Install

Requires **Python 3.10+**.

```bash
# Runtime (Flask web UI)
pip install -r requirements.txt

# Dev / tests
pip install -r requirements-dev.txt
```

No package install is required to import from the repo root: run modules
with `python -m …` from the project directory.

## Quick start — CLI

```bash
python -m pagedb_core.cli mydb.db
```

### Example session

```text
pagedb> CREATE TABLE users (id INT, name TEXT);
Created table users.
pagedb> BEGIN;
Transaction started.
pagedb> INSERT INTO users VALUES (1, 'Alice'), (2, 'Bob');
Inserted 2 rows into users.
pagedb> COMMIT;
Transaction committed.
pagedb> SELECT name AS n, id FROM users WHERE id = 2;
n   | id
----+---
Bob | 2
1 row
pagedb> SELECT * FROM users WHERE name LIKE 'A%' OR id BETWEEN 2 AND 2;
id | name
---+-----
1  | Alice
2  | Bob
2 rows
pagedb> CREATE INDEX idx_name ON users (name);
OK.
pagedb> EXPLAIN SELECT * FROM users WHERE name = 'Bob';
Plan: INDEX_LOOKUP on users using idx_name
Condition: name = 'Bob'
Estimated rows: ~1
pagedb> SELECT * FROM users ORDER BY name DESC LIMIT 1;
id | name
---+-----
2  | Bob
1 row
pagedb> SELECT COUNT(*) FROM users;
COUNT(*)
--------
2
1 row
pagedb> UPDATE users SET name = 'Robert' WHERE id = 2;
1 row updated
pagedb> DELETE FROM users WHERE id = 1;
1 row deleted
pagedb> .tables
users
pagedb> .exit
Bye.
```

Meta-commands (no semicolon needed): `.help`, `.tables`, `.exit`.

SQL must end with `;`. You can split a statement across several lines.

Transactions: `BEGIN` … `COMMIT` groups many changes into one durable
unit (one WAL fsync for the batch). `ROLLBACK` undoes everything since
`BEGIN`. Outside a transaction, each mutating statement still autocommits
on its own.

`EXPLAIN` shows the access path the executor will use without changing
any data. After `CREATE INDEX idx ON t (col)`, equality filters on `col`
use `INDEX_LOOKUP` (equality only; primary keys must fit in 31 bits).

## Web UI

```bash
pip install -r requirements.txt
python -m pagedb_core.web mydb.db
```

Open [http://127.0.0.1:5000/](http://127.0.0.1:5000/) in a browser. The
server binds to `127.0.0.1` only.

The page has:

- a SQL textarea and **Run** button (`Ctrl+Enter` also runs)
- a results table for `SELECT`
- a messages / `EXPLAIN` area
- a table dropdown and an SVG drawing of that table’s B+ tree
  (internal nodes above, leaves in a row, leaf links as arrows)
- a **Theme** dropdown (Lavender, Ocean, Sunset, Forest, Midnight)

`BEGIN` / `COMMIT` / `ROLLBACK` work across requests because the process
keeps one shared `Database` object (requests are handled one at a time).
Trees with more than 200 nodes show a “too large to draw” note instead
of an SVG.

## Testing

```bash
# Quick suite (skips long stress tests)
python -m pytest -m "not slow"

# Full suite (includes randomized stress and large comparisons)
python -m pytest
```

**403** tests in total; **17** are marked `@pytest.mark.slow`
(randomized B+ tree stress, free-page reuse under load, large
index-vs-scan comparisons, NULL-aware reference checks, result-shaping
group/distinct checks, larger join-vs-reference checks), so the quick
suite runs **386**. That quick suite is what you want for day-to-day
checks.

What the suite covers:

- **Unit / integration** — pager, B+ tree (insert/delete/invariants),
  SQL tokenize/parse/execute, planner/`EXPLAIN`, secondary indexes, WAL,
  transactions, CLI helpers, web API, file lock
- **Randomized tests against a dict** — fixed-seed insert/update/delete/
  search sequences compare the B+ tree (and index paths) to a plain
  Python `dict` oracle, plus `check_invariants()`
- **Fault injection** — `tests/test_fault_injection.py` wraps `.db` /
  `.db-wal` to simulate dropped unsynced bytes, torn main pages, truncated
  WAL records, partial main flush after a durable WAL commit, and
  idempotent redo
- **Process-kill crash tests** — `tests/test_crash_real.py` runs a child
  that hard-exits with `os._exit(1)` at planted points; the parent reopens
  and checks recovery

### What is *not* proven

These tests are logic and process-level stress — **not** power-loss
hardware validation. In particular they do **not** prove:

- Real SSD / HDD / USB behavior under a sudden power cut
- That the OS or hardware truly honored `fsync` (fault injection
  *simulates* durability)
- Disk sector remapping, bit rot, or device-block torn writes
- Every possible crash instruction in the interpreter (only planted
  hooks and wrapper-expressible faults)
- Durability under `O_DIRECT` / write-through devices

## Benchmarks

```bash
python benchmarks/bench.py
python benchmarks/bench.py --density-only   # skip the slow 100k suite
python benchmarks/bench.py --index-only     # full-scan vs INDEX_LOOKUP
```

This creates `benchmarks/bench.db` (gitignored), times inserts and lookups,
prints a table, and writes `benchmarks/results.md`.

### Results (from a real run on this machine)

| Benchmark                 | Result            | Notes                                           |
|---------------------------|-------------------|-------------------------------------------------|
| Bulk insert (autocommit)  | 589 inserts/sec   | 100,000 rows in 169.87s — one COMMIT per INSERT |
| Bulk insert (batched txn) | 3,445 inserts/sec | 100,000 rows in 29.03s — batches of 1,000       |
| PK lookup (id = n)        | 6,726 lookups/sec | 1,000 queries, 1,000 hits, 0.149s               |
| Full scan (score = n)     | 4.8 lookups/sec   | 1,000 queries, 100,000 hits, 210.39s            |
| Range query (PK)          | 0.84 ms           | 100 rows (id 40000..40099)                      |

### Full scan vs INDEX_LOOKUP (20,000 rows, on my machine)

| Benchmark                        | Result              | Notes                                              |
|----------------------------------|---------------------|----------------------------------------------------|
| Full scan (name = n, no index)   | 21.2 lookups/sec    | 500 queries, 500 hits, 23.62s — on my machine      |
| INDEX_LOOKUP (name = n)          | 1,903.9 lookups/sec | 500 queries, 500 hits, 0.26s — on my machine       |

**Before / after transactions:** autocommit insert is the Day 5-style
baseline (~589 inserts/sec). The same 100,000 rows inside `BEGIN` ...
batches of 1,000 ... `COMMIT` reach ~3,445 inserts/sec — about **6×**
faster — because each batch pays for only one WAL `fsync`.

Primary-key lookups use the B+ tree (`O(log n)` pages). Without an index,
filtering on a non-key column must scan every leaf. With
`CREATE INDEX` on that column, the planner chooses `INDEX_LOOKUP` and the
same selective lookups are ~90× faster on my machine (above).

### Variable-length leaf density (20,000 rows)

| Workload                  | Leaf pages | Avg keys/leaf | PK lookups  |
|---------------------------|------------|---------------|-------------|
| tiny (~10 bytes)          | 215        | 93.0          | 4,314/sec   |
| mixed (10..500 bytes)     | 2306       | 8.7           | 6,519/sec   |
| old fixed-slot (≈37/leaf) | ~541       | ~37           | (reference) |

Tiny values pack ~2.5× denser than the old fixed 100-byte slots (~37
keys/leaf). Mixed sizes use more pages when payloads grow past the old
100-byte cap; short rows still avoid paying for a full 100-byte pad.

## Limitations

- **Integer keys only** — the first column must be `INT` and is the B+ tree key.
- **Limited JOINs / subqueries** — `INNER` / `LEFT` joins with `ON`
  (up to 3 joins, left-deep) are supported; no right/full/cross joins.
  Scalar, `IN` / `NOT IN`, and `EXISTS` / `NOT EXISTS` subqueries are
  supported (uncorrelated and correlated; nesting up to a couple of
  levels). JOINs inside subqueries, subquery on the left of a
  comparison, and comparing two outer columns inside a subquery are
  not. No window functions, `CUBE`/`ROLLUP`, or multi-column
  `ORDER BY`. Join algorithm choice is rule-based (index nested loop
  when the inner join key is PK or indexed; hash join for equality
  without an index; nested loop otherwise), not a full cost model.
- **Rule-based planner only** — no cost model. Top-level `AND` can still
  pick `PK_POINT_LOOKUP` / `PK_RANGE_SCAN` / `INDEX_LOOKUP`; `OR` / `NOT`
  at the top force a full scan with the whole predicate as a filter. The
  executor always re-checks the full `WHERE`. Secondary indexes support
  **equality only** for the access path (not NULL); PK ranges come from
  `< <= > >= BETWEEN`. Index estimates use a fixed fraction of
  `row_count`. Range estimates are the inclusive key window
  (`high - low + 1`), not a histogram of actual matches. When a table has a
  secondary index, primary keys must fit in **31 bits** (`0 .. 2**31-1`).
  Join cardinality estimates are similarly rough.
- **ALTER is ADD COLUMN only** — no DROP COLUMN / RENAME. Existing rows keep
  their stored column count; new columns read as DEFAULT or NULL without a
  full rewrite. `UNIQUE` / `NOT NULL` on ADD are checked against existing
  rows (a non-NULL DEFAULT on UNIQUE fails if the table already has more
  than one row).
- **Variable-length values, 1,000-byte cap** — leaf pages pack records with a
  slot directory (key + offset + length) and payloads growing from the end of
  the page. Values may be any length up to `MAX_VALUE_SIZE` (1,000 bytes);
  tiny values pack more tightly than the old fixed-slot layout. Leaves
  split/merge by *bytes used*, not by key count. A single TEXT field is
  capped so the stored-count byte + tag + length + data still fit in that
  budget.
- **No updating the primary key** — `UPDATE ... SET id = ...` is rejected; change
  non-key columns only. To “move” a key, delete the old row and insert a new one.
- **No old-file compatibility** — the file header carries a format version
  (currently 7: constraints, REAL/BOOLEAN/NULL encoding, schema_version).
  Older files are rejected with “unsupported file format version”.
- **DELETE / UPDATE need a WHERE** — bare `DELETE FROM t` / `UPDATE t SET ...`
  without `WHERE` is not supported. `EXPLAIN` only wraps `SELECT` / `UPDATE` /
  `DELETE`.
- **One table per tree** — each table owns its own B+ tree; the catalog on page 1
  remembers schemas (with schema_version + constraints), root pages, row
  counts, indexes, and the shared free-list head so pages freed by any
  table or index (including `DROP TABLE`) can be reused by any.
- **Single writer** — a file lock allows one open `Database` per path; no
  multi-connection MVCC or lock manager. Threads on one object are serialized.
- **No nested transactions** — a second `BEGIN` (or `COMMIT`/`ROLLBACK`
  without `BEGIN`) raises `TransactionError`.
- **Transaction dirty-page cap** — an explicit `BEGIN` … `COMMIT` may dirty at
  most `MAX_TXN_DIRTY_PAGES` distinct pages (default **2,000**, overridable via
  `Database(..., max_txn_dirty_pages=...)`). Exceeding the cap auto-rolls the
  transaction back and raises `TransactionTooLargeError`; commit in smaller
  batches. Autocommit statements are unaffected.
- **Crash recovery tested by simulation and process kill** — WAL redo is
  covered by fault-injection and `os._exit` child tests, not by pulling the
  power cord. An open transaction with no commit marker is discarded on reopen.
