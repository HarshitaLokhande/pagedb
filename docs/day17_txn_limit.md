# Day 17 — Transaction Dirty-Page Limit Explained

This document walks through Day 17 in simple words: a **cap on how many
pages one open transaction may dirty**, a clear error when that cap is
hit, and a small cleanup of the quick test suite so slow free-page stress
tests no longer dominate everyday runs.

All previous tests still pass. New coverage lives in
`tests/test_txn_limit.py`. Five long free-page tests are marked
`@pytest.mark.slow` (they still run under plain `pytest`).

---

## What problem does this solve?

### Part 1 — Unbounded open transactions

An explicit `BEGIN` … `COMMIT` keeps every changed page in the in-memory
cache and in the WAL until `COMMIT`. That is great for batching, but a
huge transaction can hold **thousands of dirty pages** at once. Memory
and WAL size grow without a hard stop.

We wanted a simple safety rail:

```text
BEGIN
  … many inserts / deletes …
  (dirty pages hit the cap)
  → auto ROLLBACK
  → TransactionTooLargeError
  → “commit in smaller batches”
```

After the error, the database must look **exactly** as it did before
`BEGIN`, including after close / reopen. The web “Load sample data”
button (300 rows in one transaction) must still work under the default
cap.

### Part 2 — Quick suite was slow

`python -m pytest -m "not slow"` still included several Day 16 free-page
tests that each insert/delete ~2,000 rows. Five of them took **more than
5 seconds**. Marking them `@pytest.mark.slow` keeps the full suite
honest while making the everyday quick run much faster.

---

## Big picture

```text
Database(path, max_txn_dirty_pages=2000)
        │
        ▼
Pager tracks _dirty = {pages changed since BEGIN}
        │
        │  write of a *new* dirty page?
        ▼
len(_dirty) >= max? ──yes──► raise TransactionTooLargeError
        │                      (before that write)
        no
        ▼
append WAL + update cache + add to _dirty

Database.execute catches the error
        │
        ▼
auto _rollback()  (cache, catalog, free-list head, WAL truncate)
        │
        ▼
re-raise with a clear “smaller batches” message
```

Autocommit statements never enter this path: they do not accumulate a
dirty set the same way (main-file writes happen immediately).

---

## Part 1 — `MAX_TXN_DIRTY_PAGES` and `TransactionTooLargeError`

### What we changed

1. **Constant** `MAX_TXN_DIRTY_PAGES = 2000` (defined on the pager,
   imported/re-exported through `database.py`).
2. **`Database(path, max_txn_dirty_pages=...)`** passes the value into
   `Pager`. Tests (and callers) can lower it without changing the
   default.
3. **Pager write path** — before logging/caching a page that is *not*
   already dirty, if `len(_dirty) >= max`, raise
   `TransactionTooLargeError`. Re-writing an already-dirty page does
   **not** count again.
4. **`Database.execute`** — on that error, if a transaction is open,
   call `_rollback()` (same restore path as SQL `ROLLBACK`), then raise
   a message that names the limit and says to **commit in smaller
   batches**.
5. **README limitations** — document the cap and the fix (smaller
   batches).

### Why count distinct dirty pages?

Memory and WAL cost track **how many page images** the open transaction
holds, not how many SQL statements ran. One `INSERT` might touch a leaf
and the catalog; a split touches more. Counting distinct page numbers
matches the real resource.

### Why raise before the over-limit write?

We refuse the write that would push past the cap. Earlier writes in the
same transaction (and the same statement) may already have dirtied
pages — that is fine, because auto-rollback undoes **everything** since
`BEGIN`.

### Why auto-rollback instead of leaving the txn open?

If we left the transaction open after the error, the caller would have
a half-applied statement and a dirty cache. Rolling back restores:

- pager cache and `page_count`
- WAL length (truncate to the BEGIN offset)
- catalog tables / tree roots / free-list head

So the next `BEGIN` or autocommit starts from a clean, consistent state.

### Sample data (300 rows) still fits

“Load sample data” inserts 300 rows in one `BEGIN` … `COMMIT`. That
dirties only a handful of pages (well under 2,000). The default cap does
not break the button; the existing web test still passes.

### What the new tests prove

| Test | Idea it locks in |
|------|------------------|
| Default constant is 2,000 | Public default matches the README |
| Small txn under a low cap | Commits and survives reopen |
| Over a tiny cap (`max=1`) | Raises, message mentions smaller batches, auto-rollback, data = pre-BEGIN, DB still usable (autocommit), reopen matches |
| Over cap after many inserts (`max=2`) | Pre-BEGIN rows unchanged after error and after reopen |

---

## Part 2 — Mark slow free-page tests

### What we measured

On the previous quick suite (`pytest -m "not slow" --durations=15`),
these five tests each took **more than 5 seconds**:

| Test | ~duration |
|------|-----------|
| `test_reinsert_after_delete_does_not_grow_file` | ~15.5s |
| `test_two_tables_share_freed_pages` | ~15.0s |
| `test_reopen_after_deletes_keeps_free_list` | ~14.6s |
| `test_reinsert_inside_transaction_does_not_grow_file` | ~7.1s |
| `test_rollback_delete_restores_free_list_and_rows` | ~5.5s |

They all live in `tests/test_free_pages.py` and stress ~2,000-row
insert/delete cycles. Nothing about them was weakened or deleted — only
marked `@pytest.mark.slow`.

### New quick-suite time

After marking those five:

```text
python -m pytest -m "not slow"
→ 201 passed, 11 deselected in ~16.5s
```

(Previously the same filter was ~72s with 206 passed / 6 deselected.)
No remaining quick-suite test exceeds 5 seconds on this machine.

---

## What this does *not* do

- **Cap autocommit** — single statements still commit on their own;
  only explicit transactions use the dirty-page set.
- **Shrink memory mid-transaction** — the fix is “fail and roll back,”
  not spilling dirty pages to disk early.
- **Change the free-page reuse logic** — Day 16 behavior is unchanged;
  those stress tests still run when you omit `-m "not slow"`.

---

## How to run

```text
python -m pytest tests/test_txn_limit.py -q
python -m pytest tests/test_web.py::TestWebAPI::test_sample_data_creates_demo_and_splits_tree -q
python -m pytest -m "not slow"
python -m pytest    # full suite, including @pytest.mark.slow
```

---

## Files touched

| File | Role |
|------|------|
| `pagedb_core/errors.py` | `TransactionTooLargeError` |
| `pagedb_core/pager.py` | `MAX_TXN_DIRTY_PAGES`; check on new dirty pages |
| `pagedb_core/database.py` | Constructor arg; auto-rollback + clear message |
| `README.md` | Limitations: dirty-page cap |
| `tests/test_txn_limit.py` | Under/over limit, reopen, usability |
| `tests/test_free_pages.py` | Mark five long tests `@pytest.mark.slow` |
| `docs/day17_txn_limit.md` | This explanation |
