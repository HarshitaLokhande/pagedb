"""
Tests for EXISTS / NOT EXISTS and correlated subqueries (Day 26 / 5b).

Covers: EXISTS / NOT EXISTS in SELECT / UPDATE / DELETE WHERE,
correlated IN / NOT IN / scalar / EXISTS, NULL and empty semantics,
index vs full-scan plans (same results), nesting up to 2 levels,
joins with correlated WHERE, rollback, EXPLAIN markers, and a
fixed-seed randomized check vs a Python reference.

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
from pagedb_core.parser import ExistsWhere, Select, parse
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    INDEX_LOOKUP,
    PK_POINT_LOOKUP,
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


class TestExistsParser(unittest.TestCase):
    def test_exists(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE EXISTS "
                "(SELECT id FROM orders WHERE user_id = 1)"
            )
        )
        self.assertIsInstance(stmt, Select)
        self.assertIsInstance(stmt.where, ExistsWhere)
        self.assertFalse(stmt.where.negated)
        self.assertEqual(stmt.where.subquery.table, "orders")

    def test_not_exists(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE NOT EXISTS "
                "(SELECT id FROM orders WHERE user_id = 1)"
            )
        )
        # Either ExistsWhere(negated=True) or NotWhere(ExistsWhere).
        where = stmt.where
        if isinstance(where, ExistsWhere):
            self.assertTrue(where.negated)
        else:
            from pagedb_core.parser import NotWhere

            self.assertIsInstance(where, NotWhere)
            self.assertIsInstance(where.expr, ExistsWhere)
            self.assertFalse(where.expr.negated)


# ---------------------------------------------------------------------------
# Uncorrelated EXISTS
# ---------------------------------------------------------------------------


class TestExistsUncorrelated(_DbTest):
    def _seed(self):
        self.db.execute("CREATE TABLE users (id INT, name TEXT)")
        self.db.execute("CREATE TABLE orders (id INT, user_id INT)")
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob'), (3, 'Cid')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3)"
        )

    def test_exists_true(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS "
            "(SELECT id FROM orders WHERE user_id = 1) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_exists_false_empty(self):
        self._seed()
        self.db.execute("DELETE FROM orders WHERE id >= 1")
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS "
            "(SELECT id FROM orders)"
        )["rows"]
        self.assertEqual(rows, [])

    def test_not_exists(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE NOT EXISTS "
            "(SELECT id FROM orders WHERE user_id = 99) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_exists_ignores_null_values(self):
        """EXISTS is about rows, not column values — a NULL row still counts."""
        self._seed()
        self.db.execute("CREATE TABLE flags (id INT, note TEXT)")
        self.db.execute("INSERT INTO flags VALUES (1, NULL)")
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS "
            "(SELECT note FROM flags) ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_update_where_exists(self):
        self._seed()
        result = self.db.execute(
            "UPDATE users SET name = 'X' WHERE EXISTS "
            "(SELECT id FROM orders WHERE user_id = users.id)"
        )
        self.assertEqual(result["rowcount"], 2)
        rows = self.db.execute(
            "SELECT name FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [("X",), ("Bob",), ("X",)])

    def test_delete_where_not_exists(self):
        self._seed()
        result = self.db.execute(
            "DELETE FROM users WHERE NOT EXISTS "
            "(SELECT id FROM orders WHERE user_id = users.id)"
        )
        self.assertEqual(result["rowcount"], 1)
        rows = self.db.execute(
            "SELECT name FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Cid",)])


# ---------------------------------------------------------------------------
# Correlated EXISTS / IN / scalar
# ---------------------------------------------------------------------------


class TestCorrelated(_DbTest):
    def _seed(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT, amt INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES "
            "(1, 'Ada', 10), (2, 'Bob', 20), (3, 'Cid', 30)"
        )
        self.db.execute(
            "INSERT INTO orders VALUES "
            "(10, 1, 5), (11, 1, 7), (12, 3, 100)"
        )

    def test_correlated_exists(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Cid",)])

    def test_correlated_not_exists(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE NOT EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Bob",)])

    def test_correlated_exists_empty_inner(self):
        self._seed()
        self.db.execute("DELETE FROM orders WHERE id >= 1")
        rows = self.db.execute(
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ")"
        )["rows"]
        self.assertEqual(rows, [])

    def test_correlated_in(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE u.id IN ("
            "  SELECT o.user_id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Cid",)])

    def test_correlated_not_in_empty(self):
        self._seed()
        self.db.execute("DELETE FROM orders WHERE id >= 1")
        rows = self.db.execute(
            "SELECT name FROM users u WHERE u.id NOT IN ("
            "  SELECT o.user_id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_correlated_scalar(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE u.score < ("
            "  SELECT MAX(o.amt) FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        # Ada: max amt=7, score=10 → false; Cid: max=100, score=30 → true
        # Bob: empty → NULL → false
        self.assertEqual(rows, [("Cid",)])

    def test_correlated_scalar_empty_is_unknown(self):
        """Empty correlated scalar → NULL; equality is unknown → no row."""
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE u.score = ("
            "  SELECT MAX(o.amt) FROM orders o WHERE o.user_id = u.id"
            ") AND u.name = 'Bob'"
        )["rows"]
        self.assertEqual(rows, [])

    def test_unqualified_prefers_inner(self):
        """Bare 'id' inside subquery is orders.id, not users.id."""
        self._seed()
        # o.id = u.id would correlate on order PK == user PK (1 and 3).
        # Bare id = u.id means orders.id = u.id → same.
        rows = self.db.execute(
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders WHERE id = u.id"
            ") ORDER BY name"
        )["rows"]
        # orders ids are 10,11,12 — never equal to user id 1,2,3
        self.assertEqual(rows, [])

    def test_unknown_column_clear_error(self):
        self._seed()
        with self.assertRaises(SQLSyntaxError) as ctx:
            self.db.execute(
                "SELECT name FROM users u WHERE EXISTS ("
                "  SELECT id FROM orders o WHERE o.nope = u.id"
                ")"
            )
        self.assertIn("unknown", str(ctx.exception).lower())

    def test_unknown_outer_ref_clear_error(self):
        self._seed()
        with self.assertRaises(SQLSyntaxError) as ctx:
            self.db.execute(
                "SELECT name FROM users u WHERE EXISTS ("
                "  SELECT id FROM orders o WHERE o.user_id = z.id"
                ")"
            )
        msg = str(ctx.exception).lower()
        self.assertTrue(
            "unknown" in msg or "alias" in msg or "table" in msg
        )


# ---------------------------------------------------------------------------
# Index vs scan (same results, different plan)
# ---------------------------------------------------------------------------


class TestCorrelatedIndexPlan(_DbTest):
    def _seed(self, with_index: bool):
        self.db.execute("CREATE TABLE users (id INT, name TEXT)")
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        if with_index:
            self.db.execute(
                "CREATE INDEX idx_orders_uid ON orders (user_id)"
            )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob'), (3, 'Cid')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3), (12, 1)"
        )

    def test_results_identical_with_and_without_index(self):
        self._seed(with_index=False)
        sql = (
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )
        no_idx = self.db.execute(sql)["rows"]
        self.db.close()
        _cleanup(self.path)
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)
        self._seed(with_index=True)
        with_idx = self.db.execute(sql)["rows"]
        self.assertEqual(no_idx, with_idx)
        self.assertEqual(no_idx, [("Ada",), ("Cid",)])

    def test_plan_uses_index_lookup_when_indexed(self):
        self._seed(with_index=True)
        result = self.db.execute(
            "EXPLAIN SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ")"
        )
        text = "\n".join(result["lines"])
        self.assertIn("correlated, per outer row", text)
        self.assertIn(INDEX_LOOKUP, text)
        plan = result["plan"]
        self.assertTrue(len(plan.subqueries) >= 1)
        self.assertTrue(plan.subqueries[0].correlated)
        self.assertEqual(
            plan.subqueries[0].plan.access_method, INDEX_LOOKUP
        )
        self.assertEqual(result["lines"], format_plan_lines(plan))

    def test_plan_full_scan_without_index(self):
        self._seed(with_index=False)
        result = self.db.execute(
            "EXPLAIN SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ")"
        )
        text = "\n".join(result["lines"])
        self.assertIn("correlated, per outer row", text)
        plan = result["plan"]
        self.assertEqual(
            plan.subqueries[0].plan.access_method, FULL_TABLE_SCAN
        )

    def test_plan_pk_point_lookup_on_pk_equality(self):
        self._seed(with_index=False)
        result = self.db.execute(
            "EXPLAIN SELECT name FROM users u WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.id = u.id"
            ")"
        )
        text = "\n".join(result["lines"])
        self.assertIn("correlated, per outer row", text)
        self.assertEqual(
            result["plan"].subqueries[0].plan.access_method,
            PK_POINT_LOOKUP,
        )

    def test_uncorrelated_still_cached(self):
        self._seed(with_index=False)
        result = self.db.execute(
            "EXPLAIN SELECT name FROM users WHERE EXISTS ("
            "  SELECT id FROM orders WHERE user_id = 1"
            ")"
        )
        text = "\n".join(result["lines"]).lower()
        self.assertIn("uncorrelated, cached", text)
        self.assertFalse(result["plan"].subqueries[0].correlated)


# ---------------------------------------------------------------------------
# Nesting, joins, rollback, snapshot
# ---------------------------------------------------------------------------


class TestNestingJoinsRollback(_DbTest):
    def test_nesting_two_levels(self):
        self.db.execute("CREATE TABLE a (id INT, name TEXT)")
        self.db.execute("CREATE TABLE b (id INT, a_id INT)")
        self.db.execute("CREATE TABLE c (id INT, b_id INT)")
        self.db.execute(
            "INSERT INTO a VALUES (1, 'A1'), (2, 'A2'), (3, 'A3')"
        )
        self.db.execute(
            "INSERT INTO b VALUES (10, 1), (11, 2)"
        )
        self.db.execute(
            "INSERT INTO c VALUES (100, 10)"
        )
        rows = self.db.execute(
            "SELECT name FROM a WHERE EXISTS ("
            "  SELECT id FROM b WHERE b.a_id = a.id AND EXISTS ("
            "    SELECT id FROM c WHERE c.b_id = b.id"
            "  )"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("A1",)])

    def test_join_with_correlated_exists(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT)"
        )
        self.db.execute(
            "CREATE TABLE profiles (id INT, user_id INT, city TEXT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob')"
        )
        self.db.execute(
            "INSERT INTO profiles VALUES "
            "(1, 1, 'NY'), (2, 2, 'SF')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1)"
        )
        rows = self.db.execute(
            "SELECT u.name, p.city FROM users u "
            "JOIN profiles p ON p.user_id = u.id "
            "WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY u.name"
        )["rows"]
        self.assertEqual(rows, [("Ada", "NY")])

    def test_rollback_with_correlated_update(self):
        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1)"
        )
        self.db.execute("BEGIN")
        self.db.execute(
            "UPDATE users SET name = 'X' WHERE EXISTS ("
            "  SELECT id FROM orders o WHERE o.user_id = users.id"
            ")"
        )
        self.db.execute("ROLLBACK")
        rows = self.db.execute(
            "SELECT name FROM users ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",)])

    def test_correlated_sees_pre_update_snapshot(self):
        """Collect matches first — correlated EXISTS must not see mid-update."""
        self.db.execute(
            "CREATE TABLE t (id INT, flag INT)"
        )
        self.db.execute(
            "INSERT INTO t VALUES (1, 1), (2, 0), (3, 0)"
        )
        # Rows where a sibling with flag=1 exists. Updating flag to 1
        # must not pull in more rows mid-statement.
        result = self.db.execute(
            "UPDATE t SET flag = 1 WHERE EXISTS ("
            "  SELECT id FROM t AS s WHERE s.flag = 1 AND s.id <> t.id"
            ")"
        )
        # Only id=2 and id=3? Actually id=1 has flag=1; EXISTS for id=1:
        # looks for other row with flag=1 — none → false.
        # id=2: finds id=1 → true. id=3: finds id=1 → true.
        self.assertEqual(result["rowcount"], 2)
        rows = self.db.execute(
            "SELECT id, flag FROM t ORDER BY id"
        )["rows"]
        self.assertEqual(rows, [(1, 1), (2, 1), (3, 1)])


# ---------------------------------------------------------------------------
# SELECT literals (EXISTS / NOT EXISTS and normal SELECT lists)
# ---------------------------------------------------------------------------


class TestSelectLiterals(_DbTest):
    def _seed(self):
        self.db.execute("CREATE TABLE users (id INT, name TEXT)")
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob'), (3, 'Cid')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3)"
        )

    def test_parse_select_literal_items(self):
        stmt = parse(tokenize("SELECT 1, 'x', NULL, TRUE, FALSE FROM t"))
        self.assertIsInstance(stmt, Select)
        self.assertIsNotNone(stmt.select_items)
        items = stmt.select_items
        assert items is not None
        self.assertEqual(len(items), 5)
        self.assertTrue(items[0].is_literal)
        self.assertEqual(items[0].literal, 1)
        self.assertTrue(items[1].is_literal)
        self.assertEqual(items[1].literal, "x")
        self.assertTrue(items[2].is_literal)
        self.assertIsNone(items[2].literal)
        self.assertEqual(items[3].literal, True)
        self.assertEqual(items[4].literal, False)

    def test_exists_select_1(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = 1"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_exists_select_string_literal(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS ("
            "  SELECT 'x' FROM orders WHERE user_id = 1"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_exists_select_null_literal(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE EXISTS ("
            "  SELECT NULL FROM orders WHERE user_id = 1"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_not_exists_select_1(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users WHERE NOT EXISTS ("
            "  SELECT 1 FROM orders WHERE user_id = 99"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Bob",), ("Cid",)])

    def test_correlated_exists_select_1(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Ada",), ("Cid",)])

    def test_correlated_not_exists_select_1(self):
        self._seed()
        rows = self.db.execute(
            "SELECT name FROM users u WHERE NOT EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )["rows"]
        self.assertEqual(rows, [("Bob",)])

    def test_correlated_exists_select_1_with_and_without_index(self):
        self._seed()
        sql = (
            "SELECT name FROM users u WHERE EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = u.id"
            ") ORDER BY name"
        )
        no_idx = self.db.execute(sql)["rows"]
        self.db.close()
        _cleanup(self.path)
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)
        self.db.execute("CREATE TABLE users (id INT, name TEXT)")
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT)"
        )
        self.db.execute(
            "CREATE INDEX idx_orders_uid ON orders (user_id)"
        )
        self.db.execute(
            "INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob'), (3, 'Cid')"
        )
        self.db.execute(
            "INSERT INTO orders VALUES (10, 1), (11, 3)"
        )
        with_idx = self.db.execute(sql)["rows"]
        self.assertEqual(no_idx, with_idx)
        self.assertEqual(no_idx, [("Ada",), ("Cid",)])

        result = self.db.execute(
            "EXPLAIN SELECT name FROM users u WHERE EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = u.id"
            ")"
        )
        text = "\n".join(result["lines"])
        self.assertIn("correlated, per outer row", text)
        self.assertIn(INDEX_LOOKUP, text)
        self.assertEqual(
            result["plan"].subqueries[0].plan.access_method, INDEX_LOOKUP
        )
        self.assertEqual(result["lines"], format_plan_lines(result["plan"]))

    def test_explain_exists_select_1_full_scan(self):
        self._seed()
        result = self.db.execute(
            "EXPLAIN SELECT name FROM users u WHERE EXISTS ("
            "  SELECT 1 FROM orders o WHERE o.user_id = u.id"
            ")"
        )
        text = "\n".join(result["lines"])
        self.assertIn("correlated, per outer row", text)
        self.assertEqual(
            result["plan"].subqueries[0].plan.access_method,
            FULL_TABLE_SCAN,
        )

    def test_normal_select_literals_and_alias(self):
        self._seed()
        res = self.db.execute(
            "SELECT 1, 'x' AS label, NULL, TRUE, FALSE, name "
            "FROM users WHERE id = 1"
        )
        self.assertEqual(
            res["columns"],
            ["1", "label", "NULL", "TRUE", "FALSE", "name"],
        )
        self.assertEqual(
            res["rows"],
            [(1, "x", None, True, False, "Ada")],
        )


# ---------------------------------------------------------------------------
# Randomized reference
# ---------------------------------------------------------------------------


def _ref_exists(orders_for_user: list) -> bool:
    return len(orders_for_user) > 0


class TestCorrelatedRandomReference(_DbTest):
    def _run_seed(self, seed: int, n_users: int, n_orders: int):
        rng = Random(seed)
        users = []
        for i in range(1, n_users + 1):
            users.append((i, f"U{i}", rng.randint(0, 40)))
        orders = []
        for j in range(1, n_orders + 1):
            uid = rng.choice([u[0] for u in users] + [None])
            orders.append((100 + j, uid, rng.randint(1, 50)))

        by_user: dict[int, list] = {u[0]: [] for u in users}
        for o in orders:
            if o[1] is not None:
                by_user[o[1]].append(o)

        expected_exists = sorted(
            (name,)
            for uid, name, _sc in users
            if _ref_exists(by_user[uid])
        )
        expected_not = sorted(
            (name,)
            for uid, name, _sc in users
            if not _ref_exists(by_user[uid])
        )
        expected_scalar = sorted(
            (name,)
            for uid, name, score in users
            if by_user[uid]
            and score < max(o[2] for o in by_user[uid])
        )

        self.db.execute(
            "CREATE TABLE users (id INT, name TEXT, score INT)"
        )
        self.db.execute(
            "CREATE TABLE orders (id INT, user_id INT, amt INT)"
        )
        if seed % 2 == 0:
            self.db.execute(
                "CREATE INDEX idx_uid ON orders (user_id)"
            )
        for row in users:
            self.db.execute(
                f"INSERT INTO users VALUES ({row[0]}, '{row[1]}', {row[2]})"
            )
        for row in orders:
            uid = "NULL" if row[1] is None else str(row[1])
            self.db.execute(
                f"INSERT INTO orders VALUES ({row[0]}, {uid}, {row[2]})"
            )

        got_ex = sorted(
            self.db.execute(
                "SELECT name FROM users u WHERE EXISTS ("
                "  SELECT id FROM orders o WHERE o.user_id = u.id"
                ")"
            )["rows"]
        )
        self.assertEqual(got_ex, expected_exists, f"EXISTS seed={seed}")

        got_not = sorted(
            self.db.execute(
                "SELECT name FROM users u WHERE NOT EXISTS ("
                "  SELECT id FROM orders o WHERE o.user_id = u.id"
                ")"
            )["rows"]
        )
        self.assertEqual(got_not, expected_not, f"NOT EXISTS seed={seed}")

        got_sc = sorted(
            self.db.execute(
                "SELECT name FROM users u WHERE u.score < ("
                "  SELECT MAX(o.amt) FROM orders o WHERE o.user_id = u.id"
                ")"
            )["rows"]
        )
        self.assertEqual(got_sc, expected_scalar, f"scalar seed={seed}")

        self.db.close()
        _cleanup(self.path)
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)

    def test_random_small_fixed_seeds(self):
        for seed in (1, 2, 3, 7, 42):
            self._run_seed(seed, n_users=12, n_orders=20)

    @pytest.mark.slow
    def test_random_larger_slow(self):
        for seed in (99, 100, 101):
            self._run_seed(seed, n_users=50, n_orders=100)


if __name__ == "__main__":
    unittest.main()
