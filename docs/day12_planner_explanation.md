# Day 12 — Query Planner and EXPLAIN Explained

This document walks through the small query planner and `EXPLAIN` command
in simple words: what each part does, and **why** it was designed that way.

All previous tests still pass. New coverage lives mainly in
`tests/test_planner.py`. The on-disk catalog gained a per-table row count,
so the file format version was bumped to **4**.

---

## What problem does this solve?

Until now the executor *hard-coded* how to find rows:

- primary key `=` → `tree.search`
- primary key range → `tree.range_scan`
- anything else → full scan + Python filter

That worked, but beginners could not *see* the choice, and there was no
shared object that both “run the query” and “describe the query” used.

We wanted:

```text
EXPLAIN SELECT * FROM users WHERE id = 5;
EXPLAIN SELECT * FROM users WHERE id >= 100 AND id <= 200;
EXPLAIN SELECT * FROM users WHERE name = 'Bob';
EXPLAIN UPDATE users SET name = 'X' WHERE id = 1;
EXPLAIN DELETE FROM users WHERE name = 'Eve';
```

…to print something like:

```text
Plan: PK_RANGE_SCAN on users
Condition: id >= 100 AND id <= 200
Estimated rows: ~101
```

…and for the **same plan object** to drive the executor, so EXPLAIN never
lies about what really runs.

---

## End-to-end path

```text
SQL text
   │
   ▼
tokenize()          add EXPLAIN keyword
   │
   ▼
parse()             Explain(inner Select|Update|Delete)
   │                or a normal Select / Update / Delete
   ▼
Database.execute()
   │
   ├─ EXPLAIN ──► planner.plan_statement() ──► format lines ──► done
   │                 (no tree reads, no writes)
   │
   └─ SELECT / UPDATE / DELETE
         │
         ▼
      planner.plan_statement()   ← same rules as EXPLAIN
         │
         ▼
      executor._fetch_pairs(plan)
         │
         ▼
      BPlusTree.search / range_scan (+ optional filter)
```

**Why one planner for both paths?** If EXPLAIN and execute each duplicated
the if/else, they would drift apart. One `Plan` object is the contract.

---

## 1. Planner module — rules, not a cost model

File: `pagedb_core/planner.py`

### Access methods

| Name | When | B+ tree call |
|------|------|--------------|
| `PK_POINT_LOOKUP` | `WHERE pk = int` | `search(key)` |
| `PK_RANGE_SCAN` | `WHERE pk >= lo AND pk <= hi` | `range_scan(lo, hi)` |
| `FULL_TABLE_SCAN` | no WHERE, or non-key `=` | wide `range_scan` (+ filter) |

### The `Plan` object

```text
access_method   — one of the three names above
table           — table name
condition       — EqualWhere / RangeWhere / None
estimated_rows  — hint for EXPLAIN
```

### How estimates are chosen

| Plan | Estimate | Why |
|------|----------|-----|
| Point lookup | `1` | At most one row per primary key |
| PK range | `high - low + 1` | Width of the inclusive key window (simple; may overshoot if keys are missing) |
| Full scan | `table.row_count` | Real table size from the catalog |

**Why not a cost model?** This is an educational engine. Three clear rules
teach “indexes matter” without introducing statistics, histograms, or
optimizer search. Range width is intentionally naive so the number is
easy to check by hand (`100..200` → `~101`).

**Why keep validation in the planner?** Unknown columns and non-key ranges
used to raise inside the executor. Raising while building the plan means
`EXPLAIN` of a bad query fails the same way as running it.

---

## 2. EXPLAIN in the parser

Files: `pagedb_core/tokenizer.py`, `pagedb_core/parser.py`

- Tokenizer: add keyword `EXPLAIN`
- Parser: `EXPLAIN` + `SELECT` / `UPDATE` / `DELETE` → `Explain(statement=...)`

```text
EXPLAIN SELECT * FROM users WHERE id = 5
        └── becomes ──► Explain(Select(...))
```

**Why wrap instead of a free-form string?** Reusing the existing parsers
guarantees EXPLAIN only accepts statements we can actually plan. Inserts
and DDL are rejected on purpose — there is no interesting access path to
show for them yet.

**Why not execute under EXPLAIN?** The requirement is teaching: show the
plan without side effects. The executor’s `_exec_explain` only calls the
planner and formats lines.

---

## 3. Executor uses the plan

File: `pagedb_core/executor.py`

Before Day 12, SELECT / DELETE / UPDATE each had their own copy of
“if PK equality … elif PK range … else full scan”.

Now:

1. `plan = plan_statement(stmt, tables)`
2. `pairs = _fetch_pairs(plan, info, tree)`
3. Decode / delete / update those pairs

`_fetch_pairs` is the **only** place that maps access-method names onto
tree calls:

- `PK_POINT_LOOKUP` → `tree.search`
- `PK_RANGE_SCAN` → `tree.range_scan(low, high)`
- `FULL_TABLE_SCAN` → full leaf walk; if `condition` is a non-key
  equality, filter in Python

**Why centralize `_fetch_pairs`?** SELECT needs decoded rows; DELETE needs
keys; UPDATE needs key + old payload. All three start from the same pair
list produced by the plan, so results stay identical to the old code
paths while EXPLAIN stays honest.

---

## 4. Row counts in the catalog

Files: `pagedb_core/database.py`, `pagedb_core/executor.py`,
`pagedb_core/pager.py`

Full-scan estimates need the **real** table size. Counting leaves on every
EXPLAIN would work but be slow and hide the idea of catalog metadata.

### What we store

Each catalog table entry now includes:

```text
root_page   uint32
row_count   uint32   ← new (format version 4)
name + columns ...
```

`TableInfo.row_count` mirrors that field in memory.

### Who updates it?

| Event | Change |
|-------|--------|
| `CREATE TABLE` | `row_count = 0` |
| `INSERT` of a **new** PK | `+1` |
| `INSERT` that **replaces** an existing PK | no change (tree upsert) |
| `DELETE` that removes a key | `-1` per successful delete |
| `UPDATE` | no change (same keys) |
| `BEGIN` | snapshot includes `row_count` |
| `ROLLBACK` | restore snapshot (count matches data again) |
| Reopen | load count from catalog page |

**Why check `tree.search` before INSERT?** The B+ tree `insert` replaces
on duplicate keys. Blindly incrementing would inflate the count and make
EXPLAIN lie after upserts.

**Why always rewrite the catalog in `_sync_root`?** Root page numbers and
row counts both live on the catalog page. After every mutating statement
we persist both, so a crash/reopen still sees the right estimate.

**Why bump `FORMAT_VERSION` to 4?** The catalog byte layout changed. Old
files would mis-parse `row_count` as part of the name. Strict equality
in `Pager._load_header` keeps the clear error:

```text
unsupported file format version: got N, expected 4
```

No silent migration — same policy as Days 10–11.

---

## 5. CLI output

File: `pagedb_core/cli.py`

`format_result` recognizes `action == "explain"` and prints the planner’s
lines joined by newlines — no ASCII table, because EXPLAIN is not a
result set.

---

## 6. Tests (written first)

File: `tests/test_planner.py`

| Area | What we check |
|------|----------------|
| Parser | `EXPLAIN` wraps SELECT / UPDATE / DELETE; rejects INSERT |
| Plan choice | PK `=`, PK range, no WHERE, non-key `=` for SELECT/UPDATE/DELETE |
| Text | Exact readable lines (`Plan:` / `Condition:` / `Estimated rows:`) |
| Side effects | EXPLAIN does not change rows or `row_count` |
| Row count | Correct after insert, delete, rollback, reopen; upsert does not inflate |
| CLI | `format_result` / `run_statement` print the lines |

Existing suites still prove SELECT / UPDATE / DELETE results are unchanged
— they go through the new plan path with the same tree operations.

---

## Design choices summary

| Choice | Why |
|--------|-----|
| Separate `planner.py` | Clear teaching boundary: “decide” vs “do” |
| Rule-based, not cost-based | Beginner-friendly; matches our tiny SQL dialect |
| Shared `Plan` for EXPLAIN + execute | EXPLAIN cannot drift from reality |
| Catalog `row_count` | Full-scan estimate is real and survives reopen/rollback |
| Format version 4 | Honest incompatibility when catalog layout changes |
| Range estimate = window width | Easy to verify by hand; good enough for demos |
| EXPLAIN only for SELECT/UPDATE/DELETE | Those are the statements with an access path |

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/planner.py` | **New** — `Plan`, rules, `format_plan_lines` |
| `pagedb_core/tokenizer.py` | `EXPLAIN` keyword |
| `pagedb_core/parser.py` | `Explain` statement |
| `pagedb_core/executor.py` | Plan-driven access; maintain `row_count` |
| `pagedb_core/database.py` | Catalog read/write of `row_count`; txn snapshot |
| `pagedb_core/pager.py` | `FORMAT_VERSION = 4` |
| `pagedb_core/cli.py` | Print EXPLAIN lines |
| `tests/test_planner.py` | **New** tests |
| `README.md` | Architecture, example session, limitations |
