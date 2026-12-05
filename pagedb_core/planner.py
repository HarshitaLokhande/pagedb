"""
planner.py — choose a simple access path for SELECT / UPDATE / DELETE.

This is a *rule-based* planner (no cost model).  It looks at the WHERE
clause and the table's primary key, then picks one of:

    PK_POINT_LOOKUP   — WHERE pk = value          (B+ tree search)
    PK_RANGE_SCAN     — WHERE pk >= lo AND pk <= hi (B+ tree range)
    FULL_TABLE_SCAN   — no WHERE, or a non-key filter
    ROW_COUNT         — COUNT(*) with no WHERE    (catalog row_count)
    PK_FIRST          — MIN(pk) with no WHERE     (leftmost leaf entry)
    PK_LAST           — MAX(pk) with no WHERE     (rightmost leaf entry)

ORDER BY on the primary key needs no sort (B+ tree leaf order; reverse
for DESC).  ORDER BY on any other column needs a SORT step.

The executor runs whatever plan we return, so EXPLAIN always matches
what really executes.
"""

from dataclasses import dataclass
from typing import Optional, Union

from pagedb_core.errors import SQLSyntaxError, UnknownTableError
from pagedb_core.parser import (
    Aggregate,
    Delete,
    EqualWhere,
    OrderBy,
    RangeWhere,
    Select,
    Update,
)

# TableInfo lives in executor.py; we only need .name / .pk_name /
# .col_names / .row_count here, so we avoid importing it (circular import).

# Access-method names shown in EXPLAIN and used by the executor.
PK_POINT_LOOKUP = "PK_POINT_LOOKUP"
PK_RANGE_SCAN = "PK_RANGE_SCAN"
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
      - full scan     -> table.row_count (real size from the catalog)
      - aggregates / shortcuts -> 1
      - with LIMIT    -> min(estimate, limit)
    """

    access_method: str
    table: str
    condition: Optional[Union[EqualWhere, RangeWhere]]
    estimated_rows: int
    order_by: Optional[OrderBy] = None
    needs_sort: bool = False
    limit: Optional[int] = None
    aggregate: Optional[Aggregate] = None


def plan_statement(stmt: Plannable, tables: dict) -> Plan:
    """
    Build a Plan for SELECT, UPDATE, or DELETE.

    `tables` maps table name -> TableInfo (from executor.py).

    Raises UnknownTableError / SQLSyntaxError for bad table or WHERE shapes
    (same checks the executor used to do inline).
    """
    if isinstance(stmt, Select):
        return _plan_select(stmt, tables)

    if isinstance(stmt, (Update, Delete)):
        return _plan_for(stmt.table, stmt.where, tables)

    raise SQLSyntaxError(
        f"Cannot plan statement type: {type(stmt).__name__}"
    )


def _plan_select(stmt: Select, tables: dict) -> Plan:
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
        base = _plan_for(stmt.table, stmt.where, tables)
        base.aggregate = agg
        base.estimated_rows = 1
        return _with_select_extras(base, stmt, needs_sort)

    # Plain SELECT * (optional WHERE / ORDER BY / LIMIT).
    base = _plan_for(stmt.table, stmt.where, tables)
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
    where: Optional[Union[EqualWhere, RangeWhere]],
    tables: dict,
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
        return _plan_equal(info, where)

    if isinstance(where, RangeWhere):
        return _plan_range(info, where)

    raise SQLSyntaxError("Unknown WHERE clause type")


def _plan_equal(info, where: EqualWhere) -> Plan:
    # Primary-key equality → O(log n) point lookup.
    if where.column == info.pk_name:
        if not isinstance(where.value, int):
            raise SQLSyntaxError(
                f"Primary key {info.pk_name!r} comparisons need an INT"
            )
        return Plan(
            access_method=PK_POINT_LOOKUP,
            table=info.name,
            condition=where,
            estimated_rows=1,
        )

    # Non-key (or unknown) column → full scan + filter later.
    if where.column not in info.col_names:
        raise SQLSyntaxError(
            f"Unknown column {where.column!r} in table {info.name!r}"
        )
    return Plan(
        access_method=FULL_TABLE_SCAN,
        table=info.name,
        condition=where,
        estimated_rows=info.row_count,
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


def format_condition(condition: Optional[Union[EqualWhere, RangeWhere]]) -> str:
    """Turn a WHERE object into the text shown after 'Condition:'."""
    if condition is None:
        return "(none)"

    if isinstance(condition, EqualWhere):
        if isinstance(condition.value, str):
            return f"{condition.column} = '{condition.value}'"
        return f"{condition.column} = {condition.value}"

    if isinstance(condition, RangeWhere):
        return (
            f"{condition.column} >= {condition.low} "
            f"AND {condition.column} <= {condition.high}"
        )

    return str(condition)


def _format_aggregate(aggregate: Aggregate) -> str:
    if aggregate.func == "COUNT":
        return "COUNT(*)"
    return f"{aggregate.func}({aggregate.column})"


def format_plan_lines(plan: Plan) -> list[str]:
    """
    Readable lines for EXPLAIN / the CLI.

    Always includes Plan / Condition / Estimated rows.  Optionally adds
    Aggregate, Order (no sort | SORT), and Limit when present on the plan.
    """
    lines = [
        f"Plan: {plan.access_method} on {plan.table}",
        f"Condition: {format_condition(plan.condition)}",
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
