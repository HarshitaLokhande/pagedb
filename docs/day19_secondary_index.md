# Day 19 — Secondary Indexes (Storage & Maintenance) Explained

This document walks through Day 19 in simple words: how secondary indexes
are stored, built, kept in sync, and looked up — **without** teaching the
query planner to use them yet (that is part 2).

All previous tests still pass. New coverage lives in
`tests/test_secondary_index.py`. The catalog gained index entries, so the
file format version was bumped to **6**. The randomized mixed-ops test
runs over five seconds and is marked `@pytest.mark.slow`.

---

## What problem does this solve?

Until now every non-primary-key filter did a **full table scan**. Finding
all rows with `name = 'Alice'` meant walking every leaf.

We wanted a second B+ tree per indexed column so we can jump near the
right rows later. Today we only build and maintain that tree; the planner
still does not choose it for `SELECT` (Day 20).

New SQL:

```text
CREATE INDEX idx_name ON users (name);
DROP INDEX idx_name;
```

And a helper for tests / future planner work:

```text
db.index_lookup("idx_name", "Alice")  →  [1, 3, ...]
```

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     INDEX, DROP, ON
   │
   ▼
parse()        CreateIndex / DropIndex / …
   │
   ▼
Database.execute()
   │
   ├─ CREATE INDEX ──► allocate index B+ tree, fill from table rows, catalog
   ├─ DROP INDEX   ──► free index pages, remove from catalog
   ├─ INSERT / UPDATE / DELETE ──► mutate table tree + every index on that table
   │                                 (same WAL / same transaction)
   └─ index_lookup(name, value) ──► range scan on packed hash keys → PK list
```

---

## 1. Index key design — why hash + primary key?

File: `pagedb_core/indexutil.py`

A B+ tree needs **unique keys**. Many rows can share the same `name`, so
we cannot use the column value alone as the key.

Instead each index entry is:

```text
key = (hash31(column_value) << 31) | primary_key
value = empty bytes (b"")
```

- `hash31` is a **stable** 31-bit hash (SHA-256 truncated, not Python’s
  randomized `hash()`), so reopen always finds the same bucket.
- The low 31 bits are the row’s primary key, so `(Alice, pk=1)` and
  `(Alice, pk=3)` are different keys.
- That forces `0 <= pk <= 2**31 - 1` whenever the table has (or is getting)
  a secondary index. Out-of-range PKs raise a clear error.

**Why empty values?** The index only needs to answer “which PKs might
match?”. The real column value lives in the table tree; after
`index_lookup` the caller (or later the planner) checks the real row.

**Why a hash instead of the raw TEXT?** B+ tree keys are `int64`. Hashing
keeps every index key a single integer and packs neatly with the PK.

---

## 2. `index_lookup` — range scan, then verify

```text
low  = hash31(value) << 31
high = low | (2**31 - 1)
```

`index_lookup` range-scans that interval and strips the PK half of each
key. Hash collisions can pull in extra PKs, so the **caller must verify**
the real column value on the table row. Tests do exactly that when
comparing against a full scan.

---

## 3. Catalog and file format version 6

File: `pagedb_core/database.py`, `pagedb_core/pager.py`

After the table list, the catalog now stores:

```text
num_indexes     uint16
for each index:
    root_page, name, table, column
```

Each index is its own B+ tree in the **same file**, allocated from the
**shared free-page list** (Day 16).

**Why bump `FORMAT_VERSION` to 6?** Old files have no index section. Opening
a version-5 (or older) header still fails with:

```text
unsupported file format version: got N, expected 6
```

---

## 4. CREATE INDEX / DROP INDEX

### CREATE INDEX

1. Refuse unknown table, unknown column, or the **primary key** column.
2. Refuse a duplicate index name (names are global in the file).
3. Scan existing rows; refuse if any PK is outside `0..2**31-1`.
4. Allocate a new empty B+ tree; insert one packed key per row.
5. Record the index in the catalog (name, table, column, root).

Works on empty tables (empty index tree) and on tables that already have
rows (built from a full scan).

### DROP INDEX

1. Refuse a missing index name (`UnknownIndexError`).
2. Walk the index tree and push every page onto the free list.
3. Remove the catalog entry.

Table data is untouched. You can create the same name again afterward.

---

## 5. Keeping indexes in sync

File: `pagedb_core/executor.py`

| Statement | Index work |
|-----------|------------|
| **INSERT** | If replacing an existing PK, delete old index keys first; then insert new keys for every index on that table |
| **UPDATE** | Only indexes whose column appears in `SET`; delete old packed key, insert new if the value changed |
| **DELETE** | Delete packed keys for every index before removing the table row |

All of this happens **inside the same statement / transaction** as the
table change. Autocommit still writes one WAL commit marker after
`CREATE INDEX`, `DROP INDEX`, `INSERT`, `UPDATE`, or `DELETE` when you are
not inside `BEGIN … COMMIT`.

At `BEGIN` we snapshot tables **and** indexes (roots + free-list head).
`ROLLBACK` restores both, so a rolled-back insert or a rolled-back
`CREATE INDEX` leaves no ghost entries.

---

## 6. Crash recovery and reopen

Index pages go through the same pager/WAL path as table pages. After a
clean commit, reopen loads index roots from the catalog and
`index_lookup` works again.

If the process dies inside an open transaction (no commit marker),
recovery discards those WAL records — table rows **and** index updates
together — so they cannot drift apart.

---

## 7. Errors (clear messages)

| Situation | Error |
|-----------|--------|
| Unknown table on CREATE INDEX | `UnknownTableError` |
| Unknown column | `SQLSyntaxError` |
| Index on primary key column | `SQLSyntaxError` |
| Duplicate index name | `DuplicateIndexError` |
| DROP missing index | `UnknownIndexError` |
| PK outside 0..2**31-1 with an index (or while creating one) | `SQLSyntaxError` |
| Old file format | `ValueError` … `unsupported file format version` |

---

## 8. Tests

File: `tests/test_secondary_index.py`

Covers:

- create on empty and non-empty tables
- lookup after insert / update / delete
- rollback of insert, create index, and drop index
- reopen and crash-style discard of an open transaction
- drop + recreate
- error cases and format version 6
- randomized mixed ops (fixed seeds) comparing verified
  `index_lookup` against a full scan — marked **slow**

---

## Design choices (short “why”)

| Choice | Why |
|--------|-----|
| Hash + PK packed key | Unique keys + int64 B+ tree + multi-row same value |
| Stable SHA-256 hash | Survives process restart; not Python `hash()` |
| Empty index values | Lookup returns PKs; real data stays in the table |
| Shared free list | Index pages recycle like table pages |
| Catalog bump to v6 | Honest incompatibility when layout changes |
| Maintain in executor | Same path as INSERT/UPDATE/DELETE; one WAL unit |
| No planner yet | Part 1 is storage only; EXPLAIN still full-scans |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/indexutil.py` | `hash31`, `make_index_key`, `index_key_range`, PK limits |
| `pagedb_core/tokenizer.py` | `INDEX`, `DROP`, `ON` |
| `pagedb_core/parser.py` | `CreateIndex`, `DropIndex` |
| `pagedb_core/executor.py` | `IndexInfo`; maintain indexes on mutate |
| `pagedb_core/database.py` | Catalog indexes, CREATE/DROP, `index_lookup`, txn snapshot |
| `pagedb_core/btree.py` | `free_entire_tree` for DROP INDEX |
| `pagedb_core/pager.py` | `FORMAT_VERSION = 6` |
| `pagedb_core/errors.py` | `DuplicateIndexError`, `UnknownIndexError` |
| `tests/test_secondary_index.py` | New tests |
| `docs/day19_secondary_index.md` | This explanation |
