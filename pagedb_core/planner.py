"""
planner.py — choose a simple access path for SELECT / UPDATE / DELETE.

This is a *rule-based* planner (no cost model).  It looks at the WHERE
clause, the table's primary key, and any secondary indexes, then picks one of:

    PK_POINT_LOOKUP   — WHERE pk = value          (B+ tree search)
    PK_RANGE_SCAN     — WHERE pk >= lo AND pk <= hi (B+ tree range)
    INDEX_LOOKUP      — WHERE indexed_col = value (secondary index)
    FULL_TABLE_SCAN   — no WHERE, or a non-key / non-indexed filter
    ROW_COUNT         — COUNT(*) with no WHERE    (catalog row_count)
    PK_FIRST          — MIN(pk) with no WHERE     (leftmost leaf entry)
    PK_LAST           — MAX(pk) with no WHERE     (rightmost leaf entry)

Priority: a primary-key equality always wins over a secondary index.
When WHERE has several AND equalities, one condition drives the access
path and the rest become residual filters applied after the fetch.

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
    AndWhere,
    Delete,
    EqualWhere,
    OrderBy,
    RangeWhere,
    Select,
    Update,
    WhereClause,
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


@dataclass
class Plan:
    """
    One concrete access path for a query.

    estimated_rows is a *hint* for EXPLAIN, not a guarantee:
      - point lookup  -> 1
      - PK range      -> high - low + 1  (width of the key window)
      - index lookup  -> max(1, row_count // 10) when the table is
        non-empty (fixed fraction; we do not yet track distinct hash
        buckets / distinct values per index)
      - full scan     -> table.row_count (real size from the catalog)
      - aggregates / shortcuts -> 1
      - with LIMIT    -> min(estimate, limit)

    filters holds residual equality predicates that the access method
    does not consume (AND companions after INDEX_LOOKUP / PK lookup).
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

    # Validate ORDER BY column early (clear error before access path).
    needs_sort = False
    if stmt.order_by is not None:
        if stmt.order_by.column not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {stmt.order_by.column!r} "
                f"in table {info.name!r}"
            )
        # PK order = leaf chain order → no comparison sort.
        needs_sort = stmt.order_by.column != info.pk_name

    # Validate aggregate column.
    if stmt.aggregate is not None:
        agg = stmt.aggregate
        if agg.func in ("MIN", "MAX"):
            assert agg.column is not None
            if agg.column not in info.col_names:
                raise SQLSyntaxError(
                    f"Unknown column {agg.column!r} in table {info.name!r}"
                )

        # Fast paths: no WHERE, use catalog / leaf ends.
        if stmt.where is None:
            if agg.func == "COUNT":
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

        # Otherwise: same access path as a normal SELECT, then aggregate.
        base = _plan_for(stmt.table, stmt.where, tables, indexes)
        base.aggregate = agg
        base.estimated_rows = 1
        return _with_select_extras(base, stmt, needs_sort)

    # Plain SELECT * (optional WHERE / ORDER BY / LIMIT).
    base = _plan_for(stmt.table, stmt.where, tables, indexes)
    return _with_select_extras(base, stmt, needs_sort)


def _with_select_extras(
    plan: Plan, stmt: Select, needs_sort: bool
) -> Plan:
    """Attach ORDER BY / LIMIT from the Select onto an access Plan."""
    plan.order_by = stmt.order_by
    plan.needs_sort = needs_sort if stmt.order_by is not None else False
    plan.limit = stmt.limit
    if stmt.limit is not None and plan.aggregate is None:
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
        )

    if isinstance(where, EqualWhere):
        return _plan_equalities(info, [where], indexes)

    if isinstance(where, AndWhere):
        return _plan_equalities(info, where.conditions, indexes)

    if isinstance(where, RangeWhere):
        return _plan_range(info, where)

    raise SQLSyntaxError("Unknown WHERE clause type")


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
    info, conditions: list[EqualWhere], indexes: dict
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

    # 1) Primary-key equality wins over any index.
    for i, cond in enumerate(conditions):
        if cond.column == info.pk_name:
            if not isinstance(cond.value, int):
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
            )

    # 2) Secondary index on any equality column.
    for i, cond in enumerate(conditions):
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
            )

    # 3) No useful index — full scan; first predicate is the scan filter.
    return Plan(
        access_method=FULL_TABLE_SCAN,
        table=info.name,
        condition=conditions[0],
        estimated_rows=info.row_count,
        filters=list(conditions[1:]),
    )


def _plan_range(info, where: RangeWhere) -> Plan:
    # Ranges only work on the primary key (B+ tree is ordered by key).
    if where.column != info.pk_name:
        raise SQLSyntaxError(
            f"Range queries must use the primary key column "
            f"{info.pk_name!r}, got {where.column!r}"
        )
    # Estimate = width of the inclusive integer window (may overshoot
    # if many keys in the range are missing).
    width = where.high - where.low + 1
    if width < 0:
        width = 0
    return Plan(
        access_method=PK_RANGE_SCAN,
        table=info.name,
        condition=where,
        estimated_rows=width,
    )


def _format_one_equal(cond: EqualWhere) -> str:
    if isinstance(cond.value, str):
        return f"{cond.column} = '{cond.value}'"
    return f"{cond.column} = {cond.value}"


def format_condition(
    condition: Optional[Union[EqualWhere, RangeWhere]],
    filters: Optional[list[EqualWhere]] = None,
) -> str:
    """Turn a WHERE object (+ residual filters) into EXPLAIN Condition text."""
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
    return base


def _format_aggregate(aggregate: Aggregate) -> str:
    if aggregate.func == "COUNT":
        return "COUNT(*)"
    return f"{aggregate.func}({aggregate.column})"


def format_plan_lines(plan: Plan) -> list[str]:
    """
    Readable lines for EXPLAIN / the CLI.

    Always includes Plan / Condition / Estimated rows.  Optionally adds
    Aggregate, Order (no sort | SORT), and Limit when present on the plan.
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
        f"Condition: {format_condition(plan.condition, plan.filters)}",
    ]

    if plan.aggregate is not None:
        label = _format_aggregate(plan.aggregate)
        if plan.access_method == ROW_COUNT:
            lines.append(f"Aggregate: {label} (row count)")
        elif plan.access_method == PK_FIRST:
            lines.append(f"Aggregate: {label} (first leaf)")
        elif plan.access_method == PK_LAST:
            lines.append(f"Aggregate: {label} (last leaf)")
        else:
            lines.append(f"Aggregate: {label} (scan)")

    if plan.order_by is not None:
        sort_note = "SORT" if plan.needs_sort else "no sort"
        lines.append(
            f"Order: {plan.order_by.column} "
            f"{plan.order_by.direction} ({sort_note})"
        )

    if plan.limit is not None:
        lines.append(f"Limit: {plan.limit}")

    lines.append(f"Estimated rows: ~{plan.estimated_rows}")
    return lines
