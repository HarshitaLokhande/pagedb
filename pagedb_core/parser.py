"""
parser.py — turn a token list into a simple statement object.

Supported shapes (keywords already uppercased by the tokenizer):

    CREATE TABLE name (col TYPE, ...)
    INSERT INTO name VALUES (v1, v2, ...)
    SELECT * FROM name
    SELECT * FROM name WHERE col = value
    SELECT * FROM name WHERE col >= a AND col <= b
    DELETE FROM name WHERE ...
    UPDATE name SET col = value [, ...] WHERE ...
    EXPLAIN <SELECT | UPDATE | DELETE statement>
    BEGIN
    COMMIT
    ROLLBACK
"""

from dataclasses import dataclass
from typing import Optional, Union

from pagedb_core.errors import SQLSyntaxError
from pagedb_core.tokenizer import Token


# ---------------------------------------------------------------------------
# Statement / clause objects
# ---------------------------------------------------------------------------


@dataclass
class CreateTable:
    name: str
    columns: list[tuple[str, str]]  # [(col_name, "INT"|"TEXT"), ...]


@dataclass
class Insert:
    table: str
    values: list[Union[int, str]]


@dataclass
class EqualWhere:
    column: str
    value: Union[int, str]


@dataclass
class RangeWhere:
    column: str
    low: int
    high: int


@dataclass
class Select:
    table: str
    where: Optional[Union[EqualWhere, RangeWhere]]


@dataclass
class Delete:
    """DELETE FROM table WHERE ... — where is required."""

    table: str
    where: Union[EqualWhere, RangeWhere]


@dataclass
class Update:
    """UPDATE table SET col = val [, ...] WHERE ... — where is required."""

    table: str
    assignments: list[tuple[str, Union[int, str]]]  # [(col, value), ...]
    where: Union[EqualWhere, RangeWhere]


@dataclass
class Begin:
    """Start an explicit transaction (BEGIN)."""


@dataclass
class Commit:
    """Make the current transaction durable (COMMIT)."""


@dataclass
class Rollback:
    """Undo everything since BEGIN (ROLLBACK)."""


@dataclass
class Explain:
    """
    EXPLAIN <SELECT | UPDATE | DELETE> — show the plan, do not run it.

    `statement` is the inner Select / Update / Delete object.
    """

    statement: Union[Select, Update, Delete]


Statement = Union[
    CreateTable,
    Insert,
    Select,
    Delete,
    Update,
    Explain,
    Begin,
    Commit,
    Rollback,
]


# ---------------------------------------------------------------------------
# Tiny helper that walks the token list
# ---------------------------------------------------------------------------


class _Cursor:
    """Points at the current token; offers expect / peek helpers."""

    def __init__(self, tokens: list[Token]):
        self.tokens = tokens
        self.i = 0

    def at_end(self) -> bool:
        return self.i >= len(self.tokens)

    def peek(self) -> Optional[Token]:
        if self.at_end():
            return None
        return self.tokens[self.i]

    def next(self) -> Token:
        if self.at_end():
            raise SQLSyntaxError("Unexpected end of statement")
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def expect(self, kind: str, value: Optional[str] = None) -> Token:
        tok = self.next()
        if tok.kind != kind or (value is not None and tok.value != value):
            wanted = value if value is not None else kind
            raise SQLSyntaxError(
                f"Expected {wanted!r}, got {tok.kind}({tok.value!r})"
            )
        return tok

    def expect_keyword(self, word: str) -> Token:
        return self.expect("KEYWORD", word)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def parse(tokens: list[Token]) -> Statement:
    """Parse a full statement.  Extra tokens after the statement are an error."""
    if not tokens:
        raise SQLSyntaxError("Empty statement")

    cur = _Cursor(tokens)
    first = cur.peek()
    assert first is not None

    if first.kind == "KEYWORD" and first.value == "CREATE":
        stmt = _parse_create(cur)
    elif first.kind == "KEYWORD" and first.value == "INSERT":
        stmt = _parse_insert(cur)
    elif first.kind == "KEYWORD" and first.value == "SELECT":
        stmt = _parse_select(cur)
    elif first.kind == "KEYWORD" and first.value == "DELETE":
        stmt = _parse_delete(cur)
    elif first.kind == "KEYWORD" and first.value == "UPDATE":
        stmt = _parse_update(cur)
    elif first.kind == "KEYWORD" and first.value == "EXPLAIN":
        stmt = _parse_explain(cur)
    elif first.kind == "KEYWORD" and first.value == "BEGIN":
        stmt = _parse_begin(cur)
    elif first.kind == "KEYWORD" and first.value == "COMMIT":
        stmt = _parse_commit(cur)
    elif first.kind == "KEYWORD" and first.value == "ROLLBACK":
        stmt = _parse_rollback(cur)
    else:
        raise SQLSyntaxError(
            f"Statement must start with CREATE, INSERT, SELECT, "
            f"DELETE, UPDATE, EXPLAIN, BEGIN, COMMIT, or ROLLBACK, "
            f"got {first.value!r}"
        )

    if not cur.at_end():
        extra = cur.peek()
        raise SQLSyntaxError(f"Unexpected extra token: {extra.value!r}")

    return stmt


# ---------------------------------------------------------------------------
# Individual statement parsers
# ---------------------------------------------------------------------------


def _parse_explain(cur: _Cursor) -> Explain:
    """EXPLAIN followed by a SELECT, UPDATE, or DELETE statement."""
    cur.expect_keyword("EXPLAIN")
    nxt = cur.peek()
    if nxt is None or nxt.kind != "KEYWORD":
        raise SQLSyntaxError(
            "EXPLAIN needs a SELECT, UPDATE, or DELETE statement"
        )
    if nxt.value == "SELECT":
        inner: Union[Select, Update, Delete] = _parse_select(cur)
    elif nxt.value == "UPDATE":
        inner = _parse_update(cur)
    elif nxt.value == "DELETE":
        inner = _parse_delete(cur)
    else:
        raise SQLSyntaxError(
            "EXPLAIN only supports SELECT, UPDATE, or DELETE, "
            f"got {nxt.value!r}"
        )
    return Explain(statement=inner)


def _parse_begin(cur: _Cursor) -> Begin:
    cur.expect_keyword("BEGIN")
    return Begin()


def _parse_commit(cur: _Cursor) -> Commit:
    cur.expect_keyword("COMMIT")
    return Commit()


def _parse_rollback(cur: _Cursor) -> Rollback:
    cur.expect_keyword("ROLLBACK")
    return Rollback()


def _parse_create(cur: _Cursor) -> CreateTable:
    cur.expect_keyword("CREATE")
    cur.expect_keyword("TABLE")
    name = cur.expect("IDENT").value
    assert isinstance(name, str)

    cur.expect("LPAREN")
    columns: list[tuple[str, str]] = []

    while True:
        col_name = cur.expect("IDENT").value
        assert isinstance(col_name, str)
        type_tok = cur.next()
        if type_tok.kind != "KEYWORD" or type_tok.value not in ("INT", "TEXT"):
            raise SQLSyntaxError(
                f"Expected column type INT or TEXT, got {type_tok.value!r}"
            )
        columns.append((col_name, type_tok.value))

        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break

    cur.expect("RPAREN")

    if not columns:
        raise SQLSyntaxError("CREATE TABLE needs at least one column")

    # Design rule: first column is the integer primary key.
    if columns[0][1] != "INT":
        raise SQLSyntaxError(
            "First column must be INT (it is the primary key)"
        )

    return CreateTable(name=name, columns=columns)


def _parse_insert(cur: _Cursor) -> Insert:
    cur.expect_keyword("INSERT")
    cur.expect_keyword("INTO")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)

    cur.expect_keyword("VALUES")
    cur.expect("LPAREN")

    values: list[Union[int, str]] = []
    while True:
        values.append(_parse_literal(cur))
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break

    cur.expect("RPAREN")
    return Insert(table=table, values=values)


def _parse_select(cur: _Cursor) -> Select:
    cur.expect_keyword("SELECT")
    cur.expect("STAR")  # only SELECT * for now
    cur.expect_keyword("FROM")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)

    where: Optional[Union[EqualWhere, RangeWhere]] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "WHERE":
        where = _parse_where(cur)

    return Select(table=table, where=where)


def _parse_delete(cur: _Cursor) -> Delete:
    """DELETE FROM name WHERE ... (WHERE is required)."""
    cur.expect_keyword("DELETE")
    cur.expect_keyword("FROM")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)

    nxt = cur.peek()
    if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "WHERE":
        raise SQLSyntaxError("DELETE requires a WHERE clause")
    where = _parse_where(cur)
    return Delete(table=table, where=where)


def _parse_update(cur: _Cursor) -> Update:
    """UPDATE name SET col = value [, ...] WHERE ... (WHERE required)."""
    cur.expect_keyword("UPDATE")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)

    cur.expect_keyword("SET")
    assignments: list[tuple[str, Union[int, str]]] = []
    while True:
        col = cur.expect("IDENT").value
        assert isinstance(col, str)
        cur.expect("OP", "=")
        value = _parse_literal(cur)
        assignments.append((col, value))

        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break

    if not assignments:
        raise SQLSyntaxError("UPDATE SET needs at least one assignment")

    nxt = cur.peek()
    if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "WHERE":
        raise SQLSyntaxError("UPDATE requires a WHERE clause")
    where = _parse_where(cur)
    return Update(table=table, assignments=assignments, where=where)


def _parse_where(cur: _Cursor) -> Union[EqualWhere, RangeWhere]:
    cur.expect_keyword("WHERE")
    col = cur.expect("IDENT").value
    assert isinstance(col, str)

    op = cur.expect("OP").value

    # Equality: col = value
    if op == "=":
        value = _parse_literal(cur)
        return EqualWhere(column=col, value=value)

    # Range: col >= low AND col <= high  (same column both sides)
    if op == ">=":
        low = _parse_int_literal(cur)
        cur.expect_keyword("AND")
        col2 = cur.expect("IDENT").value
        if col2 != col:
            raise SQLSyntaxError(
                "Range query must use the same column on both sides"
            )
        cur.expect("OP", "<=")
        high = _parse_int_literal(cur)
        return RangeWhere(column=col, low=low, high=high)

    raise SQLSyntaxError(
        f"Unsupported WHERE operator {op!r}; "
        f"use '=' or a '>= ... AND ... <=' range"
    )


def _parse_literal(cur: _Cursor) -> Union[int, str]:
    tok = cur.next()
    if tok.kind == "NUMBER":
        assert isinstance(tok.value, int)
        return tok.value
    if tok.kind == "STRING":
        assert isinstance(tok.value, str)
        return tok.value
    raise SQLSyntaxError(
        f"Expected number or string literal, got {tok.kind}({tok.value!r})"
    )


def _parse_int_literal(cur: _Cursor) -> int:
    tok = cur.next()
    if tok.kind != "NUMBER":
        raise SQLSyntaxError(
            f"Range bounds must be integers, got {tok.value!r}"
        )
    assert isinstance(tok.value, int)
    return tok.value
