"""
Secondary indexes in the query planner / executor (Day 20).

Covers: INDEX_LOOKUP plan choice for SELECT / UPDATE / DELETE, EXPLAIN
text, results identical with and without an index, residual AND filters,
PK winning over an index, rollback / reopen, hash-collision safety, and
a large with/without-index comparison marked slow.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

import pytest

from pagedb_core.database import Database
from pagedb_core.executor import IndexInfo, TableInfo
from pagedb_core.file_lock import lock_path_for
from pagedb_core.parser import (
    AndWhere,
    Delete,
    EqualWhere,
    Select,
    Update,
    parse,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    INDEX_LOOKUP,
    PK_POINT_LOOKUP,
    Plan,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import tokenize
from pagedb_core.wal import wal_path_for


class TestAndWhereParser(unittest.TestCase):
    """WHERE col = v AND other = w parses as AndWhere."""

    def test_parse_and_equalities(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE name = 'Alice' AND age = 30"
            )
        )
        self.assertIsInstance(stmt, Select)
        self.assertIsInstance(stmt.where, AndWhere)
        assert isinstance(stmt.where, AndWhere)
        self.assertEqual(len(stmt.where.conditions), 2)
        self.assertEqual(stmt.where.conditions[0].column, "name")
        self.assertEqual(stmt.where.conditions[0].value, "Alice")
        self.assertEqual(stmt.where.conditions[1].column, "age")
        self.assertEqual(stmt.where.conditions[1].value, 30)

    def test_single_equality_still_equal_where(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE name = 'Alice'"))
        self.assertIsInstance(stmt.where, EqualWhere)


class TestIndexPlanChoice(unittest.TestCase):
    """Planner picks INDEX_LOOKUP when a matching secondary index exists."""

    def setUp(self):
        self.info = TableInfo(
            "users",
            [("id", "INT"), ("name", "TEXT"), ("age", "INT")],
            root_page=2,
            row_count=100,
        )
        self.tables = {"users": self.info}
        self.indexes = {
            "idx_name": IndexInfo("idx_name", "users", "name", root_page=5),
        }

    def test_select_indexed_equality_is_index_lookup(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE name = 'Alice'"))
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, INDEX_LOOKUP)
        self.assertEqual(plan.index_name, "idx_name")
        self.assertEqual(plan.table, "users")
        self.assertIsInstance(plan.condition, EqualWhere)
        # Estimate: max(1, row_count // 10) when row_count > 0.
        self.assertEqual(plan.estimated_rows, 10)

    def test_update_indexed_equality_is_index_lookup(self):
        stmt = parse(
            tokenize("UPDATE users SET age = 99 WHERE name = 'Bob'")
        )
        self.assertIsInstance(stmt, Update)
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, INDEX_LOOKUP)
        self.assertEqual(plan.index_name, "idx_name")

    def test_delete_indexed_equality_is_index_lookup(self):
        stmt = parse(tokenize("DELETE FROM users WHERE name = 'Eve'"))
        self.assertIsInstance(stmt, Delete)
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, INDEX_LOOKUP)
        self.assertEqual(plan.index_name, "idx_name")

    def test_without_index_still_full_scan(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE name = 'Alice'"))
        plan = plan_statement(stmt, self.tables, {})
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)

    def test_pk_wins_over_index(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE id = 1 AND name = 'Alice'")
        )
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, PK_POINT_LOOKUP)
        self.assertIsNone(plan.index_name)
        self.assertEqual(len(plan.filters), 1)
        self.assertEqual(plan.filters[0].column, "name")

    def test_index_plus_residual_filter(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE name = 'Alice' AND age = 30"
            )
        )
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, INDEX_LOOKUP)
        self.assertEqual(plan.index_name, "idx_name")
        self.assertEqual(plan.condition.column, "name")
        self.assertEqual(len(plan.filters), 1)
        self.assertEqual(plan.filters[0].column, "age")
        self.assertEqual(plan.filters[0].value, 30)

    def test_format_index_lookup_lines(self):
        plan = Plan(
            access_method=INDEX_LOOKUP,
            table="users",
            condition=EqualWhere(column="name", value="Alice"),
            estimated_rows=10,
            index_name="idx_name",
        )
        text = "\n".join(format_plan_lines(plan))
        self.assertIn(
            "Plan: INDEX_LOOKUP on users using idx_name", text
        )
        self.assertIn("Condition: name = 'Alice'", text)
        self.assertIn("Estimated rows: ~10", text)


class TestIndexPlannerIntegration(unittest.TestCase):
    """End-to-end: EXPLAIN, results, UPDATE/DELETE, txn, reopen, collisions."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)
        self.lock_path = lock_path_for(self.path)

    def tearDown(self) -> None:
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _seed(self, db: Database) -> None:
        db.execute(
            "CREATE TABLE users (id INT, name TEXT, age INT)"
        )
        rows = [
            (1, "Alice", 30),
            (2, "Bob", 25),
            (3, "Alice", 40),
            (4, "Carol", 30),
            (5, "Dave", 25),
        ]
        for i, name, age in rows:
            db.execute(
                f"INSERT INTO users VALUES ({i}, '{name}', {age})"
            )

    def test_explain_index_lookup_text(self):
        db = Database(self.path)
        try:
            self._seed(db)
            db.execute("CREATE INDEX idx_name ON users (name)")
            result = db.execute(
                "EXPLAIN SELECT * FROM users WHERE name = 'Alice'"
            )
            self.assertEqual(result.get("action"), "explain")
            text = "\n".join(result["lines"])
            self.assertIn(
                "Plan: INDEX_LOOKUP on users using idx_name", text
            )
            self.assertIn("Condition: name = 'Alice'", text)
            self.assertIn("Estimated rows:", text)
            plan = result["plan"]
            self.assertEqual(plan.access_method, INDEX_LOOKUP)
            self.assertEqual(plan.index_name, "idx_name")
        finally:
            db.close()

    def test_select_results_match_full_scan(self):
        db = Database(self.path)
        try:
            self._seed(db)
            without = db.execute(
                "SELECT * FROM users WHERE name = 'Alice'"
            )["rows"]
            db.execute("CREATE INDEX idx_name ON users (name)")
            explain = db.execute(
                "EXPLAIN SELECT * FROM users WHERE name = 'Alice'"
            )
            self.assertEqual(
                explain["plan"].access_method, INDEX_LOOKUP
            )
            with_idx = db.execute(
                "SELECT * FROM users WHERE name = 'Alice'"
            )["rows"]
            self.assertEqual(sorted(without), sorted(with_idx))
            self.assertEqual(sorted(with_idx), [(1, "Alice", 30), (3, "Alice", 40)])
        finally:
            db.close()

    def test_and_filter_uses_index_then_residual(self):
        db = Database(self.path)
        try:
            self._seed(db)
            without = db.execute(
                "SELECT * FROM users WHERE name = 'Alice' AND age = 30"
            )["rows"]
            db.execute("CREATE INDEX idx_name ON users (name)")
            plan = db.execute(
                "EXPLAIN SELECT * FROM users "
                "WHERE name = 'Alice' AND age = 30"
            )["plan"]
            self.assertEqual(plan.access_method, INDEX_LOOKUP)
            self.assertEqual(len(plan.filters), 1)
            with_idx = db.execute(
                "SELECT * FROM users WHERE name = 'Alice' AND age = 30"
            )["rows"]
            self.assertEqual(without, with_idx)
            self.assertEqual(with_idx, [(1, "Alice", 30)])
        finally:
            db.close()

    def test_update_via_index(self):
        db = Database(self.path)
        try:
            self._seed(db)
            db.execute("CREATE INDEX idx_name ON users (name)")
            result = db.execute(
                "UPDATE users SET age = 99 WHERE name = 'Bob'"
            )
            self.assertEqual(result["rowcount"], 1)
            rows = db.execute(
                "SELECT * FROM users WHERE name = 'Bob'"
            )["rows"]
            self.assertEqual(rows, [(2, "Bob", 99)])
            # Index still finds the row after a non-indexed column change.
            self.assertEqual(
                db.execute(
                    "EXPLAIN SELECT * FROM users WHERE name = 'Bob'"
                )["plan"].access_method,
                INDEX_LOOKUP,
            )
        finally:
            db.close()

    def test_delete_via_index(self):
        db = Database(self.path)
        try:
            self._seed(db)
            db.execute("CREATE INDEX idx_name ON users (name)")
            result = db.execute(
                "DELETE FROM users WHERE name = 'Alice'"
            )
            self.assertEqual(result["rowcount"], 2)
            rows = db.execute(
                "SELECT * FROM users WHERE name = 'Alice'"
            )["rows"]
            self.assertEqual(rows, [])
            remaining = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(len(remaining), 3)
        finally:
            db.close()

    def test_rollback_index_lookup_path(self):
        db = Database(self.path)
        try:
            self._seed(db)
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("BEGIN")
            db.execute("DELETE FROM users WHERE name = 'Bob'")
            db.execute(
                "UPDATE users SET age = 1 WHERE name = 'Carol'"
            )
            mid = db.execute(
                "SELECT * FROM users WHERE name = 'Bob'"
            )["rows"]
            self.assertEqual(mid, [])
            db.execute("ROLLBACK")
            after = db.execute(
                "SELECT * FROM users WHERE name = 'Bob'"
            )["rows"]
            self.assertEqual(after, [(2, "Bob", 25)])
            carol = db.execute(
                "SELECT * FROM users WHERE name = 'Carol'"
            )["rows"]
            self.assertEqual(carol, [(4, "Carol", 30)])
        finally:
            db.close()

    def test_reopen_still_uses_index(self):
        db = Database(self.path)
        try:
            self._seed(db)
            db.execute("CREATE INDEX idx_name ON users (name)")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            plan = db2.execute(
                "EXPLAIN SELECT * FROM users WHERE name = 'Alice'"
            )["plan"]
            self.assertEqual(plan.access_method, INDEX_LOOKUP)
            rows = db2.execute(
                "SELECT * FROM users WHERE name = 'Alice'"
            )["rows"]
            self.assertEqual(
                sorted(rows),
                [(1, "Alice", 30), (3, "Alice", 40)],
            )
        finally:
            db2.close()

    def test_hash_collision_never_returns_wrong_rows(self):
        """
        Force every column value into the same hash bucket.  INDEX_LOOKUP
        must still re-check the real column and never return Bob for Alice.
        """
        db = Database(self.path)
        try:
            with mock.patch(
                "pagedb_core.indexutil.hash31", return_value=0
            ):
                db.execute("CREATE TABLE users (id INT, name TEXT)")
                db.execute("CREATE INDEX idx_name ON users (name)")
                db.execute("INSERT INTO users VALUES (1, 'Alice')")
                db.execute("INSERT INTO users VALUES (2, 'Bob')")
                db.execute("INSERT INTO users VALUES (3, 'Carol')")

                # All three share the same hash bucket.
                candidates = db.index_lookup("idx_name", "Alice")
                self.assertEqual(sorted(candidates), [1, 2, 3])

                plan = db.execute(
                    "EXPLAIN SELECT * FROM users WHERE name = 'Alice'"
                )["plan"]
                self.assertEqual(plan.access_method, INDEX_LOOKUP)

                rows = db.execute(
                    "SELECT * FROM users WHERE name = 'Alice'"
                )["rows"]
                self.assertEqual(rows, [(1, "Alice")])

                updated = db.execute(
                    "UPDATE users SET name = 'Alicia' WHERE name = 'Bob'"
                )
                self.assertEqual(updated["rowcount"], 1)
                self.assertEqual(
                    db.execute(
                        "SELECT * FROM users WHERE name = 'Bob'"
                    )["rows"],
                    [],
                )
                self.assertEqual(
                    db.execute(
                        "SELECT * FROM users WHERE name = 'Alicia'"
                    )["rows"],
                    [(2, "Alicia")],
                )
        finally:
            db.close()

    @pytest.mark.slow
    def test_large_results_match_with_and_without_index(self):
        """Compare many lookups against a full scan; marked slow (>5s)."""
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE users (id INT, name TEXT, score INT)"
            )
            db.execute("BEGIN")
            for i in range(1, 3001):
                name = f"u{i % 50}"
                db.execute(
                    f"INSERT INTO users VALUES ({i}, '{name}', {i % 7})"
                )
            db.execute("COMMIT")

            targets = [f"u{k}" for k in range(0, 50, 5)]
            without: dict[str, list] = {}
            for name in targets:
                without[name] = db.execute(
                    f"SELECT * FROM users WHERE name = '{name}'"
                )["rows"]

            db.execute("CREATE INDEX idx_name ON users (name)")
            for name in targets:
                plan = db.execute(
                    f"EXPLAIN SELECT * FROM users WHERE name = '{name}'"
                )["plan"]
                self.assertEqual(plan.access_method, INDEX_LOOKUP)
                got = db.execute(
                    f"SELECT * FROM users WHERE name = '{name}'"
                )["rows"]
                self.assertEqual(sorted(got), sorted(without[name]))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
