"""
Database-wide free-page list for SQL tables (Day 16).

Pages freed by DELETE/merge on any table go onto one free list whose head
lives in the catalog. Later inserts (any table) reuse those pages so the
file does not keep growing.
"""

from __future__ import annotations

import os
import struct
import tempfile
import unittest

import pytest

from pagedb_core.database import Database
from pagedb_core.pager import FORMAT_VERSION, HEADER_FORMAT, PAGE_SIZE


N_ROWS = 2000


class TestSqlFreePages(unittest.TestCase):
    """Each test gets a fresh temporary database file."""

    def setUp(self) -> None:
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)

    def tearDown(self) -> None:
        for suffix in ("", "-wal", "-lock"):
            p = self.path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def _page_count(self, db: Database) -> int:
        return db.pager._page_count

    def _file_size(self) -> int:
        return os.path.getsize(self.path)

    def _insert_rows(self, db: Database, table: str, n: int, start: int = 1) -> None:
        for i in range(start, start + n):
            db.execute(f"INSERT INTO {table} VALUES ({i}, 'r{i}')")

    def _delete_all(self, db: Database, table: str, n: int, start: int = 1) -> None:
        for i in range(start, start + n):
            db.execute(f"DELETE FROM {table} WHERE id = {i}")

    # ------------------------------------------------------------------
    # Core reuse
    # ------------------------------------------------------------------

    @pytest.mark.slow
    def test_reinsert_after_delete_does_not_grow_file(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, name TEXT)")
            self._insert_rows(db, "items", N_ROWS)
            size_after_first = self._file_size()
            pages_after_first = self._page_count(db)

            self._delete_all(db, "items", N_ROWS)
            self.assertEqual(db.execute("SELECT * FROM items")["rows"], [])
            db.trees["items"].check_invariants()

            self._insert_rows(db, "items", N_ROWS)
            db.trees["items"].check_invariants()

            self.assertEqual(self._page_count(db), pages_after_first)
            self.assertEqual(self._file_size(), size_after_first)

            rows = db.execute("SELECT * FROM items")["rows"]
            self.assertEqual(len(rows), N_ROWS)
        finally:
            db.close()

    @pytest.mark.slow
    def test_reinsert_inside_transaction_does_not_grow_file(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, name TEXT)")
            self._insert_rows(db, "items", N_ROWS)
            size_after_first = self._file_size()
            pages_after_first = self._page_count(db)

            db.execute("BEGIN")
            self._delete_all(db, "items", N_ROWS)
            self._insert_rows(db, "items", N_ROWS)
            db.execute("COMMIT")

            db.trees["items"].check_invariants()
            self.assertEqual(self._page_count(db), pages_after_first)
            self.assertEqual(self._file_size(), size_after_first)
            self.assertEqual(len(db.execute("SELECT * FROM items")["rows"]), N_ROWS)
        finally:
            db.close()

    @pytest.mark.slow
    def test_rollback_delete_restores_free_list_and_rows(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, name TEXT)")
            self._insert_rows(db, "items", N_ROWS)
            size_before = self._file_size()
            pages_before = self._page_count(db)
            free_before = db.free_list.head

            db.execute("BEGIN")
            self._delete_all(db, "items", N_ROWS)
            # Deletes should have pushed pages onto the free list.
            self.assertNotEqual(db.free_list.head, free_before)
            db.execute("ROLLBACK")

            self.assertEqual(db.free_list.head, free_before)
            self.assertEqual(self._page_count(db), pages_before)
            rows = db.execute("SELECT * FROM items")["rows"]
            self.assertEqual(len(rows), N_ROWS)
            db.trees["items"].check_invariants()

            # Re-inserting the same keys would conflict; grow with new keys
            # should still be able to allocate (free list empty as before).
            self._insert_rows(db, "items", 10, start=N_ROWS + 1)
            db.trees["items"].check_invariants()
            self.assertGreaterEqual(self._file_size(), size_before)
        finally:
            db.close()

    @pytest.mark.slow
    def test_reopen_after_deletes_keeps_free_list(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE items (id INT, name TEXT)")
            self._insert_rows(db, "items", N_ROWS)
            pages_after_first = self._page_count(db)
            size_after_first = self._file_size()
            self._delete_all(db, "items", N_ROWS)
            free_head = db.free_list.head
            self.assertNotEqual(free_head, 0)
            db.trees["items"].check_invariants()
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            self.assertEqual(db2.free_list.head, free_head)
            self._insert_rows(db2, "items", N_ROWS)
            db2.trees["items"].check_invariants()
            self.assertEqual(self._page_count(db2), pages_after_first)
            self.assertEqual(self._file_size(), size_after_first)
            self.assertEqual(len(db2.execute("SELECT * FROM items")["rows"]), N_ROWS)
        finally:
            db2.close()

    @pytest.mark.slow
    def test_two_tables_share_freed_pages(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE a (id INT, name TEXT)")
            db.execute("CREATE TABLE b (id INT, name TEXT)")
            self._insert_rows(db, "a", N_ROWS)
            pages_after_a = self._page_count(db)

            self._delete_all(db, "a", N_ROWS)
            db.trees["a"].check_invariants()
            self.assertNotEqual(db.free_list.head, 0)

            # Table b reuses pages freed by table a — file must not grow.
            self._insert_rows(db, "b", N_ROWS)
            db.trees["a"].check_invariants()
            db.trees["b"].check_invariants()
            self.assertEqual(self._page_count(db), pages_after_a)
            self.assertEqual(len(db.execute("SELECT * FROM b")["rows"]), N_ROWS)
            self.assertEqual(db.execute("SELECT * FROM a")["rows"], [])
        finally:
            db.close()

    def test_format_version_is_current(self) -> None:
        db = Database(self.path)
        try:
            raw = db.pager.read_page(0)
            _magic, _ps, _pc, version = struct.unpack_from(HEADER_FORMAT, raw)
            self.assertEqual(version, FORMAT_VERSION)
            self.assertGreaterEqual(FORMAT_VERSION, 5)
        finally:
            db.close()

    def test_check_invariants_on_every_table_after_reuse(self) -> None:
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE t1 (id INT, name TEXT)")
            db.execute("CREATE TABLE t2 (id INT, name TEXT)")
            self._insert_rows(db, "t1", 500)
            self._insert_rows(db, "t2", 500)
            self._delete_all(db, "t1", 500)
            self._insert_rows(db, "t2", 500, start=501)
            for name in db.trees:
                db.trees[name].check_invariants()
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
