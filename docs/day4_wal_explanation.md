# Day 4 — Write-Ahead Log (WAL) Explained

This document walks through crash safety in simple words: what the WAL is,
how records are written, how recovery works on open, and **why** each design
choice was made.

The public Pager API (`read_page`, `write_page`, `allocate_page`, `close`)
stays the same so Days 1–3 tests still pass. We only added `commit()` and
wired logging under the hood.

---

## What problem does a WAL solve?

Without a log, a crash in the middle of updating the `.db` file can leave
pages half-written. After reboot you might see a torn page, a wrong
`page_count`, or a catalog that does not match the tree.

A **write-ahead log** means:

1. First, append the new page image to a separate log file and force it to
   disk (`flush` + `os.fsync`).
2. Only then write that page into the main database file.
3. When a whole SQL statement is done, append a **commit marker**.

If power fails after the log is durable but before (or during) the main-file
write, the next open **replays** every committed page from the WAL onto the
main file. That is called **redo recovery**.

```text
SQL INSERT / CREATE
        │
        ▼
   change pages in memory
        │
        ▼
   for each dirty page:
        append PAGE record → fsync WAL
        write page to demo.db
        │
        ▼
   append COMMIT record → fsync WAL
```

On the next open:

```text
open demo.db + demo.db-wal
        │
        ▼
   read WAL records
        │
        ├─ bad checksum  → ignore that record
        ├─ no COMMIT yet → ignore those page records
        └─ has COMMIT    → rewrite those pages into demo.db
        │
        ▼
   truncate WAL (checkpoint)
```

---

## Big design choices (and why)

### 1. Separate file next to the database

Path rule: `wal_path_for("demo.db")` → `"demo.db-wal"`.

**Why not put the log inside the `.db` file?** A crash while extending the
main file is exactly what we are trying to survive. A second file keeps
“intent to write” out of the structure we might be repairing.

**Why the `-wal` suffix?** Same idea as SQLite’s companion WAL naming: easy
to find, easy to delete, sits beside the database.

### 2. Full page images (not byte diffs)

Each PAGE record stores: page number + all 4096 bytes + checksum.

**Why full pages?** Diffs are smaller but harder to reason about. For a
teaching engine, “here is the entire new page” makes recovery a simple
`seek` + `write`.

### 3. Checksums with `zlib.crc32`

Every record ends with a 4-byte CRC over the type (and page payload).

**Why?** If the machine dies mid-append, the last record may be truncated or
garbage. A bad CRC means “do not trust this frame.”

### 4. Commit markers define a transaction

`Database.execute()` treats one `INSERT` or `CREATE TABLE` as one unit:
after the statement’s page writes, it calls `pager.commit()`.

**Why not commit on every page?** Then a multi-page INSERT that crashed
halfway would still “commit” the first pages. Grouping under one marker
lets recovery ignore the whole unfinished statement’s log records.

**Why not commit on SELECT?** SELECT does not change pages. No new durable
work to mark.

### 5. Redo-only (no undo)

We still write through to the main file after logging. Recovery **re-applies**
committed pages; it does **not** roll back main-file bytes for uncommitted
work.

**Why this simplification?** Full atomicity needs either:

- keep changes only in the WAL until commit, or
- keep undo information

Those are great next lessons. Day 4 focuses on the classic “log first, then
data, then recover with redo” story, which already protects the dangerous
window between “WAL durable” and “main file fully updated.”

### 6. Pager public API unchanged (+ `commit`)

Callers still use `Pager(path)`, `read_page`, `write_page`, `allocate_page`,
`close`. Internally every durable write goes through
`_write_page_internal(..., use_wal=True)`.

**Why?** Days 1–3 tests and the B+ tree never needed to know about logging.
`commit()` is the only new public hook, used by the SQL layer.

### 7. Recovery writes with `use_wal=False`

When redoing pages we must not append them to the WAL again (that would
grow the log forever and confuse the next recovery).

**Why a flag instead of a second code path?** One function owns “put these
bytes on this page number”; the flag only toggles logging.

---

## Section-by-section walkthrough

### `wal.py` — constants and path helper

```text
WAL_MAGIC     = b"WALREC01"
PAGE_RECORD   = 1
COMMIT_RECORD = 2
PAGE_SIZE     = 4096   # duplicated to avoid circular import with pager
```

`wal_path_for(db_path)` only does `db_path + "-wal"`.

**Why duplicate `PAGE_SIZE`?** `pager.py` imports `Wal` from `wal.py`. If
`wal.py` also imported `pager.py`, Python would hit a circular import. The
constant is tiny and documented to stay in sync.

---

### `encode_page_record` / `encode_commit_record`

**PAGE record layout**

| Bytes | Field |
|------:|-------|
| 8 | magic `WALREC01` |
| 1 | type = 1 |
| 4 | page number (uint32 LE) |
| 4096 | full page bytes |
| 4 | CRC32 of (type + page_num + data) |

**COMMIT record layout**

| Bytes | Field |
|------:|-------|
| 8 | magic |
| 1 | type = 2 |
| 4 | CRC32 of (type) |

These helpers are pure functions: easy to unit-test with a round trip
(write bytes, parse bytes, compare).

**Why put CRC after the payload?** You can read a fixed-size frame, then
verify. A torn write at the end fails the check.

---

### `Wal.append_page` / `Wal.commit` / `_append_raw`

```text
seek end → write record → flush → os.fsync(fileno)
```

- `flush()` pushes Python’s buffer to the OS.
- `fsync()` asks the OS to push to stable storage.

**Why both?** Without `fsync`, a “successful” write might still sit in a
disk cache and vanish on power loss — which defeats the whole point of a WAL.

---

### `Wal.read_all_records`

Scans the file from offset 0:

1. Need enough bytes for a header; else stop (truncated file).
2. Magic must be `WALREC01`; else stop.
3. If PAGE: require full `PAGE_RECORD_SIZE`; verify CRC; on failure **skip
   that frame** and keep going.
4. If COMMIT: same idea with the smaller size.
5. Unknown type: stop.

**Why skip a bad PAGE frame instead of aborting the whole file?** The test
`test_corrupted_record_is_ignored` expects a later good committed record to
still apply. For a teaching WAL, “skip one bad frame” is clearer than a
complex resync algorithm.

**Why stop on bad magic?** We do not try to search forward for the next
magic. Keeping the scanner boring avoids subtle bugs.

---

### `Wal.committed_pages`

```text
pending = []
for each good record:
    PAGE   → append to pending
    COMMIT → move pending into the “apply” list, clear pending
# anything still in pending had no commit → dropped
```

**Why a pending buffer?** That is the transaction. Commit means “these page
images are official redo work.” No commit means “crash mid-statement; do
not redo.”

---

### `Wal.checkpoint`

`truncate(0)` + flush + fsync.

**Why clear after recovery?** Once committed pages are copied into the main
file, the log is leftover insurance. Emptying it keeps the next open fast
and avoids replaying forever.

---

### Changes inside `pager.py`

#### Open path

- Always construct `self._wal = Wal(wal_path_for(path))`.
- Existing file: load header, then `_recover()`.
- New file: write the initial header through the WAL-aware path.

#### `_write_page_internal`

Shared by `write_page`, `_write_header`, and `allocate_page`:

1. Optionally `wal.append_page`
2. Update cache
3. Seek/write/flush the main file

#### `_recover`

1. `pages = self._wal.committed_pages()`
2. For each `(page_num, data)`:
   - If it is page 0, trust a valid header’s `page_count`
   - Grow `_page_count` if redo mentions a new page
   - Write with `use_wal=False`
3. `self._wal.checkpoint()`
4. Refresh `_page_count` from the cached header

**Why special-case page 0?** Crash simulation grows the database by logging
a new header (`page_count = 2`) and page 1. Recovery must learn the new
size from that header before `read_page(1)` is legal.

#### `commit()`

Thin wrapper: `self._wal.commit()`.

#### `close()`

Closes both the main file and the WAL handle.

---

### Changes inside `database.py`

After `execute_statement(...)` returns successfully:

```python
if isinstance(stmt, (CreateTable, Insert)):
    self.pager.commit()
```

**Why here instead of inside the executor?** The executor should stay about
“run this statement against trees.” Durability policy (“one SQL statement =
one commit”) belongs at the Database front door.

**What about pages written during `Database.__init__`?** Opening a brand-new
file allocates the catalog page before any SQL. Those WAL records sit
without a commit until the first `CREATE`/`INSERT`, which then commits
everything pending — or, if you close without SQL, the next open ignores
uncommitted log records while the main file already has the write-through
bytes. Either way the catalog remains usable.

---

## How the tests map to the design

| Test | Idea it locks in |
|------|------------------|
| `test_log_record_round_trip` | Encode/decode + checksum |
| `test_recovery_applies_committed_changes` | Commit ⇒ redo into main file, then checkpoint |
| `test_recovery_ignores_uncommitted_changes` | No commit ⇒ do not apply |
| `test_corrupted_record_is_ignored` | Bad CRC skipped; later good commit still works |
| `test_crash_simulation` | WAL+commit only; reopen restores pages |
| `test_database_execute_commits` | SQL INSERT/CREATE survive reopen |
| `test_wal_path_next_to_db` | Naming rule `*.db-wal` |

The crash simulation is the heart of Day 4: we deliberately **skip** the
main-file write, leave durable PAGE+COMMIT records in the WAL, reopen the
Pager, and check that page data (and `page_count`) come back.

---

## What this is *not* (on purpose)

- Not a full ARIES-style undo/redo logger
- Not group commit / concurrent transactions
- Not a shared-memory WAL reader like SQLite’s `-shm`
- Not protecting against a buggy checksum skip that lands mid-frame on
  random corruption (we assume mostly “torn tail” failures)

Those omissions keep the file small enough to read in one sitting while
still teaching the real rule:

> **Never write the durable database page until the log that describes that
> write is itself durable — and only trust log records that committed cleanly.**

---

## Quick mental model

| Piece | Role |
|-------|------|
| `demo.db` | Source of truth after recovery / checkpoint |
| `demo.db-wal` | Ordered intentions: page images + commits |
| `append_page` | “I am about to change page N to these bytes” |
| `commit` | “That statement finished; redo is allowed” |
| `_recover` | “Replay committed intentions, then empty the log” |

If you remember only one sentence from Day 4: **log it, fsync it, then write
the database; on open, redo committed log records and clear the WAL.**
