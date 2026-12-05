# pagedb

A small **educational database engine** written in Python. It stores rows in a
single file using a pager, a B+ tree index, a tiny SQL layer, and a write-ahead
log (WAL) for crash recovery. The goal is to show how these pieces fit together
— not to compete with SQLite.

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
                 └──────────┬──────────┘
                            │
         ┌──────────────────┼──────────────────┐
         ▼                  ▼                  ▼
    Catalog +          Planner            B+ tree
    row counts      (EXPLAIN path)      (per table)
         │                  │                  │
         └────────────┬─────┴──────────────────┘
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
| **Web UI** | Single-page Flask UI: run SQL, show results / EXPLAIN, draw the B+ tree as SVG |
| **Database / SQL** | Tokenize, parse, plan, and run `CREATE` / `CREATE INDEX` / `DROP INDEX` / `INSERT` / `SELECT` / `DELETE` / `UPDATE` / `EXPLAIN` / `BEGIN` / `COMMIT` / `ROLLBACK` |
| **Planner** | Rule-based access path (`PK_POINT_LOOKUP`, `PK_RANGE_SCAN`, `INDEX_LOOKUP`, `FULL_TABLE_SCAN`); powers `EXPLAIN` and the executor |
| **Secondary indexes** | Hash+PK packed keys in a separate B+ tree per indexed column; equality `INDEX_LOOKUP` with collision re-check (PK must fit in 31 bits) |
| **B+ tree** | Primary-key index; variable-length leaf records; point lookup, range scan, byte-based leaf splits, delete with borrow/merge; `export_structure()` for the UI |
| **Pager** | Fixed-size pages, cache, allocate; defers main-file writes inside a transaction |
| **WAL** | Log pages before writing the main file; redo on open; one fsync per COMMIT batch |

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
pagedb> INSERT INTO users VALUES (1, 'Alice');
Inserted 1 row into users.
pagedb> INSERT INTO users VALUES (2, 'Bob');
Inserted 1 row into users.
pagedb> COMMIT;
Transaction committed.
pagedb> SELECT * FROM users;
id | name
---+-----
1  | Alice
2  | Bob
2 rows
pagedb> SELECT * FROM users WHERE id = 2;
id | name
---+-----
2  | Bob
1 row
pagedb> EXPLAIN SELECT * FROM users WHERE id >= 1 AND id <= 2;
Plan: PK_RANGE_SCAN on users
Condition: id >= 1 AND id <= 2
Estimated rows: ~2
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

Transactions: `BEGIN` ... `COMMIT` groups many changes into one durable
unit (one WAL fsync for the batch). `ROLLBACK` undoes everything since
`BEGIN`. Outside a transaction, each `INSERT` / `CREATE TABLE` /
`DELETE` / `UPDATE` still autocommits on its own.

`EXPLAIN` shows the access path the executor will use (`PK_POINT_LOOKUP`,
`PK_RANGE_SCAN`, `INDEX_LOOKUP`, or `FULL_TABLE_SCAN`) without changing any
data. Full-scan estimates use the real per-table row count stored in the
catalog. After `CREATE INDEX idx ON t (col)`, equality filters on `col`
use `INDEX_LOOKUP` (equality only; primary keys must fit in 31 bits).

## Web UI

Install runtime dependencies (Flask) into your venv, then start the UI:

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

`BEGIN` / `COMMIT` / `ROLLBACK` work across requests because the process
keeps one shared `Database` object (requests are handled one at a time).
Trees with more than 200 nodes show a “too large to draw” note instead
of an SVG.

## Tests

```bash
python -m pytest
```

All unit tests (pager, B+ tree, SQL, WAL, CLI helpers, web UI) should pass.
Skip long stress tests with `python -m pytest -m "not slow"`.

## Benchmarks

```bash
python benchmarks/bench.py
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

## Limitations and tradeoffs

- **Integer keys only** — the first column must be `INT` and is the B+ tree key.
- **Rule-based planner only** — no cost model. Secondary indexes support
  **equality only** (`WHERE indexed_col = value` → `INDEX_LOOKUP`); ranges
  still need the primary key. Index estimates use a fixed fraction of
  `row_count`. Range estimates are the inclusive key window
  (`high - low + 1`), not a histogram of actual matches. When a table has a
  secondary index, primary keys must fit in **31 bits** (`0 .. 2**31-1`).
- **Variable-length values, 1,000-byte cap** — leaf pages pack records with a
  slot directory (key + offset + length) and payloads growing from the end of
  the page. Values may be any length up to `MAX_VALUE_SIZE` (1,000 bytes);
  tiny values pack more tightly than the old fixed-slot layout. Leaves
  split/merge by *bytes used*, not by key count. A single TEXT field is
  capped so tag + length + data still fit in that budget.
- **No updating the primary key** — `UPDATE ... SET id = ...` is rejected; change
  non-key columns only. To “move” a key, delete the old row and insert a new one.
- **No old-file compatibility** — the file header carries a format version
  (currently 6, which stores secondary-index catalog entries). Older files
  are rejected with “unsupported file format version”.
- **DELETE / UPDATE need a WHERE** — bare `DELETE FROM t` / `UPDATE t SET ...`
  without `WHERE` is not supported. `EXPLAIN` only wraps `SELECT` / `UPDATE` /
  `DELETE`.
- **One table per tree** — each table owns its own B+ tree; the catalog on page 1
  remembers schemas, root pages, row counts, indexes, and the shared free-list
  head so pages freed by any table or index can be reused by any.
- **Single-threaded** — no concurrent connections or locking protocol.
- **No nested transactions** — a second `BEGIN` (or `COMMIT`/`ROLLBACK`
  without `BEGIN`) raises `TransactionError`.
- **Transaction dirty-page cap** — an explicit `BEGIN` … `COMMIT` may dirty at
  most `MAX_TXN_DIRTY_PAGES` distinct pages (default **2,000**, overridable via
  `Database(..., max_txn_dirty_pages=...)`). Exceeding the cap auto-rolls the
  transaction back and raises `TransactionTooLargeError`; commit in smaller
  batches. Autocommit statements are unaffected.
- **Crash recovery tested by simulation** — WAL redo is covered by tests that
  simulate a crash (corrupt / missing commit), not by pulling the power cord.
  An open transaction with no commit marker is discarded on reopen.


