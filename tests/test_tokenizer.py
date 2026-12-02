"""
Tests for the SQL tokenizer.
"""

import unittest

from pagedb_core.tokenizer import Token, tokenize


class TestTokenizer(unittest.TestCase):
    def test_create_table_tokens(self):
        tokens = tokenize("CREATE TABLE users (id INT, name TEXT)")
        kinds = [t.kind for t in tokens]
        self.assertEqual(
            kinds,
            [
                "KEYWORD",  # CREATE
                "KEYWORD",  # TABLE
                "IDENT",    # users
                "LPAREN",
                "IDENT",    # id
                "KEYWORD",  # INT
                "COMMA",
                "IDENT",    # name
                "KEYWORD",  # TEXT
                "RPAREN",
            ],
        )
        self.assertEqual(tokens[0].value, "CREATE")
        self.assertEqual(tokens[2].value, "users")

    def test_keywords_are_case_insensitive(self):
        tokens = tokenize("select * from Users")
        self.assertEqual(tokens[0], Token("KEYWORD", "SELECT"))
        self.assertEqual(tokens[1], Token("STAR", "*"))
        self.assertEqual(tokens[2], Token("KEYWORD", "FROM"))
        # Identifiers keep their original spelling.
        self.assertEqual(tokens[3], Token("IDENT", "Users"))

    def test_insert_with_string_and_number(self):
        tokens = tokenize("INSERT INTO users VALUES (1, 'Alice')")
        self.assertEqual(tokens[0].value, "INSERT")
        self.assertEqual(tokens[4], Token("LPAREN", "("))
        self.assertEqual(tokens[5], Token("NUMBER", 1))
        self.assertEqual(tokens[7], Token("STRING", "Alice"))
        self.assertEqual(tokens[8], Token("RPAREN", ")"))

    def test_comparison_operators(self):
        tokens = tokenize("WHERE id >= 10 AND id <= 20")
        values = [(t.kind, t.value) for t in tokens]
        self.assertEqual(
            values,
            [
                ("KEYWORD", "WHERE"),
                ("IDENT", "id"),
                ("OP", ">="),
                ("NUMBER", 10),
                ("KEYWORD", "AND"),
                ("IDENT", "id"),
                ("OP", "<="),
                ("NUMBER", 20),
            ],
        )

    def test_equals_operator(self):
        tokens = tokenize("WHERE name = 'Bob'")
        self.assertEqual(tokens[2], Token("OP", "="))
        self.assertEqual(tokens[3], Token("STRING", "Bob"))

    def test_negative_number(self):
        tokens = tokenize("VALUES (-5)")
        self.assertEqual(tokens[2], Token("NUMBER", -5))

    def test_empty_string(self):
        tokens = tokenize("VALUES ('')")
        self.assertEqual(tokens[2], Token("STRING", ""))

    def test_unterminated_string_raises(self):
        from pagedb_core.errors import SQLSyntaxError

        with self.assertRaises(SQLSyntaxError):
            tokenize("SELECT * FROM t WHERE name = 'oops")

    def test_unexpected_character_raises(self):
        from pagedb_core.errors import SQLSyntaxError

        with self.assertRaises(SQLSyntaxError):
            tokenize("SELECT * FROM users;")
