# Day 3 — Tiny SQL Layer Explained

This document walks through the SQL layer in simple words: what each file
does, how a statement flows from text to B+ tree operations, and **why**
each design choice was made.

The pager and B+ tree from Days 1–2 are left alone for their original tests.
We only added two small helpers on `BPlusTree` so several tables can share
one database file.

---

## What problem does the SQL layer solve?

A B+ tree understands `insert(key, bytes)`, `search(key)`, and
`range_scan(start, end)`. Humans prefer SQL:

```sql
CREATE TABLE users (id INT, name TEXT);
INSERT INTO users VALUES (1, 'Alice');
SELECT * FROM users WHERE id = 1;
```

The SQL layer is a thin translator:

```text
SQL text  →  tokens  →  statement object  →  B+ tree calls  →  result dict
           tokenizer    parser              executor/database
```

We intentionally skip UPDATE, DELETE, JOIN, and ORDER BY so the learning
path stays short.

---

## Big design choices (and why)

### 1. Pipeline: tokenize → parse → execute

Real databases use the same idea. Splitting the work means:

- the tokenizer never thinks about grammar
- the parser never touches disk
- the executor never cares about quote characters or whitespace

**Why:** Each piece is small enough to test alone (`test_tokenizer.py`,
`test_parser.py`, `test_database.py`).

### 2. First column is the INT primary key

The B+ tree only indexes **integer keys**. So we require:

- column 0 is `INT`
- that value becomes the tree key
- other columns are packed into the tree **value** (max 100 bytes)

**Why:** No need for a separate index structure. Point lookups and
`id >= a AND id <= b` map directly onto `search` and `range_scan`.

### 3. One table = one B+ tree, catalog on page 1

| Page | Role |
|------|------|
| 0 | Pager header (unchanged) |
| 1 | **Catalog** — table names, column types, each table’s root page |
| 2+ | Nodes for all user tables |

Standalone Day-2 code still uses page 1 as *tree metadata* when you construct
`BPlusTree(pager)` by itself. Database files are different: page 1 is the
catalog, and each table’s root is recorded there.

**Why one tree per table?** Simple mental model. No need to encode a table
id into every key.

**Why a catalog page?** Schemas must survive `close()` / reopen. A reserved
page is easier to explain than a hidden system table.

### 4. Small additive API on `BPlusTree`

```text
BPlusTree.create_new_tree(pager)   → fresh empty root leaf
BPlusTree.attach(pager, root)      → reopen using a known root
_persist_meta = False              → do not rewrite page 1 on root split
```

Existing `BPlusTree(pager)` behavior is unchanged, so Day-2 tests still pass.

**Why:** The SQL layer needs several roots in one file. Teaching that with a
callback/catalog sync is clearer than forking the whole tree implementation.

### 5. Custom error types

| Error | Meaning |
|-------|---------|
| `SQLSyntaxError` | Bad SQL text or shape |
| `UnknownTableError` | Table name not in the catalog |
| `DuplicateTableError` | `CREATE TABLE` name already used |
| `ColumnCountError` | Wrong number of INSERT values |
| `ValueTooLongError` | Packed row larger than 100 bytes |

**Why custom classes instead of generic `ValueError`?** Callers and tests can
catch exactly the failure they care about, and messages stay beginner-friendly.

### 6. Result shape for SELECT

```python
{"columns": ["id", "name"], "rows": [(1, "Alice"), (2, "Bob")]}
```

CREATE/INSERT return a small `{"ok": True, ...}` dict.

**Why:** Easy to assert in tests and obvious when printing in a REPL.

---

## Section-by-section walkthrough

### `errors.py`

Defines the exception hierarchy under `PageDBError`.

**Why a shared base?** You can `except PageDBError` if you want “any SQL
layer failure,” or catch a specific subclass.

---

### `tokenizer.py`

`tokenize(sql)` scans characters left to right and builds `Token(kind, value)`
objects.

What it recognizes:

- **keywords** (`CREATE`, `SELECT`, `INT`, …) — compared case-insensitively,
  stored UPPERCASE
- **identifiers** — table/column names, original spelling kept
- **numbers** — including a leading minus
- **strings** — single quotes, e.g. `'Alice'`
- **symbols** — `( ) , *` and operators `=`, `>=`, `<=`

Whitespace is skipped. Anything else raises `SQLSyntaxError`.

**Why uppercase keywords but keep identifier case?** SQL keywords should not
care about `select` vs `SELECT`. Table names like `Users` should still round-trip
the way the user wrote them.

**Why not handle `"` double quotes or escapes yet?** Out of scope for Day 3;
single quotes cover the teaching examples.

---

### `parser.py`

`parse(tokens)` walks the token list with a tiny `_Cursor` helper
(`peek`, `next`, `expect`) and returns one of:

- `CreateTable(name, columns)`
- `Insert(table, values)`
- `Select(table, where)` where `where` is `None`, `EqualWhere`, or `RangeWhere`

Important checks at parse time:

- `CREATE TABLE` requires `(col TYPE, ...)` with `INT` or `TEXT`
- first column must be `INT`
- `SELECT` only allows `*` (no column lists yet)
- range form must be `col >= a AND col <= b` on the **same** column
- leftover tokens after a complete statement are an error

**Why dataclasses for statements?** They are plain data — easy to print,
compare in tests, and hand to the executor without a class hierarchy.

**Why reject `SELECT name FROM ...`?** Supporting projection is extra code
without teaching new storage ideas. `SELECT *` is enough to prove the path
works.

---

### `rowcodec.py`

Packs non-key columns into the B+ tree value:

```text
INT  →  tag 1 + 8-byte signed int
TEXT →  tag 2 + 1-byte length + UTF-8 bytes
```

If the blob exceeds `MAX_VALUE_SIZE` (100), raise `ValueTooLongError`.

**Why tags?** So we can decode without guessing. **Why a length byte on
TEXT?** Values are variable length; the length tells us where the next field
starts.

**Why not store the PK in the value too?** It is already the tree key.
Duplicating it would waste the 100-byte budget.

---

### `executor.py`

Takes a statement plus the Database’s `tables` / `trees` maps and performs
the work.

| Statement | Action |
|-----------|--------|
| `CREATE TABLE` | Calls back into `Database` to allocate a tree and write the catalog |
| `INSERT` | Type-check values, `encode_row`, `tree.insert(pk, payload)` |
| `SELECT *` | Wide `range_scan` → decode every row |
| `WHERE pk = n` | `tree.search(n)` |
| `WHERE other = v` | Full scan, filter in Python |
| `WHERE pk >= a AND pk <= b` | `tree.range_scan(a, b)` |

**Why allow non-key equality with a slow scan?** Useful for demos
(`WHERE name = 'Bob'`) without building secondary indexes.

**Why force range queries onto the primary key?** Only the PK is ordered in
the tree. A range on `name` would still need a full scan and sort; we keep
the contract honest and map straight to `range_scan`.

After every insert, `sync_root_cb` runs. If a leaf/root split created a new
root page, the catalog is rewritten so reopen still finds the tree.

---

### `database.py` — `Database(path)`

Public API:

```python
db = Database("demo.db")
db.execute("CREATE TABLE users (id INT, name TEXT)")
db.execute("INSERT INTO users VALUES (1, 'Alice')")
result = db.execute("SELECT * FROM users WHERE id = 1")
db.close()
```

On `__init__`:

1. Open/create the `Pager`
2. If the file is new → allocate page 1 and write an empty catalog
3. If the file exists → `_load_catalog()` and `BPlusTree.attach` each root

`_write_catalog` / `_load_catalog` use a simple binary layout starting with
magic `PGCAT001`, then a count, then each table’s root + name + columns.

**Why magic bytes?** So we fail clearly if someone points `Database` at a
raw Day-2 tree file (or any non-catalog page 1).

**Why rewrite the whole catalog page on each change?** Catalogs are tiny
here. Full rewrite avoids free-list / slot logic and matches the course style
(“keep it simple”).

---

### Small changes in `btree.py`

- `_persist_meta` flag (default `True` for old behavior)
- `create_new_tree` / `attach` classmethods for Database-owned trees
- `_set_root` only writes page 1 when `_persist_meta` is true

**Why not put the catalog inside the B+ tree itself?** A reserved page is
easier to inspect with a hex dump and does not compete with user keys.

---

## End-to-end example

```text
CREATE TABLE users (id INT, name TEXT)
  → tokenizer → parser → CreateTable
  → allocate empty leaf page R
  → catalog: users → root R, columns [(id,INT),(name,TEXT)]

INSERT INTO users VALUES (1, 'Alice')
  → key=1, value=encode(["TEXT"], ["Alice"])
  → tree.insert(1, value)
  → if root changed, update catalog

SELECT * FROM users WHERE id >= 1 AND id <= 10
  → tree.range_scan(1, 10)
  → decode each value, prepend key → rows
```

Close the file, open `Database(path)` again, and the catalog restores the
same schemas and roots — that is the persistence test.

---

## What we skipped (on purpose)

- UPDATE / DELETE (needs remove + possible rebalance)
- JOIN, ORDER BY, LIMIT, aggregates
- Column lists in SELECT, NULL, floats, booleans
- Transactions / WAL / crash recovery beyond write-through pages
- Secondary indexes on non-key columns

Those are natural next days once this path feels solid.

---

## File map

| File | Job |
|------|-----|
| `pagedb_core/errors.py` | Clear custom exceptions |
| `pagedb_core/tokenizer.py` | SQL text → tokens |
| `pagedb_core/parser.py` | tokens → statement objects |
| `pagedb_core/rowcodec.py` | pack/unpack non-key columns |
| `pagedb_core/executor.py` | statement → tree operations |
| `pagedb_core/database.py` | catalog + `execute(sql)` |
| `tests/test_tokenizer.py` | tokenizer unit tests |
| `tests/test_parser.py` | parser unit tests |
| `tests/test_database.py` | end-to-end SQL + persistence + errors |
