"""
btree.py — a persistent B+ tree stored one node per page.

A B+ tree keeps all real data in the *leaf* nodes.  Internal nodes only
store keys and child page numbers so we can walk down to the right leaf
quickly.  Leaves are also linked left-to-right, which makes range scans
cheap: find the start leaf, then follow next-leaf pointers.

Page layout
-----------
Page 0          : owned by the Pager (file header).  We never touch it.
Page 1          : metadata — root page number + free-page list head.
Page 2 onwards  : B+ tree nodes (leaf or internal), or free-list pages.

Every node fits in exactly one PAGE_SIZE (4096-byte) page.

Leaf pages use a variable-length layout: a small header, a slot directory
growing from the front (key + offset + length per record), and record
payload bytes growing from the back of the page.  Internal nodes still
use fixed-size key/child slots.
"""

import struct
from typing import Optional

from pagedb_core.pager import PAGE_SIZE, Pager

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Metadata always lives on page 1 so we can find the root after a reopen.
META_PAGE = 1

# Values may be at most this many bytes.
# Raised from 100 → 1000 once leaves packed variable-length records.
MAX_VALUE_SIZE = 1000

# Node header flags / sizes.
#   byte 0      : node type  (1 = leaf, 0 = internal)
#   bytes 1-2   : number of keys currently stored (uint16)
NODE_TYPE_LEAF = 1
NODE_TYPE_INTERNAL = 0

# Leaf header:
#   bytes 0     : node type
#   bytes 1-2   : num_keys (uint16)
#   bytes 3-6   : next leaf page number (uint32, 0 = none)
#   bytes 7-8   : free_start (uint16) — lowest offset of record data
#                 (PAGE_SIZE when the leaf is empty)
#
# After the header, a *slot directory* grows forward (one entry per record).
# Record *payload bytes* grow backward from the end of the page.
# Free space sits in the middle between them.
LEAF_HEADER_FORMAT = "<BHIH"  # type, num_keys, next_leaf, free_start
LEAF_HEADER_SIZE = struct.calcsize(LEAF_HEADER_FORMAT)  # 9

# Internal header (no next-leaf pointer):
INTERNAL_HEADER_FORMAT = "<BH"  # type, num_keys
INTERNAL_HEADER_SIZE = struct.calcsize(INTERNAL_HEADER_FORMAT)  # 3

# One leaf slot-directory entry: key + offset of value + length of value.
# The actual value bytes live near the end of the page, not in the slot.
LEAF_SLOT_FORMAT = "<qHH"  # key (int64), offset (uint16), length (uint16)
LEAF_SLOT_ENTRY_SIZE = struct.calcsize(LEAF_SLOT_FORMAT)  # 12

# Bytes available for slot directory + record payloads.
LEAF_USABLE = PAGE_SIZE - LEAF_HEADER_SIZE  # 4087

# Largest single record costs this many bytes (slot entry + max value).
LEAF_MAX_ENTRY_BYTES = LEAF_SLOT_ENTRY_SIZE + MAX_VALUE_SIZE  # 1012

# A single record must always fit in one leaf page.  If MAX_VALUE_SIZE were
# raised past this, inserts could never succeed — fail fast at import time.
if LEAF_MAX_ENTRY_BYTES > LEAF_USABLE:
    raise ValueError(
        f"MAX_VALUE_SIZE={MAX_VALUE_SIZE} is too large for a "
        f"{PAGE_SIZE}-byte page (need {LEAF_MAX_ENTRY_BYTES} bytes, "
        f"only {LEAF_USABLE} usable)"
    )

# Absolute max keys if every value is empty (directory-only limit).
LEAF_MAX_KEYS = LEAF_USABLE // LEAF_SLOT_ENTRY_SIZE  # 340

# Minimum occupied bytes for a non-root leaf.
# Ideal is half the usable space; we subtract one max-sized entry of slack
# so a barely-overfull page can split ~50/50 without failing invariants
# (variable sizes + integer division make a strict half awkward).
#
# With MAX_VALUE_SIZE=1000 this is ~1031 bytes — low enough that a leaf
# holding only 2 max-sized records (~2024 B) is healthy, while a single
# max-sized record (~1012 B) is underfull and must borrow/merge.  Tiny-value
# trees may need many steals to refill; borrow helpers batch those steals
# into one write so deletes stay practical.
LEAF_MIN_BYTES = LEAF_USABLE // 2 - LEAF_MAX_ENTRY_BYTES


def max_leaf_keys(value_len: int = 0) -> int:
    """
    How many equal-sized values of `value_len` fit in one leaf page?

    Useful for tests that need to force a split by byte capacity.
    """
    if value_len < 0 or value_len > MAX_VALUE_SIZE:
        raise ValueError(f"value_len must be 0..{MAX_VALUE_SIZE}")
    per = LEAF_SLOT_ENTRY_SIZE + value_len
    return LEAF_USABLE // per


def leaf_used_bytes(keys: list[int], values: list[bytes]) -> int:
    """Total bytes a leaf would need for this key/value list (dir + data)."""
    return len(keys) * LEAF_SLOT_ENTRY_SIZE + sum(len(v) for v in values)


# Internal node: children are page numbers (uint32), keys are int64.
# Layout:  header | child0 | key0 | child1 | key1 | ... | childN
# So for N keys there are N+1 children.
CHILD_FORMAT = "<I"
CHILD_SIZE = struct.calcsize(CHILD_FORMAT)  # 4
INTERNAL_KEY_FORMAT = "<q"
INTERNAL_KEY_SIZE = struct.calcsize(INTERNAL_KEY_FORMAT)  # 8

# Space after header starts with the first child, then repeating (key, child).
# Max keys:  header + first_child + N*(key+child)  <= PAGE_SIZE
INTERNAL_MAX_KEYS = (
    PAGE_SIZE - INTERNAL_HEADER_SIZE - CHILD_SIZE
) // (INTERNAL_KEY_SIZE + CHILD_SIZE)  # 340

# Non-root internal nodes must also stay at least half full.
INTERNAL_MIN_KEYS = INTERNAL_MAX_KEYS // 2  # 170

# Metadata page layout (page 1), both fields little-endian uint32:
#   bytes 0-3   : root page number
#   bytes 4-7   : head of the free-page linked list (0 = empty)
META_FORMAT = "<II"
META_SIZE = struct.calcsize(META_FORMAT)  # 8


class FreePageList:
    """
    Singly linked list of reusable pages.

    Each free page stores the next free page number in its first four
    bytes (0 = end of list).  The list *head* is owned by the caller:
    standalone trees keep it on the metadata page; Database keeps one
    shared head in the catalog for all SQL tables.
    """

    def __init__(self, pager: Pager, head: int = 0):
        self.pager = pager
        self.head = head

    def allocate(self) -> Optional[int]:
        """Pop one free page, or return None if the list is empty."""
        if self.head == 0:
            return None
        page_num = self.head
        raw = self.pager.read_page(page_num)
        self.head = struct.unpack_from("<I", raw, 0)[0]
        # Clear before handing the page back as a fresh node.
        self.pager.write_page(page_num, b"\x00" * PAGE_SIZE)
        return page_num

    def free(self, page_num: int) -> None:
        """Push page_num onto the front of the free list."""
        page = bytearray(PAGE_SIZE)
        struct.pack_into("<I", page, 0, self.head)
        self.pager.write_page(page_num, bytes(page))
        self.head = page_num


class BPlusTree:
    """
    Persistent B+ tree of integer keys -> small byte-string values.

    Public methods
    --------------
    insert(key, value)                  add or replace a key
    search(key) -> value or None        exact lookup
    range_scan(start, end) -> list      inclusive sorted range
    delete(key) -> bool                 remove a key (True if it existed)
    check_invariants()                  raise AssertionError if tree is corrupt
    export_structure() -> dict          read-only snapshot for the web UI

    The SQL layer can also:
    create_new_tree(pager, free_list)   allocate a fresh root leaf (no meta page)
    attach(pager, root_page, free_list) open an existing root (no meta page)
    """

    def __init__(self, pager: Pager):
        """
        Attach to an existing Pager.  If the file is brand new (only the
        header page exists), create the metadata page and an empty root leaf.
        Otherwise read the root page number from the metadata page.
        """
        self.pager = pager
        # Standalone trees persist the root on META_PAGE (page 1).
        # Trees owned by Database set this to False and track the root
        # in the catalog instead.
        self._persist_meta = True
        # Standalone trees own a private free list (head on META_PAGE).
        # Database-owned trees share Database.free_list instead.
        self._free_list = FreePageList(pager, head=0)

        # Fresh database: only page 0 (pager header) exists.
        # We need to create metadata + an empty leaf that will be the root.
        if self._page_count() == 1:
            meta = pager.allocate_page()
            assert meta == META_PAGE, "metadata must be page 1"

            root = pager.allocate_page()
            self.root = root
            self._write_empty_leaf(root, next_leaf=0)
            self._write_meta(root, free_head=0)
        else:
            # Reopening an existing tree: read root + free list from metadata.
            self.root, free_head = self._read_meta()
            self._free_list = FreePageList(pager, head=free_head)

    @classmethod
    def create_new_tree(
        cls, pager: Pager, free_list: Optional[FreePageList] = None
    ) -> "BPlusTree":
        """
        Allocate a brand-new empty leaf and return a tree rooted there.

        Used by the SQL Database so each table can have its own B+ tree
        inside one shared pager file, without touching META_PAGE.  When
        `free_list` is provided, new nodes (including the root) reuse
        pages freed by any table.
        """
        tree = cls.__new__(cls)
        tree.pager = pager
        tree._persist_meta = False
        tree._free_list = free_list if free_list is not None else FreePageList(pager)
        root = tree._allocate_node()
        tree.root = root
        tree._write_empty_leaf(root, next_leaf=0)
        return tree

    @classmethod
    def attach(
        cls,
        pager: Pager,
        root_page: int,
        free_list: Optional[FreePageList] = None,
    ) -> "BPlusTree":
        """
        Open an existing tree whose root page number is already known
        (for example, loaded from the SQL catalog).
        """
        tree = cls.__new__(cls)
        tree.pager = pager
        tree._persist_meta = False
        tree._free_list = free_list if free_list is not None else FreePageList(pager)
        tree.root = root_page
        return tree

    def free_entire_tree(self) -> None:
        """
        Push every page of this tree onto the free list.

        Used by DROP INDEX so index pages can be reused.  After this call
        the tree object must not be used for lookups or mutations.
        """
        to_visit = [self.root]
        pages: list[int] = []
        while to_visit:
            page_num = to_visit.pop()
            pages.append(page_num)
            page = self.pager.read_page(page_num)
            if not self._is_leaf(page):
                _, children = self._internal_read_all(page)
                to_visit.extend(children)
        for page_num in pages:
            self._free_page(page_num)

    @property
    def _free_head(self) -> int:
        """Compatibility alias for the free-list head."""
        return self._free_list.head

    @_free_head.setter
    def _free_head(self, value: int) -> None:
        self._free_list.head = value

    # ------------------------------------------------------------------
    # Metadata helpers (page 1)
    # ------------------------------------------------------------------

    def _page_count(self) -> int:
        """How many pages does the file currently have?  Read from header."""
        header = self.pager.read_page(0)
        # page_count sits at bytes 12-15 of the pager header.
        return struct.unpack_from("<I", header, 12)[0]

    def _write_meta(self, root_page: int, free_head: Optional[int] = None) -> None:
        """Save root page number and free-list head into the metadata page."""
        if free_head is None:
            free_head = self._free_list.head
        page = bytearray(PAGE_SIZE)
        struct.pack_into(META_FORMAT, page, 0, root_page, free_head)
        self.pager.write_page(META_PAGE, bytes(page))

    def _read_meta(self) -> tuple[int, int]:
        """Load (root_page, free_head) from the metadata page."""
        page = self.pager.read_page(META_PAGE)
        root_page, free_head = struct.unpack_from(META_FORMAT, page, 0)
        return root_page, free_head

    def _set_root(self, root_page: int) -> None:
        """Update both our in-memory root and the on-disk metadata."""
        self.root = root_page
        # Only standalone trees write META_PAGE.  Database-owned trees
        # keep the catalog in sync after insert instead.
        if self._persist_meta:
            self._write_meta(root_page, self._free_list.head)

    # ------------------------------------------------------------------
    # Free-page list (reuse pages freed by merges)
    # ------------------------------------------------------------------

    def _allocate_node(self) -> int:
        """
        Get a page for a new tree node.

        Prefer a page from the free list (left over from a earlier merge).
        If the free list is empty, grow the file through the Pager.

        Standalone trees persist the new head on META_PAGE immediately.
        Database-owned trees share Database.free_list; the catalog rewrite
        in _sync_root / _write_catalog persists that head.
        """
        reused = self._free_list.allocate()
        if reused is not None:
            if self._persist_meta:
                self._write_meta(self.root, self._free_list.head)
            return reused

        return self.pager.allocate_page()

    def _free_page(self, page_num: int) -> None:
        """
        Return a page to the free list after a merge removes a node.

        Standalone trees store the list head in META_PAGE.  Database-owned
        trees push onto the shared catalog free list (Database.free_list).
        """
        self._free_list.free(page_num)
        if self._persist_meta:
            self._write_meta(self.root, self._free_list.head)

    # ------------------------------------------------------------------
    # Low-level node packing / unpacking
    # ------------------------------------------------------------------

    def _write_empty_leaf(self, page_num: int, next_leaf: int = 0) -> None:
        """Create a brand-new empty leaf page."""
        page = bytearray(PAGE_SIZE)
        # free_start = PAGE_SIZE means "no record data yet".
        struct.pack_into(
            LEAF_HEADER_FORMAT,
            page,
            0,
            NODE_TYPE_LEAF,
            0,
            next_leaf,
            PAGE_SIZE,
        )
        self.pager.write_page(page_num, bytes(page))

    def _is_leaf(self, page: bytes) -> bool:
        """Return True if this page stores a leaf node."""
        return page[0] == NODE_TYPE_LEAF

    def _num_keys(self, page: bytes) -> int:
        """How many keys are currently stored in this node?"""
        return struct.unpack_from("<H", page, 1)[0]

    # --- leaf helpers --------------------------------------------------

    def _leaf_next(self, page: bytes) -> int:
        """Page number of the next leaf to the right (0 = none)."""
        return struct.unpack_from("<I", page, 3)[0]

    def _leaf_free_start(self, page: bytes) -> int:
        """Lowest offset of record payload bytes (PAGE_SIZE if empty)."""
        return struct.unpack_from("<H", page, 7)[0]

    def _leaf_slot_dir_offset(self, index: int) -> int:
        """Byte offset of slot-directory entry `index`."""
        return LEAF_HEADER_SIZE + index * LEAF_SLOT_ENTRY_SIZE

    def _leaf_used_bytes(self, keys: list[int], values: list[bytes]) -> int:
        """Bytes needed for these records (slot directory + payloads)."""
        return leaf_used_bytes(keys, values)

    def _leaf_fits(self, keys: list[int], values: list[bytes]) -> bool:
        """True if this key/value list fits in one leaf page."""
        return self._leaf_used_bytes(keys, values) <= LEAF_USABLE

    def _leaf_is_underfull(self, keys: list[int], values: list[bytes]) -> bool:
        """
        True if a non-root leaf should borrow or merge.

        We compare occupied bytes against LEAF_MIN_BYTES (≈ half page,
        with a little slack for variable-length splits).
        """
        return self._leaf_used_bytes(keys, values) < LEAF_MIN_BYTES

    def _leaf_can_spare(
        self, keys: list[int], values: list[bytes], index: int
    ) -> bool:
        """True if removing entry `index` still leaves the leaf ≥ minimum."""
        if len(keys) <= 1:
            return False
        used = self._leaf_used_bytes(keys, values)
        after = used - LEAF_SLOT_ENTRY_SIZE - len(values[index])
        return after >= LEAF_MIN_BYTES

    def _leaf_split_mid(self, keys: list[int], values: list[bytes]) -> int:
        """
        Choose a split index so left/right sides have roughly equal bytes.

        Returns `mid` such that left = keys[:mid], right = keys[mid:].
        Both sides get at least one key.
        """
        assert len(keys) >= 2
        total = self._leaf_used_bytes(keys, values)
        target = total // 2
        acc = 0
        # Leave at least one key on the right (stop before the last key).
        mid = 1
        for i in range(len(keys) - 1):
            acc += LEAF_SLOT_ENTRY_SIZE + len(values[i])
            mid = i + 1
            if acc >= target:
                break
        return mid

    def _leaf_get_key(self, page: bytes, index: int) -> int:
        off = self._leaf_slot_dir_offset(index)
        return struct.unpack_from("<q", page, off)[0]

    def _leaf_get_value(self, page: bytes, index: int) -> bytes:
        off = self._leaf_slot_dir_offset(index)
        _key, val_off, val_len = struct.unpack_from(LEAF_SLOT_FORMAT, page, off)
        return bytes(page[val_off : val_off + val_len])

    def _leaf_read_all(self, page: bytes) -> tuple[list[int], list[bytes], int]:
        """Return (keys, values, next_leaf) for a leaf page."""
        n = self._num_keys(page)
        keys = [self._leaf_get_key(page, i) for i in range(n)]
        values = [self._leaf_get_value(page, i) for i in range(n)]
        return keys, values, self._leaf_next(page)

    def _leaf_write(
        self,
        page_num: int,
        keys: list[int],
        values: list[bytes],
        next_leaf: int,
    ) -> None:
        """
        Serialize a leaf's keys/values into a page and write it.

        Layout:
          [header][slot0][slot1]...[slotN][ free ][...data1][data0]
                                            ^
                                       free_start

        Rewriting the whole page packs records tightly, so deletes and
        shorter updates automatically reclaim space (no separate compact
        pass needed).
        """
        assert len(keys) == len(values)
        if not self._leaf_fits(keys, values):
            raise ValueError(
                f"Leaf contents too large: "
                f"{self._leaf_used_bytes(keys, values)} bytes "
                f"(usable {LEAF_USABLE})"
            )

        page = bytearray(PAGE_SIZE)

        # Pack payloads from the end of the page backward.
        data_cursor = PAGE_SIZE
        offsets: list[int] = []
        for value in values:
            if len(value) > MAX_VALUE_SIZE:
                raise ValueError(
                    f"Value too large: {len(value)} bytes "
                    f"(max {MAX_VALUE_SIZE})"
                )
            data_cursor -= len(value)
            page[data_cursor : data_cursor + len(value)] = value
            offsets.append(data_cursor)

        free_start = data_cursor
        dir_end = LEAF_HEADER_SIZE + len(keys) * LEAF_SLOT_ENTRY_SIZE
        assert dir_end <= free_start, "slot directory collided with record data"

        struct.pack_into(
            LEAF_HEADER_FORMAT,
            page,
            0,
            NODE_TYPE_LEAF,
            len(keys),
            next_leaf,
            free_start,
        )

        for i, (key, value) in enumerate(zip(keys, values)):
            struct.pack_into(
                LEAF_SLOT_FORMAT,
                page,
                self._leaf_slot_dir_offset(i),
                key,
                offsets[i],
                len(value),
            )

        self.pager.write_page(page_num, bytes(page))

    # --- internal helpers ----------------------------------------------

    def _internal_child_offset(self, child_index: int) -> int:
        """
        Byte offset of child pointer #child_index.

        Layout after the 3-byte header:
            child0 | key0 | child1 | key1 | ... | childN

        Child i starts at: header + i * (KEY_SIZE + CHILD_SIZE).
        (child0 is right after the header; each next child skips one key.)
        """
        return INTERNAL_HEADER_SIZE + child_index * (INTERNAL_KEY_SIZE + CHILD_SIZE)

    def _internal_key_offset(self, key_index: int) -> int:
        """Byte offset of key #key_index (sits just before child i+1)."""
        # key i is right after child i.
        return self._internal_child_offset(key_index) + CHILD_SIZE

    def _internal_read_all(
        self, page: bytes
    ) -> tuple[list[int], list[int]]:
        """Return (keys, children) for an internal node.  len(children) = len(keys)+1."""
        n = self._num_keys(page)
        keys = [
            struct.unpack_from(
                INTERNAL_KEY_FORMAT, page, self._internal_key_offset(i)
            )[0]
            for i in range(n)
        ]
        children = [
            struct.unpack_from(
                CHILD_FORMAT, page, self._internal_child_offset(i)
            )[0]
            for i in range(n + 1)
        ]
        return keys, children

    def _internal_write(
        self,
        page_num: int,
        keys: list[int],
        children: list[int],
    ) -> None:
        """Serialize an internal node and write it to disk."""
        assert len(children) == len(keys) + 1
        assert len(keys) <= INTERNAL_MAX_KEYS

        page = bytearray(PAGE_SIZE)
        struct.pack_into(
            INTERNAL_HEADER_FORMAT, page, 0, NODE_TYPE_INTERNAL, len(keys)
        )

        for i, child in enumerate(children):
            struct.pack_into(
                CHILD_FORMAT, page, self._internal_child_offset(i), child
            )
        for i, key in enumerate(keys):
            struct.pack_into(
                INTERNAL_KEY_FORMAT, page, self._internal_key_offset(i), key
            )

        self.pager.write_page(page_num, bytes(page))

    # ------------------------------------------------------------------
    # Tree navigation
    # ------------------------------------------------------------------

    def _find_leaf(self, key: int) -> int:
        """Walk from the root down to the leaf that should hold `key`."""
        page_num = self.root
        page = self.pager.read_page(page_num)

        while not self._is_leaf(page):
            keys, children = self._internal_read_all(page)
            # Classic B+ tree rule: go to the first child whose separator
            # key is strictly greater than our search key.  If every
            # separator is <= key, take the rightmost child.
            child_index = 0
            while child_index < len(keys) and key >= keys[child_index]:
                child_index += 1
            page_num = children[child_index]
            page = self.pager.read_page(page_num)

        return page_num

    def _find_child_index(self, keys: list[int], key: int) -> int:
        """Which child of an internal node should we descend into for `key`?"""
        i = 0
        while i < len(keys) and key >= keys[i]:
            i += 1
        return i

    # ------------------------------------------------------------------
    # Public API: search
    # ------------------------------------------------------------------

    def search(self, key: int) -> Optional[bytes]:
        """
        Look up `key`.  Return its value bytes, or None if missing.
        """
        leaf_num = self._find_leaf(key)
        page = self.pager.read_page(leaf_num)
        keys, values, _ = self._leaf_read_all(page)

        for i, k in enumerate(keys):
            if k == key:
                return values[i]
        return None

    # ------------------------------------------------------------------
    # Public API: range_scan
    # ------------------------------------------------------------------

    def range_scan(
        self, start_key: int, end_key: int
    ) -> list[tuple[int, bytes]]:
        """
        Return all (key, value) pairs with start_key <= key <= end_key,
        in ascending key order.  Uses the leaf linked list so we do not
        have to walk back up the tree.
        """
        if end_key < start_key:
            return []

        results: list[tuple[int, bytes]] = []
        leaf_num = self._find_leaf(start_key)

        while leaf_num != 0:
            page = self.pager.read_page(leaf_num)
            keys, values, next_leaf = self._leaf_read_all(page)

            for k, v in zip(keys, values):
                if k < start_key:
                    continue
                if k > end_key:
                    # Keys are sorted inside a leaf, so we are done.
                    return results
                results.append((k, v))

            leaf_num = next_leaf

        return results

    # ------------------------------------------------------------------
    # Public API: first_entry / last_entry (for MIN/MAX on the PK)
    # ------------------------------------------------------------------

    def first_entry(self) -> Optional[tuple[int, bytes]]:
        """
        Return the (key, value) with the smallest key, or None if empty.

        Walks to the leftmost leaf and takes its first slot — O(height).
        """
        page_num = self.root
        page = self.pager.read_page(page_num)
        while not self._is_leaf(page):
            _, children = self._internal_read_all(page)
            page_num = children[0]
            page = self.pager.read_page(page_num)

        keys, values, _ = self._leaf_read_all(page)
        if not keys:
            return None
        return (keys[0], values[0])

    def last_entry(self) -> Optional[tuple[int, bytes]]:
        """
        Return the (key, value) with the largest key, or None if empty.

        Walks to the rightmost leaf and takes its last slot — O(height).
        """
        page_num = self.root
        page = self.pager.read_page(page_num)
        while not self._is_leaf(page):
            _, children = self._internal_read_all(page)
            page_num = children[-1]
            page = self.pager.read_page(page_num)

        keys, values, _ = self._leaf_read_all(page)
        if not keys:
            return None
        return (keys[-1], values[-1])

    # ------------------------------------------------------------------
    # Public API: insert
    # ------------------------------------------------------------------

    def insert(self, key: int, value: bytes) -> None:
        """
        Insert `key` -> `value`.  If the key already exists, replace the value.

        When a node overflows we split it and push the middle separator
        key up to the parent.  If the root itself splits, the tree grows
        one level taller.
        """
        if not isinstance(value, (bytes, bytearray)):
            raise TypeError("value must be bytes")
        if len(value) > MAX_VALUE_SIZE:
            raise ValueError(
                f"Value too large: {len(value)} bytes (max {MAX_VALUE_SIZE})"
            )
        # Even within MAX_VALUE_SIZE, refuse a record that cannot fit alone
        # in a leaf (slot directory entry + payload must share one page).
        needed = LEAF_SLOT_ENTRY_SIZE + len(value)
        if needed > LEAF_USABLE:
            raise ValueError(
                f"Record too large to fit in a page: {needed} bytes needed "
                f"(slot {LEAF_SLOT_ENTRY_SIZE} + value {len(value)}), "
                f"only {LEAF_USABLE} usable"
            )
        value = bytes(value)

        # Special case: root is a leaf (tree has only one node so far).
        root_page = self.pager.read_page(self.root)
        if self._is_leaf(root_page):
            self._insert_into_leaf(self.root, key, value)
            # If the root leaf overflowed, _insert_into_leaf already
            # split it and created a new root via _grow_new_root.
            # Root may be underfull after a shrink; that is allowed.
            return

        # General case: walk down, remembering (parent, child_index) so we
        # can push separator keys upward after a split *and* rebalance if
        # a shorter replacement underfills the leaf.
        path: list[tuple[int, int]] = []
        page_num = self.root
        page = root_page

        while not self._is_leaf(page):
            keys, children = self._internal_read_all(page)
            child_index = self._find_child_index(keys, key)
            path.append((page_num, child_index))
            page_num = children[child_index]
            page = self.pager.read_page(page_num)

        # page_num is now the target leaf.
        split_info = self._insert_into_leaf(page_num, key, value)

        # Bubble splits upward as far as needed.
        split_path = [parent_num for parent_num, _ in path]
        while split_info is not None and split_path:
            parent_num = split_path.pop()
            sep_key, right_page = split_info
            split_info = self._insert_into_internal(
                parent_num, sep_key, right_page
            )

        # If we still have a split and no parent left, the old root split.
        if split_info is not None:
            sep_key, right_page = split_info
            self._grow_new_root(sep_key, self.root, right_page)
            return

        # A replace with a *shorter* value can leave a non-root leaf
        # underfull by bytes — same fix as after delete.
        leaf_page = self.pager.read_page(page_num)
        # The leaf may have been replaced by a split above; only check
        # when no split happened (split_info path already returned).
        if self._is_leaf(leaf_page):
            keys, values, _ = self._leaf_read_all(leaf_page)
            if self._leaf_is_underfull(keys, values):
                self._rebalance_after_leaf_delete(page_num, path)

    def _insert_into_leaf(
        self, leaf_num: int, key: int, value: bytes
    ) -> Optional[tuple[int, int]]:
        """
        Insert into a leaf.  Returns None on a normal insert, or
        (separator_key, new_right_page) if the leaf had to split.

        "Full" means the next record does not fit by *bytes*, not by key
        count.  Updating an existing key to a longer value can also force
        a split.
        """
        page = self.pager.read_page(leaf_num)
        keys, values, next_leaf = self._leaf_read_all(page)

        # Replace existing key, or insert a new one in sorted order.
        replaced = False
        for i, k in enumerate(keys):
            if k == key:
                values[i] = value
                replaced = True
                break
        if not replaced:
            insert_at = 0
            while insert_at < len(keys) and keys[insert_at] < key:
                insert_at += 1
            keys.insert(insert_at, key)
            values.insert(insert_at, value)

        # Still fits by bytes?  Just write it back (also compacts the page).
        if self._leaf_fits(keys, values):
            self._leaf_write(leaf_num, keys, values, next_leaf)
            return None

        # --- split the leaf ---
        # Balance by occupied bytes so both sides stay near half full.
        # The first key of the right half is copied up as the separator
        # (standard B+ tree leaf split — the key also stays in the right leaf).
        mid = self._leaf_split_mid(keys, values)
        left_keys, right_keys = keys[:mid], keys[mid:]
        left_values, right_values = values[:mid], values[mid:]

        right_num = self._allocate_node()

        # Left leaf's next pointer now points at the new right leaf.
        # Right leaf inherits the old next pointer.
        self._leaf_write(leaf_num, left_keys, left_values, next_leaf=right_num)
        self._leaf_write(right_num, right_keys, right_values, next_leaf=next_leaf)

        separator = right_keys[0]

        # If we just split the root (which was a leaf), grow a new root.
        if leaf_num == self.root:
            self._grow_new_root(separator, leaf_num, right_num)
            return None

        return (separator, right_num)

    def _insert_into_internal(
        self, page_num: int, sep_key: int, right_child: int
    ) -> Optional[tuple[int, int]]:
        """
        Insert a separator key + right-child pointer into an internal node.

        Returns None if it fit, or (new_separator, new_right_page) if this
        internal node itself had to split.
        """
        page = self.pager.read_page(page_num)
        keys, children = self._internal_read_all(page)

        # Find where the separator belongs.
        insert_at = 0
        while insert_at < len(keys) and keys[insert_at] < sep_key:
            insert_at += 1
        keys.insert(insert_at, sep_key)
        # The new right child sits just after the separator, i.e. at
        # children index insert_at + 1.
        children.insert(insert_at + 1, right_child)

        if len(keys) <= INTERNAL_MAX_KEYS:
            self._internal_write(page_num, keys, children)
            return None

        # --- split the internal node ---
        # Middle key moves UP (it does not stay in either child).
        mid = len(keys) // 2
        promote = keys[mid]

        left_keys = keys[:mid]
        right_keys = keys[mid + 1 :]
        left_children = children[: mid + 1]
        right_children = children[mid + 1 :]

        right_num = self._allocate_node()
        self._internal_write(page_num, left_keys, left_children)
        self._internal_write(right_num, right_keys, right_children)

        return (promote, right_num)

    def _grow_new_root(
        self, separator: int, left_page: int, right_page: int
    ) -> None:
        """
        Create a brand-new root internal node with one key and two children.
        This is how the tree grows taller.
        """
        new_root = self._allocate_node()
        self._internal_write(new_root, [separator], [left_page, right_page])
        self._set_root(new_root)

    # ------------------------------------------------------------------
    # Public API: delete
    # ------------------------------------------------------------------

    def delete(self, key: int) -> bool:
        """
        Remove `key` from the tree.

        Returns True if the key was present and removed, False if missing.

        After removing a key, a leaf (or later an internal node) may have
        fewer than the minimum number of keys.  We fix that by:
          1. borrowing one key from a sibling that has extras, or
          2. merging with a sibling and deleting the separator in the parent,
             repeating upward if the parent then underflows, and
          3. if the root is an internal node left with one child, making
             that child the new root (the tree gets shorter).
        """
        root_page = self.pager.read_page(self.root)

        # Fast path: the whole tree is a single leaf (possibly empty).
        if self._is_leaf(root_page):
            keys, values, next_leaf = self._leaf_read_all(root_page)
            for i, k in enumerate(keys):
                if k == key:
                    keys.pop(i)
                    values.pop(i)
                    self._leaf_write(self.root, keys, values, next_leaf)
                    return True
            return False

        # Walk down, remembering (parent_page, child_index) so we can
        # rebalance after a delete.  Parents are not linked upward on disk.
        path: list[tuple[int, int]] = []
        page_num = self.root
        page = root_page

        while not self._is_leaf(page):
            keys, children = self._internal_read_all(page)
            child_index = self._find_child_index(keys, key)
            path.append((page_num, child_index))
            page_num = children[child_index]
            page = self.pager.read_page(page_num)

        # page_num is the leaf that should hold `key`.
        keys, values, next_leaf = self._leaf_read_all(page)
        found_at = None
        for i, k in enumerate(keys):
            if k == key:
                found_at = i
                break
        if found_at is None:
            return False

        keys.pop(found_at)
        values.pop(found_at)
        # Rewrite packs remaining records tightly (reclaims payload space).
        self._leaf_write(page_num, keys, values, next_leaf)

        # Enough bytes left: still fix the parent separator if we removed
        # this leaf's old minimum key (keeps separator == right-leaf min).
        if not self._leaf_is_underfull(keys, values):
            self._sync_leaf_separator(path, keys)
            return True

        # Leaf underfull: borrow or merge, then maybe cascade upward.
        self._rebalance_after_leaf_delete(page_num, path)
        return True

    def _sync_leaf_separator(
        self, path: list[tuple[int, int]], leaf_keys: list[int]
    ) -> None:
        """
        Make the parent separator that leads to this leaf equal the leaf's
        first key.  Child 0 has no separator on its left, so it is skipped.
        """
        if not path or not leaf_keys:
            return
        parent_num, child_index = path[-1]
        if child_index == 0:
            return
        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)
        if parent_keys[child_index - 1] != leaf_keys[0]:
            parent_keys[child_index - 1] = leaf_keys[0]
            self._internal_write(parent_num, parent_keys, parent_children)

    def _rebalance_after_leaf_delete(
        self, leaf_num: int, path: list[tuple[int, int]]
    ) -> None:
        """
        Fix an underfull leaf.  `path` is [(ancestor, child_index), ...]
        from the root down to the leaf's parent (last entry = parent).
        """
        if not path:
            # Should not happen for non-root leaves, but be safe.
            return

        parent_num, child_index = path[-1]
        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)

        # --- try borrow from left sibling (may need several entries) ---
        # Steal enough bytes in one batch, then write once.  One tiny steal
        # often cannot restore LEAF_MIN_BYTES when values vary in size.
        if child_index > 0:
            left_num = parent_children[child_index - 1]
            if self._borrow_leaf_batch_from_left(
                leaf_num, left_num, parent_num, child_index
            ):
                return

        # --- try borrow from right sibling (may need several entries) ---
        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)
        if child_index < len(parent_children) - 1:
            right_num = parent_children[child_index + 1]
            if self._borrow_leaf_batch_from_right(
                leaf_num, right_num, parent_num, child_index
            ):
                return

        # Reload parent before merge (borrows only change separators).
        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)
        child_index = parent_children.index(leaf_num)

        # --- merge with a sibling ---
        if child_index > 0:
            # Merge current leaf into its left sibling.
            left_num = parent_children[child_index - 1]
            self._merge_leaves(
                keep_num=left_num,
                drop_num=leaf_num,
                parent_num=parent_num,
                parent_keys=parent_keys,
                parent_children=parent_children,
                # Separator between left and current is at child_index - 1.
                sep_index=child_index - 1,
                path=path,
            )
        else:
            # No left sibling: merge the right sibling into the current leaf.
            right_num = parent_children[child_index + 1]
            self._merge_leaves(
                keep_num=leaf_num,
                drop_num=right_num,
                parent_num=parent_num,
                parent_keys=parent_keys,
                parent_children=parent_children,
                # Separator between current and right is at child_index.
                sep_index=child_index,
                path=path,
            )

    def _borrow_leaf_batch_from_left(
        self,
        leaf_num: int,
        left_num: int,
        parent_num: int,
        child_index: int,
    ) -> bool:
        """
        Steal one or more entries from the left sibling until this leaf
        reaches LEAF_MIN_BYTES (or the sibling cannot spare more).

        Returns True if the leaf is healthy afterward.
        """
        left_page = self.pager.read_page(left_num)
        left_keys, left_values, left_next = self._leaf_read_all(left_page)
        page = self.pager.read_page(leaf_num)
        keys, values, next_leaf = self._leaf_read_all(page)

        stolen = 0
        while self._leaf_is_underfull(keys, values):
            if not self._leaf_can_spare(
                left_keys, left_values, len(left_keys) - 1
            ):
                break
            # Steal from the end of the left leaf → front of this leaf.
            stolen_key = left_keys.pop()
            stolen_val = left_values.pop()
            keys.insert(0, stolen_key)
            values.insert(0, stolen_val)
            stolen += 1

        if stolen == 0:
            return False

        self._leaf_write(left_num, left_keys, left_values, left_next)
        self._leaf_write(leaf_num, keys, values, next_leaf)

        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)
        # Separator between left and this leaf = new first key here.
        parent_keys[child_index - 1] = keys[0]
        self._internal_write(parent_num, parent_keys, parent_children)

        return not self._leaf_is_underfull(keys, values)

    def _borrow_leaf_batch_from_right(
        self,
        leaf_num: int,
        right_num: int,
        parent_num: int,
        child_index: int,
    ) -> bool:
        """
        Steal one or more entries from the right sibling until this leaf
        reaches LEAF_MIN_BYTES (or the sibling cannot spare more).

        Returns True if the leaf is healthy afterward.
        """
        right_page = self.pager.read_page(right_num)
        right_keys, right_values, right_next = self._leaf_read_all(right_page)
        page = self.pager.read_page(leaf_num)
        keys, values, next_leaf = self._leaf_read_all(page)

        stolen = 0
        while self._leaf_is_underfull(keys, values):
            if not self._leaf_can_spare(right_keys, right_values, 0):
                break
            stolen_key = right_keys.pop(0)
            stolen_val = right_values.pop(0)
            keys.append(stolen_key)
            values.append(stolen_val)
            stolen += 1

        if stolen == 0:
            return False

        self._leaf_write(leaf_num, keys, values, next_leaf)
        self._leaf_write(right_num, right_keys, right_values, right_next)

        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)
        # Separator between this leaf and the right sibling = new right min.
        parent_keys[child_index] = right_keys[0]
        # If we deleted this leaf's old minimum before borrowing, refresh
        # the separator that points *at* this leaf too.
        if child_index > 0:
            parent_keys[child_index - 1] = keys[0]
        self._internal_write(parent_num, parent_keys, parent_children)

        return not self._leaf_is_underfull(keys, values)

    def _merge_leaves(
        self,
        keep_num: int,
        drop_num: int,
        parent_num: int,
        parent_keys: list[int],
        parent_children: list[int],
        sep_index: int,
        path: list[tuple[int, int]],
    ) -> None:
        """
        Merge leaf `drop_num` into leaf `keep_num` (keep is the left one).

        Updates the leaf next-pointer chain, frees the dropped page, removes
        the separator from the parent, and rebalances the parent if needed.
        """
        keep_page = self.pager.read_page(keep_num)
        drop_page = self.pager.read_page(drop_num)
        keep_keys, keep_values, _keep_next = self._leaf_read_all(keep_page)
        drop_keys, drop_values, drop_next = self._leaf_read_all(drop_page)

        # All keys of the right leaf move into the left leaf.
        # Two underfull leaves must fit: each is below ~half usable bytes.
        merged_keys = keep_keys + drop_keys
        merged_values = keep_values + drop_values
        assert self._leaf_fits(merged_keys, merged_values), (
            "merged leaf does not fit by bytes"
        )

        # Left leaf now points at whatever the right leaf used to point at.
        self._leaf_write(keep_num, merged_keys, merged_values, next_leaf=drop_next)
        self._free_page(drop_num)

        # Keep's minimum may have changed (e.g. we deleted its first key
        # before merging).  Refresh the separator that points at keep.
        if sep_index > 0 and merged_keys:
            parent_keys[sep_index - 1] = merged_keys[0]

        # Remove separator sep_index and the right child (sep_index + 1).
        parent_keys.pop(sep_index)
        parent_children.pop(sep_index + 1)

        # Fix the path entry for the parent: after removing a child to the
        # right of `keep`, the keep child's index is sep_index.
        path = list(path)
        path[-1] = (parent_num, sep_index)

        self._fix_parent_after_merge(parent_num, parent_keys, parent_children, path)

    def _fix_parent_after_merge(
        self,
        parent_num: int,
        parent_keys: list[int],
        parent_children: list[int],
        path: list[tuple[int, int]],
    ) -> None:
        """
        Write the parent after a child merge.  If the parent underflows,
        borrow/merge at the internal level; if it is the root with one
        child, shrink the tree.
        """
        # Root with no separators left → only one child → tree gets shorter.
        if parent_num == self.root:
            if len(parent_keys) == 0:
                assert len(parent_children) == 1
                new_root = parent_children[0]
                self._set_root(new_root)
                self._free_page(parent_num)
            else:
                self._internal_write(parent_num, parent_keys, parent_children)
            return

        # Non-root parent still has enough keys.
        if len(parent_keys) >= INTERNAL_MIN_KEYS:
            self._internal_write(parent_num, parent_keys, parent_children)
            return

        # Parent is underfull: write it, then rebalance among siblings.
        self._internal_write(parent_num, parent_keys, parent_children)
        # path[-1] is this parent; ancestors are path[:-1].
        self._rebalance_after_internal_delete(parent_num, path[:-1])

    def _rebalance_after_internal_delete(
        self, node_num: int, path: list[tuple[int, int]]
    ) -> None:
        """
        Fix an underfull internal node.  Same borrow-then-merge strategy
        as leaves, but separators move between nodes (not copy).
        """
        if not path:
            return

        parent_num, child_index = path[-1]
        parent_page = self.pager.read_page(parent_num)
        parent_keys, parent_children = self._internal_read_all(parent_page)

        node_page = self.pager.read_page(node_num)
        node_keys, node_children = self._internal_read_all(node_page)

        # --- borrow from left sibling ---
        if child_index > 0:
            left_num = parent_children[child_index - 1]
            left_page = self.pager.read_page(left_num)
            left_keys, left_children = self._internal_read_all(left_page)
            if len(left_keys) > INTERNAL_MIN_KEYS:
                # Separator in parent comes down into this node as its
                # new first key; left's last key moves up into the parent.
                sep = parent_keys[child_index - 1]
                # Last child of left moves to become our first child.
                stolen_child = left_children.pop()
                stolen_key = left_keys.pop()

                node_keys.insert(0, sep)
                node_children.insert(0, stolen_child)
                parent_keys[child_index - 1] = stolen_key

                self._internal_write(left_num, left_keys, left_children)
                self._internal_write(node_num, node_keys, node_children)
                self._internal_write(parent_num, parent_keys, parent_children)
                return

        # --- borrow from right sibling ---
        if child_index < len(parent_children) - 1:
            right_num = parent_children[child_index + 1]
            right_page = self.pager.read_page(right_num)
            right_keys, right_children = self._internal_read_all(right_page)
            if len(right_keys) > INTERNAL_MIN_KEYS:
                sep = parent_keys[child_index]
                stolen_child = right_children.pop(0)
                stolen_key = right_keys.pop(0)

                node_keys.append(sep)
                node_children.append(stolen_child)
                parent_keys[child_index] = stolen_key

                self._internal_write(node_num, node_keys, node_children)
                self._internal_write(right_num, right_keys, right_children)
                self._internal_write(parent_num, parent_keys, parent_children)
                return

        # --- merge with a sibling ---
        if child_index > 0:
            left_num = parent_children[child_index - 1]
            self._merge_internals(
                keep_num=left_num,
                drop_num=node_num,
                parent_num=parent_num,
                parent_keys=parent_keys,
                parent_children=parent_children,
                sep_index=child_index - 1,
                path=path,
            )
        else:
            right_num = parent_children[child_index + 1]
            self._merge_internals(
                keep_num=node_num,
                drop_num=right_num,
                parent_num=parent_num,
                parent_keys=parent_keys,
                parent_children=parent_children,
                sep_index=child_index,
                path=path,
            )

    def _merge_internals(
        self,
        keep_num: int,
        drop_num: int,
        parent_num: int,
        parent_keys: list[int],
        parent_children: list[int],
        sep_index: int,
        path: list[tuple[int, int]],
    ) -> None:
        """
        Merge internal node `drop_num` into `keep_num` (keep is on the left).

        The separator between them comes *down* from the parent into the
        merged node (classic B-tree merge).
        """
        keep_page = self.pager.read_page(keep_num)
        drop_page = self.pager.read_page(drop_num)
        keep_keys, keep_children = self._internal_read_all(keep_page)
        drop_keys, drop_children = self._internal_read_all(drop_page)

        sep = parent_keys[sep_index]
        merged_keys = keep_keys + [sep] + drop_keys
        merged_children = keep_children + drop_children
        assert len(merged_keys) <= INTERNAL_MAX_KEYS

        self._internal_write(keep_num, merged_keys, merged_children)
        self._free_page(drop_num)

        parent_keys.pop(sep_index)
        parent_children.pop(sep_index + 1)

        path = list(path)
        path[-1] = (parent_num, sep_index)

        self._fix_parent_after_merge(parent_num, parent_keys, parent_children, path)

    # ------------------------------------------------------------------
    # Public API: check_invariants
    # ------------------------------------------------------------------

    def check_invariants(self) -> None:
        """
        Verify structural rules of this B+ tree.

        Raises AssertionError with a clear message if something is wrong:
          - keys sorted inside every node
          - all leaves at the same depth
          - every non-root leaf at least ~half full by *bytes*
          - every non-root internal node at least half full by key count
          - separators correctly bound their child subtrees
          - the leaf next-pointer chain visits every key in sorted order
        """
        root_page = self.pager.read_page(self.root)
        leaf_depths: list[int] = []
        all_keys_via_tree: list[int] = []

        self._check_node(
            self.root,
            root_page,
            depth=0,
            is_root=True,
            leaf_depths=leaf_depths,
            collected_keys=all_keys_via_tree,
            min_allowed=None,
            max_allowed=None,
        )

        # All leaves must sit at one depth.
        assert leaf_depths, "tree has no leaves"
        assert len(set(leaf_depths)) == 1, (
            f"leaves at different depths: {leaf_depths}"
        )

        # Walk the leaf linked list and compare with keys found by DFS.
        chain_keys = self._collect_keys_via_leaf_chain()
        assert chain_keys == all_keys_via_tree, (
            "leaf chain keys do not match tree traversal order"
        )
        assert chain_keys == sorted(chain_keys), "leaf chain is not sorted"
        assert len(chain_keys) == len(set(chain_keys)), "duplicate keys in tree"

    def _check_node(
        self,
        page_num: int,
        page: bytes,
        depth: int,
        is_root: bool,
        leaf_depths: list[int],
        collected_keys: list[int],
        min_allowed: Optional[int],
        max_allowed: Optional[int],
    ) -> None:
        """Recursive helper for check_invariants."""
        nkeys = self._num_keys(page)

        if self._is_leaf(page):
            leaf_depths.append(depth)
            keys, values, _next = self._leaf_read_all(page)
            used = self._leaf_used_bytes(keys, values)

            assert keys == sorted(keys), f"leaf {page_num} keys not sorted: {keys}"
            if not is_root:
                assert used >= LEAF_MIN_BYTES, (
                    f"leaf {page_num} underfull: {used} bytes "
                    f"< min {LEAF_MIN_BYTES}"
                )
            assert used <= LEAF_USABLE, (
                f"leaf {page_num} overflow: {used} bytes > usable {LEAF_USABLE}"
            )
            assert nkeys <= LEAF_MAX_KEYS, (
                f"leaf {page_num} too many keys: {nkeys} > {LEAF_MAX_KEYS}"
            )

            for k in keys:
                if min_allowed is not None:
                    assert k >= min_allowed, (
                        f"leaf {page_num} key {k} < min {min_allowed}"
                    )
                if max_allowed is not None:
                    assert k < max_allowed, (
                        f"leaf {page_num} key {k} >= max {max_allowed}"
                    )
            collected_keys.extend(keys)
            return

        # Internal node.
        keys, children = self._internal_read_all(page)
        assert keys == sorted(keys), (
            f"internal {page_num} keys not sorted: {keys}"
        )
        assert len(children) == len(keys) + 1
        if not is_root:
            assert nkeys >= INTERNAL_MIN_KEYS, (
                f"internal {page_num} underfull: {nkeys} < {INTERNAL_MIN_KEYS}"
            )
        assert nkeys <= INTERNAL_MAX_KEYS, (
            f"internal {page_num} overflow: {nkeys} > {INTERNAL_MAX_KEYS}"
        )
        # Root may be underfull, but must have at least one key if it is
        # internal (otherwise it should have been shrunk to its child).
        if is_root:
            assert nkeys >= 1, "internal root has no keys"

        for i, child_num in enumerate(children):
            # Child i holds keys in [lower, upper):
            #   lower = keys[i-1] if i > 0 else min_allowed
            #   upper = keys[i]   if i < len(keys) else max_allowed
            lower = keys[i - 1] if i > 0 else min_allowed
            upper = keys[i] if i < len(keys) else max_allowed

            child_page = self.pager.read_page(child_num)
            self._check_node(
                child_num,
                child_page,
                depth=depth + 1,
                is_root=False,
                leaf_depths=leaf_depths,
                collected_keys=collected_keys,
                min_allowed=lower,
                max_allowed=upper,
            )

            # Separator must match the child's key range: the smallest key
            # in the right subtree should be >= the separator, and the
            # largest in the left subtree should be < the separator.
            # The recursive bounds already enforce that; additionally check
            # that each separator equals the minimum key in its right child
            # subtree when the right child is a leaf (tight B+ leaf rule).
            if i < len(keys):
                right_min = self._subtree_min_key(children[i + 1])
                assert right_min is not None
                assert keys[i] <= right_min, (
                    f"separator {keys[i]} > right min {right_min} "
                    f"at internal {page_num}"
                )
                # With our insert/borrow rules separators are copied from
                # the right leaf's first key, so they should match exactly
                # when the right child is a leaf.
                right_page = self.pager.read_page(children[i + 1])
                if self._is_leaf(right_page):
                    assert keys[i] == right_min, (
                        f"separator {keys[i]} != right leaf min {right_min} "
                        f"at internal {page_num}"
                    )

    def _subtree_min_key(self, page_num: int) -> Optional[int]:
        """Smallest key in the subtree rooted at page_num (None if empty)."""
        page = self.pager.read_page(page_num)
        while not self._is_leaf(page):
            _, children = self._internal_read_all(page)
            page_num = children[0]
            page = self.pager.read_page(page_num)
        keys, _, _ = self._leaf_read_all(page)
        if not keys:
            return None
        return keys[0]

    def _collect_keys_via_leaf_chain(self) -> list[int]:
        """Follow next-leaf pointers from the left-most leaf; return all keys."""
        page_num = self.root
        page = self.pager.read_page(page_num)
        while not self._is_leaf(page):
            _, children = self._internal_read_all(page)
            page_num = children[0]
            page = self.pager.read_page(page_num)

        keys: list[int] = []
        while page_num != 0:
            page = self.pager.read_page(page_num)
            leaf_keys, _, next_leaf = self._leaf_read_all(page)
            keys.extend(leaf_keys)
            page_num = next_leaf
        return keys

    # ------------------------------------------------------------------
    # Public API: export_structure (read-only, for the web UI)
    # ------------------------------------------------------------------

    def export_structure(self) -> dict:
        """
        Return a plain-data snapshot of this B+ tree for visualization.

        Shape:
            {
              "root": <page number>,
              "height": <number of levels, 1 = single leaf>,
              "nodes": [
                # leaf:
                {"page": N, "type": "leaf", "keys": [...], "next_leaf": M},
                # internal:
                {"page": N, "type": "internal", "keys": [...], "children": [...]},
                ...
              ]
            }

        Only reads pages — never writes.  Leaf nodes export keys only
        (values are omitted so the UI stays simple and small).
        """
        nodes: list[dict] = []
        # Queue holds (page_number, depth).  BFS keeps parents before children.
        queue: list[tuple[int, int]] = [(self.root, 0)]
        visited: set[int] = set()
        max_depth = 0

        while queue:
            page_num, depth = queue.pop(0)
            if page_num in visited:
                continue
            visited.add(page_num)
            if depth > max_depth:
                max_depth = depth

            page = self.pager.read_page(page_num)

            if self._is_leaf(page):
                keys, _values, next_leaf = self._leaf_read_all(page)
                nodes.append(
                    {
                        "page": page_num,
                        "type": "leaf",
                        "keys": list(keys),
                        "next_leaf": next_leaf,
                    }
                )
            else:
                keys, children = self._internal_read_all(page)
                nodes.append(
                    {
                        "page": page_num,
                        "type": "internal",
                        "keys": list(keys),
                        "children": list(children),
                    }
                )
                for child in children:
                    if child not in visited:
                        queue.append((child, depth + 1))

        # height = levels counted from 1 (leaf-only tree → height 1).
        height = max_depth + 1
        return {"root": self.root, "height": height, "nodes": nodes}
