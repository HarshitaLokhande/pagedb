"""
planner.py — choose a simple access path for SELECT / UPDATE / DELETE.

This is a *rule-based* planner (no cost model).  It looks at the WHERE
clause, the table's primary key, and any secondary indexes, then picks one of:

    PK_POINT_LOOKUP   — WHERE pk = value          (B+ tree search)
    PK_RANGE_SCAN     — WHERE pk in an INT range  (B+ tree range)
    INDEX_LOOKUP      — WHERE indexed_col = value (secondary index)
    FULL_TABLE_SCAN   — no WHERE, or a non-key / non-indexed filter
    ROW_COUNT         — COUNT(*) with no WHERE    (catalog row_count)
    PK_FIRST          — MIN(pk) with no WHERE     (leftmost leaf entry)
    PK_LAST           — MAX(pk) with no WHERE     (rightmost leaf entry)

Priority: a primary-key equality always wins over a secondary index.
When WHERE is a top-level AND (or legacy AndWhere) containing an
indexable predicate, that predicate drives the access path.  The
executor always re-checks the *full* WHERE on every fetched row.

ORDER BY on the primary key needs no sort (B+ tree leaf order; reverse
for DESC).  ORDER BY on any other column needs a SORT step.

The executor runs whatever plan we return, so EXPLAIN always matches
what really executes.
"""

from dataclasses import dataclass, field
from typing import Optional, Union

from pagedb_core.errors import SQLSyntaxError, UnknownTableError
from pagedb_core.parser import (
    Aggregate,
    AggCompareSubqueryWhere,
    AggCompareWhere,
    AndWhere,
    BetweenWhere,
    BoolAnd,
    BoolOr,
    ColCompareWhere,
    CompareSubqueryWhere,
    CompareWhere,
    Delete,
    EqualWhere,
    ExistsWhere,
    InSubqueryWhere,
    InWhere,
    IsNotNullWhere,
    IsNullWhere,
    JoinClause,
    LikeWhere,
    NotWhere,
    OrderBy,
    RangeWhere,
    Select,
    SelectItem,
    Update,
    WhereClause,
    WhereExpr,
    aggregate_label,
    format_where_expr,
)

# TableInfo / IndexInfo live in executor.py; we only need a few fields
# here, so we avoid importing them (circular import).

# Access-method names shown in EXPLAIN and used by the executor.
PK_POINT_LOOKUP = "PK_POINT_LOOKUP"
PK_RANGE_SCAN = "PK_RANGE_SCAN"
INDEX_LOOKUP = "INDEX_LOOKUP"
FULL_TABLE_SCAN = "FULL_TABLE_SCAN"
ROW_COUNT = "ROW_COUNT"
PK_FIRST = "PK_FIRST"
PK_LAST = "PK_LAST"

# Join algorithms (EXPLAIN + executor).
INDEX_NESTED_LOOP = "INDEX_NESTED_LOOP"
NESTED_LOOP = "NESTED_LOOP"
HASH_JOIN = "HASH_JOIN"

# Tests may set FORCE_JOIN_ALGORITHM[0] to force one algorithm.
FORCE_JOIN_ALGORITHM: list[Optional[str]] = [None]

# Statements the planner knows how to plan.
Plannable = Union[Select, Update, Delete]


@dataclass
class JoinPlan:
    """One join step in a left-deep plan."""

    join_type: str  # INNER | LEFT
    algorithm: str
    right_table: str
    right_alias: str
    on: WhereExpr
    right_access: str = FULL_TABLE_SCAN
    right_index: Optional[str] = None
    left_key: Optional[str] = None
    right_key: Optional[str] = None
    build_side: Optional[str] = None  # "left" | "right" for HASH_JOIN
    estimated_rows: int = 0
    # WHERE pushdown applied to the right table before / during the join.
    pushed_where: Optional[WhereExpr] = None


@dataclass(frozen=True)
class CorrParam:
    """
    Placeholder for an outer-row column value.

    Placed in EqualWhere / CompareWhere.value when a subquery predicate
    is correlated (`inner_col = outer.col`).  The planner treats it like
    a non-NULL equality for access-path choice; the executor binds the
    real value once per outer row.
    """

    corr: str
    column: str


@dataclass
class SubqueryPlan:
    """
    One subquery attached to an outer Plan.

    kind is "scalar", "in", or "exists".
    Uncorrelated subqueries are evaluated once and cached; correlated
    ones run once per outer row with CorrParam values bound in.
    """

    index: int  # 1-based, for EXPLAIN
    kind: str  # "scalar" | "in" | "exists"
    select: Select
    plan: "Plan"
    correlated: bool = False
    # Runtime cache (filled once by the executor for uncorrelated).
    cached: bool = False
    cached_scalar: object = None
    cached_values: Optional[list] = None
    cached_exists: Optional[bool] = None


# INT bounds used when a PK range is open on one side.
_PK_MIN = -(2**63)
_PK_MAX = 2**63 - 1


@dataclass
class Plan:
    """
    One concrete access path for a query.

    estimated_rows is a *hint* for EXPLAIN, not a guarantee:
      - point lookup  -> 1
      - PK range      -> high - low + 1 when both bounds are real;
        open-ended ranges (sentinel min/max) use row_count // 2;
        always clamped to [0, row_count]
      - index lookup  -> max(1, row_count // 10) when the table is
        non-empty (fixed fraction; we do not yet track distinct hash
        buckets / distinct values per index)
      - full scan     -> table.row_count (real size from the catalog)
      - aggregates / shortcuts -> 1
      - with LIMIT    -> min(estimate, limit)

    Roughness: estimates ignore selectivity of residual filters, OR
    branches, LIKE/IN, and missing keys inside a PK range window.

    filters holds residual equality predicates for legacy AndWhere
    plans (kept for older tests / EXPLAIN).  where_filter is the full
    original WHERE; the executor re-evaluates it on every fetched row.
    """

    access_method: str
    table: str
    condition: Optional[Union[EqualWhere, RangeWhere]]
    estimated_rows: int
    order_by: Optional[OrderBy] = None
    needs_sort: bool = False
    limit: Optional[int] = None
    aggregate: Optional[Aggregate] = None
    index_name: Optional[str] = None
    filters: list[EqualWhere] = field(default_factory=list)
    where_filter: Optional[WhereExpr] = None
    distinct: bool = False
    group_by: Optional[list[str]] = None
    having: Optional[WhereExpr] = None
    select_items: Optional[list[SelectItem]] = None
    # Rewritten SELECT list (qualified columns) for join plans.
    select_list: Optional[list[tuple[str, Optional[str]]]] = None
    # Join extras (None / empty → single-table plan).
    table_alias: Optional[str] = None
    joins: list[JoinPlan] = field(default_factory=list)
    # Correlation name → pushed single-table WHERE.
    pushed_filters: dict[str, WhereExpr] = field(default_factory=dict)
    # Output estimate after grouping (EXPLAIN shows separately).
    estimated_groups: Optional[int] = None
    # Ordered correlation names in join order (leftmost first).
    join_order: list[str] = field(default_factory=list)
    # Leftmost table scan estimate (EXPLAIN); estimated_rows is final.
    base_estimated_rows: Optional[int] = None
    # Subqueries in WHERE / HAVING / SELECT list.
    subqueries: list[SubqueryPlan] = field(default_factory=list)


def plan_statement(
    stmt: Plannable,
    tables: dict,
    indexes: Optional[dict] = None,
    *,
    outer_scope: Optional[list[tuple[str, str, object]]] = None,
) -> Plan:
    """
    Build a Plan for SELECT, UPDATE, or DELETE.

    `tables` maps table name -> TableInfo (from executor.py).
    `indexes` maps index name -> IndexInfo (optional; empty = no indexes).
    `outer_scope` is set when planning a nested subquery so correlation
    names from enclosing queries resolve.

    Raises UnknownTableError / SQLSyntaxError for bad table or WHERE shapes
    (same checks the executor used to do inline).
    """
    if indexes is None:
        indexes = {}
    if outer_scope is None:
        outer_scope = []

    if isinstance(stmt, Select):
        plan = _plan_select(stmt, tables, indexes)
        return _attach_subqueries(
            plan,
            tables,
            indexes,
            where=stmt.where,
            having=stmt.having,
            select_items=stmt.select_items,
            stmt=stmt,
            outer_scope=outer_scope,
        )

    if isinstance(stmt, (Update, Delete)):
        plan = _plan_for(stmt.table, stmt.where, tables, indexes)
        return _attach_subqueries(
            plan,
            tables,
            indexes,
            where=stmt.where,
            stmt=stmt,
            outer_scope=outer_scope,
        )

    raise SQLSyntaxError(
        f"Cannot plan statement type: {type(stmt).__name__}"
    )


def _subquery_column_count(stmt: Select, tables: dict) -> int:
    """How many columns a subquery SELECT produces."""
    if stmt.aggregate is not None and stmt.select_items is None:
        return 1
    if stmt.select_items is not None:
        return len(stmt.select_items)
    if stmt.select_list is not None:
        return len(stmt.select_list)
    info = tables.get(stmt.table)
    if info is None:
        raise UnknownTableError(f"Unknown table: {stmt.table!r}")
    return len(info.col_names)


def _require_one_column_subquery(stmt: Select, tables: dict) -> None:
    n = _subquery_column_count(stmt, tables)
    if n != 1:
        raise SQLSyntaxError(
            f"Subquery must return exactly one column, got {n}"
        )


def _walk_subquery_selects(
    expr: Optional[WhereExpr],
) -> list[tuple[str, Select]]:
    """Collect (kind, Select) pairs from a WHERE/HAVING tree."""
    if expr is None:
        return []
    if isinstance(expr, CompareSubqueryWhere):
        return [("scalar", expr.subquery)]
    if isinstance(expr, InSubqueryWhere):
        return [("in", expr.subquery)]
    if isinstance(expr, ExistsWhere):
        return [("exists", expr.subquery)]
    if isinstance(expr, AggCompareSubqueryWhere):
        return [("scalar", expr.subquery)]
    if isinstance(expr, NotWhere):
        return _walk_subquery_selects(expr.expr)
    if isinstance(expr, (BoolAnd, BoolOr)):
        return _walk_subquery_selects(expr.left) + _walk_subquery_selects(
            expr.right
        )
    if isinstance(expr, AndWhere):
        out: list[tuple[str, Select]] = []
        for c in expr.conditions:
            out.extend(_walk_subquery_selects(c))
        return out
    return []


def _stmt_scope(
    stmt: Plannable, tables: dict
) -> list[tuple[str, str, object]]:
    """Correlation scope contributed by this statement's FROM tables."""
    if isinstance(stmt, Select):
        return _build_scope(stmt, tables)
    info = tables.get(stmt.table)
    if info is None:
        raise UnknownTableError(f"Unknown table: {stmt.table!r}")
    return [(stmt.table, stmt.table, info)]


def _flip_compare_op(op: str) -> str:
    return {
        "=": "=",
        "!=": "!=",
        "<>": "<>",
        "<": ">",
        "<=": ">=",
        ">": "<",
        ">=": "<=",
    }.get(op, op)


def _resolve_subquery_ref(
    ref: str,
    inner_corr: str,
    inner_info,
    outer_scope: list[tuple[str, str, object]],
) -> tuple:
    """
    Resolve a column ref inside a subquery.

    Unqualified names prefer the inner table; unknown → clear error.
    Returns ("inner", bare_col) or ("outer", corr, bare_col).
    """
    qual, col = _split_col(ref)
    if qual is None:
        if col in inner_info.col_names:
            return ("inner", col)
        raise SQLSyntaxError(
            f"Unknown column {col!r} in table {inner_info.name!r}"
        )

    # Qualified with the inner correlation name (alias, or table when
    # there is no alias) → always inner.
    if qual == inner_corr:
        if col not in inner_info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {ref!r} in table {inner_info.name!r}"
            )
        return ("inner", col)

    # Outer scope (alias or table name of an enclosing query).
    # When the inner FROM uses an alias, the bare table name refers to
    # the outer occurrence (FROM t AS s ... t.id means outer t).
    for corr, tname, info in outer_scope:
        if qual == corr or qual == tname:
            if col not in info.col_names:
                raise SQLSyntaxError(
                    f"Unknown column {ref!r}"
                )
            return ("outer", corr, col)

    # No alias on the inner table: allow table-name qualification.
    if qual == inner_info.name:
        if col not in inner_info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {ref!r} in table {inner_info.name!r}"
            )
        return ("inner", col)

    raise SQLSyntaxError(
        f"Unknown table/alias {qual!r} in subquery"
    )


def _rewrite_correlated_where(
    expr: Optional[WhereExpr],
    inner_stmt: Select,
    tables: dict,
    outer_scope: list[tuple[str, str, object]],
) -> tuple[Optional[WhereExpr], bool]:
    """
    Rewrite subquery WHERE: strip inner qualifiers, turn outer equality
    comparisons into EqualWhere/CompareWhere with CorrParam values.

    Returns (rewritten_expr, is_correlated).
    """
    if expr is None:
        return None, False
    if not outer_scope:
        # Still strip inner qualifiers so bare names validate.
        pass

    inner_info = tables.get(inner_stmt.table)
    if inner_info is None:
        raise UnknownTableError(f"Unknown table: {inner_stmt.table!r}")
    inner_corr = _corr_name(inner_stmt.table, inner_stmt.table_alias)

    def resolve(ref: str) -> tuple:
        return _resolve_subquery_ref(
            ref, inner_corr, inner_info, outer_scope
        )

    def walk(node: WhereExpr) -> tuple[WhereExpr, bool]:
        if isinstance(node, EqualWhere):
            kind = resolve(node.column)
            if kind[0] == "outer":
                raise SQLSyntaxError(
                    f"Correlated column {node.column!r} cannot be "
                    f"on the left of a literal comparison inside a "
                    f"subquery; qualify the inner column instead"
                )
            return EqualWhere(column=kind[1], value=node.value), False

        if isinstance(node, CompareWhere):
            kind = resolve(node.column)
            if kind[0] == "outer":
                raise SQLSyntaxError(
                    f"Correlated column {node.column!r} cannot be "
                    f"on the left of a literal comparison inside a "
                    f"subquery; qualify the inner column instead"
                )
            return CompareWhere(
                column=kind[1], op=node.op, value=node.value
            ), False

        if isinstance(node, ColCompareWhere):
            left = resolve(node.left)
            right = resolve(node.right)
            if left[0] == "inner" and right[0] == "inner":
                return (
                    ColCompareWhere(
                        left=left[1], op=node.op, right=right[1]
                    ),
                    False,
                )
            if left[0] == "inner" and right[0] == "outer":
                param = CorrParam(corr=right[1], column=right[2])
                if node.op == "=":
                    return EqualWhere(column=left[1], value=param), True
                return (
                    CompareWhere(
                        column=left[1], op=node.op, value=param
                    ),
                    True,
                )
            if left[0] == "outer" and right[0] == "inner":
                param = CorrParam(corr=left[1], column=left[2])
                op = _flip_compare_op(node.op)
                if op == "=":
                    return EqualWhere(column=right[1], value=param), True
                return (
                    CompareWhere(
                        column=right[1], op=op, value=param
                    ),
                    True,
                )
            # outer vs outer — bind both at runtime via two CorrParams
            # compared as constants; encode as CompareWhere on a dummy
            # by evaluating during bind.  Represent as comparing params
            # with a synthetic always-true inner check when equal.
            raise SQLSyntaxError(
                "Comparing two outer columns inside a subquery is "
                "not supported"
            )

        if isinstance(node, RangeWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"Range predicate on outer column {node.column!r} "
                    f"is not supported"
                )
            return RangeWhere(
                column=kind[1], low=node.low, high=node.high
            ), False

        if isinstance(node, AndWhere):
            parts = []
            corr = False
            for c in node.conditions:
                p, cflag = walk(c)
                parts.append(p)
                corr = corr or cflag
            # Keep as BoolAnd chain if any non-Equal; else AndWhere.
            equals = []
            all_eq = True
            for p in parts:
                if isinstance(p, EqualWhere):
                    equals.append(p)
                else:
                    all_eq = False
                    break
            if all_eq and equals:
                if len(equals) == 1:
                    return equals[0], corr
                return AndWhere(conditions=equals), corr
            combined: WhereExpr = parts[0]
            for p in parts[1:]:
                combined = BoolAnd(left=combined, right=p)
            return combined, corr

        if isinstance(node, LikeWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"LIKE on outer column {node.column!r} is not "
                    f"supported"
                )
            return LikeWhere(column=kind[1], pattern=node.pattern), False

        if isinstance(node, InWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"IN on outer column {node.column!r} is not supported"
                )
            return InWhere(
                column=kind[1], values=list(node.values)
            ), False

        if isinstance(node, BetweenWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"BETWEEN on outer column {node.column!r} is not "
                    f"supported"
                )
            return BetweenWhere(
                column=kind[1], low=node.low, high=node.high
            ), False

        if isinstance(node, IsNullWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"IS NULL on outer column {node.column!r} is not "
                    f"supported"
                )
            return IsNullWhere(column=kind[1]), False

        if isinstance(node, IsNotNullWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"IS NOT NULL on outer column {node.column!r} is "
                    f"not supported"
                )
            return IsNotNullWhere(column=kind[1]), False

        if isinstance(node, NotWhere):
            inner, corr = walk(node.expr)
            return NotWhere(expr=inner), corr

        if isinstance(node, BoolAnd):
            left, c1 = walk(node.left)
            right, c2 = walk(node.right)
            return BoolAnd(left=left, right=right), c1 or c2

        if isinstance(node, BoolOr):
            left, c1 = walk(node.left)
            right, c2 = walk(node.right)
            return BoolOr(left=left, right=right), c1 or c2

        # Nested subqueries / EXISTS / IN-subquery: leave as-is; column
        # on the outer side of InSubqueryWhere still needs resolving.
        if isinstance(node, CompareSubqueryWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"Unsupported correlated form on {node.column!r}"
                )
            return (
                CompareSubqueryWhere(
                    column=kind[1],
                    op=node.op,
                    subquery=node.subquery,
                ),
                False,
            )

        if isinstance(node, InSubqueryWhere):
            kind = resolve(node.column)
            if kind[0] != "inner":
                raise SQLSyntaxError(
                    f"Unsupported correlated form on {node.column!r}"
                )
            return (
                InSubqueryWhere(
                    column=kind[1],
                    subquery=node.subquery,
                    negated=node.negated,
                ),
                False,
            )

        if isinstance(node, ExistsWhere):
            return node, False

        return node, False

    return walk(expr)


def _attach_subqueries(
    plan: Plan,
    tables: dict,
    indexes: dict,
    *,
    where: Optional[WhereExpr] = None,
    having: Optional[WhereExpr] = None,
    select_items: Optional[list[SelectItem]] = None,
    stmt: Optional[Plannable] = None,
    outer_scope: Optional[list[tuple[str, str, object]]] = None,
) -> Plan:
    """
    Plan every subquery referenced by this statement and hang
    SubqueryPlan entries on `plan` (same object EXPLAIN uses).
    """
    if outer_scope is None:
        outer_scope = []

    found: list[tuple[str, Select]] = []
    found.extend(_walk_subquery_selects(where))
    found.extend(_walk_subquery_selects(having))
    if select_items is not None:
        for item in select_items:
            if item.subquery is not None:
                found.append(("scalar", item.subquery))

    # Deduplicate by object identity (same AST node → one cache slot).
    seen: set[int] = set()
    unique: list[tuple[str, Select]] = []
    for kind, sel in found:
        sid = id(sel)
        if sid in seen:
            continue
        seen.add(sid)
        unique.append((kind, sel))

    parent_scope: list[tuple[str, str, object]] = list(outer_scope)
    if stmt is not None:
        parent_scope = list(outer_scope) + _stmt_scope(stmt, tables)

    subplans: list[SubqueryPlan] = []
    for i, (kind, sel) in enumerate(unique, start=1):
        if kind != "exists":
            _require_one_column_subquery(sel, tables)

        correlated = False
        if sel.where is not None and parent_scope:
            sel.where, correlated = _rewrite_correlated_where(
                sel.where, sel, tables, parent_scope
            )
        elif sel.where is not None:
            # No outer scope (top-level uncorrelated): still normalize
            # qualified inner refs to bare names when possible.
            sel.where, correlated = _rewrite_correlated_where(
                sel.where, sel, tables, []
            )

        inner = plan_statement(
            sel, tables, indexes, outer_scope=parent_scope
        )
        # Nested correlated children also imply this plan runs in a
        # correlated context only if *this* select references outer —
        # nested ones are planned on inner.plan.subqueries.
        subplans.append(
            SubqueryPlan(
                index=i,
                kind=kind,
                select=sel,
                plan=inner,
                correlated=correlated,
            )
        )
    plan.subqueries = subplans
    return plan


def _strip_single_table_ref(
    ref: str, info, *, corr: str, table: str, context: str
) -> str:
    """Allow corr.col / table.col → bare col on a single-table query."""
    qual, col = _split_col(ref)
    if qual is None:
        if col not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col!r} in table {info.name!r}"
            )
        return col
    if qual != corr and qual != table:
        raise SQLSyntaxError(
            f"Unknown table/alias {qual!r} in {context}"
        )
    if col not in info.col_names:
        raise SQLSyntaxError(
            f"Unknown column {ref!r} in table {info.name!r}"
        )
    return col


def _strip_single_table_where(
    expr: Optional[WhereExpr],
    info,
    *,
    corr: str,
    table: str,
) -> Optional[WhereExpr]:
    """Strip table/alias prefixes in a single-table WHERE (keep subqueries)."""
    if expr is None:
        return None

    def strip_ref(ref: str) -> str:
        return _strip_single_table_ref(
            ref, info, corr=corr, table=table, context="WHERE"
        )

    if isinstance(expr, EqualWhere):
        return EqualWhere(column=strip_ref(expr.column), value=expr.value)
    if isinstance(expr, CompareWhere):
        return CompareWhere(
            column=strip_ref(expr.column), op=expr.op, value=expr.value
        )
    if isinstance(expr, ColCompareWhere):
        return ColCompareWhere(
            left=strip_ref(expr.left),
            op=expr.op,
            right=strip_ref(expr.right),
        )
    if isinstance(expr, RangeWhere):
        return RangeWhere(
            column=strip_ref(expr.column), low=expr.low, high=expr.high
        )
    if isinstance(expr, AndWhere):
        return AndWhere(
            conditions=[
                EqualWhere(column=strip_ref(c.column), value=c.value)
                for c in expr.conditions
            ]
        )
    if isinstance(expr, LikeWhere):
        return LikeWhere(
            column=strip_ref(expr.column), pattern=expr.pattern
        )
    if isinstance(expr, InWhere):
        return InWhere(
            column=strip_ref(expr.column), values=list(expr.values)
        )
    if isinstance(expr, CompareSubqueryWhere):
        return CompareSubqueryWhere(
            column=strip_ref(expr.column),
            op=expr.op,
            subquery=expr.subquery,
        )
    if isinstance(expr, InSubqueryWhere):
        return InSubqueryWhere(
            column=strip_ref(expr.column),
            subquery=expr.subquery,
            negated=expr.negated,
        )
    if isinstance(expr, ExistsWhere):
        return expr
    if isinstance(expr, BetweenWhere):
        return BetweenWhere(
            column=strip_ref(expr.column), low=expr.low, high=expr.high
        )
    if isinstance(expr, IsNullWhere):
        return IsNullWhere(column=strip_ref(expr.column))
    if isinstance(expr, IsNotNullWhere):
        return IsNotNullWhere(column=strip_ref(expr.column))
    if isinstance(expr, NotWhere):
        return NotWhere(
            expr=_strip_single_table_where(
                expr.expr, info, corr=corr, table=table
            )
        )
    if isinstance(expr, BoolAnd):
        return BoolAnd(
            left=_strip_single_table_where(
                expr.left, info, corr=corr, table=table
            ),
            right=_strip_single_table_where(
                expr.right, info, corr=corr, table=table
            ),
        )
    if isinstance(expr, BoolOr):
        return BoolOr(
            left=_strip_single_table_where(
                expr.left, info, corr=corr, table=table
            ),
            right=_strip_single_table_where(
                expr.right, info, corr=corr, table=table
            ),
        )
    return expr


def _plan_select(stmt: Select, tables: dict, indexes: dict) -> Plan:
    if stmt.joins:
        return _plan_join_select(stmt, tables, indexes)

    info = tables.get(stmt.table)
    if info is None:
        raise UnknownTableError(f"Unknown table: {stmt.table!r}")

    # Allow users u ... WHERE u.id = ... by stripping the alias/table prefix.
    corr = _corr_name(stmt.table, stmt.table_alias)
    if stmt.where is not None:
        stmt.where = _strip_single_table_where(
            stmt.where, info, corr=corr, table=stmt.table
        )
    if stmt.select_list is not None:
        stmt.select_list = [
            (
                _strip_single_table_ref(
                    col, info, corr=corr, table=stmt.table, context="SELECT"
                ),
                alias,
            )
            for col, alias in stmt.select_list
        ]
    if stmt.select_items is not None:
        new_items: list[SelectItem] = []
        for it in stmt.select_items:
            if it.column is not None:
                new_items.append(
                    SelectItem(
                        column=_strip_single_table_ref(
                            it.column,
                            info,
                            corr=corr,
                            table=stmt.table,
                            context="SELECT",
                        ),
                        aggregate=None,
                        alias=it.alias,
                        subquery=it.subquery,
                    )
                )
            elif it.aggregate is not None and it.aggregate.column is not None:
                agg = it.aggregate
                new_items.append(
                    SelectItem(
                        column=None,
                        aggregate=Aggregate(
                            func=agg.func,
                            column=_strip_single_table_ref(
                                agg.column,
                                info,
                                corr=corr,
                                table=stmt.table,
                                context="SELECT",
                            ),
                            distinct=agg.distinct,
                        ),
                        alias=it.alias,
                        subquery=it.subquery,
                    )
                )
            else:
                new_items.append(it)
        stmt.select_items = new_items
    if stmt.aggregate is not None and stmt.aggregate.column is not None:
        agg = stmt.aggregate
        stmt.aggregate = Aggregate(
            func=agg.func,
            column=_strip_single_table_ref(
                agg.column,
                info,
                corr=corr,
                table=stmt.table,
                context="SELECT",
            ),
            distinct=agg.distinct,
        )

    _validate_select_projection(stmt, info)
    _validate_group_by(stmt, info)
    output_names = _select_output_names(stmt, info)
    needs_sort = _order_needs_sort(stmt, info, output_names)

    # GROUP BY / multi-item aggregate path (hash aggregate).
    if stmt.group_by is not None or _multi_agg_select(stmt):
        base = _plan_for(stmt.table, stmt.where, tables, indexes)
        if stmt.aggregate is not None:
            base.aggregate = stmt.aggregate
        # Keep scan estimate; expose group estimate separately.
        scan_est = base.estimated_rows
        base.estimated_groups = max(1, scan_est // 3) if scan_est > 0 else 0
        return _with_select_extras(base, stmt, needs_sort)

    # Validate / plan classic single aggregate.
    if stmt.aggregate is not None:
        agg = stmt.aggregate
        _validate_one_aggregate(agg, info)

        # Fast paths: no WHERE, use catalog / leaf ends.
        # COUNT(*) can use catalog row_count; COUNT(col) / DISTINCT must scan.
        if stmt.where is None and not agg.distinct:
            if agg.func == "COUNT" and agg.column is None:
                return _with_select_extras(
                    Plan(
                        access_method=ROW_COUNT,
                        table=info.name,
                        condition=None,
                        estimated_rows=1,
                        aggregate=agg,
                    ),
                    stmt,
                    needs_sort,
                )
            if agg.func == "MIN" and agg.column == info.pk_name:
                return _with_select_extras(
                    Plan(
                        access_method=PK_FIRST,
                        table=info.name,
                        condition=None,
                        estimated_rows=1,
                        aggregate=agg,
                    ),
                    stmt,
                    needs_sort,
                )
            if agg.func == "MAX" and agg.column == info.pk_name:
                return _with_select_extras(
                    Plan(
                        access_method=PK_LAST,
                        table=info.name,
                        condition=None,
                        estimated_rows=1,
                        aggregate=agg,
                    ),
                    stmt,
                    needs_sort,
                )

        base = _plan_for(stmt.table, stmt.where, tables, indexes)
        base.aggregate = agg
        base.estimated_rows = 1
        return _with_select_extras(base, stmt, needs_sort)

    # Plain SELECT * / columns (optional WHERE / ORDER BY / LIMIT / DISTINCT).
    base = _plan_for(stmt.table, stmt.where, tables, indexes)
    return _with_select_extras(base, stmt, needs_sort)


def _multi_agg_select(stmt: Select) -> bool:
    if stmt.select_items is None:
        return False
    aggs = [it for it in stmt.select_items if it.aggregate is not None]
    return len(aggs) > 1 or (
        len(aggs) >= 1
        and any(it.aggregate is None for it in stmt.select_items)
    )


# ---------------------------------------------------------------------------
# Join planning
# ---------------------------------------------------------------------------


def _corr_name(table: str, alias: Optional[str]) -> str:
    return alias if alias is not None else table


def _build_scope(
    stmt: Select, tables: dict
) -> list[tuple[str, str, object]]:
    """
    Return [(corr, table_name, TableInfo), ...] in join order.
    corr is the alias or the table name.
    """
    scope: list[tuple[str, str, object]] = []
    seen: set[str] = set()

    def add(table_name: str, alias: Optional[str]) -> None:
        info = tables.get(table_name)
        if info is None:
            raise UnknownTableError(f"Unknown table: {table_name!r}")
        corr = _corr_name(table_name, alias)
        if corr in seen:
            raise SQLSyntaxError(
                f"Duplicate table alias {corr!r} in FROM clause"
            )
        seen.add(corr)
        scope.append((corr, table_name, info))

    add(stmt.table, stmt.table_alias)
    for j in stmt.joins:
        add(j.table, j.alias)
    return scope


def _split_col(ref: str) -> tuple[Optional[str], str]:
    if "." in ref:
        qual, col = ref.split(".", 1)
        return qual, col
    return None, ref


def _resolve_column(
    ref: str,
    scope: list[tuple[str, str, object]],
    *,
    context: str,
) -> tuple[str, str, object]:
    """
    Resolve a column ref to (corr, bare_column, TableInfo).

    Raises Ambiguous / unknown errors.
    """
    qual, col = _split_col(ref)
    if qual is not None:
        for corr, _tname, info in scope:
            if corr == qual:
                if col not in info.col_names:
                    raise SQLSyntaxError(
                        f"Unknown column {ref!r} in {context}"
                    )
                return corr, col, info
        raise SQLSyntaxError(
            f"Unknown table/alias {qual!r} in {context}"
        )

    matches = [
        (corr, info)
        for corr, _tname, info in scope
        if col in info.col_names
    ]
    if not matches:
        raise SQLSyntaxError(f"Unknown column {col!r} in {context}")
    if len(matches) > 1:
        raise SQLSyntaxError(f"Ambiguous column {col!r}")
    corr, info = matches[0]
    return corr, col, info


def _qualify(corr: str, col: str) -> str:
    return f"{corr}.{col}"


def _rewrite_col_ref(
    ref: str,
    scope: list[tuple[str, str, object]],
    *,
    context: str,
) -> str:
    corr, col, _info = _resolve_column(ref, scope, context=context)
    return _qualify(corr, col)


def _rewrite_where_cols(
    expr: Optional[WhereExpr],
    scope: list[tuple[str, str, object]],
    *,
    context: str,
) -> Optional[WhereExpr]:
    if expr is None:
        return None
    if isinstance(expr, EqualWhere):
        return EqualWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            value=expr.value,
        )
    if isinstance(expr, CompareWhere):
        return CompareWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            op=expr.op,
            value=expr.value,
        )
    if isinstance(expr, ColCompareWhere):
        return ColCompareWhere(
            left=_rewrite_col_ref(expr.left, scope, context=context),
            op=expr.op,
            right=_rewrite_col_ref(expr.right, scope, context=context),
        )
    if isinstance(expr, RangeWhere):
        return RangeWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            low=expr.low,
            high=expr.high,
        )
    if isinstance(expr, AndWhere):
        return AndWhere(
            conditions=[
                EqualWhere(
                    column=_rewrite_col_ref(
                        c.column, scope, context=context
                    ),
                    value=c.value,
                )
                for c in expr.conditions
            ]
        )
    if isinstance(expr, LikeWhere):
        return LikeWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            pattern=expr.pattern,
        )
    if isinstance(expr, InWhere):
        return InWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            values=list(expr.values),
        )
    if isinstance(expr, CompareSubqueryWhere):
        return CompareSubqueryWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            op=expr.op,
            subquery=expr.subquery,
        )
    if isinstance(expr, InSubqueryWhere):
        return InSubqueryWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            subquery=expr.subquery,
            negated=expr.negated,
        )
    if isinstance(expr, ExistsWhere):
        return ExistsWhere(
            subquery=expr.subquery, negated=expr.negated
        )
    if isinstance(expr, BetweenWhere):
        return BetweenWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context),
            low=expr.low,
            high=expr.high,
        )
    if isinstance(expr, IsNullWhere):
        return IsNullWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context)
        )
    if isinstance(expr, IsNotNullWhere):
        return IsNotNullWhere(
            column=_rewrite_col_ref(expr.column, scope, context=context)
        )
    if isinstance(expr, NotWhere):
        return NotWhere(
            expr=_rewrite_where_cols(expr.expr, scope, context=context)
        )
    if isinstance(expr, BoolAnd):
        return BoolAnd(
            left=_rewrite_where_cols(expr.left, scope, context=context),
            right=_rewrite_where_cols(expr.right, scope, context=context),
        )
    if isinstance(expr, BoolOr):
        return BoolOr(
            left=_rewrite_where_cols(expr.left, scope, context=context),
            right=_rewrite_where_cols(expr.right, scope, context=context),
        )
    if isinstance(expr, AggCompareWhere):
        agg = expr.aggregate
        new_col = (
            _rewrite_col_ref(agg.column, scope, context=context)
            if agg.column is not None
            else None
        )
        return AggCompareWhere(
            aggregate=Aggregate(
                func=agg.func, column=new_col, distinct=agg.distinct
            ),
            op=expr.op,
            value=expr.value,
        )
    if isinstance(expr, AggCompareSubqueryWhere):
        agg = expr.aggregate
        new_col = (
            _rewrite_col_ref(agg.column, scope, context=context)
            if agg.column is not None
            else None
        )
        return AggCompareSubqueryWhere(
            aggregate=Aggregate(
                func=agg.func, column=new_col, distinct=agg.distinct
            ),
            op=expr.op,
            subquery=expr.subquery,
        )
    return expr


def _where_corr_set(
    expr: WhereExpr,
) -> Optional[set[str]]:
    """
    Correlation names referenced by expr, or None if it has no columns
    (should not happen) / ColCompare spans tables.
    """
    cols = _where_columns(expr)
    if not cols:
        return set()
    corrs: set[str] = set()
    for c in cols:
        qual, _bare = _split_col(c)
        if qual is None:
            return None
        corrs.add(qual)
    return corrs


def _flatten_and(expr: Optional[WhereExpr]) -> list[WhereExpr]:
    if expr is None:
        return []
    if isinstance(expr, AndWhere):
        return list(expr.conditions)
    if isinstance(expr, BoolAnd):
        return _flatten_and(expr.left) + _flatten_and(expr.right)
    return [expr]


def _combine_and(parts: list[WhereExpr]) -> Optional[WhereExpr]:
    if not parts:
        return None
    result = parts[0]
    for p in parts[1:]:
        result = BoolAnd(left=result, right=p)
    return result


def _unqualify_where_for_table(
    expr: WhereExpr, corr: str
) -> WhereExpr:
    """Strip corr. prefix so single-table planner/executor can use it."""

    def strip(ref: str) -> str:
        qual, col = _split_col(ref)
        if qual == corr:
            return col
        return ref

    if isinstance(expr, EqualWhere):
        return EqualWhere(column=strip(expr.column), value=expr.value)
    if isinstance(expr, CompareWhere):
        return CompareWhere(
            column=strip(expr.column), op=expr.op, value=expr.value
        )
    if isinstance(expr, RangeWhere):
        return RangeWhere(
            column=strip(expr.column), low=expr.low, high=expr.high
        )
    if isinstance(expr, AndWhere):
        return AndWhere(
            conditions=[
                EqualWhere(column=strip(c.column), value=c.value)
                for c in expr.conditions
            ]
        )
    if isinstance(expr, LikeWhere):
        return LikeWhere(column=strip(expr.column), pattern=expr.pattern)
    if isinstance(expr, InWhere):
        return InWhere(column=strip(expr.column), values=list(expr.values))
    if isinstance(expr, CompareSubqueryWhere):
        return CompareSubqueryWhere(
            column=strip(expr.column),
            op=expr.op,
            subquery=expr.subquery,
        )
    if isinstance(expr, InSubqueryWhere):
        return InSubqueryWhere(
            column=strip(expr.column),
            subquery=expr.subquery,
            negated=expr.negated,
        )
    if isinstance(expr, ExistsWhere):
        return ExistsWhere(
            subquery=expr.subquery, negated=expr.negated
        )
    if isinstance(expr, BetweenWhere):
        return BetweenWhere(
            column=strip(expr.column), low=expr.low, high=expr.high
        )
    if isinstance(expr, IsNullWhere):
        return IsNullWhere(column=strip(expr.column))
    if isinstance(expr, IsNotNullWhere):
        return IsNotNullWhere(column=strip(expr.column))
    if isinstance(expr, NotWhere):
        return NotWhere(expr=_unqualify_where_for_table(expr.expr, corr))
    if isinstance(expr, BoolAnd):
        return BoolAnd(
            left=_unqualify_where_for_table(expr.left, corr),
            right=_unqualify_where_for_table(expr.right, corr),
        )
    if isinstance(expr, BoolOr):
        return BoolOr(
            left=_unqualify_where_for_table(expr.left, corr),
            right=_unqualify_where_for_table(expr.right, corr),
        )
    return expr


def _extract_eq_join_keys(
    on: WhereExpr,
    left_corrs: set[str],
    right_corr: str,
) -> Optional[tuple[str, str]]:
    """
    If ON is a single equality between a left-side column and the right
    table column, return (left_qualified, right_qualified).
    """
    if not isinstance(on, ColCompareWhere) or on.op != "=":
        return None
    lq, _ = _split_col(on.left)
    rq, _ = _split_col(on.right)
    if lq is None or rq is None:
        return None
    if rq == right_corr and lq in left_corrs:
        return on.left, on.right
    if lq == right_corr and rq in left_corrs:
        return on.right, on.left
    return None


def _choose_join_algorithm(
    right_info,
    right_key_bare: Optional[str],
    indexes: dict,
    left_est: int,
    right_est: int,
    is_equality: bool,
) -> tuple[str, str, Optional[str], Optional[str]]:
    """
    Return (algorithm, right_access, index_name, build_side).
    """
    forced = FORCE_JOIN_ALGORITHM[0]
    usable_index = None
    right_access = FULL_TABLE_SCAN
    if is_equality and right_key_bare is not None:
        if right_key_bare == right_info.pk_name:
            usable_index = None
            right_access = PK_POINT_LOOKUP
        else:
            idx = _find_index_on_column(
                indexes, right_info.name, right_key_bare
            )
            if idx is not None:
                usable_index = idx.name
                right_access = INDEX_LOOKUP

    if forced is not None:
        alg = forced
        build_side = None
        if alg == HASH_JOIN:
            build_side = "right" if right_est <= left_est else "left"
            right_access = FULL_TABLE_SCAN
        elif alg == INDEX_NESTED_LOOP:
            # Keep PK / index probe when available; otherwise full scan
            # of the inner side per outer row (still labeled INL).
            pass
        elif alg == NESTED_LOOP:
            right_access = FULL_TABLE_SCAN
            usable_index = None
        return alg, right_access, usable_index, build_side

    if is_equality and right_access in (PK_POINT_LOOKUP, INDEX_LOOKUP):
        return INDEX_NESTED_LOOP, right_access, usable_index, None

    if is_equality:
        build_side = "right" if right_est <= left_est else "left"
        return HASH_JOIN, FULL_TABLE_SCAN, None, build_side

    return NESTED_LOOP, FULL_TABLE_SCAN, None, None


def _estimate_join_rows(
    join_type: str, left_est: int, right_est: int, is_equality: bool
) -> int:
    if left_est <= 0:
        return 0
    if join_type == "LEFT":
        if right_est <= 0:
            return left_est
        if is_equality:
            return max(left_est, left_est * right_est // max(right_est, 1))
        return max(left_est, left_est * right_est)
    if right_est <= 0:
        return 0
    if is_equality:
        return max(1, left_est * right_est // max(left_est, right_est, 1))
    return max(1, left_est * right_est)


def _plan_join_select(stmt: Select, tables: dict, indexes: dict) -> Plan:
    scope = _build_scope(stmt, tables)
    left_corr, left_table, left_info = scope[0]

    # Rewrite all column refs to qualified form and validate.
    rewritten_joins: list[JoinClause] = []
    for j in stmt.joins:
        on = _rewrite_where_cols(j.on, scope, context="JOIN ON")
        assert on is not None
        rewritten_joins.append(
            JoinClause(
                join_type=j.join_type,
                table=j.table,
                alias=j.alias,
                on=on,
            )
        )

    where = _rewrite_where_cols(stmt.where, scope, context="WHERE")

    # Validate / rewrite projection, group, order, aggregates.
    _validate_join_projection(stmt, scope)
    group_by = None
    if stmt.group_by is not None:
        group_by = [
            _rewrite_col_ref(c, scope, context="GROUP BY")
            for c in stmt.group_by
        ]
        _validate_join_group_by(stmt, scope, group_by)

    having = _rewrite_where_cols(stmt.having, scope, context="HAVING")
    if stmt.order_by is not None and stmt.order_by.aggregate is None:
        # May be alias or column — resolve columns when possible.
        try:
            ob_col = _rewrite_col_ref(
                stmt.order_by.column, scope, context="ORDER BY"
            )
            order_by = OrderBy(
                column=ob_col,
                direction=stmt.order_by.direction,
                aggregate=stmt.order_by.aggregate,
            )
        except SQLSyntaxError:
            # Alias / aggregate label — leave as-is; checked later.
            order_by = stmt.order_by
    else:
        order_by = stmt.order_by

    # Push single-table conjuncts from WHERE.
    pushed: dict[str, list[WhereExpr]] = {c: [] for c, _, _ in scope}
    residual: list[WhereExpr] = []
    right_corrs = {_corr_name(j.table, j.alias) for j in rewritten_joins}
    left_join_rights = {
        _corr_name(j.table, j.alias)
        for j in rewritten_joins
        if j.join_type == "LEFT"
    }

    for part in _flatten_and(where):
        corrs = _where_corr_set(part)
        if corrs is not None and len(corrs) == 1:
            (only,) = tuple(corrs)
            # Do not push WHERE on the nullable side of a LEFT JOIN
            # (would turn it into INNER).
            if only in left_join_rights:
                residual.append(part)
            else:
                pushed[only].append(part)
        else:
            residual.append(part)

    pushed_filters: dict[str, WhereExpr] = {}
    for corr, parts in pushed.items():
        combined = _combine_and(parts)
        if combined is not None:
            pushed_filters[corr] = combined

    left_push = pushed_filters.get(left_corr)
    left_where = (
        _unqualify_where_for_table(left_push, left_corr)
        if left_push is not None
        else None
    )
    left_plan = _plan_for(left_table, left_where, tables, indexes)

    join_plans: list[JoinPlan] = []
    running_est = left_plan.estimated_rows
    known_corrs = {left_corr}

    for jclause in rewritten_joins:
        r_corr = _corr_name(jclause.table, jclause.alias)
        r_info = tables[jclause.table]
        keys = _extract_eq_join_keys(
            jclause.on, known_corrs, r_corr
        )
        is_eq = keys is not None
        left_key = keys[0] if keys else None
        right_key = keys[1] if keys else None
        right_bare = _split_col(right_key)[1] if right_key else None

        r_push = pushed_filters.get(r_corr)
        # Estimate right side with pushdown (INNER only reaches here with push).
        if r_push is not None:
            r_scan = _plan_for(
                jclause.table,
                _unqualify_where_for_table(r_push, r_corr),
                tables,
                indexes,
            )
            right_est = r_scan.estimated_rows
        else:
            right_est = r_info.row_count

        alg, r_access, idx_name, build_side = _choose_join_algorithm(
            r_info,
            right_bare,
            indexes,
            running_est,
            right_est,
            is_eq,
        )
        # LEFT JOIN must preserve the left side — always build the right.
        if alg == HASH_JOIN and jclause.join_type == "LEFT":
            build_side = "right"
        out_est = _estimate_join_rows(
            jclause.join_type, running_est, right_est, is_eq
        )
        join_plans.append(
            JoinPlan(
                join_type=jclause.join_type,
                algorithm=alg,
                right_table=jclause.table,
                right_alias=r_corr,
                on=jclause.on,
                right_access=r_access,
                right_index=idx_name,
                left_key=left_key,
                right_key=right_key,
                build_side=build_side,
                estimated_rows=out_est,
                pushed_where=r_push,
            )
        )
        running_est = out_est
        known_corrs.add(r_corr)

    residual_where = _combine_and(residual)

    # Rewrite select_list / select_items / aggregate to qualified names.
    new_select_list = None
    if stmt.select_list is not None:
        new_select_list = [
            (
                _rewrite_col_ref(col, scope, context="SELECT"),
                alias,
            )
            for col, alias in stmt.select_list
        ]
    new_select_items = None
    if stmt.select_items is not None:
        new_select_items = []
        for item in stmt.select_items:
            if item.aggregate is not None:
                agg = item.aggregate
                ncol = (
                    _rewrite_col_ref(agg.column, scope, context="SELECT")
                    if agg.column is not None
                    else None
                )
                new_select_items.append(
                    SelectItem(
                        aggregate=Aggregate(
                            func=agg.func,
                            column=ncol,
                            distinct=agg.distinct,
                        ),
                        alias=item.alias,
                    )
                )
            else:
                assert item.column is not None
                new_select_items.append(
                    SelectItem(
                        column=_rewrite_col_ref(
                            item.column, scope, context="SELECT"
                        ),
                        alias=item.alias,
                    )
                )
    new_aggregate = None
    if stmt.aggregate is not None:
        agg = stmt.aggregate
        ncol = (
            _rewrite_col_ref(agg.column, scope, context="SELECT")
            if agg.column is not None
            else None
        )
        new_aggregate = Aggregate(
            func=agg.func, column=ncol, distinct=agg.distinct
        )

    # Mutate a shallow copy of stmt fields onto the plan via a temp Select
    # for _with_select_extras / needs_sort.
    plan_stmt = Select(
        table=stmt.table,
        where=residual_where,
        select_list=new_select_list,
        aggregate=new_aggregate,
        select_items=new_select_items,
        distinct=stmt.distinct,
        group_by=group_by,
        having=having,
        order_by=order_by,
        limit=stmt.limit,
        table_alias=stmt.table_alias,
        joins=rewritten_joins,
    )

    output_names = _join_output_names(plan_stmt, scope)
    needs_sort = _join_order_needs_sort(plan_stmt, scope, output_names)

    plan = Plan(
        access_method=left_plan.access_method,
        table=left_table,
        condition=left_plan.condition,
        estimated_rows=running_est,
        index_name=left_plan.index_name,
        filters=list(left_plan.filters),
        where_filter=residual_where,
        table_alias=left_corr,
        joins=join_plans,
        pushed_filters=pushed_filters,
        join_order=[c for c, _, _ in scope],
        aggregate=new_aggregate,
        base_estimated_rows=left_plan.estimated_rows,
    )
    # Attach left pushdown for executor (qualified form in pushed_filters).
    if left_push is not None and left_corr not in plan.pushed_filters:
        plan.pushed_filters[left_corr] = left_push

    plan = _with_select_extras(plan, plan_stmt, needs_sort)

    if group_by is not None or _multi_agg_select(plan_stmt):
        scan_est = plan.estimated_rows
        plan.estimated_groups = (
            max(1, scan_est // 3) if scan_est > 0 else 0
        )
    elif new_aggregate is not None:
        plan.estimated_rows = 1

    if (
        stmt.limit is not None
        and plan.aggregate is None
        and plan.group_by is None
        and not _multi_agg_select(plan_stmt)
    ):
        plan.estimated_rows = min(plan.estimated_rows, stmt.limit)

    return plan


def _validate_join_projection(
    stmt: Select, scope: list[tuple[str, str, object]]
) -> None:
    if stmt.select_list is not None:
        for col, _alias in stmt.select_list:
            _resolve_column(col, scope, context="SELECT")
    if stmt.select_items is not None:
        for item in stmt.select_items:
            if item.column is not None:
                _resolve_column(item.column, scope, context="SELECT")
            if item.aggregate is not None and item.aggregate.column is not None:
                _resolve_column(
                    item.aggregate.column, scope, context="SELECT"
                )
                _validate_join_aggregate(item.aggregate, scope)
    if stmt.aggregate is not None:
        _validate_join_aggregate(stmt.aggregate, scope)


def _validate_join_aggregate(
    agg: Aggregate, scope: list[tuple[str, str, object]]
) -> None:
    if agg.column is None:
        return
    _corr, col, info = _resolve_column(agg.column, scope, context="SELECT")
    if agg.func in ("SUM", "AVG"):
        col_type = dict(info.columns)[col]
        if col_type not in ("INT", "REAL"):
            raise SQLSyntaxError(
                f"{agg.func} requires INT or REAL column, "
                f"got {col_type} for {agg.column!r}"
            )


def _validate_join_group_by(
    stmt: Select,
    scope: list[tuple[str, str, object]],
    group_by: list[str],
) -> None:
    group_set = set(group_by)
    plain_cols: list[str] = []
    if stmt.select_items is not None:
        for item in stmt.select_items:
            if item.aggregate is None and item.column is not None:
                plain_cols.append(
                    _rewrite_col_ref(item.column, scope, context="SELECT")
                )
    elif stmt.select_list is not None:
        plain_cols = [
            _rewrite_col_ref(col, scope, context="SELECT")
            for col, _a in stmt.select_list
        ]
    elif stmt.select_list is None and stmt.aggregate is None:
        # SELECT * GROUP BY — every column must be grouped (rare).
        for corr, _t, info in scope:
            for col in info.col_names:
                plain_cols.append(_qualify(corr, col))

    for col in plain_cols:
        if col not in group_set:
            raise SQLSyntaxError(
                f"Column {col!r} must appear in GROUP BY"
            )


def _bare_output_name(col: str) -> str:
    if "." in col:
        return col.split(".", 1)[1]
    return col


def _join_output_names(
    stmt: Select, scope: list[tuple[str, str, object]]
) -> list[str]:
    if stmt.select_items is not None:
        names: list[str] = []
        for item in stmt.select_items:
            if item.alias is not None:
                names.append(item.alias)
            elif item.aggregate is not None:
                names.append(aggregate_label(item.aggregate))
            else:
                assert item.column is not None
                names.append(_bare_output_name(item.column))
        return names
    if stmt.aggregate is not None:
        return [aggregate_label(stmt.aggregate)]
    if stmt.select_list is not None:
        return [
            alias if alias is not None else _bare_output_name(col)
            for col, alias in stmt.select_list
        ]
    # SELECT *
    names = []
    bare_counts: dict[str, int] = {}
    for _corr, _t, info in scope:
        for col in info.col_names:
            bare_counts[col] = bare_counts.get(col, 0) + 1
    for corr, _t, info in scope:
        for col in info.col_names:
            if bare_counts[col] > 1:
                names.append(_qualify(corr, col))
            else:
                names.append(col)
    return names


def _join_order_needs_sort(
    stmt: Select,
    scope: list[tuple[str, str, object]],
    output_names: list[str],
) -> bool:
    if stmt.order_by is None:
        return False
    if stmt.order_by.aggregate is not None:
        return True
    name = stmt.order_by.column
    if name in output_names:
        return True
    # Qualified base column — joins are not PK-ordered overall.
    try:
        _resolve_column(name, scope, context="ORDER BY")
        return True
    except SQLSyntaxError:
        if name not in output_names:
            raise
        return True


def _validate_one_aggregate(agg: Aggregate, info) -> None:
    if agg.func in ("MIN", "MAX", "SUM", "AVG"):
        assert agg.column is not None
        if agg.column not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {agg.column!r} in table {info.name!r}"
            )
        if agg.func in ("SUM", "AVG"):
            col_type = dict(info.columns)[agg.column]
            if col_type not in ("INT", "REAL"):
                raise SQLSyntaxError(
                    f"{agg.func} requires INT or REAL column, "
                    f"got {col_type} for {agg.column!r}"
                )
    if agg.func == "COUNT" and agg.column is not None:
        if agg.column not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {agg.column!r} in table {info.name!r}"
            )


def _validate_select_projection(stmt: Select, info) -> None:
    if stmt.select_list is not None:
        for col, _alias in stmt.select_list:
            if col not in info.col_names:
                raise SQLSyntaxError(
                    f"Unknown column {col!r} in table {info.name!r}"
                )
    if stmt.select_items is not None:
        for item in stmt.select_items:
            if item.column is not None and item.column not in info.col_names:
                raise SQLSyntaxError(
                    f"Unknown column {item.column!r} in table {info.name!r}"
                )
            if item.aggregate is not None:
                _validate_one_aggregate(item.aggregate, info)
    if stmt.aggregate is not None and stmt.select_items is None:
        _validate_one_aggregate(stmt.aggregate, info)


def _validate_group_by(stmt: Select, info) -> None:
    if stmt.group_by is None:
        return
    for col in stmt.group_by:
        if col not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col!r} in GROUP BY "
                f"for table {info.name!r}"
            )
    group_set = set(stmt.group_by)
    plain_cols: list[str] = []
    if stmt.select_items is not None:
        for item in stmt.select_items:
            if item.aggregate is None and item.column is not None:
                plain_cols.append(item.column)
    elif stmt.select_list is not None:
        plain_cols = [col for col, _a in stmt.select_list]
    elif stmt.select_list is None and stmt.aggregate is None:
        # SELECT * with GROUP BY — every column must be grouped.
        plain_cols = list(info.col_names)

    for col in plain_cols:
        if col not in group_set:
            raise SQLSyntaxError(
                f"Column {col!r} must appear in GROUP BY"
            )


def _select_output_names(stmt: Select, info) -> list[str]:
    if stmt.select_items is not None:
        names: list[str] = []
        for item in stmt.select_items:
            if item.alias is not None:
                names.append(item.alias)
            elif item.aggregate is not None:
                names.append(aggregate_label(item.aggregate))
            elif item.subquery is not None:
                names.append("(subquery)")
            else:
                assert item.column is not None
                names.append(item.column)
        return names
    if stmt.aggregate is not None:
        return [aggregate_label(stmt.aggregate)]
    if stmt.select_list is not None:
        return [
            alias if alias is not None else col
            for col, alias in stmt.select_list
        ]
    return list(info.col_names)


def _order_needs_sort(
    stmt: Select, info, output_names: list[str]
) -> bool:
    if stmt.order_by is None:
        return False

    ob = stmt.order_by
    # Aggregate expression in ORDER BY always needs a sort of groups.
    if ob.aggregate is not None:
        return True

    name = ob.column
    # Alias that refers to PK column in the projection → no sort.
    if name in output_names:
        # Resolve alias back to source column when possible.
        src = _resolve_order_source_column(stmt, info, name)
        if src == info.pk_name:
            return False
        if src is not None:
            return src != info.pk_name
        # Alias of an aggregate → sort.
        return True

    if name in info.col_names:
        return name != info.pk_name

    # Allow ORDER BY alias / aggregate label already covered; else error.
    if name not in output_names:
        raise SQLSyntaxError(
            f"Unknown column {name!r} in ORDER BY "
            f"for table {info.name!r}"
        )
    return True


def _resolve_order_source_column(
    stmt: Select, info, name: str
) -> Optional[str]:
    """Map an ORDER BY name/alias to a base table column when possible."""
    if stmt.select_items is not None:
        for item in stmt.select_items:
            label = (
                item.alias
                if item.alias is not None
                else (
                    aggregate_label(item.aggregate)
                    if item.aggregate is not None
                    else item.column
                )
            )
            if label == name:
                if item.aggregate is not None:
                    return None
                return item.column
    if stmt.select_list is not None:
        for col, alias in stmt.select_list:
            if (alias if alias is not None else col) == name:
                return col
    if name in info.col_names:
        return name
    return None


def _with_select_extras(
    plan: Plan, stmt: Select, needs_sort: bool
) -> Plan:
    """Attach ORDER BY / LIMIT / DISTINCT / GROUP / HAVING onto a Plan."""
    plan.order_by = stmt.order_by
    plan.needs_sort = needs_sort if stmt.order_by is not None else False
    plan.limit = stmt.limit
    plan.distinct = stmt.distinct
    plan.group_by = stmt.group_by
    plan.having = stmt.having
    plan.select_items = stmt.select_items
    plan.select_list = stmt.select_list
    grouped = stmt.group_by is not None or _multi_agg_select(stmt)
    if (
        stmt.limit is not None
        and plan.aggregate is None
        and not grouped
    ):
        plan.estimated_rows = min(plan.estimated_rows, stmt.limit)
    return plan


def _plan_for(
    table_name: str,
    where: Optional[WhereClause],
    tables: dict,
    indexes: dict,
) -> Plan:
    info = tables.get(table_name)
    if info is None:
        raise UnknownTableError(f"Unknown table: {table_name!r}")

    # No WHERE → must read every row.
    if where is None:
        return Plan(
            access_method=FULL_TABLE_SCAN,
            table=table_name,
            condition=None,
            estimated_rows=info.row_count,
            where_filter=None,
        )

    _validate_where_columns(info, where)

    if isinstance(where, EqualWhere):
        return _plan_equalities(info, [where], indexes, where)

    if isinstance(where, AndWhere):
        return _plan_equalities(info, where.conditions, indexes, where)

    if isinstance(where, RangeWhere):
        return _finish_range(info, where, where)

    # General expression: look at top-level AND conjuncts only.
    conjuncts = _top_level_conjuncts(where)
    if conjuncts is None:
        # OR / NOT at the top → cannot push an access predicate safely.
        return Plan(
            access_method=FULL_TABLE_SCAN,
            table=info.name,
            condition=None,
            estimated_rows=info.row_count,
            where_filter=where,
        )

    # 1) PK equality among top-level AND parts.
    for part in conjuncts:
        eq = _equal_on(part, info.pk_name)
        if eq is not None and eq.value is not None:
            if isinstance(eq.value, CorrParam):
                pass  # bound at execution; treat as point lookup
            elif not isinstance(eq.value, int) or isinstance(
                eq.value, bool
            ):
                raise SQLSyntaxError(
                    f"Primary key {info.pk_name!r} comparisons need an INT"
                )
            residual = [
                c
                for c in conjuncts
                if not (
                    isinstance(c, EqualWhere)
                    and c.column == eq.column
                    and c.value == eq.value
                )
                and not (
                    isinstance(c, CompareWhere)
                    and c.op == "="
                    and c.column == eq.column
                    and c.value == eq.value
                )
            ]
            # Legacy residual filters when every leftover is equality.
            filters = _residual_equals(residual)
            return Plan(
                access_method=PK_POINT_LOOKUP,
                table=info.name,
                condition=eq,
                estimated_rows=1,
                filters=filters if filters is not None else [],
                where_filter=where,
            )

    # 2) PK range from comparisons / BETWEEN on the PK.
    pk_range = _extract_pk_range(info.pk_name, conjuncts)
    if pk_range is not None:
        return _finish_range(info, pk_range, where)

    # 3) Secondary index equality among top-level AND parts.
    # NULL equality is unknown — never use INDEX_LOOKUP for it.
    for part in conjuncts:
        for col in info.col_names:
            if col == info.pk_name:
                continue
            eq = _equal_on(part, col)
            if eq is None or eq.value is None:
                continue
            idx = _find_index_on_column(indexes, info.name, col)
            if idx is None:
                continue
            return Plan(
                access_method=INDEX_LOOKUP,
                table=info.name,
                condition=eq,
                estimated_rows=_estimate_index_rows(info),
                index_name=idx.name,
                filters=[],
                where_filter=where,
            )

    # 4) Full scan; keep a simple equality as condition when possible.
    condition: Optional[EqualWhere] = None
    filters: list[EqualWhere] = []
    if isinstance(where, EqualWhere):
        condition = where
    elif isinstance(where, AndWhere):
        condition = where.conditions[0]
        filters = list(where.conditions[1:])
    else:
        for part in conjuncts:
            eq = _as_equal(part)
            if eq is not None:
                condition = eq
                break

    return Plan(
        access_method=FULL_TABLE_SCAN,
        table=info.name,
        condition=condition,
        estimated_rows=info.row_count,
        filters=filters,
        where_filter=where,
    )


def _finish_range(
    info, where_range: RangeWhere, full_where: WhereExpr
) -> Plan:
    if where_range.column != info.pk_name:
        # Non-PK range cannot use the leaf order — full scan + filter.
        return Plan(
            access_method=FULL_TABLE_SCAN,
            table=info.name,
            condition=None,
            estimated_rows=info.row_count,
            where_filter=full_where,
        )

    # Open-ended PK ranges fill the missing side with sentinel
    # _PK_MIN / _PK_MAX so the executor can scan.  Those sentinels are
    # not real keys — never compute width from them (that yields a
    # near-2^63 nonsense estimate).  Without histograms, guess half
    # the table for a one-sided predicate.
    open_ended = (
        where_range.low == _PK_MIN or where_range.high == _PK_MAX
    )
    if open_ended:
        estimate = info.row_count // 2
    else:
        estimate = where_range.high - where_range.low + 1

    # Always stay within [0, row_count] (empty table, inverted window,
    # or key window wider than the table).
    estimate = max(0, min(estimate, info.row_count))

    return Plan(
        access_method=PK_RANGE_SCAN,
        table=info.name,
        condition=where_range,
        estimated_rows=estimate,
        where_filter=full_where,
    )


def _validate_where_columns(info, expr: WhereExpr) -> None:
    for col in _where_columns(expr):
        if col not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col!r} in table {info.name!r}"
            )


def _where_columns(expr: WhereExpr) -> list[str]:
    if isinstance(
        expr,
        (
            EqualWhere,
            CompareWhere,
            LikeWhere,
            IsNullWhere,
            IsNotNullWhere,
        ),
    ):
        return [expr.column]
    if isinstance(expr, ColCompareWhere):
        return [expr.left, expr.right]
    if isinstance(
        expr,
        (InWhere, BetweenWhere, RangeWhere, CompareSubqueryWhere, InSubqueryWhere),
    ):
        return [expr.column]
    if isinstance(expr, ExistsWhere):
        return []
    if isinstance(expr, AndWhere):
        cols: list[str] = []
        for c in expr.conditions:
            cols.extend(_where_columns(c))
        return cols
    if isinstance(expr, NotWhere):
        return _where_columns(expr.expr)
    if isinstance(expr, (BoolAnd, BoolOr)):
        return _where_columns(expr.left) + _where_columns(expr.right)
    if isinstance(expr, AggCompareWhere):
        if expr.aggregate.column is not None:
            return [expr.aggregate.column]
        return []
    if isinstance(expr, AggCompareSubqueryWhere):
        if expr.aggregate.column is not None:
            return [expr.aggregate.column]
        return []
    return []


def _top_level_conjuncts(expr: WhereExpr) -> Optional[list[WhereExpr]]:
    """
    Return AND-flattened predicates when `expr` is a pure AND tree.

    Returns None if OR / NOT appears at this top level (those force a
    full scan for access-path selection; the filter still runs later).
    """
    if isinstance(expr, NotWhere) or isinstance(expr, BoolOr):
        return None
    if isinstance(expr, AndWhere):
        return list(expr.conditions)
    if isinstance(expr, BoolAnd):
        left = _top_level_conjuncts(expr.left)
        right = _top_level_conjuncts(expr.right)
        if left is None or right is None:
            return None
        return left + right
    # Leaf predicate.
    return [expr]


def _as_equal(expr: WhereExpr) -> Optional[EqualWhere]:
    if isinstance(expr, EqualWhere):
        return expr
    if isinstance(expr, CompareWhere) and expr.op == "=":
        return EqualWhere(column=expr.column, value=expr.value)
    return None


def _equal_on(expr: WhereExpr, column: str) -> Optional[EqualWhere]:
    eq = _as_equal(expr)
    if eq is not None and eq.column == column:
        return eq
    return None


def _residual_equals(
    parts: list[WhereExpr],
) -> Optional[list[EqualWhere]]:
    out: list[EqualWhere] = []
    for p in parts:
        eq = _as_equal(p)
        if eq is None:
            return None
        out.append(eq)
    return out


def _extract_pk_range(
    pk_name: str, conjuncts: list[WhereExpr]
) -> Optional[RangeWhere]:
    """
    Build an inclusive INT RangeWhere from PK comparisons / BETWEEN
    among top-level AND conjuncts.  Needs at least one bound.
    """
    low = _PK_MIN
    high = _PK_MAX
    saw = False

    for part in conjuncts:
        if isinstance(part, BetweenWhere) and part.column == pk_name:
            if not isinstance(part.low, int) or not isinstance(
                part.high, int
            ):
                raise SQLSyntaxError(
                    f"Primary key {pk_name!r} BETWEEN bounds need INT"
                )
            low = max(low, part.low)
            high = min(high, part.high)
            saw = True
            continue

        if isinstance(part, RangeWhere) and part.column == pk_name:
            low = max(low, part.low)
            high = min(high, part.high)
            saw = True
            continue

        if isinstance(part, CompareWhere) and part.column == pk_name:
            # != / <> and correlated placeholders are not constant range bounds.
            if part.op in ("!=", "<>") or isinstance(part.value, CorrParam):
                continue
            if not isinstance(part.value, int) or isinstance(
                part.value, bool
            ):
                raise SQLSyntaxError(
                    f"Primary key {pk_name!r} comparisons need an INT"
                )
            v = part.value
            if part.op == ">=":
                low = max(low, v)
            elif part.op == ">":
                low = max(low, v + 1)
            elif part.op == "<=":
                high = min(high, v)
            elif part.op == "<":
                high = min(high, v - 1)
            else:
                continue
            saw = True
            continue

    if not saw:
        return None
    return RangeWhere(column=pk_name, low=low, high=high)


def _find_index_on_column(
    indexes: dict, table: str, column: str
):
    """Return the first IndexInfo for (table, column), or None."""
    for idx in indexes.values():
        if idx.table == table and idx.column == column:
            return idx
    return None


def _estimate_index_rows(info) -> int:
    """
    Simple INDEX_LOOKUP row estimate.

    Computed as max(1, row_count // 10) when the table is non-empty
    (a fixed fraction of the table).  A richer estimate would be
    row_count / distinct_hash_buckets_seen; we do not store that
    statistic yet, so the fraction stands in for it.  Empty tables
    estimate 0.
    """
    if info.row_count <= 0:
        return 0
    return max(1, info.row_count // 10)


def _plan_equalities(
    info,
    conditions: list[EqualWhere],
    indexes: dict,
    full_where: WhereExpr,
) -> Plan:
    """
    Plan one or more AND-ed equality predicates.

    Priority: PK equality > secondary index > full scan.
    The chosen predicate becomes `condition`; the rest become `filters`.
    """
    for cond in conditions:
        if cond.column not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {cond.column!r} in table {info.name!r}"
            )

    # 1) Primary-key equality wins over any index (NULL → unknown, skip).
    for i, cond in enumerate(conditions):
        if cond.column == info.pk_name and cond.value is not None:
            if isinstance(cond.value, CorrParam):
                pass
            elif not isinstance(cond.value, int) or isinstance(
                cond.value, bool
            ):
                raise SQLSyntaxError(
                    f"Primary key {info.pk_name!r} comparisons need an INT"
                )
            residual = conditions[:i] + conditions[i + 1 :]
            return Plan(
                access_method=PK_POINT_LOOKUP,
                table=info.name,
                condition=cond,
                estimated_rows=1,
                filters=list(residual),
                where_filter=full_where,
            )

    # 2) Secondary index on any equality column (skip NULL).
    for i, cond in enumerate(conditions):
        if cond.value is None:
            continue
        idx = _find_index_on_column(indexes, info.name, cond.column)
        if idx is not None:
            residual = conditions[:i] + conditions[i + 1 :]
            return Plan(
                access_method=INDEX_LOOKUP,
                table=info.name,
                condition=cond,
                estimated_rows=_estimate_index_rows(info),
                index_name=idx.name,
                filters=list(residual),
                where_filter=full_where,
            )

    # 3) No useful index — full scan; first predicate is the scan filter.
    return Plan(
        access_method=FULL_TABLE_SCAN,
        table=info.name,
        condition=conditions[0],
        estimated_rows=info.row_count,
        filters=list(conditions[1:]),
        where_filter=full_where,
    )


def _format_one_equal(cond: EqualWhere) -> str:
    if cond.value is None:
        return f"{cond.column} = NULL"
    if isinstance(cond.value, str):
        return f"{cond.column} = '{cond.value}'"
    if cond.value is True:
        return f"{cond.column} = TRUE"
    if cond.value is False:
        return f"{cond.column} = FALSE"
    return f"{cond.column} = {cond.value}"


def format_condition(
    condition: Optional[Union[EqualWhere, RangeWhere]],
    filters: Optional[list[EqualWhere]] = None,
    where_filter: Optional[WhereExpr] = None,
) -> str:
    """Turn a WHERE object (+ residual filters) into EXPLAIN Condition text."""
    # Prefer the full original expression when present — matches what
    # the executor re-checks, and covers OR / LIKE / IN / BETWEEN.
    if where_filter is not None:
        # For legacy EqualWhere / RangeWhere / AndWhere, keep the classic
        # wording (tests assert exact Condition lines).
        if isinstance(where_filter, (EqualWhere, RangeWhere, AndWhere)):
            pass  # fall through to classic formatting below
        else:
            return format_where_expr(where_filter)

    if condition is None:
        base = "(none)"
    elif isinstance(condition, EqualWhere):
        base = _format_one_equal(condition)
    elif isinstance(condition, RangeWhere):
        base = (
            f"{condition.column} >= {condition.low} "
            f"AND {condition.column} <= {condition.high}"
        )
    else:
        base = str(condition)

    if filters:
        extras = " AND ".join(_format_one_equal(f) for f in filters)
        if base == "(none)":
            return extras
        return f"{base} AND {extras}"

    if where_filter is not None and isinstance(where_filter, AndWhere):
        return format_where_expr(where_filter)
    if where_filter is not None and isinstance(
        where_filter, (EqualWhere, RangeWhere)
    ):
        return format_where_expr(where_filter)

    return base


def _format_aggregate(aggregate: Aggregate) -> str:
    return aggregate_label(aggregate)


def format_plan_lines(plan: Plan) -> list[str]:
    """
    Readable lines for EXPLAIN / the CLI.

    Always includes Plan / Condition / Estimated rows.  Optionally adds
    Group, Having, Distinct, Aggregate, Order (no sort | SORT), Limit,
    and Estimated groups.  INDEX_LOOKUP includes the index name.
    Join plans list join order, per-table access, and each algorithm.
    """
    if plan.joins:
        return _format_join_plan_lines(plan)

    if (
        plan.access_method == INDEX_LOOKUP
        and plan.index_name is not None
    ):
        plan_line = (
            f"Plan: INDEX_LOOKUP on {plan.table} "
            f"using {plan.index_name}"
        )
    else:
        plan_line = f"Plan: {plan.access_method} on {plan.table}"

    lines = [
        plan_line,
        f"Condition: {format_condition(plan.condition, plan.filters, plan.where_filter)}",
    ]

    if plan.group_by is not None:
        keys = ", ".join(plan.group_by)
        lines.append(f"Group: hash aggregate by {keys}")
    elif plan.select_items is not None and any(
        it.aggregate is not None for it in plan.select_items
    ):
        # Multi-aggregate / mixed items without explicit keys still hash.
        if plan.aggregate is None or len(
            [it for it in plan.select_items if it.aggregate is not None]
        ) > 1:
            lines.append("Group: hash aggregate")

    if plan.having is not None:
        lines.append(f"Having: {format_where_expr(plan.having)}")

    if plan.distinct:
        lines.append("Distinct: yes")

    if plan.aggregate is not None and plan.group_by is None:
        label = _format_aggregate(plan.aggregate)
        if plan.access_method == ROW_COUNT:
            lines.append(f"Aggregate: {label} (row count)")
        elif plan.access_method == PK_FIRST:
            lines.append(f"Aggregate: {label} (first leaf)")
        elif plan.access_method == PK_LAST:
            lines.append(f"Aggregate: {label} (last leaf)")
        else:
            lines.append(f"Aggregate: {label} (scan)")
    elif plan.select_items is not None:
        aggs = [
            it.aggregate
            for it in plan.select_items
            if it.aggregate is not None
        ]
        if aggs and plan.group_by is None and len(aggs) == 1:
            label = _format_aggregate(aggs[0])
            lines.append(f"Aggregate: {label} (scan)")

    if plan.order_by is not None:
        sort_note = "SORT" if plan.needs_sort else "no sort"
        lines.append(
            f"Order: {plan.order_by.column} "
            f"{plan.order_by.direction} ({sort_note})"
        )

    if plan.limit is not None:
        lines.append(f"Limit: {plan.limit}")

    lines.extend(_format_subquery_lines(plan))

    # Rough estimate — see Plan docstring for how each access method
    # is scored (fixed fractions / window width; ignores residual
    # selectivity).
    lines.append(f"Estimated rows: ~{plan.estimated_rows}")
    if plan.estimated_groups is not None:
        lines.append(f"Estimated groups: ~{plan.estimated_groups}")
    return lines


def _format_subquery_lines(plan: Plan) -> list[str]:
    """EXPLAIN lines for each subquery on this plan."""
    lines: list[str] = []
    for sq in plan.subqueries:
        inner_access = sq.plan.access_method
        if (
            inner_access == INDEX_LOOKUP
            and sq.plan.index_name is not None
        ):
            access_detail = (
                f"{inner_access} on {sq.plan.table} "
                f"using {sq.plan.index_name}"
            )
        else:
            access_detail = f"{inner_access} on {sq.plan.table}"
        mode = (
            "correlated, per outer row"
            if sq.correlated
            else "uncorrelated, cached"
        )
        lines.append(
            f"Subquery {sq.index}: {mode} "
            f"[{sq.kind}] {access_detail}"
        )
        # Nested subqueries inside this one.
        for nested in _format_subquery_lines(sq.plan):
            lines.append(f"  {nested}")
    return lines


def _format_join_plan_lines(plan: Plan) -> list[str]:
    """EXPLAIN lines for a multi-table join plan."""
    primary_alg = plan.joins[0].algorithm if plan.joins else NESTED_LOOP
    lines = [f"Plan: {primary_alg}"]

    def _label(corr: str, table: str) -> str:
        if corr == table:
            return table
        return f"{table} {corr}"

    left_corr = plan.table_alias or plan.table
    order_parts = [_label(left_corr, plan.table)]
    for jp in plan.joins:
        order_parts.append(_label(jp.right_alias, jp.right_table))
    lines.append(f"Join order: {' -> '.join(order_parts)}")

    left_access = plan.access_method
    if (
        left_access == INDEX_LOOKUP
        and plan.index_name is not None
    ):
        left_detail = f"{left_access} using {plan.index_name}"
    else:
        left_detail = left_access
    left_push = plan.pushed_filters.get(left_corr)
    left_cond = (
        format_where_expr(
            _unqualify_where_for_table(left_push, left_corr)
        )
        if left_push is not None
        else "(none)"
    )
    left_est = (
        plan.base_estimated_rows
        if plan.base_estimated_rows is not None
        else plan.estimated_rows
    )
    lines.append(
        f"  {_label(left_corr, plan.table)}: {left_detail} "
        f"Condition: {left_cond} "
        f"Estimated rows: ~{left_est}"
    )

    for jp in plan.joins:
        on_text = format_where_expr(jp.on)
        access = jp.right_access
        if access == INDEX_LOOKUP and jp.right_index is not None:
            access_detail = f"{access} using {jp.right_index}"
        else:
            access_detail = access
        push_txt = ""
        if jp.pushed_where is not None:
            push_txt = (
                f" Pushdown: "
                f"{format_where_expr(jp.pushed_where)}"
            )
        build_txt = ""
        if jp.algorithm == HASH_JOIN and jp.build_side is not None:
            build_txt = f" Build: {jp.build_side}"
        lines.append(
            f"  JOIN {_label(jp.right_alias, jp.right_table)}: "
            f"{jp.algorithm} ({jp.join_type}) "
            f"ON {on_text} [{access_detail}]{build_txt}{push_txt} "
            f"Estimated rows: ~{jp.estimated_rows}"
        )

    if plan.where_filter is not None:
        lines.append(
            f"Condition: {format_where_expr(plan.where_filter)}"
        )
    else:
        lines.append("Condition: (none)")

    if plan.group_by is not None:
        keys = ", ".join(plan.group_by)
        lines.append(f"Group: hash aggregate by {keys}")
    elif plan.select_items is not None and any(
        it.aggregate is not None for it in plan.select_items
    ):
        if plan.aggregate is None or len(
            [it for it in plan.select_items if it.aggregate is not None]
        ) > 1:
            lines.append("Group: hash aggregate")

    if plan.having is not None:
        lines.append(f"Having: {format_where_expr(plan.having)}")

    if plan.distinct:
        lines.append("Distinct: yes")

    if plan.aggregate is not None and plan.group_by is None:
        lines.append(
            f"Aggregate: {_format_aggregate(plan.aggregate)} (scan)"
        )

    if plan.order_by is not None:
        sort_note = "SORT" if plan.needs_sort else "no sort"
        lines.append(
            f"Order: {plan.order_by.column} "
            f"{plan.order_by.direction} ({sort_note})"
        )

    if plan.limit is not None:
        lines.append(f"Limit: {plan.limit}")

    lines.extend(_format_subquery_lines(plan))

    lines.append(f"Estimated rows: ~{plan.estimated_rows}")
    if plan.estimated_groups is not None:
        lines.append(f"Estimated groups: ~{plan.estimated_groups}")
    return lines


