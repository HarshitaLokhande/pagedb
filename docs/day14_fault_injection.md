# Day 14 — Fault Injection Explained

This document walks through the Day 14 work in simple words: what a
fault-injecting file wrapper is, what each simulated fault means, how the
tests check recovery, and **what is and is not proven**.

All previous tests still pass. New coverage lives in
`tests/test_fault_injection.py`. One small production fix was needed in
`pager.py` (see below).

---

## What problem does fault injection solve?

Day 7 already kills a child process with `os._exit(1)` at a few known
points. That is valuable, but it can only stop at places where we planted
hooks (`PAGEDB_CRASH_AT`).

Fault injection goes further **inside the test process**:

- It wraps the real `.db` and `.db-wal` file objects.
- The test can pretend the disk lied (dropped bytes, tore a page, truncated
  a WAL record) without needing a second process or env-var hooks.
- Each scenario still ends the same way: **reopen**, check committed rows
  are present, uncommitted rows are absent, and `check_invariants()` passes.

```text
test process
────────────
open Database  ──► FaultyFile wraps .db and .db-wal
run SQL (Alice committed, Bob not)
arm one fault / crash
abandon handles (no friendly close)
open Database again (real files, no wrapper)
        │
        ▼
   recovery + SELECT + check_invariants
```

---

## Big design choices (and why)

### 1. A test-only file wrapper (not production hooks)

`FaultyFile` and `FaultController` live only under `tests/`. They monkeypatch
`builtins.open` and `os.fsync` while a `with FaultController(...)` block is
active, then restore the originals.

**Why not more `PAGEDB_CRASH_AT` hooks?** Day 7 hooks are enough for
hard-exit timing. Day 14 needs *fake disk behavior* (drop unsynced bytes,
tear half a page). That belongs in the test double, not in `pager.py` /
`wal.py`.

### 2. Two layers: live vs durable

Every wrapped file keeps:

| Layer | Meaning |
|-------|---------|
| **live** | What `read` / `write` / `seek` see right now |
| **durable** | What would survive a crash (last successful `fsync`) |

- `write()` updates **live** only.
- `flush()` does **not** make data durable (like a real OS page cache).
- `fsync()` copies live → durable and rewrites the real OS file.
- Scenario (a) restores durable and throws away live.

**Why this model?** pagedb fsyncs the WAL at commit time, but does not
fsync the main `.db` file on every write. The wrapper makes that
difference visible and testable.

### 3. `SimulatedCrash` instead of `os._exit`

Raising an exception lets pytest keep running and assert on the files.
We carefully **abandon** handles after a crash so `FaultyFile.close()`
does not accidentally sync live → durable again.

### 4. Same checklist for every scenario

For each fault:

1. Run at least one **committed** transaction (Alice / Bob as appropriate).
2. Arrange one **uncommitted** change (open txn, torn insert, or spliced
   WAL tail).
3. Simulate the fault.
4. Reopen with a normal `Database(path)`.
5. Assert committed rows present, uncommitted ids absent,
   `check_invariants()` OK.

---

## Section-by-section walkthrough

### `FaultyFile` — the fake disk

**Purpose:** look like a normal binary file to `Pager` / `Wal`, but obey
the live/durable rules and optional knobs.

**Important methods:**

- `write` — normal path updates live; knobs may tear or stop early.
- `_sync_to_durable` — the real meaning of `fsync` for this fake disk.
- `discard_unsynced` — scenario (a): put durable bytes back on the real file.

**Why call the real `os.fsync` inside `_sync_to_durable`?** While the
controller is installed, `os.fsync` is patched. Using the real function
avoids infinite recursion.

### `FaultController` — install / arm / crash

**Purpose:** one object per test that:

1. Patches `open` so `.db` / `.db-wal` become `FaultyFile`s.
2. Patches `os.fsync` so WAL commit syncs the wrapper’s durable layer.
3. Arms one fault mode (`arm_torn_main_page`, `arm_torn_wal_record`,
   `arm_partial_main_flush`, `arm_recovery_page_limit`, or
   `crash_lose_unsynced`).

**Why a context manager?** So patches are always removed, even if a test
fails mid-way.

### Test (a) — dropped writes since last fsync

**Story:** Alice’s `COMMIT` fsync’d the WAL. Bob sits in an open `BEGIN`
(WAL pages appended with `sync=False`). `crash_lose_unsynced()` throws
away every live byte that never got an fsync.

**Expect:** Alice comes back via WAL redo; Bob is gone; trees are healthy.

**Why the main file can look empty:** the main `.db` is not fsynced on
each write. Losing “everything since last fsync” can wipe the whole main
file for that session. That is exactly why the WAL exists.

### Test (b) — torn main-page write

**Story:** During `COMMIT`, after the WAL commit marker is durable, the
first full-page write to the main file keeps only the **first half**,
forces that torn image durable, then crashes. An extra uncommitted PAGE
record is appended to the WAL afterward (stand-in for “Bob never
committed”).

**Expect:** Recovery rewrites the full page from the WAL; Alice is
present; the junk uncommitted record is ignored.

### Test (c) — partial WAL record

**Story:** Alice is committed. The next autocommit insert (Bob) appends a
PAGE record; the wrapper keeps only half of that append, syncs it, and
crashes.

**Expect:** `read_all_records()` stops at the short tail; Alice remains;
Bob never appears.

### Test (d) — WAL commit durable, only some main pages flushed

**Story:** Alice is durable. Bob’s `COMMIT` fsyncs the WAL marker, then
only **one** dirty page is allowed into the main file before a crash.
Carol’s uncommitted WAL bytes (captured from a rolled-back txn earlier)
are spliced on after the commit marker.

**Expect:** Recovery redos Bob’s whole committed txn; Carol never appears;
Alice still there.

**Why splice Carol?** You cannot have a second open transaction while
Bob’s `COMMIT` is running. Saving Carol’s WAL tail from a rolled-back
txn, then appending it after the crash, is a clear way to put
“uncommitted bytes after a commit marker” on disk.

### Test (+) — recovery is idempotent

**Story:** Build a disk state where the WAL has Bob’s commit but the main
file is still pre-commit. First `Database(path)` redos one page, then
crashes before checkpoint (WAL file still non-empty). Second open finishes
recovery. Third open sees the same rows.

**Expect:** Alice and Bob both present after the second and third opens;
invariants hold. Redoing a page that was already rewritten must be safe.

---

## Production fix exposed by these tests

**What was wrong:** `Pager.__init__` always called `_load_header()`
*before* `_recover()`. If the main file had lost every unsynced write
(scenarios a and c with the wrapper), the file could be shorter than a
header even though the WAL held a committed page-0 image. Open raised
`ValueError: too short to be a valid database` and never ran recovery.

**What we changed:** if the main file is shorter than a header, run
`_recover()` first (provisional `page_count = 1`), then `_load_header()`.
Committed page 0 in the WAL can rebuild the header; then the normal
header checks run.

This is real durability behavior the engine should have, not a test-only
hack.

---

## How this connects to earlier days

| Day | Idea | Day 14 link |
|-----|------|-------------|
| 4 | WAL redo, checksums, commit markers | (b)(c)(d) and idempotent redo |
| 6 | BEGIN defers main writes; one fsync at COMMIT | (a)(d) only make sense with that path |
| 7 | Real `os._exit` in a subprocess | Different tool: process death vs fake disk |

Day 7 asks “did the process die at the right instruction?”  
Day 14 asks “if the *bytes on disk* look like these failures, can we still
recover?”

---

## What IS proven

- Recovery reapplies **committed** page images from the WAL.
- Page records **without** a following commit marker are not applied.
- A **truncated last WAL record** does not become data.
- A **torn main-file page** can be repaired when the full image is still
  in a committed WAL record.
- Redo can finish a commit whose marker was durable even if only **some**
  main pages were written.
- Running recovery **twice** (crash mid-redo, then open again) reaches the
  same logical state.
- After these paths, B+ tree `check_invariants()` still passes for the
  test tables.

## What is NOT proven

This is **not** real power-loss testing. In particular we did **not** prove:

- Real SSD / HDD / USB behavior under sudden power cut.
- That the OS or hardware honored `fsync` (we simulate fsync in a wrapper).
- Disk sector remapping, bit rot, or torn writes at device-block size.
- Concurrent writers, multiple processes, or file locking.
- That every possible crash point in the interpreter is covered (only the
  faults the wrapper can express).
- Performance or durability under `O_DIRECT` / write-through devices.
- That a machine-wide power loss leaves buffers in the same state as
  `discard_unsynced()`.

Treat Day 14 as a **logic and file-format** stress test: given these
deliberately broken byte sequences, does pagedb’s recovery story hold?

---

## Mental model (one sentence)

**If the WAL commit marker made it to durable storage, redo can repair a
messy main file; if it did not, those page records must never become
visible data — and tests can fake the mess without pulling the plug.**
