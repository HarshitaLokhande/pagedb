"""
Tests for joins (Day 24): INNER / LEFT JOIN, aliases, qualified columns,
planner algorithms (INDEX_NESTED_LOOP / NESTED_LOOP / HASH_JOIN),
WHERE pushdown, GROUP BY / HAVING / ORDER BY / LIMIT on joined rows,
EXPLAIN shape, and a fixed-seed randomized check vs a Python reference.

Suites over 5 seconds are marked @pytest.mark.slow.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from collections import defaultdict
from random import Random

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import SQLSyntaxError
from pagedb_core.file_lock import lock_path_for
from pagedb_core.parser import (
    ColCompareWhere,
    JoinClause,
    Select,
    parse,
)
from pagedb_core.planner import (
    FORCE_JOIN_ALGORITHM,
    HASH_JOIN,
    INDEX_NESTED_LOOP,
    NESTED_LOOP,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import tokenize
from pagedb_core.wal import wal_path_for


def _cleanup(path: str) -> None:
    for p in (path, wal_path_for(path), lock_path_for(path)):
        try:
            os.remove(p)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Tokenizer / parser
# ---------------------------------------------------------------------------


class TestJoinParser(unittest.TestCase):
    def test_join_keywords_tokenize(self):
        values = [
            t.value
            for t in tokenize(
                "SELECT u.name FROM users u "
                "INNER JOIN orders o ON u.id = o.user_id"
            )
            if t.kind == "KEYWORD"
        ]
        self.assertIn("INNER", values)
        self.assertIn("JOIN", values)
        self.assertIn("ON", values)

    def test_dot_token_for_qualified_names(self):
        kinds = [t.kind for t in tokenize("SELECT u.name FROM users u")]
        self.assertIn("DOT", kinds)

    def test_inner_join_with_aliases(self):
        stmt = parse(
            tokenize(
                "SELECT u.name, o.amt FROM users u "
                "JOIN orders o ON u.id = o.user_id"
            )
        )
        self.assertIsInstance(stmt, Select)
        self.assertEqual(stmt.table, "users")
        self.assertEqual(stmt.table_alias, "u")
        self.assertEqual(len(stmt.joins), 1)
        j = stmt.joins[0]
        self.assertIsInstance(j, JoinClause)
        self.assertEqual(j.join_type, "INNER")
        self.assertEqual(j.table, "orders")
        self.assertEqual(j.alias, "o")
        self.assertIsInstance(j.on, ColCompareWhere)
        self.assertEqual(j.on.left, "u.id")
        self.assertEqual(j.on.op, "=")
        self.assertEqual(j.on.right, "o.user_id")

    def test_left_join_and_as_alias(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users AS u "
                "LEFT JOIN orders AS o ON u.id = o.user_id"
            )
        )
        self.assertEqual(stmt.table_alias, "u")
        self.assertEqual(stmt.joins[0].join_type, "LEFT")
        self.assertEqual(stmt.joins[0].alias, "o")

    def test_chained_joins_parse(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM a "
                "JOIN b ON a.id = b.a_id "
                "JOIN c ON b.id = c.b_id "
                "LEFT JOIN d ON c.id = d.c_id"
            )
        )
        self.assertEqual(len(stmt.joins), 3)
        self.assertEqual(stmt.joins[0].join_type, "INNER")
        self.assertEqual(stmt.joins[2].join_type, "LEFT")
        self.assertEqual(stmt.joins[2].table, "d")


# ---------------------------------------------------------------------------
# Planner / EXPLAIN
# ---------------------------------------------------------------------------


class TestJoinPlanner(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self._force_prev = FORCE_JOIN_ALGORITHM[0]

    def tearDown(self):
        FORCE_JOIN_ALGORITHM[0] = self._force_prev
        _cleanup(self.path)

    def _db(self) -> Database:
        db = Database(self.path)
        db.execute(
            "CREATE TABLE users (id INT, name TEXT, city TEXT)"
        )
        db.execute(
            "CREATE TABLE orders (id INT, user_id INT, amt INT)"
        )
        db.execute(
            "CREATE TABLE items (id INT, order_id INT, sku TEXT)"
        )
        return db

    def test_index_nested_loop_when_inner_pk(self):
        db = self._db()
        try:
            db.execute("INSERT INTO users VALUES (1, 'A', 'X')")
            db.execute("INSERT INTO orders VALUES (10, 1, 5)")
            # Join on orders.id (PK of inner) → INDEX_NESTED_LOOP
            plan = plan_statement(
                parse(
                    tokenize(
                        "SELECT * FROM users u "
                        "JOIN orders o ON o.id = u.id"
                    )
                ),
                db.tables,
                db.indexes,
            )
            self.assertTrue(plan.joins)
            self.assertEqual(plan.joins[0].algorithm, INDEX_NESTED_LOOP)
            text = "\n".join(format_plan_lines(plan))
            self.assertIn(INDEX_NESTED_LOOP, text)
            self.assertIn("Join order:", text)
            self.assertIn("FULL_TABLE_SCAN", text)
        finally:
            db.close()

    def test_index_nested_loop_secondary_index(self):
        db = self._db()
        try:
            db.execute("CREATE INDEX idx_uid ON orders (user_id)")
            db.execute("INSERT INTO users VALUES (1, 'A', 'X')")
            db.execute("INSERT INTO orders VALUES (10, 1, 5)")
            plan = plan_statement(
                parse(
                    tokenize(
                        "SELECT * FROM users u "
                        "JOIN orders o ON u.id = o.user_id"
                    )
                ),
                db.tables,
                db.indexes,
            )
            self.assertEqual(plan.joins[0].algorithm, INDEX_NESTED_LOOP)
            text = "\n".join(format_plan_lines(plan))
            self.assertIn("idx_uid", text)
        finally:
            db.close()

    def test_hash_join_equality_no_index(self):
        db = self._db()
        try:
            db.execute("INSERT INTO users VALUES (1, 'A', 'X')")
            db.execute("INSERT INTO orders VALUES (10, 1, 5)")
            plan = plan_statement(
                parse(
                    tokenize(
                        "SELECT * FROM users u "
                        "JOIN orders o ON u.id = o.user_id"
                    )
                ),
                db.tables,
                db.indexes,
            )
            self.assertEqual(plan.joins[0].algorithm, HASH_JOIN)
            text = "\n".join(format_plan_lines(plan))
            self.assertIn(HASH_JOIN, text)
        finally:
            db.close()

    def test_nested_loop_non_equality(self):
        db = self._db()
        try:
            db.execute("INSERT INTO users VALUES (1, 'A', 'X')")
            db.execute("INSERT INTO orders VALUES (10, 1, 5)")
            plan = plan_statement(
                parse(
                    tokenize(
                        "SELECT * FROM users u "
                        "JOIN orders o ON u.id < o.user_id"
                    )
                ),
                db.tables,
                db.indexes,
            )
            self.assertEqual(plan.joins[0].algorithm, NESTED_LOOP)
        finally:
            db.close()

    def test_explain_scan_and_group_estimates_separate(self):
        db = self._db()
        try:
            for i in range(1, 6):
                db.execute(
                    f"INSERT INTO users VALUES ({i}, 'U{i}', 'C')"
                )
                db.execute(
                    f"INSERT INTO orders VALUES ({i * 10}, {i}, {i})"
                )
            result = db.execute(
                "EXPLAIN SELECT u.city, COUNT(*) "
                "FROM users u JOIN orders o ON u.id = o.user_id "
                "GROUP BY u.city"
            )
            text = "\n".join(result["lines"])
            self.assertRegex(text, r"Estimated rows: ~\d+")
            self.assertRegex(text, r"Estimated groups: ~\d+")
            self.assertIn("Group:", text)
        finally:
            db.close()

    def test_explain_shows_access_algorithm_order(self):
        db = self._db()
        try:
            db.execute("CREATE INDEX idx_uid ON orders (user_id)")
            result = db.execute(
                "EXPLAIN SELECT * FROM users u "
                "JOIN orders o ON u.id = o.user_id"
            )
            text = "\n".join(result["lines"])
            self.assertIn("Join order:", text)
            self.assertIn(INDEX_NESTED_LOOP, text)
            self.assertIn("users", text)
            self.assertIn("orders", text)
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Execute — correctness
# ---------------------------------------------------------------------------


class TestJoinExecute(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self._force_prev = FORCE_JOIN_ALGORITHM[0]

    def tearDown(self):
        FORCE_JOIN_ALGORITHM[0] = self._force_prev
        _cleanup(self.path)

    def _seed(self) -> Database:
        db = Database(self.path)
        db.execute("CREATE TABLE users (id INT, name TEXT, city TEXT)")
        db.execute("CREATE TABLE orders (id INT, user_id INT, amt INT)")
        db.execute("CREATE TABLE items (id INT, order_id INT, sku TEXT)")
        db.execute("INSERT INTO users VALUES (1, 'Alice', 'NY')")
        db.execute("INSERT INTO users VALUES (2, 'Bob', 'SF')")
        db.execute("INSERT INTO users VALUES (3, 'Carol', 'NY')")
        db.execute("INSERT INTO orders VALUES (10, 1, 100)")
        db.execute("INSERT INTO orders VALUES (11, 1, 50)")
        db.execute("INSERT INTO orders VALUES (20, 2, 75)")
        # user 3 has no orders
        db.execute("INSERT INTO items VALUES (100, 10, 'A')")
        db.execute("INSERT INTO items VALUES (101, 10, 'B')")
        db.execute("INSERT INTO items VALUES (200, 20, 'C')")
        return db

    def test_inner_join_basic(self):
        db = self._seed()
        try:
            result = db.execute(
                "SELECT u.name, o.amt FROM users u "
                "INNER JOIN orders o ON u.id = o.user_id "
                "ORDER BY u.name ASC"
            )
            rows = sorted(
                result["rows"],
                key=lambda r: (r[0], -1 if r[1] is None else r[1]),
            )
            self.assertEqual(
                rows,
                [
                    ("Alice", 50),
                    ("Alice", 100),
                    ("Bob", 75),
                ],
            )
        finally:
            db.close()

    def test_left_join_null_fill(self):
        db = self._seed()
        try:
            result = db.execute(
                "SELECT u.name, o.amt FROM users u "
                "LEFT JOIN orders o ON u.id = o.user_id "
                "ORDER BY u.name ASC"
            )
            rows = sorted(
                result["rows"],
                key=lambda r: (r[0], -1 if r[1] is None else r[1]),
            )
            self.assertEqual(
                rows,
                [
                    ("Alice", 50),
                    ("Alice", 100),
                    ("Bob", 75),
                    ("Carol", None),
                ],
            )
        finally:
            db.close()

    def test_ambiguous_column_error(self):
        db = self._seed()
        try:
            # both tables have id
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute(
                    "SELECT id FROM users u "
                    "JOIN orders o ON u.id = o.user_id"
                )
            self.assertIn("Ambiguous", str(ctx.exception))
        finally:
            db.close()

    def test_empty_tables(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE TABLE orders (id INT, user_id INT)")
            result = db.execute(
                "SELECT * FROM users u "
                "JOIN orders o ON u.id = o.user_id"
            )
            self.assertEqual(result["rows"], [])
            result = db.execute(
                "SELECT u.name, o.id FROM users u "
                "LEFT JOIN orders o ON u.id = o.user_id"
            )
            self.assertEqual(result["rows"], [])
        finally:
            db.close()

    def test_duplicate_matches(self):
        db = self._seed()
        try:
            result = db.execute(
                "SELECT u.name, o.amt FROM users u "
                "JOIN orders o ON u.id = o.user_id "
                "WHERE u.name = 'Alice' ORDER BY o.amt ASC"
            )
            self.assertEqual(
                result["rows"], [("Alice", 50), ("Alice", 100)]
            )
        finally:
            db.close()

    def test_chained_joins(self):
        db = self._seed()
        try:
            result = db.execute(
                "SELECT u.name, i.sku FROM users u "
                "JOIN orders o ON u.id = o.user_id "
                "JOIN items i ON o.id = i.order_id "
                "ORDER BY u.name ASC"
            )
            rows = sorted(result["rows"], key=lambda r: (r[0], r[1]))
            self.assertEqual(
                rows,
                [
                    ("Alice", "A"),
                    ("Alice", "B"),
                    ("Bob", "C"),
                ],
            )
        finally:
            db.close()

    def test_where_group_having_order_limit(self):
        db = self._seed()
        try:
            result = db.execute(
                "SELECT u.city, SUM(o.amt) AS total "
                "FROM users u JOIN orders o ON u.id = o.user_id "
                "WHERE o.amt >= 50 "
                "GROUP BY u.city "
                "HAVING SUM(o.amt) > 100 "
                "ORDER BY total DESC "
                "LIMIT 1"
            )
            self.assertEqual(result["columns"], ["city", "total"])
            # NY: Alice 100+50 = 150; SF: Bob 75 — only NY passes HAVING
            self.assertEqual(result["rows"], [("NY", 150)])
        finally:
            db.close()

    def test_where_pushdown_visible_in_explain(self):
        db = self._seed()
        try:
            result = db.execute(
                "EXPLAIN SELECT u.name, o.amt FROM users u "
                "JOIN orders o ON u.id = o.user_id "
                "WHERE u.city = 'NY'"
            )
            text = "\n".join(result["lines"])
            # Pushed predicate should appear on the users scan side.
            self.assertIn("city", text.lower())
            self.assertIn("NY", text)
        finally:
            db.close()

    def test_results_identical_across_algorithms(self):
        db = self._seed()
        try:
            sql = (
                "SELECT u.name, o.amt FROM users u "
                "JOIN orders o ON u.id = o.user_id"
            )
            results = []
            for alg in (INDEX_NESTED_LOOP, NESTED_LOOP, HASH_JOIN):
                FORCE_JOIN_ALGORITHM[0] = alg
                # Secondary index so INDEX_NESTED_LOOP is valid when forced.
                if "idx_uid" not in db.indexes:
                    db.execute(
                        "CREATE INDEX idx_uid ON orders (user_id)"
                    )
                result = db.execute(sql)
                rows = sorted(
                    result["rows"],
                    key=lambda r: (r[0], -1 if r[1] is None else r[1]),
                )
                results.append(rows)
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[1], results[2])
        finally:
            db.close()

    def test_left_join_identical_across_algorithms(self):
        db = self._seed()
        try:
            sql = (
                "SELECT u.name, o.amt FROM users u "
                "LEFT JOIN orders o ON u.id = o.user_id"
            )
            if "idx_uid" not in db.indexes:
                db.execute("CREATE INDEX idx_uid ON orders (user_id)")
            results = []
            for alg in (INDEX_NESTED_LOOP, NESTED_LOOP, HASH_JOIN):
                FORCE_JOIN_ALGORITHM[0] = alg
                rows = sorted(
                    db.execute(sql)["rows"],
                    key=lambda r: (r[0], -1 if r[1] is None else r[1]),
                )
                results.append(rows)
            self.assertEqual(results[0], results[1])
            self.assertEqual(results[1], results[2])
            self.assertIn(("Carol", None), results[0])
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Randomized vs Python reference
# ---------------------------------------------------------------------------


def _ref_inner_join(users, orders):
    out = []
    for uid, name, city in users:
        for oid, user_id, amt in orders:
            if uid == user_id:
                out.append((name, amt, city))
    return out


def _ref_left_join(users, orders):
    out = []
    for uid, name, city in users:
        matched = False
        for oid, user_id, amt in orders:
            if uid == user_id:
                out.append((name, amt, city))
                matched = True
        if not matched:
            out.append((name, None, city))
    return out


class TestJoinRandomReference(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self._force_prev = FORCE_JOIN_ALGORITHM[0]

    def tearDown(self):
        FORCE_JOIN_ALGORITHM[0] = self._force_prev
        _cleanup(self.path)

    def _run_seed(self, seed: int, n_users: int, n_orders: int):
        rng = Random(seed)
        users = []
        for i in range(1, n_users + 1):
            users.append(
                (i, f"U{i}", rng.choice(["NY", "SF", "LA", None]))
            )
        orders = []
        for j in range(1, n_orders + 1):
            orders.append(
                (100 + j, rng.randint(1, max(1, n_users + 2)), rng.randint(1, 200))
            )

        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE users (id INT, name TEXT, city TEXT)"
            )
            db.execute(
                "CREATE TABLE orders (id INT, user_id INT, amt INT)"
            )
            for row in users:
                city = "NULL" if row[2] is None else f"'{row[2]}'"
                db.execute(
                    f"INSERT INTO users VALUES ({row[0]}, '{row[1]}', {city})"
                )
            for row in orders:
                db.execute(
                    f"INSERT INTO orders VALUES ({row[0]}, {row[1]}, {row[2]})"
                )

            db.execute("CREATE INDEX idx_uid ON orders (user_id)")

            expected_inner = sorted(
                _ref_inner_join(users, orders),
                key=lambda r: (r[0], r[1] if r[1] is not None else -1),
            )
            expected_left = sorted(
                _ref_left_join(users, orders),
                key=lambda r: (
                    r[0],
                    -1 if r[1] is None else r[1],
                ),
            )

            def _sort_rows(rows):
                return sorted(
                    rows,
                    key=lambda r: (
                        r[0],
                        -1 if r[1] is None else r[1],
                        (r[2] is None, r[2] or ""),
                    ),
                )

            for alg in (INDEX_NESTED_LOOP, NESTED_LOOP, HASH_JOIN):
                FORCE_JOIN_ALGORITHM[0] = alg
                got = _sort_rows(
                    db.execute(
                        "SELECT u.name, o.amt, u.city FROM users u "
                        "JOIN orders o ON u.id = o.user_id"
                    )["rows"]
                )
                self.assertEqual(
                    got,
                    expected_inner,
                    f"INNER mismatch alg={alg} seed={seed}",
                )

                got_left = _sort_rows(
                    db.execute(
                        "SELECT u.name, o.amt, u.city FROM users u "
                        "LEFT JOIN orders o ON u.id = o.user_id"
                    )["rows"]
                )
                self.assertEqual(
                    got_left,
                    expected_left,
                    f"LEFT mismatch alg={alg} seed={seed}",
                )

            # Aggregates on join
            by_city: dict = defaultdict(int)
            for _name, amt, city in expected_inner:
                by_city[city] += amt
            # ASC + NULLs first (same as pagedb ORDER BY).
            expected_groups = sorted(
                ((c, t) for c, t in by_city.items()),
                key=lambda r: (r[0] is not None, r[0] or ""),
            )
            FORCE_JOIN_ALGORITHM[0] = None
            got_groups = db.execute(
                "SELECT u.city, SUM(o.amt) FROM users u "
                "JOIN orders o ON u.id = o.user_id "
                "GROUP BY u.city ORDER BY u.city ASC"
            )["rows"]
            self.assertEqual(got_groups, expected_groups)
        finally:
            db.close()
            _cleanup(self.path)

    def test_random_small_fixed_seeds(self):
        for seed in (1, 2, 3, 7, 42):
            self._run_seed(seed, n_users=8, n_orders=20)

    @pytest.mark.slow
    def test_random_larger_slow(self):
        for seed in (99, 100, 101):
            self._run_seed(seed, n_users=40, n_orders=120)


if __name__ == "__main__":
    unittest.main()
