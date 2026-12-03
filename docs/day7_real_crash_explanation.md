# Day 7 — Real Crash-Recovery Tests Explained

This document walks through the Day 7 work in simple words: why simulated
crashes are not enough, how a subprocess hard-exit works, what each crash
point proves, and **why** each design choice was made.

All previous tests still pass. The four new tests live in
`tests/test_crash_real.py` and use the helper `tests/crash_worker.py`.
Small test-only hooks in `pager.py` / `wal.py` are inactive unless the
environment variable `PAGEDB_CRASH_AT` is set.

---

## What problem do “real” crash tests solve?

Day 4 and Day 6 already tested recovery by **simulating** a crash in the
same process: write WAL bytes by hand, skip a main-file write, or call
`db.close()` without `COMMIT`. That checks the recovery *logic*, but it
does not prove the engine survives a process that dies mid-flight.

A real crash is messier:

- Python does **not** run `__del__`, `atexit`, or `close()` handlers.
- File objects may still hold unflushed buffers in user space.
- The OS reclaims the process; the next opener is a **different** process.

So Day 7 launches a **child process**, lets it do SQL, then kills it with
`os._exit(1)` (hard exit, no cleanup). The parent waits, reopens the same
`.db` / `.db-wal` files, and checks the data.

```text
pytest process                         crash_worker.py (child)
──────────────                         ──────────────────────
create empty path
subprocess.run(worker, timeout=30) ──► open Database
                                       run SQL for one scenario
                                       os._exit(1)   ◄── no close()
wait for exit code 1
Database(path)  ── recovery on open ─► committed pages redone
assert SELECT rows                     uncommitted / torn ignored
```

---

## Big design choices (and why)

### 1. Separate worker script, not threads

The worker is `tests/crash_worker.py`, started with `subprocess.run`.

**Why not a thread?** Threads share memory and file handles with the
parent. Killing a thread is not a process crash, and `os._exit` would
kill the whole pytest process too.

**Why not `os.fork()`?** Fork is not portable on Windows (this project
runs on Windows). `subprocess` works everywhere.

### 2. `os._exit(1)` instead of `sys.exit` or `db.close()`

`sys.exit` raises `SystemExit` and still runs cleanup. `db.close()` is
an orderly shutdown. `os._exit(1)` skips all of that — closest cheap
approximation of “power cord pulled” for user-space buffers that were
already `flush`/`fsync`’d.

**Why exit code 1?** So the parent can assert “the child really crashed”
(`returncode == 1`) and distinguish that from a worker bug (`exit 2`).

### 3. Every subprocess call has a 30-second timeout

`subprocess.run(..., timeout=30)` stops a hung child from freezing CI.

**Why 30 seconds?** Far above normal runtime (a few inserts), but short
enough that a deadlock fails the test instead of hanging forever.

### 4. Test-only hooks via `PAGEDB_CRASH_AT`

Crash points (a) and (b) can die in the worker *after* SQL returns.
Crash points (c) and (d) must die **inside** the storage engine, between
two disk steps the worker cannot see. Tiny hooks check an environment
variable and call `os._exit(1)`.

**Why an env var, not a public API?** Hooks must stay out of the normal
teaching API. Unset variable ⇒ hooks do nothing. Only the worker arms
them for one statement.

**Why comment them clearly?** So beginners never mistake test scaffolding
for production durability logic.

### 5. Arm hooks only for the crashing statement

The worker clears `PAGEDB_CRASH_AT` at start, creates tables / durable
rows first, **then** sets the variable right before the statement that
should die. That way CREATE TABLE does not tear its own first WAL write.

---

## The four crash points

| Point | When we die | What must happen on reopen |
|-------|-------------|----------------------------|
| **(a)** `after_autocommit` | After autocommit INSERTs returned | Alice and Bob still there |
| **(b)** `mid_transaction` | Inside BEGIN, before COMMIT | Only Alice (autocommit); Bob/Carol gone |
| **(c)** `after_wal_commit` | After WAL COMMIT+fsync, before main flush | Alice recovered via WAL redo |
| **(d)** `torn_wal` | Mid-append: half a WAL record on disk | Alice kept; torn Bob ignored |

These match the WAL rules from Day 4 / Day 6:

- Commit marker present and durable ⇒ redo those pages.
- No commit marker ⇒ ignore those page records.
- Truncated / bad-checksum last frame ⇒ stop / skip; do not apply it.

---

## Section-by-section walkthrough

### `tests/crash_worker.py` — the child process

**Purpose:** one small program the tests can kill.

**CLI:** `python crash_worker.py <db_path> <crash_point>`

**Import path:** inserts the project root onto `sys.path` so
`from pagedb_core.database import Database` works when launched as a
file (not only under pytest’s import setup).

**Handlers:**

1. **`run_after_autocommit`** — CREATE + two INSERTs, then `_die()`.
   By then each statement already ran `pager.commit()` (WAL marker +
   fsync) and wrote the main file. Hard exit should not lose them.

2. **`run_mid_transaction`** — durable Alice, then BEGIN + Bob + Carol,
   then `_die()` with no COMMIT. Page records may sit in the WAL without
   a marker; the main file was never updated for the txn (Day 6 deferral).
   Recovery drops Bob and Carol.

3. **`run_after_wal_commit`** — CREATE table (autocommit), set
   `PAGEDB_CRASH_AT=after_wal_commit`, BEGIN, INSERT Alice, COMMIT.
   The hook in `Pager.commit_transaction` fires after `Wal.commit()` and
   before dirty pages hit the `.db` file. If the hook never fires, the
   worker exits with code 2 so the test fails loudly.

4. **`run_torn_wal`** — durable Alice, set `PAGEDB_CRASH_AT=torn_wal`,
   then INSERT Bob. The next WAL append writes half a record, fsyncs,
   and exits. Alice’s earlier COMMIT stays intact; Bob never committed.

**Why `_die()` is a one-liner around `os._exit(1)`?** So every scenario
shares the same “no cleanup” meaning and the script reads clearly.

### `tests/test_crash_real.py` — the parent assertions

**`setUp` / `tearDown`:** fresh temp `.db` path (and delete companion
`-wal`), same style as other tests.

**`_run_worker`:**

- Builds `PYTHONPATH` with the project root.
- Clears `PAGEDB_CRASH_AT` in the parent env so pytest itself never arms
  hooks.
- Calls `subprocess.run` with `timeout=30` and captures stdout/stderr
  for assertion messages.

Each test:

1. Runs one crash point.
2. Asserts `returncode == 1`.
3. Opens `Database(self.path)` in the **parent** (triggers recovery).
4. Checks `SELECT` rows.

**Why reopen in the parent?** That is the whole point: a new process
image must understand whatever the dead child left on disk.

### `pager.py` — hook for crash point (c)

Inside `commit_transaction`, immediately after `self._wal.commit()`:

```text
WAL pages (no sync per page) ... already appended during INSERT
WAL COMMIT marker + fsync      ... just finished
★ PAGEDB_CRASH_AT=after_wal_commit → os._exit(1)
main file dirty-page flush     ... never reached
```

**Why here and not in `Wal.commit()` alone?** Autocommit already wrote
the main file before its commit marker. The interesting “marker durable,
main file stale” window is the **explicit transaction** path, where main
writes are deferred until after the marker. Putting the hook in
`commit_transaction` targets that window exactly.

**Why still safe for normal users?** The env var is unset by default;
the `if` never runs.

### `wal.py` — hook for crash point (d)

Inside `_append_raw`, before the normal full write:

```text
if PAGEDB_CRASH_AT == torn_wal:
    write first half of the record
    flush + fsync     # so the parent can see the torn bytes
    os._exit(1)
```

**Why fsync the torn half?** `os._exit` does not flush Python file
objects. Without an explicit flush/fsync, the truncated bytes might
never reach the file the parent opens, and the test would not exercise
torn-tail recovery.

**Why half a record?** Recovery’s `read_all_records()` needs a full
frame (or a valid checksum) before accepting a PAGE/COMMIT record. A
short tail hits the “torn write at end of file” branch and is ignored.
Earlier complete, checksummed records (Alice’s transaction) still parse.

**Why in `_append_raw`?** Every WAL write goes through one place — page
records and commit markers alike — so one hook covers “crash during
append.”

---

## How this connects to earlier days

| Day | Idea | Day 7 link |
|-----|------|------------|
| 4 | WAL redo + checksums + commit markers | (c) and (d) prove redo and torn-tail ignore with a real exit |
| 5 | CLI / benchmarks unchanged | No CLI changes required |
| 6 | BEGIN defers main-file writes until COMMIT | (b) and (c) only make sense because of that deferral |

Simulated tests in `test_wal.py` / `test_transactions.py` stay: they are
fast and precise. Real crash tests add confidence that recovery still
works when the writer process never gets to call `close()`.

---

## What we deliberately did *not* do

- **No `taskkill` / external SIGKILL from the test.** The child exits
  itself at a known instruction. That keeps tests deterministic and
  avoids flaky “kill too early / too late” races.
- **No production config flag** to “enable crash points.” Env var only,
  documented as a test hook.
- **No change to recovery algorithms.** Hooks only interrupt timing;
  `committed_pages()` / `_recover()` are the same as Day 4–6.

---

## Mental model (one sentence)

**Autocommit that finished is durable across a hard exit; an open
transaction is not; a COMMIT whose WAL marker made it to disk can still
be redone even if the main file never got the pages; a truncated last
WAL record is trash and must not become data.**
