"""
btree.py — a persistent B+ tree stored one node per page.

A B+ tree keeps all real data in the *leaf* nodes.  Internal nodes only
store keys and child page numbers so we can walk down to the right leaf
quickly.  Leaves are also linked left-to-right, which makes range scans
cheap: find the start leaf, then follow next-leaf pointers.

Page layout
-----------
Page 0          : owned by the Pager (file header).  We never touch it.
Page 1          : our tiny metadata page — just stores the root page number.
Page 2 onwards  : B+ tree nodes (leaf or internal).

Every node fits in exactly one PAGE_SIZE (4096-byte) page.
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
MAX_VALUE_SIZE = 100

# Node header flags / sizes.
#   byte 0      : node type  (1 = leaf, 0 = internal)
#   bytes 1-2   : number of keys currently stored (uint16)
NODE_TYPE_LEAF = 1
NODE_TYPE_INTERNAL = 0

# Leaf-only extra header field:
#   bytes 3-6   : next leaf page number (uint32, 0 means "no next leaf")
LEAF_HEADER_FORMAT = "<BHI"  # type, num_keys, next_leaf
LEAF_HEADER_SIZE = struct.calcsize(LEAF_HEADER_FORMAT)  # 7

# Internal header (no next-leaf pointer):
INTERNAL_HEADER_FORMAT = "<BH"  # type, num_keys
INTERNAL_HEADER_SIZE = struct.calcsize(INTERNAL_HEADER_FORMAT)  # 3

# One leaf slot: key (int64) + value length (uint8) + value bytes (fixed 100).
# Using a fixed slot size keeps the code simple for learning.
LEAF_KEY_FORMAT = "<q"  # signed 64-bit key
LEAF_KEY_SIZE = struct.calcsize(LEAF_KEY_FORMAT)  # 8
LEAF_VAL_LEN_SIZE = 1
LEAF_SLOT_SIZE = LEAF_KEY_SIZE + LEAF_VAL_LEN_SIZE + MAX_VALUE_SIZE  # 109

# How many key/value pairs fit in a leaf?
LEAF_MAX_KEYS = (PAGE_SIZE - LEAF_HEADER_SIZE) // LEAF_SLOT_SIZE  # 37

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


class BPlusTree:
    """
    Persistent B+ tree of integer keys -> small byte-string values.

    Public methods
    --------------
    insert(key, value)                  add or replace a key
    search(key) -> value or None        exact lookup
    range_scan(start, end) -> list      inclusive sorted range

    The SQL layer can also:
    create_new_tree(pager)              allocate a fresh root leaf (no meta page)
    attach(pager, root_page)            open an existing root (no meta page)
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

        # Fresh database: only page 0 (pager header) exists.
        # We need to create metadata + an empty leaf that will be the root.
        if self._page_count() == 1:
            meta = pager.allocate_page()
            assert meta == META_PAGE, "metadata must be page 1"

            root = pager.allocate_page()
            self.root = root
            self._write_empty_leaf(root, next_leaf=0)
            self._write_meta(root)
        else:
            # Reopening an existing tree: read the root from metadata.
            self.root = self._read_meta()

    @classmethod
    def create_new_tree(cls, pager: Pager) -> "BPlusTree":
        """
        Allocate a brand-new empty leaf and return a tree rooted there.

        Used by the SQL Database so each table can have its own B+ tree
        inside one shared pager file, without touching META_PAGE.
        """
        tree = cls.__new__(cls)
        tree.pager = pager
        tree._persist_meta = False
        root = pager.allocate_page()
        tree.root = root
        tree._write_empty_leaf(root, next_leaf=0)
        return tree

    @classmethod
    def attach(cls, pager: Pager, root_page: int) -> "BPlusTree":
        """
        Open an existing tree whose root page number is already known
        (for example, loaded from the SQL catalog).
        """
        tree = cls.__new__(cls)
        tree.pager = pager
        tree._persist_meta = False
        tree.root = root_page
        return tree

    # ------------------------------------------------------------------
    # Metadata helpers (page 1)
    # ------------------------------------------------------------------

    def _page_count(self) -> int:
        """How many pages does the file currently have?  Read from header."""
        header = self.pager.read_page(0)
        # page_count sits at bytes 12-15 of the pager header.
        return struct.unpack_from("<I", header, 12)[0]

    def _write_meta(self, root_page: int) -> None:
        """Save the root page number into the metadata page."""
        page = bytearray(PAGE_SIZE)
        # Just one unsigned int: the root page number.
        struct.pack_into("<I", page, 0, root_page)
        self.pager.write_page(META_PAGE, bytes(page))

    def _read_meta(self) -> int:
        """Load the root page number from the metadata page."""
        page = self.pager.read_page(META_PAGE)
        return struct.unpack_from("<I", page, 0)[0]

    def _set_root(self, root_page: int) -> None:
        """Update both our in-memory root and the on-disk metadata."""
        self.root = root_page
        # Only standalone trees write META_PAGE.  Database-owned trees
        # keep the catalog in sync after insert instead.
        if self._persist_meta:
            self._write_meta(root_page)

    # ------------------------------------------------------------------
    # Low-level node packing / unpacking
    # ------------------------------------------------------------------

    def _write_empty_leaf(self, page_num: int, next_leaf: int = 0) -> None:
        """Create a brand-new empty leaf page."""
        page = bytearray(PAGE_SIZE)
        struct.pack_into(LEAF_HEADER_FORMAT, page, 0, NODE_TYPE_LEAF, 0, next_leaf)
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

    def _leaf_slot_offset(self, index: int) -> int:
        """Byte offset where leaf slot `index` begins."""
        return LEAF_HEADER_SIZE + index * LEAF_SLOT_SIZE

    def _leaf_get_key(self, page: bytes, index: int) -> int:
        off = self._leaf_slot_offset(index)
        return struct.unpack_from(LEAF_KEY_FORMAT, page, off)[0]

    def _leaf_get_value(self, page: bytes, index: int) -> bytes:
        off = self._leaf_slot_offset(index)
        # Skip the key, read the length byte, then the value bytes.
        val_len = page[off + LEAF_KEY_SIZE]
        start = off + LEAF_KEY_SIZE + LEAF_VAL_LEN_SIZE
        return bytes(page[start : start + val_len])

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
        """Serialize a leaf's keys/values into a page and write it."""
        assert len(keys) == len(values)
        assert len(keys) <= LEAF_MAX_KEYS

        page = bytearray(PAGE_SIZE)
        struct.pack_into(
            LEAF_HEADER_FORMAT, page, 0, NODE_TYPE_LEAF, len(keys), next_leaf
        )

        for i, (key, value) in enumerate(zip(keys, values)):
            if len(value) > MAX_VALUE_SIZE:
                raise ValueError(
                    f"Value too large: {len(value)} bytes "
                    f"(max {MAX_VALUE_SIZE})"
                )
            off = self._leaf_slot_offset(i)
            struct.pack_into(LEAF_KEY_FORMAT, page, off, key)
            page[off + LEAF_KEY_SIZE] = len(value)
            page[
                off + LEAF_KEY_SIZE + LEAF_VAL_LEN_SIZE
                : off + LEAF_KEY_SIZE + LEAF_VAL_LEN_SIZE + len(value)
            ] = value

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
        value = bytes(value)

        # Special case: root is a leaf (tree has only one node so far).
        root_page = self.pager.read_page(self.root)
        if self._is_leaf(root_page):
            self._insert_into_leaf(self.root, key, value)
            # If the root leaf overflowed, _insert_into_leaf already
            # split it and created a new root via _split_root_leaf.
            return

        # General case: walk down, remembering the path of internal nodes
        # so we can push separator keys upward after a split.
        path: list[int] = []  # page numbers of internal nodes from root down
        page_num = self.root
        page = root_page

        while not self._is_leaf(page):
            path.append(page_num)
            keys, children = self._internal_read_all(page)
            child_index = self._find_child_index(keys, key)
            page_num = children[child_index]
            page = self.pager.read_page(page_num)

        # page_num is now the target leaf.
        split_info = self._insert_into_leaf(page_num, key, value)

        # Bubble splits upward as far as needed.
        while split_info is not None and path:
            parent_num = path.pop()
            sep_key, right_page = split_info
            split_info = self._insert_into_internal(
                parent_num, sep_key, right_page
            )

        # If we still have a split and no parent left, the old root split.
        if split_info is not None:
            sep_key, right_page = split_info
            self._grow_new_root(sep_key, self.root, right_page)

    def _insert_into_leaf(
        self, leaf_num: int, key: int, value: bytes
    ) -> Optional[tuple[int, int]]:
        """
        Insert into a leaf.  Returns None on a normal insert, or
        (separator_key, new_right_page) if the leaf had to split.
        """
        page = self.pager.read_page(leaf_num)
        keys, values, next_leaf = self._leaf_read_all(page)

        # Replace existing key?
        for i, k in enumerate(keys):
            if k == key:
                values[i] = value
                self._leaf_write(leaf_num, keys, values, next_leaf)
                return None

        # Find sorted insertion point.
        insert_at = 0
        while insert_at < len(keys) and keys[insert_at] < key:
            insert_at += 1
        keys.insert(insert_at, key)
        values.insert(insert_at, value)

        # Still fits?  Just write it back.
        if len(keys) <= LEAF_MAX_KEYS:
            self._leaf_write(leaf_num, keys, values, next_leaf)
            return None

        # --- split the leaf ---
        # Left keeps the smaller half; right gets the rest.
        # The first key of the right half is copied up as the separator
        # (standard B+ tree leaf split — the key also stays in the right leaf).
        mid = len(keys) // 2
        left_keys, right_keys = keys[:mid], keys[mid:]
        left_values, right_values = values[:mid], values[mid:]

        right_num = self.pager.allocate_page()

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

        right_num = self.pager.allocate_page()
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
        new_root = self.pager.allocate_page()
        self._internal_write(new_root, [separator], [left_page, right_page])
        self._set_root(new_root)
