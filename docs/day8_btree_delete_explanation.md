# Day 8 — B+ Tree Delete Explained

This document walks through delete support in `pagedb_core/btree.py` in simple
words: what each part does, and **why** it was designed that way.

Insert, search, and range scan still work exactly as before. All previous tests
still pass. There is still no SQL `DELETE` — this is **tree-only**.

---

## What problem does delete solve?

Until now the tree could grow (insert + split) but never shrink. Real indexes
must remove keys too. Deleting a key is easy when the leaf still has enough
entries. The hard part is **underflow**: a non-root node is not allowed to fall
below half full, or the tree’s balance guarantees break.

So after removing a key we may need to:

1. **Borrow** (redistribute) one key from a sibling that has extras, or
2. **Merge** with a sibling and pull the separator out of the parent, and
3. If that empties the root down to one child, **shrink** the tree.

```text
delete(key)
    │
    ├─ key missing? → return False
    ├─ remove from leaf → return True if still ≥ MIN keys
    │
    ▼ underfull leaf
    try borrow from left sibling (if it has > MIN)
    else try borrow from right sibling
    else merge with a sibling
         │
         ▼ parent lost a separator
         if parent underfull → same borrow/merge upward
         if root has 0 keys and 1 child → child becomes new root
```

---

## Big design choices (and why)

### 1. Minimum = half of maximum

```text
LEAF_MIN_KEYS     = LEAF_MAX_KEYS // 2      # 18 of 37
INTERNAL_MIN_KEYS = INTERNAL_MAX_KEYS // 2  # 170 of 340
```

**Why:** That is the classic B-tree occupancy rule. It matches how our splits
work (`mid = len(keys) // 2`), so after a split each side already has at least
the minimum. The **root** is allowed to be thinner — otherwise a brand-new tree
could not exist.

### 2. Borrow before merge

Borrowing keeps the same number of nodes and only moves one key. Merging frees
a page and may cascade. Preferring borrow is cheaper and keeps the tree wider,
which is what textbooks and real engines do.

### 3. Remember a path on the way down

Nodes do not store parent pointers (that would complicate every write). Like
insert, delete walks from the root and records
`(parent_page, child_index)` so rebalancing can update the right parent.

### 4. Free-page list in the metadata page

When two leaves merge, one page is no longer a tree node. Instead of leaking it
forever, we push it onto a **linked list** whose head lives next to the root
number on page 1:

```text
Metadata page (page 1)
  bytes 0-3 : root page number
  bytes 4-7 : free_list_head  (0 = none)

Each free page
  bytes 0-3 : next free page number (0 = end)
```

`_allocate_node()` pops from that list before calling `pager.allocate_page()`.
Every update still goes through the Pager, so WAL and transactions keep working.

**Why not shrink the file?** Truncating mid-file holes is awkward. A free list
reuses holes without changing the Pager’s page-count model.

**Database-owned trees** (`create_new_tree` / `attach`) do not own page 1
(the SQL catalog does). For those trees we **leak** freed pages today and leave
a clear TODO for a per-table free list in the catalog. Standalone trees used by
the btree tests fully reuse pages.

### 5. Keep the leaf chain correct on merge

Leaves are linked left → right for `range_scan`. On merge, the surviving
(left) leaf’s `next_leaf` becomes whatever the dropped leaf used to point at:

```text
Before:  ... → L → R → X → ...
Merge R into L:
After:   ... → L ────────→ X → ...
         (R goes on the free list)
```

### 6. `check_invariants()` as a safety net

A separate validator walks the tree and the leaf chain. Tests call it often so
subtle separator or occupancy bugs show up immediately instead of as mysterious
search failures later.

---

## Section-by-section walkthrough

### Constants: mins and metadata layout

At the top of `btree.py` we added:

- `LEAF_MIN_KEYS` / `INTERNAL_MIN_KEYS` — underflow thresholds
- `META_FORMAT = "<II"` — root + free-list head on page 1

Old files that only stored the root still work: bytes 4–7 were zeros, which
means “empty free list.”

---

### Free list helpers (`_allocate_node`, `_free_page`)

**`_free_page(n)`** — write `next = current free_head` into page `n`, then set
`free_head = n` and save metadata.

**`_allocate_node()`** — if `free_head != 0`, take that page, advance the head,
zero the page, return it; otherwise `pager.allocate_page()`.

Insert’s splits (`_insert_into_leaf`, `_insert_into_internal`,
`_grow_new_root`) now call `_allocate_node()` so later inserts reuse pages
freed by deletes.

**Why a helper instead of changing the Pager?** The Pager stays a dumb page
store. Free-list policy belongs to the tree (or later the catalog).

---

### `delete(key) -> bool`

High-level steps:

1. If the root is a leaf, remove the key there (empty root leaf is fine) and
   return.
2. Otherwise walk down, pushing `(page, child_index)` onto `path`.
3. If the key is not in the target leaf → `False`.
4. Remove the key/value and write the leaf back through the Pager.
5. If the leaf still has `≥ LEAF_MIN_KEYS`, refresh the parent separator if the
   leaf’s minimum key changed, then `True`.
6. Otherwise call `_rebalance_after_leaf_delete`.

**Why refresh separators even without underflow?** Our insert rule copies a
leaf’s first key up as the separator. If you delete that first key but the leaf
stays full enough, search still works with a stale separator, but
`check_invariants` (and clarity) want `separator == min(right leaf)`.
`_sync_leaf_separator` fixes that in one place.

---

### Borrowing from a sibling leaf

**From the left:** steal the left leaf’s last key, insert it at the front of
the underfull leaf, set the parent separator between them to the new first key.

**From the right:** steal the right leaf’s first key, append it, set the
separator between this leaf and the right sibling to the right leaf’s new min.
Also refresh the separator that *points at* this leaf if we had deleted its old
minimum before borrowing.

**Why update parent keys?** Separators are the road signs for `_find_child_index`.
After a redistribute, the road signs must move with the keys.

---

### Merging leaves (`_merge_leaves`)

Always merge into the **left** page (`keep_num`) and free the right one
(`drop_num`):

1. Concatenate keys/values (fits because both were near minimum).
2. Set `keep.next = drop.next`.
3. Free `drop_num`.
4. Remove separator `sep_index` and child `sep_index + 1` from the parent.
5. Hand the thinner parent to `_fix_parent_after_merge`.

---

### Fixing the parent / cascading (`_fix_parent_after_merge`)

- **Root with 0 keys and 1 child:** that child becomes the new root; free the
  old root page. This is how height decreases.
- **Root with ≥ 1 key:** just write it (roots may be underfull).
- **Non-root still ≥ INTERNAL_MIN_KEYS:** write and stop.
- **Non-root underfull:** write, then `_rebalance_after_internal_delete` —
  the same borrow-then-merge idea, but for internal nodes.

---

### Internal borrow and merge

Internal nodes store only separators and child pointers.

**Borrow from left:** parent separator comes *down* as this node’s new first
key; the left sibling’s last key moves *up* into the parent; one child pointer
moves with it.

**Merge:** `keep_keys + [parent_separator] + drop_keys` and concatenate
children. The separator is not discarded — it becomes a real key inside the
merged node (classic B-tree merge, opposite of an internal split).

**Why the separator moves down?** An internal split *promotes* a middle key
out of the node. Merge is the reverse: the key between two siblings must live
somewhere, so it re-enters the merged node.

---

### `check_invariants()`

Recursive walk from the root checks:

| Rule | How we check it |
|------|-----------------|
| Keys sorted in every node | `keys == sorted(keys)` |
| All leaves at the same depth | collect depths, require one unique value |
| Non-root ≥ half full | compare to `LEAF_MIN_KEYS` / `INTERNAL_MIN_KEYS` |
| Separators match children | each child subtree’s keys lie in `[lower, upper)`; for a leaf right-child, separator equals that leaf’s minimum |
| Leaf chain complete and ordered | DFS key list must equal the list from following `next_leaf` |

**Why both a tree walk and a leaf-chain walk?** A bug can break the linked list
while parent/child pointers still look fine (or the reverse). Comparing both
lists catches either failure.

---

## How the pieces fit together

```text
┌────────────────────┐
│     delete(key)    │
└─────────┬──────────┘
          │
          ▼
   find leaf + path
          │
          ├─ remove key (Pager.write_page)
          │
          ▼
   underfull? ──no──► sync separator → done
          │ yes
          ▼
   borrow sibling? ──yes──► update leaf + parent → done
          │ no
          ▼
   merge + free page (free list on meta page)
          │
          ▼
   parent underfull? ── cascade (internal borrow/merge)
          │
          ▼
   root one child? ──► shrink height (_set_root)
```

Nothing opens files directly. Deletes, frees, and reused allocates all go
through the Pager, so a surrounding transaction or WAL commit still sees a
consistent page stream.

---

## Tests (what we proved)

`tests/test_btree_delete.py` covers:

1. Delete from a leaf with no underflow
2. Borrow from right sibling / left sibling
3. Leaf merge
4. Cascade merge that shrinks height after a tall tree is half-deleted
5. Root shrinking when the last two leaves merge
6. Missing key → `False`
7. Delete every key, then insert again
8. Randomized: 5,000 inserts, delete half, `check_invariants` every 100 ops,
   verify `search` and `range_scan`
9. Close / reopen after deletes (persistence + free-list head in metadata)
10. Free page reused on the next split after a merge

Full suite: **101 passed**.

---

## What we intentionally left out

- **SQL `DELETE`** — executor/parser not wired yet; this day is tree-only
- **Free list for catalog-owned trees** — TODO; those trees leak merged pages
- **File truncation** — free list reuses pages; the file does not shrink
- **Concurrent deletes** — single-threaded educational engine

Next steps could be wiring `DELETE FROM` through the SQL layer, or storing a
per-table free list in the catalog so Database-owned trees reuse pages too.
