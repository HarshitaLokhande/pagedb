"""
Tests for SQL DELETE and UPDATE (Day 9).

Covers delete/update by key, range, and non-key column; missing rows;
primary-key update errors; type/length checks; rollback; crash/reopen;
and SELECT correctness afterwards.
"""

import os
import tempfile
import unittest

from pagedb_core.database import Database
from pagedb_core.errors import SQLSyntaxError, ValueTooLongError
from pagedb_core.parser import (
    Delete,
    EqualWhere,
    RangeWhere,
    Update,
    parse,
)
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


class TestDeleteUpdateTokenizerParser(unittest.TestCase):
    """Tokenizer and parser recognize DELETE / UPDATE / SET."""

    def test_tokenize_delete_update_set(self):
        tokens = tokenize("DELETE FROM users WHERE id = 1")
        self.assertEqual(tokens[0], Token("KEYWORD", "DELETE"))
        self.assertEqual(tokens[1], Token("KEYWORD", "FROM"))

        tokens = tokenize("UPDATE users SET name = 'Ada' WHERE id = 1")
        self.assertEqual(tokens[0], Token("KEYWORD", "UPDATE"))
        self.assertEqual(tokens[2], Token("KEYWORD", "SET"))

    def test_parse_delete_by_key(self):
        stmt = parse(tokenize("DELETE FROM users WHERE id = 5"))
        self.assertIsInstance(stmt, Delete)
        self.assertEqual(stmt.table, "users")
        self.assertIsInstance(stmt.where, EqualWhere)
        self.assertEqual(stmt.where.column, "id")
        self.assertEqual(stmt.where.value, 5)

    def test_parse_delete_range(self):
        stmt = parse(
            tokenize("DELETE FROM users WHERE id >= 10 AND id <= 20")
        )
        self.assertIsInstance(stmt.where, RangeWhere)
        self.assertEqual(stmt.where.low, 10)
        self.assertEqual(stmt.where.high, 20)

    def test_parse_update_one_assignment(self):
        stmt = parse(
            tokenize("UPDATE users SET name = 'Zed' WHERE id = 1")
        )
        self.assertIsInstance(stmt, Update)
        self.assertEqual(stmt.table, "users")
        self.assertEqual(stmt.assignments, [("name", "Zed")])
        self.assertIsInstance(stmt.where, EqualWhere)

    def test_parse_update_multiple_assignments(self):
        stmt = parse(
            tokenize(
                "UPDATE people SET name = 'Ann', age = 26 WHERE id = 1"
            )
        )
        self.assertEqual(
            stmt.assignments, [("name", "Ann"), ("age", 26)]
        )


class TestDeleteUpdate(unittest.TestCase):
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

    def _seed_users(self, db: Database) -> None:
        db.execute("CREATE TABLE users (id INT, name TEXT)")
        db.execute("INSERT INTO users VALUES (1, 'Alice')")
        db.execute("INSERT INTO users VALUES (2, 'Bob')")
        db.execute("INSERT INTO users VALUES (3, 'Carol')")
        db.execute("INSERT INTO users VALUES (4, 'Dave')")
        db.execute("INSERT INTO users VALUES (5, 'Eve')")

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------

    def test_delete_by_primary_key(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute("DELETE FROM users WHERE id = 3")
            self.assertEqual(result["action"], "delete")
            self.assertEqual(result["rowcount"], 1)

            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(
                rows,
                [
                    (1, "Alice"),
                    (2, "Bob"),
                    (4, "Dave"),
                    (5, "Eve"),
                ],
            )
        finally:
            db.close()

    def test_delete_by_range(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute(
                "DELETE FROM users WHERE id >= 2 AND id <= 4"
            )
            self.assertEqual(result["rowcount"], 3)

            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice"), (5, "Eve")])
        finally:
            db.close()

    def test_delete_by_non_key_column(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            # Two rows named Bob would both go; here only one matches.
            db.execute("INSERT INTO users VALUES (6, 'Bob')")
            result = db.execute("DELETE FROM users WHERE name = 'Bob'")
            self.assertEqual(result["rowcount"], 2)

            names = [r[1] for r in db.execute("SELECT * FROM users")["rows"]]
            self.assertNotIn("Bob", names)
            self.assertEqual(len(names), 4)
        finally:
            db.close()

    def test_delete_missing_row_affects_zero(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute("DELETE FROM users WHERE id = 99")
            self.assertEqual(result["rowcount"], 0)

            result = db.execute("DELETE FROM users WHERE name = 'Nobody'")
            self.assertEqual(result["rowcount"], 0)

            self.assertEqual(
                len(db.execute("SELECT * FROM users")["rows"]), 5
            )
        finally:
            db.close()

    # ------------------------------------------------------------------
    # UPDATE
    # ------------------------------------------------------------------

    def test_update_one_row_by_key(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute(
                "UPDATE users SET name = 'Ada' WHERE id = 2"
            )
            self.assertEqual(result["action"], "update")
            self.assertEqual(result["rowcount"], 1)

            rows = db.execute("SELECT * FROM users WHERE id = 2")["rows"]
            self.assertEqual(rows, [(2, "Ada")])
        finally:
            db.close()

    def test_update_many_rows_by_range(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute(
                "UPDATE users SET name = 'X' WHERE id >= 2 AND id <= 4"
            )
            self.assertEqual(result["rowcount"], 3)

            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(
                rows,
                [
                    (1, "Alice"),
                    (2, "X"),
                    (3, "X"),
                    (4, "X"),
                    (5, "Eve"),
                ],
            )
        finally:
            db.close()

    def test_update_by_non_key_column(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute(
                "UPDATE users SET name = 'Bobby' WHERE name = 'Bob'"
            )
            self.assertEqual(result["rowcount"], 1)
            rows = db.execute(
                "SELECT * FROM users WHERE name = 'Bobby'"
            )["rows"]
            self.assertEqual(rows, [(2, "Bobby")])
        finally:
            db.close()

    def test_update_multiple_columns(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE people (id INT, name TEXT, age INT)"
            )
            db.execute("INSERT INTO people VALUES (1, 'Ann', 25)")
            db.execute("INSERT INTO people VALUES (2, 'Ben', 30)")

            result = db.execute(
                "UPDATE people SET name = 'Anna', age = 26 WHERE id = 1"
            )
            self.assertEqual(result["rowcount"], 1)
            rows = db.execute("SELECT * FROM people WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, "Anna", 26)])
        finally:
            db.close()

    def test_update_missing_row_affects_zero(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            result = db.execute(
                "UPDATE users SET name = 'Nope' WHERE id = 99"
            )
            self.assertEqual(result["rowcount"], 0)
        finally:
            db.close()

    def test_update_primary_key_raises(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("UPDATE users SET id = 99 WHERE id = 1")
            self.assertRegex(str(ctx.exception).lower(), r"primary.?key")
        finally:
            db.close()

    def test_update_type_error(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE people (id INT, name TEXT, age INT)"
            )
            db.execute("INSERT INTO people VALUES (1, 'Ann', 25)")
            with self.assertRaises(SQLSyntaxError):
                db.execute(
                    "UPDATE people SET age = 'old' WHERE id = 1"
                )
        finally:
            db.close()

    def test_update_value_too_long(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            from pagedb_core.rowcodec import MAX_TEXT_BYTES

            long_name = "x" * (MAX_TEXT_BYTES + 1)
            with self.assertRaises(ValueTooLongError):
                db.execute(
                    f"UPDATE users SET name = '{long_name}' WHERE id = 1"
                )
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Transactions: ROLLBACK restores rows
    # ------------------------------------------------------------------

    def test_rollback_restores_deleted_rows(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("BEGIN")
            result = db.execute(
                "DELETE FROM users WHERE id >= 2 AND id <= 4"
            )
            self.assertEqual(result["rowcount"], 3)
            # Visible inside the transaction.
            self.assertEqual(
                len(db.execute("SELECT * FROM users")["rows"]), 2
            )
            db.execute("ROLLBACK")

            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(
                rows,
                [
                    (1, "Alice"),
                    (2, "Bob"),
                    (3, "Carol"),
                    (4, "Dave"),
                    (5, "Eve"),
                ],
            )
        finally:
            db.close()

    def test_rollback_after_delete_merge_restores_all_rows(self):
        """
        Insert 2,000 rows, BEGIN, DELETE a wide range so B+ tree nodes
        merge (and pages are freed), then ROLLBACK.

        Every original row must come back with correct values,
        check_invariants must pass, and the same must hold after reopen.
        """
        n_rows = 2_000
        expected = [(i, f"row-{i}") for i in range(1, n_rows + 1)]

        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, name TEXT)")
            # Batch the setup inserts so the interesting part is merge+rollback.
            db.execute("BEGIN")
            for i, name in expected:
                db.execute(f"INSERT INTO items VALUES ({i}, '{name}')")
            db.execute("COMMIT")

            db.execute("BEGIN")
            result = db.execute(
                "DELETE FROM items WHERE id >= 100 AND id <= 1900"
            )
            self.assertEqual(result["rowcount"], 1801)
            # Mid-transaction: only the edges remain.
            mid_rows = db.execute("SELECT * FROM items")["rows"]
            self.assertEqual(
                mid_rows,
                [(i, f"row-{i}") for i in range(1, 100)]
                + [(i, f"row-{i}") for i in range(1901, n_rows + 1)],
            )
            db.execute("ROLLBACK")

            rows = db.execute("SELECT * FROM items")["rows"]
            self.assertEqual(rows, expected)
            db.trees["items"].check_invariants()
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM items")["rows"]
            self.assertEqual(rows, expected)
            db2.trees["items"].check_invariants()
        finally:
            db2.close()

    def test_rollback_restores_updated_rows(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("BEGIN")
            db.execute("UPDATE users SET name = 'Zed' WHERE id = 1")
            self.assertEqual(
                db.execute("SELECT * FROM users WHERE id = 1")["rows"],
                [(1, "Zed")],
            )
            db.execute("ROLLBACK")

            self.assertEqual(
                db.execute("SELECT * FROM users WHERE id = 1")["rows"],
                [(1, "Alice")],
            )
        finally:
            db.close()

    def test_autocommit_delete_survives_reopen(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("DELETE FROM users WHERE id = 3")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            ids = [r[0] for r in db2.execute("SELECT * FROM users")["rows"]]
            self.assertNotIn(3, ids)
            self.assertEqual(len(ids), 4)
        finally:
            db2.close()

    def test_autocommit_update_survives_reopen(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("UPDATE users SET name = 'Ada' WHERE id = 2")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users WHERE id = 2")["rows"]
            self.assertEqual(rows, [(2, "Ada")])
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # Crash / reopen: uncommitted work discarded; committed kept
    # ------------------------------------------------------------------

    def test_crash_open_txn_discards_delete(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("BEGIN")
            db.execute("DELETE FROM users WHERE id = 1")
            # Crash without COMMIT.
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db2.close()

    def test_crash_open_txn_discards_update(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("BEGIN")
            db.execute("UPDATE users SET name = 'Zed' WHERE id = 1")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
        finally:
            db2.close()

    def test_commit_delete_then_reopen_select_correct(self):
        db = Database(self.path)
        try:
            self._seed_users(db)
            db.execute("BEGIN")
            db.execute("DELETE FROM users WHERE name = 'Bob'")
            db.execute("UPDATE users SET name = 'Carolyn' WHERE id = 3")
            db.execute("COMMIT")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users")["rows"]
            self.assertEqual(
                rows,
                [
                    (1, "Alice"),
                    (3, "Carolyn"),
                    (4, "Dave"),
                    (5, "Eve"),
                ],
            )
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
