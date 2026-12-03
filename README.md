# pagedb

A small **educational database engine** written in Python. It stores rows in a
single file using a pager, a B+ tree index, a tiny SQL layer, and a write-ahead
log (WAL) for crash recovery. The goal is to show how these pieces fit together
— not to compete with SQLite.

## Architecture

```text
                 ┌─────────────────────┐
                 │   CLI shell (cli)   │
                 │  "pagedb> " prompt  │
                 └──────────┬──────────┘
                            │ SQL text
                            ▼
                 ┌─────────────────────┐
                 │      Database       │
                 │  tokenize → parse   │
                 │  → execute          │
                 └──────────┬──────────┘
                            │
              ┌─────────────┼─────────────┐
              ▼             ▼             ▼
         Catalog        B+ tree       Row codec
        (page 1)     (per table)   (pack values)
              │             │
              └──────┬──────┘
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
| **Database / SQL** | Tokenize, parse, and run `CREATE` / `INSERT` / `SELECT` |
| **B+ tree** | Primary-key index; point lookup, range scan, leaf splits |
| **Pager** | Fixed-size pages, cache, allocate |
| **WAL** | Log pages before writing the main file; redo on open |

## Quick start — CLI

```bash
python -m pagedb_core.cli mydb.db
```

### Example session

```text
pagedb> CREATE TABLE users (id INT, name TEXT);
Created table users.
pagedb> INSERT INTO users VALUES (1, 'Alice');
Inserted 1 row into users.
pagedb> INSERT INTO users VALUES (2, 'Bob');
Inserted 1 row into users.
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
pagedb> .tables
users
pagedb> .exit
Bye.
```

Meta-commands (no semicolon needed): `.help`, `.tables`, `.exit`.

SQL must end with `;`. You can split a statement across several lines.

## Tests

```bash
python -m pytest
```

All unit tests (pager, B+ tree, SQL, WAL, CLI helpers) should pass.

## Benchmarks

```bash
python benchmarks/bench.py
```

This creates `benchmarks/bench.db` (gitignored), times inserts and lookups,
prints a table, and writes `benchmarks/results.md`.

### Results (from a real run on this machine)

| Benchmark             | Result            | Notes                                |
|-----------------------|-------------------|--------------------------------------|
| Bulk insert           | 385 inserts/sec   | 100,000 rows in 259.98s              |
| PK lookup (id = n)    | 2,356 lookups/sec | 1,000 queries, 1,000 hits, 0.424s    |
| Full scan (score = n) | 3.8 lookups/sec   | 1,000 queries, 100,000 hits, 260.67s |
| Range query (PK)      | 0.44 ms           | 100 rows (id 40000..40099)           |

Primary-key lookups use the B+ tree (`O(log n)` pages). Filtering on a
non-key column must scan every leaf, which is why it is hundreds of times
slower. Each `INSERT` ends with a WAL commit (including `fsync`), so bulk
load is intentionally honest rather than artificially fast.

## Limitations and tradeoffs

- **Integer keys only** — the first column must be `INT` and is the B+ tree key.
- **Fixed 100-byte values** — non-key columns are packed into a value blob capped
  at `MAX_VALUE_SIZE` (100 bytes).
- **No delete or node merging** — inserts and splits are supported; deletes and
  rebalancing are out of scope for this teaching engine.
- **One table per tree** — each table owns its own B+ tree; the catalog on page 1
  remembers schemas and root pages.
- **Single-threaded** — no concurrent connections or locking protocol.
- **Crash recovery tested by simulation** — WAL redo is covered by tests that
  simulate a crash (corrupt / missing commit), not by pulling the power cord.

## Author

<!-- Write your name, contact, and a short bio here. -->

## Resume / portfolio

<!-- Link your resume, related projects, or write-up here. -->
