"""
Tests for BEGIN / COMMIT / ROLLBACK transactions.
"""

import os
import tempfile
import unittest

from pagedb_core.database import Database
from pagedb_core.errors import TransactionError, UnknownTableError
from pagedb_core.parser import Begin, Commit, Rollback, parse
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


class TestTransactionSQL(unittest.TestCase):
    """Tokenizer and parser recognize BEGIN / COMMIT / ROLLBACK."""

    def test_tokenize_begin_commit_rollback(self):
        tokens = tokenize("BEGIN")
        self.assertEqual(tokens, [Token("KEYWORD", "BEGIN")])

        tokens = tokenize("COMMIT")
        self.assertEqual(tokens, [Token("KEYWORD", "COMMIT")])

        tokens = tokenize("ROLLBACK")
        self.assertEqual(tokens, [Token("KEYWORD", "ROLLBACK")])

    def test_parse_begin_commit_rollback(self):
        self.assertIsInstance(parse(tokenize("BEGIN")), Begin)
        self.assertIsInstance(parse(tokenize("COMMIT")), Commit)
        self.assertIsInstance(parse(tokenize("ROLLBACK")), Rollback)

    def test_keywords_case_insensitive(self):
        self.assertIsInstance(parse(tokenize("begin")), Begin)
        self.assertIsInstance(parse(tokenize("Commit")), Commit)
        self.assertIsInstance(parse(tokenize("rollBACK")), Rollback)


class TestTransactions(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)

    def tearDown(self):
        for p in (self.path, self.wal_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # Autocommit (old behavior) stays the same
    # ------------------------------------------------------------------

    def test_autocommit_outside_transaction_unchanged(self):
        """Without BEGIN, each INSERT commits on its own and survives reopen."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users WHERE id = 1")
            self.assertEqual(result["rows"], [(1, "Alice")])
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # COMMIT persists
    # ------------------------------------------------------------------

    def test_commit_persists_inserts(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("COMMIT")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice"), (2, "Bob")])
        finally:
            db2.close()

    def test_commit_persists_create_table(self):
        db = Database(self.path)
        try:
            db.execute("BEGIN")
            db.execute("CREATE TABLE items (id INT, label TEXT)")
            db.execute("INSERT INTO items VALUES (1, 'x')")
            db.execute("COMMIT")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM items")
            self.assertEqual(result["rows"], [(1, "x")])
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # ROLLBACK undoes changes
    # ------------------------------------------------------------------

    def test_rollback_undoes_inserts(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            db.execute("ROLLBACK")

            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice")])
        finally:
            db.close()

        # Survives reopen: only the pre-BEGIN row remains.
        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice")])
        finally:
            db2.close()

    def test_rollback_undoes_create_table(self):
        db = Database(self.path)
        try:
            db.execute("BEGIN")
            db.execute("CREATE TABLE temp (id INT, name TEXT)")
            db.execute("INSERT INTO temp VALUES (1, 'x')")
            db.execute("ROLLBACK")

            with self.assertRaises(UnknownTableError):
                db.execute("SELECT * FROM temp")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db2.execute("SELECT * FROM temp")
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # Reads see own uncommitted changes
    # ------------------------------------------------------------------

    def test_reads_see_own_uncommitted_changes(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")

            result = db.execute("SELECT * FROM users WHERE id = 1")
            self.assertEqual(result["rows"], [(1, "Alice")])

            # Still uncommitted — ROLLBACK should remove it.
            db.execute("ROLLBACK")
            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Nested / mismatched transaction commands
    # ------------------------------------------------------------------

    def test_nested_begin_raises(self):
        db = Database(self.path)
        try:
            db.execute("BEGIN")
            with self.assertRaises(TransactionError):
                db.execute("BEGIN")
            db.execute("ROLLBACK")
        finally:
            db.close()

    def test_commit_without_begin_raises(self):
        db = Database(self.path)
        try:
            with self.assertRaises(TransactionError):
                db.execute("COMMIT")
        finally:
            db.close()

    def test_rollback_without_begin_raises(self):
        db = Database(self.path)
        try:
            with self.assertRaises(TransactionError):
                db.execute("ROLLBACK")
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Crash with an open transaction is discarded
    # ------------------------------------------------------------------

    def test_crash_with_open_transaction_is_discarded(self):
        """
        Exit (or crash) without COMMIT: recovery must drop the work.

        No commit marker in the WAL means those page records are ignored.
        """
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            # Pretend the process died: close without COMMIT / ROLLBACK.
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users")
            self.assertEqual(result["rows"], [(1, "Alice")])
        finally:
            db2.close()

    def test_crash_open_transaction_create_table_discarded(self):
        db = Database(self.path)
        try:
            db.execute("BEGIN")
            db.execute("CREATE TABLE ghost (id INT, name TEXT)")
            db.execute("INSERT INTO ghost VALUES (1, 'x')")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db2.execute("SELECT * FROM ghost")
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
