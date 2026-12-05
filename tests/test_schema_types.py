"""
Tests for schema and types (Day 22): NULL, constraints, REAL/BOOLEAN,
DROP TABLE, ALTER TABLE ADD COLUMN, format version, crash recovery, and
a randomized NULL-aware reference comparison.
"""

from __future__ import annotations

import os
import random
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import (
    NotNullError,
    SQLSyntaxError,
    UniqueViolationError,
    UnknownTableError,
)
from pagedb_core.executor import eval_where
from pagedb_core.file_lock import lock_path_for
from pagedb_core.pager import FORMAT_VERSION, HEADER_FORMAT, MAGIC, PAGE_SIZE
from pagedb_core.parser import (
    AlterTableAddColumn,
    CreateTable,
    DropTable,
    IsNotNullWhere,
    IsNullWhere,
    Select,
    parse,
)
from pagedb_core.rowcodec import decode_row, encode_row
from pagedb_core.tokenizer import tokenize
from pagedb_core.wal import wal_path_for

ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).resolve().parent / "crash_worker.py"
SUBPROCESS_TIMEOUT = 30


def _db_paths(path: str) -> tuple[str, str]:
    return wal_path_for(path), lock_path_for(path)


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path, self.lock_path = _db_paths(self.path)

    def tearDown(self) -> None:
        for p in (self.path, self.wal_path, self.lock_path):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Tokenizer / parser
# ---------------------------------------------------------------------------


class TestSchemaTypesTokenizer(unittest.TestCase):
    def test_null_real_boolean_keywords(self):
        tokens = tokenize(
            "NULL REAL BOOLEAN TRUE FALSE NOT UNIQUE DEFAULT IS ALTER ADD DROP"
        )
        words = [t.value for t in tokens if t.kind == "KEYWORD"]
        for w in (
            "NULL",
            "REAL",
            "BOOLEAN",
            "TRUE",
            "FALSE",
            "NOT",
            "UNIQUE",
            "DEFAULT",
            "IS",
            "ALTER",
            "ADD",
            "DROP",
        ):
            self.assertIn(w, words)

    def test_float_literal(self):
        tokens = tokenize("1.5 -2.25 0.5")
        floats = [t for t in tokens if t.kind == "FLOAT"]
        self.assertEqual([t.value for t in floats], [1.5, -2.25, 0.5])


class TestSchemaTypesParser(unittest.TestCase):
    def test_create_table_constraints_and_types(self):
        stmt = parse(
            tokenize(
                "CREATE TABLE t ("
                "id INT, "
                "name TEXT NOT NULL, "
                "score REAL DEFAULT 0.0, "
                "flag BOOLEAN DEFAULT FALSE, "
                "email TEXT UNIQUE"
                ")"
            )
        )
        self.assertIsInstance(stmt, CreateTable)
        by_name = {c.name: c for c in stmt.columns}
        self.assertTrue(by_name["name"].not_null)
        self.assertTrue(by_name["score"].has_default)
        self.assertEqual(by_name["score"].default, 0.0)
        self.assertEqual(by_name["flag"].default, False)
        self.assertTrue(by_name["email"].unique)
        self.assertEqual(by_name["score"].col_type, "REAL")
        self.assertEqual(by_name["flag"].col_type, "BOOLEAN")

    def test_drop_table_and_alter(self):
        drop = parse(tokenize("DROP TABLE users"))
        self.assertIsInstance(drop, DropTable)
        self.assertEqual(drop.name, "users")

        alter = parse(
            tokenize(
                "ALTER TABLE users ADD COLUMN nickname TEXT DEFAULT 'x'"
            )
        )
        self.assertIsInstance(alter, AlterTableAddColumn)
        self.assertEqual(alter.table, "users")
        self.assertEqual(alter.column.name, "nickname")
        self.assertTrue(alter.column.has_default)
        self.assertEqual(alter.column.default, "x")

    def test_is_null_predicates(self):
        stmt = parse(tokenize("SELECT * FROM t WHERE name IS NULL"))
        self.assertIsInstance(stmt, Select)
        self.assertIsInstance(stmt.where, IsNullWhere)
        self.assertEqual(stmt.where.column, "name")

        stmt = parse(tokenize("SELECT * FROM t WHERE name IS NOT NULL"))
        self.assertIsInstance(stmt.where, IsNotNullWhere)

    def test_null_true_false_literals_in_insert(self):
        stmt = parse(
            tokenize("INSERT INTO t VALUES (1, NULL, TRUE, FALSE, 1.5)")
        )
        self.assertEqual(stmt.values, [1, None, True, False, 1.5])

    def test_count_column(self):
        stmt = parse(tokenize("SELECT COUNT(name) FROM t"))
        self.assertEqual(stmt.aggregate.func, "COUNT")
        self.assertEqual(stmt.aggregate.column, "name")


# ---------------------------------------------------------------------------
# NULL semantics
# ---------------------------------------------------------------------------


class TestNullSemantics(_TempDb):
    def test_null_literal_insert_and_select(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, NULL)")
            db.execute("INSERT INTO t VALUES (2, 'Ada')")
            rows = db.execute("SELECT * FROM t")["rows"]
            self.assertEqual(rows, [(1, None), (2, "Ada")])
        finally:
            db.close()

    def test_is_null_and_is_not_null(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, NULL), (2, 'Ada')")
            nulls = db.execute("SELECT id FROM t WHERE name IS NULL")["rows"]
            self.assertEqual(nulls, [(1,)])
            present = db.execute(
                "SELECT id FROM t WHERE name IS NOT NULL"
            )["rows"]
            self.assertEqual(present, [(2,)])
        finally:
            db.close()

    def test_comparison_with_null_not_selected(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, score INT)")
            db.execute("INSERT INTO t VALUES (1, NULL), (2, 10)")
            self.assertEqual(
                db.execute("SELECT id FROM t WHERE score = 10")["rows"],
                [(2,)],
            )
            self.assertEqual(
                db.execute("SELECT id FROM t WHERE score = NULL")["rows"],
                [],
            )
            self.assertEqual(
                db.execute("SELECT id FROM t WHERE score != 10")["rows"],
                [],
            )
            self.assertEqual(
                db.execute("SELECT id FROM t WHERE score > 0")["rows"],
                [(2,)],
            )
        finally:
            db.close()

    def test_order_by_nulls_first_asc(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute(
                "INSERT INTO t VALUES (1, 'b'), (2, NULL), (3, 'a')"
            )
            rows = db.execute("SELECT id FROM t ORDER BY name ASC")["rows"]
            self.assertEqual(rows, [(2,), (3,), (1,)])
        finally:
            db.close()

    def test_count_min_max_null_rules(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, score INT)")
            db.execute(
                "INSERT INTO t VALUES (1, NULL), (2, 10), (3, 30), (4, NULL)"
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM t")["rows"], [(4,)]
            )
            self.assertEqual(
                db.execute("SELECT COUNT(score) FROM t")["rows"], [(2,)]
            )
            self.assertEqual(
                db.execute("SELECT MIN(score) FROM t")["rows"], [(10,)]
            )
            self.assertEqual(
                db.execute("SELECT MAX(score) FROM t")["rows"], [(30,)]
            )
            # All NULL → MIN/MAX return no value row? SQL returns NULL.
            db.execute("DELETE FROM t WHERE score IS NOT NULL")
            self.assertEqual(
                db.execute("SELECT MIN(score) FROM t")["rows"], [(None,)]
            )
            self.assertEqual(
                db.execute("SELECT MAX(score) FROM t")["rows"], [(None,)]
            )
        finally:
            db.close()

    def test_eval_where_null_unknown(self):
        # No WHERE → keep the row.
        self.assertTrue(eval_where(None, ["a"], (1,)))
        from pagedb_core.parser import EqualWhere

        self.assertFalse(
            eval_where(EqualWhere("a", None), ["a"], (None,))
        )
        self.assertFalse(
            eval_where(EqualWhere("a", 1), ["a"], (None,))
        )
        self.assertTrue(
            eval_where(IsNullWhere("a"), ["a"], (None,))
        )
        self.assertFalse(
            eval_where(IsNotNullWhere("a"), ["a"], (None,))
        )


# ---------------------------------------------------------------------------
# Constraints
# ---------------------------------------------------------------------------


class TestConstraints(_TempDb):
    def test_not_null_on_insert_and_update(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, name TEXT NOT NULL)"
            )
            with self.assertRaises(NotNullError):
                db.execute("INSERT INTO t VALUES (1, NULL)")
            db.execute("INSERT INTO t VALUES (1, 'Ada')")
            with self.assertRaises(NotNullError):
                db.execute("UPDATE t SET name = NULL WHERE id = 1")
        finally:
            db.close()

    def test_default_fills_omitted_columns(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t ("
                "id INT, name TEXT DEFAULT 'anon', score INT DEFAULT 0)"
            )
            db.execute("INSERT INTO t (id) VALUES (1)")
            rows = db.execute("SELECT * FROM t")["rows"]
            self.assertEqual(rows, [(1, "anon", 0)])
        finally:
            db.close()

    def test_unique_enforced_on_insert_and_update(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, email TEXT UNIQUE)"
            )
            db.execute("INSERT INTO t VALUES (1, 'a@x')")
            with self.assertRaises(UniqueViolationError) as ctx:
                db.execute("INSERT INTO t VALUES (2, 'a@x')")
            self.assertIn("unique", str(ctx.exception).lower())
            db.execute("INSERT INTO t VALUES (2, 'b@x')")
            with self.assertRaises(UniqueViolationError):
                db.execute("UPDATE t SET email = 'a@x' WHERE id = 2")
            # Multiple NULLs are allowed under UNIQUE.
            db.execute("INSERT INTO t VALUES (3, NULL)")
            db.execute("INSERT INTO t VALUES (4, NULL)")
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM t WHERE email IS NULL")[
                    "rows"
                ],
                [(2,)],
            )
            # Auto unique index exists and is usable.
            names = list(db.indexes.keys())
            self.assertTrue(any("email" in n and "uq" in n for n in names))
        finally:
            db.close()

    def test_pk_rejects_null(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            with self.assertRaises(NotNullError):
                db.execute("INSERT INTO t VALUES (NULL, 'x')")
        finally:
            db.close()


# ---------------------------------------------------------------------------
# REAL / BOOLEAN
# ---------------------------------------------------------------------------


class TestRealBoolean(_TempDb):
    def test_store_and_type_check(self):
        db = Database(self.path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, score REAL, ok BOOLEAN)"
            )
            db.execute("INSERT INTO t VALUES (1, 1.5, TRUE)")
            db.execute("INSERT INTO t VALUES (2, 2.0, FALSE)")
            rows = db.execute("SELECT * FROM t")["rows"]
            self.assertEqual(rows[0], (1, 1.5, True))
            self.assertEqual(rows[1], (2, 2.0, False))
            with self.assertRaises(SQLSyntaxError):
                db.execute("INSERT INTO t VALUES (3, 'nope', TRUE)")
            with self.assertRaises(SQLSyntaxError):
                db.execute("INSERT INTO t VALUES (3, 1.0, 'yes')")
        finally:
            db.close()

    def test_int_to_real_promotion_in_comparisons(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, score REAL)")
            db.execute("INSERT INTO t VALUES (1, 10.0), (2, 2.5)")
            rows = db.execute("SELECT id FROM t WHERE score = 10")["rows"]
            self.assertEqual(rows, [(1,)])
            rows = db.execute("SELECT id FROM t WHERE score > 2")["rows"]
            self.assertEqual(rows, [(1,), (2,)])
            db.execute("CREATE TABLE u (id INT, n INT)")
            db.execute("INSERT INTO u VALUES (1, 5)")
            rows = db.execute("SELECT id FROM u WHERE n = 5.0")["rows"]
            self.assertEqual(rows, [(1,)])
        finally:
            db.close()

    def test_value_size_limit_still_enforced(self):
        from pagedb_core.btree import MAX_VALUE_SIZE
        from pagedb_core.errors import ValueTooLongError

        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, blob TEXT)")
            big = "x" * (MAX_VALUE_SIZE + 50)
            with self.assertRaises(ValueTooLongError):
                db.execute(f"INSERT INTO t VALUES (1, '{big}')")
        finally:
            db.close()

    def test_rowcodec_null_real_bool(self):
        payload = encode_row(
            ["TEXT", "REAL", "BOOLEAN"], [None, 3.25, True]
        )
        self.assertEqual(
            decode_row(["TEXT", "REAL", "BOOLEAN"], payload),
            [None, 3.25, True],
        )
        # Old shorter row under a wider schema: decode only stored prefix.
        short = encode_row(["INT"], [None])
        self.assertEqual(decode_row(["INT", "TEXT"], short), [None])


# ---------------------------------------------------------------------------
# DROP TABLE
# ---------------------------------------------------------------------------


class TestDropTable(_TempDb):
    def test_drop_frees_pages_and_indexes(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT UNIQUE)")
            db.execute("INSERT INTO t VALUES (1, 'a'), (2, 'b')")
            free_before = db.free_list.head
            db.execute("DROP TABLE t")
            self.assertNotIn("t", db.tables)
            self.assertEqual(db.indexes, {})
            # Pages from the table + unique index should be on the free list.
            self.assertNotEqual(db.free_list.head, 0)
            self.assertNotEqual(db.free_list.head, free_before)
            with self.assertRaises(UnknownTableError):
                db.execute("SELECT * FROM t")
            # Reuse: create again and insert.
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, 'z')")
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"], [(1, "z")]
            )
        finally:
            db.close()

    def test_drop_rollback_and_reopen(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, 'Ada')")
            db.execute("BEGIN")
            db.execute("DROP TABLE t")
            db.execute("ROLLBACK")
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"], [(1, "Ada")]
            )
        finally:
            db.close()

        db = Database(self.path)
        try:
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"], [(1, "Ada")]
            )
            db.execute("DROP TABLE t")
        finally:
            db.close()

        db = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db.execute("SELECT * FROM t")
        finally:
            db.close()


# ---------------------------------------------------------------------------
# ALTER TABLE ADD COLUMN
# ---------------------------------------------------------------------------


class TestAlterTable(_TempDb):
    def test_add_column_default_without_rewrite(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, 'Ada')")
            version_before = db.tables["t"].schema_version
            db.execute(
                "ALTER TABLE t ADD COLUMN score INT DEFAULT 7"
            )
            self.assertGreater(
                db.tables["t"].schema_version, version_before
            )
            rows = db.execute("SELECT * FROM t")["rows"]
            self.assertEqual(rows, [(1, "Ada", 7)])
            db.execute("INSERT INTO t VALUES (2, 'Bob', 9)")
            self.assertEqual(
                db.execute("SELECT * FROM t WHERE id = 2")["rows"],
                [(2, "Bob", 9)],
            )
        finally:
            db.close()

    def test_add_column_null_default_and_reopen(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, 'Ada')")
            db.execute("ALTER TABLE t ADD COLUMN nickname TEXT")
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"],
                [(1, "Ada", None)],
            )
        finally:
            db.close()

        db = Database(self.path)
        try:
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"],
                [(1, "Ada", None)],
            )
            self.assertEqual(
                db.tables["t"].col_names, ["id", "name", "nickname"]
            )
        finally:
            db.close()

    def test_alter_rollback(self):
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t (id INT, name TEXT)")
            db.execute("INSERT INTO t VALUES (1, 'Ada')")
            db.execute("BEGIN")
            db.execute(
                "ALTER TABLE t ADD COLUMN score INT DEFAULT 1"
            )
            db.execute("ROLLBACK")
            self.assertEqual(db.tables["t"].col_names, ["id", "name"])
            self.assertEqual(
                db.execute("SELECT * FROM t")["rows"], [(1, "Ada")]
            )
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Format version
# ---------------------------------------------------------------------------


class TestFormatVersionSchema(_TempDb):
    def test_format_version_bumped(self):
        self.assertGreaterEqual(FORMAT_VERSION, 7)
        db = Database(self.path)
        try:
            raw = db.pager.read_page(0)
            _m, _ps, _pc, version = struct.unpack_from(HEADER_FORMAT, raw)
            self.assertEqual(version, FORMAT_VERSION)
        finally:
            db.close()

    def test_old_format_rejected(self):
        header = bytearray(PAGE_SIZE)
        header[0:8] = MAGIC
        struct.pack_into("<III", header, 8, PAGE_SIZE, 1, 6)
        with open(self.path, "wb") as f:
            f.write(header)
        with self.assertRaises(ValueError) as ctx:
            Database(self.path)
        self.assertIn(
            "unsupported file format version",
            str(ctx.exception).lower(),
        )


# ---------------------------------------------------------------------------
# Crash recovery around DROP TABLE
# ---------------------------------------------------------------------------


class TestDropTableCrash(unittest.TestCase):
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

    def _run_worker(self, crash_point: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(ROOT) + (
            os.pathsep + existing if existing else ""
        )
        env.pop("PAGEDB_CRASH_AT", None)
        return subprocess.run(
            [sys.executable, str(WORKER), self.path, crash_point],
            env=env,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_TIMEOUT,
        )

    def test_crash_after_drop_table_commit(self):
        result = self._run_worker("after_drop_table")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )
        db = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db.execute("SELECT * FROM doomed")
            # Other table still present.
            rows = db.execute("SELECT * FROM keep")["rows"]
            self.assertEqual(rows, [(1, "ok")])
        finally:
            db.close()

    def test_crash_mid_drop_table_transaction(self):
        result = self._run_worker("mid_drop_table")
        self.assertEqual(
            result.returncode,
            1,
            msg=f"stderr={result.stderr!r} stdout={result.stdout!r}",
        )
        db = Database(self.path)
        try:
            # Uncommitted DROP must be undone — table still there.
            rows = db.execute("SELECT * FROM doomed")["rows"]
            self.assertEqual(rows, [(1, "x")])
        finally:
            db.close()


# ---------------------------------------------------------------------------
# Randomized vs Python reference (NULLs), fixed seeds
# ---------------------------------------------------------------------------


def _ref_eval(op: str, left, right) -> bool:
    """SQL-ish: comparison with NULL is unknown → False for WHERE."""
    if left is None or right is None:
        return False
    if isinstance(left, int) and isinstance(right, float):
        left = float(left)
    if isinstance(right, int) and isinstance(left, float):
        right = float(right)
    if op == "=":
        return left == right
    if op in ("!=", "<>"):
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    raise AssertionError(op)


class TestRandomizedNullReference(_TempDb):
    def _run_seed(self, seed: int, ops: int) -> None:
        rng = random.Random(seed)
        ref: dict[int, tuple] = {}
        db = Database(self.path + f".{seed}")
        path = self.path + f".{seed}"
        wal, lock = _db_paths(path)
        try:
            db.execute(
                "CREATE TABLE t (id INT, name TEXT, score INT, flag BOOLEAN)"
            )
            next_id = 1
            for _ in range(ops):
                action = rng.choice(
                    ["insert", "update", "delete", "select"]
                )
                if action == "insert" or not ref:
                    name = rng.choice([None, "a", "b", "c", "d"])
                    score = rng.choice([None, 0, 1, 2, 5, 10])
                    flag = rng.choice([None, True, False])
                    name_sql = "NULL" if name is None else f"'{name}'"
                    score_sql = "NULL" if score is None else str(score)
                    if flag is None:
                        flag_sql = "NULL"
                    else:
                        flag_sql = "TRUE" if flag else "FALSE"
                    db.execute(
                        f"INSERT INTO t VALUES ({next_id}, {name_sql}, "
                        f"{score_sql}, {flag_sql})"
                    )
                    ref[next_id] = (next_id, name, score, flag)
                    next_id += 1
                elif action == "delete" and ref:
                    pk = rng.choice(list(ref.keys()))
                    db.execute(f"DELETE FROM t WHERE id = {pk}")
                    del ref[pk]
                elif action == "update" and ref:
                    pk = rng.choice(list(ref.keys()))
                    new_score = rng.choice([None, 0, 3, 7, 9])
                    score_sql = (
                        "NULL" if new_score is None else str(new_score)
                    )
                    db.execute(
                        f"UPDATE t SET score = {score_sql} WHERE id = {pk}"
                    )
                    old = ref[pk]
                    ref[pk] = (old[0], old[1], new_score, old[3])
                else:
                    # SELECT with NULL-aware filter
                    mode = rng.choice(
                        ["is_null", "eq", "gt", "count_col"]
                    )
                    if mode == "is_null":
                        got = {
                            r[0]
                            for r in db.execute(
                                "SELECT id FROM t WHERE name IS NULL"
                            )["rows"]
                        }
                        expect = {
                            k for k, v in ref.items() if v[1] is None
                        }
                        self.assertEqual(got, expect)
                    elif mode == "eq":
                        lit = rng.choice([None, 0, 1, 5, 10])
                        lit_sql = "NULL" if lit is None else str(lit)
                        got = {
                            r[0]
                            for r in db.execute(
                                f"SELECT id FROM t WHERE score = {lit_sql}"
                            )["rows"]
                        }
                        expect = {
                            k
                            for k, v in ref.items()
                            if _ref_eval("=", v[2], lit)
                        }
                        self.assertEqual(got, expect)
                    elif mode == "gt":
                        lit = rng.choice([0, 1, 5])
                        got = {
                            r[0]
                            for r in db.execute(
                                f"SELECT id FROM t WHERE score > {lit}"
                            )["rows"]
                        }
                        expect = {
                            k
                            for k, v in ref.items()
                            if _ref_eval(">", v[2], lit)
                        }
                        self.assertEqual(got, expect)
                    else:
                        got = db.execute("SELECT COUNT(score) FROM t")[
                            "rows"
                        ][0][0]
                        expect = sum(
                            1 for v in ref.values() if v[2] is not None
                        )
                        self.assertEqual(got, expect)

            # Final full dump vs reference.
            rows = db.execute("SELECT * FROM t ORDER BY id")["rows"]
            expect_rows = [ref[k] for k in sorted(ref)]
            self.assertEqual(rows, expect_rows)
        finally:
            db.close()
            for p in (path, wal, lock):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    def test_randomized_null_reference_fast(self):
        for seed in (22, 122, 222):
            self._run_seed(seed, ops=40)

    @pytest.mark.slow
    def test_randomized_null_reference_slow(self):
        for seed in (1022, 2022, 3022, 4022):
            self._run_seed(seed, ops=250)
