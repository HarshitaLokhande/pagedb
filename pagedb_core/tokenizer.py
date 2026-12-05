"""
tokenizer.py — turn a SQL string into a flat list of tokens.

A tokenizer only cares about *pieces of text*, not grammar.
For example:

    SELECT * FROM users WHERE id = 5

becomes roughly:

    KEYWORD(SELECT), STAR(*), KEYWORD(FROM), IDENT(users),
    KEYWORD(WHERE), IDENT(id), OP(=), NUMBER(5)
"""

from dataclasses import dataclass
from typing import Union

from pagedb_core.errors import SQLSyntaxError

# Keywords are matched case-insensitively and stored UPPERCASE.
KEYWORDS = {
    "CREATE",
    "TABLE",
    "INDEX",
    "DROP",
    "ON",
    "INSERT",
    "INTO",
    "VALUES",
    "SELECT",
    "FROM",
    "WHERE",
    "AND",
    "OR",
    "NOT",
    "LIKE",
    "IN",
    "BETWEEN",
    "AS",
    "INT",
    "TEXT",
    "REAL",
    "BOOLEAN",
    "NULL",
    "TRUE",
    "FALSE",
    "UNIQUE",
    "DEFAULT",
    "IS",
    "ALTER",
    "ADD",
    "COLUMN",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "DELETE",
    "UPDATE",
    "SET",
    "EXPLAIN",
    "ORDER",
    "BY",
    "ASC",
    "DESC",
    "LIMIT",
    "COUNT",
    "MIN",
    "MAX",
    "SUM",
    "AVG",
    "DISTINCT",
    "GROUP",
    "HAVING",
    "JOIN",
    "INNER",
    "LEFT",
    "EXISTS",
}


@dataclass(frozen=True)
class Token:
    """One piece of the SQL input."""

    kind: str
    value: Union[str, int, float]


def tokenize(sql: str) -> list[Token]:
    """
    Scan `sql` left-to-right and return a list of Token objects.

    Raises SQLSyntaxError on unexpected characters or an unfinished string.
    """
    tokens: list[Token] = []
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]

        # --- whitespace (ignored) ---
        if ch.isspace():
            i += 1
            continue

        # --- single-character symbols ---
        if ch == "(":
            tokens.append(Token("LPAREN", "("))
            i += 1
            continue
        if ch == ")":
            tokens.append(Token("RPAREN", ")"))
            i += 1
            continue
        if ch == ",":
            tokens.append(Token("COMMA", ","))
            i += 1
            continue
        if ch == "*":
            tokens.append(Token("STAR", "*"))
            i += 1
            continue
        if ch == ".":
            tokens.append(Token("DOT", "."))
            i += 1
            continue

        # --- operators: >=, <=, <>, !=, >, <, = ---
        if ch == ">" and i + 1 < n and sql[i + 1] == "=":
            tokens.append(Token("OP", ">="))
            i += 2
            continue
        if ch == "<" and i + 1 < n and sql[i + 1] == "=":
            tokens.append(Token("OP", "<="))
            i += 2
            continue
        if ch == "<" and i + 1 < n and sql[i + 1] == ">":
            tokens.append(Token("OP", "<>"))
            i += 2
            continue
        if ch == "!" and i + 1 < n and sql[i + 1] == "=":
            tokens.append(Token("OP", "!="))
            i += 2
            continue
        if ch == ">":
            tokens.append(Token("OP", ">"))
            i += 1
            continue
        if ch == "<":
            tokens.append(Token("OP", "<"))
            i += 1
            continue
        if ch == "=":
            tokens.append(Token("OP", "="))
            i += 1
            continue

        # --- single-quoted string literal ---
        if ch == "'":
            i += 1  # skip opening quote
            start = i
            while i < n and sql[i] != "'":
                i += 1
            if i >= n:
                raise SQLSyntaxError("Unterminated string literal")
            tokens.append(Token("STRING", sql[start:i]))
            i += 1  # skip closing quote
            continue

        # --- number (int or float; optional leading minus) ---
        if ch.isdigit() or (
            ch == "-" and i + 1 < n and sql[i + 1].isdigit()
        ):
            start = i
            if ch == "-":
                i += 1
            while i < n and sql[i].isdigit():
                i += 1
            # Fractional part → FLOAT
            if i < n and sql[i] == "." and i + 1 < n and sql[i + 1].isdigit():
                i += 1
                while i < n and sql[i].isdigit():
                    i += 1
                tokens.append(Token("FLOAT", float(sql[start:i])))
            else:
                tokens.append(Token("NUMBER", int(sql[start:i])))
            continue

        # --- identifier or keyword ---
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] == "_"):
                i += 1
            word = sql[start:i]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token("KEYWORD", upper))
            else:
                # Keep the original spelling for table/column names.
                tokens.append(Token("IDENT", word))
            continue

        raise SQLSyntaxError(f"Unexpected character: {ch!r}")

    return tokens
