"""
Tests for variable-length leaf records (step 4a).

Leaves no longer use fixed 100-byte value slots.  Tiny values must pack
more tightly; updates and deletes must reclaim space; old file headers
must be rejected.
"""

import os
import random
import struct
import tempfile
import unittest
from typing import Optional

import pytest

from pagedb_core.btree import (
    BPlusTree,
    LEAF_HEADER_SIZE,
    LEAF_SLOT_ENTRY_SIZE,
    MAX_VALUE_SIZE,
    max_leaf_keys,
)
from pagedb_core.pager import (
    FORMAT_VERSION,
    HEADER_FORMAT,
    MAGIC,
    PAGE_SIZE,
    Pager,
)

# Old fixed-slot layout fit this many keys per leaf (for comparison).
_OLD_FIXED_LEAF_MAX_KEYS = 37


class TestVariableRecords(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)
        wal = self.path + "-wal"
        if os.path.exists(wal):
            os.remove(wal)

    def _open_tree(self):
        pager = Pager(self.path)
        tree = BPlusTree(pager)
        return pager, tree

    def _leaf_key_count(self, tree: BPlusTree) -> int:
        """Keys in the single root leaf (tree must still be one leaf)."""
        page = tree.pager.read_page(tree.root)
        self.assertTrue(tree._is_leaf(page))
        keys, _, _ = tree._leaf_read_all(page)
        return len(keys)

    # ------------------------------------------------------------------
    # Density: tiny values pack more than the old fixed 37-slot layout
    # ------------------------------------------------------------------

    def test_tiny_values_hold_more_keys_than_fixed_slots(self):
        """
        One-byte values must fit more than the old fixed-slot maximum (37)
        into a single leaf before any split.
        """
        pager, tree = self._open_tree()
        try:
            # Theoretical capacity for 1-byte values with the new layout.
            cap = max_leaf_keys(1)
            self.assertGreater(cap, _OLD_FIXED_LEAF_MAX_KEYS)

            # Insert exactly the old maximum + a few more — must still be
            # one leaf (would have split under fixed 109-byte slots).
            n = _OLD_FIXED_LEAF_MAX_KEYS + 5
            for k in range(n):
                tree.insert(k, b"x")

            self.assertEqual(self._leaf_key_count(tree), n)
            for k in range(n):
                self.assertEqual(tree.search(k), b"x")
            tree.check_invariants()
        finally:
            pager.close()

    def test_many_tiny_values_fill_leaf_by_bytes(self):
        """Fill a leaf up to its byte capacity; the next insert must split."""
        pager, tree = self._open_tree()
        try:
            cap = max_leaf_keys(1)
            for k in range(cap):
                tree.insert(k, b"x")

            self.assertEqual(self._leaf_key_count(tree), cap)

            # One more equal-sized value → leaf splits (root becomes internal).
            tree.insert(cap, b"x")
            root = pager.read_page(tree.root)
            self.assertFalse(tree._is_leaf(root))
            tree.check_invariants()

            for k in range(cap + 1):
                self.assertEqual(tree.search(k), b"x")
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Mixed value sizes
    # ------------------------------------------------------------------

    def test_mixed_value_sizes(self):
        """Small, medium, and max-sized values coexist and round-trip."""
        pager, tree = self._open_tree()
        try:
            pairs = {
                1: b"",
                2: b"a",
                3: b"hello",
                4: b"m" * 50,
                5: b"Z" * MAX_VALUE_SIZE,
                10: b"mixed",
                20: b"x" * 17,
            }
            for key, value in pairs.items():
                tree.insert(key, value)

            for key, value in pairs.items():
                self.assertEqual(tree.search(key), value)

            scanned = tree.range_scan(1, 20)
            self.assertEqual(scanned, sorted(pairs.items()))
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Updates: longer and shorter values
    # ------------------------------------------------------------------

    def test_update_with_longer_and_shorter_value(self):
        """Replacing a value with a longer or shorter blob must work."""
        pager, tree = self._open_tree()
        try:
            tree.insert(1, b"short")
            tree.insert(2, b"bb")
            tree.insert(3, b"ccc")

            # Longer replacement.
            tree.insert(1, b"much longer value than before")
            self.assertEqual(tree.search(1), b"much longer value than before")

            # Shorter replacement (space must be reclaimable afterward).
            tree.insert(1, b"x")
            self.assertEqual(tree.search(1), b"x")

            self.assertEqual(tree.search(2), b"bb")
            self.assertEqual(tree.search(3), b"ccc")
            tree.check_invariants()
        finally:
            pager.close()

    def test_update_longer_value_may_split_leaf(self):
        """Growing a value until the leaf is overfull must trigger a split."""
        pager, tree = self._open_tree()
        try:
            # Pack the leaf nearly full with tiny values.
            cap = max_leaf_keys(1)
            for k in range(cap):
                tree.insert(k, b"x")
            self.assertTrue(tree._is_leaf(pager.read_page(tree.root)))

            # Replace key 0 with a max-sized value — likely no longer fits.
            big = b"Y" * MAX_VALUE_SIZE
            tree.insert(0, big)

            self.assertEqual(tree.search(0), big)
            for k in range(1, cap):
                self.assertEqual(tree.search(k), b"x")
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Delete then insert reuses space (compaction on write)
    # ------------------------------------------------------------------

    def test_delete_then_insert_reuses_space(self):
        """
        After deleting large values, a full-sized leaf must again accept
        new inserts without splitting sooner than capacity allows.
        """
        pager, tree = self._open_tree()
        try:
            # Fill with max-sized values up to capacity for that size.
            big = b"B" * MAX_VALUE_SIZE
            cap_big = max_leaf_keys(MAX_VALUE_SIZE)
            self.assertGreaterEqual(cap_big, 2)

            for k in range(cap_big):
                tree.insert(k, big)
            self.assertEqual(self._leaf_key_count(tree), cap_big)

            # Delete most large values, reclaiming record bytes.
            for k in range(cap_big - 1):
                self.assertTrue(tree.delete(k))

            # Now many tiny values must fit in the same single leaf
            # (far more than the one leftover large slot would allow
            # without compaction).
            tiny_cap = max_leaf_keys(1)
            # One large value remains (key cap_big-1); remaining usable
            # space should still hold many tiny keys.
            start = 1000
            # Insert enough tinies that a non-compacting layout would fail
            # if the deleted large payloads still occupied space.
            extras = min(40, tiny_cap - 2)
            self.assertGreater(extras, _OLD_FIXED_LEAF_MAX_KEYS // 2)
            for i in range(extras):
                tree.insert(start + i, b"t")

            self.assertTrue(tree._is_leaf(pager.read_page(tree.root)))
            self.assertEqual(tree.search(cap_big - 1), big)
            for i in range(extras):
                self.assertEqual(tree.search(start + i), b"t")
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Old file format version
    # ------------------------------------------------------------------

    def test_old_format_version_raises_clear_error(self):
        """Opening a header with an old format version must fail clearly."""
        # Build a page-0 header that looks like pagedb but version 0
        # (the pre-variable-record layout).
        header = bytearray(PAGE_SIZE)
        header[0:8] = MAGIC
        struct.pack_into("<III", header, 8, PAGE_SIZE, 1, 0)

        with open(self.path, "wb") as f:
            f.write(header)

        with self.assertRaises(ValueError) as ctx:
            Pager(self.path)

        msg = str(ctx.exception).lower()
        self.assertIn("unsupported file format version", msg)

    def test_new_files_write_current_format_version(self):
        """Fresh databases store the current FORMAT_VERSION in page 0."""
        pager = Pager(self.path)
        try:
            raw = pager.read_page(0)
            magic, page_size, page_count, version = struct.unpack_from(
                HEADER_FORMAT, raw
            )
            self.assertEqual(magic, MAGIC)
            self.assertEqual(page_size, PAGE_SIZE)
            self.assertEqual(page_count, 1)
            self.assertEqual(version, FORMAT_VERSION)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Randomized dict comparison with fixed seeds
    # ------------------------------------------------------------------

    def _assert_tree_matches_dict(self, tree: BPlusTree, reference: dict):
        for key, value in reference.items():
            self.assertEqual(tree.search(key), value)
        for key in (-1, 10**9):
            if key not in reference:
                self.assertIsNone(tree.search(key))
        if reference:
            lo, hi = min(reference), max(reference)
            self.assertEqual(tree.range_scan(lo, hi), sorted(reference.items()))
        else:
            self.assertEqual(tree.range_scan(0, 10_000), [])

    def _random_value(self, rng: random.Random, length: Optional[int] = None) -> bytes:
        """Bytes of length in 0..MAX_VALUE_SIZE (mixed tiny and large)."""
        if length is None:
            length = rng.randint(0, MAX_VALUE_SIZE)
        return bytes(rng.randrange(256) for _ in range(length))

    def _run_randomized_dict_compare(self, seed: int, num_ops: int = 15_000):
        if os.path.exists(self.path):
            os.remove(self.path)
        wal = self.path + "-wal"
        if os.path.exists(wal):
            os.remove(wal)

        pager, tree = self._open_tree()
        try:
            rng = random.Random(seed)
            reference: dict[int, bytes] = {}
            key_space = 800
            batch = 100

            for i in range(num_ops):
                op = rng.choice(("insert", "update", "delete", "search"))
                key = rng.randrange(key_space)

                if op == "insert":
                    value = self._random_value(rng)
                    tree.insert(key, value)
                    reference[key] = value
                elif op == "update":
                    # Prefer updating an existing key so length can grow/shrink.
                    if reference and rng.random() < 0.75:
                        key = rng.choice(list(reference))
                        old_len = len(reference[key])
                        if rng.random() < 0.5:
                            # Longer value (or same if already at max).
                            new_len = rng.randint(old_len, MAX_VALUE_SIZE)
                        else:
                            # Shorter value (or same if already empty).
                            new_len = rng.randint(0, old_len)
                        value = self._random_value(rng, new_len)
                    else:
                        value = self._random_value(rng)
                    tree.insert(key, value)
                    reference[key] = value
                elif op == "delete":
                    deleted = tree.delete(key)
                    self.assertEqual(deleted, key in reference)
                    reference.pop(key, None)
                else:
                    self.assertEqual(tree.search(key), reference.get(key))

                if (i + 1) % batch == 0:
                    tree.check_invariants()

            tree.check_invariants()
            self._assert_tree_matches_dict(tree, reference)
        finally:
            pager.close()

    @pytest.mark.slow
    @pytest.mark.timeout(60)
    def test_randomized_dict_compare_fixed_seeds(self):
        """
        15,000 insert/update/delete/search ops vs a dict; values have random
        lengths 0..MAX_VALUE_SIZE bytes (longer and shorter updates).
        check_invariants every 100 ops; range_scan verified at the end.
        Three fixed seeds.
        """
        for seed in (7, 42, 2026):
            with self.subTest(seed=seed):
                self._run_randomized_dict_compare(seed)


if __name__ == "__main__":
    unittest.main()
