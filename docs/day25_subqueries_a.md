# Day 25a — Uncorrelated Subqueries Explained

This document walks through Day 25a in simple words: scalar subqueries,
`IN` / `NOT IN (SELECT …)`, how we cache each subquery once per
statement, how `EXPLAIN` describes them, and how UPDATE / DELETE stay
safe.

All previous tests still pass. New coverage lives in
`tests/test_subqueries.py`. The larger randomized check is marked
`@pytest.mark.slow` (over 5 seconds when it grows).

---

## What problem does this solve?

Until now every filter value was a literal (or another column on the
same join). Beginner SQL also needs *nested* questions:

```text
SELECT name FROM users
 WHERE score > (SELECT MAX(score) FROM scores);

SELECT name FROM users
 WHERE id IN (SELECT user_id FROM orders);

SELECT id, (SELECT MAX(score) FROM scores) AS m FROM users;

UPDATE users SET name = 'X'
 WHERE score > (SELECT MAX(score) FROM scores);
```

These subqueries do **not** depend on the outer row (uncorrelated), so
we can answer each one once and reuse the answer for every outer row.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     (unchanged — SELECT / IN / NOT already exist)
   │
   ▼
parse()        CompareSubqueryWhere / InSubqueryWhere /
               AggCompareSubqueryWhere / SelectItem.subquery
   │
   ▼
Database.execute()
   │
   ├─ EXPLAIN ──► plan_statement() ──► format lines (incl. Subquery N)
   │
   └─ SELECT / UPDATE / DELETE
         │
         ▼
      plan_statement()          ← same Plan as EXPLAIN
         │                      (each subquery gets its own inner Plan)
         ▼
      materialize subqueries    ← run each once, cache on SubqueryPlan
         │
         ▼
      fetch outer rows / filter with cached values
         │
         ▼
      (UPDATE/DELETE: modify only the collected matches)
```

**Why one plan for both paths?** Same reason as Day 12: EXPLAIN must
describe the exact plan the executor runs, including each subquery’s
access method.

---

## 1. Parser — new WHERE / SELECT shapes

File: `pagedb_core/parser.py`

| Addition | Role |
|----------|------|
| `CompareSubqueryWhere` | `col <op> (SELECT …)` |
| `InSubqueryWhere` | `col IN (SELECT …)` / `col NOT IN (SELECT …)` |
| `AggCompareSubqueryWhere` | `HAVING agg <op> (SELECT …)` |
| `SelectItem.subquery` | scalar subquery in the SELECT list |

`(SELECT …)` is recognized by peeking: `(` then `SELECT`. Plain
`(expr)` grouping is unchanged. Literal `IN (1, 2)` still builds
`InWhere`.

**Why?** Clear AST nodes keep the planner and executor from guessing
whether a list is literals or a nested SELECT.

---

## 2. Planner — attach `SubqueryPlan`s

File: `pagedb_core/planner.py`

After planning the outer statement, `_attach_subqueries` walks WHERE,
HAVING, and the SELECT list, plans each nested `Select` with the same
`plan_statement` rules, and hangs a `SubqueryPlan` on the outer
`Plan.subqueries` list:

- `kind`: `"scalar"` or `"in"`
- `plan`: the inner access path (may itself have nested subqueries)
- runtime cache fields (`cached`, `cached_scalar`, `cached_values`)

Subqueries must return **exactly one column** (checked at plan time).

`EXPLAIN` adds lines like:

```text
Subquery 1: uncorrelated, cached [scalar] PK_LAST on scores
```

Nested subqueries are indented under their parent. The executor uses
this same `Plan` object — no second planning pass with different rules.

---

## 3. Executor — evaluate once, then filter

File: `pagedb_core/executor.py`

### Cache

Before reading outer rows, `_materialize_subqueries` runs depth-first:

1. Materialize nested subqueries first.
2. Execute the inner `Select` with its already-built `Plan`.
3. For **scalar**: 0 rows → `NULL`; 1 row → that value; more than one
   row → clear error.
4. For **IN**: collect the single-column value list (NULLs allowed).

### WHERE / HAVING / SELECT list

`eval_where` / HAVING look up `id(subquery Select)` in a map of cached
`SubqueryPlan`s. Scalar comparisons use the same 3-valued logic as
literals. SELECT-list scalars paste the same cached value onto every
outer row.

### `IN` / `NOT IN` NULL semantics

| Expression | Behavior |
|------------|----------|
| `x IN (…)` | TRUE if `x` equals a non-NULL list value; UNKNOWN if no match and a NULL is present |
| `x NOT IN (…)` | FALSE if `x` matches a non-NULL; if the list contains NULL and there is no match → UNKNOWN (so **no rows** survive); empty list → all rows |

### UPDATE / DELETE

We still **collect matching keys first**, then modify. The subquery
sees the pre-change table and is not re-run mid-statement, so a
self-referential `UPDATE … WHERE id IN (SELECT …)` cannot enlarge its
own match set.

---

## 4. Nesting

Uncorrelated nesting works up to (at least) three levels because each
inner `Plan` carries its own `subqueries` list and materialization is
recursive. Correlation (outer column inside the subquery) is out of
scope for 5a — the inner plan only knows its own tables.

---

## 5. Tests

File: `tests/test_subqueries.py`

- Parser shapes (scalar WHERE / SELECT list, `IN` / `NOT IN`)
- Scalar WHERE, SELECT list, HAVING; empty → NULL; multi-row / multi-column errors
- `IN` / `NOT IN`, empty lists, NULL-in-list semantics
- UPDATE / DELETE, three-level nesting, rollback
- `EXPLAIN` contains `uncorrelated, cached` and shares the plan object
- Fixed-seed randomized check vs a small Python reference
  (`@pytest.mark.slow` for the larger suite)

---

## What we deliberately skipped (later tasks)

- Correlated subqueries (`WHERE col = (SELECT … WHERE outer.id = …)`)
- `EXISTS` / `NOT EXISTS`
- JOINs inside subqueries
- Subquery on the left-hand side of a comparison

Day 25a is the uncorrelated foundation those can build on.
