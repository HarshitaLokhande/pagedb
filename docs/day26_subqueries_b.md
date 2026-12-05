# Day 26 — EXISTS and Correlated Subqueries Explained

This document walks through Day 26 / Task 5b in simple words: `EXISTS` /
`NOT EXISTS`, correlated subqueries, how we bind outer values, when the
planner picks an index for the inner side, and how UPDATE / DELETE stay
safe.

All previous tests still pass. New coverage lives in
`tests/test_subqueries_b.py`. The larger randomized check is marked
`@pytest.mark.slow`.

---

## What problem does this solve?

Day 25a answered nested questions that do **not** depend on the outer
row. Beginner SQL also needs questions that *do*:

```text
SELECT name FROM users u
 WHERE EXISTS (
   SELECT id FROM orders o WHERE o.user_id = u.id
 );

SELECT name FROM users u
 WHERE u.score < (
   SELECT MAX(o.amt) FROM orders o WHERE o.user_id = u.id
 );
```

Each outer row may get a different inner answer. We also need
`EXISTS` / `NOT EXISTS`: “is there at least one matching inner row?”
(column values, including NULL, do not matter).

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     (+ EXISTS keyword)
   │
   ▼
parse()        ExistsWhere / CompareSubqueryWhere / InSubqueryWhere
               (outer refs stay as qualifier.col in the AST)
   │
   ▼
plan_statement()
   │
   ├─ rewrite inner WHERE: outer cols → CorrParam placeholders
   ├─ choose inner access path (PK / INDEX / scan)
   └─ mark SubqueryPlan.correlated
   │
   ▼
EXPLAIN  →  "correlated, per outer row" or "uncorrelated, cached"
   │
   ▼
execute
   │
   ├─ uncorrelated: run once, cache
   └─ correlated: for each outer row, bind CorrParam → literal, run
                  (EXISTS stops at the first inner match)
```

**Same plan object** for EXPLAIN and execute — including the inner
access method and index name.

---

## 1. Parser — EXISTS

File: `pagedb_core/parser.py` (+ `EXISTS` in the tokenizer)

| Addition | Role |
|----------|------|
| `ExistsWhere` | `EXISTS (SELECT …)` / `NOT EXISTS` via `NOT` + `ExistsWhere` |

`(SELECT …)` on the right of comparisons and `IN` was already there.
Correlated names are just normal `qualifier.col` column refs; we do not
need a special AST node for “outer column”.

---

## 2. Planner — correlation rewrite + access path

File: `pagedb_core/planner.py`

### Resolving names inside a subquery

- Unqualified name → **prefer the inner table**; unknown → clear error.
- `alias.col` / table name → inner or outer depending on scope.
- If the inner `FROM` uses an alias (`FROM t AS s`), a bare table name
  `t.col` means the **outer** `t`, not the inner alias `s`.

### `CorrParam`

An equality like `o.user_id = u.id` becomes:

```text
EqualWhere(column='user_id', value=CorrParam(corr='u', column='id'))
```

The planner treats `CorrParam` like a non-NULL equality, so it can pick:

- `PK_POINT_LOOKUP` when the inner column is the primary key
- `INDEX_LOOKUP` when the inner column has a secondary index
- otherwise `FULL_TABLE_SCAN`

Results stay the same with or without an index; only the plan changes.

### EXPLAIN

```text
Subquery 1: correlated, per outer row [exists] INDEX_LOOKUP on orders using idx_orders_uid
Subquery 2: uncorrelated, cached [scalar] PK_LAST on scores
```

---

## 3. Executor — bind per outer row

File: `pagedb_core/executor.py`

### Uncorrelated

Still materialized once before reading outer rows (`cached` /
`cached_exists` / `cached_scalar` / `cached_values`).

### Correlated

For each outer row we build an `outer_env` map (`u.id` → value, …),
replace every `CorrParam` with that literal, and run the same inner
`Plan`. Nested correlation extends the env with the current mid-level
row so a second-level `EXISTS` can see both outer scopes.

### EXISTS

True if any inner row survives the filter; we stop after the first
match. NULL column values do not flip the result — a row of all NULLs
still “exists”.

### UPDATE / DELETE snapshot

We still **collect matching keys first**, then modify. Correlated
subqueries therefore see the table as it was at the start of the
statement (same rule as Day 25a).

---

## 4. Nesting and joins

- Nesting up to two correlation levels works because each subquery
  plan carries its own `subqueries` list and the runtime env stacks
  outer + current row.
- A correlated subquery in the WHERE of a JOIN query uses the joined
  row’s qualified columns as `outer_env`.

---

## 5. Tests

File: `tests/test_subqueries_b.py`

- Parser: `EXISTS` / `NOT EXISTS`
- Uncorrelated EXISTS (empty, NULL row, UPDATE / DELETE)
- Correlated EXISTS / NOT EXISTS / IN / NOT IN / scalar
- Unqualified prefers inner; unknown names error clearly
- Same results with and without an index; EXPLAIN shows
  `INDEX_LOOKUP` vs `FULL_TABLE_SCAN` / `PK_POINT_LOOKUP`
- Two-level nesting, JOIN + correlated EXISTS, rollback, pre-update
  snapshot
- Fixed-seed randomized check vs a Python reference
  (`@pytest.mark.slow` for the larger suite)

---

## What we deliberately skipped

- JOINs inside subqueries
- Subquery on the left-hand side of a comparison
- Comparing two outer columns inside a subquery
- Deep nesting beyond what the tests cover

Day 26 builds on the uncorrelated cache from Day 25a and adds the
per-row path plus EXISTS.
