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
    AggCompareWhere,
    AndWhere,
    BetweenWhere,
    BoolAnd,
    BoolOr,
    CompareWhere,
    Delete,
    EqualWhere,
    InWhere,
    IsNotNullWhere,
    IsNullWhere,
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

# Statements the planner knows how to plan.
Plannable = Union[Select, Update, Delete]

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


def plan_statement(
    stmt: Plannable,
    tables: dict,
    indexes: Optional[dict] = None,
) -> Plan:
    """
    Build a Plan for SELECT, UPDATE, or DELETE.

    `tables` maps table name -> TableInfo (from executor.py).
    `indexes` maps index name -> IndexInfo (optional; empty = no indexes).

    Raises UnknownTableError / SQLSyntaxError for bad table or WHERE shapes
    (same checks the executor used to do inline).
    """
    if indexes is None:
        indexes = {}

    if isinstance(stmt, Select):
        return _plan_select(stmt, tables, indexes)

    if isinstance(stmt, (Update, Delete)):
        return _plan_for(stmt.table, stmt.where, tables, indexes)

    raise SQLSyntaxError(
        f"Cannot plan statement type: {type(stmt).__name__}"
    )


def _plan_select(stmt: Select, tables: dict, indexes: dict) -> Plan:
    info = tables.get(stmt.table)
    if info is None:
        raise UnknownTableError(f"Unknown table: {stmt.table!r}")

    _validate_select_projection(stmt, info)
    _validate_group_by(stmt, info)
    output_names = _select_output_names(stmt, info)
    needs_sort = _order_needs_sort(stmt, info, output_names)

    # GROUP BY / multi-item aggregate path (hash aggregate).
    if stmt.group_by is not None or _multi_agg_select(stmt):
        base = _plan_for(stmt.table, stmt.where, tables, indexes)
        if stmt.aggregate is not None:
            base.aggregate = stmt.aggregate
        base.estimated_rows = max(1, info.row_count // 3)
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
            if not isinstance(eq.value, int) or isinstance(eq.value, bool):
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
    if isinstance(expr, (InWhere, BetweenWhere, RangeWhere)):
        return [expr.column]
    if isinstance(expr, AndWhere):
        cols: list[str] = []
        for c in expr.conditions:
            cols.extend(_where_columns(c))
        return cols
    if isinstance(expr, NotWhere):
        return _where_columns(expr.expr)
    if isinstance(expr, (BoolAnd, BoolOr)):
        return _where_columns(expr.left) + _where_columns(expr.right)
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
            if not isinstance(part.value, int):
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
                # != / <> are not range bounds.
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
            if not isinstance(cond.value, int) or isinstance(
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
    Group, Having, Distinct, Aggregate, Order (no sort | SORT), and Limit.
    INDEX_LOOKUP includes the index name: "using idx_name".
    """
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

    # Rough estimate — see Plan docstring for how each access method
    # is scored (fixed fractions / window width; ignores residual
    # selectivity).
    lines.append(f"Estimated rows: ~{plan.estimated_rows}")
    return lines
