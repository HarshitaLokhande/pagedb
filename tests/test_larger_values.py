"""
Tests for larger value sizes (step 4c).

MAX_VALUE_SIZE is raised to 1,000 bytes.  Leaves must still split / merge /
borrow correctly when they hold only a few large records, and the SQL
TEXT limit must follow the same budget.
"""

import os
import random
import tempfile
import unittest
from typing import Optional

import pytest

from pagedb_core.btree import (
    BPlusTree,
    LEAF_MAX_ENTRY_BYTES,
    LEAF_MIN_BYTES,
    LEAF_USABLE,
    MAX_VALUE_SIZE,
    max_leaf_keys,
)
from pagedb_core.database import Database
from pagedb_core.errors import ValueTooLongError
from pagedb_core.pager import Pager
from pagedb_core.rowcodec import MAX_TEXT_BYTES, encode_row


class TestLargerValues(unittest.TestCase):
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

    def _leaf_key_counts(self, tree: BPlusTree) -> list[int]:
        """Walk the leaf chain; return how many keys each leaf holds."""
        page_num = tree.root
        page = tree.pager.read_page(page_num)
        while not tree._is_leaf(page):
            _, children = tree._internal_read_all(page)
            page_num = children[0]
            page = tree.pager.read_page(page_num)

        counts: list[int] = []
        while page_num != 0:
            page = tree.pager.read_page(page_num)
            keys, _, next_leaf = tree._leaf_read_all(page)
            counts.append(len(keys))
            page_num = next_leaf
        return counts

    # ------------------------------------------------------------------
    # Constants sanity
    # ------------------------------------------------------------------

    def test_max_value_size_is_1000(self):
        self.assertEqual(MAX_VALUE_SIZE, 1000)

    def test_single_max_record_fits_in_page(self):
        """A max-sized entry must fit; LEAF_MIN_BYTES must stay sensible."""
        self.assertLessEqual(LEAF_MAX_ENTRY_BYTES, LEAF_USABLE)
        self.assertGreater(LEAF_MIN_BYTES, 0)
        # At least a few max-sized records fit (we exercise 3 below).
        self.assertGreaterEqual(max_leaf_keys(MAX_VALUE_SIZE), 3)

    # ------------------------------------------------------------------
    # 1,000-byte value OK; 1,001-byte value errors clearly
    # ------------------------------------------------------------------

    def test_1000_byte_value_inserts_and_searches(self):
        pager, tree = self._open_tree()
        try:
            value = b"A" * MAX_VALUE_SIZE
            self.assertEqual(len(value), 1000)
            tree.insert(1, value)
            self.assertEqual(tree.search(1), value)
            tree.check_invariants()
        finally:
            pager.close()

    def test_1001_byte_value_raises_clear_error(self):
        pager, tree = self._open_tree()
        try:
            too_big = b"B" * (MAX_VALUE_SIZE + 1)
            with self.assertRaises(ValueError) as ctx:
                tree.insert(1, too_big)
            msg = str(ctx.exception).lower()
            self.assertIn("too large", msg)
            self.assertIn(str(MAX_VALUE_SIZE), msg)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Leaves with only ~3 large records: split and merge
    # ------------------------------------------------------------------

    def test_three_large_records_split_correctly(self):
        """
        Fill past capacity with max-sized values.  After the split, every
        non-root leaf must still pass check_invariants (byte min-fill).
        """
        pager, tree = self._open_tree()
        try:
            big = b"L" * MAX_VALUE_SIZE
            cap = max_leaf_keys(MAX_VALUE_SIZE)
            self.assertGreaterEqual(cap, 3)

            # Insert one more than capacity → forces a leaf split.
            n = cap + 1
            for k in range(n):
                tree.insert(k, big)

            root = pager.read_page(tree.root)
            self.assertFalse(tree._is_leaf(root), "root should be internal after split")

            counts = self._leaf_key_counts(tree)
            self.assertGreaterEqual(len(counts), 2)
            # At least one leaf should hold only a few large records.
            self.assertLessEqual(min(counts), 3)

            for k in range(n):
                self.assertEqual(tree.search(k), big)
            tree.check_invariants()
        finally:
            pager.close()

    def test_large_records_merge_after_deletes(self):
        """
        After splitting on large values, delete enough keys that leaves
        merge back.  Borrow / merge must keep byte invariants.
        """
        pager, tree = self._open_tree()
        try:
            big = b"M" * MAX_VALUE_SIZE
            cap = max_leaf_keys(MAX_VALUE_SIZE)
            n = cap + 2  # enough to create multiple leaves
            for k in range(n):
                tree.insert(k, big)
            tree.check_invariants()

            # Delete most keys; remaining few must stay consistent.
            for k in range(n - 2):
                self.assertTrue(tree.delete(k))
                tree.check_invariants()

            remaining = tree.range_scan(0, n)
            self.assertEqual(
                remaining,
                [(n - 2, big), (n - 1, big)],
            )
            tree.check_invariants()
        finally:
            pager.close()

    def test_three_large_records_in_one_leaf_round_trip(self):
        """Exactly three max-sized records fit and round-trip in one leaf."""
        pager, tree = self._open_tree()
        try:
            big = b"T" * MAX_VALUE_SIZE
            for k in (10, 20, 30):
                tree.insert(k, big)

            self.assertTrue(tree._is_leaf(pager.read_page(tree.root)))
            self.assertEqual(self._leaf_key_counts(tree), [3])
            for k in (10, 20, 30):
                self.assertEqual(tree.search(k), big)
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Mixed sizes up to 1,000 bytes — randomized dict comparison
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
        if length is None:
            length = rng.randint(0, MAX_VALUE_SIZE)
        return bytes(rng.randrange(256) for _ in range(length))

    def _run_randomized_dict_compare(self, seed: int, num_ops: int = 8_000):
        if os.path.exists(self.path):
            os.remove(self.path)
        wal = self.path + "-wal"
        if os.path.exists(wal):
            os.remove(wal)

        pager, tree = self._open_tree()
        try:
            rng = random.Random(seed)
            reference: dict[int, bytes] = {}
            key_space = 600
            batch = 100

            for i in range(num_ops):
                op = rng.choice(("insert", "update", "delete", "search"))
                key = rng.randrange(key_space)

                if op == "insert":
                    value = self._random_value(rng)
                    tree.insert(key, value)
                    reference[key] = value
                elif op == "update":
                    if reference and rng.random() < 0.75:
                        key = rng.choice(list(reference))
                        old_len = len(reference[key])
                        if rng.random() < 0.5:
                            new_len = rng.randint(old_len, MAX_VALUE_SIZE)
                        else:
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
    @pytest.mark.timeout(90)
    def test_randomized_mixed_sizes_up_to_1000(self):
        """
        Mixed insert/update/delete/search with value lengths 0..1000.
        Fixed seeds; check_invariants every 100 ops.
        """
        for seed in (11, 99, 2026):
            with self.subTest(seed=seed):
                self._run_randomized_dict_compare(seed)

    # ------------------------------------------------------------------
    # SQL TEXT limit follows MAX_VALUE_SIZE
    # ------------------------------------------------------------------

    def test_sql_text_near_limit_works(self):
        """A TEXT field that still fits in the row budget must insert."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE docs (id INT, body TEXT)")
            # encode_row: tag(1) + uint16 len(2) + utf-8 → room for MAX_TEXT_BYTES.
            body = "y" * MAX_TEXT_BYTES
            db.execute(f"INSERT INTO docs VALUES (1, '{body}')")
            rows = db.execute("SELECT * FROM docs WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, body)])
        finally:
            db.close()

    def test_sql_text_over_field_limit_errors(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE docs (id INT, body TEXT)")
            body = "z" * (MAX_TEXT_BYTES + 1)
            with self.assertRaises(ValueTooLongError) as ctx:
                db.execute(f"INSERT INTO docs VALUES (1, '{body}')")
            msg = str(ctx.exception).lower()
            self.assertTrue(
                "text" in msg or "max" in msg or "too" in msg,
                f"unclear error: {ctx.exception}",
            )
        finally:
            db.close()

    def test_sql_row_over_max_value_size_errors(self):
        """Two medium TEXT fields can exceed the packed-row budget."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE pair (id INT, a TEXT, b TEXT)")
            # Each field alone fits; together they blow MAX_VALUE_SIZE.
            half = "w" * 600
            with self.assertRaises(ValueTooLongError) as ctx:
                db.execute(
                    f"INSERT INTO pair VALUES (1, '{half}', '{half}')"
                )
            self.assertIn(str(MAX_VALUE_SIZE), str(ctx.exception))
        finally:
            db.close()

    def test_encode_row_text_uses_two_byte_length(self):
        """TEXT longer than 255 must encode (needs uint16 length)."""
        text = "q" * 300
        blob = encode_row(["TEXT"], [text])
        self.assertLessEqual(len(blob), MAX_VALUE_SIZE)
        # Round-trip through SQL for end-to-end confidence.
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute(f"INSERT INTO t VALUES (1, '{text}')")
            rows = db.execute("SELECT * FROM t WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, text)])
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
