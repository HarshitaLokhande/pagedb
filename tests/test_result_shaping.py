"""
Tests for result shaping (Day 23): DISTINCT, SUM/AVG, GROUP BY, HAVING.

Covers parse/plan/execute, NULL and empty-table edges, NULL group keys,
EXPLAIN GROUP/SORT steps, and a fixed-seed randomized check against a
Python reference (collections / itertools).  Suites over 5 seconds are
marked @pytest.mark.slow.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from collections import defaultdict
from itertools import groupby
from random import Random

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import SQLSyntaxError
from pagedb_core.executor import TableInfo
from pagedb_core.file_lock import lock_path_for
from pagedb_core.parser import (
    Aggregate,
    AggCompareWhere,
    OrderBy,
    Select,
    SelectItem,
    parse,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import tokenize
from pagedb_core.wal import wal_path_for


# ---------------------------------------------------------------------------
# Tokenizer / parser
# ---------------------------------------------------------------------------


class TestResultShapingParser(unittest.TestCase):
    def test_distinct_keywords_and_flag(self):
        tokens = tokenize("SELECT DISTINCT name FROM t")
        values = [t.value for t in tokens if t.kind == "KEYWORD"]
        self.assertIn("DISTINCT", values)

        stmt = parse(tokenize("SELECT DISTINCT name, city FROM t"))
        self.assertIsInstance(stmt, Select)
        self.assertTrue(stmt.distinct)
        self.assertEqual(
            stmt.select_list, [("name", None), ("city", None)]
        )

    def test_count_distinct(self):
        stmt = parse(tokenize("SELECT COUNT(DISTINCT name) FROM t"))
        self.assertEqual(
            stmt.aggregate,
            Aggregate(func="COUNT", column="name", distinct=True),
        )

    def test_sum_avg_parse(self):
        stmt = parse(tokenize("SELECT SUM(score) FROM t"))
        self.assertEqual(
            stmt.aggregate, Aggregate(func="SUM", column="score")
        )
        stmt = parse(tokenize("SELECT AVG(score) FROM t"))
        self.assertEqual(
            stmt.aggregate, Aggregate(func="AVG", column="score")
        )

    def test_group_by_having_parse(self):
        stmt = parse(
            tokenize(
                "SELECT city, COUNT(*) AS n, SUM(score) "
                "FROM t GROUP BY city HAVING COUNT(*) > 1 "
                "ORDER BY n DESC LIMIT 2"
            )
        )
        self.assertEqual(stmt.group_by, ["city"])
        self.assertIsNotNone(stmt.having)
        self.assertIsInstance(stmt.having, AggCompareWhere)
        self.assertEqual(stmt.having.aggregate.func, "COUNT")
        self.assertEqual(stmt.order_by.column, "n")
        self.assertEqual(stmt.order_by.direction, "DESC")
        self.assertEqual(stmt.limit, 2)
        self.assertIsNotNone(stmt.select_items)
        self.assertEqual(len(stmt.select_items), 3)
        self.assertEqual(stmt.select_items[0].column, "city")
        self.assertEqual(stmt.select_items[1].alias, "n")
        self.assertEqual(stmt.select_items[2].aggregate.func, "SUM")

    def test_group_by_multiple_columns(self):
        stmt = parse(
            tokenize(
                "SELECT a, b, COUNT(*) FROM t GROUP BY a, b"
            )
        )
        self.assertEqual(stmt.group_by, ["a", "b"])

    def test_order_by_aggregate_expression(self):
        stmt = parse(
            tokenize(
                "SELECT city, SUM(score) FROM t "
                "GROUP BY city ORDER BY SUM(score) DESC"
            )
        )
        self.assertIsNotNone(stmt.order_by.aggregate)
        self.assertEqual(stmt.order_by.aggregate.func, "SUM")
        self.assertEqual(stmt.order_by.column, "SUM(score)")

    def test_mix_without_group_by_raises(self):
        with self.assertRaises(SQLSyntaxError) as ctx:
            parse(tokenize("SELECT city, COUNT(*) FROM t"))
        self.assertIn("GROUP BY", str(ctx.exception).upper())

    def test_global_aggregate_order_by_still_raises(self):
        with self.assertRaises(SQLSyntaxError) as ctx:
            parse(tokenize("SELECT COUNT(*) FROM t ORDER BY id"))
        msg = str(ctx.exception).lower()
        self.assertTrue("order" in msg or "aggregate" in msg)


# ---------------------------------------------------------------------------
# Planner / EXPLAIN
# ---------------------------------------------------------------------------


class TestResultShapingPlanner(unittest.TestCase):
    def setUp(self):
        self.info = TableInfo(
            "sales",
            [
                ("id", "INT"),
                ("city", "TEXT"),
                ("score", "INT"),
                ("amt", "REAL"),
            ],
            root_page=2,
            row_count=20,
        )
        self.tables = {"sales": self.info}

    def test_explain_group_and_sort(self):
        stmt = parse(
            tokenize(
                "SELECT city, SUM(score) FROM sales "
                "GROUP BY city ORDER BY city"
            )
        )
        plan = plan_statement(stmt, self.tables)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Group: hash aggregate by city", text)
        self.assertIn("SORT", text)
        self.assertTrue(plan.needs_sort)

    def test_explain_group_order_by_pk_no_sort(self):
        stmt = parse(
            tokenize(
                "SELECT id, COUNT(*) FROM sales "
                "GROUP BY id ORDER BY id"
            )
        )
        plan = plan_statement(stmt, self.tables)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Group: hash aggregate by id", text)
        self.assertIn("Order: id ASC (no sort)", text)
        self.assertFalse(plan.needs_sort)

    def test_explain_distinct(self):
        stmt = parse(tokenize("SELECT DISTINCT city FROM sales"))
        plan = plan_statement(stmt, self.tables)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Distinct: yes", text)

    def test_explain_having(self):
        stmt = parse(
            tokenize(
                "SELECT city, COUNT(*) FROM sales "
                "GROUP BY city HAVING COUNT(*) > 1"
            )
        )
        plan = plan_statement(stmt, self.tables)
        text = "\n".join(format_plan_lines(plan))
        self.assertIn("Having:", text)
        self.assertIn("COUNT(*)", text)

    def test_plain_column_not_in_group_by_raises(self):
        stmt = parse(
            tokenize(
                "SELECT city, score, COUNT(*) FROM sales GROUP BY city"
            )
        )
        with self.assertRaises(SQLSyntaxError) as ctx:
            plan_statement(stmt, self.tables)
        msg = str(ctx.exception).lower()
        self.assertTrue(
            "group" in msg and ("score" in msg or "appear" in msg)
        )

    def test_sum_avg_plan_is_scan(self):
        for sql in (
            "SELECT SUM(score) FROM sales",
            "SELECT AVG(amt) FROM sales",
            "SELECT COUNT(DISTINCT city) FROM sales",
        ):
            plan = plan_statement(parse(tokenize(sql)), self.tables)
            self.assertEqual(plan.access_method, FULL_TABLE_SCAN)
            text = "\n".join(format_plan_lines(plan))
            self.assertIn("Aggregate:", text)


# ---------------------------------------------------------------------------
# Integration
# ---------------------------------------------------------------------------


class TestResultShapingExecution(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)
        self.lock_path = lock_path_for(self.path)

    def tearDown(self):
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _db(self) -> Database:
        return Database(self.path)

    def _seed(self, db: Database) -> None:
        db.execute(
            "CREATE TABLE sales ("
            "id INT, city TEXT, score INT, amt REAL)"
        )
        rows = [
            (1, "A", 10, 1.5),
            (2, "B", 20, 2.5),
            (3, "A", 30, 3.5),
            (4, "B", 40, None),
            (5, "A", None, 5.5),
            (6, None, 60, 6.5),
            (7, "B", 20, 2.5),
        ]
        for r in rows:
            city = "NULL" if r[1] is None else f"'{r[1]}'"
            score = "NULL" if r[2] is None else str(r[2])
            amt = "NULL" if r[3] is None else str(r[3])
            db.execute(
                f"INSERT INTO sales VALUES ({r[0]}, {city}, {score}, {amt})"
            )

    def test_distinct_single_and_multi(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute("SELECT DISTINCT city FROM sales ORDER BY city")
            # NULL sorts first for ASC
            self.assertEqual(
                res["rows"],
                [(None,), ("A",), ("B",)],
            )
            res = db.execute("SELECT DISTINCT city, score FROM sales")
            self.assertEqual(len(res["rows"]), 6)
            self.assertEqual(len(set(res["rows"])), 6)
        finally:
            db.close()

    def test_count_distinct(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute("SELECT COUNT(DISTINCT city) FROM sales")
            # A, B, and NULL is ignored → 2
            self.assertEqual(res["rows"], [(2,)])
            res = db.execute("SELECT COUNT(DISTINCT score) FROM sales")
            # 10,20,30,40,60 (NULL ignored); 20 appears twice → 5
            self.assertEqual(res["rows"], [(5,)])
        finally:
            db.close()

    def test_sum_avg_null_and_empty(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute("SELECT SUM(score) FROM sales")
            # 10+20+30+40+60+20 = 180 (NULL ignored; 20 appears twice)
            self.assertEqual(res["rows"], [(180,)])

            res = db.execute("SELECT AVG(score) FROM sales")
            self.assertEqual(res["columns"], ["AVG(score)"])
            self.assertAlmostEqual(res["rows"][0][0], 180 / 6)

            res = db.execute("SELECT SUM(amt) FROM sales")
            self.assertAlmostEqual(res["rows"][0][0], 1.5 + 2.5 + 3.5 + 5.5 + 6.5 + 2.5)

            res = db.execute(
                "SELECT SUM(score) FROM sales WHERE id = 5"
            )
            # only NULL score → NULL
            self.assertEqual(res["rows"], [(None,)])

            db.execute("CREATE TABLE empty (id INT, n INT)")
            res = db.execute("SELECT SUM(n) FROM empty")
            self.assertEqual(res["rows"], [(None,)])
            res = db.execute("SELECT AVG(n) FROM empty")
            self.assertEqual(res["rows"], [(None,)])
            res = db.execute("SELECT COUNT(*) FROM empty")
            self.assertEqual(res["rows"], [(0,)])
        finally:
            db.close()

    def test_sum_avg_type_check(self):
        db = self._db()
        try:
            self._seed(db)
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("SELECT SUM(city) FROM sales")
            self.assertIn("INT", str(ctx.exception).upper())
        finally:
            db.close()

    def test_group_by_aggregates(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute(
                "SELECT city, COUNT(*) AS n, SUM(score) AS s "
                "FROM sales GROUP BY city ORDER BY city"
            )
            self.assertEqual(res["columns"], ["city", "n", "s"])
            # NULL group, A, B
            by_city = {row[0]: row for row in res["rows"]}
            self.assertEqual(by_city[None][1], 1)
            self.assertEqual(by_city[None][2], 60)
            self.assertEqual(by_city["A"][1], 3)
            self.assertEqual(by_city["A"][2], 40)  # 10+30, NULL ignored
            self.assertEqual(by_city["B"][1], 3)
            self.assertEqual(by_city["B"][2], 80)  # 20+40+20
        finally:
            db.close()

    def test_group_by_null_keys(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute(
                "SELECT city, COUNT(*) FROM sales "
                "GROUP BY city HAVING city IS NULL"
            )
            self.assertEqual(res["rows"], [(None, 1)])
        finally:
            db.close()

    def test_having_on_aggregate_and_group_col(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute(
                "SELECT city, COUNT(*) AS n FROM sales "
                "GROUP BY city HAVING COUNT(*) > 1 ORDER BY city"
            )
            self.assertEqual(
                [(r[0], r[1]) for r in res["rows"]],
                [("A", 3), ("B", 3)],
            )
            res = db.execute(
                "SELECT city, COUNT(*) FROM sales "
                "GROUP BY city HAVING city = 'A'"
            )
            self.assertEqual(res["rows"], [("A", 3)])
        finally:
            db.close()

    def test_order_limit_on_groups_with_alias_and_agg(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute(
                "SELECT city, SUM(score) AS total FROM sales "
                "GROUP BY city ORDER BY total DESC LIMIT 2"
            )
            self.assertEqual(len(res["rows"]), 2)
            self.assertEqual(res["rows"][0][0], "B")
            self.assertEqual(res["rows"][0][1], 80)

            res = db.execute(
                "SELECT city, SUM(score) FROM sales "
                "GROUP BY city ORDER BY SUM(score) ASC LIMIT 1"
            )
            # NULL group has 60; A has 40 — A is smallest non-null sum...
            # Actually ASC: NULL keys first for city order? We're ordering by SUM.
            # A=40, NULL=60, B=80 → A first
            self.assertEqual(res["rows"], [("A", 40)])
        finally:
            db.close()

    def test_multi_column_group_by(self):
        db = self._db()
        try:
            self._seed(db)
            res = db.execute(
                "SELECT city, score, COUNT(*) FROM sales "
                "GROUP BY city, score"
            )
            # Distinct (city, score) pairs with counts
            self.assertTrue(all(r[2] >= 1 for r in res["rows"]))
            # (B, 20) appears twice in source → count 2
            pair_counts = {(r[0], r[1]): r[2] for r in res["rows"]}
            self.assertEqual(pair_counts[("B", 20)], 2)
        finally:
            db.close()

    def test_explain_matches_executor_plan(self):
        db = self._db()
        try:
            self._seed(db)
            explain = db.execute(
                "EXPLAIN SELECT id, COUNT(*) FROM sales "
                "GROUP BY id ORDER BY id LIMIT 3"
            )
            text = "\n".join(explain["lines"])
            self.assertIn("Group: hash aggregate by id", text)
            self.assertIn("Order: id ASC (no sort)", text)
            self.assertIn("Limit: 3", text)

            res = db.execute(
                "SELECT id, COUNT(*) FROM sales "
                "GROUP BY id ORDER BY id LIMIT 3"
            )
            self.assertEqual([r[0] for r in res["rows"]], [1, 2, 3])
            self.assertTrue(all(r[1] == 1 for r in res["rows"]))
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Randomized reference (collections / itertools)
# ---------------------------------------------------------------------------


def _ref_group_sum(
    rows: list[tuple],
    city_i: int,
    score_i: int,
) -> list[tuple]:
    """Reference: GROUP BY city → (city, COUNT(*), SUM(score))."""
    buckets: dict = defaultdict(lambda: [0, 0])  # count, sum
    for row in rows:
        key = row[city_i]
        buckets[key][0] += 1
        if row[score_i] is not None:
            buckets[key][1] += row[score_i]
    out = [(k, v[0], v[1]) for k, v in buckets.items()]

    def sort_key(item):
        city = item[0]
        # NULLS FIRST like ASC
        return (city is not None, city if city is not None else "")

    out.sort(key=sort_key)
    return out


def _ref_distinct(rows: list[tuple], indices: list[int]) -> list[tuple]:
    seen = set()
    out = []
    for row in rows:
        proj = tuple(row[i] for i in indices)
        if proj not in seen:
            seen.add(proj)
            out.append(proj)
    return out


class TestResultShapingRandomized(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)
        self.lock_path = lock_path_for(self.path)

    def tearDown(self):
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _populate(self, db: Database, rng: Random, n: int) -> list[tuple]:
        db.execute(
            "CREATE TABLE t (id INT, city TEXT, score INT, tag TEXT)"
        )
        cities = ["A", "B", "C", None]
        tags = ["x", "y", None]
        rows = []
        db.execute("BEGIN")
        for i in range(1, n + 1):
            city = rng.choice(cities)
            score = rng.choice([None, rng.randint(0, 50)])
            tag = rng.choice(tags)
            rows.append((i, city, score, tag))
            city_sql = "NULL" if city is None else f"'{city}'"
            score_sql = "NULL" if score is None else str(score)
            tag_sql = "NULL" if tag is None else f"'{tag}'"
            db.execute(
                f"INSERT INTO t VALUES ({i}, {city_sql}, {score_sql}, {tag_sql})"
            )
        db.execute("COMMIT")
        return rows

    def test_random_group_and_distinct_fast(self):
        rng = Random(42)
        db = Database(self.path)
        try:
            rows = self._populate(db, rng, 24)
            got = db.execute(
                "SELECT city, COUNT(*) AS n, SUM(score) AS s "
                "FROM t GROUP BY city ORDER BY city"
            )
            expected = _ref_group_sum(rows, 1, 2)
            self.assertEqual(
                [(r[0], r[1], r[2]) for r in got["rows"]],
                expected,
            )

            got_d = db.execute("SELECT DISTINCT city, tag FROM t")
            ref_d = _ref_distinct(rows, [1, 3])
            self.assertEqual(set(got_d["rows"]), set(ref_d))

            def nulls_first_pair(t):
                a, b = t
                return (
                    (a is not None, a if a is not None else ""),
                    (b is not None, b if b is not None else ""),
                )

            # itertools.groupby check on sorted projected pairs
            sorted_pairs = sorted(
                ((r[1], r[3]) for r in rows), key=nulls_first_pair
            )
            group_keys = [k for k, _ in groupby(sorted_pairs)]
            self.assertEqual(set(group_keys), set(ref_d))
        finally:
            db.close()

    @pytest.mark.slow
    def test_random_group_and_distinct_slow(self):
        rng = Random(20261205)
        db = Database(self.path)
        try:
            rows = self._populate(db, rng, 200)
            got = db.execute(
                "SELECT city, COUNT(*) AS n, SUM(score) AS s "
                "FROM t GROUP BY city ORDER BY city"
            )
            expected = _ref_group_sum(rows, 1, 2)
            self.assertEqual(
                [(r[0], r[1], r[2]) for r in got["rows"]],
                expected,
            )

            got = db.execute(
                "SELECT city, tag, COUNT(*) FROM t "
                "GROUP BY city, tag"
            )
            buckets: dict = defaultdict(int)
            for r in rows:
                buckets[(r[1], r[3])] += 1
            self.assertEqual(
                {(r[0], r[1]): r[2] for r in got["rows"]},
                dict(buckets),
            )
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
