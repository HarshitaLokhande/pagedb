# Day 22 — Schema and Types Explained

This document walks through Day 22 in simple words: NULL, column
constraints, REAL / BOOLEAN, DROP TABLE, ALTER TABLE ADD COLUMN, and the
file-format bump that makes those durable.

All previous tests still pass. New coverage lives in
`tests/test_schema_types.py`. The larger randomized NULL-vs-reference
check is marked `@pytest.mark.slow` (over 5 seconds). The CLI prints
`NULL` / `TRUE` / `FALSE` and messages for `DROP TABLE` /
`ALTER TABLE`. The on-disk format version is now **7**.

---

## What problem does this solve?

Until now every column was INT or TEXT, every value was present, and
schema changes meant “create a new table.” Real beginner SQL needs:

```text
CREATE TABLE users (
  id INT,
  name TEXT NOT NULL,
  email TEXT UNIQUE,
  score REAL DEFAULT 0.0,
  active BOOLEAN DEFAULT TRUE
);
INSERT INTO users (id, name) VALUES (1, 'Ada');
SELECT * FROM users WHERE email IS NULL;
ALTER TABLE users ADD COLUMN nickname TEXT;
DROP TABLE users;
```

We also wanted:

- comparisons with NULL to behave like SQL (unknown → row not selected)
- UNIQUE enforced inside the same transaction as INSERT / UPDATE
- DROP / ALTER to survive COMMIT, ROLLBACK, reopen, and crash recovery
- old rows to keep working after ADD COLUMN without rewriting every page

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     NULL, TRUE/FALSE, REAL, BOOLEAN, IS, UNIQUE,
               DEFAULT, ALTER, ADD, COLUMN, FLOAT literals
   │
   ▼
parse()        ColumnDef constraints; DROP TABLE; ALTER ADD;
               IS NULL / IS NOT NULL; COUNT(col)
   │
   ▼
Database.execute()
   │
   ├─ CREATE TABLE ──► tree + UNIQUE indexes (uq_table_col) + catalog
   ├─ DROP TABLE    ──► free table + index pages → shared free list
   ├─ ALTER ADD     ──► bump schema_version; no row rewrite
   ├─ INSERT/UPDATE ──► NOT NULL / UNIQUE / type checks
   └─ SELECT        ──► decode (pad DEFAULT/NULL) → WHERE → ORDER/agg
```

---

## 1. NULL support

### Literals and predicates

- `NULL` is a keyword literal (also `TRUE` / `FALSE` for BOOLEAN).
- `col IS NULL` / `col IS NOT NULL` are real predicates
  (`IsNullWhere` / `IsNotNullWhere`).
- `col = NULL` is **not** the same as `IS NULL`. A comparison that
  touches NULL is **unknown**. WHERE only keeps rows where the
  expression is **true**, so unknown rows are filtered out.

### ORDER BY and aggregates

| Feature | Rule |
|---------|------|
| `ORDER BY col ASC` | NULLs sort **first** (DESC flips that → NULLs last) |
| `COUNT(*)` | Counts every matching row |
| `COUNT(col)` | Ignores NULL |
| `MIN` / `MAX` | Ignore NULL; if every value is NULL → one row with NULL; empty table → no row |

**Why unknown instead of false?** So `NOT (score = NULL)` stays unknown
too, matching three-valued SQL logic beginners meet in textbooks.

---

## 2. Column constraints

File: `pagedb_core/parser.py`, `executor.py`, `database.py`

```text
CREATE TABLE t (
  id INT,                          -- PK: implicitly NOT NULL + unique
  name TEXT NOT NULL,
  email TEXT UNIQUE,
  score INT DEFAULT 0
);
```

| Constraint | Behavior |
|------------|----------|
| **NOT NULL** | INSERT / UPDATE reject NULL (`NotNullError`) |
| **DEFAULT** | Omitted INSERT columns take the default (or NULL if nullable and no default) |
| **UNIQUE** | Auto-creates secondary index `uq_<table>_<column>`; checked on INSERT / UPDATE in the same statement / transaction (`UniqueViolationError`) |

UNIQUE allows **multiple NULLs** (NULLs are not stored in the unique
index). You cannot `DROP INDEX` a unique-constraint index — drop the
table instead.

**Why a secondary index for UNIQUE?** We already had hash+PK indexes.
Reusing them keeps one code path for lookups and constraint checks.

---

## 3. REAL and BOOLEAN

| Type | Literals | Stored as |
|------|----------|-----------|
| **REAL** | `1.5`, `-2.25` (FLOAT tokens) | tag + IEEE double |
| **BOOLEAN** | `TRUE` / `FALSE` | tag + 0/1 byte |

Type checks reject wrong Python types (and treat `bool` as not an INT).
Comparisons promote INT ↔ REAL (`score = 10` works when `score` is
REAL). Value blobs still must fit in `MAX_VALUE_SIZE` (1,000 bytes).

Each value blob now starts with a **stored column count** byte so ALTER
can leave old rows alone.

---

## 4. DROP TABLE

```text
DROP TABLE name;
```

1. Free every secondary index on that table (including UNIQUE ones).
2. Free the table’s B+ tree pages onto the **shared** free list.
3. Remove catalog entries.

Works with:

- **ROLLBACK** — catalog + free-list head snapshot restores the table
- **reopen** — committed DROP stays gone; pages reusable
- **crash recovery** — same WAL rules as other DDL (`after_drop_table` /
  `mid_drop_table` crash worker scenarios)

---

## 5. ALTER TABLE ADD COLUMN

```text
ALTER TABLE users ADD COLUMN nickname TEXT DEFAULT 'x';
ALTER TABLE users ADD COLUMN note TEXT;   -- existing rows read as NULL
```

- Catalog gains the new column and bumps **`schema_version`**.
- Existing row payloads are **not** rewritten.
- On read, `decode_row` returns only the stored prefix; the executor
  pads missing columns with DEFAULT (or NULL).
- New INSERTs encode the full width (including the new column).

NOT NULL without DEFAULT is refused when the table already has rows.
UNIQUE with a non-NULL DEFAULT is refused when more than one row would
collide on that constant.

---

## 6. File format version 7

`FORMAT_VERSION = 7` in `pagedb_core/pager.py`.

Catalog changes per table:

- `schema_version`
- column type tags for REAL / BOOLEAN
- flags: NOT NULL / UNIQUE / HAS_DEFAULT (+ encoded default)
- index flag: unique-constraint index

Row value layout:

```text
stored_count  uint8
values…       NULL / INT / TEXT / REAL / BOOLEAN tags
```

Opening an older header still fails clearly:

```text
unsupported file format version: got N, expected 7
```

**Why bump instead of reading old files?** The catalog and value
encoding both changed. A hard break keeps the educational story small.

---

## 7. Tests and docs

| Area | Covered in `tests/test_schema_types.py` |
|------|----------------------------------------|
| NULL / IS NULL / ORDER BY / COUNT / MIN / MAX | yes |
| NOT NULL / DEFAULT / UNIQUE | yes |
| REAL / BOOLEAN / promotion / size limit | yes |
| DROP TABLE + rollback + reopen | yes |
| ALTER ADD + rollback + reopen | yes |
| Format version reject | yes |
| Crash around DROP TABLE | yes (crash_worker) |
| Randomized vs Python reference (NULLs) | fixed seeds; large case `@pytest.mark.slow` |

README features / limitations were updated for types, constraints,
DROP / ALTER, and format version 7.

---

## Design choices (short “why”)

| Choice | Why |
|--------|-----|
| Three-valued WHERE | Matches SQL; `= NULL` must not pretend to be `IS NULL` |
| Auto `uq_table_col` indexes | UNIQUE reuse of Day 19 index machinery |
| Store column count in each row | ALTER ADD without rewriting history |
| schema_version in catalog | Clear “how many times did schema grow?” metadata |
| Free pages on DROP TABLE | Same shared free list as DELETE / DROP INDEX |
| Format version 7 | Honest incompatibility when catalog + row layout change |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/tokenizer.py` | NULL, types, CONSTRAINT keywords, FLOAT |
| `pagedb_core/parser.py` | ColumnDef, DROP/ALTER, IS NULL, COUNT(col) |
| `pagedb_core/rowcodec.py` | NULL / REAL / BOOLEAN + stored_count |
| `pagedb_core/executor.py` | Constraints, NULL WHERE, aggregates, ALTER padding |
| `pagedb_core/database.py` | Catalog v7, DROP TABLE, ALTER, unique indexes |
| `pagedb_core/planner.py` | COUNT(col); skip NULL for PK/index lookup |
| `pagedb_core/indexutil.py` | Hash REAL / BOOLEAN; no NULL keys |
| `pagedb_core/pager.py` | `FORMAT_VERSION = 7` |
| `pagedb_core/errors.py` | `NotNullError`, `UniqueViolationError` |
| `pagedb_core/cli.py` | NULL/TRUE/FALSE display; DROP/ALTER messages |
| `tests/test_schema_types.py` | Day 22 coverage |
| `tests/crash_worker.py` | DROP TABLE crash points |
| `README.md` | Features + limitations |
