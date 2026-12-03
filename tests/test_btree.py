"""
Tests for the persistent B+ tree built on top of the Pager.
"""

import os
import random
import tempfile
import unittest

import pytest

from pagedb_core.btree import BPlusTree
from pagedb_core.pager import Pager


class TestBPlusTree(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self):
        if os.path.exists(self.path):
            os.remove(self.path)

    def _open_tree(self):
        """Helper: open a pager and wrap it in a B+ tree."""
        pager = Pager(self.path)
        tree = BPlusTree(pager)
        return pager, tree

    # ------------------------------------------------------------------
    # Basic insert and search
    # ------------------------------------------------------------------

    def test_insert_and_search_few_keys(self):
        """Insert a handful of keys and find them again with search."""
        pager, tree = self._open_tree()
        try:
            tree.insert(10, b"ten")
            tree.insert(5, b"five")
            tree.insert(20, b"twenty")

            self.assertEqual(tree.search(10), b"ten")
            self.assertEqual(tree.search(5), b"five")
            self.assertEqual(tree.search(20), b"twenty")
            # Missing key returns None.
            self.assertIsNone(tree.search(99))
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Large random insert then search everything
    # ------------------------------------------------------------------

    @pytest.mark.slow
    def test_insert_10000_random_keys_then_search_all(self):
        """Insert 10,000 keys in random order, then search every one."""
        pager, tree = self._open_tree()
        try:
            keys = list(range(10_000))
            random.Random(42).shuffle(keys)

            for k in keys:
                tree.insert(k, f"v{k}".encode())

            for k in keys:
                self.assertEqual(tree.search(k), f"v{k}".encode())
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Range scans
    # ------------------------------------------------------------------

    def test_range_scan(self):
        """range_scan should return (key, value) pairs in sorted order."""
        pager, tree = self._open_tree()
        try:
            for k in (1, 3, 5, 7, 9, 11, 13, 15):
                tree.insert(k, f"v{k}".encode())

            result = tree.range_scan(5, 11)
            self.assertEqual(
                result,
                [(5, b"v5"), (7, b"v7"), (9, b"v9"), (11, b"v11")],
            )

            # Inclusive bounds with no matching middle keys.
            self.assertEqual(tree.range_scan(6, 6), [])

            # Full range.
            full = tree.range_scan(1, 15)
            self.assertEqual([k for k, _ in full], [1, 3, 5, 7, 9, 11, 13, 15])
        finally:
            pager.close()

    def test_range_scan_after_many_inserts(self):
        """Range scan should still work after the tree has split many times."""
        pager, tree = self._open_tree()
        try:
            for k in range(500):
                tree.insert(k, f"v{k}".encode())

            result = tree.range_scan(100, 110)
            self.assertEqual(
                result,
                [(k, f"v{k}".encode()) for k in range(100, 111)],
            )
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Duplicate keys replace the value
    # ------------------------------------------------------------------

    def test_duplicate_key_replaces_value(self):
        """Inserting an existing key should overwrite its value."""
        pager, tree = self._open_tree()
        try:
            tree.insert(42, b"first")
            self.assertEqual(tree.search(42), b"first")

            tree.insert(42, b"second")
            self.assertEqual(tree.search(42), b"second")

            # Still only one entry visible in a range scan.
            self.assertEqual(tree.range_scan(42, 42), [(42, b"second")])
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Persistence across close / reopen
    # ------------------------------------------------------------------

    def test_persistence_across_reopen(self):
        """Data must survive closing the pager and opening a new tree."""
        pager, tree = self._open_tree()
        for k in range(200):
            tree.insert(k, f"persist-{k}".encode())
        pager.close()

        # Reopen from the same file.
        pager2 = Pager(self.path)
        try:
            tree2 = BPlusTree(pager2)
            for k in range(200):
                self.assertEqual(tree2.search(k), f"persist-{k}".encode())
            self.assertIsNone(tree2.search(999))
            self.assertEqual(
                tree2.range_scan(10, 12),
                [(10, b"persist-10"), (11, b"persist-11"), (12, b"persist-12")],
            )
        finally:
            pager2.close()


if __name__ == "__main__":
    unittest.main()
