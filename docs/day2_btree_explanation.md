# Day 2 — Persistent B+ Tree Explained

This document walks through `pagedb_core/btree.py` in simple words: what each
part does, and **why** it was designed that way.

---

## What problem does a B+ tree solve?

We already have a **Pager** that can read and write 4096-byte pages. That is
like a filing cabinet of fixed-size folders, but it does not know how to keep
keys sorted or find them quickly.

A **B+ tree** is an index on top of those pages. It lets us:

- `insert(key, value)` — store a key and its value
- `search(key)` — find one value fast
- `range_scan(start, end)` — get every key between two values, in order

All of this survives closing the file and opening it again.

---

## Big design choices (and why)

### 1. One node = one page

Every leaf or internal node is packed into exactly one 4096-byte page.

**Why:** The Pager only thinks in whole pages. If a node spilled across two
pages, every read/write would become more complicated. Keeping “one node, one
page” matches how real databases often work and keeps the learning code small.

### 2. Two kinds of nodes

| Node type | Stores | Purpose |
|-----------|--------|---------|
| **Leaf** | keys + values + pointer to next leaf | Real data lives here |
| **Internal** | keys + child page numbers | Only used to navigate downward |

**Why:** In a B+ tree, internal nodes are a “road map.” Leaves hold the actual
payload. Because leaves are linked left → right, a range scan can walk along
that chain instead of climbing back up the tree over and over.

### 3. Metadata on page 1 (not page 0)

- **Page 0** belongs to the Pager (magic string, page size, page count).
- **Page 1** is our tiny metadata page: it stores only the **root page number**.
- **Page 2 onward** are tree nodes.

**Why not put the root in page 0?** When the Pager allocates a new page, it
rewrites page 0 and fills the unused bytes with zeros. Anything we stored after
the header would get wiped. A dedicated metadata page avoids that and keeps the
existing pager tests passing without changing `pager.py`.

### 4. Fixed-size leaf slots (max value 100 bytes)

Each leaf entry is: `8-byte key + 1-byte length + 100 bytes of value space`.

**Why:** Variable-length packing is more space-efficient, but harder to debug
and explain. Fixed slots make offsets simple (`header + index * slot_size`) and
are enough for this educational engine.

From that layout we get about **37 keys per leaf**. Internal nodes only store
keys and 4-byte child page numbers, so they fit **hundreds** of keys per page.
Different fanouts for leaves vs internal nodes are normal and fine.

### 5. Skip delete (for now)

Delete needs merging/redistributing underfull nodes. Insert + search + range
are enough for Day 2, so delete is left out on purpose.

---

## Section-by-section walkthrough

### Constants and page formats

At the top of `btree.py` we define:

- `META_PAGE = 1`
- leaf vs internal type bytes
- header formats (`struct` pack strings)
- `LEAF_MAX_KEYS` / `INTERNAL_MAX_KEYS` computed from `PAGE_SIZE`

**Why `struct`?** Pages are raw bytes on disk. `struct.pack` / `unpack` is the
standard Python way to turn integers into fixed binary layouts (little-endian,
same as the Pager header).

---

### `__init__` — create or reopen

```text
If the file only has page 0:
    allocate page 1 (metadata)
    allocate page 2 (empty root leaf)
    write root = 2 into metadata
Else:
    read root page number from page 1
```

**Why:** The same class handles “brand new database” and “open yesterday’s
file.” Persistence is just “remember the root page number on disk.”

---

### Metadata helpers (`_write_meta`, `_read_meta`, `_set_root`)

These read/write a single unsigned integer on page 1.

**Why a helper `_set_root`?** Whenever the tree grows taller, both the
in-memory `self.root` and the on-disk metadata must change together. One
function makes that hard to forget.

---

### Leaf packing (`_leaf_read_all`, `_leaf_write`, …)

A leaf page looks like:

```text
[ type=1 | num_keys | next_leaf | slot0 | slot1 | ... ]
                 slot = [ key | val_len | value bytes... ]
```

Helpers hide the byte math so `insert` / `search` can think in lists of keys
and values.

**Why keep `next_leaf`?** That singly linked list of leaves is what makes
`range_scan` efficient after you find the starting leaf.

---

### Internal packing (`_internal_read_all`, `_internal_write`, …)

An internal page looks like:

```text
[ type=0 | num_keys | child0 | key0 | child1 | key1 | ... | childN ]
```

Rule: **N keys ⇒ N+1 children.**

To choose a child for search key `k`:

- walk separators left to right
- take the first child whose separator is **strictly greater** than `k`
- if none, take the rightmost child  
  (same as: while `k >= keys[i]`, move right)

**Why this rule?** Separator keys mean “everything in this right subtree is
≥ this key.” That matches how we promote keys when leaves split.

---

### `search(key)`

1. Start at the root.
2. While the page is internal, pick the correct child.
3. In the leaf, scan the small list of keys for an exact match.
4. Return the value, or `None`.

**Why a linear scan inside the leaf?** A leaf holds only ~37 keys. A binary
search would work too, but a simple loop is clearer and still fast.

---

### `range_scan(start_key, end_key)`

1. Find the leaf that should hold `start_key`.
2. Walk keys in that leaf; collect those in `[start_key, end_key]`.
3. If we pass `end_key`, stop.
4. Otherwise follow `next_leaf` and continue.

**Why not re-descend from the root for every key?** Following the leaf chain
is O(number of results + a short tree height), which is what range queries need.

---

### `insert(key, value)` — the heart of the tree

High-level steps:

1. If the key already exists in its leaf → **replace the value** and stop.
2. Otherwise insert the key in sorted order inside the leaf.
3. If the leaf still fits → write it back.
4. If the leaf is full → **split**:
   - left page keeps the smaller half
   - new right page gets the larger half
   - left’s `next_leaf` points to the new right
   - the **first key of the right half** is copied upward as a separator
5. Insert that separator (+ right page number) into the parent.
6. If the parent overflows, split it too (middle key **moves** up).
7. If the root splits, allocate a **new root** with one key and two children —
   the tree becomes one level taller.

**Why remember a `path` of parents while walking down?** After a leaf split we
must update the parent. Parents are not linked upward on disk (to keep the
format simple), so we record the page numbers we visited on the way down.

**Leaf split vs internal split (important difference):**

| Split type | Middle / separator key |
|------------|-------------------------|
| Leaf | **Copied** up — it also stays in the right leaf (all data lives in leaves) |
| Internal | **Moved** up — it does not stay in either half |

**Why grow a new root instead of enlarging the old one?** A node cannot be
bigger than one page. The only way to add capacity above a full root is to
create a new parent of the two halves.

---

### Duplicate keys

`insert` first checks whether the key is already in the leaf. If yes, it
overwrites the value in place and never adds a second entry.

**Why replace instead of allowing duplicates?** This engine treats the tree
like a map (`key → value`), which matches the requirements and keeps search
unambiguous.

---

## How the pieces fit together

```text
┌─────────────┐
│  BPlusTree  │  insert / search / range_scan
└──────┬──────┘
       │ uses
       ▼
┌─────────────┐
│    Pager    │  read_page / write_page / allocate_page
└──────┬──────┘
       │
       ▼
   mydata.db   (page 0 header, page 1 meta, then nodes)
```

The B+ tree never opens files itself. It only talks to the Pager. That keeps
responsibilities clean: **Pager = pages**, **BPlusTree = ordered index**.

---

## Tests (what we proved)

`tests/test_btree.py` covers:

1. A few insert/search lookups (including a missing key → `None`)
2. 10,000 keys inserted in random order, then searched all
3. Inclusive range scans (small tree and after many splits)
4. Duplicate key overwrites the value
5. Close the pager, reopen, and still find the data (persistence)

Pager tests still pass unchanged — the tree never corrupts page 0’s header.

---

## What we intentionally left out

- **Delete / merge** — more edge cases; deferred on purpose
- **Compression / variable-length packing** — clarity over density
- **Concurrency / transactions / WAL** — far beyond Day 2

Next steps, when you are ready, could be delete support, a simple table layer
on top of the tree, or a tiny query API.
