"""
Tests for the query planner, EXPLAIN, and per-table row counts (Day 12).

Covers: plan choice for each query shape, EXPLAIN text and side-effect
safety, catalog row counts after insert/delete/rollback/reopen, and CLI
formatting of EXPLAIN results.
"""

import os
import tempfile
import unittest

from pagedb_core.cli import format_result, run_statement
from pagedb_core.database import Database
from pagedb_core.executor import TableInfo
from pagedb_core.parser import (
    Delete,
    EqualWhere,
    Explain,
    RangeWhere,
    Select,
    Update,
    parse,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    PK_POINT_LOOKUP,
    PK_RANGE_SCAN,
    Plan,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


class TestExplainTokenizerParser(unittest.TestCase):
    """Tokenizer and parser recognize EXPLAIN wrapping a data statement."""

    def test_tokenize_explain(self):
        tokens = tokenize("EXPLAIN SELECT * FROM users WHERE id = 1")
        self.assertEqual(tokens[0], Token("KEYWORD", "EXPLAIN"))
        self.assertEqual(tokens[1], Token("KEYWORD", "SELECT"))

    def test_parse_explain_select(self):
        stmt = parse(
            tokenize("EXPLAIN SELECT * FROM users WHERE id = 5")
        )
        self.assertIsInstance(stmt, Explain)
        self.assertIsInstance(stmt.statement, Select)
        self.assertEqual(stmt.statement.table, "users")
        self.assertIsInstance(stmt.statement.where, EqualWhere)

    def test_parse_explain_update(self):
        stmt = parse(
            tokenize(
                "EXPLAIN UPDATE users SET name = 'X' WHERE id = 1"
            )
        )
        self.assertIsInstance(stmt, Explain)
        self.assertIsInstance(stmt.statement, Update)

    def test_parse_explain_delete(self):
        stmt = parse(
            tokenize("EXPLAIN DELETE FROM users WHERE id = 1")
        )
        self.assertIsInstance(stmt, Explain)
        self.assertIsInstance(stmt.statement, Delete)

    def test_explain_only_allows_select_update_delete(self):
        with self.assertRaises(Exception):
            parse(tokenize("EXPLAIN INSERT INTO users VALUES (1, 'A')"))


class TestPlanChoice(unittest.TestCase):
    """Rule-based planner picks the right access method for each shape."""

    def setUp(self):
        # Fake table: id INT PK, name TEXT, with 10 rows tracked.
        self.info = TableInfo(
            "users",
            [("id", "INT"), ("name", "TEXT")],
            root_page=2,
            row_count=10,
        )
        self.tables = {"users": self.info}

    def test_select_pk_equality_is_point_lookup(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE id = 5"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_POINT_LOOKUP)
        self.assertEqual(plan.table, "users")
        self.assertEqual(plan.estimated_rows, 1)
        self.assertIsInstance(plan.condition, EqualWhere)

    def test_select_pk_range_is_range_scan(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE id >= 100 AND id <= 200")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        # Window width 101, but capped at table row_count (10).
        self.assertEqual(plan.estimated_rows, 10)
        self.assertIsInstance(plan.condition, RangeWhere)

    def test_open_upper_bound_range_estimate(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE id >= 2"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.estimated_rows, 5)  # row_count // 2

    def test_open_lower_bound_range_estimate(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE id <= 5"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.estimated_rows, 5)  # row_count // 2

    def test_bounded_range_estimate(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE id >= 2 AND id <= 4")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.estimated_rows, 3)  # 4 - 2 + 1

    def test_range_wider_than_table_capped(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE id >= 1 AND id <= 1000")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.estimated_rows, 10)  # capped at row_count

    def test_select_no_where_is_full_scan(self):
        stmt = parse(tokenize("SELECT * FROM users"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
        self.assertIsNone(plan.condition)
        self.assertEqual(plan.estimated_rows, 10)

    def test_select_non_key_equality_is_full_scan(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE name = 'Alice'")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
        self.assertEqual(plan.estimated_rows, 10)

    def test_update_pk_equality_is_point_lookup(self):
        stmt = parse(
            tokenize("UPDATE users SET name = 'Z' WHERE id = 3")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_POINT_LOOKUP)
        self.assertEqual(plan.estimated_rows, 1)

    def test_update_non_key_is_full_scan(self):
        stmt = parse(
            tokenize("UPDATE users SET name = 'Z' WHERE name = 'Bob'")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)

    def test_delete_pk_range_is_range_scan(self):
        stmt = parse(
            tokenize("DELETE FROM users WHERE id >= 2 AND id <= 4")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.estimated_rows, 3)

    def test_delete_non_key_is_full_scan(self):
        stmt = parse(
            tokenize("DELETE FROM users WHERE name = 'Eve'")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
        self.assertEqual(plan.estimated_rows, 10)


class TestFormatPlanLines(unittest.TestCase):
    """Readable EXPLAIN text matches the documented shape."""

    def test_range_scan_lines(self):
        plan = Plan(
            access_method=PK_RANGE_SCAN,
            table="users",
            condition=RangeWhere(column="id", low=100, high=200),
            estimated_rows=101,
        )
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Plan: PK_RANGE_SCAN on users", text)
        self.assertIn("Condition: id >= 100 AND id <= 200", text)
        self.assertIn("Estimated rows: ~101", text)

    def test_point_lookup_lines(self):
        plan = Plan(
            access_method=PK_POINT_LOOKUP,
            table="users",
            condition=EqualWhere(column="id", value=5),
            estimated_rows=1,
        )
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Plan: PK_POINT_LOOKUP on users", text)
        self.assertIn("Condition: id = 5", text)
        self.assertIn("Estimated rows: ~1", text)

    def test_full_scan_no_where_lines(self):
        plan = Plan(
            access_method=FULL_TABLE_SCAN,
            table="users",
            condition=None,
            estimated_rows=42,
        )
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Plan: FULL_TABLE_SCAN on users", text)
        self.assertIn("Condition:", text)
        self.assertIn("Estimated rows: ~42", text)


class TestExplainIntegration(unittest.TestCase):
    """EXPLAIN through Database.execute — text, no side effects."""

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

    def _seed(self, db: Database) -> None:
        db.execute("CREATE TABLE users (id INT, name TEXT)")
        for i, name in enumerate(
            ["Alice", "Bob", "Carol", "Dave", "Eve"], start=1
        ):
            db.execute(f"INSERT INTO users VALUES ({i}, '{name}')")

    def test_explain_select_range_output(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute(
                "EXPLAIN SELECT * FROM users WHERE id >= 100 AND id <= 200"
            )
            self.assertEqual(result.get("action"), "explain")
            text = "\n".join(result["lines"])
            self.assertIn("Plan: PK_RANGE_SCAN on users", text)
            self.assertIn("Condition: id >= 100 AND id <= 200", text)
            # Width 101 exceeds the 5-row table → capped at row_count.
            self.assertIn("Estimated rows: ~5", text)
        finally:
            db.close()

    def test_explain_does_not_change_data(self):
        db = Database(self.path)
        try:
            self._seed(db)
            before = db.execute("SELECT * FROM users")
            db.execute("EXPLAIN DELETE FROM users WHERE id = 1")
            db.execute(
                "EXPLAIN UPDATE users SET name = 'X' WHERE id = 2"
            )
            db.execute("EXPLAIN SELECT * FROM users WHERE id = 3")
            after = db.execute("SELECT * FROM users")
            self.assertEqual(before["rows"], after["rows"])
            # Still five rows in the catalog count as well.
            self.assertEqual(db.tables["users"].row_count, 5)
        finally:
            db.close()

    def test_explain_uses_real_table_size_for_full_scan(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute(
                "EXPLAIN SELECT * FROM users WHERE name = 'Bob'"
            )
            text = "\n".join(result["lines"])
            self.assertIn("Plan: FULL_TABLE_SCAN on users", text)
            self.assertIn("Estimated rows: ~5", text)
        finally:
            db.close()

    def test_cli_prints_explain_lines(self):
        result = {
            "ok": True,
            "action": "explain",
            "lines": [
                "Plan: PK_POINT_LOOKUP on users",
                "Condition: id = 1",
                "Estimated rows: ~1",
            ],
        }
        text = format_result(result)
        self.assertEqual(
            text,
            "Plan: PK_POINT_LOOKUP on users\n"
            "Condition: id = 1\n"
            "Estimated rows: ~1",
        )

    def test_run_statement_explain(self):
        db = Database(self.path)
        try:
            self._seed(db)
            text = run_statement(
                db, "EXPLAIN SELECT * FROM users WHERE id = 2;"
            )
            self.assertIn("Plan: PK_POINT_LOOKUP on users", text)
            self.assertIn("Condition: id = 2", text)
            self.assertIn("Estimated rows: ~1", text)
        finally:
            db.close()


class TestRowCountCatalog(unittest.TestCase):
    """Per-table row counts stay correct across mutations and reopen."""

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

    def test_row_count_after_insert_and_delete(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            self.assertEqual(db.tables["users"].row_count, 0)

            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            self.assertEqual(db.tables["users"].row_count, 3)

            db.execute("DELETE FROM users WHERE id = 2")
            self.assertEqual(db.tables["users"].row_count, 2)

            db.execute("DELETE FROM users WHERE id >= 1 AND id <= 3")
            self.assertEqual(db.tables["users"].row_count, 0)
        finally:
            db.close()

    def test_row_count_survives_reopen(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            db.execute("DELETE FROM users WHERE id = 1")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            self.assertEqual(db2.tables["users"].row_count, 2)
            result = db2.execute("EXPLAIN SELECT * FROM users")
            self.assertIn("Estimated rows: ~2", "\n".join(result["lines"]))
        finally:
            db2.close()

    def test_row_count_restored_on_rollback(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            self.assertEqual(db.tables["users"].row_count, 2)

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (3, 'Carol')")
            db.execute("DELETE FROM users WHERE id = 1")
            self.assertEqual(db.tables["users"].row_count, 2)  # +1 -1
            db.execute("ROLLBACK")

            self.assertEqual(db.tables["users"].row_count, 2)
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(len(rows), 2)
        finally:
            db.close()

    def test_replace_insert_does_not_inflate_count(self):
        """INSERT of an existing PK replaces the value; count stays put."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (1, 'Ada')")
            self.assertEqual(db.tables["users"].row_count, 1)
            rows = db.execute("SELECT * FROM users WHERE id = 1")["rows"]
            self.assertEqual(rows, [(1, "Ada")])
        finally:
            db.close()
