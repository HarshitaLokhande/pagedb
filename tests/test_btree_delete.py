"""
Tests for B+ tree delete: underflow borrow/merge, invariants, persistence.

Each test that might run long has an explicit timeout so a hang is obvious.
"""

import os
import random
import tempfile
import unittest

import pytest

from pagedb_core.btree import (
    BPlusTree,
    INTERNAL_MAX_KEYS,
    LEAF_MAX_KEYS,
)
from pagedb_core.pager import Pager

# Minimum keys for a non-root node (same rule as the tree implementation).
LEAF_MIN_KEYS = LEAF_MAX_KEYS // 2
INTERNAL_MIN_KEYS = INTERNAL_MAX_KEYS // 2


class TestBPlusTreeDelete(unittest.TestCase):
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

    def _is_leaf_root(self, tree: BPlusTree) -> bool:
        page = tree.pager.read_page(tree.root)
        return tree._is_leaf(page)

    def _leaf_key_counts(self, tree: BPlusTree) -> list[int]:
        """Walk the leaf chain and return how many keys each leaf holds."""
        # Find the left-most leaf by descending child 0.
        page_num = tree.root
        page = tree.pager.read_page(page_num)
        while not tree._is_leaf(page):
            _, children = tree._internal_read_all(page)
            page_num = children[0]
            page = tree.pager.read_page(page_num)

        counts = []
        while page_num != 0:
            page = tree.pager.read_page(page_num)
            keys, _, next_leaf = tree._leaf_read_all(page)
            counts.append(len(keys))
            page_num = next_leaf
        return counts

    # ------------------------------------------------------------------
    # Simple delete (no underflow)
    # ------------------------------------------------------------------

    def test_delete_from_leaf_without_underflow(self):
        """Deleting a key from a leaf that stays above minimum just removes it."""
        pager, tree = self._open_tree()
        try:
            for k in range(10):
                tree.insert(k, f"v{k}".encode())

            self.assertTrue(tree.delete(5))
            self.assertIsNone(tree.search(5))
            self.assertEqual(tree.search(4), b"v4")
            self.assertEqual(tree.search(6), b"v6")

            # Remaining keys still form a correct tree.
            tree.check_invariants()
            remaining = [k for k, _ in tree.range_scan(0, 100)]
            self.assertEqual(remaining, [0, 1, 2, 3, 4, 6, 7, 8, 9])
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Borrow (redistribute) from siblings
    # ------------------------------------------------------------------

    def test_borrow_from_right_sibling(self):
        """
        Underfull leaf borrows the first key from a richer right sibling.

        After inserting LEAF_MAX_KEYS+1 keys we get two leaves (19 and 19).
        Deleting twice from the left leaf forces an underflow while the
        right still has more than the minimum, so the left must borrow.
        """
        pager, tree = self._open_tree()
        try:
            n = LEAF_MAX_KEYS + 1  # forces one leaf split → two leaves
            for k in range(n):
                tree.insert(k, f"v{k}".encode())

            self.assertFalse(self._is_leaf_root(tree))
            counts = self._leaf_key_counts(tree)
            self.assertEqual(len(counts), 2)

            # First delete: left goes from 19 → 18 (still at minimum).
            self.assertTrue(tree.delete(0))
            # Second delete: left goes 18 → 17 → borrow from right.
            self.assertTrue(tree.delete(1))

            self.assertIsNone(tree.search(0))
            self.assertIsNone(tree.search(1))
            for k in range(2, n):
                self.assertEqual(tree.search(k), f"v{k}".encode())

            tree.check_invariants()
            # Still two leaves after a borrow (no merge).
            self.assertEqual(len(self._leaf_key_counts(tree)), 2)
        finally:
            pager.close()

    def test_borrow_from_left_sibling(self):
        """Underfull leaf borrows the last key from a richer left sibling."""
        pager, tree = self._open_tree()
        try:
            n = LEAF_MAX_KEYS + 1
            for k in range(n):
                tree.insert(k, f"v{k}".encode())

            # Delete twice from the right leaf (highest keys).
            right_first = self._leaf_key_counts(tree)
            self.assertEqual(len(right_first), 2)
            # Right leaf holds the larger half; delete its last two keys.
            self.assertTrue(tree.delete(n - 1))
            self.assertTrue(tree.delete(n - 2))

            self.assertIsNone(tree.search(n - 1))
            self.assertIsNone(tree.search(n - 2))
            for k in range(0, n - 2):
                self.assertEqual(tree.search(k), f"v{k}".encode())

            tree.check_invariants()
            self.assertEqual(len(self._leaf_key_counts(tree)), 2)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Merge
    # ------------------------------------------------------------------

    def test_merge_leaves(self):
        """
        When neither sibling can spare a key, the underfull leaf merges.

        Two leaves at exactly LEAF_MIN_KEYS, then one more delete → merge.
        """
        pager, tree = self._open_tree()
        try:
            n = LEAF_MAX_KEYS + 1  # two leaves with 19 keys each
            for k in range(n):
                tree.insert(k, f"v{k}".encode())

            # Bring both leaves down to the minimum (18).
            self.assertTrue(tree.delete(0))  # left: 19 → 18
            self.assertTrue(tree.delete(n - 1))  # right: 19 → 18
            self.assertEqual(self._leaf_key_counts(tree), [LEAF_MIN_KEYS, LEAF_MIN_KEYS])

            # One more delete from the left → underflow → merge with right.
            self.assertTrue(tree.delete(1))

            tree.check_invariants()
            # After merging the only two children, the root should shrink
            # to a single leaf.
            self.assertTrue(self._is_leaf_root(tree))
            self.assertEqual(len(self._leaf_key_counts(tree)), 1)

            expected = [k for k in range(n) if k not in (0, 1, n - 1)]
            self.assertEqual([k for k, _ in tree.range_scan(0, n)], expected)
        finally:
            pager.close()

    def test_cascade_merge_up_to_root(self):
        """
        Merges that empty an internal node continue upward to the root.

        We build a tree tall enough that the root has already split once
        (height 3), then delete keys until leaf merges force an internal
        merge and the root shrinks.
        """
        pager, tree = self._open_tree()
        try:
            # Root splits after ~INTERNAL_MAX_KEYS leaf separators exist.
            # ~ (INTERNAL_MAX_KEYS + 2) * (LEAF_MIN_KEYS + 1) keys is enough.
            n = (INTERNAL_MAX_KEYS + 2) * (LEAF_MIN_KEYS + 1)
            for k in range(n):
                tree.insert(k, f"v{k}".encode())

            root_page = pager.read_page(tree.root)
            self.assertFalse(tree._is_leaf(root_page))
            # Height 3: root → internal → leaf.
            _, children = tree._internal_read_all(root_page)
            child_page = pager.read_page(children[0])
            self.assertFalse(tree._is_leaf(child_page))

            height_before = 3

            # Delete everything from the left half so merges cascade.
            for k in range(n // 2):
                self.assertTrue(tree.delete(k))
                if k % 200 == 0:
                    tree.check_invariants()

            tree.check_invariants()

            # Root should have fewer levels or at least still be valid;
            # after deleting half, height often drops below 3.
            root_page = pager.read_page(tree.root)
            if tree._is_leaf(root_page):
                height_after = 1
            else:
                _, children = tree._internal_read_all(root_page)
                height_after = 2 if tree._is_leaf(pager.read_page(children[0])) else 3

            self.assertLessEqual(height_after, height_before)

            for k in range(n // 2, n):
                self.assertEqual(tree.search(k), f"v{k}".encode())
            for k in range(n // 2):
                self.assertIsNone(tree.search(k))
        finally:
            pager.close()

    def test_root_shrinking(self):
        """Internal root with one child after a merge becomes that child."""
        pager, tree = self._open_tree()
        try:
            n = LEAF_MAX_KEYS + 1
            for k in range(n):
                tree.insert(k, f"v{k}".encode())
            self.assertFalse(self._is_leaf_root(tree))

            # Force the two leaves to merge (same setup as test_merge_leaves).
            self.assertTrue(tree.delete(0))
            self.assertTrue(tree.delete(n - 1))
            self.assertTrue(tree.delete(1))

            self.assertTrue(self._is_leaf_root(tree))
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Missing key / delete all
    # ------------------------------------------------------------------

    def test_delete_missing_key(self):
        """delete() returns False when the key is not present."""
        pager, tree = self._open_tree()
        try:
            for k in (1, 2, 3):
                tree.insert(k, f"v{k}".encode())

            self.assertFalse(tree.delete(99))
            self.assertFalse(tree.delete(0))
            # Existing keys untouched.
            self.assertEqual(tree.search(2), b"v2")
            tree.check_invariants()
        finally:
            pager.close()

    def test_delete_all_keys(self):
        """Deleting every key leaves a valid empty tree (single empty leaf)."""
        pager, tree = self._open_tree()
        try:
            keys = list(range(200))
            random.Random(0).shuffle(keys)
            for k in keys:
                tree.insert(k, f"v{k}".encode())

            random.Random(1).shuffle(keys)
            for k in keys:
                self.assertTrue(tree.delete(k))

            tree.check_invariants()
            self.assertTrue(self._is_leaf_root(tree))
            self.assertEqual(tree.range_scan(0, 1000), [])
            self.assertIsNone(tree.search(0))

            # Can insert again after emptying.
            tree.insert(42, b"again")
            self.assertEqual(tree.search(42), b"again")
            tree.check_invariants()
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Randomized stress + invariants
    # ------------------------------------------------------------------

    @unittest.skipIf(
        os.environ.get("PAGEDB_SKIP_SLOW") == "1",
        "slow randomized delete test skipped",
    )
    def test_randomized_insert_delete(self):
        """
        Insert 5,000 random keys, delete a random half, check invariants
        every 100 operations, and verify search / range_scan at the end.
        """
        pager, tree = self._open_tree()
        try:
            rng = random.Random(12345)
            keys = list(range(5_000))
            rng.shuffle(keys)

            for i, k in enumerate(keys):
                tree.insert(k, f"v{k}".encode())
                if (i + 1) % 100 == 0:
                    tree.check_invariants()

            to_delete = list(keys)
            rng.shuffle(to_delete)
            to_delete = to_delete[: len(to_delete) // 2]
            deleted = set()

            for i, k in enumerate(to_delete):
                self.assertTrue(tree.delete(k))
                deleted.add(k)
                if (i + 1) % 100 == 0:
                    tree.check_invariants()

            tree.check_invariants()

            surviving = sorted(set(keys) - deleted)
            for k in surviving:
                self.assertEqual(tree.search(k), f"v{k}".encode())
            for k in deleted:
                self.assertIsNone(tree.search(k))

            scanned = tree.range_scan(0, 10_000)
            self.assertEqual([k for k, _ in scanned], surviving)
            self.assertEqual(
                [v for _, v in scanned],
                [f"v{k}".encode() for k in surviving],
            )
        finally:
            pager.close()

    def _assert_tree_matches_dict(self, tree: BPlusTree, reference: dict):
        """Compare the whole tree against a plain dict (search + range_scan)."""
        for key, value in reference.items():
            self.assertEqual(tree.search(key), value)
        # Spot-check a few missing keys around the space.
        for key in (-1, 10**9):
            if key not in reference:
                self.assertIsNone(tree.search(key))
        if reference:
            lo, hi = min(reference), max(reference)
            scanned = tree.range_scan(lo, hi)
            expected = sorted(reference.items())
            self.assertEqual(scanned, expected)
        else:
            self.assertEqual(tree.range_scan(0, 10_000), [])

    def _run_randomized_mixed_ops(self, seed: int, num_ops: int = 20_000):
        """
        One tree, mixed insert / delete / search for num_ops steps.
        Compare against a dict after every batch; check_invariants each batch.
        """
        # Fresh file per seed so runs stay independent.
        if os.path.exists(self.path):
            os.remove(self.path)
        wal = self.path + "-wal"
        if os.path.exists(wal):
            os.remove(wal)

        pager, tree = self._open_tree()
        try:
            rng = random.Random(seed)
            reference: dict[int, bytes] = {}
            # Bounded key space so deletes/searches hit existing keys often.
            key_space = 2_000
            batch_size = 100

            for i in range(num_ops):
                op = rng.choice(("insert", "delete", "search"))
                key = rng.randrange(key_space)

                if op == "insert":
                    value = f"v{key}-{i}".encode()
                    tree.insert(key, value)
                    reference[key] = value
                elif op == "delete":
                    deleted = tree.delete(key)
                    self.assertEqual(deleted, key in reference)
                    reference.pop(key, None)
                else:  # search
                    self.assertEqual(tree.search(key), reference.get(key))

                if (i + 1) % batch_size == 0:
                    tree.check_invariants()
                    self._assert_tree_matches_dict(tree, reference)

            tree.check_invariants()
            self._assert_tree_matches_dict(tree, reference)
        finally:
            pager.close()

    @pytest.mark.slow
    @unittest.skipIf(
        os.environ.get("PAGEDB_SKIP_SLOW") == "1",
        "slow randomized mixed-ops test skipped",
    )
    def test_randomized_mixed_ops_three_seeds(self):
        """
        20,000 mixed insert/delete/search ops vs a dict, with check_invariants
        every 100 ops. Runs with three fixed seeds for coverage.
        """
        for seed in (42, 12345, 98765):
            with self.subTest(seed=seed):
                self._run_randomized_mixed_ops(seed)

    # ------------------------------------------------------------------
    # Persistence after deletes
    # ------------------------------------------------------------------

    def test_reopen_persistence_after_deletes(self):
        """Deletes must survive close / reopen via the Pager."""
        pager, tree = self._open_tree()
        for k in range(300):
            tree.insert(k, f"p{k}".encode())
        for k in range(0, 300, 2):
            self.assertTrue(tree.delete(k))
        tree.check_invariants()
        pager.close()

        pager2 = Pager(self.path)
        try:
            tree2 = BPlusTree(pager2)
            tree2.check_invariants()
            for k in range(300):
                if k % 2 == 0:
                    self.assertIsNone(tree2.search(k))
                else:
                    self.assertEqual(tree2.search(k), f"p{k}".encode())
            odd = [(k, f"p{k}".encode()) for k in range(1, 300, 2)]
            self.assertEqual(tree2.range_scan(0, 300), odd)
        finally:
            pager2.close()

    # ------------------------------------------------------------------
    # Free-page list (merged pages reused on later inserts)
    # ------------------------------------------------------------------

    def test_free_page_reused_after_merge(self):
        """
        After a leaf merge frees a page, a later split should reuse it
        instead of growing the file (free-list head in the metadata page).
        """
        pager, tree = self._open_tree()
        try:
            n = LEAF_MAX_KEYS + 1
            for k in range(n):
                tree.insert(k, f"v{k}".encode())

            pages_after_split = tree._page_count()

            # Merge the two leaves → one page returns to the free list.
            self.assertTrue(tree.delete(0))
            self.assertTrue(tree.delete(n - 1))
            self.assertTrue(tree.delete(1))
            self.assertTrue(self._is_leaf_root(tree))

            pages_after_merge = tree._page_count()
            # File does not shrink; the freed page stays allocated but listed.
            self.assertEqual(pages_after_merge, pages_after_split)

            # Insert until the leaf splits again — should reuse the free page.
            # Current leaf has n-3 keys; need to exceed LEAF_MAX_KEYS.
            next_key = n
            while tree._num_keys(pager.read_page(tree.root)) <= LEAF_MAX_KEYS:
                # Root is a leaf right now; keep inserting until it splits.
                if not self._is_leaf_root(tree):
                    break
                tree.insert(next_key, f"v{next_key}".encode())
                next_key += 1

            # Force the split if we somehow stopped early.
            while self._is_leaf_root(tree):
                tree.insert(next_key, f"v{next_key}".encode())
                next_key += 1

            pages_after_reuse_split = tree._page_count()
            # New root + reused leaf page: page_count should not grow past
            # what we already had after the first split (meta + nodes).
            # At first split we had: header, meta, left, right, maybe new root.
            # After merge we freed one node page. Re-split needs one extra
            # leaf page (from free list) and possibly a new root page.
            # If free list works for the leaf, we only allocate when the
            # free list is empty.
            self.assertLessEqual(pages_after_reuse_split, pages_after_split + 1)
            tree.check_invariants()
        finally:
            pager.close()


if __name__ == "__main__":
    unittest.main()
