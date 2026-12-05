# Day 15 — Single-Writer File Lock Explained

This document walks through the Day 15 work in simple words: why a database
needs a single writer, how the companion lock file works on Windows and
Unix, how the in-process registry and thread lock fit in, and what the
tests prove.

All previous tests still pass. New coverage lives in
`tests/test_file_lock.py` (with helper `tests/lock_worker.py`).

---

## What problem does a file lock solve?

pagedb is a **single-writer** engine. Two processes opening the same
`.db` file and writing at once could corrupt the WAL, the catalog, or
page contents.

Before Day 15 there was nothing stopping that. Day 15 adds:

1. An **OS lock** on a companion file (`mydb.db-lock`) so another
   *process* cannot open the same database.
2. An **in-process registry** so a second `Database` on the same path
   in *this* process also fails clearly.
3. A **threading.Lock** on each `Database` so two threads cannot run
   `execute` / `export_tree` / `close` at the same time on one object.

```text
Process A                         Process B
─────────                         ─────────
Database("mydb.db")
  └─ lock mydb.db-lock  ──OK──►
                                  Database("mydb.db")
                                    └─ lock mydb.db-lock  ──FAIL──►
                                       DatabaseLockedError
```

---

## Big design choices (and why)

### 1. Lock a companion file, not the `.db` itself

The lock lives on `path + "-lock"` (for example `mydb.db-lock`).

**Why not lock the main file?** The pager and WAL already open those
files for read/write. A separate tiny lock file keeps locking rules
simple and matches the usual “sidecar” pattern (similar in spirit to
how other engines keep lock/journal companions next to the data file).

The lock file can stay on disk after close. That is fine — holding the
*OS lock* matters, not whether the empty file exists. `.gitignore`
includes `*-lock` so these files are not committed.

### 2. Windows and Unix need different APIs

| Platform     | API used                         |
|--------------|----------------------------------|
| Windows      | `msvcrt.locking` (non-blocking)  |
| Linux / macOS| `fcntl.flock` (non-blocking)     |

A small helper in `pagedb_core/file_lock.py` picks the right one.

**Why non-blocking?** If the database is busy, fail immediately with
`DatabaseLockedError` and a readable message, instead of hanging until
the other process finishes.

### 3. Crash must not leave the DB locked forever

Both `msvcrt.locking` and `fcntl.flock` are tied to the open file
handle. When the process dies — even via `os._exit` with no Python
cleanup — the OS closes handles and **releases the lock**.

So:

- Friendly `close()` → we unlock and close the lock file ourselves.
- Hard crash / kill → the OS unlocks for us.

That is the property the subprocess crash test checks.

### 4. In-process registry (same path, same process)

OS locks alone are not perfectly portable for “two opens in one
process.” So we also keep a dict of absolute paths currently held in
this process.

Second `Database(same_path)` → `DatabaseLockedError` before or via
that registry, with a clear message containing “locked”.

### 5. Threading lock on the Database object

The file lock stops *other processes / connections*. Inside one
`Database` instance, a `threading.Lock` wraps `execute`, `export_tree`,
and `close` so two threads cannot interleave statements on the same
object.

The web UI already had its own request lock; the engine-level lock
makes the single-threaded rule true even without the UI.

---

## What each piece of code does

### `DatabaseLockedError` (`errors.py`)

A specific `PageDBError` subclass. Callers and tests can catch “someone
else has this file” without treating it like bad SQL.

### `file_lock.py`

- `lock_path_for(path)` → `path + "-lock"`.
- `FileLock.acquire()` — open companion file, lock one byte
  (non-blocking), register the absolute path.
- `FileLock.release()` — unlock, close, unregister (idempotent).

### `Database.__init__` / `close`

Open order:

1. Create thread lock.
2. Acquire file lock (may raise `DatabaseLockedError`).
3. Open pager / load catalog.
4. On any failure after the file lock was taken → release it so a
   half-open database does not stick.

Close order:

1. Under the thread lock, close the pager.
2. Release the file lock.

### Fault-injection `_abandon`

Day 14 tests simulate a crash by abandoning handles without
`db.close()`. That path must also `release()` the file lock, because a
real process death would have done so. Otherwise reopen in the same
pytest process would hit `DatabaseLockedError` and look like a recovery
bug.

---

## What the tests prove

| Test | Idea it locks in |
|------|------------------|
| Second open, same process | Registry / lock → `DatabaseLockedError` with a clear message |
| Subprocess `hold` | Parent cannot open while child holds the OS lock |
| Subprocess `crash` (`os._exit`) | After the child dies, parent can open again |
| Close then reopen | Friendly close releases the lock cleanly |
| Thread inserts | Two threads on one `Database` complete without corruption |
| Existing crash / fault tests | Still pass; abandon path releases the lock |

Every subprocess call uses a **30-second timeout** so a hung child
cannot freeze the suite.

Worker script: `tests/lock_worker.py` with modes `hold` and `crash`.

---

## What this does *not* prove

- Multiple readers with one writer (we are exclusive single-writer only).
- A full lock protocol across network filesystems (NFS quirks, etc.).
- That every possible kill signal was tested — we rely on OS handle
  cleanup, checked via `os._exit` in a child process.
- Removing the companion `-lock` file from disk (we leave it; only the
  OS lock matters).

---

## How to run

```text
python -m pytest tests/test_file_lock.py -q
python -m pytest -m "not slow"
```

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/file_lock.py` | Cross-platform companion-file lock + registry |
| `pagedb_core/errors.py` | `DatabaseLockedError` |
| `pagedb_core/database.py` | Acquire on open, release on close; thread lock |
| `.gitignore` | `*-lock` |
| `tests/test_file_lock.py` | New lock tests |
| `tests/lock_worker.py` | Subprocess hold / crash helper |
| `tests/test_fault_injection.py` | `_abandon` releases lock; cleanup lock path |
| `tests/test_crash_real.py` | Cleanup lock path in tearDown |
| `docs/day15_file_lock.md` | This explanation |
