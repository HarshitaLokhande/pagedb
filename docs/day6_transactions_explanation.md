# Day 6 — Transactions (BEGIN / COMMIT / ROLLBACK) Explained

This document walks through explicit transactions in simple words: what
`BEGIN`, `COMMIT`, and `ROLLBACK` do, how they connect to the WAL and the
page cache, and **why** each design choice was made.

All previous tests still pass. Outside a transaction, behavior is unchanged:
each `INSERT` or `CREATE TABLE` still commits on its own (autocommit).

---

## What problem do transactions solve?

Without transactions, every `INSERT` pays for its own WAL commit marker and
`fsync`. Loading 100,000 rows means ~100,000 disk syncs. That is honest, but
slow — and you cannot say “do these twenty changes as one unit, or undo them
all.”

A transaction groups many statements into **one durable unit**:

```text
BEGIN;
  INSERT ...;
  INSERT ...;
  CREATE TABLE ...;
COMMIT;     -- everything becomes durable together
-- or --
ROLLBACK;   -- everything since BEGIN is discarded
```

```text
BEGIN
  │
  ├─ statements change the in-memory cache
  │   and append PAGE records to the WAL
  │   (no commit marker yet, no main-file write yet)
  │
  ├─ SELECT sees those uncommitted changes
  │
  ▼
COMMIT ──► one COMMIT marker + one fsync
           then flush dirty pages to the .db file
     or
ROLLBACK ► restore cache / catalog / page_count
           truncate WAL back to the BEGIN position
```

If the program crashes with an open transaction (no `COMMIT` yet), recovery
sees page records **without** a commit marker and ignores them. The main
file was never updated for that work, so the database reopens clean.

---

## Big design choices (and why)

### 1. Keep autocommit exactly as before

Outside `BEGIN` ... `COMMIT`, `Database.execute()` still calls
`pager.commit()` after every `INSERT` / `CREATE TABLE`.

**Why?** Day 4–5 tests and mental model stay valid. Transactions are an
opt-in path, not a rewrite of everyday SQL.

### 2. Defer main-file writes inside a transaction

During an explicit transaction the pager:

1. Appends each changed page to the WAL (**without** `fsync` per page).
2. Updates the in-memory page cache (so reads see own writes).
3. Does **not** write those pages into the `.db` file yet.

On `COMMIT` it writes one commit marker, `fsync`s once, then copies dirty
pages into the main file.

**Why defer the main file?** If we wrote the `.db` file before `COMMIT` and
then crashed, recovery would ignore the WAL (no marker) but the main file
would already be dirty. Deferring means “no commit marker ⇒ no changes
applied” is literally true for both the WAL and the database file.

### 3. One `fsync` for the whole batch

`Wal.append_page(..., sync=False)` during a transaction only flushes Python
buffers. The expensive `os.fsync` happens once inside `Wal.commit()` when
`COMMIT` runs.

**Why?** That is the main speed win versus autocommit. Benchmarks compare
100,000 single-statement inserts against batches of 1,000 inside
`BEGIN` ... `COMMIT`.

### 4. Snapshot at BEGIN for ROLLBACK

At `BEGIN` we remember:

- a copy of the page cache
- the current `page_count`
- the WAL file size (`tell()`)
- a copy of the catalog (`tables` / root pages)

`ROLLBACK` restores those snapshots and truncates the WAL to the saved
offset.

**Why a snapshot instead of “undo log”?** For a teaching engine, copying the
small in-memory cache and catalog is easy to understand. We do not need a
second log format. Tree objects are re-attached with `BPlusTree.attach`
using the old root page numbers so roots match the pre-BEGIN state.

### 5. Nested BEGIN / stray COMMIT / ROLLBACK are hard errors

`TransactionError` is raised for:

- `BEGIN` while already in a transaction
- `COMMIT` or `ROLLBACK` with no open transaction

**Why?** Nested transactions and savepoints add a lot of complexity. Clear
errors keep the API honest for beginners.

### 6. SQL plumbing mirrors CREATE / INSERT

`BEGIN`, `COMMIT`, and `ROLLBACK` are keywords in the tokenizer, tiny
statement objects in the parser, and special cases in `Database.execute`
(not deep in the row executor). The CLI prints short messages for each.

**Why handle them in `Database`?** A transaction touches the pager **and**
the catalog. The executor only knows about one statement’s tables/trees;
`Database` owns both layers.

---

## Section-by-section walkthrough

### `errors.py` — `TransactionError`

A dedicated subclass of `PageDBError` so callers (and the CLI) can tell
“you misused BEGIN/COMMIT” apart from a syntax typo.

### `tokenizer.py` — new keywords

`BEGIN`, `COMMIT`, and `ROLLBACK` join the keyword set. They tokenize like
any other keyword (case-insensitive, stored uppercase).

### `parser.py` — three empty statement types

```python
@dataclass
class Begin: ...
@dataclass
class Commit: ...
@dataclass
class Rollback: ...
```

Each is just a marker: the statement has no tables or values. `parse()`
dispatches on the first keyword the same way it does for `SELECT`.

### `wal.py` — optional sync, tell, truncate

- `append_page(..., sync=True|False)` — autocommit keeps `sync=True`;
  transactions pass `False` until `commit()`.
- `tell()` — byte offset at end of file; bookmark for ROLLBACK.
- `truncate(pos)` — drop everything after `pos` (uncommitted page records).

Recovery is unchanged: `committed_pages()` still only returns pages that
sit before a commit marker. An open transaction never writes that marker,
so a crash discards it automatically.

### `pager.py` — transaction-aware write path

New state:

- `_in_transaction`
- `_dirty` — page numbers changed since BEGIN
- `_txn_cache_snapshot`, `_txn_page_count`, `_txn_wal_pos`

New methods:

- `begin_transaction()` — take snapshots
- `commit_transaction()` — WAL commit + fsync, then write dirty pages to
  the `.db` file
- `rollback_transaction()` — restore cache / page_count, truncate WAL

`close()` deliberately does **not** flush dirty uncommitted pages to the
main file. That matches “exit with an open transaction ⇒ discard.”

### `database.py` — autocommit vs explicit txn

```text
execute(sql)
   │
   ├─ BEGIN    → snapshot catalog, pager.begin_transaction()
   ├─ COMMIT   → pager.commit_transaction()
   ├─ ROLLBACK → pager.rollback_transaction(), restore catalog
   │
   └─ other statements
         execute_statement(...)
         if INSERT/CREATE and NOT in_transaction:
             pager.commit()   # autocommit
```

Catalog rollback rebuilds `self.tables` and re-attaches every
`BPlusTree` at the snapshotted root. That undoes both inserts into
existing tables and a `CREATE TABLE` that happened inside the transaction.

### `executor.py` / `cli.py`

The executor refuses to run `Begin`/`Commit`/`Rollback` itself (those must
go through `Database`). The CLI formats friendly one-liners such as
“Transaction committed.” and documents the commands in `.help`.

### Benchmarks

`benchmarks/bench.py` times:

1. 100,000 inserts with autocommit (before)
2. 100,000 inserts in batches of 1,000 inside `BEGIN` ... `COMMIT` (after)

…plus the same lookup / scan / range numbers as Day 5. Results land in
`benchmarks/results.md` and are mirrored in `README.md`.

On one machine the before/after insert numbers were roughly:

| Mode | Throughput | Wall time for 100k rows |
|------|------------|-------------------------|
| Autocommit | ~589 inserts/sec | ~170 s |
| Batches of 1,000 | ~3,445 inserts/sec | ~29 s |

That is about a **6×** speedup from paying one `fsync` per batch instead of
one per row.

---

## How crash recovery interacts with transactions

| Situation | WAL | Main `.db` file | After reopen |
|-----------|-----|-----------------|--------------|
| Autocommit INSERT finished | pages + COMMIT | already write-through | data present |
| Inside BEGIN, then crash | pages, **no** COMMIT | unchanged (writes deferred) | inserts gone |
| COMMIT finished, then crash before main flush | pages + COMMIT | maybe incomplete | recovery **redoes** committed pages |

The third row is why we still write a commit marker **before** relying on
the main file: the classic WAL redo rule from Day 4 still protects COMMIT.

---

## What we did **not** build (on purpose)

- Nested transactions / savepoints
- Concurrent connections or locking
- Partial rollback of a single statement inside a larger txn
- `fsync` of the main database file on every COMMIT (WAL fsync is the
  durability point we teach first)

Those belong in a production engine. Here the goal is a clear mental model:
**autocommit for one statement, explicit transactions for a batch, ROLLBACK
and crash both mean “no commit marker ⇒ nothing happened.”**
