# Day 23 — Result Shaping Explained

This document walks through Day 23 in simple words: `DISTINCT`,
`SUM` / `AVG`, `GROUP BY`, `HAVING`, and how `ORDER BY` / `LIMIT` /
`EXPLAIN` work on shaped results.

All previous tests still pass. New coverage lives in
`tests/test_result_shaping.py`. The larger randomized group/distinct
check is marked `@pytest.mark.slow` (over 5 seconds).

---

## What problem does this solve?

Until now a SELECT could project columns, sort, limit, or return **one**
aggregate (`COUNT` / `MIN` / `MAX`). Real beginner SQL also needs:

```text
SELECT DISTINCT city FROM sales;
SELECT COUNT(DISTINCT city) FROM sales;
SELECT SUM(score), AVG(amt) FROM sales;
SELECT city, COUNT(*) AS n, SUM(score)
  FROM sales
  GROUP BY city
  HAVING COUNT(*) > 1
  ORDER BY n DESC
  LIMIT 2;
```

We also wanted `EXPLAIN` to show the new steps (`Group: hash aggregate`,
`SORT` / `no sort`, `Having`, `Distinct`) using the **same** plan object
the executor runs — so EXPLAIN never lies.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()     DISTINCT, SUM, AVG, GROUP, HAVING
   │
   ▼
parse()        Select gains distinct / group_by / having /
               select_items; Aggregate gains distinct + SUM/AVG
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
         ├─ access path (_fetch_pairs / shortcuts)
         │
         ├─ hash GROUP BY + aggregates + HAVING
         │     or single aggregate
         │     or plain rows
         │
         ├─ DISTINCT (on projected rows)
         ├─ ORDER BY (column / alias / aggregate)
         └─ LIMIT
```

**Why one plan for both paths?** Same reason as Day 12: if EXPLAIN and
execute each invented their own story, they would drift apart.

---

## 1. Tokenizer — a few new keywords

File: `pagedb_core/tokenizer.py`

Added: `DISTINCT`, `SUM`, `AVG`, `GROUP`, `HAVING`.

`BY` was already there for `ORDER BY`; `GROUP BY` reuses it.

---

## 2. Parser — richer SELECT

File: `pagedb_core/parser.py`

### New / extended objects

```text
Aggregate(func, column, distinct=False)
  COUNT / MIN / MAX / SUM / AVG
  COUNT(DISTINCT col) sets distinct=True

SelectItem(column | aggregate, alias)
  one piece of a mixed SELECT list

AggCompareWhere(aggregate, op, value)
  HAVING COUNT(*) > 1

OrderBy(column, direction, aggregate=None)
  ORDER BY n  or  ORDER BY SUM(score)
```

### `Select` fields (new ones)

```text
distinct       — SELECT DISTINCT ...
select_items   — mixed columns + aggregates (GROUP BY / multi-agg)
group_by       — list of column names, or None
having         — HAVING tree (after GROUP BY), or None
```

Legacy shapes still work:

- `SELECT *` / column list → `select_list`
- single `SELECT COUNT(*)` → `aggregate` (no GROUP BY)

### Clause order

```text
SELECT [DISTINCT] <* | items>
FROM table
[WHERE ...]
[GROUP BY col, ...]
[HAVING ...]
[ORDER BY col|alias|agg [ASC|DESC]]
[LIMIT n]
```

### Clear errors

| Mistake | Idea of the message |
|---------|---------------------|
| `SELECT city, COUNT(*)` without `GROUP BY` | need GROUP BY to mix |
| `SELECT a, b, COUNT(*) … GROUP BY a` | `b` must appear in GROUP BY |
| `HAVING` without `GROUP BY` | HAVING requires GROUP BY |
| global `COUNT(*)` + `ORDER BY` | ORDER BY not used with (one-row) aggregates |
| `SUM(text_col)` | SUM/AVG need INT or REAL |

**Why keep the one-row aggregate + ORDER BY ban?** A lone aggregate is
already one row; sorting it teaches nothing. Once there is `GROUP BY`,
ORDER BY becomes useful again (aliases and aggregate expressions too).

---

## 3. Planner — GROUP / SORT / Distinct on the same Plan

File: `pagedb_core/planner.py`

### Extra fields on `Plan`

```text
distinct, group_by, having, select_items
```

plus the older `order_by`, `needs_sort`, `limit`, `aggregate`.

### Rules (still rule-based, not a cost model)

1. Validate projection columns, GROUP BY keys, SUM/AVG types.
2. Every plain selected column must appear in `GROUP BY`.
3. `needs_sort` is **false** when ORDER BY is the primary key (leaf
   order / first-seen group order for `GROUP BY pk`). Otherwise **true**
   (including ORDER BY aliases of aggregates).
4. Single `COUNT(*)` / `MIN(pk)` / `MAX(pk)` with no WHERE still use
   `ROW_COUNT` / `PK_FIRST` / `PK_LAST`. `COUNT(DISTINCT …)`, `SUM`,
   `AVG`, and anything with `GROUP BY` use a normal access path then
   shape the rows.

### EXPLAIN examples

Grouped, non-key order — **SORT**:

```text
Plan: FULL_TABLE_SCAN on sales
Condition: (none)
Group: hash aggregate by city
Order: city ASC (SORT)
Estimated rows: ~6
```

Grouped by PK — **no sort**:

```text
Plan: FULL_TABLE_SCAN on sales
Condition: (none)
Group: hash aggregate by id
Order: id ASC (no sort)
Limit: 3
Estimated rows: ~3
```

Distinct:

```text
Plan: FULL_TABLE_SCAN on sales
Condition: (none)
Distinct: yes
Estimated rows: ~20
```

---

## 4. Executor — shape after fetch

File: `pagedb_core/executor.py`

### Pipeline

1. **Fetch** rows with the plan’s access method (same as before).
2. **Hash aggregate** when there is `GROUP BY` or a mixed / multi-agg
   list:
   - bucket by group-key tuple (NULL keys are allowed and stay distinct)
   - feed `COUNT` / `SUM` / `AVG` / `MIN` / `MAX` per bucket
   - build output columns (names or aliases)
   - apply `HAVING` (aggregates or grouped columns / aliases)
3. Or **one aggregate** over all fetched pairs (legacy path, plus SUM/AVG
   and `COUNT(DISTINCT)`).
4. Or **plain** decode → optional ORDER BY on a table column → project.
5. **DISTINCT** on the projected tuples (keep first occurrence order).
6. **ORDER BY** alias (when it is not a base column) / group ORDER BY.
7. **LIMIT**.

### Aggregate NULL rules (simple SQL)

| Aggregate | Empty input | All NULL values | Otherwise |
|-----------|-------------|-----------------|-----------|
| `COUNT(*)` | `0` | (n/a) | row count |
| `COUNT(col)` / `COUNT(DISTINCT col)` | `0` | `0` | non-NULL (distinct) count |
| `MIN` / `MAX` | **no rows** (legacy) | one row `NULL` | min/max |
| `SUM` / `AVG` | one row `NULL` | one row `NULL` | ignore NULL; AVG divides by non-NULL count |

`SUM` / `AVG` only accept **INT** and **REAL** columns.

### Why hash aggregate?

Teaching goal: show a clear “group then aggregate” step. We keep
first-seen key order from the leaf scan, so `GROUP BY id ORDER BY id`
can honestly say **no sort**. Other orderings show **SORT**.

---

## 5. Tests

File: `tests/test_result_shaping.py`

| Area | What we check |
|------|----------------|
| Parser | DISTINCT, COUNT(DISTINCT), SUM/AVG, GROUP BY, HAVING, ORDER BY agg |
| Planner | EXPLAIN Group / SORT / no sort / Distinct / Having; GROUP BY errors |
| Execute | DISTINCT, aggregates + NULL/empty, NULL group keys, HAVING, LIMIT |
| Random | Fixed seeds vs a Python reference (`collections` / `itertools`) |
| Slow | Larger random group/distinct case (`@pytest.mark.slow`) |

---

## 6. README

Features list now includes DISTINCT, GROUP BY / HAVING, SUM/AVG, and
COUNT(DISTINCT). Limitations no longer claim “no GROUP BY / SUM/AVG”;
they still say no JOINs, no nested queries, no window functions, and no
multi-column ORDER BY.

---

## Design choices (short “why”)

| Choice | Why |
|--------|-----|
| Same `Plan` for EXPLAIN and execute | EXPLAIN cannot drift from reality |
| Hash aggregate + first-seen order | Simple to teach; enables honest “no sort” on PK groups |
| Refuse mix without GROUP BY | Clear error; matches SQL’s grouping rule |
| SUM/AVG empty → NULL row | Matches common SQL; different from empty MIN/MAX → no rows |
| HAVING as a small expression tree | Reuse WHERE logic for columns; `AggCompareWhere` for aggregates |
| Tests before implementation | Day habit: do not break the existing suite |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/tokenizer.py` | New keywords |
| `pagedb_core/parser.py` | AST + SELECT / HAVING / ORDER BY parsing |
| `pagedb_core/planner.py` | Validation, Plan fields, EXPLAIN lines |
| `pagedb_core/executor.py` | DISTINCT, SUM/AVG, hash GROUP BY, HAVING |
| `tests/test_result_shaping.py` | New tests |
| `README.md` | Features + limitations |
| `docs/day23_result_shaping.md` | This explanation |
