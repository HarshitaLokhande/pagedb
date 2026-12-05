# Day 24 — Joins Explained

This document walks through Day 24 in simple words: `INNER JOIN` /
`LEFT JOIN`, table aliases, qualified columns, how the planner picks a
join algorithm, WHERE pushdown, and how `EXPLAIN` describes the plan.

All previous tests still pass. New coverage lives in
`tests/test_joins.py`. The larger randomized join check is marked
`@pytest.mark.slow` (over 5 seconds).

---

## What problem does this solve?

Until now every `SELECT` read **one** table. Real beginner SQL also
needs to combine tables:

```text
SELECT u.name, o.amt
  FROM users u
  JOIN orders o ON u.id = o.user_id
 WHERE u.city = 'NY';

SELECT u.name, o.amt
  FROM users u
  LEFT JOIN orders o ON u.id = o.user_id;
```

We also wanted the planner to choose a join *method* you can see in
`EXPLAIN`, and for that same plan object to drive the executor — so
EXPLAIN never lies.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     JOIN, INNER, LEFT, DOT (.)
   │
   ▼
parse()        Select gains table_alias + joins[];
               ColCompareWhere for ON u.id = o.user_id
   │
   ▼
Database.execute()
   │
   ├─ EXPLAIN ──► planner.plan_statement() ──► format lines ──► done
   │
   └─ SELECT
         │
         ▼
      planner.plan_statement()   ← same rules as EXPLAIN
         │
         ▼
      executor
         │
         ├─ scan leftmost table (with pushdown)
         ├─ for each JoinPlan: INDEX_NESTED_LOOP /
         │     NESTED_LOOP / HASH_JOIN
         ├─ residual WHERE
         ├─ GROUP BY / aggregates / HAVING (optional)
         ├─ DISTINCT / ORDER BY / LIMIT
         └─ project columns
```

**Why one plan for both paths?** Same reason as Day 12: if EXPLAIN and
execute each invented their own story, they would drift apart.

---

## 1. Tokenizer — JOIN words and the dot

File: `pagedb_core/tokenizer.py`

| Addition | Role |
|----------|------|
| `JOIN`, `INNER`, `LEFT` | Join keywords |
| `DOT` (`.`) | Qualified names like `u.name` |

`ON` was already a keyword (for `CREATE INDEX ... ON`).

---

## 2. Parser — FROM with aliases and JOINs

File: `pagedb_core/parser.py`

### New objects

```text
ColCompareWhere(left, op, right)
  — column compared to column (JOIN ON, cross-table WHERE)

JoinClause(join_type, table, alias, on)
  — one JOIN ... ON ...

Select.table_alias   — optional name for the leftmost table
Select.joins         — list of JoinClause (at most 3)
```

### Supported shapes

```text
FROM users u
FROM users AS u
FROM a JOIN b ON a.id = b.a_id
FROM a INNER JOIN b ON ...
FROM a LEFT JOIN b ON ...
FROM a JOIN b ON ... JOIN c ON ... LEFT JOIN d ON ...
```

Qualified columns work in the SELECT list, WHERE, ON, GROUP BY,
HAVING, ORDER BY, and aggregates (`SUM(o.amt)`).

Unqualified names that exist in more than one table in scope raise
**Ambiguous column**.

---

## 3. Planner — which join algorithm?

File: `pagedb_core/planner.py`

For each join (left-deep: first join the leftmost table, then the next,
and so on), the planner looks at the `ON` condition:

| Situation | Algorithm |
|-----------|-----------|
| Equality join, and the **inner** table has a PK or secondary index on the join column | `INDEX_NESTED_LOOP` — probe that index once per outer row |
| Equality join, no usable index | `HASH_JOIN` — build a hash table on the **smaller** side (by estimated row count); for `LEFT JOIN` always build the right side so the left stays preserved |
| Non-equality `ON` (e.g. `<`) | `NESTED_LOOP` — walk every inner row for each outer row |

Tests can set `FORCE_JOIN_ALGORITHM[0]` to force one algorithm and
check that all three return the same rows.

### WHERE pushdown

Top-level `AND` pieces of WHERE that touch **only one** table are
pushed into that table’s scan when safe:

- Always safe for the left/preserved side
- Safe for an inner join’s right table
- **Not** pushed onto the nullable side of a `LEFT JOIN` (that would
  turn the left join into an inner join)

Anything left over (cross-table predicates, or filters on a LEFT JOIN
right side) stays as a residual filter after the joins.

### Estimates

- Each scan / join step gets an estimated row count
- With `GROUP BY`, EXPLAIN also shows **Estimated groups** separately
  from **Estimated rows** (the pre-group join size)

---

## 4. EXPLAIN — what you see

Example shape:

```text
Plan: INDEX_NESTED_LOOP
Join order: users u -> orders o
  users u: FULL_TABLE_SCAN Condition: city = 'NY' Estimated rows: ~2
  JOIN orders o: INDEX_NESTED_LOOP (INNER) ON u.id = o.user_id
       [INDEX_LOOKUP using idx_uid] Estimated rows: ~2
Condition: (none)
Group: hash aggregate by u.city
Estimated rows: ~2
Estimated groups: ~1
```

You can read:

1. **Join order** — which table comes first, then next
2. **Access method** per table (full scan, PK, index, …)
3. **Join algorithm** and INNER vs LEFT
4. **Estimated rows** for the join result, and **Estimated groups**
   when grouping

The executor runs this same `Plan` (with `JoinPlan` steps).

---

## 5. Executor — how rows are combined

File: `pagedb_core/executor.py`

Joined rows are maps of **qualified** names (`u.name`, `o.amt`).

| Algorithm | What it does |
|-----------|----------------|
| `INDEX_NESTED_LOOP` | For each left row, probe the inner PK or secondary index with the join key; re-check `ON` |
| `NESTED_LOOP` | For each left row, walk every right row and keep matches |
| `HASH_JOIN` | Build a hash on the build-side join key; probe with the other side |

**LEFT JOIN:** if a left row finds no match, right-hand columns are
filled with `NULL`.

Then the usual Day 23 pipeline can run on the joined rows: WHERE
(residual), `GROUP BY` / aggregates / `HAVING`, `DISTINCT`,
`ORDER BY`, `LIMIT`.

---

## 6. Tests

File: `tests/test_joins.py`

| Area | What we check |
|------|----------------|
| Parser | INNER / LEFT, aliases, `ON`, chained joins, `DOT` |
| Planner | Each algorithm, EXPLAIN order / access / estimates |
| Execute | INNER, LEFT + NULL fill, empty tables, duplicates, chains |
| Algorithms | Same results when forcing all three algorithms |
| Shaping | WHERE + GROUP BY + HAVING + ORDER BY + LIMIT on joins |
| Random | Fixed seeds vs a Python reference join |
| Slow | Larger random case (`@pytest.mark.slow`) |

---

## 7. README

Features list now includes JOINs and the three algorithms.
Limitations no longer say “no JOINs”; they say joins are limited
(no right/full/cross, no subqueries, at most 3 joins, rule-based
choice).

---

## Design choices (short “why”)

| Choice | Why |
|--------|-----|
| Same `Plan` for EXPLAIN and execute | EXPLAIN cannot drift from reality |
| Qualified names as `alias.col` strings | Small change to existing WHERE nodes |
| `ColCompareWhere` for col = col | ON is not “column = literal” |
| Pushdown only when single-table and safe | Keep LEFT JOIN semantics correct |
| Hash build on smaller side | Cheap rule instead of a real cost model |
| Force flag for tests | Prove all three algorithms agree |
| At most 3 joins | Keeps teaching scope small |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/tokenizer.py` | JOIN keywords + DOT |
| `pagedb_core/parser.py` | AST, FROM/JOIN/ON, qualified columns |
| `pagedb_core/planner.py` | Join algorithms, pushdown, EXPLAIN |
| `pagedb_core/executor.py` | Join execution + shaping on joined rows |
| `tests/test_joins.py` | New tests |
| `tests/test_parser.py` | Trailing-junk case updated for aliases |
| `README.md` | Features + limitations |
| `docs/day24_joins.md` | This explanation |
