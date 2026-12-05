"""
Tests for MAX_TXN_DIRTY_PAGES / TransactionTooLargeError.
"""

import os
import tempfile
import unittest

from pagedb_core.database import MAX_TXN_DIRTY_PAGES, Database
from pagedb_core.errors import TransactionTooLargeError
from pagedb_core.wal import wal_path_for


class TestTxnDirtyPageLimit(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)
        self.lock_path = self.path + "-lock"

    def tearDown(self):
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def test_default_limit_constant(self):
        self.assertEqual(MAX_TXN_DIRTY_PAGES, 2000)

    def test_transaction_under_limit_commits(self):
        """A small explicit transaction under the limit commits and reopens."""
        db = Database(self.path, max_txn_dirty_pages=50)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            db.execute("COMMIT")

            result = db.execute("SELECT * FROM users")
            self.assertEqual(
                result["rows"],
                [(1, "Alice"), (2, "Bob"), (3, "Carol")],
            )
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(
                result["rows"],
                [(1, "Alice"), (2, "Bob"), (3, "Carol")],
            )
        finally:
            db2.close()

    def test_transaction_over_limit_rolls_back_and_raises(self):
        """
        Exceeding the dirty-page cap auto-rolls back and raises
        TransactionTooLargeError. Pre-BEGIN data is unchanged, including
        after reopen, and the database stays usable.
        """
        # max=1: the first INSERT dirties more than one page (leaf + catalog),
        # so the statement must trip the limit mid-write.
        db = Database(self.path, max_txn_dirty_pages=1)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")

            db.execute("BEGIN")
            with self.assertRaises(TransactionTooLargeError) as ctx:
                db.execute("INSERT INTO users VALUES (2, 'Bob')")

            msg = str(ctx.exception).lower()
            self.assertIn("smaller batches", msg)
            self.assertIn("1", str(ctx.exception))

            # Auto-rollback: no longer inside a transaction.
            self.assertFalse(db.pager.in_transaction)

            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice")])

            # Usable again: autocommit (no dirty-page cap) still works.
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice"), (3, "Carol")])
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice"), (3, "Carol")])
        finally:
            db2.close()

    def test_over_limit_data_matches_pre_begin_after_reopen(self):
        """After the error, reopen shows exactly the pre-BEGIN rows."""
        db = Database(self.path, max_txn_dirty_pages=2)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")

            db.execute("BEGIN")
            # Stay under the cap for a while, then force a leaf split that
            # needs extra dirty pages (new leaf / parents / header).
            with self.assertRaises(TransactionTooLargeError):
                for i in range(3, 400):
                    db.execute(
                        f"INSERT INTO users VALUES ({i}, 'row{i}')"
                    )

            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice"), (2, "Bob")])
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice"), (2, "Bob")])
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
