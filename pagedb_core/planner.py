"""
planner.py — choose a simple access path for SELECT / UPDATE / DELETE.

This is a *rule-based* planner (no cost model).  It looks at the WHERE
clause and the table's primary key, then picks one of:

    PK_POINT_LOOKUP   — WHERE pk = value          (B+ tree search)
    PK_RANGE_SCAN     — WHERE pk >= lo AND pk <= hi (B+ tree range)
    FULL_TABLE_SCAN   — no WHERE, or a non-key filter

The executor runs whatever plan we return, so EXPLAIN always matches
what really executes.
"""

from dataclasses import dataclass
from typing import Optional, Union

from pagedb_core.errors import SQLSyntaxError, UnknownTableError
from pagedb_core.parser import (
    Delete,
    EqualWhere,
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
    """

    access_method: str
    table: str
    condition: Optional[Union[EqualWhere, RangeWhere]]
    estimated_rows: int


def plan_statement(stmt: Plannable, tables: dict) -> Plan:
    """
    Build a Plan for SELECT, UPDATE, or DELETE.

    `tables` maps table name -> TableInfo (from executor.py).

    Raises UnknownTableError / SQLSyntaxError for bad table or WHERE shapes
    (same checks the executor used to do inline).
    """
    if isinstance(stmt, Select):
        return _plan_for(stmt.table, stmt.where, tables)

    if isinstance(stmt, (Update, Delete)):
        return _plan_for(stmt.table, stmt.where, tables)

    raise SQLSyntaxError(
        f"Cannot plan statement type: {type(stmt).__name__}"
    )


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


def format_plan_lines(plan: Plan) -> list[str]:
    """
    Three readable lines for EXPLAIN / the CLI:

        Plan: PK_RANGE_SCAN on users
        Condition: id >= 100 AND id <= 200
        Estimated rows: ~101
    """
    return [
        f"Plan: {plan.access_method} on {plan.table}",
        f"Condition: {format_condition(plan.condition)}",
        f"Estimated rows: ~{plan.estimated_rows}",
    ]
