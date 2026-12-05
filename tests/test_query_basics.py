"""
Tests for query basics (Day 21): column selection / aliases, INSERT with
column lists and multi-row VALUES, full WHERE expressions, and planner
access paths that still prefer PK / index lookups when possible.
"""

from __future__ import annotations

import os
import random
import re
import tempfile
import unittest

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import ColumnCountError, SQLSyntaxError
from pagedb_core.executor import TableInfo, eval_where
from pagedb_core.file_lock import lock_path_for
from pagedb_core.parser import (
    AndWhere,
    BetweenWhere,
    BoolAnd,
    BoolOr,
    CompareWhere,
    EqualWhere,
    InWhere,
    Insert,
    LikeWhere,
    NotWhere,
    RangeWhere,
    Select,
    parse,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    INDEX_LOOKUP,
    PK_POINT_LOOKUP,
    PK_RANGE_SCAN,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


class TestQueryBasicsTokenizer(unittest.TestCase):
    def test_new_operators_and_keywords(self):
        tokens = tokenize(
            "WHERE a != 1 OR b <> 2 AND NOT c < 3 LIKE IN BETWEEN AS"
        )
        ops = [t.value for t in tokens if t.kind == "OP"]
        self.assertEqual(ops, ["!=", "<>", "<"])
        words = [t.value for t in tokens if t.kind == "KEYWORD"]
        for w in ("OR", "NOT", "LIKE", "IN", "BETWEEN", "AS", "AND", "WHERE"):
            self.assertIn(w, words)

    def test_less_greater_without_equals(self):
        tokens = tokenize("id > 5 AND id < 10")
        self.assertEqual(
            [(t.kind, t.value) for t in tokens],
            [
                ("IDENT", "id"),
                ("OP", ">"),
                ("NUMBER", 5),
                ("KEYWORD", "AND"),
                ("IDENT", "id"),
                ("OP", "<"),
                ("NUMBER", 10),
            ],
        )


# ---------------------------------------------------------------------------
# Parser — SELECT columns / aliases, INSERT, WHERE shapes
# ---------------------------------------------------------------------------


class TestQueryBasicsParser(unittest.TestCase):
    def test_select_column_list_and_alias(self):
        stmt = parse(
            tokenize("SELECT name, id AS n FROM users")
        )
        self.assertIsInstance(stmt, Select)
        self.assertEqual(
            stmt.select_list,
            [("name", None), ("id", "n")],
        )
        self.assertIsNone(stmt.aggregate)

    def test_select_star_still_none_list(self):
        stmt = parse(tokenize("SELECT * FROM users"))
        self.assertIsNone(stmt.select_list)

    def test_select_repeated_columns(self):
        stmt = parse(tokenize("SELECT id, id, name FROM t"))
        self.assertEqual(
            stmt.select_list,
            [("id", None), ("id", None), ("name", None)],
        )

    def test_insert_column_list(self):
        stmt = parse(
            tokenize("INSERT INTO users (name, id) VALUES ('A', 1)")
        )
        self.assertIsInstance(stmt, Insert)
        self.assertEqual(stmt.columns, ["name", "id"])
        self.assertEqual(stmt.values, ["A", 1])
        self.assertEqual(stmt.rows, [["A", 1]])

    def test_insert_multi_row(self):
        stmt = parse(
            tokenize(
                "INSERT INTO users VALUES (1, 'A'), (2, 'B'), (3, 'C')"
            )
        )
        self.assertEqual(len(stmt.rows), 3)
        self.assertEqual(stmt.rows[0], [1, "A"])
        self.assertEqual(stmt.rows[2], [3, "C"])
        # Legacy single-row field stays the first tuple.
        self.assertEqual(stmt.values, [1, "A"])

    def test_insert_plain_still_works(self):
        stmt = parse(tokenize("INSERT INTO users VALUES (1, 'Alice')"))
        self.assertIsNone(stmt.columns)
        self.assertEqual(stmt.values, [1, "Alice"])
        self.assertEqual(stmt.rows, [[1, "Alice"]])

    def test_where_or_and_not_parentheses(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM t WHERE NOT id = 1 OR name = 'A' AND score > 0"
            )
        )
        # NOT binds tightest, then AND, then OR:
        # (NOT id=1) OR (name='A' AND score > 0)
        self.assertIsInstance(stmt.where, BoolOr)
        self.assertIsInstance(stmt.where.left, NotWhere)
        self.assertIsInstance(stmt.where.right, BoolAnd)

    def test_where_in_between_like(self):
        stmt = parse(
            tokenize("SELECT * FROM t WHERE name IN ('A', 'B')")
        )
        self.assertIsInstance(stmt.where, InWhere)
        self.assertEqual(stmt.where.values, ["A", "B"])

        stmt = parse(
            tokenize("SELECT * FROM t WHERE id BETWEEN 1 AND 10")
        )
        self.assertIsInstance(stmt.where, BetweenWhere)
        self.assertEqual(stmt.where.low, 1)
        self.assertEqual(stmt.where.high, 10)

        stmt = parse(
            tokenize("SELECT * FROM t WHERE name LIKE 'A%'")
        )
        self.assertIsInstance(stmt.where, LikeWhere)
        self.assertEqual(stmt.where.pattern, "A%")

    def test_old_equality_and_range_shapes_unchanged(self):
        stmt = parse(tokenize("SELECT * FROM t WHERE id = 5"))
        self.assertIsInstance(stmt.where, EqualWhere)

        stmt = parse(
            tokenize("SELECT * FROM t WHERE id >= 10 AND id <= 20")
        )
        self.assertIsInstance(stmt.where, RangeWhere)

        stmt = parse(
            tokenize("SELECT * FROM t WHERE name = 'A' AND age = 1")
        )
        self.assertIsInstance(stmt.where, AndWhere)

    def test_compare_ops(self):
        for op in ("!=", "<>", "<", "<=", ">", ">="):
            stmt = parse(
                tokenize(f"SELECT * FROM t WHERE id {op} 3")
            )
            if op == "=":
                continue
            self.assertIsInstance(stmt.where, CompareWhere)
            self.assertEqual(stmt.where.op, op)


# ---------------------------------------------------------------------------
# WHERE evaluation helpers
# ---------------------------------------------------------------------------


class TestWhereEval(unittest.TestCase):
    def setUp(self):
        self.cols = ["id", "name", "score"]
        self.row = (5, "Alice", 10)

    def test_precedence_not_and_or(self):
        # NOT id = 5 OR name = 'Alice' AND score = 99
        # → (NOT False) OR (True AND False) → True OR False → True
        # Wait: id=5 is True, NOT True = False; name=Alice True; score=99 False
        # False OR (True AND False) = False
        expr = parse(
            tokenize(
                "SELECT * FROM t WHERE NOT id = 5 OR name = 'Alice' "
                "AND score = 99"
            )
        ).where
        self.assertFalse(eval_where(expr, self.cols, self.row))

        # Parentheses change it: NOT (id = 5 OR name = 'Alice') AND score = 10
        expr = parse(
            tokenize(
                "SELECT * FROM t WHERE NOT (id = 5 OR name = 'Alice') "
                "AND score = 10"
            )
        ).where
        self.assertFalse(eval_where(expr, self.cols, self.row))

        expr = parse(
            tokenize(
                "SELECT * FROM t WHERE NOT (id = 1 OR name = 'Bob') "
                "AND score = 10"
            )
        ).where
        self.assertTrue(eval_where(expr, self.cols, self.row))

    def test_int_and_text_comparisons(self):
        cases = [
            ("id = 5", True),
            ("id != 5", False),
            ("id <> 5", False),
            ("id < 5", False),
            ("id <= 5", True),
            ("id > 4", True),
            ("id >= 6", False),
            ("name = 'Alice'", True),
            ("name != 'Bob'", True),
            ("name < 'Bob'", True),  # lexicographic
            ("name > 'Alice'", False),
        ]
        for sql_frag, expected in cases:
            expr = parse(
                tokenize(f"SELECT * FROM t WHERE {sql_frag}")
            ).where
            self.assertEqual(
                eval_where(expr, self.cols, self.row),
                expected,
                msg=sql_frag,
            )

    def test_like_edge_cases(self):
        cases = [
            ("Alice", "Alice", True),
            ("Alice", "A%", True),
            ("Alice", "%ice", True),
            ("Alice", "%", True),
            ("Alice", "A_ice", True),
            ("Alice", "Al_ce", True),
            ("Alice", "Al%", True),
            ("Alice", "_lice", True),
            ("Alice", "Bob%", False),
            ("Alice", "Alic_", True),
            ("Alice", "Alice_", False),
            ("", "%", True),
            ("", "", True),
            ("a", "_", True),
            ("ab", "_", False),
            ("XaYbZ", "%a%b%", True),
        ]
        for value, pattern, expected in cases:
            expr = LikeWhere(column="name", pattern=pattern)
            row = (1, value, 0)
            self.assertEqual(
                eval_where(expr, self.cols, row),
                expected,
                msg=f"{value!r} LIKE {pattern!r}",
            )

    def test_in_and_between(self):
        self.assertTrue(
            eval_where(
                InWhere(column="id", values=[1, 5, 9]),
                self.cols,
                self.row,
            )
        )
        self.assertFalse(
            eval_where(
                InWhere(column="name", values=["Bob", "Carol"]),
                self.cols,
                self.row,
            )
        )
        self.assertTrue(
            eval_where(
                BetweenWhere(column="score", low=10, high=10),
                self.cols,
                self.row,
            )
        )
        self.assertTrue(
            eval_where(
                BetweenWhere(column="id", low=1, high=5),
                self.cols,
                self.row,
            )
        )
        self.assertFalse(
            eval_where(
                BetweenWhere(column="id", low=6, high=9),
                self.cols,
                self.row,
            )
        )


# ---------------------------------------------------------------------------
# Planner / EXPLAIN shapes
# ---------------------------------------------------------------------------


class TestQueryBasicsPlanner(unittest.TestCase):
    def setUp(self):
        self.info = TableInfo(
            "users",
            [("id", "INT"), ("name", "TEXT"), ("score", "INT")],
            root_page=2,
            row_count=100,
        )
        self.tables = {"users": self.info}
        from pagedb_core.executor import IndexInfo

        self.indexes = {
            "idx_name": IndexInfo(
                "idx_name", "users", "name", root_page=5
            ),
        }

    def test_top_level_and_pk_still_point_lookup(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id = 7 AND score > 1"
            )
        )
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, PK_POINT_LOOKUP)
        self.assertIsInstance(plan.condition, EqualWhere)
        self.assertEqual(plan.condition.value, 7)

    def test_between_and_inequalities_are_pk_range(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id BETWEEN 10 AND 20"
            )
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertIsInstance(plan.condition, RangeWhere)
        self.assertEqual(plan.condition.low, 10)
        self.assertEqual(plan.condition.high, 20)

        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id >= 5 AND id < 10"
            )
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.condition.low, 5)
        self.assertEqual(plan.condition.high, 9)

        stmt = parse(
            tokenize("SELECT * FROM users WHERE id > 5 AND id <= 8")
        )
        plan = plan_statement(stmt, self.tables)
        self.assertEqual(plan.access_method, PK_RANGE_SCAN)
        self.assertEqual(plan.condition.low, 6)
        self.assertEqual(plan.condition.high, 8)

    def test_index_lookup_from_and_with_extra(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE name = 'Ada' AND score >= 0"
            )
        )
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, INDEX_LOOKUP)
        self.assertEqual(plan.index_name, "idx_name")

    def test_or_forces_full_scan(self):
        stmt = parse(
            tokenize(
                "SELECT * FROM users WHERE id = 1 OR name = 'Ada'"
            )
        )
        plan = plan_statement(stmt, self.tables, self.indexes)
        self.assertEqual(plan.access_method, FULL_TABLE_SCAN)

    def test_explain_texts_for_shapes(self):
        shapes = [
            (
                "SELECT * FROM users WHERE id = 3",
                PK_POINT_LOOKUP,
                "id = 3",
            ),
            (
                "SELECT * FROM users WHERE id >= 1 AND id <= 5",
                PK_RANGE_SCAN,
                "id >= 1 AND id <= 5",
            ),
            (
                "SELECT * FROM users WHERE name = 'Ada'",
                INDEX_LOOKUP,
                "name = 'Ada'",
            ),
            (
                "SELECT * FROM users WHERE score != 0 AND name LIKE 'A%'",
                FULL_TABLE_SCAN,
                "score != 0",
            ),
        ]
        for sql, method, fragment in shapes:
            stmt = parse(tokenize(sql))
            plan = plan_statement(stmt, self.tables, self.indexes)
            self.assertEqual(plan.access_method, method, msg=sql)
            text = "\n".join(format_plan_lines(plan))
            self.assertIn(f"Plan: {method}", text)
            self.assertIn("Condition:", text)
            self.assertIn(fragment, text)
            self.assertIn("Estimated rows:", text)
            # Rough estimates are documented as approximate.
            self.assertRegex(text, r"Estimated rows: ~\d+")


# ---------------------------------------------------------------------------
# Integration — SELECT / INSERT / WHERE / UPDATE / DELETE / atomicity
# ---------------------------------------------------------------------------


class TestQueryBasicsIntegration(unittest.TestCase):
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

    def _db(self) -> Database:
        return Database(self.path)

    def test_column_selection_aliases_and_unknown(self):
        db = self._db()
        try:
            db.execute(
                "CREATE TABLE users (id INT, name TEXT, score INT)"
            )
            db.execute(
                "INSERT INTO users VALUES (1, 'Ada', 10), (2, 'Bob', 20)"
            )
            res = db.execute("SELECT name, id AS n FROM users WHERE id = 1")
            self.assertEqual(res["columns"], ["name", "n"])
            self.assertEqual(res["rows"], [("Ada", 1)])

            res = db.execute("SELECT id, id FROM users WHERE id = 2")
            self.assertEqual(res["columns"], ["id", "id"])
            self.assertEqual(res["rows"], [(2, 2)])

            res = db.execute("SELECT * FROM users WHERE id = 1")
            self.assertEqual(res["columns"], ["id", "name", "score"])

            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("SELECT nope FROM users")
            self.assertIn("Unknown column", str(ctx.exception))
        finally:
            db.close()

    def test_insert_column_list_and_multi_row(self):
        db = self._db()
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute(
                "INSERT INTO users (name, id) VALUES ('Ada', 1), ('Bob', 2)"
            )
            res = db.execute("SELECT * FROM users")
            self.assertEqual(
                set(res["rows"]),
                {(1, "Ada"), (2, "Bob")},
            )
        finally:
            db.close()

    def test_multi_row_insert_atomic_autocommit(self):
        db = self._db()
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'ok')")
            with self.assertRaises((SQLSyntaxError, ColumnCountError)):
                # Second tuple has a type error → whole statement rolls back.
                db.execute(
                    "INSERT INTO users VALUES (2, 'fine'), (3, 999)"
                )
            res = db.execute("SELECT * FROM users")
            self.assertEqual(res["rows"], [(1, "ok")])
        finally:
            db.close()

    def test_multi_row_insert_atomic_inside_txn_rollback(self):
        db = self._db()
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("BEGIN")
            db.execute(
                "INSERT INTO users VALUES (1, 'A'), (2, 'B')"
            )
            db.execute("ROLLBACK")
            res = db.execute("SELECT * FROM users")
            self.assertEqual(res["rows"], [])
        finally:
            db.close()

    def test_where_shared_by_select_update_delete(self):
        db = self._db()
        try:
            db.execute(
                "CREATE TABLE users (id INT, name TEXT, score INT)"
            )
            db.execute(
                "INSERT INTO users VALUES "
                "(1, 'Ada', 5), (2, 'Bob', 15), (3, 'Cid', 25)"
            )
            res = db.execute(
                "SELECT id FROM users WHERE score BETWEEN 10 AND 20 "
                "OR name LIKE 'A%'"
            )
            self.assertEqual(
                {r[0] for r in res["rows"]},
                {1, 2},
            )

            db.execute(
                "UPDATE users SET name = 'X' WHERE id IN (2, 3) AND score > 20"
            )
            res = db.execute("SELECT * FROM users WHERE name = 'X'")
            self.assertEqual(res["rows"], [(3, "X", 25)])

            db.execute(
                "DELETE FROM users WHERE NOT score < 10 AND name != 'Ada'"
            )
            res = db.execute("SELECT id FROM users")
            self.assertEqual([r[0] for r in res["rows"]], [1])
        finally:
            db.close()

    def test_old_pk_and_index_behavior_unchanged(self):
        db = self._db()
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Ada'), (2, 'Bob')")
            db.execute("CREATE INDEX idx_name ON users (name)")

            expl = db.execute(
                "EXPLAIN SELECT * FROM users WHERE id = 2"
            )
            self.assertIn("PK_POINT_LOOKUP", expl["lines"][0])

            expl = db.execute(
                "EXPLAIN SELECT * FROM users WHERE name = 'Bob'"
            )
            self.assertIn("INDEX_LOOKUP", expl["lines"][0])
            self.assertIn("using idx_name", expl["lines"][0])

            res = db.execute(
                "SELECT * FROM users WHERE id >= 1 AND id <= 2"
            )
            self.assertEqual(len(res["rows"]), 2)
        finally:
            db.close()


def _like_match(value: str, pattern: str) -> bool:
    """Python reference for LIKE with % and _ (no escapes)."""
    i = 0
    parts: list[str] = []
    while i < len(pattern):
        ch = pattern[i]
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
        i += 1
    return re.fullmatch("".join(parts), value) is not None


def _ref_eval(where_sql: str, cols: list[str], row: tuple) -> bool:
    """Evaluate a WHERE fragment against a row with Python operators."""
    env = {c: row[i] for i, c in enumerate(cols)}

    # Tiny recursive descent mirroring SQL precedence for the reference.
    tokens = tokenize("WHERE " + where_sql)
    # Drop the WHERE keyword.
    tokens = tokens[1:]

    class C:
        def __init__(self, toks):
            self.toks = toks
            self.i = 0

        def peek(self):
            return self.toks[self.i] if self.i < len(self.toks) else None

        def next(self):
            t = self.peek()
            self.i += 1
            return t

    cur = C(tokens)

    def parse_or():
        left = parse_and()
        while (
            cur.peek()
            and cur.peek().kind == "KEYWORD"
            and cur.peek().value == "OR"
        ):
            cur.next()
            right = parse_and()
            left = left or right
        return left

    def parse_and():
        left = parse_not()
        while (
            cur.peek()
            and cur.peek().kind == "KEYWORD"
            and cur.peek().value == "AND"
        ):
            cur.next()
            right = parse_not()
            left = left and right
        return left

    def parse_not():
        if (
            cur.peek()
            and cur.peek().kind == "KEYWORD"
            and cur.peek().value == "NOT"
        ):
            cur.next()
            return not parse_not()
        return parse_pred()

    def parse_pred():
        if cur.peek() and cur.peek().kind == "LPAREN":
            cur.next()
            v = parse_or()
            assert cur.next().kind == "RPAREN"
            return v
        col = cur.next().value
        assert isinstance(col, str)
        val = env[col]
        nxt = cur.peek()
        if nxt and nxt.kind == "KEYWORD" and nxt.value == "IN":
            cur.next()
            assert cur.next().kind == "LPAREN"
            values = []
            while True:
                lit = cur.next().value
                values.append(lit)
                if cur.peek() and cur.peek().kind == "COMMA":
                    cur.next()
                    continue
                break
            assert cur.next().kind == "RPAREN"
            return val in values
        if nxt and nxt.kind == "KEYWORD" and nxt.value == "BETWEEN":
            cur.next()
            lo = cur.next().value
            assert cur.next().value == "AND"
            hi = cur.next().value
            return lo <= val <= hi
        if nxt and nxt.kind == "KEYWORD" and nxt.value == "LIKE":
            cur.next()
            pat = cur.next().value
            assert isinstance(pat, str) and isinstance(val, str)
            return _like_match(val, pat)
        op = cur.next().value
        lit = cur.next().value
        if op == "=":
            return val == lit
        if op in ("!=", "<>"):
            return val != lit
        if op == "<":
            return val < lit
        if op == "<=":
            return val <= lit
        if op == ">":
            return val > lit
        if op == ">=":
            return val >= lit
        raise AssertionError(op)

    return parse_or()


class TestRandomizedWhereReference(unittest.TestCase):
    """Results match a Python-evaluated reference on a fixed-seed table."""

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

    @pytest.mark.slow
    def test_randomized_where_matches_python_reference(self):
        rng = random.Random(20261205)
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, name TEXT, score INT)"
            )
            names = ["Ada", "Bob", "Cid", "Dee", "Eve", "Fay"]
            rows = []
            for i in range(1, 81):
                name = names[i % len(names)]
                score = rng.randint(0, 50)
                rows.append((i, name, score))
                db.execute(
                    f"INSERT INTO t VALUES ({i}, '{name}', {score})"
                )

            queries = [
                "id = 10",
                "id != 10",
                "id <> 10",
                "score < 25 AND name = 'Ada'",
                "score >= 40 OR name = 'Eve'",
                "NOT score < 10",
                "(score < 10 OR score > 40) AND name != 'Bob'",
                "id BETWEEN 20 AND 30",
                "name IN ('Ada', 'Dee')",
                "name LIKE 'A%'",
                "name LIKE '_e%'",
                "id > 50 AND id <= 60",
                "NOT (name = 'Cid' OR score BETWEEN 1 AND 5)",
                "score IN (0, 10, 20, 30, 40, 50)",
            ]

            cols = ["id", "name", "score"]
            for frag in queries:
                expected = [
                    r for r in rows if _ref_eval(frag, cols, r)
                ]
                res = db.execute(f"SELECT * FROM t WHERE {frag}")
                self.assertEqual(
                    res["rows"],
                    expected,
                    msg=frag,
                )
        finally:
            db.close()


class TestRandomizedWhereReferenceFast(unittest.TestCase):
    """Smaller fixed-seed check kept in the fast suite."""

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

    def test_small_randomized_where_matches_reference(self):
        rng = random.Random(42)
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, name TEXT, score INT)"
            )
            names = ["Ada", "Bob", "Cid", "Dee"]
            rows = []
            for i in range(1, 25):
                name = names[i % len(names)]
                score = rng.randint(0, 20)
                rows.append((i, name, score))
                db.execute(
                    f"INSERT INTO t VALUES ({i}, '{name}', {score})"
                )

            frags = [
                "id = 3 OR score > 15",
                "name LIKE '%a' OR name LIKE 'B%'",
                "id BETWEEN 5 AND 12 AND NOT score = 0",
                "name IN ('Ada', 'Cid') AND id <> 1",
            ]
            cols = ["id", "name", "score"]
            for frag in frags:
                expected = [
                    r for r in rows if _ref_eval(frag, cols, r)
                ]
                res = db.execute(f"SELECT * FROM t WHERE {frag}")
                self.assertEqual(res["rows"], expected, msg=frag)
        finally:
            db.close()
