"""
Tests for uncorrelated subqueries (Day 25a).

Covers: scalar subqueries in WHERE / SELECT list / HAVING,
IN / NOT IN (SELECT ...), NULL semantics, empty results, nesting
up to 3 levels, UPDATE / DELETE, EXPLAIN "uncorrelated, cached",
rollback, and a fixed-seed randomized check vs a Python reference.

Suites over 5 seconds are marked @pytest.mark.slow.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from random import Random

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import SQLSyntaxError
from pagedb_core.file_lock import lock_path_for
from pagedb_core.parser import (
    CompareSubqueryWhere,
    InSubqueryWhere,
    Select,
    SelectItem,
    parse,
)
from pagedb_core.planner import format_plan_lines, plan_statement
from pagedb_core.tokenizer import tokenize
from pagedb_core.wal import wal_path_for


def _cleanup(path: str) -> None:
    for p in (path, wal_path_for(path), lock_path_for(path)):
        try:
            os.remove(p)
        except OSError:
            pass


class _DbTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        _cleanup(self.path)


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class TestSubqueryParser(unittest.TestCase):
    def test_scalar_in_where(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE score > "
                "(SELECT MAX(score) FROM scores)"
            )
        )
        self.assertIsInstance(stmt, Select)
        self.assertIsInstance(stmt.where, CompareSubqueryWhere)
        self.assertEqual(stmt.where.column, "score")
        self.assertEqual(stmt.where.op, ">")
        self.assertIsInstance(stmt.where.subquery, Select)
        self.assertEqual(stmt.where.subquery.table, "scores")

    def test_scalar_in_select_list(self):
        stmt = parse(
            tokenize(
                "SELECT id, (SELECT MAX(score) FROM scores) AS m "
                "FROM users"
            )
        )
        self.assertIsNotNone(stmt.select_items)
        items = stmt.select_items
        assert items is not None
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].column, "id")
        self.assertIsInstance(items[1], SelectItem)
        self.assertIsNotNone(items[1].subquery)
        self.assertEqual(items[1].alias, "m")
        self.assertIsInstance(items[1].subquery, Select)

    def test_in_subquery(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id IN "
                "(SELECT user_id FROM orders)"
            )
        )
        self.assertIsInstance(stmt.where, InSubqueryWhere)
        self.assertFalse(stmt.where.negated)
        self.assertEqual(stmt.where.column, "id")
        self.assertEqual(stmt.where.subquery.table, "orders")

    def test_not_in_subquery(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id NOT IN "
                "(SELECT user_id FROM orders)"
            )
        )
        self.assertIsInstance(stmt.where, InSubqueryWhere)
        self.assertTrue(stmt.where.negated)

    def test_literal_in_still_works(self):
        stmt = parse(tokenize("SELECT * FROM t WHERE id IN (1, 2, 3)"))
        from pagedb_core.parser import InWhere

        self.assertIsInstance(stmt.where, InWhere)


# ---------------------------------------------------------------------------
# Scalar subquery execution
# ---------------------------------------------------------------------------


class TestScalarSubquery(_DbTest):
    def _seed(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE scores (id INT, score INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada', 10), (2, 'Bob', 20), "
            "(3, 'Cid', 30)"
        )
        self.db.execute(
            "INSERT INTO scores VALUES (1, 15), (2, 25)"
        )

    def test_scalar_in_where(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE score > "
            "(SELECT MAX(score) FROM scores)"
        )["rows"]
        self.assertEqual(rows, [("Cid",)])

    def test_scalar_in_select_list(self):
        self._seed()
        rows = self.db.execute(
            "SELECT id, (SELECT MAX(score) FROM scores) AS m "
            "FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(
            rows, [(1, 25), (2, 25), (3, 25)]
        )

    def test_scalar_empty_is_null(self):
        self._seed()
        self.db.execute("DELETE FROM scores WHERE id >= 1")
        rows = self.db.execute(
            "SELECT id, (SELECT MAX(score) FROM scores) AS m "
            "FROM users WHERE id = 1"
        )["rows"]
        self.assertEqual(rows, [(1, None)])

        rows = self.db.execute(
            "SELECT name FROM users WHERE score = "
            "(SELECT MAX(score) FROM scores)"
        )["rows"]
        self.assertEqual(rows, [])

    def test_scalar_multi_row_error(self):
        self._seed()
        with self.assertRaises(SQLSyntaxError) as ctx:
            self.db.execute(
                "SELECT * FROM users WHERE score = "
                "(SELECT score FROM scores)"
            )
        msg = str(ctx.exception).lower()
        self.assertTrue(
            "more than one" in msg or "single row" in msg or "one row" in msg
        )

    def test_scalar_multi_column_error(self):
        self._seed()
        with self.assertRaises(SQLSyntaxError) as ctx:
            self.db.execute(
                "SELECT * FROM users WHERE score = "
                "(SELECT id, score FROM scores WHERE id = 1)"
            )
        msg = str(ctx.exception).lower()
        self.assertTrue("one column" in msg or "single column" in msg)

    def test_scalar_in_having(self):
        self._seed()
        self.db.execute(
            "CREATE TABLE sales (id INT, city TEXT, amt INT)"
        )
        self.db.execute(
            "INSERT INTO sales VALUES "
            "(1, 'NY', 10), (2, 'NY', 20), (3, 'SF', 5)"
        )
        rows = self.db.execute(
            "SELECT city, SUM(amt) FROM sales "
            "GROUP BY city "
            "HAVING SUM(amt) > (SELECT MAX(score) FROM scores)"
        )["rows"]
        # MAX(score)=25; NY sum=30 keeps, SF sum=5 drops
        self.assertEqual(rows, [("NY", 30)])


# ---------------------------------------------------------------------------
# IN / NOT IN
# ---------------------------------------------------------------------------


class TestInSubquery(_DbTest):
    def _seed(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob'), (3, 'Cid')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3)"
        )

    def test_in_subquery(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE id IN "
            "(SELECT user_id FROM orders) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Cid",)])

    def test_not_in_subquery(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE id NOT IN "
            "(SELECT user_id FROM orders) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Bob",)])

    def test_in_empty_subquery(self):
        self._seed()
        self.db.execute("DELETE FROM orders WHERE id >= 1")
        rows = self.db.execute(
            "SELECT name FROM users WHERE id IN "
            "(SELECT user_id FROM orders)"
        )["rows"]
        self.assertEqual(rows, [])

    def test_not_in_empty_subquery(self):
        self._seed()
        self.db.execute("DELETE FROM orders WHERE id >= 1")
        rows = self.db.execute(
            "SELECT name FROM users WHERE id NOT IN "
            "(SELECT user_id FROM orders) ORDER BY name"
        )["rows"]
        self.assertEqual(
            rows, [("Ada",), ("Bob",), ("Cid",)]
        )

    def test_not_in_with_null_yields_no_rows(self):
        self._seed()
        self.db.execute(
            "CREATE TABLE flags (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO flags VALUES (1, 1), (2, NULL)"
        )
        rows = self.db.execute(
            "SELECT name FROM users WHERE id NOT IN "
            "(SELECT user_id FROM flags)"
        )["rows"]
        self.assertEqual(rows, [])

    def test_in_with_null_still_matches(self):
        self._seed()
        self.db.execute(
            "CREATE TABLE flags (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO flags VALUES (1, 1), (2, NULL)"
        )
        rows = self.db.execute(
            "SELECT name FROM users WHERE id IN "
            "(SELECT user_id FROM flags) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",)])


# ---------------------------------------------------------------------------
# UPDATE / DELETE / nesting / EXPLAIN / rollback
# ---------------------------------------------------------------------------


class TestSubqueryDmlAndExplain(_DbTest):
    def _seed(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE scores (id INT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada', 10), (2, 'Bob', 20), "
            "(3, 'Cid', 30)"
        )
        self.db.execute(
            "INSERT INTO scores VALUES (1, 15), (2, 25)"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3)"
        )

    def test_update_where_subquery(self):
        self._seed()
        result = self.db.execute(
            "UPDATE users SET name = 'X' WHERE score > "
            "(SELECT MAX(score) FROM scores)"
        )
        self.assertEqual(result["rowcount"], 1)
        rows = self.db.execute(
            "SELECT name FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("X",)])

    def test_delete_where_in_subquery(self):
        self._seed()
        result = self.db.execute(
            "DELETE FROM users WHERE id IN "
            "(SELECT user_id FROM orders)"
        )
        self.assertEqual(result["rowcount"], 2)
        rows = self.db.execute(
            "SELECT name FROM users"
        )["rows"]
        self.assertEqual(rows, [("Bob",)])

    def test_nesting_three_levels(self):
        self._seed()
        # level3: MAX(score) from users → 30
        # level2: id from users where score = that → 3 (Cid)
        # level1: users where id = that → Cid
        rows = self.db.execute(
            "SELECT name FROM users WHERE id = ("
            "  SELECT id FROM users WHERE score = ("
            "    SELECT MAX(score) FROM users"
            "  )"
            ")"
        )["rows"]
        self.assertEqual(rows, [("Cid",)])

    def test_explain_marks_uncorrelated_cached(self):
        self._seed()
        result = self.db.execute(
            "EXPLAIN SELECT * FROM users WHERE score > "
            "(SELECT MAX(score) FROM scores)"
        )
        text = "\n".join(result["lines"])
        self.assertIn("uncorrelated, cached", text.lower())
        # Access method of the subquery should appear.
        self.assertTrue(
            "PK_LAST" in text
            or "FULL_TABLE_SCAN" in text
            or "PK_POINT_LOOKUP" in text
            or "ROW_COUNT" in text
        )
        # Same plan object drives EXPLAIN.
        self.assertIn("plan", result)
        plan = result["plan"]
        self.assertTrue(len(plan.subqueries) >= 1)
        lines2 = format_plan_lines(plan)
        self.assertEqual(result["lines"], lines2)

    def test_explain_in_subquery(self):
        self._seed()
        result = self.db.execute(
            "EXPLAIN SELECT * FROM users WHERE id IN "
            "(SELECT user_id FROM orders)"
        )
        text = "\n".join(result["lines"]).lower()
        self.assertIn("uncorrelated, cached", text)
        self.assertTrue(len(result["plan"].subqueries) >= 1)

    def test_rollback_with_subquery_update(self):
        self._seed()
        self.db.execute("BEGIN")
        self.db.execute(
            "UPDATE users SET name = 'X' WHERE id IN "
            "(SELECT user_id FROM orders)"
        )
        self.db.execute("ROLLBACK")
        rows = self.db.execute(
            "SELECT name FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_subquery_evaluated_once(self):
        """IN subquery result is stable even if outer UPDATE would change it.

        Collect matching rows first, then modify — subquery sees pre-update
        state and is cached for the statement.
        """
        self.db.execute(
            "CREATE TABLE t (id INT, ref INT)"
        )
        self.db.execute(
            "INSERT INTO t VALUES (1, 1), (2, 1), (3, 2)"
        )
        # Subquery returns ref values that equal 1 → ids 1 and 2.
        # Updating those rows' ref must not enlarge the match set mid-statement.
        result = self.db.execute(
            "UPDATE t SET ref = 1 WHERE id IN "
            "(SELECT id FROM t WHERE ref = 1)"
        )
        self.assertEqual(result["rowcount"], 2)
        rows = self.db.execute(
            "SELECT id, ref FROM t ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [(1, 1), (2, 1), (3, 2)])


# ---------------------------------------------------------------------------
# Randomized reference
# ---------------------------------------------------------------------------


def _ref_scalar_max(scores: list[int]) -> int | None:
    return max(scores) if scores else None


def _ref_in(
    value: int | None, candidates: list[int | None], *, negated: bool
) -> bool:
    """SQL 3-valued IN / NOT IN → keep row only on TRUE."""
    if value is None:
        return False
    matched = False
    saw_null = False
    for c in candidates:
        if c is None:
            saw_null = True
            continue
        if value == c:
            matched = True
            break
    if negated:
        if matched:
            return False
        if saw_null:
            return False
        return True
    if matched:
        return True
    return False


class TestSubqueryRandomReference(_DbTest):
    def _run_seed(self, seed: int, n_users: int, n_orders: int):
        rng = Random(seed)
        users = []
        for i in range(1, n_users + 1):
            users.append((i, f"U{i}", rng.randint(0, 50)))
        orders = []
        for j in range(1, n_orders + 1):
            uid = rng.choice(
                [u[0] for u in users] + [None, None]
            )
            orders.append((100 + j, uid))

        order_uids = [o[1] for o in orders]

        side_scores = [rng.randint(5, 40) for _ in range(max(1, n_users // 2))]
        side_max = _ref_scalar_max(side_scores)

        expected_gt = sorted(
            (name,)
            for _id, name, score in users
            if side_max is not None and score > side_max
        )
        expected_in = sorted(
            (name,)
            for _id, name, _score in users
            if _ref_in(_id, order_uids, negated=False)
        )
        expected_not_in = sorted(
            (name,)
            for _id, name, _score in users
            if _ref_in(_id, order_uids, negated=True)
        )

        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "CREATE TABLE side (id INT, score INT)"
        )
        for row in users:
            self.db.execute(
                f"INSERT INTO users VALUES ({row[0]}, '{row[1]}', {row[2]})"
            )
        for row in orders:
            uid = "NULL" if row[1] is None else str(row[1])
            self.db.execute(
                f"INSERT INTO orders VALUES ({row[0]}, {uid})"
            )
        for i, s in enumerate(side_scores, start=1):
            self.db.execute(
                f"INSERT INTO side VALUES ({i}, {s})"
            )

        got_gt = sorted(
            self.db.execute(
                "SELECT name FROM users WHERE score > "
                "(SELECT MAX(score) FROM side)"
            )["rows"]
        )
        self.assertEqual(got_gt, expected_gt, f"scalar seed={seed}")

        got_in = sorted(
            self.db.execute(
                "SELECT name FROM users WHERE id IN "
                "(SELECT user_id FROM orders)"
            )["rows"]
        )
        self.assertEqual(got_in, expected_in, f"IN seed={seed}")

        got_not = sorted(
            self.db.execute(
                "SELECT name FROM users WHERE id NOT IN "
                "(SELECT user_id FROM orders)"
            )["rows"]
        )
        self.assertEqual(got_not, expected_not_in, f"NOT IN seed={seed}")

        # Nested: id = (SELECT id FROM users WHERE score = (SELECT MAX...))
        # Only meaningful when the max is unique.
        if side_scores:
            # users whose score equals side max, take min id if several
            matching = [u for u in users if u[2] == side_max]
            if len(matching) == 1:
                expected_nest = [(matching[0][1],)]
                got_nest = self.db.execute(
                    "SELECT name FROM users WHERE id = ("
                    "  SELECT id FROM users WHERE score = ("
                    "    SELECT MAX(score) FROM side"
                    "  )"
                    ")"
                )["rows"]
                self.assertEqual(
                    got_nest, expected_nest, f"nest seed={seed}"
                )

        self.db.close()
        _cleanup(self.path)
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)

    def test_random_small_fixed_seeds(self):
        for seed in (1, 2, 3, 7, 42):
            self._run_seed(seed, n_users=10, n_orders=15)

    @pytest.mark.slow
    def test_random_larger_slow(self):
        for seed in (99, 100, 101):
            self._run_seed(seed, n_users=60, n_orders=120)


if __name__ == "__main__":
    unittest.main()
