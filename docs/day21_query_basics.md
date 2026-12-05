# Day 21 — Query Basics Explained

This document walks through Day 21 in simple words: column selection and
aliases, richer `INSERT`, full `WHERE` expressions, and how the planner
still picks a smart access path when it can.

All previous tests still pass. New coverage lives in
`tests/test_query_basics.py`. The large randomized WHERE check is marked
`@pytest.mark.slow` (over 5 seconds). The CLI now prints
`Inserted N rows` when a multi-row insert succeeds. The web UI needed no
logic changes.

---

## What problem does this solve?

Until now SQL was intentionally tiny:

- `SELECT` was only `*` or one aggregate
- `INSERT` was one row, columns always in table order
- `WHERE` was basically `col = value`, a short AND of equalities, or
  `pk >= lo AND pk <= hi`

Real beginner SQL needs more:

```text
SELECT name AS n, id FROM users WHERE score >= 10 AND name LIKE 'A%';
INSERT INTO users (name, id) VALUES ('Ada', 1), ('Bob', 2);
DELETE FROM users WHERE id IN (1, 2) OR NOT score < 5;
EXPLAIN SELECT * FROM users WHERE id BETWEEN 10 AND 20 AND name != 'x';
```

We also wanted the planner to stay honest: if a top-level `AND` still
contains `id = 7` or `name = 'Ada'` (with an index), keep
`PK_POINT_LOOKUP` / `INDEX_LOOKUP`. If the top of the tree is `OR` /
`NOT`, fall back to `FULL_TABLE_SCAN` and filter every row. EXPLAIN and
execute still share **one** `Plan` object.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     OR, NOT, LIKE, IN, BETWEEN, AS, !=, <>, <, >
   │
   ▼
parse()        Select(select_list?) / Insert(columns?, rows)
               WHERE → expression tree (legacy shapes kept)
   │
   ▼
Database.execute()
   │
   ├─ multi-row INSERT (autocommit) ──► implicit BEGIN … COMMIT
   │         on error ──► ROLLBACK (all rows or none)
   │
   ├─ EXPLAIN ──► plan_statement() ──► format_plan_lines()
   │
   └─ SELECT / UPDATE / DELETE / INSERT
         │
         ▼
      plan_statement()     ← same Plan as EXPLAIN
         │
         ▼
      access path fetch (PK / index / full scan)
         │
         ▼
      eval_where(full WHERE) on every fetched row
         │
         ▼
      project columns / aliases  (SELECT)
```

---

## 1. Tokenizer — more operators and keywords

File: `pagedb_core/tokenizer.py`

| Addition | Role |
|----------|------|
| `OR`, `NOT`, `LIKE`, `IN`, `BETWEEN`, `AS` | Keywords (case-insensitive) |
| `!=`, `<>`, `<`, `>` | Comparison operators (alongside `=`, `<=`, `>=`) |

`%` and `_` for `LIKE` live **inside string literals**, so they do not
need their own token kinds.

**Why?** The parser can branch on clear keyword / operator tokens instead
of guessing from identifiers.

---

## 2. Parser — SELECT list, INSERT rows, WHERE tree

File: `pagedb_core/parser.py`

### Column selection and aliases

```text
SELECT * FROM t
SELECT name, id AS n FROM t
SELECT id, id FROM t          -- repeats allowed
```

`Select.select_list` is `None` for `SELECT *` (and for aggregates).
Otherwise it is a list of `(column, alias_or_None)`. Unknown columns are
rejected later by the planner / executor with a clear error.

### INSERT column list and multi-row VALUES

```text
INSERT INTO t VALUES (1, 'A'), (2, 'B')
INSERT INTO t (name, id) VALUES ('A', 1), ('B', 2)
```

- `Insert.rows` holds every value tuple
- `Insert.values` stays the **first** row (older tests still read it)
- `Insert.columns` is `None` when omitted

There are no defaults or NULLs, so a column list must name **every**
table column exactly once (reorder only).

### WHERE expression tree

Precedence (tightest first):

1. parentheses / predicates (`=`, `LIKE`, `IN`, `BETWEEN`, …)
2. `NOT`
3. `AND`
4. `OR`

New node types: `CompareWhere`, `LikeWhere`, `InWhere`, `BetweenWhere`,
`NotWhere`, `BoolAnd`, `BoolOr`.

### Legacy shapes (on purpose)

After parsing, common patterns are **canonicalized** so Day 12 / Day 20
tests keep seeing the same objects:

| SQL shape | Object |
|-----------|--------|
| `col = v` | `EqualWhere` |
| `col = v AND other = w` (all `=`) | `AndWhere` |
| `col >= lo AND col <= hi` | `RangeWhere` |

Everything else stays as a general expression tree.

---

## 3. WHERE evaluation

File: `pagedb_core/executor.py` (`eval_where`, `like_match`)

Pagedb has **no NULLs**, so comparisons are normal Python
`==` / `!=` / ordered compares on `INT` and `TEXT`.

`LIKE` rules:

- `%` — any run of characters (including empty)
- `_` — exactly one character
- no escape syntax

`IN` is membership in the literal list. `BETWEEN a AND b` is inclusive
on both ends (`a <= value <= b`).

The same evaluator is used for `SELECT`, `UPDATE`, and `DELETE`.

---

## 4. Planner — keep smart paths when AND allows it

File: `pagedb_core/planner.py`

### Access-path rules

| Priority | What we look for (top-level AND only) | Access method |
|----------|----------------------------------------|---------------|
| 1 | `pk = int` | `PK_POINT_LOOKUP` |
| 2 | PK bounds from `< <= > >=` / `BETWEEN` / classic range | `PK_RANGE_SCAN` |
| 3 | `indexed_col = value` | `INDEX_LOOKUP` |
| 4 | anything else | `FULL_TABLE_SCAN` |

If the top of the WHERE is `OR` or `NOT`, we do **not** dig inside for a
point lookup — that would be unsafe (e.g. `id = 1 OR name = 'x'` must
not become “only fetch id=1”). Those queries are full scans with the
whole expression as the filter.

Exclusive PK bounds become inclusive integers:

- `id > 5` → low = 6
- `id < 10` → high = 9

### Always re-check the full WHERE

`Plan.where_filter` stores the original expression. After the access
method fetches candidates, the executor runs `eval_where` on **every**
row. That way residual ANDs, LIKE, OR inside parentheses, and index hash
collisions cannot leak wrong rows.

Legacy `plan.filters` (list of equalities) is still filled for plain
`AndWhere` plans so older EXPLAIN / planner tests stay stable.

### EXPLAIN and rough estimates

EXPLAIN still prints:

```text
Plan: …
Condition: …
Estimated rows: ~N
```

Estimates stay rough on purpose:

- point lookup → `1`
- PK range → window width `high - low + 1` (missing keys ignored)
- index lookup → `max(1, row_count // 10)` (fixed fraction; no NDV stats)
- full scan → `row_count`

They ignore selectivity of residual filters, `OR`, `LIKE`, and `IN`.

---

## 5. Executor — projection and atomic multi-row INSERT

File: `pagedb_core/executor.py`, `pagedb_core/database.py`

### SELECT projection

After ORDER BY / LIMIT on full rows, a non-`*` select list builds output
columns (using aliases when present). Repeated columns are fine.

### Multi-row INSERT atomicity

One statement with several `VALUES` tuples must insert **all rows or
none**.

Inside an explicit `BEGIN` … `COMMIT`, that is already true (one
rollback undoes everything).

In **autocommit**, `Database.execute` wraps a multi-row `INSERT` in an
implicit transaction: begin → insert every row → commit, or rollback on
any error (for example a type mismatch on the second tuple).

The CLI shows `Inserted N rows into t.` when `rowcount` is set.

---

## 6. Tests

File: `tests/test_query_basics.py`

Covers:

- tokenizer operators / keywords
- parser shapes (columns, aliases, INSERT, WHERE precedence)
- `eval_where` for precedence, INT/TEXT compares, LIKE edges, IN/BETWEEN
- planner choices and EXPLAIN text for each access shape
- integration: projection, unknown column, column-list INSERT, atomic
  multi-row rollback, shared WHERE on UPDATE/DELETE, old PK/index paths
- randomized table vs a Python reference evaluator (fixed seeds)
  - small case in the fast suite
  - larger case marked `@pytest.mark.slow`

---

## Design choices (and why)

| Choice | Why |
|--------|-----|
| Canonicalize old WHERE shapes | Existing Day 12 / 20 tests keep working without a rewrite |
| Re-check full WHERE after every fetch | One correctness rule; safe with OR/LIKE/residuals |
| Only dig into top-level AND for access paths | Avoid wrong plans under OR / NOT |
| Implicit txn for multi-row autocommit INSERT | “All or none” without forcing users to write BEGIN |
| Column list = full permutation | No NULLs/defaults yet; keeps INSERT semantics clear |
| LIKE via regex translation | Small, testable, matches `%` / `_` edge cases |

---

## Files touched

| File | Change |
|------|--------|
| `pagedb_core/tokenizer.py` | New keywords and operators |
| `pagedb_core/parser.py` | SELECT list, INSERT rows/columns, WHERE AST |
| `pagedb_core/planner.py` | AND extraction, PK ranges, `where_filter`, EXPLAIN |
| `pagedb_core/executor.py` | `eval_where`, projection, multi-row INSERT |
| `pagedb_core/database.py` | Atomic multi-row INSERT in autocommit |
| `pagedb_core/cli.py` | `Inserted N rows` wording |
| `tests/test_query_basics.py` | New tests (one marked slow) |
| `tests/test_parser.py` / `tests/test_cli.py` | Small expectation updates |
| `README.md` | Feature / example / limitation updates |
| `docs/day21_query_basics.md` | This explanation |
