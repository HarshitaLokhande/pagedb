"""
Tests for ORDER BY, LIMIT, and aggregates (Day 18).

Covers: parsing, planner EXPLAIN hints (no sort vs SORT, row-count /
first-leaf / last-leaf shortcuts), executor results, and clear errors.
"""

import os
import tempfile
import unittest

from pagedb_core.database import Database
from pagedb_core.errors import SQLSyntaxError
from pagedb_core.executor import TableInfo
from pagedb_core.parser import (
    Aggregate,
    OrderBy,
    Select,
    parse,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    PK_FIRST,
    PK_LAST,
    PK_POINT_LOOKUP,
    PK_RANGE_SCAN,
    ROW_COUNT,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


class TestSqlFeatureTokenizer(unittest.TestCase):
    def test_order_by_limit_keywords(self):
        tokens = tokenize(
            "SELECT * FROM t ORDER BY id DESC LIMIT 3"
        )
        values = [t.value for t in tokens if t.kind == "KEYWORD"]
        self.assertEqual(
            values,
            ["SELECT", "FROM", "ORDER", "BY", "DESC", "LIMIT"],
        )

    def test_aggregate_keywords(self):
        tokens = tokenize("SELECT COUNT(*) FROM t")
        self.assertEqual(tokens[1], Token("KEYWORD", "COUNT"))
        self.assertEqual(tokens[2], Token("LPAREN", "("))
        self.assertEqual(tokens[3], Token("STAR", "*"))

        tokens = tokenize("SELECT MIN(id) FROM t")
        self.assertEqual(tokens[1], Token("KEYWORD", "MIN"))
        self.assertEqual(tokens[3], Token("IDENT", "id"))


class TestSqlFeatureParser(unittest.TestCase):
    def test_parse_order_by_asc_default(self):
        stmt = parse(tokenize("SELECT * FROM users ORDER BY name"))
        self.assertIsInstance(stmt, Select)
        self.assertEqual(stmt.order_by, OrderBy(column="name", direction="ASC"))
        self.assertIsNone(stmt.limit)
        self.assertIsNone(stmt.aggregate)

    def test_parse_order_by_desc_and_limit(self):
        stmt = parse(
            tokenize("SELECT * FROM users ORDER BY id DESC LIMIT 5")
        )
        self.assertEqual(stmt.order_by, OrderBy(column="id", direction="DESC"))
        self.assertEqual(stmt.limit, 5)

    def test_parse_limit_only(self):
        stmt = parse(tokenize("SELECT * FROM users LIMIT 2"))
        self.assertIsNone(stmt.order_by)
        self.assertEqual(stmt.limit, 2)

    def test_parse_where_order_limit(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id >= 1 AND id <= 10 "
                "ORDER BY id ASC LIMIT 3"
            )
        )
        self.assertIsNotNone(stmt.where)
        self.assertEqual(stmt.order_by.direction, "ASC")
        self.assertEqual(stmt.limit, 3)

    def test_parse_count_star(self):
        stmt = parse(tokenize("SELECT COUNT(*) FROM users"))
        self.assertEqual(
            stmt.aggregate, Aggregate(func="COUNT", column=None)
        )
        self.assertIsNone(stmt.where)

    def test_parse_min_max_with_where(self):
        stmt = parse(
            tokenize("SELECT MIN(id) FROM users WHERE name = 'A'")
        )
        self.assertEqual(stmt.aggregate, Aggregate(func="MIN", column="id"))
        self.assertIsNotNone(stmt.where)

        stmt = parse(tokenize("SELECT MAX(score) FROM users"))
        self.assertEqual(
            stmt.aggregate, Aggregate(func="MAX", column="score")
        )

    def test_negative_limit_raises(self):
        with self.assertRaises(SQLSyntaxError) as ctx:
            parse(tokenize("SELECT * FROM users LIMIT -1"))
        self.assertIn("LIMIT", str(ctx.exception).upper())

    def test_mix_aggregate_and_star_raises(self):
        with self.assertRaises(SQLSyntaxError) as ctx:
            parse(tokenize("SELECT COUNT(*), * FROM users"))
        self.assertIn("mix", str(ctx.exception).lower())

    def test_order_by_with_aggregate_raises(self):
        with self.assertRaises(SQLSyntaxError) as ctx:
            parse(
                tokenize("SELECT COUNT(*) FROM users ORDER BY id")
            )
        msg = str(ctx.exception).lower()
        self.assertTrue("order" in msg or "aggregate" in msg)


class TestSqlFeaturePlanner(unittest.TestCase):
    def setUp(self):
        self.info = TableInfo(
            "users",
            [("id", "INT"), ("name", "TEXT"), ("score", "INT")],
            root_page=2,
            row_count=10,
        )
        self.tables = {"users": self.info}

    def test_order_by_pk_no_sort(self):
        stmt = parse(
            tokenize("SELECT * FROM users ORDER BY id DESC")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertFalse(plan.needs_sort)
        self.assertEqual(plan.order_by.column, "id")
        self.assertEqual(plan.order_by.direction, "DESC")
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Order: id DESC (no sort)", text)
        self.assertNotIn("SORT", text.split("Order:")[1])

    def test_order_by_non_key_needs_sort(self):
        stmt = parse(
            tokenize("SELECT * FROM users ORDER BY name ASC")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertTrue(plan.needs_sort)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Order: name ASC (SORT)", text)

    def test_limit_in_plan(self):
        stmt = parse(tokenize("SELECT * FROM users LIMIT 4"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.limit, 4)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Limit: 4", text)
        self.assertEqual(plan.estimated_rows, 4)  # min(10, 4)

    def test_count_star_no_where_uses_row_count(self):
        stmt = parse(tokenize("SELECT COUNT(*) FROM users"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, ROW_COUNT)
        self.assertEqual(plan.estimated_rows, 1)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Plan: ROW_COUNT on users", text)
        self.assertIn("Aggregate: COUNT(*)", text)

    def test_min_max_pk_no_where_uses_leaf_ends(self):
        stmt = parse(tokenize("SELECT MIN(id) FROM users"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_FIRST)
        self.assertIn("PK_FIRST", "\n".join(format_plan_lines(plan)))

        stmt = parse(tokenize("SELECT MAX(id) FROM users"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_LAST)

    def test_count_with_where_scans(self):
        stmt = parse(
            tokenize("SELECT COUNT(*) FROM users WHERE name = 'A'")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
        self.assertEqual(plan.aggregate.func, "COUNT")

    def test_min_non_key_scans(self):
        stmt = parse(tokenize("SELECT MIN(name) FROM users"))
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
        self.assertTrue(
            "scan" in "\n".join(format_plan_lines(plan)).lower()
            or plan.aggregate.func == "MIN"
        )

    def test_unknown_order_column_raises(self):
        stmt = parse(
            tokenize("SELECT * FROM users ORDER BY missing")
        )
        with self.assertRaises(SQLSyntaxError) as ctx:
            plan_statement(stmt, self.tables)
        self.assertIn("Unknown column", str(ctx.exception))

    def test_unknown_aggregate_column_raises(self):
        stmt = parse(tokenize("SELECT MIN(nope) FROM users"))
        with self.assertRaises(SQLSyntaxError) as ctx:
            plan_statement(stmt, self.tables)
        self.assertIn("Unknown column", str(ctx.exception))


class TestSqlFeatureExecution(unittest.TestCase):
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
        db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        rows = [
            (3, "Carol", 30),
            (1, "Alice", 50),
            (2, "Bob", 40),
            (4, "Dave", 20),
        ]
        for row in rows:
            db.execute(
                f"INSERT INTO users VALUES ({row[0]}, '{row[1]}', {row[2]})"
            )

    def test_order_by_pk_asc_and_desc(self):
        db = Database(self.path)
        try:
            self._seed(db)
            asc = db.execute("SELECT * FROM users ORDER BY id ASC")
            self.assertEqual([r[0] for r in asc["rows"]], [1, 2, 3, 4])

            desc = db.execute("SELECT * FROM users ORDER BY id DESC")
            self.assertEqual([r[0] for r in desc["rows"]], [4, 3, 2, 1])
        finally:
            db.close()

    def test_order_by_non_key(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute(
                "SELECT * FROM users ORDER BY name ASC"
            )
            self.assertEqual(
                [r[1] for r in result["rows"]],
                ["Alice", "Bob", "Carol", "Dave"],
            )
            result = db.execute(
                "SELECT * FROM users ORDER BY score DESC"
            )
            self.assertEqual(
                [r[2] for r in result["rows"]],
                [50, 40, 30, 20],
            )
        finally:
            db.close()

    def test_limit(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute(
                "SELECT * FROM users ORDER BY id ASC LIMIT 2"
            )
            self.assertEqual(result["rows"], [(1, "Alice", 50), (2, "Bob", 40)])

            result = db.execute("SELECT * FROM users LIMIT 0")
            self.assertEqual(result["rows"], [])
        finally:
            db.close()

    def test_count_star_uses_catalog(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute("SELECT COUNT(*) FROM users")
            self.assertEqual(result["columns"], ["COUNT(*)"])
            self.assertEqual(result["rows"], [(4,)])

            explain = db.execute("EXPLAIN SELECT COUNT(*) FROM users")
            text = "\n".join(explain["lines"])
            self.assertIn("ROW_COUNT", text)
        finally:
            db.close()

    def test_count_with_where(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute(
                "SELECT COUNT(*) FROM users WHERE name = 'Bob'"
            )
            self.assertEqual(result["rows"], [(1,)])

            result = db.execute(
                "SELECT COUNT(*) FROM users WHERE id >= 2 AND id <= 4"
            )
            self.assertEqual(result["rows"], [(3,)])
        finally:
            db.close()

    def test_min_max_pk_leaf_ends(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute("SELECT MIN(id) FROM users")
            self.assertEqual(result["columns"], ["MIN(id)"])
            self.assertEqual(result["rows"], [(1,)])

            result = db.execute("SELECT MAX(id) FROM users")
            self.assertEqual(result["rows"], [(4,)])

            explain_min = "\n".join(
                db.execute("EXPLAIN SELECT MIN(id) FROM users")["lines"]
            )
            explain_max = "\n".join(
                db.execute("EXPLAIN SELECT MAX(id) FROM users")["lines"]
            )
            self.assertIn("PK_FIRST", explain_min)
            self.assertIn("PK_LAST", explain_max)
        finally:
            db.close()

    def test_min_max_non_key_and_with_where(self):
        db = Database(self.path)
        try:
            self._seed(db)
            result = db.execute("SELECT MIN(name) FROM users")
            self.assertEqual(result["rows"], [("Alice",)])

            result = db.execute("SELECT MAX(score) FROM users")
            self.assertEqual(result["rows"], [(50,)])

            result = db.execute(
                "SELECT MIN(score) FROM users WHERE id >= 2 AND id <= 3"
            )
            self.assertEqual(result["rows"], [(30,)])
        finally:
            db.close()

    def test_empty_table_aggregates(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE empty (id INT, name TEXT)"
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM empty")["rows"],
                [(0,)],
            )
            self.assertEqual(
                db.execute("SELECT MIN(id) FROM empty")["rows"],
                [],
            )
            self.assertEqual(
                db.execute("SELECT MAX(name) FROM empty")["rows"],
                [],
            )
        finally:
            db.close()

    def test_explain_sort_vs_no_sort_integration(self):
        db = Database(self.path)
        try:
            self._seed(db)
            no_sort = "\n".join(
                db.execute(
                    "EXPLAIN SELECT * FROM users ORDER BY id DESC LIMIT 2"
                )["lines"]
            )
            self.assertIn("Order: id DESC (no sort)", no_sort)
            self.assertIn("Limit: 2", no_sort)

            needs_sort = "\n".join(
                db.execute(
                    "EXPLAIN SELECT * FROM users ORDER BY name"
                )["lines"]
            )
            self.assertIn("Order: name ASC (SORT)", needs_sort)
        finally:
            db.close()

    def test_unknown_column_errors_are_clear(self):
        db = Database(self.path)
        try:
            self._seed(db)
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("SELECT * FROM users ORDER BY ghost")
            self.assertIn("Unknown column", str(ctx.exception))

            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("SELECT MAX(ghost) FROM users")
            self.assertIn("Unknown column", str(ctx.exception))
        finally:
            db.close()
