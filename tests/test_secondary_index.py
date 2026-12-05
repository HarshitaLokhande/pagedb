"""
Secondary indexes — storage and maintenance (Day 19).

CREATE / DROP INDEX, catalog persistence, index_lookup, and keeping
indexes in sync on INSERT / UPDATE / DELETE (including rollback,
reopen, and crash recovery). Planner use of indexes is Day 20.
"""

from __future__ import annotations

import os
import random
import struct
import tempfile
import unittest

import pytest

from pagedb_core.database import Database
from pagedb_core.errors import (
    DuplicateIndexError,
    SQLSyntaxError,
    UnknownIndexError,
    UnknownTableError,
)
from pagedb_core.file_lock import lock_path_for
from pagedb_core.pager import FORMAT_VERSION, HEADER_FORMAT, MAGIC, PAGE_SIZE
from pagedb_core.parser import CreateIndex, DropIndex, parse
from pagedb_core.tokenizer import Token, tokenize
from pagedb_core.wal import wal_path_for


class TestIndexSQL(unittest.TestCase):
    """Tokenizer and parser for CREATE INDEX / DROP INDEX."""

    def test_tokenize_index_keywords(self):
        tokens = tokenize("CREATE INDEX idx ON users (name)")
        self.assertEqual(
            tokens,
            [
                Token("KEYWORD", "CREATE"),
                Token("KEYWORD", "INDEX"),
                Token("IDENT", "idx"),
                Token("KEYWORD", "ON"),
                Token("IDENT", "users"),
                Token("LPAREN", "("),
                Token("IDENT", "name"),
                Token("RPAREN", ")"),
            ],
        )
        tokens = tokenize("DROP INDEX idx")
        self.assertEqual(
            tokens,
            [
                Token("KEYWORD", "DROP"),
                Token("KEYWORD", "INDEX"),
                Token("IDENT", "idx"),
            ],
        )

    def test_parse_create_index(self):
        stmt = parse(tokenize("CREATE INDEX idx_name ON users (name)"))
        self.assertIsInstance(stmt, CreateIndex)
        self.assertEqual(stmt.name, "idx_name")
        self.assertEqual(stmt.table, "users")
        self.assertEqual(stmt.column, "name")

    def test_parse_drop_index(self):
        stmt = parse(tokenize("DROP INDEX idx_name"))
        self.assertIsInstance(stmt, DropIndex)
        self.assertEqual(stmt.name, "idx_name")

    def test_keywords_case_insensitive(self):
        stmt = parse(tokenize("create index Idx On Users (Name)"))
        self.assertIsInstance(stmt, CreateIndex)
        self.assertEqual(stmt.name, "Idx")
        self.assertEqual(stmt.table, "Users")
        self.assertEqual(stmt.column, "Name")


class TestSecondaryIndex(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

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

    # ------------------------------------------------------------------
    # CREATE on empty / non-empty
    # ------------------------------------------------------------------

    def test_create_index_on_empty_table(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            result = db.execute("CREATE INDEX idx_name ON users (name)")
            self.assertTrue(result["ok"])
            self.assertEqual(result["action"], "create_index")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [])
        finally:
            db.close()

    def test_create_index_on_nonempty_table(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("INSERT INTO users VALUES (3, 'Alice')")
            db.execute("CREATE INDEX idx_name ON users (name)")

            self.assertEqual(sorted(db.index_lookup("idx_name", "Alice")), [1, 3])
            self.assertEqual(db.index_lookup("idx_name", "Bob"), [2])
            self.assertEqual(db.index_lookup("idx_name", "Zed"), [])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Lookup after insert / update / delete
    # ------------------------------------------------------------------

    def test_lookup_after_insert(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("INSERT INTO users VALUES (10, 'Carol')")
            db.execute("INSERT INTO users VALUES (20, 'Carol')")
            self.assertEqual(sorted(db.index_lookup("idx_name", "Carol")), [10, 20])
        finally:
            db.close()

    def test_lookup_after_update_indexed_column(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("CREATE INDEX idx_name ON users (name)")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])

            db.execute("UPDATE users SET name = 'Alicia' WHERE id = 1")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [])
            self.assertEqual(db.index_lookup("idx_name", "Alicia"), [1])
        finally:
            db.close()

    def test_lookup_after_delete(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Alice')")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("DELETE FROM users WHERE id = 1")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [2])
            db.execute("DELETE FROM users WHERE id = 2")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [])
        finally:
            db.close()

    def test_update_non_indexed_column_leaves_index(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT, age INT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice', 30)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("UPDATE users SET age = 31 WHERE id = 1")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # ROLLBACK
    # ------------------------------------------------------------------

    def test_rollback_undoes_insert_index_entry(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")

            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            self.assertEqual(db.index_lookup("idx_name", "Bob"), [2])
            db.execute("ROLLBACK")

            self.assertEqual(db.index_lookup("idx_name", "Bob"), [])
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])
        finally:
            db.close()

    def test_rollback_undoes_create_index(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("BEGIN")
            db.execute("CREATE INDEX idx_name ON users (name)")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])
            db.execute("ROLLBACK")

            with self.assertRaises(UnknownIndexError):
                db.index_lookup("idx_name", "Alice")
        finally:
            db.close()

    def test_rollback_undoes_drop_index(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("CREATE INDEX idx_name ON users (name)")

            db.execute("BEGIN")
            db.execute("DROP INDEX idx_name")
            with self.assertRaises(UnknownIndexError):
                db.index_lookup("idx_name", "Alice")
            db.execute("ROLLBACK")

            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Reopen + crash recovery
    # ------------------------------------------------------------------

    def test_reopen_restores_indexes(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("CREATE INDEX idx_name ON users (name)")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            self.assertEqual(db2.index_lookup("idx_name", "Alice"), [1])
            self.assertEqual(db2.index_lookup("idx_name", "Bob"), [2])
            db2.execute("INSERT INTO users VALUES (3, 'Alice')")
            self.assertEqual(sorted(db2.index_lookup("idx_name", "Alice")), [1, 3])
        finally:
            db2.close()

    def test_crash_open_transaction_discards_index_changes(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (2, 'Bob')")
            db.execute("UPDATE users SET name = 'Alicia' WHERE id = 1")
            # Close without COMMIT — WAL has no commit marker.
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            rows = db2.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
            self.assertEqual(db2.index_lookup("idx_name", "Alice"), [1])
            self.assertEqual(db2.index_lookup("idx_name", "Bob"), [])
            self.assertEqual(db2.index_lookup("idx_name", "Alicia"), [])
        finally:
            db2.close()

    def test_committed_index_survives_reopen_after_wal_style_close(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            db.execute("BEGIN")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("COMMIT")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            self.assertEqual(db2.index_lookup("idx_name", "Alice"), [1])
        finally:
            db2.close()

    # ------------------------------------------------------------------
    # DROP
    # ------------------------------------------------------------------

    def test_drop_index(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
            db.execute("CREATE INDEX idx_name ON users (name)")
            result = db.execute("DROP INDEX idx_name")
            self.assertTrue(result["ok"])
            self.assertEqual(result["action"], "drop_index")

            with self.assertRaises(UnknownIndexError):
                db.index_lookup("idx_name", "Alice")

            # Table data still there; can create the index again.
            rows = db.execute("SELECT * FROM users")["rows"]
            self.assertEqual(rows, [(1, "Alice")])
            db.execute("CREATE INDEX idx_name ON users (name)")
            self.assertEqual(db.index_lookup("idx_name", "Alice"), [1])
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Errors
    # ------------------------------------------------------------------

    def test_create_index_unknown_table(self) -> None:
        db = Database(self.path)
        try:
            with self.assertRaises(UnknownTableError):
                db.execute("CREATE INDEX idx ON missing (name)")
        finally:
            db.close()

    def test_create_index_unknown_column(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            with self.assertRaises(SQLSyntaxError):
                db.execute("CREATE INDEX idx ON users (nope)")
        finally:
            db.close()

    def test_create_index_on_primary_key_refused(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("CREATE INDEX idx ON users (id)")
            self.assertIn("primary key", str(ctx.exception).lower())
        finally:
            db.close()

    def test_duplicate_index_name(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE TABLE other (id INT, city TEXT)")
            db.execute("CREATE INDEX idx ON users (name)")
            with self.assertRaises(DuplicateIndexError):
                db.execute("CREATE INDEX idx ON other (city)")
        finally:
            db.close()

    def test_drop_missing_index(self) -> None:
        db = Database(self.path)
        try:
            with self.assertRaises(UnknownIndexError):
                db.execute("DROP INDEX missing")
        finally:
            db.close()

    def test_pk_out_of_range_with_index(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("CREATE INDEX idx_name ON users (name)")
            with self.assertRaises(SQLSyntaxError) as ctx:
                db.execute("INSERT INTO users VALUES (-1, 'x')")
            msg = str(ctx.exception).lower()
            self.assertTrue("primary key" in msg or "2**31" in msg or "index" in msg)

            with self.assertRaises(SQLSyntaxError):
                db.execute(f"INSERT INTO users VALUES ({2**31}, 'x')")
        finally:
            db.close()

    def test_create_index_refuses_out_of_range_pk_rows(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            # No index yet — large / negative PK is allowed.
            db.execute(f"INSERT INTO users VALUES ({2**31}, 'x')")
            with self.assertRaises(SQLSyntaxError):
                db.execute("CREATE INDEX idx_name ON users (name)")
        finally:
            db.close()

    def test_format_version_bumped(self) -> None:
        self.assertGreaterEqual(FORMAT_VERSION, 6)
        db = Database(self.path)
        try:
            raw = db.pager.read_page(0)
            _magic, _ps, _pc, version = struct.unpack_from(HEADER_FORMAT, raw)
            self.assertEqual(version, FORMAT_VERSION)
        finally:
            db.close()

    def test_old_format_version_still_rejected(self) -> None:
        header = bytearray(PAGE_SIZE)
        header[0:8] = MAGIC
        struct.pack_into("<III", header, 8, PAGE_SIZE, 1, 5)
        with open(self.path, "wb") as f:
            f.write(header)
        with self.assertRaises(ValueError) as ctx:
            Database(self.path)
        self.assertIn("unsupported file format version", str(ctx.exception).lower())

    # ------------------------------------------------------------------
    # Randomized vs full scan (fixed seeds)
    # ------------------------------------------------------------------

    def _truth_pks(self, db: Database, table: str, column: str, value) -> list[int]:
        """Full-scan ground truth: PKs whose column equals value."""
        info = db.tables[table]
        col_index = info.col_names.index(column)
        rows = db.execute(f"SELECT * FROM {table}")["rows"]
        return sorted(row[0] for row in rows if row[col_index] == value)

    def _assert_index_matches_scan(
        self, db: Database, index: str, table: str, column: str, value
    ) -> None:
        got = sorted(db.index_lookup(index, value))
        # index_lookup may return hash-collision extras; verify via real rows.
        info = db.tables[table]
        col_index = info.col_names.index(column)
        verified = []
        for pk in got:
            raw = db.trees[table].search(pk)
            if raw is None:
                continue
            from pagedb_core.rowcodec import decode_row

            row = (pk, *decode_row(info.non_key_types, raw))
            if row[col_index] == value:
                verified.append(pk)
        self.assertEqual(sorted(verified), self._truth_pks(db, table, column, value))

    @pytest.mark.slow
    def test_randomized_index_vs_scan(self) -> None:
        """
        Mixed ops with fixed seeds; index_lookup (after verifying real
        values) must match a full table scan.
        """
        for seed in (1, 7, 42, 99, 12345):
            with self.subTest(seed=seed):
                # Fresh file per seed.
                if os.path.exists(self.path):
                    os.remove(self.path)
                for suffix in ("-wal", "-lock"):
                    p = self.path + suffix
                    if os.path.exists(p):
                        os.remove(p)

                rng = random.Random(seed)
                db = Database(self.path)
                try:
                    db.execute("CREATE TABLE items (id INT, name TEXT, score INT)")
                    db.execute("CREATE INDEX idx_name ON items (name)")
                    db.execute("CREATE INDEX idx_score ON items (score)")

                    live: dict[int, tuple[str, int]] = {}
                    next_pk = 1
                    names = ["Ann", "Bob", "Cat", "Dan", "Eve", "Fay"]

                    for _ in range(400):
                        op = rng.choice(["insert", "update", "delete", "txn"])
                        if op == "insert" or not live:
                            name = rng.choice(names)
                            score = rng.randint(0, 20)
                            pk = next_pk
                            next_pk += 1
                            if pk >= 2**31:
                                break
                            db.execute(
                                f"INSERT INTO items VALUES ({pk}, '{name}', {score})"
                            )
                            live[pk] = (name, score)
                        elif op == "update":
                            pk = rng.choice(list(live.keys()))
                            name = rng.choice(names)
                            score = rng.randint(0, 20)
                            db.execute(
                                f"UPDATE items SET name = '{name}', "
                                f"score = {score} WHERE id = {pk}"
                            )
                            live[pk] = (name, score)
                        elif op == "delete":
                            pk = rng.choice(list(live.keys()))
                            db.execute(f"DELETE FROM items WHERE id = {pk}")
                            del live[pk]
                        else:
                            db.execute("BEGIN")
                            name = rng.choice(names)
                            score = rng.randint(0, 20)
                            pk = next_pk
                            next_pk += 1
                            db.execute(
                                f"INSERT INTO items VALUES ({pk}, '{name}', {score})"
                            )
                            if rng.random() < 0.5:
                                db.execute("COMMIT")
                                live[pk] = (name, score)
                            else:
                                db.execute("ROLLBACK")

                    for name in names:
                        self._assert_index_matches_scan(
                            db, "idx_name", "items", "name", name
                        )
                    for score in range(0, 21):
                        self._assert_index_matches_scan(
                            db, "idx_score", "items", "score", score
                        )
                finally:
                    db.close()
