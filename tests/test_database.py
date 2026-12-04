"""
Tests for the SQL database layer built on the B+ tree.
"""

import os
import tempfile
import unittest

from pagedb_core.database import Database
from pagedb_core.errors import (
    ColumnCountError,
    DuplicateTableError,
    SQLSyntaxError,
    UnknownTableError,
    ValueTooLongError,
)


class TestDatabase(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self):
        # Remove main db and any per-table side files the engine may create.
        for name in os.listdir(os.path.dirname(self.path) or "."):
            full = os.path.join(os.path.dirname(self.path) or ".", name)
            base = os.path.basename(self.path)
            if name == base or name.startswith(base + "."):
                try:
                    os.remove(full)
                except OSError:
                    pass
        if os.path.exists(self.path):
            os.remove(self.path)

    # ------------------------------------------------------------------
    # CREATE / INSERT / SELECT *
    # ------------------------------------------------------------------

    def test_create_insert_select_all(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")

            result = db.execute("SELECT * FROM users")
            self.assertEqual(result["columns"], ["id", "name"])
            self.assertEqual(result["rows"], [(1, "Alice"), (2, "Bob")])
        finally:
            db.close()

    def test_point_lookup_by_primary_key(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (10, 'Ada')")
            db.execute("INSERT INTO users VALUES (20, 'Grace')")

            result = db.execute("SELECT * FROM users WHERE id = 20")
            self.assertEqual(result["rows"], [(20, "Grace")])

            missing = db.execute("SELECT * FROM users WHERE id = 99")
            self.assertEqual(missing["rows"], [])
        finally:
            db.close()

    def test_point_lookup_by_non_key_column(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")

            result = db.execute("SELECT * FROM users WHERE name = 'Bob'")
            self.assertEqual(result["rows"], [(2, "Bob")])
        finally:
            db.close()

    def test_range_query_uses_primary_key(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, label TEXT)")
            for i in range(1, 8):
                db.execute(f"INSERT INTO items VALUES ({i}, 'n{i}')")

            result = db.execute(
                "SELECT * FROM items WHERE id >= 3 AND id <= 5"
            )
            self.assertEqual(
                result["rows"],
                [(3, "n3"), (4, "n4"), (5, "n5")],
            )
        finally:
            db.close()

    def test_multiple_columns(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE people (id INT, name TEXT, age INT)"
            )
            db.execute("INSERT INTO people VALUES (1, 'Ann', 25)")
            result = db.execute("SELECT * FROM people")
            self.assertEqual(result["columns"], ["id", "name", "age"])
            self.assertEqual(result["rows"], [(1, "Ann", 25)])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Persistence across close / reopen
    # ------------------------------------------------------------------

    def test_schema_and_data_survive_reopen(self):
        db = Database(self.path)
        db.execute("CREATE TABLE users (id INT, name TEXT)")
        db.execute("INSERT INTO users VALUES (1, 'Persistent')")
        db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users WHERE id = 1")
            self.assertEqual(result["rows"], [(1, "Persistent")])

            # Creating the same table again should still fail after reopen.
            with self.assertRaises(DuplicateTableError):
                db2.execute("CREATE TABLE users (id INT, name TEXT)")
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # Error cases
    # ------------------------------------------------------------------

    def test_syntax_error(self):
        db = Database(self.path)
        try:
            with self.assertRaises(SQLSyntaxError):
                db.execute("SELEC * FROM users")
        finally:
            db.close()

    def test_unknown_table(self):
        db = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db.execute("SELECT * FROM missing")
        finally:
            db.close()

    def test_duplicate_table(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            with self.assertRaises(DuplicateTableError):
                db.execute("CREATE TABLE users (id INT, name TEXT)")
        finally:
            db.close()

    def test_wrong_column_count(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            with self.assertRaises(ColumnCountError):
                db.execute("INSERT INTO users VALUES (1)")
            with self.assertRaises(ColumnCountError):
                db.execute("INSERT INTO users VALUES (1, 'A', 'extra')")
        finally:
            db.close()

    def test_value_too_long(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            # Packed row budget is MAX_VALUE_SIZE (1000); overhead is tag+len.
            from pagedb_core.rowcodec import MAX_TEXT_BYTES

            long_name = "x" * (MAX_TEXT_BYTES + 1)
            with self.assertRaises(ValueTooLongError):
                db.execute(f"INSERT INTO users VALUES (1, '{long_name}')")
        finally:
            db.close()

    def test_first_column_must_be_int(self):
        db = Database(self.path)
        try:
            with self.assertRaises(SQLSyntaxError):
                db.execute("CREATE TABLE bad (name TEXT, id INT)")
        finally:
            db.close()

    def test_insert_requires_int_primary_key(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            with self.assertRaises(SQLSyntaxError):
                db.execute("INSERT INTO users VALUES ('nope', 'Alice')")
        finally:
            db.close()
