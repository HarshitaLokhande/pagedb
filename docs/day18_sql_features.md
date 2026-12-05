# Day 18 — ORDER BY, LIMIT, and Aggregates Explained

This document walks through Day 18 in simple words: sorting and limiting
`SELECT` results, plus `COUNT(*)` / `MIN` / `MAX`, and the planner tricks
that avoid useless work.

All previous tests still pass. New coverage lives in
`tests/test_sql_features.py`. The web UI needed no changes (SELECT still
returns `columns` + `rows`). No new tests crossed the 5-second mark, so
nothing extra was marked `@pytest.mark.slow`.

---

## What problem does this solve?

Until now every `SELECT` was basically “fetch matching rows in primary-key
order and show them all.” Real SQL needs more:

```text
SELECT * FROM users ORDER BY name DESC LIMIT 5;
SELECT COUNT(*) FROM users;
SELECT MIN(id) FROM users;
SELECT MAX(score) FROM users WHERE id >= 1 AND id <= 10;
```

We also wanted the planner to stay honest:

- ORDER BY on the **primary key** → use B+ tree leaf order (reverse for
  DESC); EXPLAIN says **no sort**
- ORDER BY on any **other** column → Python sort; EXPLAIN says **SORT**
- `COUNT(*)` with no WHERE → use the catalog **row count** (no scan)
- `MIN(pk)` / `MAX(pk)` with no WHERE → **first** / **last** leaf entry

EXPLAIN and the executor still share **one** `Plan` object, same as Day 12.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     ORDER, BY, ASC, DESC, LIMIT, COUNT, MIN, MAX
   │
   ▼
parse()        Select(*, aggregate?, order_by?, limit?, where?)
   │
   ▼
Database.execute()
   │
   ├─ EXPLAIN ──► plan_statement() ──► format_plan_lines() ──► done
   │
   └─ SELECT
         │
         ▼
      plan_statement()     ← same Plan as EXPLAIN
         │
         ▼
      shortcut? ROW_COUNT / PK_FIRST / PK_LAST
         │              else _fetch_pairs(plan)
         ▼
      aggregate  or  ORDER BY  then  LIMIT
         │
         ▼
      {columns, rows}
```

---

## 1. Tokenizer — new keywords

File: `pagedb_core/tokenizer.py`

Added keywords (still case-insensitive, stored UPPERCASE):

| Keyword | Used for |
|---------|----------|
| `ORDER`, `BY`, `ASC`, `DESC` | `ORDER BY col [ASC\|DESC]` |
| `LIMIT` | `LIMIT n` |
| `COUNT`, `MIN`, `MAX` | Aggregates |

`*` stays a `STAR` token, so `COUNT(*)` is `COUNT` + `(` + `*` + `)`.

**Why keywords instead of identifiers?** So `ORDER BY id DESC` cannot be
misread as a column named `DESC`, and the parser can branch on clear
token kinds.

---

## 2. Parser — richer `Select`

File: `pagedb_core/parser.py`

### New small objects

```text
OrderBy(column, direction)     direction is always "ASC" or "DESC"
Aggregate(func, column)        COUNT → column=None; MIN/MAX → column name
```

### `Select` fields

```text
table, where          — as before
aggregate             — None means SELECT *; else one aggregate
order_by              — optional OrderBy
limit                 — optional non-negative int
```

### Clause order (fixed, like normal SQL)

```text
SELECT <* | aggregate>
FROM table
[WHERE ...]
[ORDER BY col [ASC|DESC]]     ← ASC is the default
[LIMIT n]
```

### Clear errors

| Mistake | Error idea |
|---------|------------|
| `LIMIT -1` | LIMIT must be non-negative |
| `SELECT COUNT(*), * ...` | Cannot mix aggregates with plain columns |
| `SELECT COUNT(*) ... ORDER BY id` | ORDER BY cannot be used with aggregates |
| `SELECT name FROM ...` | SELECT needs `*` or an aggregate |

**Why refuse mixing?** Real SQL with `GROUP BY` is a bigger topic. One
projection shape keeps the teaching path short: either all columns (`*`)
or one aggregate value.

**Why refuse ORDER BY on aggregates?** An aggregate returns one row; sorting
it teaches nothing and confuses the plan. `LIMIT` on an aggregate is still
allowed (e.g. `LIMIT 0` → empty result).

---

## 3. Planner — one Plan, more fields

File: `pagedb_core/planner.py`

### New access methods (aggregate shortcuts)

| Name | When | What the executor does |
|------|------|------------------------|
| `ROW_COUNT` | `COUNT(*)` and no WHERE | Return `table.row_count` |
| `PK_FIRST` | `MIN(pk)` and no WHERE | `tree.first_entry()` |
| `PK_LAST` | `MAX(pk)` and no WHERE | `tree.last_entry()` |

Everything else still uses `PK_POINT_LOOKUP` / `PK_RANGE_SCAN` /
`FULL_TABLE_SCAN`, then computes the aggregate over the fetched pairs
(needed for WHERE filters and for `MIN`/`MAX` on non-key columns).

### Extra fields on `Plan`

```text
order_by      — OrderBy or None
needs_sort    — False for PK order; True for other columns
limit         — int or None
aggregate     — Aggregate or None
```

`estimated_rows` stays a hint: aggregates/shortcuts → `1`; with `LIMIT` on
a normal SELECT → `min(old_estimate, limit)`.

### EXPLAIN lines (examples)

Primary key order — **no sort**:

```text
Plan: FULL_TABLE_SCAN on users
Condition: (none)
Order: id DESC (no sort)
Limit: 2
Estimated rows: ~2
```

Non-key order — **SORT**:

```text
Plan: FULL_TABLE_SCAN on users
Condition: (none)
Order: name ASC (SORT)
Estimated rows: ~4
```

Catalog count:

```text
Plan: ROW_COUNT on users
Condition: (none)
Aggregate: COUNT(*) (row count)
Estimated rows: ~1
```

Leaf ends:

```text
Plan: PK_FIRST on users
...
Aggregate: MIN(id) (first leaf)
```

```text
Plan: PK_LAST on users
...
Aggregate: MAX(id) (last leaf)
```

**Why put `needs_sort` on the Plan?** So EXPLAIN and execute cannot disagree.
The executor does not re-decide “is this the PK?”; it trusts the plan.

**Why validate unknown ORDER BY / aggregate columns in the planner?** Same
reason as Day 12: `EXPLAIN SELECT * FROM t ORDER BY ghost` must fail the
same way as running the query.

---

## 4. B+ tree — first and last leaf entry

File: `pagedb_core/btree.py`

```text
first_entry()  → walk leftmost child pointers → first slot of that leaf
last_entry()   → walk rightmost child pointers → last slot of that leaf
```

Both are O(height). Empty tree → `None`.

**Why not scan every leaf for `MAX(id)`?** The tree is ordered by the
primary key. The largest key is always on the right edge. Scanning would
work but would hide the point of the structure.

**Why no `prev_leaf` for DESC?** Leaves only link forward. For `ORDER BY pk
DESC` we still read ascending leaf order and **reverse** the list. That is
not a comparison SORT — EXPLAIN still says `no sort`.

---

## 5. Executor — run the plan

File: `pagedb_core/executor.py`

### SELECT steps

1. `plan = plan_statement(stmt, tables)` — same call EXPLAIN uses
2. If `ROW_COUNT` / `PK_FIRST` / `PK_LAST` → return one aggregate cell
3. Else `_fetch_pairs(plan, ...)` (unchanged Day-12 mapping)
4. If `plan.aggregate` → `COUNT` / `MIN` / `MAX` over those pairs
5. Else decode rows → ORDER BY → LIMIT

### ORDER BY behavior

| Plan flag | Action |
|-----------|--------|
| `needs_sort=False`, ASC | Keep B+ tree order |
| `needs_sort=False`, DESC | `rows.reverse()` |
| `needs_sort=True` | `rows.sort(...)` with ASC/DESC |

### Aggregate result shape

```text
columns: ["COUNT(*)"] or ["MIN(id)"] or ["MAX(name)"]
rows:    [(value,)]   or [] if MIN/MAX over an empty set
```

`COUNT(*)` on an empty table returns `(0,)`. `MIN`/`MAX` on empty return
no rows (we have no NULL type).

**Why apply LIMIT after ORDER BY?** So `ORDER BY ... LIMIT n` means “top n
in that order,” which matches what people expect.

---

## 6. Web UI

File: `pagedb_core/web.py`

No code changes. Aggregates and ordered SELECTs still come back as
`columns` + `rows`, so the results table just works. EXPLAIN still returns
`lines` that the CLI formatter turns into a message.

---

## 7. Tests (written first)

File: `tests/test_sql_features.py`

| Area | What we check |
|------|----------------|
| Tokenizer / parser | Keywords; ORDER BY / LIMIT / aggregates; error cases |
| Planner | `needs_sort`, `ROW_COUNT` / `PK_FIRST` / `PK_LAST`, EXPLAIN text |
| Executor | Correct row order, LIMIT, aggregate values, empty table |
| Integration | EXPLAIN “no sort” vs “SORT”; unknown column errors |

Existing suites still pass because plain `SELECT *` parses with
`aggregate=None`, `order_by=None`, `limit=None` — same behavior as before.

---

## Design choices summary

| Choice | Why |
|--------|-----|
| One aggregate or `*` only | Avoid GROUP BY complexity |
| Shared `Plan` for EXPLAIN + execute | Plans cannot lie |
| `needs_sort` flag | PK order vs real SORT stays explicit |
| Catalog / leaf shortcuts | Teach why indexes and metadata matter |
| Reverse list for PK DESC | No `prev_leaf` pointer needed |
| Clear SQLSyntaxError messages | Unknown columns, negative LIMIT, mixing |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/tokenizer.py` | New keywords |
| `pagedb_core/parser.py` | `OrderBy`, `Aggregate`, richer `Select` |
| `pagedb_core/planner.py` | Shortcuts, ORDER/LIMIT on `Plan`, EXPLAIN lines |
| `pagedb_core/btree.py` | `first_entry` / `last_entry` |
| `pagedb_core/executor.py` | ORDER BY, LIMIT, aggregates |
| `tests/test_sql_features.py` | **New** tests |
| `docs/day18_sql_features.md` | This explanation |
