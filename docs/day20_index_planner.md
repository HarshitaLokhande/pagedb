# Day 20 — Planner Uses Secondary Indexes Explained

This document walks through Day 20 in simple words: how the planner
chooses `INDEX_LOOKUP`, how the executor runs that plan safely, and how
`EXPLAIN` shows it.

All previous tests still pass. New coverage lives in
`tests/test_index_planner.py`. Day 19 built and maintained the index
trees; this day teaches the planner and executor to *use* them. The large
with/without-index comparison is marked `@pytest.mark.slow`.

---

## What problem does this solve?

After Day 19 we could build a secondary index and look up candidate
primary keys, but `SELECT ... WHERE name = 'Alice'` still always did a
**full table scan**. `EXPLAIN` never mentioned the index.

We wanted:

```text
CREATE INDEX idx_name ON users (name);
EXPLAIN SELECT * FROM users WHERE name = 'Alice';
```

…to print something like:

```text
Plan: INDEX_LOOKUP on users using idx_name
Condition: name = 'Alice'
Estimated rows: ~10
```

…and for the **same plan object** to drive SELECT, UPDATE, and DELETE, so
EXPLAIN never lies. Hash collisions in the index must never return the
wrong row.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize() / parse()     optional AndWhere (col = v AND other = w)
   │
   ▼
Database.execute()
   │
   ├─ EXPLAIN ──► plan_statement(tables, indexes) ──► format lines
   │
   └─ SELECT / UPDATE / DELETE
         │
         ▼
      plan_statement(...)     ← same Plan as EXPLAIN
         │
         ▼
      _fetch_pairs(plan)
         │
         ├─ PK_POINT_LOOKUP / PK_RANGE_SCAN / FULL_TABLE_SCAN (as before)
         └─ INDEX_LOOKUP
               │
               ▼
            index range_scan → candidate PKs
               │
               ▼
            for each PK: table.search → re-check real column value
               │
               ▼
            apply residual AND filters
```

**Why re-check the column?** Index keys store `hash31(value)`, not the
value itself. Two different names can share a hash bucket. The index
answers “maybe these PKs”; the table row answers “really this name?”.

---

## 1. New access method — `INDEX_LOOKUP`

File: `pagedb_core/planner.py`

### When it is chosen

| Priority | WHERE shape | Access method |
|----------|-------------|----------------|
| 1 | `pk = int` (alone or in an AND) | `PK_POINT_LOOKUP` |
| 2 | equality on an indexed non-key column | `INDEX_LOOKUP` |
| 3 | anything else equality | `FULL_TABLE_SCAN` |
| — | `pk >= lo AND pk <= hi` | `PK_RANGE_SCAN` |

A primary-key condition **always wins** over a secondary index. So
`WHERE id = 1 AND name = 'Alice'` is still a point lookup on `id`, with
`name = 'Alice'` left as a residual filter.

### Estimated rows

```text
# Computed as max(1, row_count // 10) when the table is non-empty
# (a fixed fraction).  A richer estimate would be
# row_count / distinct_hash_buckets_seen; we do not store that
# statistic yet.
```

Empty tables estimate `0`. This is only an EXPLAIN hint.

### EXPLAIN text

```text
Plan: INDEX_LOOKUP on users using idx_name
Condition: name = 'Alice'
Estimated rows: ~10
```

The `using idx_name` part is how you see which index the executor will
open.

---

## 2. Residual filters — index plus other conditions

File: `pagedb_core/parser.py` (`AndWhere`)

You can write:

```text
SELECT * FROM users WHERE name = 'Alice' AND age = 30;
```

The parser builds an `AndWhere` with two equalities. The planner:

1. Picks `name` for `INDEX_LOOKUP` (because of `idx_name`)
2. Puts `age = 30` on `plan.filters`

The executor fetches candidates via the index, re-checks `name`, then
keeps only rows that also match every residual filter.

Without an index on `name`, the same query is a full scan that applies
both equalities as filters.

---

## 3. Executor — same plan, safe fetch

File: `pagedb_core/executor.py` (`_fetch_pairs`)

For `INDEX_LOOKUP`:

1. Open the index B+ tree named on the plan
2. Range-scan the hash bucket for the equality value
3. For each candidate primary key, `search` the table tree
4. Decode the row and **compare the real column value**
5. Drop hash-collision extras
6. Apply residual `plan.filters`

SELECT, UPDATE, and DELETE all call `_fetch_pairs` with that plan, so
`UPDATE ... WHERE name = 'Bob'` and `DELETE ... WHERE name = 'Alice'` use
the index the same way EXPLAIN describes.

---

## 4. Hash-collision safety

Indexes pack `hash31(column_value)` with the PK. Tests force a fake
`hash31` that always returns `0`, so Alice, Bob, and Carol share one
bucket. `index_lookup` returns all three PKs, but:

```text
SELECT * FROM users WHERE name = 'Alice'
```

still returns only Alice — because step 4 above rejects Bob and Carol.

---

## 5. Benchmark (on my machine)

`benchmarks/bench.py --index-only` inserts 20,000 rows with unique
names, runs 500 equality lookups with no index (full scan), then
`CREATE INDEX` and repeats with `INDEX_LOOKUP`.

On my machine (see `benchmarks/results.md` and `README.md`):

| Path | Result |
|------|--------|
| Full scan (no index) | ~21 lookups/sec |
| INDEX_LOOKUP | ~1,900 lookups/sec |

Selective equality on an indexed column is about **90×** faster here.

---

## 6. Tests

File: `tests/test_index_planner.py`

Covers:

- plan choice for SELECT / UPDATE / DELETE with and without an index
- PK wins over index; index + residual AND filter
- EXPLAIN text (`using idx_name`, condition, estimated rows)
- results identical with and without the index
- UPDATE and DELETE via the index
- rollback and reopen still use the index
- forced hash collision never returns wrong rows
- large with/without comparison — marked **slow** (>5 seconds)

---

## Design choices (short “why”)

| Choice | Why |
|--------|-----|
| Same `Plan` for EXPLAIN and execute | EXPLAIN cannot drift from reality |
| PK before index | Point lookup is exact and cheaper than hash + verify |
| Residual `filters` on `Plan` | Index one column, still honor AND companions |
| Re-check real column after index | Hash collisions must be invisible to SQL |
| Fixed-fraction row estimate | No distinct-value stats yet; comment documents the formula |
| Equality only | Index keys are unordered hashes, not sorted column values |

---

## Limits to remember

- Secondary indexes: **equality only**
- When a table has a secondary index, the primary key must fit in
  **31 bits** (`0 .. 2**31 - 1`)
- Ranges still need the primary key (`PK_RANGE_SCAN`)

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/parser.py` | `AndWhere` for `col = v AND ...` |
| `pagedb_core/planner.py` | `INDEX_LOOKUP`, estimates, EXPLAIN `using` |
| `pagedb_core/executor.py` | Index fetch + collision re-check + residual filters |
| `tests/test_index_planner.py` | New tests |
| `benchmarks/bench.py` | Full scan vs INDEX_LOOKUP (20k / 500) |
| `benchmarks/results.md` | Numbers labeled “on my machine” |
| `README.md` | Features, limits, benchmark table |
| `docs/day20_index_planner.md` | This explanation |
