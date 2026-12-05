# Day 16 — Database-Wide Free Pages Explained

This document walks through Day 16 in simple words: a friendly message when
the database is already locked, and a **shared free-page list** so SQL tables
reuse pages after DELETE/merge instead of leaking them forever.

All previous tests still pass. New coverage lives in
`tests/test_free_pages.py`, plus locked start-up checks in
`tests/test_cli.py` and `tests/test_web.py`. The catalog layout gained a
free-list head, so the file format version was bumped to **5**.

---

## What problem does this solve?

### Part 1 — Locked database at start-up

Day 15 added a single-writer lock. Opening the same file twice raises
`DatabaseLockedError`. That is correct for the engine, but the CLI and web
entry points used to let the exception bubble up as a full Python
traceback.

We wanted:

```text
Error: database is locked: 'mydb.db' is already open ...
```

…one line, non-zero exit, no traceback.

### Part 2 — SQL tables leaked freed pages

Standalone B+ trees (page 1 = metadata) already had a free list. Tables
created through `Database` use page 1 as the **catalog**, so those trees
had nowhere to store a free-list head. After DELETE/merge they simply
dropped page numbers on the floor. Insert-delete-insert loops made the
file keep growing.

We wanted **one free list for the whole database**, head stored in the
catalog, shared by every table’s tree.

---

## Big picture

```text
Catalog page (page 1)
  magic | free_list_head | table entries ...

Free list (linked through freed pages)
  head ──► page A ──► page B ──► 0

Table "users" tree          Table "orders" tree
  delete/merge frees ──┐
                       ├──► same FreePageList
  insert/split pops  ◄─┘
```

A page freed by `users` can be reused when `orders` splits. The file does
not need to grow if enough free pages exist.

---

## Part 1 — CLI and web catch `DatabaseLockedError`

### What we changed

In `cli.py` and `web.py`, `main()` wraps `Database(path)`:

1. Try to open.
2. On `DatabaseLockedError`, print `Error: {exc}` to stderr.
3. Return exit code `1`.
4. Never start the REPL / Flask server.

### Why catch only at start-up?

SQL errors inside the shell/API were already turned into messages. The
gap was **opening** the file — that happens before the REPL or routes
exist. Catching here keeps the user-facing tools tidy without changing
the library API (`Database(...)` still raises).

### Tests

- Hold a `Database` open on a temp path.
- Call `main([path])` / `web_main([path])`.
- Expect non-zero exit, the word “locked”, the word “Error”, and **no**
  “Traceback”.

---

## Part 2 — Shared free list

### 1. `FreePageList` (`btree.py`)

A tiny helper both standalone trees and `Database` use:

| Method | Meaning |
|--------|---------|
| `allocate()` | Pop the head page (or return `None` if empty) |
| `free(n)` | Push page `n` onto the front of the list |

Each free page stores the **next** free page number in its first four
bytes (`0` means end of list). The **head** itself lives elsewhere:

- Standalone tree → metadata page (page 1), same as Day 8.
- SQL `Database` → catalog page (also page 1, but catalog layout).

**Why a linked list of pages?** Truncating holes out of the middle of a
file is awkward. Reusing pages keeps the pager’s simple
`page_count`-only growth model.

### 2. B+ tree allocate / free

`_allocate_node()` always asks `self._free_list` first, then
`pager.allocate_page()`.

`_free_page()` always pushes onto `self._free_list`.

- Standalone trees still rewrite META_PAGE when the head changes.
- Database-owned trees share `Database.free_list`; the catalog rewrite
  in `_write_catalog` / `_sync_root` persists the head.

`create_new_tree` / `attach` take an optional `free_list=` so every SQL
table points at the same object (including allocating a new table’s
root from the free list).

### 3. Catalog layout (format version 5)

```text
magic           8 bytes   PGCAT001
free_list_head  uint32    ← new
num_tables      uint16
for each table:
    root_page, row_count, name, columns ...
```

**Why bump `FORMAT_VERSION` to 5?** The catalog byte layout changed. Old
files would be mis-read if we pretended they were compatible. Opening an
old header still fails with:

```text
unsupported file format version: got N, expected 5
```

### 4. Transactions and the free list

At `BEGIN` we snapshot:

- table list / roots / row counts (as before)
- `free_list.head`

On `ROLLBACK`:

1. Pager restores page images and `page_count` (so free-page link bytes
   and the catalog page go back).
2. We restore `free_list.head` from the snapshot and re-attach trees with
   the shared list.

On `COMMIT`, the catalog (with the new head) is already among the dirty
pages flushed with the rest of the transaction.

Autocommit statements call `_sync_root` → `_write_catalog` before the WAL
commit marker, so the head stays honest after every mutating statement.

### 5. WAL recovery and reopen

Free-list link updates and catalog writes go through the pager (WAL first).
After a clean commit, reopen runs `_load_catalog`, reads `free_list_head`,
and attaches every table with that shared list. Inserts after a reopen can
reuse pages freed before close.

---

## What the tests prove

| Test | Idea it locks in |
|------|------------------|
| Insert 2,000 → delete all → insert 2,000 | File size / page count do not grow |
| Same cycle inside `BEGIN`…`COMMIT` | Free list works under explicit transactions |
| `ROLLBACK` after deletes that freed pages | Rows and free-list head restored |
| Close / reopen after deletes | Head survives on the catalog page; reuse still works |
| Two tables | Pages freed by table A reused by table B |
| `check_invariants` on every table | Trees stay structurally honest after reuse |
| CLI / web locked start-up | Friendly one-line error, non-zero exit, no traceback |

---

## What this does *not* do

- **Shrink the file** — free pages stay allocated in the file; they are
  only reused. `page_count` does not go down.
- **Compatibility with format ≤ 4 files** — rejected on purpose.
- **Per-table free lists** — one shared list is enough and simpler for
  cross-table reuse.

---

## How to run

```text
python -m pytest tests/test_free_pages.py -q
python -m pytest tests/test_cli.py::TestCliMainLocked tests/test_web.py::TestWebMainLocked -q
python -m pytest -m "not slow"
```

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/cli.py` | Catch `DatabaseLockedError` on open |
| `pagedb_core/web.py` | Same for the web entry point |
| `pagedb_core/btree.py` | `FreePageList`; SQL trees share it |
| `pagedb_core/database.py` | Catalog head; txn snapshot; wire trees |
| `pagedb_core/pager.py` | `FORMAT_VERSION = 5` |
| `README.md` | Limitations: remove leak note; version 5 |
| `tests/test_free_pages.py` | Reuse / txn / rollback / reopen / two tables |
| `tests/test_cli.py` | Locked CLI start-up |
| `tests/test_web.py` | Locked web start-up |
| `docs/day16_free_pages.md` | This explanation |
