"""
parser.py — turn a token list into a simple statement object.

Supported shapes (keywords already uppercased by the tokenizer):

    CREATE TABLE name (col TYPE [constraints], ...)
    CREATE INDEX name ON table (column)
    DROP TABLE name
    DROP INDEX name
    ALTER TABLE name ADD COLUMN col TYPE [constraints]
    INSERT INTO name [(col, ...)] VALUES (v1, ...), (v2, ...), ...
    SELECT [DISTINCT] * | col [AS alias] | literal [AS alias], ...
        FROM name [alias]
    SELECT * FROM name WHERE <expr>
    SELECT ... FROM t1 [a] JOIN t2 [b] ON <cond> ...
    SELECT COUNT(*) / COUNT([DISTINCT] col) / MIN / MAX / SUM / AVG
        FROM name [WHERE ...]
    SELECT ... [WHERE ...]
        [GROUP BY col, ...] [HAVING ...]
        [ORDER BY col|alias|agg [ASC|DESC]] [LIMIT n]
    DELETE FROM name WHERE ...
    UPDATE name SET col = value [, ...] WHERE ...
    EXPLAIN <SELECT | UPDATE | DELETE statement>
    BEGIN
    COMMIT
    ROLLBACK

WHERE expressions support = != <> < <= > >=, IS NULL / IS NOT NULL,
AND, OR, NOT, parentheses, IN (list), IN / NOT IN (SELECT ...),
EXISTS / NOT EXISTS (SELECT ...), BETWEEN a AND b, LIKE with % / _
on TEXT, and scalar subqueries (col <op> (SELECT ...)), including
correlated forms that reference outer columns.  Scalar subqueries
also work in the SELECT list and HAVING.  Precedence: NOT, then AND,
then OR.  Simple legacy shapes still canonicalize to EqualWhere /
RangeWhere / AndWhere so older planner tests keep working.
"""

from dataclasses import dataclass, field
from typing import Optional, Union

from pagedb_core.errors import SQLSyntaxError
from pagedb_core.tokenizer import Token

# SQL literal values we can put in rows / defaults / WHERE.
LiteralValue = Union[None, int, float, str, bool]


# ---------------------------------------------------------------------------
# Statement / clause objects
# ---------------------------------------------------------------------------


@dataclass
class ColumnDef:
    """One column in CREATE TABLE / ALTER TABLE ADD COLUMN."""

    name: str
    col_type: str  # INT | TEXT | REAL | BOOLEAN
    not_null: bool = False
    unique: bool = False
    has_default: bool = False
    default: LiteralValue = None


@dataclass
class CreateTable:
    name: str
    columns: list[ColumnDef]


@dataclass
class CreateIndex:
    """CREATE INDEX name ON table (column)."""

    name: str
    table: str
    column: str


@dataclass
class DropIndex:
    """DROP INDEX name."""

    name: str


@dataclass
class DropTable:
    """DROP TABLE name."""

    name: str


@dataclass
class AlterTableAddColumn:
    """ALTER TABLE name ADD COLUMN col TYPE [constraints]."""

    table: str
    column: ColumnDef


@dataclass
class Insert:
    """
    INSERT INTO table [(cols)] VALUES (...), (...), ...

    `values` is the first row (legacy field used by older tests).
    `rows` holds every value tuple.  `columns` is None when omitted.
    """

    table: str
    values: list[LiteralValue]
    columns: Optional[list[str]] = None
    rows: list[list[LiteralValue]] = field(default_factory=list)


@dataclass
class EqualWhere:
    column: str
    value: LiteralValue


@dataclass
class RangeWhere:
    column: str
    low: int
    high: int


@dataclass
class AndWhere:
    """Several equality predicates joined by AND (col = v AND ...)."""

    conditions: list[EqualWhere]


@dataclass
class CompareWhere:
    """col <op> literal for ops other than a lone canonical '='."""

    column: str
    op: str  # = != <> < <= > >=
    value: LiteralValue


@dataclass
class ColCompareWhere:
    """col <op> col — JOIN ON and cross-table comparisons."""

    left: str
    op: str  # = != <> < <= > >=
    right: str


@dataclass
class LikeWhere:
    column: str
    pattern: str


@dataclass
class InWhere:
    column: str
    values: list[LiteralValue]


@dataclass
class CompareSubqueryWhere:
    """col <op> (SELECT ...) — uncorrelated scalar subquery."""

    column: str
    op: str  # = != <> < <= > >=
    subquery: "Select"


@dataclass
class InSubqueryWhere:
    """col IN (SELECT ...) / col NOT IN (SELECT ...)."""

    column: str
    subquery: "Select"
    negated: bool = False


@dataclass
class ExistsWhere:
    """EXISTS (SELECT ...) / NOT EXISTS (SELECT ...)."""

    subquery: "Select"
    negated: bool = False


@dataclass
class BetweenWhere:
    column: str
    low: LiteralValue
    high: LiteralValue


@dataclass
class IsNullWhere:
    column: str


@dataclass
class IsNotNullWhere:
    column: str


@dataclass
class NotWhere:
    expr: "WhereExpr"


@dataclass
class BoolAnd:
    left: "WhereExpr"
    right: "WhereExpr"


@dataclass
class BoolOr:
    left: "WhereExpr"
    right: "WhereExpr"


@dataclass
class OrderBy:
    """ORDER BY column/alias/agg [ASC|DESC] — direction is always ASC|DESC."""

    column: str
    direction: str  # "ASC" | "DESC"
    # When set, ORDER BY used an aggregate expression (column is its label).
    aggregate: Optional["Aggregate"] = None


@dataclass
class Aggregate:
    """
    One aggregate in the SELECT list.

    COUNT(*) uses column=None.
    COUNT(col) / COUNT(DISTINCT col) / MIN / MAX / SUM / AVG use a column.
    """

    func: str  # "COUNT" | "MIN" | "MAX" | "SUM" | "AVG"
    column: Optional[str]
    distinct: bool = False


@dataclass
class SelectItem:
    """One SELECT projection: column, aggregate, scalar subquery, or literal."""

    column: Optional[str] = None
    aggregate: Optional[Aggregate] = None
    alias: Optional[str] = None
    subquery: Optional["Select"] = None
    # When True, `literal` is the constant (None means SQL NULL).
    is_literal: bool = False
    literal: LiteralValue = None


@dataclass
class AggCompareWhere:
    """HAVING predicate: aggregate <op> literal."""

    aggregate: Aggregate
    op: str  # = != <> < <= > >=
    value: LiteralValue


@dataclass
class AggCompareSubqueryWhere:
    """HAVING predicate: aggregate <op> (SELECT ...)."""

    aggregate: Aggregate
    op: str  # = != <> < <= > >=
    subquery: "Select"


@dataclass
class JoinClause:
    """One JOIN in FROM: [INNER|LEFT] JOIN table [alias] ON <expr>."""

    join_type: str  # "INNER" | "LEFT"
    table: str
    alias: Optional[str]
    on: "WhereExpr"


# Full WHERE tree (includes legacy EqualWhere / RangeWhere / AndWhere).
WhereExpr = Union[
    EqualWhere,
    RangeWhere,
    AndWhere,
    CompareWhere,
    ColCompareWhere,
    LikeWhere,
    InWhere,
    CompareSubqueryWhere,
    InSubqueryWhere,
    ExistsWhere,
    BetweenWhere,
    IsNullWhere,
    IsNotNullWhere,
    NotWhere,
    BoolAnd,
    BoolOr,
    AggCompareWhere,
    AggCompareSubqueryWhere,
]

# WHERE shapes the planner / executor understand.
WhereClause = WhereExpr

_AGG_FUNCS = frozenset({"COUNT", "MIN", "MAX", "SUM", "AVG"})


@dataclass
class Select:
    table: str
    where: Optional[WhereClause]
    # None means SELECT *; otherwise [(column, alias_or_None), ...].
    select_list: Optional[list[tuple[str, Optional[str]]]] = None
    # None means SELECT * / columns; otherwise exactly one aggregate
    # (legacy single-aggregate shape without GROUP BY).
    aggregate: Optional[Aggregate] = None
    # Mixed column + aggregate projections (GROUP BY / multi-agg).
    select_items: Optional[list[SelectItem]] = None
    distinct: bool = False
    group_by: Optional[list[str]] = None
    having: Optional[WhereExpr] = None
    order_by: Optional[OrderBy] = None
    limit: Optional[int] = None
    # Optional correlation name for the leftmost FROM table.
    table_alias: Optional[str] = None
    # Zero or more JOIN clauses (left-deep chain).
    joins: list[JoinClause] = field(default_factory=list)


@dataclass
class Delete:
    """DELETE FROM table WHERE ... — where is required."""

    table: str
    where: WhereClause


@dataclass
class Update:
    """UPDATE table SET col = val [, ...] WHERE ... — where is required."""

    table: str
    assignments: list[tuple[str, LiteralValue]]  # [(col, value), ...]
    where: WhereClause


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
    CreateIndex,
    DropIndex,
    DropTable,
    AlterTableAddColumn,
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

    def peek_ahead(self, n: int) -> Optional[Token]:
        j = self.i + n
        if j >= len(self.tokens):
            return None
        return self.tokens[j]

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
    elif first.kind == "KEYWORD" and first.value == "DROP":
        stmt = _parse_drop(cur)
    elif first.kind == "KEYWORD" and first.value == "ALTER":
        stmt = _parse_alter(cur)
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
            f"Statement must start with CREATE, DROP, ALTER, INSERT, "
            f"SELECT, DELETE, UPDATE, EXPLAIN, BEGIN, COMMIT, or ROLLBACK, "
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


def _parse_create(cur: _Cursor) -> Union[CreateTable, CreateIndex]:
    cur.expect_keyword("CREATE")
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "INDEX":
        return _parse_create_index(cur)
    return _parse_create_table(cur)


_COLUMN_TYPES = ("INT", "TEXT", "REAL", "BOOLEAN")


def _parse_column_def(cur: _Cursor) -> ColumnDef:
    """Parse `name TYPE [NOT NULL] [UNIQUE] [DEFAULT literal]` (any order)."""
    col_name = cur.expect("IDENT").value
    assert isinstance(col_name, str)
    type_tok = cur.next()
    if type_tok.kind != "KEYWORD" or type_tok.value not in _COLUMN_TYPES:
        raise SQLSyntaxError(
            f"Expected column type INT, TEXT, REAL, or BOOLEAN, "
            f"got {type_tok.value!r}"
        )
    col = ColumnDef(name=col_name, col_type=type_tok.value)

    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD":
            break
        if nxt.value == "NOT":
            cur.expect_keyword("NOT")
            cur.expect_keyword("NULL")
            col.not_null = True
        elif nxt.value == "UNIQUE":
            cur.expect_keyword("UNIQUE")
            col.unique = True
        elif nxt.value == "DEFAULT":
            cur.expect_keyword("DEFAULT")
            col.has_default = True
            col.default = _parse_literal(cur)
        else:
            break
    return col


def _parse_create_table(cur: _Cursor) -> CreateTable:
    cur.expect_keyword("TABLE")
    name = cur.expect("IDENT").value
    assert isinstance(name, str)

    cur.expect("LPAREN")
    columns: list[ColumnDef] = []

    while True:
        columns.append(_parse_column_def(cur))

        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break

    cur.expect("RPAREN")

    if not columns:
        raise SQLSyntaxError("CREATE TABLE needs at least one column")

    names = [c.name for c in columns]
    if len(set(names)) != len(names):
        raise SQLSyntaxError("CREATE TABLE has duplicate column names")

    # Design rule: first column is the integer primary key.
    if columns[0].col_type != "INT":
        raise SQLSyntaxError(
            "First column must be INT (it is the primary key)"
        )
    # Primary key is implicitly NOT NULL + unique.
    columns[0].not_null = True

    return CreateTable(name=name, columns=columns)


def _parse_create_index(cur: _Cursor) -> CreateIndex:
    """CREATE INDEX name ON table (column)"""
    cur.expect_keyword("INDEX")
    name = cur.expect("IDENT").value
    assert isinstance(name, str)
    cur.expect_keyword("ON")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)
    cur.expect("LPAREN")
    column = cur.expect("IDENT").value
    assert isinstance(column, str)
    cur.expect("RPAREN")
    return CreateIndex(name=name, table=table, column=column)


def _parse_drop(cur: _Cursor) -> Union[DropIndex, DropTable]:
    """DROP INDEX name | DROP TABLE name"""
    cur.expect_keyword("DROP")
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "TABLE":
        cur.expect_keyword("TABLE")
        name = cur.expect("IDENT").value
        assert isinstance(name, str)
        return DropTable(name=name)
    cur.expect_keyword("INDEX")
    name = cur.expect("IDENT").value
    assert isinstance(name, str)
    return DropIndex(name=name)


def _parse_alter(cur: _Cursor) -> AlterTableAddColumn:
    """ALTER TABLE name ADD COLUMN col TYPE [constraints]"""
    cur.expect_keyword("ALTER")
    cur.expect_keyword("TABLE")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)
    cur.expect_keyword("ADD")
    cur.expect_keyword("COLUMN")
    column = _parse_column_def(cur)
    return AlterTableAddColumn(table=table, column=column)


def _parse_insert(cur: _Cursor) -> Insert:
    cur.expect_keyword("INSERT")
    cur.expect_keyword("INTO")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)

    columns: Optional[list[str]] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "LPAREN":
        cur.next()
        columns = []
        while True:
            col = cur.expect("IDENT").value
            assert isinstance(col, str)
            columns.append(col)
            nxt = cur.peek()
            if nxt is not None and nxt.kind == "COMMA":
                cur.next()
                continue
            break
        cur.expect("RPAREN")
        if not columns:
            raise SQLSyntaxError("INSERT column list cannot be empty")

    cur.expect_keyword("VALUES")
    rows: list[list[LiteralValue]] = []
    while True:
        cur.expect("LPAREN")
        values: list[LiteralValue] = []
        while True:
            values.append(_parse_literal(cur))
            nxt = cur.peek()
            if nxt is not None and nxt.kind == "COMMA":
                cur.next()
                continue
            break
        cur.expect("RPAREN")
        rows.append(values)

        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break

    if not rows:
        raise SQLSyntaxError("INSERT needs at least one VALUES row")

    return Insert(
        table=table,
        values=list(rows[0]),
        columns=columns,
        rows=rows,
    )


def aggregate_label(agg: Aggregate) -> str:
    """Human / output label for an aggregate expression."""
    if agg.func == "COUNT" and agg.column is None:
        return "COUNT(*)"
    if agg.func == "COUNT" and agg.distinct:
        return f"COUNT(DISTINCT {agg.column})"
    if agg.distinct:
        return f"{agg.func}(DISTINCT {agg.column})"
    return f"{agg.func}({agg.column})"


def select_item_label(item: SelectItem, *, bare_column: bool = False) -> str:
    """
    Output / ORDER BY name for one SelectItem.

    When bare_column is True, strip a qualifier from a column ref
    (used by join projection).
    """
    if item.alias is not None:
        return item.alias
    if item.aggregate is not None:
        return aggregate_label(item.aggregate)
    if item.subquery is not None:
        return "(subquery)"
    if item.is_literal:
        return _format_lit(item.literal)
    assert item.column is not None
    if bare_column and "." in item.column:
        return item.column.split(".", 1)[1]
    return item.column


def _parse_select(cur: _Cursor) -> Select:
    cur.expect_keyword("SELECT")

    distinct = False
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "DISTINCT":
        cur.expect_keyword("DISTINCT")
        distinct = True

    aggregate: Optional[Aggregate] = None
    select_list: Optional[list[tuple[str, Optional[str]]]] = None
    select_items: Optional[list[SelectItem]] = None

    nxt = cur.peek()
    if nxt is not None and nxt.kind == "STAR":
        cur.expect("STAR")
        extra = cur.peek()
        if extra is not None and extra.kind == "COMMA":
            raise SQLSyntaxError(
                "Cannot mix aggregates with plain columns "
                "(use SELECT * or a projection list)"
            )
    else:
        items = _parse_select_items(cur)
        plain = [it for it in items if it.aggregate is None]
        aggs = [it for it in items if it.aggregate is not None]

        if aggs and plain:
            # Mixed projection — requires GROUP BY later.
            select_items = items
        elif len(aggs) == 1 and not plain:
            aggregate = aggs[0].aggregate
            # Keep alias visible via select_items when AS was used.
            if aggs[0].alias is not None:
                select_items = items
        elif len(aggs) > 1 and not plain:
            select_items = items
        elif any(
            it.subquery is not None or it.is_literal for it in items
        ):
            # Scalar subquery / literal in the SELECT list — keep
            # SelectItem form (select_list is column tuples only).
            select_items = items
        else:
            select_list = [(it.column or "", it.alias) for it in plain]

    cur.expect_keyword("FROM")
    table = cur.expect("IDENT").value
    assert isinstance(table, str)
    table_alias = _parse_optional_table_alias(cur)

    joins: list[JoinClause] = []
    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD":
            break
        if nxt.value not in ("JOIN", "INNER", "LEFT"):
            break
        joins.append(_parse_join_clause(cur))
        if len(joins) > 3:
            raise SQLSyntaxError(
                "At most 3 JOINs are supported in one SELECT"
            )

    where: Optional[WhereClause] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "WHERE":
        where = _parse_where(cur)

    group_by: Optional[list[str]] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "GROUP":
        group_by = _parse_group_by(cur)

    having: Optional[WhereExpr] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "HAVING":
        if group_by is None:
            raise SQLSyntaxError("HAVING requires GROUP BY")
        having = _parse_having(cur)

    order_by: Optional[OrderBy] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "ORDER":
        order_by = _parse_order_by(cur)

    limit: Optional[int] = None
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "LIMIT":
        limit = _parse_limit(cur)

    # Mixed columns + aggregates need GROUP BY (literals are constants).
    if select_items is not None:
        has_plain = any(
            it.aggregate is None and not it.is_literal
            for it in select_items
        )
        has_agg = any(it.aggregate is not None for it in select_items)
        if has_plain and has_agg and group_by is None:
            raise SQLSyntaxError(
                "Cannot mix aggregates with plain columns without GROUP BY"
            )

    # Single global aggregate (one row): ORDER BY is not meaningful.
    if (
        aggregate is not None
        and group_by is None
        and order_by is not None
        and (select_items is None or len(select_items) <= 1)
    ):
        raise SQLSyntaxError(
            "ORDER BY cannot be used with aggregates"
        )

    # Multi-aggregate without GROUP BY is one result row — same rule.
    if (
        select_items is not None
        and group_by is None
        and order_by is not None
        and all(it.aggregate is not None for it in select_items)
    ):
        raise SQLSyntaxError(
            "ORDER BY cannot be used with aggregates"
        )

    return Select(
        table=table,
        where=where,
        select_list=select_list,
        aggregate=aggregate,
        select_items=select_items,
        distinct=distinct,
        group_by=group_by,
        having=having,
        order_by=order_by,
        limit=limit,
        table_alias=table_alias,
        joins=joins,
    )


def _parse_optional_table_alias(cur: _Cursor) -> Optional[str]:
    """Parse optional AS alias or bare IDENT alias after a table name."""
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "AS":
        cur.expect_keyword("AS")
        alias = cur.expect("IDENT").value
        assert isinstance(alias, str)
        return alias
    if nxt is not None and nxt.kind == "IDENT":
        alias = cur.next().value
        assert isinstance(alias, str)
        return alias
    return None


def _parse_join_clause(cur: _Cursor) -> JoinClause:
    """Parse [INNER|LEFT] JOIN table [alias] ON <expr>."""
    join_type = "INNER"
    nxt = cur.peek()
    assert nxt is not None and nxt.kind == "KEYWORD"
    if nxt.value == "LEFT":
        cur.expect_keyword("LEFT")
        cur.expect_keyword("JOIN")
        join_type = "LEFT"
    elif nxt.value == "INNER":
        cur.expect_keyword("INNER")
        cur.expect_keyword("JOIN")
        join_type = "INNER"
    elif nxt.value == "JOIN":
        cur.expect_keyword("JOIN")
        join_type = "INNER"
    else:
        raise SQLSyntaxError(f"Expected JOIN, got {nxt.value!r}")

    table = cur.expect("IDENT").value
    assert isinstance(table, str)
    alias = _parse_optional_table_alias(cur)

    cur.expect_keyword("ON")
    on_expr = _parse_or_expr(cur)
    return JoinClause(
        join_type=join_type,
        table=table,
        alias=alias,
        on=on_expr,
    )


def _parse_column_ref(cur: _Cursor) -> str:
    """Parse col or qualifier.col → 'col' or 'qualifier.col'."""
    first = cur.expect("IDENT").value
    assert isinstance(first, str)
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "DOT":
        cur.next()
        second = cur.expect("IDENT").value
        assert isinstance(second, str)
        return f"{first}.{second}"
    return first


def _parse_select_items(cur: _Cursor) -> list[SelectItem]:
    """Parse col|agg [AS alias], ... (at least one item)."""
    items: list[SelectItem] = []
    while True:
        items.append(_parse_one_select_item(cur))
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break
    return items


def _parse_one_select_item(cur: _Cursor) -> SelectItem:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "STAR":
        raise SQLSyntaxError(
            "Cannot mix aggregates with plain columns "
            "(use SELECT * or a projection list)"
        )
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value in _AGG_FUNCS:
        agg = _parse_aggregate(cur)
        alias = _parse_optional_alias(cur)
        return SelectItem(aggregate=agg, alias=alias)

    if _peek_subquery(cur):
        sub = _parse_subquery(cur)
        alias = _parse_optional_alias(cur)
        return SelectItem(subquery=sub, alias=alias)

    if _peek_literal_token(cur):
        lit = _parse_literal(cur)
        alias = _parse_optional_alias(cur)
        return SelectItem(is_literal=True, literal=lit, alias=alias)

    if nxt is None or nxt.kind != "IDENT":
        raise SQLSyntaxError(
            "SELECT needs * , an aggregate, a subquery, "
            "a literal, or a column list"
        )
    col = _parse_column_ref(cur)
    alias = _parse_optional_alias(cur)
    return SelectItem(column=col, alias=alias)


def _peek_literal_token(cur: _Cursor) -> bool:
    """True when the next token can start a SELECT-list literal."""
    nxt = cur.peek()
    if nxt is None:
        return False
    if nxt.kind in ("NUMBER", "FLOAT", "STRING"):
        return True
    return (
        nxt.kind == "KEYWORD"
        and nxt.value in ("NULL", "TRUE", "FALSE")
    )


def _peek_subquery(cur: _Cursor) -> bool:
    """True when the next tokens are ( SELECT ... )."""
    nxt = cur.peek()
    if nxt is None or nxt.kind != "LPAREN":
        return False
    nxt2 = cur.peek_ahead(1)
    return (
        nxt2 is not None
        and nxt2.kind == "KEYWORD"
        and nxt2.value == "SELECT"
    )


def _parse_subquery(cur: _Cursor) -> Select:
    """Parse a parenthesized SELECT used as a subquery."""
    cur.expect("LPAREN")
    stmt = _parse_select(cur)
    cur.expect("RPAREN")
    if stmt.joins:
        raise SQLSyntaxError(
            "JOINs inside subqueries are not supported yet"
        )
    return stmt


def _parse_optional_alias(cur: _Cursor) -> Optional[str]:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "AS":
        cur.expect_keyword("AS")
        alias = cur.expect("IDENT").value
        assert isinstance(alias, str)
        return alias
    return None


def _parse_aggregate(cur: _Cursor) -> Aggregate:
    """Parse COUNT(*) | COUNT([DISTINCT] col) | MIN/MAX/SUM/AVG(col)."""
    func_tok = cur.next()
    assert func_tok.kind == "KEYWORD"
    func = func_tok.value
    if func not in _AGG_FUNCS:
        raise SQLSyntaxError(f"Unknown aggregate: {func!r}")
    cur.expect("LPAREN")

    if func == "COUNT":
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "STAR":
            cur.expect("STAR")
            cur.expect("RPAREN")
            return Aggregate(func="COUNT", column=None)
        distinct = False
        if (
            nxt is not None
            and nxt.kind == "KEYWORD"
            and nxt.value == "DISTINCT"
        ):
            cur.expect_keyword("DISTINCT")
            distinct = True
        col = _parse_column_ref(cur)
        cur.expect("RPAREN")
        return Aggregate(func="COUNT", column=col, distinct=distinct)

    # MIN / MAX / SUM / AVG need a column name (no DISTINCT).
    col = _parse_column_ref(cur)
    cur.expect("RPAREN")
    return Aggregate(func=func, column=col)


def _parse_group_by(cur: _Cursor) -> list[str]:
    cur.expect_keyword("GROUP")
    cur.expect_keyword("BY")
    cols: list[str] = []
    while True:
        cols.append(_parse_column_ref(cur))
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break
    if not cols:
        raise SQLSyntaxError("GROUP BY needs at least one column")
    return cols


def _parse_having(cur: _Cursor) -> WhereExpr:
    cur.expect_keyword("HAVING")
    return _parse_having_or_expr(cur)


def _parse_having_or_expr(cur: _Cursor) -> WhereExpr:
    left = _parse_having_and_expr(cur)
    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "OR":
            break
        cur.expect_keyword("OR")
        right = _parse_having_and_expr(cur)
        left = BoolOr(left=left, right=right)
    return left


def _parse_having_and_expr(cur: _Cursor) -> WhereExpr:
    left = _parse_having_not_expr(cur)
    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "AND":
            break
        cur.expect_keyword("AND")
        right = _parse_having_not_expr(cur)
        left = BoolAnd(left=left, right=right)
    return left


def _parse_having_not_expr(cur: _Cursor) -> WhereExpr:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "NOT":
        cur.expect_keyword("NOT")
        return NotWhere(expr=_parse_having_not_expr(cur))
    return _parse_having_predicate(cur)


def _parse_having_predicate(cur: _Cursor) -> WhereExpr:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "LPAREN":
        if _peek_subquery(cur):
            raise SQLSyntaxError(
                "Scalar subquery must be on the right-hand side of a "
                "HAVING comparison"
            )
        cur.next()
        expr = _parse_having_or_expr(cur)
        cur.expect("RPAREN")
        return expr

    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value in _AGG_FUNCS:
        agg = _parse_aggregate(cur)
        op_tok = cur.expect("OP")
        op = op_tok.value
        assert isinstance(op, str)
        if op not in ("=", "!=", "<>", "<", "<=", ">", ">="):
            raise SQLSyntaxError(f"Unsupported HAVING operator {op!r}")
        if _peek_subquery(cur):
            return AggCompareSubqueryWhere(
                aggregate=agg, op=op, subquery=_parse_subquery(cur)
            )
        value = _parse_literal(cur)
        return AggCompareWhere(aggregate=agg, op=op, value=value)

    # Group-key / alias comparison (same shapes as WHERE on a column).
    col = _parse_column_ref(cur)

    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "IS":
        cur.expect_keyword("IS")
        nxt2 = cur.peek()
        if nxt2 is not None and nxt2.kind == "KEYWORD" and nxt2.value == "NOT":
            cur.expect_keyword("NOT")
            cur.expect_keyword("NULL")
            return IsNotNullWhere(column=col)
        cur.expect_keyword("NULL")
        return IsNullWhere(column=col)

    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "IN":
        return _parse_in(cur, col)
    if (
        nxt is not None
        and nxt.kind == "KEYWORD"
        and nxt.value == "NOT"
        and cur.peek_ahead(1) is not None
        and cur.peek_ahead(1).kind == "KEYWORD"
        and cur.peek_ahead(1).value == "IN"
    ):
        cur.expect_keyword("NOT")
        return _parse_in(cur, col, negated=True)

    op_tok = cur.expect("OP")
    op = op_tok.value
    assert isinstance(op, str)
    if op not in ("=", "!=", "<>", "<", "<=", ">", ">="):
        raise SQLSyntaxError(f"Unsupported HAVING operator {op!r}")
    # Subquery, literal, or another column.
    if _peek_subquery(cur):
        return CompareSubqueryWhere(
            column=col, op=op, subquery=_parse_subquery(cur)
        )
    peek = cur.peek()
    if peek is not None and peek.kind == "IDENT":
        right = _parse_column_ref(cur)
        return ColCompareWhere(left=col, op=op, right=right)
    value = _parse_literal(cur)
    if op == "=":
        return EqualWhere(column=col, value=value)
    return CompareWhere(column=col, op=op, value=value)


def _parse_order_by(cur: _Cursor) -> OrderBy:
    cur.expect_keyword("ORDER")
    cur.expect_keyword("BY")

    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value in _AGG_FUNCS:
        agg = _parse_aggregate(cur)
        direction = "ASC"
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "KEYWORD" and nxt.value in (
            "ASC",
            "DESC",
        ):
            direction = cur.next().value
            assert isinstance(direction, str)
        return OrderBy(
            column=aggregate_label(agg),
            direction=direction,
            aggregate=agg,
        )

    col = _parse_column_ref(cur)

    direction = "ASC"
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value in (
        "ASC",
        "DESC",
    ):
        direction = cur.next().value
        assert isinstance(direction, str)

    return OrderBy(column=col, direction=direction)


def _parse_limit(cur: _Cursor) -> int:
    cur.expect_keyword("LIMIT")
    tok = cur.next()
    if tok.kind != "NUMBER":
        raise SQLSyntaxError(
            f"LIMIT needs an integer, got {tok.value!r}"
        )
    assert isinstance(tok.value, int)
    if tok.value < 0:
        raise SQLSyntaxError(
            f"LIMIT must be non-negative, got {tok.value}"
        )
    return tok.value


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
    assignments: list[tuple[str, LiteralValue]] = []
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


# ---------------------------------------------------------------------------
# WHERE expression parser (OR < AND < NOT < predicate)
# ---------------------------------------------------------------------------


def _parse_where(cur: _Cursor) -> WhereClause:
    cur.expect_keyword("WHERE")
    expr = _parse_or_expr(cur)
    return _canonicalize_where(expr)


def _parse_or_expr(cur: _Cursor) -> WhereExpr:
    left = _parse_and_expr(cur)
    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "OR":
            break
        cur.expect_keyword("OR")
        right = _parse_and_expr(cur)
        left = BoolOr(left=left, right=right)
    return left


def _parse_and_expr(cur: _Cursor) -> WhereExpr:
    left = _parse_not_expr(cur)
    while True:
        nxt = cur.peek()
        if nxt is None or nxt.kind != "KEYWORD" or nxt.value != "AND":
            break
        cur.expect_keyword("AND")
        right = _parse_not_expr(cur)
        left = BoolAnd(left=left, right=right)
    return left


def _parse_not_expr(cur: _Cursor) -> WhereExpr:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "NOT":
        cur.expect_keyword("NOT")
        return NotWhere(expr=_parse_not_expr(cur))
    return _parse_predicate(cur)


def _parse_exists(cur: _Cursor, *, negated: bool = False) -> ExistsWhere:
    cur.expect_keyword("EXISTS")
    return ExistsWhere(subquery=_parse_subquery(cur), negated=negated)


def _parse_predicate(cur: _Cursor) -> WhereExpr:
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "LPAREN":
        if _peek_subquery(cur):
            raise SQLSyntaxError(
                "Scalar subquery must be on the right-hand side of a "
                "comparison (e.g. col = (SELECT ...))"
            )
        cur.next()
        expr = _parse_or_expr(cur)
        cur.expect("RPAREN")
        return expr

    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "EXISTS":
        return _parse_exists(cur)

    col = _parse_column_ref(cur)

    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "IS":
        cur.expect_keyword("IS")
        nxt2 = cur.peek()
        if nxt2 is not None and nxt2.kind == "KEYWORD" and nxt2.value == "NOT":
            cur.expect_keyword("NOT")
            cur.expect_keyword("NULL")
            return IsNotNullWhere(column=col)
        cur.expect_keyword("NULL")
        return IsNullWhere(column=col)
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "IN":
        return _parse_in(cur, col)
    if (
        nxt is not None
        and nxt.kind == "KEYWORD"
        and nxt.value == "NOT"
        and cur.peek_ahead(1) is not None
        and cur.peek_ahead(1).kind == "KEYWORD"
        and cur.peek_ahead(1).value == "IN"
    ):
        cur.expect_keyword("NOT")
        return _parse_in(cur, col, negated=True)
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "BETWEEN":
        return _parse_between(cur, col)
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "LIKE":
        return _parse_like(cur, col)

    op_tok = cur.expect("OP")
    op = op_tok.value
    assert isinstance(op, str)
    if op not in ("=", "!=", "<>", "<", "<=", ">", ">="):
        raise SQLSyntaxError(f"Unsupported WHERE operator {op!r}")

    # Right-hand side: scalar subquery, column, or literal.
    if _peek_subquery(cur):
        return CompareSubqueryWhere(
            column=col, op=op, subquery=_parse_subquery(cur)
        )

    peek = cur.peek()
    if peek is not None and peek.kind == "IDENT":
        right = _parse_column_ref(cur)
        return ColCompareWhere(left=col, op=op, right=right)

    value = _parse_literal(cur)
    if op == "=":
        return EqualWhere(column=col, value=value)
    return CompareWhere(column=col, op=op, value=value)


def _parse_in(
    cur: _Cursor, col: str, *, negated: bool = False
) -> Union[InWhere, InSubqueryWhere]:
    cur.expect_keyword("IN")
    cur.expect("LPAREN")
    # IN (SELECT ...) / NOT IN (SELECT ...)
    nxt = cur.peek()
    if nxt is not None and nxt.kind == "KEYWORD" and nxt.value == "SELECT":
        stmt = _parse_select(cur)
        cur.expect("RPAREN")
        if stmt.joins:
            raise SQLSyntaxError(
                "JOINs inside subqueries are not supported yet"
            )
        return InSubqueryWhere(
            column=col, subquery=stmt, negated=negated
        )

    if negated:
        raise SQLSyntaxError(
            "NOT IN currently requires a subquery: "
            "NOT IN (SELECT ...); use NOT (col IN (...)) for literal lists"
        )

    values: list[LiteralValue] = []
    while True:
        values.append(_parse_literal(cur))
        nxt = cur.peek()
        if nxt is not None and nxt.kind == "COMMA":
            cur.next()
            continue
        break
    cur.expect("RPAREN")
    if not values:
        raise SQLSyntaxError("IN list cannot be empty")
    return InWhere(column=col, values=values)


def _parse_between(cur: _Cursor, col: str) -> BetweenWhere:
    cur.expect_keyword("BETWEEN")
    low = _parse_literal(cur)
    cur.expect_keyword("AND")
    high = _parse_literal(cur)
    return BetweenWhere(column=col, low=low, high=high)


def _parse_like(cur: _Cursor, col: str) -> LikeWhere:
    cur.expect_keyword("LIKE")
    tok = cur.next()
    if tok.kind != "STRING":
        raise SQLSyntaxError(
            f"LIKE needs a string pattern, got {tok.value!r}"
        )
    assert isinstance(tok.value, str)
    return LikeWhere(column=col, pattern=tok.value)


def _flatten_bool_and(expr: WhereExpr) -> list[WhereExpr]:
    """Flatten a left/right BoolAnd tree into a list of conjuncts."""
    if isinstance(expr, BoolAnd):
        return _flatten_bool_and(expr.left) + _flatten_bool_and(expr.right)
    return [expr]


def _as_equal(expr: WhereExpr) -> Optional[EqualWhere]:
    if isinstance(expr, EqualWhere):
        return expr
    if isinstance(expr, CompareWhere) and expr.op == "=":
        return EqualWhere(column=expr.column, value=expr.value)
    return None


def _canonicalize_where(expr: WhereExpr) -> WhereClause:
    """
    Collapse common shapes back to EqualWhere / RangeWhere / AndWhere
    so Day 12 / Day 20 tests keep seeing the same objects.
    """
    # Single equality.
    eq = _as_equal(expr)
    if eq is not None:
        return eq

    # Flat AND of only equalities → AndWhere (or EqualWhere if one).
    if isinstance(expr, BoolAnd):
        parts = _flatten_bool_and(expr)
        equals: list[EqualWhere] = []
        all_eq = True
        for p in parts:
            e = _as_equal(p)
            if e is None:
                all_eq = False
                break
            equals.append(e)
        if all_eq and equals:
            if len(equals) == 1:
                return equals[0]
            return AndWhere(conditions=equals)

        # Classic inclusive PK range: col >= lo AND col <= hi
        if len(parts) == 2:
            range_where = _try_classic_range(parts[0], parts[1])
            if range_where is not None:
                return range_where
            range_where = _try_classic_range(parts[1], parts[0])
            if range_where is not None:
                return range_where

    return expr


def _try_classic_range(
    left: WhereExpr, right: WhereExpr
) -> Optional[RangeWhere]:
    """Match col >= lo AND col <= hi (same column, INT bounds)."""
    if not isinstance(left, CompareWhere) or not isinstance(
        right, CompareWhere
    ):
        return None
    if left.op != ">=" or right.op != "<=":
        return None
    if left.column != right.column:
        return None
    if not isinstance(left.value, int) or not isinstance(right.value, int):
        return None
    return RangeWhere(
        column=left.column, low=left.value, high=right.value
    )


def _parse_literal(cur: _Cursor) -> LiteralValue:
    tok = cur.next()
    if tok.kind == "NUMBER":
        assert isinstance(tok.value, int)
        return tok.value
    if tok.kind == "FLOAT":
        assert isinstance(tok.value, float)
        return tok.value
    if tok.kind == "STRING":
        assert isinstance(tok.value, str)
        return tok.value
    if tok.kind == "KEYWORD" and tok.value == "NULL":
        return None
    if tok.kind == "KEYWORD" and tok.value == "TRUE":
        return True
    if tok.kind == "KEYWORD" and tok.value == "FALSE":
        return False
    raise SQLSyntaxError(
        f"Expected literal (number, string, NULL, TRUE, FALSE), "
        f"got {tok.kind}({tok.value!r})"
    )


def format_where_expr(expr: Optional[WhereExpr]) -> str:
    """Pretty-print a WHERE tree for EXPLAIN Condition lines."""
    if expr is None:
        return "(none)"
    if isinstance(expr, EqualWhere):
        return _format_equal(expr)
    if isinstance(expr, CompareWhere):
        return _format_compare(expr)
    if isinstance(expr, ColCompareWhere):
        return f"{expr.left} {expr.op} {expr.right}"
    if isinstance(expr, RangeWhere):
        return (
            f"{expr.column} >= {expr.low} "
            f"AND {expr.column} <= {expr.high}"
        )
    if isinstance(expr, AndWhere):
        return " AND ".join(_format_equal(c) for c in expr.conditions)
    if isinstance(expr, LikeWhere):
        return f"{expr.column} LIKE '{expr.pattern}'"
    if isinstance(expr, InWhere):
        inner = ", ".join(_format_lit(v) for v in expr.values)
        return f"{expr.column} IN ({inner})"
    if isinstance(expr, CompareSubqueryWhere):
        return (
            f"{expr.column} {expr.op} "
            f"(SELECT ... FROM {expr.subquery.table})"
        )
    if isinstance(expr, InSubqueryWhere):
        kw = "NOT IN" if expr.negated else "IN"
        return (
            f"{expr.column} {kw} "
            f"(SELECT ... FROM {expr.subquery.table})"
        )
    if isinstance(expr, ExistsWhere):
        kw = "NOT EXISTS" if expr.negated else "EXISTS"
        return f"{kw} (SELECT ... FROM {expr.subquery.table})"
    if isinstance(expr, BetweenWhere):
        return (
            f"{expr.column} BETWEEN {_format_lit(expr.low)} "
            f"AND {_format_lit(expr.high)}"
        )
    if isinstance(expr, IsNullWhere):
        return f"{expr.column} IS NULL"
    if isinstance(expr, IsNotNullWhere):
        return f"{expr.column} IS NOT NULL"
    if isinstance(expr, NotWhere):
        inner = format_where_expr(expr.expr)
        if isinstance(expr.expr, (BoolAnd, BoolOr)):
            return f"NOT ({inner})"
        return f"NOT {inner}"
    if isinstance(expr, BoolAnd):
        return (
            f"{_fmt_child(expr.left, and_parent=True)} AND "
            f"{_fmt_child(expr.right, and_parent=True)}"
        )
    if isinstance(expr, BoolOr):
        return (
            f"{_fmt_child(expr.left, or_parent=True)} OR "
            f"{_fmt_child(expr.right, or_parent=True)}"
        )
    if isinstance(expr, AggCompareWhere):
        return (
            f"{aggregate_label(expr.aggregate)} {expr.op} "
            f"{_format_lit(expr.value)}"
        )
    if isinstance(expr, AggCompareSubqueryWhere):
        return (
            f"{aggregate_label(expr.aggregate)} {expr.op} "
            f"(SELECT ... FROM {expr.subquery.table})"
        )
    return str(expr)


def _format_lit(value: LiteralValue) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return f"'{value}'"
    if value is True:
        return "TRUE"
    if value is False:
        return "FALSE"
    return str(value)


def _format_equal(cond: EqualWhere) -> str:
    return f"{cond.column} = {_format_lit(cond.value)}"


def _format_compare(cond: CompareWhere) -> str:
    return f"{cond.column} {cond.op} {_format_lit(cond.value)}"


def _fmt_child(
    expr: WhereExpr,
    *,
    and_parent: bool = False,
    or_parent: bool = False,
) -> str:
    text = format_where_expr(expr)
    if or_parent and isinstance(expr, BoolAnd):
        return text
    if and_parent and isinstance(expr, BoolOr):
        return f"({text})"
    if or_parent and isinstance(expr, BoolOr):
        return text
    return text
