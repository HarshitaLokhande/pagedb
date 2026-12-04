# Day 11 — Larger Values (up to 1,000 bytes) Explained

This document walks through step 4c in simple words: what changed when we
raised the maximum value size from 100 to 1,000 bytes, **why** each design
choice was made, and how the pieces fit together.

All previous public B+ tree methods stay the same. SQL can store longer
TEXT. Old databases that used the 1-byte TEXT length are rejected via a
bumped file format version.

---

## What problem does this solve?

Day 10 gave us **variable-length** leaf records, but values were still
capped at 100 bytes — the same hard limit as the old fixed slots. That was
enough to prove packing works; it was not enough for realistic TEXT.

We wanted:

- Values up to **1,000 bytes** in the B+ tree
- SQL TEXT limits that follow the same budget
- Split / borrow / merge that still work when a leaf holds only **a few
  large records** (as few as 3)
- A clear error if a single record could never fit in a page
- A benchmark showing the **density win** of variable leaves vs the old
  ~37 keys/leaf fixed layout

---

## Big design choices (and why)

### 1. Raise `MAX_VALUE_SIZE` to 1,000 — keep the same leaf layout

The leaf page layout did **not** change:

```text
[header][slot directory →][ free ][← payloads]
```

Only the constant grew:

```text
MAX_VALUE_SIZE      = 1000
LEAF_MAX_ENTRY_BYTES = 12 + 1000 = 1012   # one slot + max value
```

A 4096-byte page still has 4087 usable bytes after the leaf header, so
about **4** max-sized records fit in one leaf (`4087 // 1012 = 4`).

**Why not invent a new layout?** Variable-length slots already support any
size up to the page. Raising the constant reuses Day 10’s split/merge
math. Overflow pages can come later if we ever need multi-page values.

### 2. Fail fast if one record cannot fit

At import time we assert:

```text
LEAF_MAX_ENTRY_BYTES <= LEAF_USABLE
```

And `insert` also checks that `slot + value` fits in the usable space,
with a clear `ValueError` if not.

**Why?** With 1,000-byte values we are still safely under one page
(~1012 < 4087). The check documents the contract for beginners and
protects a future experiment that accidentally sets the cap too high.

### 3. Keep `LEAF_MIN_BYTES = half − one max entry`

```text
LEAF_MIN_BYTES = LEAF_USABLE // 2 - LEAF_MAX_ENTRY_BYTES
             = 2043 - 1012
             = 1031
```

| Leaf contents                         | Used bytes | Underfull? |
|---------------------------------------|------------|------------|
| 1× max record                         | 1012       | yes        |
| 2× max records                        | 2024       | no         |
| 3× max records                        | 3036       | no         |

**Why subtract a full max entry of slack?** After a byte-balanced split,
one side can land a little under a strict half because of uneven value
sizes and integer division. The slack keeps `check_invariants` honest.

**Why not raise the floor to 1/3 page?** We tried. Uneven splits with
mixed large values produced leaves around ~1326 bytes — legal under the
slack formula, illegal under a 1/3 floor. Correctness of large-value
splits wins over a tighter tiny-value minimum.

### 4. Batch borrows (steal many keys, write once)

With a lower byte minimum, a tiny-value leaf may need **dozens** of
1-byte steals to climb back over `LEAF_MIN_BYTES`. Doing that one WAL
write per steal made tall-tree cascade deletes painfully slow.

Borrow helpers now:

1. Read sibling + leaf into memory
2. Steal entries in a loop until the leaf is healthy (or sibling is dry)
3. Write both leaves and the parent **once**

**Why?** Same B+ tree rule (“borrow until full enough, else merge”), just
fewer disk flushes. Behavior for tests is unchanged; only the cost of
many tiny steals drops.

### 5. SQL TEXT uses a 2-byte length

Day 3 encoded TEXT as:

```text
tag (1) + length (1) + UTF-8   → max field 255 bytes
```

That cannot hold a ~1,000-byte string. We switched to:

```text
tag (1) + length (uint16) + UTF-8
MAX_TEXT_BYTES = MAX_VALUE_SIZE - 3   # 997
```

The packed **row** must still be ≤ `MAX_VALUE_SIZE` (1,000). Two medium
TEXT columns can exceed that even when each field alone is fine — the
row-level check catches it.

**Why 997 not 1000?** The tree stores the *encoded* blob. Tag + length
eat 3 bytes, so the UTF-8 payload has to leave room.

**Why bump `FORMAT_VERSION` to 3?** Old files used a 1-byte TEXT length.
Reading them with uint16 would silently corrupt strings. Educational
engines reject incompatible files instead of guessing.

---

## Code walk-through (section by section)

### `btree.py` — constants

- `MAX_VALUE_SIZE = 1000`
- `LEAF_MAX_ENTRY_BYTES`, import-time fit check
- `LEAF_MIN_BYTES` with max-entry slack
- `max_leaf_keys(1000) → 4` for tests that force splits

### `btree.py` — insert

1. Reject values longer than 1,000 bytes (clear message).
2. Reject a record that cannot fit alone in a page (defensive).
3. Same Day 10 path: replace/insert in the leaf lists; fit by bytes or
   split by `_leaf_split_mid`.

### `btree.py` — delete / borrow / merge

Unchanged high-level story. Underfull is still “used bytes <
`LEAF_MIN_BYTES`”. Borrow now batches steals; merge still asserts the
combined leaf fits by bytes (two underfull leaves always fit because
each is below roughly half usable).

### `rowcodec.py`

- `MAX_TEXT_BYTES` exported for tests and error messages
- `encode_row` / `decode_row` pack TEXT length as little-endian uint16
- Errors mention the field cap or the row cap (`max 1000`)

### `pager.py`

- `FORMAT_VERSION = 3` — TEXT wire format change

### Tests (`tests/test_larger_values.py`)

Written first:

- 1,000-byte value works; 1,001-byte value errors clearly
- Three large records in one leaf; split past capacity; merge after deletes
- Randomized dict comparison with lengths 0..1000 (fixed seeds,
  `check_invariants`)
- SQL TEXT near limit works; over field / over row budget errors
- TEXT longer than 255 round-trips (proves uint16 length)

Existing SQL tests that used `"x" * 200` were updated to exceed the new
budget (`MAX_TEXT_BYTES + 1`).

### Benchmark (`benchmarks/bench.py`)

For 20,000 rows:

| Workload              | What we measure                                      |
|-----------------------|------------------------------------------------------|
| tiny (~10 bytes)      | leaf pages, avg keys/leaf, PK lookup speed           |
| mixed (10..500 bytes) | same                                                 |
| old fixed-slot ref    | ~37 keys/leaf → ~541 leaves for 20k rows             |

Tiny values pack ~2.5× denser than the old layout. Mixed sizes that
include payloads above the old 100-byte cap use more pages — that is
expected; those values could not be stored before.

Run just this part with:

```bash
python benchmarks/bench.py --density-only
```

---

## What stayed the same on purpose

- Slot directory + payload-from-back leaf layout
- Byte-based split / underfull / merge rules
- Internal nodes still key-count based
- Integer keys only
- WAL + transactions

---

## Mental model

```text
SQL TEXT (≤ 997 UTF-8 bytes per field)
    │  encode_row → tag + uint16 len + bytes
    │  whole row ≤ 1000
    ▼
BPlusTree.insert / delete
    │  reject > 1000; reject “won’t fit in a page”
    │  leaf full? = bytes; min fill ≈ half − max entry
    ▼
Leaf page (still one 4 KiB page)
    │  up to ~4× 1000-byte records, or hundreds of tiny ones
    ▼
Pager + WAL (format_version = 3)
```

Raising the value cap is a small constant change on top of variable-length
leaves — but it forces you to revisit min-fill slack, TEXT encoding, and
borrow cost. That is the educational point of step 4c.
