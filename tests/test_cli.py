"""
Tests for the non-interactive pieces of the pagedb CLI.

We do not drive the interactive prompt loop here — that would hang waiting
for stdin.  Instead we check table formatting, meta-commands, SQL buffering,
and that SQL errors become messages instead of uncaught exceptions.
"""

import io
import os
import tempfile
import unittest
from unittest.mock import patch

from pagedb_core.cli import (
    append_sql_line,
    format_result,
    format_select_table,
    handle_dot_command,
    main,
    run_statement,
)
from pagedb_core.database import Database


class TestFormatSelectTable(unittest.TestCase):
    def test_empty_result(self):
        text = format_select_table(["id", "name"], [])
        self.assertIn("id", text)
        self.assertIn("name", text)
        self.assertIn("0 rows", text)

    def test_aligned_columns_and_row_count(self):
        text = format_select_table(
            ["id", "name"],
            [(1, "Alice"), (2, "Bob")],
        )
        lines = text.splitlines()
        # header, separator, two data rows, blank?, row count
        self.assertIn("id", lines[0])
        self.assertIn("name", lines[0])
        self.assertTrue(any(c in lines[1] for c in "-+"))
        self.assertIn("Alice", text)
        self.assertIn("Bob", text)
        self.assertIn("2 rows", text)

    def test_single_row_wording(self):
        text = format_select_table(["id"], [(7,)])
        self.assertIn("1 row", text)
        self.assertNotIn("1 rows", text)


class TestFormatResult(unittest.TestCase):
    def test_select_result(self):
        result = {
            "columns": ["id", "name"],
            "rows": [(1, "Ada")],
        }
        text = format_result(result)
        self.assertIn("Ada", text)
        self.assertIn("1 row", text)

    def test_create_table_result(self):
        text = format_result(
            {"ok": True, "action": "create_table", "table": "users"}
        )
        self.assertIn("users", text)
        self.assertRegex(text.lower(), r"creat")

    def test_insert_result(self):
        text = format_result(
            {"ok": True, "action": "insert", "table": "users"}
        )
        self.assertIn("users", text)
        self.assertRegex(text.lower(), r"insert")
        self.assertIn("1 row", text)

    def test_insert_multi_row_result(self):
        text = format_result(
            {
                "ok": True,
                "action": "insert",
                "table": "users",
                "rowcount": 3,
            }
        )
        self.assertIn("3 rows", text)

    def test_begin_commit_rollback_result(self):
        self.assertRegex(
            format_result({"ok": True, "action": "begin"}).lower(),
            r"transaction|begin",
        )
        self.assertRegex(
            format_result({"ok": True, "action": "commit"}).lower(),
            r"commit",
        )
        self.assertRegex(
            format_result({"ok": True, "action": "rollback"}).lower(),
            r"roll",
        )

    def test_delete_result_rowcount(self):
        text = format_result(
            {"ok": True, "action": "delete", "table": "users", "rowcount": 3}
        )
        self.assertEqual(text, "3 rows deleted")

        text_one = format_result(
            {"ok": True, "action": "delete", "table": "users", "rowcount": 1}
        )
        self.assertEqual(text_one, "1 row deleted")

    def test_update_result_rowcount(self):
        text = format_result(
            {"ok": True, "action": "update", "table": "users", "rowcount": 2}
        )
        self.assertEqual(text, "2 rows updated")

        text_one = format_result(
            {"ok": True, "action": "update", "table": "users", "rowcount": 1}
        )
        self.assertEqual(text_one, "1 row updated")


class TestDotCommands(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        for name in os.listdir(os.path.dirname(self.path) or "."):
            full = os.path.join(os.path.dirname(self.path) or ".", name)
            base = os.path.basename(self.path)
            if name == base or name.startswith(base + "."):
                try:
                    os.remove(full)
                except OSError:
                    pass
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_help(self):
        should_exit, message = handle_dot_command(".help", self.db)
        self.assertFalse(should_exit)
        self.assertIn(".exit", message)
        self.assertIn(".tables", message)
        self.assertIn(".help", message)

    def test_tables_empty(self):
        should_exit, message = handle_dot_command(".tables", self.db)
        self.assertFalse(should_exit)
        self.assertRegex(message.lower(), r"no tables|empty")

    def test_tables_lists_names(self):
        self.db.execute("CREATE TABLE users (id INT, name TEXT)")
        self.db.execute("CREATE TABLE items (id INT, label TEXT)")
        should_exit, message = handle_dot_command(".tables", self.db)
        self.assertFalse(should_exit)
        self.assertIn("users", message)
        self.assertIn("items", message)

    def test_exit(self):
        should_exit, message = handle_dot_command(".exit", self.db)
        self.assertTrue(should_exit)
        self.assertIsInstance(message, str)

    def test_unknown_dot_command(self):
        should_exit, message = handle_dot_command(".bogus", self.db)
        self.assertFalse(should_exit)
        self.assertRegex(message.lower(), r"unknown|error")


class TestAppendSqlLine(unittest.TestCase):
    def test_single_line_statement(self):
        buf, complete = append_sql_line("", "SELECT * FROM users;")
        self.assertEqual(buf, "")
        self.assertEqual(complete, "SELECT * FROM users;")

    def test_multiline_until_semicolon(self):
        buf, complete = append_sql_line("", "SELECT *")
        self.assertIsNone(complete)
        self.assertIn("SELECT", buf)

        buf, complete = append_sql_line(buf, "FROM users;")
        self.assertEqual(buf, "")
        self.assertIsNotNone(complete)
        self.assertIn("SELECT", complete)
        self.assertIn("FROM users", complete)
        self.assertTrue(complete.rstrip().endswith(";"))

    def test_ignores_blank_lines_while_empty(self):
        buf, complete = append_sql_line("", "   ")
        self.assertEqual(buf, "")
        self.assertIsNone(complete)


class TestRunStatement(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.db = Database(self.path)

    def tearDown(self):
        self.db.close()
        for name in os.listdir(os.path.dirname(self.path) or "."):
            full = os.path.join(os.path.dirname(self.path) or ".", name)
            base = os.path.basename(self.path)
            if name == base or name.startswith(base + "."):
                try:
                    os.remove(full)
                except OSError:
                    pass
        if os.path.exists(self.path):
            os.remove(self.path)

    def test_create_insert_select(self):
        msg = run_statement(
            self.db, "CREATE TABLE users (id INT, name TEXT);"
        )
        self.assertIn("users", msg)

        msg = run_statement(
            self.db, "INSERT INTO users VALUES (1, 'Alice');"
        )
        self.assertRegex(msg.lower(), r"insert")

        msg = run_statement(self.db, "SELECT * FROM users;")
        self.assertIn("Alice", msg)
        self.assertIn("1 row", msg)

    def test_sql_error_is_message_not_exception(self):
        # Must not raise — the shell should print a clear error.
        msg = run_statement(self.db, "SELECT * FROM missing;")
        self.assertRegex(msg.lower(), r"error|unknown")
        self.assertIn("missing", msg.lower())

    def test_syntax_error_is_message(self):
        msg = run_statement(self.db, "SELEC * FROM users;")
        self.assertRegex(msg.lower(), r"error|syntax")


class TestCliMainLocked(unittest.TestCase):
    """CLI start-up must report a locked database without a traceback."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.holder = Database(self.path)

    def tearDown(self):
        self.holder.close()
        for suffix in ("", "-wal", "-lock"):
            p = self.path + suffix
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def test_main_locked_prints_friendly_error_no_traceback(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            code = main([self.path])
        combined = stdout.getvalue() + stderr.getvalue()
        self.assertNotEqual(code, 0)
        self.assertIn("locked", combined.lower())
        self.assertIn("error:", combined.lower())
        self.assertNotIn("traceback", combined.lower())
        self.assertEqual(combined.strip().count("\n"), 0)


if __name__ == "__main__":
    unittest.main()
