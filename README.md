# pagedb

A small database engine I built from scratch in Python to learn how real databases work.

It stores data in a single file, has its own SQL, supports transactions, survives crashes, and has a web page that draws the B+ tree live while you run queries.

It is a learning project. It is not fast and not meant for production.

![B+ tree after loading 300 rows](docs/tree.png)

## What it can do

**Storage**
- Fixed 4096-byte pages in one file, with a page cache
- Persistent B+ tree: insert, search, range scan, delete with borrow and merge
- Variable-length records, values up to 1,000 bytes
- A shared free-page list, so deleted pages get reused

**SQL**
- CREATE TABLE, DROP TABLE, ALTER TABLE ADD COLUMN
- INSERT (single and multi-row), UPDATE, DELETE, SELECT
- WHERE with =, !=, <, >, AND, OR, NOT, IN, BETWEEN, LIKE, IS NULL
- ORDER BY, LIMIT, DISTINCT, GROUP BY, HAVING
- COUNT, SUM, AVG, MIN, MAX
- INNER JOIN and LEFT JOIN (index nested loop, hash join, nested loop)
- Subqueries: scalar, IN, NOT IN, EXISTS, NOT EXISTS, including correlated ones
- Types INT, TEXT, REAL, BOOLEAN, plus NULL, NOT NULL, DEFAULT, UNIQUE
- Secondary indexes with CREATE INDEX (equality lookups)

**Safety**
- Write-ahead log with checksums and a commit marker
- BEGIN, COMMIT, ROLLBACK
- Crash recovery when the database opens
- Single-writer file lock, so two programs cannot damage the same file

**Tools**
- Query planner and EXPLAIN, which shows the access method a query really uses
- Command-line shell
- Web UI with a live B+ tree drawing, 5 themes, reset database, and query history

## How the pieces fit

```
SQL text
   |
tokenizer -> parser -> planner -> executor
                                     |
                              B+ tree (tables, indexes)
                                     |
                         pager ----> write-ahead log (.db-wal)
                           |
                    database file (.db)
```

Files in `pagedb_core/`:

- `pager.py`: reads and writes pages, page cache, recovery on open
- `btree.py`: the B+ tree (splits, merges, borrowing, free pages)
- `wal.py`: the write-ahead log
- `tokenizer.py`, `parser.py`: turn SQL text into objects
- `planner.py`: chooses how to run a query (what EXPLAIN prints)
- `executor.py`: runs the plan
- `database.py`: catalog, transactions, locking
- `file_lock.py`: the single-writer lock
- `cli.py`, `web.py`: the shell and the web UI

## Setup

Tested on Python 3.14 on Windows.

```
git clone https://github.com/HarshitaLokhande/pagedb.git
cd pagedb
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
pip install -r requirements-dev.txt
```

## Run it

Shell:
```
python -m pagedb_core.cli mydb.db
```
Type SQL ending with `;`. Shell commands are `.help`, `.tables` and `.exit`.

Web UI:
```
python -m pagedb_core.web mydb.db
```
Open http://127.0.0.1:5000. The "Load sample data" button adds 300 rows so you can watch the tree split. "Reset database" drops every table through the normal DROP path (refused while a transaction is open). The page also keeps the last 50 statements you ran so you can click one back into the SQL box.

## Example

```
pagedb> CREATE TABLE users (id INT, name TEXT NOT NULL, email TEXT UNIQUE);
pagedb> INSERT INTO users VALUES (1, 'Amy', 'a@x.com'), (2, 'Bob', 'b@x.com');
pagedb> EXPLAIN SELECT * FROM users WHERE name = 'Bob';
Plan: FULL_TABLE_SCAN on users
pagedb> CREATE INDEX idx_name ON users (name);
pagedb> EXPLAIN SELECT * FROM users WHERE name = 'Bob';
Plan: INDEX_LOOKUP on users using idx_name
```

After I create the index, the planner picks it on its own.

## Tests

There are 471 tests: 452 quick and 19 slow.

```
python -m pytest -m "not slow"     # quick, about 30 seconds
python -m pytest                   # everything, about 6 minutes
```

What they cover:

- Every layer has its own tests, written before the code.
- Random tests compare the B+ tree and the indexes against a plain Python dict, with fixed seeds, and run `check_invariants()` along the way.
- Crash tests start a child process and kill it with `os._exit(1)` at four points: after an autocommit, in the middle of a transaction, after the commit marker but before the main file is updated, and with a half-written log record.
- Fault-injection tests simulate lost writes, a half-written page, a partial log record, a partial flush after commit, and a crash during recovery itself.
- Rollback is tested even after a delete that merged nodes.

One fault-injection test found a real bug. If a crash left the main file shorter than its header while the log still held a committed page 0, the pager read the header first and failed to open. Now it runs recovery first in that case.

**Not proven:** I did not test real power loss. Killing a process and simulating bad writes is not the same thing, so I do not claim it is power-loss safe.

## Benchmarks

These numbers come from my laptop (Python 3.14, Windows). They compare my own modes with each other, not with other databases.

```
Inserting 100,000 rows
  one commit per insert                    589 per second
  batches of 1,000 in a transaction      3,445 per second   (about 5.8x faster)

Looking up one row, 100,000-row table
  by primary key                         6,726 per second
  by a non-key column (full scan)          4.8 per second

Range query of 100 rows by primary key     0.84 ms

Looking up by a non-key column, 20,000 rows
  full scan                               21.2 per second
  secondary index                      1,903.9 per second   (about 90x faster)

Keys per leaf page, 20,000 rows
  tiny values (about 10 bytes)               93.0   (my first fixed-slot design: about 37)
  mixed values (10 to 500 bytes)              8.7
```

Mixed values fit fewer keys per page simply because the values are bigger. That is not an improvement.

The full results are in `benchmarks/results.md`.

## Limitations

- The first column must be an INT and is the primary key. Text primary keys are not supported.
- Secondary indexes only help equality lookups, and primary keys must fit in 31 bits when an index exists.
- One writer at a time. No real concurrency (no MVCC, no fine-grained locks).
- The log is redo-only, so a transaction keeps its changed pages in memory. It is capped at 2,000 pages, and going over rolls back with a clear error.
- Every change rewrites a whole leaf page.
- The planner is rule-based with rough estimates and no statistics.
- Pure Python, so it is slow compared with real databases.
- Old file formats are not supported. Opening one gives a clear error.
- No views, triggers, window functions, or subqueries inside FROM.

## Future work

- Derived tables (FROM (SELECT ...))
- Text primary keys
- Range lookups on secondary indexes
- A cost-based planner with real statistics
- Real concurrency control
- Testing against real power loss

