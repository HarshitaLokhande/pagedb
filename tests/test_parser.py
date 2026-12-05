"""
Tests for the SQL parser.
"""

import unittest

from pagedb_core.errors import SQLSyntaxError
from pagedb_core.parser import (
    ColumnDef,
    CreateTable,
    EqualWhere,
    Insert,
    RangeWhere,
    Select,
    parse,
)
from pagedb_core.tokenizer import tokenize


class TestParser(unittest.TestCase):
    def test_parse_create_table(self):
        stmt = parse(tokenize("CREATE TABLE users (id INT, name TEXT, age INT)"))
        self.assertIsInstance(stmt, CreateTable)
        self.assertEqual(stmt.name, "users")
        self.assertEqual(
            [(c.name, c.col_type) for c in stmt.columns],
            [("id", "INT"), ("name", "TEXT"), ("age", "INT")],
        )
        self.assertTrue(stmt.columns[0].not_null)

    def test_parse_insert(self):
        stmt = parse(tokenize("INSERT INTO users VALUES (1, 'Alice', 30)"))
        self.assertIsInstance(stmt, Insert)
        self.assertEqual(stmt.table, "users")
        self.assertEqual(stmt.values, [1, "Alice", 30])

    def test_parse_select_all(self):
        stmt = parse(tokenize("SELECT * FROM users"))
        self.assertIsInstance(stmt, Select)
        self.assertEqual(stmt.table, "users")
        self.assertIsNone(stmt.where)

    def test_parse_select_equal(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE id = 5"))
        self.assertIsInstance(stmt, Select)
        self.assertIsInstance(stmt.where, EqualWhere)
        self.assertEqual(stmt.where.column, "id")
        self.assertEqual(stmt.where.value, 5)

    def test_parse_select_equal_text(self):
        stmt = parse(tokenize("SELECT * FROM users WHERE name = 'Zed'"))
        self.assertEqual(stmt.where.column, "name")
        self.assertEqual(stmt.where.value, "Zed")

    def test_parse_select_range(self):
        stmt = parse(
            tokenize("SELECT * FROM users WHERE id >= 10 AND id <= 20")
        )
        self.assertIsInstance(stmt.where, RangeWhere)
        self.assertEqual(stmt.where.column, "id")
        self.assertEqual(stmt.where.low, 10)
        self.assertEqual(stmt.where.high, 20)

    def test_keywords_case_insensitive(self):
        stmt = parse(tokenize("create table T (Id int, Name text)"))
        self.assertIsInstance(stmt, CreateTable)
        self.assertEqual(stmt.name, "T")
        self.assertEqual(
            [(c.name, c.col_type) for c in stmt.columns],
            [("Id", "INT"), ("Name", "TEXT")],
        )

    def test_bad_create_raises(self):
        with self.assertRaises(SQLSyntaxError):
            parse(tokenize("CREATE users (id INT)"))

    def test_select_column_list_parses(self):
        stmt = parse(tokenize("SELECT name FROM users"))
        self.assertIsInstance(stmt, Select)
        self.assertEqual(stmt.select_list, [("name", None)])

    def test_bad_select_raises(self):
        with self.assertRaises(SQLSyntaxError):
            parse(tokenize("SELECT FROM users"))

    def test_trailing_junk_raises(self):
        # A lone IDENT after the table is a valid alias; need a second
        # token that cannot continue the SELECT.
        with self.assertRaises(SQLSyntaxError):
            parse(tokenize("SELECT * FROM users EXTRA JUNK"))

    def test_create_requires_type(self):
        with self.assertRaises(SQLSyntaxError):
            parse(tokenize("CREATE TABLE t (id)"))
