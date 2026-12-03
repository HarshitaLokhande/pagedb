# Day 9 — SQL DELETE and UPDATE Explained

This document walks through SQL `DELETE` and `UPDATE` in pagedb in simple
words: what each part does, and **why** it was designed that way.

Day 8 already taught the B+ tree how to `delete(key)` (borrow / merge /
shrink). Day 9 wires that into the SQL layer, and adds `UPDATE` on top of
the existing “insert replaces the same key” behavior.

All previous tests still pass. New coverage lives mainly in
`tests/test_update_delete.py`.

---

## What problem does this solve?

Until now SQL could only **create tables**, **insert rows**, and **select**.
You could not remove a row or change a non-key column through SQL, even though
the tree could already delete keys.

We wanted:

```text
DELETE FROM users WHERE id = 3;
DELETE FROM users WHERE id >= 2 AND id <= 4;
DELETE FROM users WHERE name = 'Bob';

UPDATE users SET name = 'Ada' WHERE id = 2;
UPDATE users SET name = 'X' WHERE id >= 2 AND id <= 4;
```

…and for those changes to respect **BEGIN / COMMIT / ROLLBACK**, autocommit,
type checks, and the 100-byte value limit.

---

## End-to-end path (same as other SQL)

```text
SQL text
   │
   ▼
tokenize()     add DELETE / UPDATE / SET keywords
   │
   ▼
parse()        build Delete(...) or Update(...)
   │
   ▼
Database.execute()
   │  BEGIN/COMMIT/ROLLBACK still handled here
   │  other statements → execute_statement()
   │
   ▼
executor       collect matching keys, then mutate
   │
   ▼
BPlusTree.delete / BPlusTree.insert (upsert)
   │
   ▼
Pager + WAL    same durability rules as INSERT
```

**Why keep this pipeline?** Beginners already know tokenize → parse → execute.
DELETE/UPDATE are new *statement kinds*, not a second engine.

---

## 1. Tokenizer — new keywords

File: `pagedb_core/tokenizer.py`

Added to `KEYWORDS`:

- `DELETE`
- `UPDATE`
- `SET`

No new operators. `FROM`, `WHERE`, `AND`, `=`, `>=`, `<=` were already there.

**Why keywords?** So `DELETE` is not treated as a table name. Case still does
not matter (`delete` → `DELETE`) because the tokenizer uppercases keywords.

---

## 2. Parser — `Delete` and `Update` objects

File: `pagedb_core/parser.py`

### Delete

```text
DELETE FROM name WHERE ...
```

Becomes:

```python
Delete(table="users", where=EqualWhere(...) | RangeWhere(...))
```

`WHERE` is **required**. A bare `DELETE FROM users` is rejected with a clear
syntax error.

**Why require WHERE?** Accidental full-table deletes are easy for beginners.
This teaching engine only supports the WHERE shapes already used by SELECT.

### Update

```text
UPDATE name SET col = value [, col = value ...] WHERE ...
```

Becomes:

```python
Update(
    table="users",
    assignments=[("name", "Ada"), ("age", 26)],
    where=...,
)
```

`WHERE` is required here too. Multiple `SET` clauses are a comma-separated
list of `column = literal`.

**Why reuse `_parse_where`?** DELETE and UPDATE should accept the *same*
filters as SELECT:

| WHERE shape | Meaning |
|-------------|---------|
| `col = value` | Equality (PK or non-key) |
| `col >= a AND col <= b` | Inclusive PK range |

No new grammar for filters means fewer surprises and less code.

---

## 3. Executor — collect first, then modify

File: `pagedb_core/executor.py`

### Shared helper: `_collect_matching_pairs`

Both DELETE and UPDATE need “which rows match?” without changing the tree yet.

```text
WHERE id = 5          → tree.search(5)
WHERE id >= a AND ... → tree.range_scan(a, b)
WHERE name = 'Bob'    → full range_scan + Python filter
```

That returns a list of `(key, value_bytes)` pairs.

**Why collect first?**

If you delete while walking leaves, the leaf links and key counts change under
the scanner. Collecting keys (and payloads) into a Python list first makes the
scan a plain read. Then we mutate from a stable list.

```text
scan / search ──► [key1, key2, key3] ──► delete/update each
     ▲                    │
     │                    ▼
  no writes yet      tree.delete / tree.insert
```

### DELETE

For each collected key:

1. `tree.delete(key)` (Day 8 rebalancing).
2. `sync_root_cb(table)` if the root page number changed after a merge/shrink.

Return:

```python
{"ok": True, "action": "delete", "table": "...", "rowcount": N}
```

Missing keys count as **0 affected**, not an error (same idea as SQL’s
“delete what matches”).

### UPDATE

Rules before touching data:

1. **Cannot SET the primary key** — raises `SQLSyntaxError` with a message that
   mentions the primary key. Keys are how the B+ tree finds rows; changing a
   key would mean delete+insert under a new identity, which we intentionally
   skip in this lesson.
2. Column must exist; INT/TEXT types must match.
3. New payload still goes through `encode_row` → `ValueTooLongError` if over
   100 bytes (or a TEXT field over 255).

For each collected `(key, old_payload)`:

1. Decode non-key columns.
2. Apply each assignment.
3. `encode_row(...)` again.
4. `tree.insert(key, new_payload)` — **upsert**: same key, new value. No new
   tree `update()` API was needed.

**Why upsert instead of a special update?** Day 2/3 insert already replaces an
existing key in place. Reusing that keeps UPDATE small and safe.

Return shape mirrors DELETE with `"action": "update"` and `"rowcount"`.

---

## 4. Database — autocommit for new mutations

File: `pagedb_core/database.py`

After a successful statement, if we are **not** inside `BEGIN ...`:

```python
isinstance(stmt, (CreateTable, Insert, Delete, Update))
→ pager.commit()   # WAL commit marker
```

Inside an explicit transaction, page writes still go to the WAL, but the
commit marker waits for `COMMIT`. `ROLLBACK` restores pager cache, page count,
catalog, and tree roots — so a rolled-back DELETE puts rows back, and a
rolled-back UPDATE restores old values.

**Why extend the same autocommit list?** DELETE/UPDATE are durable mutations,
just like INSERT. Leaving them out would mean “deleted” rows could vanish from
the WAL’s durable story after a crash.

Crash without COMMIT (close mid-transaction): recovery ignores incomplete WAL
work — same as Day 6/7. Tests cover discard of uncommitted DELETE/UPDATE.

---

## 5. CLI — print affected rows

File: `pagedb_core/cli.py`

```text
3 rows deleted
1 row deleted
2 rows updated
1 row updated
```

Singular vs plural matches SELECT’s `"1 row"` / `"N rows"` style.

**Why print a count?** Beginners can see that a WHERE matched zero, one, or
many rows without running another SELECT every time.

---

## Design choices (summary)

| Choice | Why |
|--------|-----|
| Reuse SELECT’s WHERE grammar | One mental model; less parser code |
| Require WHERE on DELETE/UPDATE | Avoid accidental whole-table wipes |
| Collect keys, then mutate | Scans stay correct while the tree changes |
| PK update forbidden | Keys identity rows; no silent delete+reinsert |
| UPDATE via `insert` upsert | Already correct in the leaf code |
| Same WAL / txn rules as INSERT | ROLLBACK and crash recovery “just work” |
| Return `rowcount` | CLI and tests can assert affected rows |

---

## What we still do not support

- `DELETE FROM t` / `UPDATE t SET ...` with **no** WHERE
- Changing the primary key with UPDATE
- `OR`, `<`, `>`, `!=`, joins, subqueries
- Per-table free-page reuse for SQL-owned trees (Day 8 free list is for
  standalone B+ trees; catalog trees may still leak freed pages)

---

## How to try it

```bash
python -m pagedb_core.cli mydb.db
```

```text
pagedb> CREATE TABLE users (id INT, name TEXT);
pagedb> INSERT INTO users VALUES (1, 'Alice');
pagedb> INSERT INTO users VALUES (2, 'Bob');
pagedb> UPDATE users SET name = 'Robert' WHERE id = 2;
1 row updated
pagedb> DELETE FROM users WHERE id = 1;
1 row deleted
pagedb> SELECT * FROM users;
id | name
---+-------
2  | Robert
1 row
```

```bash
python -m pytest
```

New tests: `tests/test_update_delete.py` (plus CLI format checks in
`tests/test_cli.py`).
