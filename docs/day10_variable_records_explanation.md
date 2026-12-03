# Day 10 — Variable-Length Leaf Records Explained

This document walks through step 4a in simple words: what changed when leaf
pages stopped using fixed 100-byte value slots, **why** each design choice was
made, and how the pieces fit together.

All previous public B+ tree methods and SQL behavior stay the same. Old
database files are **not** supported.

---

## What problem does this solve?

Until now every leaf entry reserved a **fixed** amount of space:

```text
key (8) + length (1) + value pad (100)  =  109 bytes per key
→ about 37 keys per 4096-byte page
```

That was easy to teach, but wasteful: a 1-byte value still cost 109 bytes.
Real databases pack short rows tightly so more keys fit in one page (fewer
disk reads).

We wanted:

- Variable-length values (still capped at 100 bytes for now)
- Split / borrow / merge based on **bytes used**, not key count
- Deletes and shorter updates that **reclaim** space
- A clear error if someone opens an old-format file

---

## Big design choices (and why)

### 1. Slot directory in front, payloads in back

A leaf page now looks like this:

```text
┌──────── header (9 bytes) ────────┐
│ type | num_keys | next | free_start │
├──────── slot directory ──────────┤  grows forward →
│ key0 | off0 | len0               │
│ key1 | off1 | len1               │
│ ...                              │
├──────── free space ──────────────┤
│                                  │
├──────── record payloads ─────────┤  ← grows backward
│                          ... | v1 | v0 │
└──────────────────────────────────┘
         end of 4096-byte page
```

Each directory entry is 12 bytes: `key (int64) + offset (uint16) + length (uint16)`.
The actual value bytes live near the end of the page.

**Why this layout?**

- You can binary-search or scan keys without touching the payloads.
- Free space sits in one contiguous middle region (easy “does it fit?” math).
- Rewriting the whole page from a key/value list automatically **compacts**
  after delete or a shorter update — no separate freelist of holes inside
  the page.

### 2. “Full” and “underfull” are about bytes

| Check | Old (fixed slots) | New (variable) |
|-------|-------------------|----------------|
| Leaf full? | `num_keys > LEAF_MAX_KEYS` | used bytes would exceed usable space |
| Leaf underfull? | `num_keys < LEAF_MIN_KEYS` | used bytes `< LEAF_MIN_BYTES` |
| Internal nodes | unchanged (still key-count based) | unchanged |

Usable space = `4096 - header` = 4087 bytes.

`LEAF_MIN_BYTES` is roughly half of that, minus one max-sized entry of slack.
**Why the slack?** With variable sizes and integer division, a barely-overfull
page can split ~50/50 and land a few dozen bytes under a strict half. The
slack keeps `check_invariants` honest without forbidding legal splits.

### 3. Split by cumulative bytes

When a leaf does not fit, we still produce two leaves and copy the right
leaf’s first key up as the separator (classic B+ leaf split). The split
*index* is chosen so left and right hold about the same number of **bytes**,
not the same number of keys.

**Why?** One huge value and many tiny ones would unbalance a mid-by-count
split and immediately underfill one side.

### 4. Borrow may move several entries

With fixed slots, stealing **one** key always restored the minimum count.
With variable bytes, stealing one tiny value may not restore `LEAF_MIN_BYTES`
after deleting a large value. The rebalance loop borrows repeatedly from a
sibling until the leaf is healthy or the sibling cannot spare more, then
falls back to merge.

### 5. Shorter updates can underfill too

`insert(key, value)` still replaces an existing key. If the new value is
much shorter, the leaf can drop below the byte minimum even though no key
was removed. After a replace that fits, we run the same underfull check /
rebalance path used after delete.

### 6. Format version in the file header (no old-file support)

Page 0 now stores:

```text
magic | page_size | page_count | format_version
```

`FORMAT_VERSION = 2` marks variable-length leaves. Opening a file with any
other version raises:

```text
unsupported file format version
```

**Why not migrate old files?** This is an educational engine; a clean break
keeps the pager small. Pre-variable-record files had zeros in the version
field (padding), so they naturally look like version `0` and are rejected.

Internal nodes, WAL, transactions, and the SQL layer are unchanged in
behavior — only the leaf packing and fullness rules changed underneath.

---

## Section-by-section walkthrough

### `pager.py` — header version

- `FORMAT_VERSION = 2`
- `HEADER_FORMAT = "<8sIII"` (magic, page size, page count, version)
- `_load_header` checks the version and raises the clear error above
- WAL recovery only trusts header pages that match the current version

**Why put the version in the pager?** Every database file starts with page 0.
The B+ tree never owns that page; the pager is the right gatekeeper.

---

### `btree.py` — constants and helpers

At the top:

- `LEAF_HEADER_FORMAT = "<BHIH"` — type, num_keys, next_leaf, free_start
- `LEAF_SLOT_FORMAT = "<qHH"` — key, offset, length
- `LEAF_USABLE`, `LEAF_MIN_BYTES`, `LEAF_MAX_KEYS` (empty-value ceiling)
- `max_leaf_keys(value_len)` — how many equal-sized values fit (for tests)
- `leaf_used_bytes(keys, values)` — directory + payload size

**Why export `max_leaf_keys`?** Tests that force a split or merge need a
predictable byte capacity. Guessing “37 + 1” no longer works.

---

### Leaf read / write

`_leaf_write` always rebuilds the page:

1. Pack every value from the end of the page backward; remember offsets.
2. Write `free_start` = lowest payload offset.
3. Write the slot directory from the front.
4. Assert directory and payloads do not collide.

`_leaf_read_all` walks the directory and slices payloads by offset/length.

**Why rewrite the whole page?** For a teaching engine, compaction-on-write
is simpler and correct. Delete “reclaims space” because the next write never
copies the removed bytes. (A production engine might update in place and
maintain a free fragment list; we skip that complexity.)

---

### Insert

1. Reject values longer than `MAX_VALUE_SIZE` (still 100).
2. Walk to the leaf (remember parent path with child indices).
3. Replace or insert into the in-memory key/value lists.
4. If the lists **fit by bytes**, write the leaf.
5. Else split by `_leaf_split_mid`, link next-leaf pointers, push separator up.
6. If there was no split but the leaf is underfull (shorter replace), rebalance.

Public API (`insert` / `search` / `range_scan` / `delete`) is unchanged.

---

### Delete, borrow, merge

Same high-level story as Day 8:

1. Remove the key from the leaf lists and rewrite (compact).
2. If still ≥ `LEAF_MIN_BYTES`, maybe refresh the parent separator.
3. Else borrow from left/right (possibly several entries), else merge.
4. Merges can cascade through internal nodes; an empty root shrinks.

`check_invariants` now asserts leaf occupancy in **bytes** and still checks
sorted keys, equal leaf depth, separator bounds, and the leaf chain.

---

### Tests (`tests/test_variable_records.py`)

Written first, then implemented against:

- Tiny values hold **more than 37** keys in one leaf
- Mixed sizes round-trip
- Longer / shorter updates; growing a value can force a split
- Delete then insert reuses space (compaction)
- Old format version → clear error
- Randomized dict comparison with fixed seeds + `check_invariants`

Delete tests that assumed “37 slots” were updated to use `max_leaf_keys(1)`
and byte-based underfull / can-spare helpers.

---

## What stayed the same on purpose

- Integer keys only
- `MAX_VALUE_SIZE = 100` (raised in a later step)
- Internal node layout and key-count fanout
- WAL + explicit transactions
- SQL / rowcodec (they already talked in “value bytes”)

---

## Mental model

```text
SQL / rowcodec
    │  value bytes (≤ 100)
    ▼
BPlusTree.insert / delete / search
    │  leaf “full?” = bytes, not slots
    ▼
Leaf page: [header][slots →][ free ][← payloads]
    │
    ▼
Pager + WAL (header now has format_version)
```

Variable-length leaves are the first step toward more realistic storage.
The next steps can raise the value size limit and teach overflow pages —
without changing how callers use the tree.
