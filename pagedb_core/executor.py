"""
executor.py — run parsed SQL statements against open B+ trees.

The Database owns the catalog and open trees; this module focuses on
"given a statement and a table schema + tree, do the work."

SELECT / UPDATE / DELETE go through the planner first.  The plan's
access_method decides how we read rows, so EXPLAIN always matches
what really runs.  After every access-path fetch, the full WHERE
expression (when present) is re-checked on each row.

Secondary indexes (Day 19) are maintained here on INSERT / UPDATE /
DELETE; CREATE INDEX / DROP INDEX / DROP TABLE / ALTER TABLE are
handled via Database callbacks.
"""

from __future__ import annotations

import re
from typing import Any, Optional, Union

from pagedb_core.btree import BPlusTree
from pagedb_core.errors import (
    ColumnCountError,
    NotNullError,
    SQLSyntaxError,
    UniqueViolationError,
    UnknownTableError,
)
from pagedb_core.indexutil import (
    INDEX_PK_MAX,
    index_key_range,
    make_index_key,
    pk_from_index_key,
)
from dataclasses import dataclass, replace

from pagedb_core.parser import (
    Aggregate,
    AggCompareSubqueryWhere,
    AggCompareWhere,
    AlterTableAddColumn,
    AndWhere,
    Begin,
    BetweenWhere,
    BoolAnd,
    BoolOr,
    ColCompareWhere,
    Commit,
    CompareSubqueryWhere,
    CompareWhere,
    CreateIndex,
    CreateTable,
    Delete,
    DropIndex,
    DropTable,
    EqualWhere,
    ExistsWhere,
    Explain,
    InSubqueryWhere,
    InWhere,
    Insert,
    IsNotNullWhere,
    IsNullWhere,
    LikeWhere,
    LiteralValue,
    NotWhere,
    RangeWhere,
    Rollback,
    Select,
    SelectItem,
    Statement,
    Update,
    WhereExpr,
    aggregate_label,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    HASH_JOIN,
    INDEX_LOOKUP,
    INDEX_NESTED_LOOP,
    NESTED_LOOP,
    PK_FIRST,
    PK_LAST,
    PK_POINT_LOOKUP,
    PK_RANGE_SCAN,
    CorrParam,
    JoinPlan,
    Plan,
    ROW_COUNT,
    SubqueryPlan,
    _bare_output_name,
    _plan_for,
    _unqualify_where_for_table,
    format_plan_lines,
    plan_statement,
)

# id(Select) → SubqueryPlan for the current statement.
SubqueryMap = dict[int, SubqueryPlan]


@dataclass
class SubqueryRuntime:
    """Open catalog handles needed to re-run correlated subqueries."""

    tables: dict
    trees: dict
    indexes: dict
    index_trees: dict


from pagedb_core.rowcodec import decode_row, encode_row


def unique_index_name(table: str, column: str) -> str:
    """Clear auto-name for a UNIQUE constraint secondary index."""
    return f"uq_{table}_{column}"


# In-memory description of one table (mirrors what the catalog stores).
class TableInfo:
    def __init__(
        self,
        name: str,
        columns: list[tuple[str, str]],
        root_page: int,
        row_count: int = 0,
        schema_version: int = 1,
        not_null: Optional[set[str]] = None,
        unique_cols: Optional[set[str]] = None,
        defaults: Optional[dict[str, LiteralValue]] = None,
    ):
        self.name = name
        self.columns = columns  # [(name, type), ...]
        self.root_page = root_page
        self.row_count = row_count
        self.schema_version = schema_version
        # Column names that reject NULL (PK is always included).
        self.not_null: set[str] = set(not_null or [])
        if columns:
            self.not_null.add(columns[0][0])
        self.unique_cols: set[str] = set(unique_cols or [])
        # Presence in this dict means the column has a DEFAULT (value may be NULL).
        self.defaults: dict[str, LiteralValue] = dict(defaults or {})

    @property
    def col_names(self) -> list[str]:
        return [c[0] for c in self.columns]

    @property
    def col_types(self) -> list[str]:
        return [c[1] for c in self.columns]

    @property
    def pk_name(self) -> str:
        return self.columns[0][0]

    @property
    def non_key_types(self) -> list[str]:
        return self.col_types[1:]

    def default_for(self, col_name: str) -> LiteralValue:
        if col_name in self.defaults:
            return self.defaults[col_name]
        return None


class IndexInfo:
    """In-memory description of one secondary index (mirrors the catalog)."""

    def __init__(
        self,
        name: str,
        table: str,
        column: str,
        root_page: int,
        is_unique: bool = False,
    ):
        self.name = name
        self.table = table
        self.column = column
        self.root_page = root_page
        self.is_unique = is_unique


class _NullsFirst:
    """Sort key helper: NULL sorts before every non-NULL value."""

    __slots__ = ("val",)

    def __init__(self, val: Any):
        self.val = val

    def __lt__(self, other: "_NullsFirst") -> bool:
        if self.val is None and other.val is None:
            return False
        if self.val is None:
            return True
        if other.val is None:
            return False
        return self.val < other.val


def execute_statement(
    stmt: Statement,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    create_table_cb,
    sync_root_cb,
    indexes: Optional[dict[str, IndexInfo]] = None,
    index_trees: Optional[dict[str, BPlusTree]] = None,
    create_index_cb=None,
    drop_index_cb=None,
    drop_table_cb=None,
    alter_table_cb=None,
) -> Any:
    """
    Dispatch one statement.

    create_table_cb / create_index_cb / drop_index_cb / drop_table_cb /
    alter_table_cb are Database hooks that own catalog + page allocation.
    """
    if indexes is None:
        indexes = {}
    if index_trees is None:
        index_trees = {}

    if isinstance(stmt, CreateTable):
        create_table_cb(stmt)
        return {"ok": True, "action": "create_table", "table": stmt.name}

    if isinstance(stmt, CreateIndex):
        if create_index_cb is None:
            raise SQLSyntaxError("CREATE INDEX is not wired up")
        create_index_cb(stmt)
        return {
            "ok": True,
            "action": "create_index",
            "index": stmt.name,
            "table": stmt.table,
        }

    if isinstance(stmt, DropIndex):
        if drop_index_cb is None:
            raise SQLSyntaxError("DROP INDEX is not wired up")
        drop_index_cb(stmt)
        return {"ok": True, "action": "drop_index", "index": stmt.name}

    if isinstance(stmt, DropTable):
        if drop_table_cb is None:
            raise SQLSyntaxError("DROP TABLE is not wired up")
        drop_table_cb(stmt)
        return {"ok": True, "action": "drop_table", "table": stmt.name}

    if isinstance(stmt, AlterTableAddColumn):
        if alter_table_cb is None:
            raise SQLSyntaxError("ALTER TABLE is not wired up")
        alter_table_cb(stmt)
        return {
            "ok": True,
            "action": "alter_table",
            "table": stmt.table,
            "column": stmt.column.name,
        }

    if isinstance(stmt, Insert):
        return _exec_insert(
            stmt, tables, trees, sync_root_cb, indexes, index_trees
        )

    if isinstance(stmt, Select):
        return _exec_select(stmt, tables, trees, indexes, index_trees)

    if isinstance(stmt, Delete):
        return _exec_delete(
            stmt, tables, trees, sync_root_cb, indexes, index_trees
        )

    if isinstance(stmt, Update):
        return _exec_update(
            stmt, tables, trees, sync_root_cb, indexes, index_trees
        )

    if isinstance(stmt, Explain):
        return _exec_explain(stmt, tables, indexes)

    if isinstance(stmt, (Begin, Commit, Rollback)):
        raise SQLSyntaxError(
            f"{type(stmt).__name__} must be handled by Database.execute"
        )

    raise SQLSyntaxError(f"Unsupported statement type: {type(stmt).__name__}")


def _indexes_on_table(
    indexes: dict[str, IndexInfo], table: str
) -> list[IndexInfo]:
    return [idx for idx in indexes.values() if idx.table == table]


def _require_indexable_pk(pk: int, table_indexes: list[IndexInfo]) -> None:
    if not table_indexes:
        return
    if pk < 0 or pk > INDEX_PK_MAX:
        raise SQLSyntaxError(
            f"Primary key must be between 0 and {INDEX_PK_MAX} "
            f"(2**31-1) when the table has a secondary index, got {pk}"
        )


def _row_column_value(info: TableInfo, full_row: tuple, column: str):
    return full_row[info.col_names.index(column)]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_value_type(col_name: str, col_type: str, value: LiteralValue) -> None:
    if value is None:
        return
    if col_type == "INT":
        if not _is_int(value):
            raise SQLSyntaxError(
                f"Column {col_name!r} is INT, got {value!r}"
            )
    elif col_type == "TEXT":
        if not isinstance(value, str):
            raise SQLSyntaxError(
                f"Column {col_name!r} is TEXT, got {value!r}"
            )
    elif col_type == "REAL":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SQLSyntaxError(
                f"Column {col_name!r} is REAL, got {value!r}"
            )
    elif col_type == "BOOLEAN":
        if not isinstance(value, bool):
            raise SQLSyntaxError(
                f"Column {col_name!r} is BOOLEAN, got {value!r}"
            )
    else:
        raise SQLSyntaxError(f"Unknown column type {col_type!r}")


def _coerce_stored(col_type: str, value: LiteralValue) -> LiteralValue:
    """Normalize REAL so ints become floats on disk."""
    if value is None:
        return None
    if col_type == "REAL" and _is_int(value):
        return float(value)
    return value


def _index_insert(
    idx: IndexInfo,
    index_trees: dict[str, BPlusTree],
    value,
    pk: int,
) -> None:
    if value is None:
        return
    index_trees[idx.name].insert(make_index_key(value, pk), b"")


def _index_delete(
    idx: IndexInfo,
    index_trees: dict[str, BPlusTree],
    value,
    pk: int,
) -> None:
    if value is None:
        return
    index_trees[idx.name].delete(make_index_key(value, pk))


def _enforce_unique(
    info: TableInfo,
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    column: str,
    value: LiteralValue,
    exclude_pk: Optional[int],
) -> None:
    if value is None:
        return
    if column not in info.unique_cols and column != info.pk_name:
        # Still check is_unique indexes (auto-created for UNIQUE).
        pass
    for idx in _indexes_on_table(indexes, info.name):
        if not idx.is_unique or idx.column != column:
            continue
        tree = index_trees[idx.name]
        low, high = index_key_range(value)
        table_tree = trees[info.name]
        col_index = info.col_names.index(column)
        for key, _v in tree.range_scan(low, high):
            pk = pk_from_index_key(key)
            if exclude_pk is not None and pk == exclude_pk:
                continue
            raw = table_tree.search(pk)
            if raw is None:
                continue
            row = _decode_full_row(info, pk, raw)
            if row[col_index] == value:
                raise UniqueViolationError(
                    f"UNIQUE constraint failed on column {column!r} "
                    f"of table {info.name!r}: value {value!r} already exists"
                )
        return

    if column in info.unique_cols:
        # Fallback full scan if index missing (should not happen).
        table_tree = trees[info.name]
        col_index = info.col_names.index(column)
        for pk, raw in table_tree.range_scan(-(2**63), 2**63 - 1):
            if exclude_pk is not None and pk == exclude_pk:
                continue
            row = _decode_full_row(info, pk, raw)
            if row[col_index] == value:
                raise UniqueViolationError(
                    f"UNIQUE constraint failed on column {column!r} "
                    f"of table {info.name!r}: value {value!r} already exists"
                )


def _enforce_not_null(
    info: TableInfo, col_name: str, value: LiteralValue
) -> None:
    if value is None and col_name in info.not_null:
        raise NotNullError(
            f"NOT NULL constraint failed on column {col_name!r} "
            f"of table {info.name!r}"
        )


def _get_table(
    tables: dict[str, TableInfo], name: str
) -> TableInfo:
    info = tables.get(name)
    if info is None:
        raise UnknownTableError(f"Unknown table: {name!r}")
    return info


def _exec_explain(
    stmt: Explain,
    tables: dict[str, TableInfo],
    indexes: dict[str, IndexInfo],
) -> dict:
    plan = plan_statement(stmt.statement, tables, indexes)
    return {
        "ok": True,
        "action": "explain",
        "lines": format_plan_lines(plan),
        "plan": plan,
    }


def _subquery_map_from_plan(plan: Plan) -> SubqueryMap:
    """Flatten this plan's subquery tree into id(Select) → SubqueryPlan."""
    mapping: SubqueryMap = {}
    for sq in plan.subqueries:
        mapping[id(sq.select)] = sq
        mapping.update(_subquery_map_from_plan(sq.plan))
    return mapping


def _bind_value(value: object, outer_env: dict[str, object]) -> object:
    if isinstance(value, CorrParam):
        key = f"{value.corr}.{value.column}"
        if key not in outer_env:
            raise SQLSyntaxError(
                f"Internal error: unbound correlation {key!r}"
            )
        return outer_env[key]
    return value


def _bind_where_corr(
    expr: Optional[WhereExpr], outer_env: dict[str, object]
) -> Optional[WhereExpr]:
    """Replace CorrParam placeholders with literals from outer_env."""
    if expr is None:
        return None
    if isinstance(expr, EqualWhere):
        return EqualWhere(
            column=expr.column,
            value=_bind_value(expr.value, outer_env),
        )
    if isinstance(expr, CompareWhere):
        return CompareWhere(
            column=expr.column,
            op=expr.op,
            value=_bind_value(expr.value, outer_env),
        )
    if isinstance(expr, RangeWhere):
        return RangeWhere(
            column=expr.column, low=expr.low, high=expr.high
        )
    if isinstance(expr, AndWhere):
        return AndWhere(
            conditions=[
                EqualWhere(
                    column=c.column,
                    value=_bind_value(c.value, outer_env),
                )
                for c in expr.conditions
            ]
        )
    if isinstance(expr, LikeWhere):
        return expr
    if isinstance(expr, InWhere):
        return expr
    if isinstance(expr, BetweenWhere):
        return expr
    if isinstance(expr, (IsNullWhere, IsNotNullWhere)):
        return expr
    if isinstance(expr, ColCompareWhere):
        return expr
    if isinstance(expr, NotWhere):
        return NotWhere(expr=_bind_where_corr(expr.expr, outer_env))
    if isinstance(expr, BoolAnd):
        return BoolAnd(
            left=_bind_where_corr(expr.left, outer_env),
            right=_bind_where_corr(expr.right, outer_env),
        )
    if isinstance(expr, BoolOr):
        return BoolOr(
            left=_bind_where_corr(expr.left, outer_env),
            right=_bind_where_corr(expr.right, outer_env),
        )
    if isinstance(
        expr, (CompareSubqueryWhere, InSubqueryWhere, ExistsWhere)
    ):
        return expr
    return expr


def _bind_plan_corr(plan: Plan, outer_env: dict[str, object]) -> Plan:
    """Shallow-copy plan with CorrParam values bound for this outer row."""
    cond = plan.condition
    if isinstance(cond, EqualWhere):
        cond = EqualWhere(
            column=cond.column,
            value=_bind_value(cond.value, outer_env),
        )
    elif isinstance(cond, RangeWhere):
        cond = RangeWhere(
            column=cond.column, low=cond.low, high=cond.high
        )
    filters = [
        EqualWhere(
            column=f.column, value=_bind_value(f.value, outer_env)
        )
        for f in plan.filters
    ]
    return replace(
        plan,
        condition=cond,
        filters=filters,
        where_filter=_bind_where_corr(plan.where_filter, outer_env),
    )


def _extend_outer_env(
    base: Optional[dict[str, object]],
    corr: str,
    col_names: list[str],
    row: tuple,
) -> dict[str, object]:
    env = dict(base or {})
    for i, c in enumerate(col_names):
        env[f"{corr}.{c}"] = row[i]
    return env


def _outer_env_from_row(
    corr: str, col_names: list[str], row: tuple
) -> dict[str, object]:
    return _extend_outer_env(None, corr, col_names, row)


def _materialize_subqueries(
    plan: Plan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> SubqueryMap:
    """
    Evaluate every uncorrelated subquery once and cache on SubqueryPlan.

    Correlated subqueries are skipped (run per outer row).  Nested
    uncorrelated subqueries are materialized before their parent.
    """
    for sq in plan.subqueries:
        # Depth-first: nested plans first.
        _materialize_subqueries(
            sq.plan, tables, trees, indexes, index_trees
        )
        if sq.correlated:
            continue
        if sq.cached:
            continue
        if sq.kind == "exists":
            rows = _run_subquery_rows(
                sq,
                tables,
                trees,
                indexes,
                index_trees,
                outer_env=None,
                stop_after=1,
            )
            sq.cached_exists = len(rows) > 0
            sq.cached_scalar = None
            sq.cached_values = None
        else:
            rows = _run_subquery_rows(
                sq,
                tables,
                trees,
                indexes,
                index_trees,
                outer_env=None,
                stop_after=None,
            )
            if sq.kind == "scalar":
                if len(rows) > 1:
                    raise SQLSyntaxError(
                        "Scalar subquery returned more than one row"
                    )
                sq.cached_scalar = rows[0][0] if rows else None
                sq.cached_values = None
            else:
                sq.cached_values = [row[0] for row in rows]
                sq.cached_scalar = None
        sq.cached = True
    return _subquery_map_from_plan(plan)


def _run_subquery_rows(
    sq: SubqueryPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    *,
    outer_env: Optional[dict[str, object]],
    stop_after: Optional[int],
) -> list[tuple]:
    """
    Execute one subquery plan, optionally binding correlation params
    and stopping after N matching rows (EXISTS).
    """
    plan = sq.plan
    if outer_env is not None and sq.correlated:
        plan = _bind_plan_corr(plan, outer_env)

    nested_map = _subquery_map_from_plan(sq.plan)
    row_corr = (
        sq.select.table_alias
        if sq.select.table_alias is not None
        else sq.select.table
    )

    if sq.kind == "exists" or stop_after is not None:
        info = _get_table(tables, sq.select.table)
        tree = trees[sq.select.table]
        # EXISTS ignores projection; stop at the first qualifying row.
        if (
            plan.access_method in (ROW_COUNT, PK_FIRST, PK_LAST)
            or _uses_hash_aggregate(plan)
            or (plan.aggregate is not None and plan.group_by is None)
        ):
            result = _execute_planned_select(
                sq.select,
                plan,
                tables,
                trees,
                indexes,
                index_trees,
                subq_map=nested_map,
                outer_env=outer_env,
            )
            rows = result["rows"]
            if stop_after is not None:
                rows = rows[:stop_after]
            return rows

        runtime = SubqueryRuntime(tables, trees, indexes, index_trees)
        pairs = _fetch_pairs(
            plan,
            info,
            tree,
            indexes,
            index_trees,
            nested_map,
            outer_env=outer_env,
            row_corr=row_corr,
            stop_after=stop_after if stop_after is not None else 1,
            subq_runtime=runtime,
        )
        return [(1,)] if pairs else []

    result = _execute_planned_select(
        sq.select,
        plan,
        tables,
        trees,
        indexes,
        index_trees,
        subq_map=nested_map,
        outer_env=outer_env,
        subq_runtime=SubqueryRuntime(
            tables, trees, indexes, index_trees
        ),
    )
    return result["rows"]


def _eval_subquery_for_row(
    sq: SubqueryPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    outer_env: dict[str, object],
) -> object:
    """
    Run a (possibly correlated) subquery for one outer row.

    Returns: bool for exists, scalar value, or list for IN.
    """
    if sq.kind == "exists":
        rows = _run_subquery_rows(
            sq,
            tables,
            trees,
            indexes,
            index_trees,
            outer_env=outer_env,
            stop_after=1,
        )
        return len(rows) > 0

    rows = _run_subquery_rows(
        sq,
        tables,
        trees,
        indexes,
        index_trees,
        outer_env=outer_env,
        stop_after=None,
    )
    if sq.kind == "scalar":
        if len(rows) > 1:
            raise SQLSyntaxError(
                "Scalar subquery returned more than one row"
            )
        return rows[0][0] if rows else None
    return [row[0] for row in rows]


def _normalize_insert_values(
    info: TableInfo,
    columns: Optional[list[str]],
    values: list[LiteralValue],
) -> list[LiteralValue]:
    """
    Map one VALUES tuple into schema column order.

    With no column list, values must match the table width.
    With a column list, omitted columns take DEFAULT or NULL.
    """
    if columns is None:
        if len(values) != len(info.columns):
            raise ColumnCountError(
                f"Table {info.name!r} has {len(info.columns)} columns, "
                f"but INSERT gave {len(values)} values"
            )
        return [
            _coerce_stored(t, v)
            for (_, t), v in zip(info.columns, values)
        ]

    if len(columns) != len(values):
        raise ColumnCountError(
            f"INSERT column list has {len(columns)} columns, "
            f"but VALUES gave {len(values)} values"
        )
    if len(set(columns)) != len(columns):
        raise SQLSyntaxError("INSERT column list has duplicate columns")
    for col in columns:
        if col not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col!r} in table {info.name!r}"
            )

    provided = dict(zip(columns, values))
    ordered: list[LiteralValue] = []
    for col_name, col_type in info.columns:
        if col_name in provided:
            ordered.append(_coerce_stored(col_type, provided[col_name]))
        elif col_name in info.defaults:
            ordered.append(
                _coerce_stored(col_type, info.defaults[col_name])
            )
        else:
            ordered.append(None)
    return ordered


def _insert_one_row(
    info: TableInfo,
    tree: BPlusTree,
    values: list[LiteralValue],
    table_indexes: list[IndexInfo],
    index_trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
) -> None:
    for (col_name, col_type), value in zip(info.columns, values):
        _check_value_type(col_name, col_type, value)
        _enforce_not_null(info, col_name, value)

    pk = values[0]
    if not _is_int(pk):
        raise SQLSyntaxError(
            f"Primary key {info.pk_name!r} must be INT, got {pk!r}"
        )
    assert isinstance(pk, int)
    _require_indexable_pk(pk, table_indexes)

    for col_name, value in zip(info.col_names, values):
        if col_name == info.pk_name:
            continue
        if col_name in info.unique_cols or any(
            i.is_unique and i.column == col_name for i in table_indexes
        ):
            _enforce_unique(
                info, trees, indexes, index_trees, col_name, value, exclude_pk=pk
            )

    old_payload = tree.search(pk)
    existed = old_payload is not None
    if existed:
        assert old_payload is not None
        old_full = _decode_full_row(info, pk, old_payload)
        for idx in table_indexes:
            old_val = _row_column_value(info, old_full, idx.column)
            _index_delete(idx, index_trees, old_val, pk)

    payload = encode_row(info.non_key_types, list(values[1:]))
    tree.insert(pk, payload)
    if not existed:
        info.row_count += 1

    new_full = tuple(values)
    for idx in table_indexes:
        new_val = _row_column_value(info, new_full, idx.column)
        _index_insert(idx, index_trees, new_val, pk)

    sync_root_cb(info.name)


def _exec_insert(
    stmt: Insert,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    table_indexes = _indexes_on_table(indexes, stmt.table)

    rows = stmt.rows if stmt.rows else [stmt.values]
    for raw in rows:
        ordered = _normalize_insert_values(info, stmt.columns, raw)
        _insert_one_row(
            info,
            tree,
            ordered,
            table_indexes,
            index_trees,
            indexes,
            trees,
            sync_root_cb,
        )

    return {
        "ok": True,
        "action": "insert",
        "table": stmt.table,
        "rowcount": len(rows),
    }


def _uses_hash_aggregate(plan: Plan) -> bool:
    if plan.group_by is not None:
        return True
    if plan.select_items is None:
        return False
    aggs = [it for it in plan.select_items if it.aggregate is not None]
    plains = [it for it in plan.select_items if it.aggregate is None]
    return len(aggs) > 1 or (len(aggs) >= 1 and len(plains) >= 1)


def _exec_select(
    stmt: Select,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    plan = plan_statement(stmt, tables, indexes)
    subq_map = _materialize_subqueries(
        plan, tables, trees, indexes, index_trees
    )
    runtime = SubqueryRuntime(tables, trees, indexes, index_trees)
    return _execute_planned_select(
        stmt,
        plan,
        tables,
        trees,
        indexes,
        index_trees,
        subq_map,
        subq_runtime=runtime,
    )


def _execute_planned_select(
    stmt: Select,
    plan: Plan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    subq_map: Optional[SubqueryMap] = None,
    *,
    outer_env: Optional[dict[str, object]] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> dict:
    """Run a SELECT using an already-built Plan (and optional subquery cache)."""
    if subq_map is None:
        subq_map = {}
    if subq_runtime is None:
        subq_runtime = SubqueryRuntime(
            tables, trees, indexes, index_trees
        )

    if plan.joins:
        return _exec_join_select(
            stmt,
            plan,
            tables,
            trees,
            indexes,
            index_trees,
            subq_map,
            subq_runtime=subq_runtime,
        )

    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    row_corr = stmt.table_alias if stmt.table_alias is not None else stmt.table

    # GROUP BY / multi-aggregate hash path (same plan object as EXPLAIN).
    if _uses_hash_aggregate(plan):
        pairs = _fetch_pairs(
            plan,
            info,
            tree,
            indexes,
            index_trees,
            subq_map,
            outer_env=outer_env,
            row_corr=row_corr,
            subq_runtime=subq_runtime,
        )
        return _exec_group_select(stmt, plan, info, pairs, subq_map)

    if plan.access_method == ROW_COUNT:
        return _aggregate_result(stmt, plan, [(info.row_count,)])

    if plan.access_method == PK_FIRST:
        entry = tree.first_entry()
        if entry is None:
            return _aggregate_result(stmt, plan, [])
        return _aggregate_result(stmt, plan, [(entry[0],)])

    if plan.access_method == PK_LAST:
        entry = tree.last_entry()
        if entry is None:
            return _aggregate_result(stmt, plan, [])
        return _aggregate_result(stmt, plan, [(entry[0],)])

    pairs = _fetch_pairs(
        plan,
        info,
        tree,
        indexes,
        index_trees,
        subq_map,
        outer_env=outer_env,
        row_corr=row_corr,
        subq_runtime=subq_runtime,
    )

    if plan.aggregate is not None and plan.group_by is None:
        return _exec_aggregate_over_pairs(stmt, plan, info, pairs)

    rows = [_decode_full_row(info, k, v) for k, v in pairs]

    # ORDER BY on a real table column (before projection / DISTINCT).
    if plan.order_by is not None and plan.order_by.column in info.col_names:
        if plan.needs_sort:
            col_index = info.col_names.index(plan.order_by.column)
            reverse = plan.order_by.direction == "DESC"
            rows.sort(
                key=lambda r: _NullsFirst(r[col_index]),
                reverse=reverse,
            )
        elif plan.order_by.direction == "DESC":
            rows.reverse()

    out_cols, projected = _project_rows(
        stmt, plan, info, rows, subq_map
    )

    if plan.distinct:
        projected = _distinct_rows(projected)

    # ORDER BY alias (not a base table column name).
    if (
        plan.order_by is not None
        and plan.order_by.column not in info.col_names
        and plan.order_by.column in out_cols
    ):
        idx = out_cols.index(plan.order_by.column)
        reverse = plan.order_by.direction == "DESC"
        projected.sort(
            key=lambda r: _NullsFirst(r[idx]),
            reverse=reverse,
        )

    if plan.limit is not None:
        projected = projected[: plan.limit]
    return {"columns": out_cols, "rows": projected}


def _project_rows(
    stmt: Select,
    plan: Plan,
    info: TableInfo,
    rows: list[tuple],
    subq_map: SubqueryMap,
) -> tuple[list[str], list[tuple]]:
    """Project SELECT list / select_items (including scalar subqueries)."""
    items = plan.select_items if plan.select_items is not None else None
    if items is not None and any(
        it.subquery is not None or it.aggregate is not None for it in items
    ):
        # Plain + scalar-subquery projection (no GROUP BY).
        if any(it.aggregate is not None for it in items):
            # Aggregates go through the group path; should not land here.
            raise SQLSyntaxError(
                "Internal error: aggregate select_items in plain project"
            )
        out_cols: list[str] = []
        projected: list[tuple] = []
        for item in items:
            if item.alias is not None:
                out_cols.append(item.alias)
            elif item.subquery is not None:
                out_cols.append("(subquery)")
            else:
                assert item.column is not None
                out_cols.append(item.column)
        for row in rows:
            vals: list = []
            for item in items:
                if item.subquery is not None:
                    sq = subq_map.get(id(item.subquery))
                    if sq is None or not sq.cached:
                        raise SQLSyntaxError(
                            "Internal error: scalar subquery not cached"
                        )
                    vals.append(sq.cached_scalar)
                else:
                    assert item.column is not None
                    vals.append(row[info.col_names.index(item.column)])
            projected.append(tuple(vals))
        return out_cols, projected

    if stmt.select_list is None and items is None:
        return list(info.col_names), rows

    if items is not None:
        # select_items that are only plain columns (e.g. aliased aggs already
        # handled elsewhere) — treat like a column list.
        out_cols = []
        indices = []
        for item in items:
            assert item.column is not None
            indices.append(info.col_names.index(item.column))
            out_cols.append(
                item.alias if item.alias is not None else item.column
            )
        projected = [tuple(row[i] for i in indices) for row in rows]
        return out_cols, projected

    assert stmt.select_list is not None
    out_cols = []
    indices = []
    for col, alias in stmt.select_list:
        indices.append(info.col_names.index(col))
        out_cols.append(alias if alias is not None else col)
    projected = [tuple(row[i] for i in indices) for row in rows]
    return out_cols, projected


def _exec_join_select(
    stmt: Select,
    plan: Plan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    subq_map: Optional[SubqueryMap] = None,
    *,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> dict:
    """Run a join plan, then project / group / order / limit."""
    if subq_map is None:
        subq_map = {}
    if subq_runtime is None:
        subq_runtime = SubqueryRuntime(
            tables, trees, indexes, index_trees
        )
    left_corr = plan.table_alias or plan.table
    left_push = plan.pushed_filters.get(left_corr)
    rows = _scan_table_as_dicts(
        left_corr,
        plan.table,
        tables,
        trees,
        indexes,
        index_trees,
        left_push,
    )

    for jp in plan.joins:
        rows = _apply_join_step(
            rows, jp, tables, trees, indexes, index_trees
        )

    if plan.where_filter is not None:
        rows = [
            r
            for r in rows
            if _eval_where_on_map(
                plan.where_filter,
                r,
                subq_map=subq_map,
                subq_runtime=subq_runtime,
            )
        ]

    # Stable set of all qualified columns in join order.
    all_cols: list[str] = []
    for corr in plan.join_order:
        # Find table for corr
        tname = plan.table if corr == left_corr else None
        if tname is None:
            for jp in plan.joins:
                if jp.right_alias == corr:
                    tname = jp.right_table
                    break
        assert tname is not None
        info = tables[tname]
        for col in info.col_names:
            all_cols.append(f"{corr}.{col}")

    tuple_rows = [
        tuple(r.get(c) for c in all_cols) for r in rows
    ]
    shim = _JoinShim(all_cols)

    plan_stmt = Select(
        table=stmt.table,
        where=None,
        select_list=plan.select_list,
        aggregate=plan.aggregate,
        select_items=plan.select_items,
        distinct=plan.distinct,
        group_by=plan.group_by,
        having=plan.having,
        order_by=plan.order_by,
        limit=plan.limit,
        table_alias=stmt.table_alias,
        joins=list(stmt.joins),
    )

    if _uses_hash_aggregate(plan):
        return _exec_group_from_rows(plan_stmt, plan, shim, tuple_rows)

    if plan.aggregate is not None and plan.group_by is None:
        return _exec_aggregate_over_rows(plan_stmt, plan, shim, tuple_rows)

    # ORDER BY on base (qualified) columns before projection — same as
    # single-table SELECT.
    if (
        plan.order_by is not None
        and plan.order_by.column in shim.col_names
    ):
        reverse = plan.order_by.direction == "DESC"
        idx = shim.col_names.index(plan.order_by.column)
        tuple_rows = sorted(
            tuple_rows,
            key=lambda r: _NullsFirst(r[idx]),
            reverse=reverse,
        )

    projected, out_cols = _project_join_rows(plan_stmt, shim, tuple_rows)

    if plan.distinct:
        projected = _distinct_rows(projected)

    # ORDER BY alias (not a base qualified column).
    if (
        plan.order_by is not None
        and plan.order_by.column not in shim.col_names
        and plan.order_by.column in out_cols
    ):
        projected = _order_plain_rows(plan, shim, out_cols, projected)

    if plan.limit is not None:
        projected = projected[: plan.limit]
    return {"columns": out_cols, "rows": projected}


class _JoinShim:
    """Minimal stand-in for TableInfo when evaluating joined rows."""

    def __init__(self, col_names: list[str]):
        self.col_names = col_names
        self.columns = [(c, "TEXT") for c in col_names]
        self.name = "__join__"
        self.pk_name = col_names[0] if col_names else ""


def _scan_table_as_dicts(
    corr: str,
    table: str,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
    pushed_where: Optional[WhereExpr],
) -> list[dict]:
    info = tables[table]
    where = (
        _unqualify_where_for_table(pushed_where, corr)
        if pushed_where is not None
        else None
    )
    scan_plan = _plan_for(table, where, tables, indexes)
    pairs = _fetch_pairs(
        scan_plan, info, trees[table], indexes, index_trees
    )
    rows: list[dict] = []
    for k, v in pairs:
        full = _decode_full_row(info, k, v)
        rows.append(
            {
                f"{corr}.{col}": full[i]
                for i, col in enumerate(info.col_names)
            }
        )
    return rows


def _null_right_row(jp: JoinPlan, tables: dict[str, TableInfo]) -> dict:
    info = tables[jp.right_table]
    return {f"{jp.right_alias}.{col}": None for col in info.col_names}


def _merge_rows(left: dict, right: dict) -> dict:
    merged = dict(left)
    merged.update(right)
    return merged


def _apply_join_step(
    left_rows: list[dict],
    jp: JoinPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> list[dict]:
    if jp.algorithm == HASH_JOIN:
        return _hash_join(left_rows, jp, tables, trees, indexes, index_trees)
    if jp.algorithm == INDEX_NESTED_LOOP:
        return _index_nested_loop(
            left_rows, jp, tables, trees, indexes, index_trees
        )
    return _nested_loop(
        left_rows, jp, tables, trees, indexes, index_trees
    )


def _load_right_dicts(
    jp: JoinPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> list[dict]:
    return _scan_table_as_dicts(
        jp.right_alias,
        jp.right_table,
        tables,
        trees,
        indexes,
        index_trees,
        jp.pushed_where,
    )


def _on_matches(jp: JoinPlan, left: dict, right: dict) -> bool:
    return _eval_where_on_map(jp.on, _merge_rows(left, right))


def _nested_loop(
    left_rows: list[dict],
    jp: JoinPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> list[dict]:
    right_rows = _load_right_dicts(
        jp, tables, trees, indexes, index_trees
    )
    out: list[dict] = []
    for left in left_rows:
        matched = False
        for right in right_rows:
            if _on_matches(jp, left, right):
                out.append(_merge_rows(left, right))
                matched = True
        if not matched and jp.join_type == "LEFT":
            out.append(_merge_rows(left, _null_right_row(jp, tables)))
    return out


def _index_nested_loop(
    left_rows: list[dict],
    jp: JoinPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> list[dict]:
    if jp.left_key is None or jp.right_key is None:
        return _nested_loop(
            left_rows, jp, tables, trees, indexes, index_trees
        )

    info = tables[jp.right_table]
    tree = trees[jp.right_table]
    right_bare = jp.right_key.split(".", 1)[1]
    out: list[dict] = []

    for left in left_rows:
        probe = left.get(jp.left_key)
        matched = False
        candidates: list[dict] = []

        if probe is None:
            candidates = []
        elif jp.right_access == PK_POINT_LOOKUP:
            if isinstance(probe, int) and not isinstance(probe, bool):
                raw = tree.search(probe)
                if raw is not None:
                    full = _decode_full_row(info, probe, raw)
                    candidates = [
                        {
                            f"{jp.right_alias}.{col}": full[i]
                            for i, col in enumerate(info.col_names)
                        }
                    ]
        elif jp.right_access == INDEX_LOOKUP and jp.right_index is not None:
            idx_tree = index_trees[jp.right_index]
            low, high = index_key_range(probe)
            pks = [
                pk_from_index_key(k)
                for k, _v in idx_tree.range_scan(low, high)
            ]
            col_index = info.col_names.index(right_bare)
            for pk in pks:
                raw = tree.search(pk)
                if raw is None:
                    continue
                full = _decode_full_row(info, pk, raw)
                if not _sql_equals(full[col_index], probe):
                    continue
                candidates.append(
                    {
                        f"{jp.right_alias}.{col}": full[i]
                        for i, col in enumerate(info.col_names)
                    }
                )
        else:
            # Forced INL without usable index — scan filter by key.
            for right in _load_right_dicts(
                jp, tables, trees, indexes, index_trees
            ):
                if _sql_equals(right.get(jp.right_key), probe):
                    candidates.append(right)

        for right in candidates:
            # Re-check full ON + pushdown (pushdown already in scan when used).
            if jp.pushed_where is not None:
                if not _eval_where_on_map(jp.pushed_where, right):
                    continue
            if _on_matches(jp, left, right):
                out.append(_merge_rows(left, right))
                matched = True

        if not matched and jp.join_type == "LEFT":
            out.append(_merge_rows(left, _null_right_row(jp, tables)))
    return out


def _hash_join(
    left_rows: list[dict],
    jp: JoinPlan,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> list[dict]:
    if jp.left_key is None or jp.right_key is None:
        return _nested_loop(
            left_rows, jp, tables, trees, indexes, index_trees
        )

    right_rows = _load_right_dicts(
        jp, tables, trees, indexes, index_trees
    )
    build_side = jp.build_side or "right"

    def key_val(row: dict, key: str):
        return row.get(key)

    out: list[dict] = []

    if build_side == "right":
        buckets: dict[Any, list[dict]] = {}
        for r in right_rows:
            kv = key_val(r, jp.right_key)
            if kv is None:
                continue
            buckets.setdefault(kv, []).append(r)
        for left in left_rows:
            kv = key_val(left, jp.left_key)
            matched = False
            if kv is not None:
                for right in buckets.get(kv, []):
                    if _on_matches(jp, left, right):
                        out.append(_merge_rows(left, right))
                        matched = True
            if not matched and jp.join_type == "LEFT":
                out.append(
                    _merge_rows(left, _null_right_row(jp, tables))
                )
        return out

    # Build left, probe right (INNER only in practice for LEFT).
    buckets = {}
    for left in left_rows:
        kv = key_val(left, jp.left_key)
        if kv is None:
            continue
        buckets.setdefault(kv, []).append(left)
    seen_left: set[int] = set()
    for right in right_rows:
        kv = key_val(right, jp.right_key)
        if kv is None:
            continue
        for left in buckets.get(kv, []):
            if _on_matches(jp, left, right):
                out.append(_merge_rows(left, right))
                seen_left.add(id(left))
    if jp.join_type == "LEFT":
        for left in left_rows:
            if id(left) not in seen_left:
                out.append(
                    _merge_rows(left, _null_right_row(jp, tables))
                )
    return out


def _eval_where_on_map(
    expr: Optional[WhereExpr],
    row: dict,
    *,
    subq_map: Optional[SubqueryMap] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> bool:
    if expr is None:
        return True
    # Adapt map → parallel col_names / tuple for the existing evaluator.
    # Joined rows already use qualified keys — that map is the outer_env.
    cols = list(row.keys())
    tup = tuple(row[c] for c in cols)
    return eval_where(
        expr,
        cols,
        tup,
        subq_map,
        outer_env=row,
        subq_runtime=subq_runtime,
    )


def _project_join_rows(
    stmt: Select,
    shim: _JoinShim,
    rows: list[tuple],
) -> tuple[list[tuple], list[str]]:
    if stmt.select_list is None and stmt.select_items is None:
        # SELECT * — disambiguate duplicate bare names.
        bare_counts: dict[str, int] = {}
        for c in shim.col_names:
            bare = _bare_output_name(c)
            bare_counts[bare] = bare_counts.get(bare, 0) + 1
        out_cols = []
        indices = list(range(len(shim.col_names)))
        for c in shim.col_names:
            bare = _bare_output_name(c)
            out_cols.append(c if bare_counts[bare] > 1 else bare)
        return [tuple(row[i] for i in indices) for row in rows], out_cols

    if stmt.select_items is not None:
        # Should be handled by group path; plain items only.
        items = [it for it in stmt.select_items if it.aggregate is None]
        out_cols = []
        indices = []
        for it in items:
            assert it.column is not None
            indices.append(shim.col_names.index(it.column))
            out_cols.append(
                it.alias
                if it.alias is not None
                else _bare_output_name(it.column)
            )
        return (
            [tuple(row[i] for i in indices) for row in rows],
            out_cols,
        )

    assert stmt.select_list is not None
    out_cols = []
    indices = []
    for col, alias in stmt.select_list:
        if col in shim.col_names:
            indices.append(shim.col_names.index(col))
        else:
            # Unqualified — unique bare match.
            matches = [
                i
                for i, c in enumerate(shim.col_names)
                if _bare_output_name(c) == col or c == col
            ]
            if len(matches) != 1:
                raise SQLSyntaxError(
                    f"Ambiguous column {col!r}"
                    if len(matches) > 1
                    else f"Unknown column {col!r}"
                )
            indices.append(matches[0])
            col = shim.col_names[matches[0]]
        out_cols.append(
            alias if alias is not None else _bare_output_name(col)
        )
    return [tuple(row[i] for i in indices) for row in rows], out_cols


def _order_plain_rows(
    plan: Plan,
    shim: _JoinShim,
    out_cols: list[str],
    rows: list[tuple],
) -> list[tuple]:
    if plan.order_by is None or not rows:
        return rows
    ob = plan.order_by
    reverse = ob.direction == "DESC"
    if ob.column in out_cols:
        idx = out_cols.index(ob.column)
    elif ob.column in shim.col_names:
        # Order before projection — not used; order after projection by bare.
        bare = _bare_output_name(ob.column)
        if bare in out_cols:
            idx = out_cols.index(bare)
        else:
            raise SQLSyntaxError(
                f"Unknown column {ob.column!r} in ORDER BY"
            )
    else:
        bare = _bare_output_name(ob.column)
        if bare in out_cols:
            idx = out_cols.index(bare)
        else:
            raise SQLSyntaxError(
                f"Unknown column {ob.column!r} in ORDER BY"
            )
    return sorted(
        rows, key=lambda r: _NullsFirst(r[idx]), reverse=reverse
    )


def _exec_group_from_rows(
    stmt: Select,
    plan: Plan,
    info: _JoinShim,
    decoded: list[tuple],
) -> dict:
    """Hash-aggregate already-decoded joined rows."""
    items = _effective_select_items_join(stmt, info)
    group_cols = list(stmt.group_by or plan.group_by or [])
    group_indices = [info.col_names.index(c) for c in group_cols]
    aggs = [it.aggregate for it in items if it.aggregate is not None]
    assert all(a is not None for a in aggs)
    agg_list: list[Aggregate] = aggs  # type: ignore[assignment]

    groups: dict[tuple, list] = {}
    if not group_cols:
        key: tuple = ()
        groups[key] = _agg_state_new(agg_list)
        for row in decoded:
            for st, agg in zip(groups[key], agg_list):
                _agg_state_feed(info, st, agg, row)
    else:
        for row in decoded:
            key = tuple(row[i] for i in group_indices)
            if key not in groups:
                groups[key] = _agg_state_new(agg_list)
            for st, agg in zip(groups[key], agg_list):
                _agg_state_feed(info, st, agg, row)

    out_cols: list[str] = []
    for item in items:
        if item.alias is not None:
            out_cols.append(item.alias)
        elif item.aggregate is not None:
            out_cols.append(aggregate_label(item.aggregate))
        else:
            assert item.column is not None
            out_cols.append(_bare_output_name(item.column))

    result_rows: list[tuple] = []
    having_names: list[str] = []
    for col in group_cols:
        if col not in having_names:
            having_names.append(col)
    for item in items:
        label = (
            item.alias
            if item.alias is not None
            else (
                aggregate_label(item.aggregate)
                if item.aggregate is not None
                else _bare_output_name(item.column or "")
            )
        )
        if label not in having_names:
            having_names.append(label)
        if item.aggregate is not None:
            raw = aggregate_label(item.aggregate)
            if raw not in having_names:
                having_names.append(raw)
        elif item.column is not None:
            bare = _bare_output_name(item.column)
            if bare not in having_names:
                having_names.append(bare)

    for key, states in groups.items():
        agg_vals = _finalize_agg_values(agg_list, states)
        agg_i = 0
        out_row_vals: list = []
        having_map: dict[str, Any] = {}
        for i, col in enumerate(group_cols):
            having_map[col] = key[i]
            having_map[_bare_output_name(col)] = key[i]
        for item in items:
            if item.aggregate is not None:
                val = agg_vals[agg_i]
                agg_i += 1
                label = (
                    item.alias
                    if item.alias is not None
                    else aggregate_label(item.aggregate)
                )
                out_row_vals.append(val)
                having_map[label] = val
                having_map[aggregate_label(item.aggregate)] = val
            else:
                assert item.column is not None
                gidx = group_cols.index(item.column)
                val = key[gidx]
                out_row_vals.append(val)
                label = (
                    item.alias
                    if item.alias is not None
                    else _bare_output_name(item.column)
                )
                having_map[label] = val

        if plan.having is not None:
            having_row = tuple(having_map.get(n) for n in having_names)
            if not _eval_having(
                plan.having, having_names, having_row, having_map
            ):
                continue
        result_rows.append(tuple(out_row_vals))

    if plan.distinct:
        result_rows = _distinct_rows(result_rows)

    result_rows = _order_group_rows(
        plan, info, out_cols, result_rows, items
    )
    if plan.limit is not None:
        result_rows = result_rows[: plan.limit]
    return {"columns": out_cols, "rows": result_rows}


def _effective_select_items_join(
    stmt: Select, info: _JoinShim
) -> list[SelectItem]:
    if stmt.select_items is not None:
        return stmt.select_items
    if stmt.aggregate is not None:
        return [SelectItem(aggregate=stmt.aggregate)]
    if stmt.select_list is not None:
        return [
            SelectItem(column=col, alias=alias)
            for col, alias in stmt.select_list
        ]
    return [SelectItem(column=c) for c in info.col_names]


def _exec_aggregate_over_rows(
    stmt: Select,
    plan: Plan,
    info: _JoinShim,
    rows: list[tuple],
) -> dict:
    assert plan.aggregate is not None
    agg = plan.aggregate
    # Reuse pair-based logic by feeding synthetic pairs — easier to
    # evaluate directly on tuples.
    if agg.func == "COUNT" and agg.column is None and not agg.distinct:
        value: Any = len(rows)
    else:
        states = _agg_state_new([agg])
        for row in rows:
            _agg_state_feed(info, states[0], agg, row)
        value = _agg_state_finish(states[0], agg)
        if value is None and agg.func in ("MIN", "MAX") and not rows:
            return _aggregate_result(stmt, plan, [])
        if (
            value is None
            and agg.func in ("MIN", "MAX")
            and rows
            and all(
                row[info.col_names.index(agg.column)] is None
                for row in rows
                if agg.column is not None
            )
        ):
            return _aggregate_result(stmt, plan, [(None,)])
    return _aggregate_result(stmt, plan, [(value,)])


def _aggregate_column_label(plan: Plan) -> str:
    assert plan.aggregate is not None
    return aggregate_label(plan.aggregate)


def _aggregate_result(
    stmt: Select, plan: Plan, rows: list[tuple]
) -> dict:
    if plan.limit is not None:
        rows = rows[: plan.limit]
    if (
        stmt.select_items is not None
        and len(stmt.select_items) == 1
        and stmt.select_items[0].alias is not None
    ):
        col = stmt.select_items[0].alias
    else:
        col = _aggregate_column_label(plan)
    return {"columns": [col], "rows": rows}


def _exec_aggregate_over_pairs(
    stmt: Select,
    plan: Plan,
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
) -> dict:
    assert plan.aggregate is not None
    agg = plan.aggregate
    value = _eval_aggregate_on_pairs(info, pairs, agg)

    # MIN/MAX on empty input → no rows (legacy); SUM/AVG → NULL row.
    if value is _EMPTY_AGG:
        return _aggregate_result(stmt, plan, [])
    return _aggregate_result(stmt, plan, [(value,)])


_EMPTY_AGG = object()


def _eval_aggregate_on_pairs(
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
    agg: Aggregate,
):
    if agg.func == "COUNT":
        if agg.column is None:
            return len(pairs)
        col_index = info.col_names.index(agg.column)
        if agg.distinct:
            seen: set = set()
            for k, v in pairs:
                val = _decode_full_row(info, k, v)[col_index]
                if val is not None:
                    seen.add(val)
            return len(seen)
        count = 0
        for k, v in pairs:
            val = _decode_full_row(info, k, v)[col_index]
            if val is not None:
                count += 1
        return count

    if not pairs:
        if agg.func in ("SUM", "AVG"):
            return None
        return _EMPTY_AGG

    assert agg.column is not None
    col_index = info.col_names.index(agg.column)
    values = []
    for k, v in pairs:
        val = _decode_full_row(info, k, v)[col_index]
        if val is not None:
            values.append(val)

    if not values:
        if agg.func in ("MIN", "MAX", "SUM", "AVG"):
            return None
        raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")

    if agg.func == "MIN":
        return min(values)
    if agg.func == "MAX":
        return max(values)
    if agg.func == "SUM":
        total = values[0]
        for v in values[1:]:
            total = total + v
        return total
    if agg.func == "AVG":
        total = values[0]
        for v in values[1:]:
            total = total + v
        return total / len(values)

    raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")


def _distinct_rows(rows: list[tuple]) -> list[tuple]:
    seen: set = set()
    out: list[tuple] = []
    for row in rows:
        if row in seen:
            continue
        seen.add(row)
        out.append(row)
    return out


def _agg_state_new(aggs: list[Aggregate]) -> list:
    """Per-aggregate accumulator: mutable state list."""
    states = []
    for agg in aggs:
        if agg.func == "COUNT":
            states.append(set() if agg.distinct else [0])
        elif agg.func in ("SUM", "AVG"):
            states.append([0, 0, False, False])  # sum, n, seen, saw_real
        elif agg.func in ("MIN", "MAX"):
            states.append([None])  # current extreme
        else:
            raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")
    return states


def _agg_state_feed(
    info: TableInfo,
    state,
    agg: Aggregate,
    row: tuple,
) -> None:
    if agg.func == "COUNT":
        if agg.column is None:
            if isinstance(state, set):
                # COUNT(DISTINCT *) not supported; treat as row id.
                state.add(id(row))
            else:
                state[0] += 1
            return
        val = row[info.col_names.index(agg.column)]
        if val is None:
            return
        if isinstance(state, set):
            state.add(val)
        else:
            state[0] += 1
        return

    assert agg.column is not None
    val = row[info.col_names.index(agg.column)]
    if val is None:
        return

    if agg.func == "SUM" or agg.func == "AVG":
        state[0] = state[0] + val
        state[1] += 1
        state[2] = True
        if isinstance(val, float):
            state[3] = True
        return
    if agg.func == "MIN":
        if state[0] is None or val < state[0]:
            state[0] = val
        return
    if agg.func == "MAX":
        if state[0] is None or val > state[0]:
            state[0] = val
        return
    raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")


def _agg_state_finish(state, agg: Aggregate):
    if agg.func == "COUNT":
        return len(state) if isinstance(state, set) else state[0]
    if agg.func == "SUM":
        if not state[2]:
            return None
        return state[0]
    if agg.func == "AVG":
        if not state[2] or state[1] == 0:
            return None
        return state[0] / state[1]
    if agg.func in ("MIN", "MAX"):
        return state[0]
    raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")


def _finalize_agg_values(
    aggs: list[Aggregate], states: list
) -> list:
    return [_agg_state_finish(st, agg) for st, agg in zip(states, aggs)]


def _exec_group_select(
    stmt: Select,
    plan: Plan,
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
    subq_map: Optional[SubqueryMap] = None,
) -> dict:
    """Hash-aggregate groups, apply HAVING, project, ORDER BY, LIMIT."""
    if subq_map is None:
        subq_map = {}
    items = _effective_select_items(stmt, info)
    group_cols = list(stmt.group_by or [])
    group_indices = [info.col_names.index(c) for c in group_cols]
    aggs = [it.aggregate for it in items if it.aggregate is not None]
    assert all(a is not None for a in aggs)
    agg_list: list[Aggregate] = aggs  # type: ignore[assignment]

    # Ordered dict: first-seen key order follows leaf scan (PK order).
    groups: dict[tuple, list] = {}
    group_key_rows: dict[tuple, tuple] = {}

    decoded = [_decode_full_row(info, k, v) for k, v in pairs]
    if not group_cols:
        # Implicit single group over the whole filtered set.
        key: tuple = ()
        groups[key] = _agg_state_new(agg_list)
        group_key_rows[key] = ()
        for row in decoded:
            for st, agg in zip(groups[key], agg_list):
                _agg_state_feed(info, st, agg, row)
    else:
        for row in decoded:
            key = tuple(row[i] for i in group_indices)
            if key not in groups:
                groups[key] = _agg_state_new(agg_list)
                group_key_rows[key] = key
            for st, agg in zip(groups[key], agg_list):
                _agg_state_feed(info, st, agg, row)

    # Build output column names and rows.
    out_cols: list[str] = []
    for item in items:
        if item.alias is not None:
            out_cols.append(item.alias)
        elif item.aggregate is not None:
            out_cols.append(aggregate_label(item.aggregate))
        else:
            assert item.column is not None
            out_cols.append(item.column)

    result_rows: list[tuple] = []
    having_names: list[str] = []
    # HAVING can see group keys, aliases, and aggregate labels.
    for col in group_cols:
        if col not in having_names:
            having_names.append(col)
    for item in items:
        label = (
            item.alias
            if item.alias is not None
            else (
                aggregate_label(item.aggregate)
                if item.aggregate is not None
                else item.column
            )
        )
        assert label is not None
        if label not in having_names:
            having_names.append(label)
        if item.aggregate is not None:
            raw = aggregate_label(item.aggregate)
            if raw not in having_names:
                having_names.append(raw)

    for key, states in groups.items():
        agg_vals = _finalize_agg_values(agg_list, states)
        agg_i = 0
        out_row_vals: list = []
        having_map: dict[str, Any] = {}
        for i, col in enumerate(group_cols):
            having_map[col] = key[i]
        for item in items:
            if item.aggregate is not None:
                val = agg_vals[agg_i]
                agg_i += 1
                label = (
                    item.alias
                    if item.alias is not None
                    else aggregate_label(item.aggregate)
                )
                out_row_vals.append(val)
                having_map[label] = val
                having_map[aggregate_label(item.aggregate)] = val
            else:
                assert item.column is not None
                gidx = group_cols.index(item.column)
                val = key[gidx]
                out_row_vals.append(val)
                label = item.alias if item.alias is not None else item.column
                having_map[label] = val

        if plan.having is not None:
            having_row = tuple(
                having_map.get(n) for n in having_names
            )
            if not _eval_having(
                plan.having,
                having_names,
                having_row,
                having_map,
                subq_map,
            ):
                continue
        result_rows.append(tuple(out_row_vals))

    if plan.distinct:
        result_rows = _distinct_rows(result_rows)

    result_rows = _order_group_rows(plan, info, out_cols, result_rows, items)
    if plan.limit is not None:
        result_rows = result_rows[: plan.limit]
    return {"columns": out_cols, "rows": result_rows}


def _effective_select_items(
    stmt: Select, info: TableInfo
) -> list[SelectItem]:
    if stmt.select_items is not None:
        return stmt.select_items
    if stmt.aggregate is not None:
        return [SelectItem(aggregate=stmt.aggregate)]
    if stmt.select_list is not None:
        return [
            SelectItem(column=col, alias=alias)
            for col, alias in stmt.select_list
        ]
    # SELECT * GROUP BY ...
    return [SelectItem(column=c) for c in info.col_names]


def _order_group_rows(
    plan: Plan,
    info: TableInfo,
    out_cols: list[str],
    rows: list[tuple],
    items: list[SelectItem],
) -> list[tuple]:
    if plan.order_by is None or not rows:
        return rows

    ob = plan.order_by
    reverse = ob.direction == "DESC"
    idx: Optional[int] = None

    if ob.aggregate is not None:
        label = aggregate_label(ob.aggregate)
        if label in out_cols:
            idx = out_cols.index(label)
        else:
            # Match by equivalent aggregate in select list / alias.
            for i, item in enumerate(items):
                if item.aggregate == ob.aggregate:
                    idx = i
                    break
                if (
                    item.aggregate is not None
                    and item.aggregate.func == ob.aggregate.func
                    and item.aggregate.column == ob.aggregate.column
                    and item.aggregate.distinct == ob.aggregate.distinct
                ):
                    idx = i
                    break
        if idx is None:
            raise SQLSyntaxError(
                f"Unknown ORDER BY aggregate {label}"
            )
    elif ob.column in out_cols:
        idx = out_cols.index(ob.column)
    elif _bare_output_name(ob.column) in out_cols:
        idx = out_cols.index(_bare_output_name(ob.column))
    elif ob.column in info.col_names and ob.column in out_cols:
        idx = out_cols.index(ob.column)
    else:
        raise SQLSyntaxError(
            f"Unknown column {ob.column!r} in ORDER BY"
        )

    if plan.needs_sort:
        rows = sorted(
            rows,
            key=lambda r: _NullsFirst(r[idx]),
            reverse=reverse,
        )
    elif reverse:
        rows = list(reversed(rows))
    return rows


def _eval_having(
    expr: WhereExpr,
    col_names: list[str],
    row: tuple,
    value_map: dict[str, Any],
    subq_map: Optional[SubqueryMap] = None,
) -> bool:
    """HAVING uses the same 3-valued logic as WHERE, plus aggregates."""
    result = _eval_having_tri(expr, col_names, row, value_map, subq_map)
    return result is True


def _eval_having_tri(
    expr: Optional[WhereExpr],
    col_names: list[str],
    row: tuple,
    value_map: dict[str, Any],
    subq_map: Optional[SubqueryMap] = None,
) -> Optional[bool]:
    if expr is None:
        return True
    if isinstance(expr, AggCompareWhere):
        label = aggregate_label(expr.aggregate)
        left = value_map[label] if label in value_map else None
        return _sql_compare(expr.op, left, expr.value)
    if isinstance(expr, AggCompareSubqueryWhere):
        label = aggregate_label(expr.aggregate)
        left = value_map[label] if label in value_map else None
        sq = (subq_map or {}).get(id(expr.subquery))
        if sq is None or not sq.cached:
            raise SQLSyntaxError(
                "Internal error: HAVING subquery not cached"
            )
        return _sql_compare(expr.op, left, sq.cached_scalar)
    if isinstance(expr, NotWhere):
        return _tri_not(
            _eval_having_tri(
                expr.expr, col_names, row, value_map, subq_map
            )
        )
    if isinstance(expr, BoolAnd):
        return _tri_and(
            _eval_having_tri(
                expr.left, col_names, row, value_map, subq_map
            ),
            _eval_having_tri(
                expr.right, col_names, row, value_map, subq_map
            ),
        )
    if isinstance(expr, BoolOr):
        return _tri_or(
            _eval_having_tri(
                expr.left, col_names, row, value_map, subq_map
            ),
            _eval_having_tri(
                expr.right, col_names, row, value_map, subq_map
            ),
        )
    # Column / alias predicates reuse the WHERE evaluator.
    return _eval_where_tri(expr, col_names, row, subq_map)


def _exec_delete(
    stmt: Delete,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    table_indexes = _indexes_on_table(indexes, stmt.table)
    plan = plan_statement(stmt, tables, indexes)
    subq_map = _materialize_subqueries(
        plan, tables, trees, indexes, index_trees
    )
    runtime = SubqueryRuntime(tables, trees, indexes, index_trees)

    # Collect matching rows first, then delete (subquery sees pre-change state).
    pairs = _fetch_pairs(
        plan,
        info,
        tree,
        indexes,
        index_trees,
        subq_map,
        row_corr=stmt.table,
        subq_runtime=runtime,
    )

    deleted = 0
    for key, old_payload in pairs:
        if table_indexes:
            old_full = _decode_full_row(info, key, old_payload)
            for idx in table_indexes:
                old_val = _row_column_value(info, old_full, idx.column)
                _index_delete(idx, index_trees, old_val, key)
        if tree.delete(key):
            deleted += 1
            info.row_count -= 1
            sync_root_cb(stmt.table)

    return {
        "ok": True,
        "action": "delete",
        "table": stmt.table,
        "rowcount": deleted,
    }


def _exec_update(
    stmt: Update,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    table_indexes = _indexes_on_table(indexes, stmt.table)
    plan = plan_statement(stmt, tables, indexes)

    for col_name, _value in stmt.assignments:
        if col_name == info.pk_name:
            raise SQLSyntaxError(
                f"Cannot UPDATE the primary key column {info.pk_name!r}"
            )
        if col_name not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col_name!r} in table {info.name!r}"
            )

    type_by_name = dict(info.columns)
    coerced_assignments: list[tuple[str, LiteralValue]] = []
    for col_name, value in stmt.assignments:
        col_type = type_by_name[col_name]
        _check_value_type(col_name, col_type, value)
        coerced_assignments.append(
            (col_name, _coerce_stored(col_type, value))
        )

    assignment_map = dict(coerced_assignments)
    subq_map = _materialize_subqueries(
        plan, tables, trees, indexes, index_trees
    )
    runtime = SubqueryRuntime(tables, trees, indexes, index_trees)
    # Collect matching rows first, then update (subquery sees pre-change state).
    pairs = _fetch_pairs(
        plan,
        info,
        tree,
        indexes,
        index_trees,
        subq_map,
        row_corr=stmt.table,
        subq_runtime=runtime,
    )

    updated = 0
    for key, old_payload in pairs:
        old_full = _decode_full_row(info, key, old_payload)
        values = list(old_full[1:])
        for col_name, new_value in coerced_assignments:
            _enforce_not_null(info, col_name, new_value)
            col_index = info.col_names.index(col_name) - 1
            values[col_index] = new_value

        for col_name, new_value in coerced_assignments:
            if col_name in info.unique_cols or any(
                i.is_unique and i.column == col_name for i in table_indexes
            ):
                _enforce_unique(
                    info,
                    trees,
                    indexes,
                    index_trees,
                    col_name,
                    new_value,
                    exclude_pk=key,
                )

        new_payload = encode_row(info.non_key_types, values)
        new_full = _decode_full_row(info, key, new_payload)

        for idx in table_indexes:
            if idx.column not in assignment_map:
                continue
            old_val = _row_column_value(info, old_full, idx.column)
            new_val = _row_column_value(info, new_full, idx.column)
            if old_val != new_val:
                _index_delete(idx, index_trees, old_val, key)
                _index_insert(idx, index_trees, new_val, key)

        tree.insert(key, new_payload)
        sync_root_cb(stmt.table)
        updated += 1

    return {
        "ok": True,
        "action": "update",
        "table": stmt.table,
        "rowcount": updated,
    }


def _row_matches_filters(
    info: TableInfo,
    full_row: tuple,
    filters: list[EqualWhere],
) -> bool:
    for filt in filters:
        col_index = info.col_names.index(filt.column)
        if not _sql_equals(full_row[col_index], filt.value):
            return False
    return True


def like_match(value: str, pattern: str) -> bool:
    """LIKE with % (any run) and _ (one char); no escape syntax."""
    parts: list[str] = []
    for ch in pattern:
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    return re.fullmatch("".join(parts), value) is not None


def _promote(left: Any, right: Any) -> tuple[Any, Any]:
    """INT/REAL promotion for comparisons."""
    if left is None or right is None:
        return left, right
    if _is_int(left) and isinstance(right, float):
        return float(left), right
    if isinstance(left, float) and _is_int(right):
        return left, float(right)
    return left, right


def _sql_equals(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    left, right = _promote(left, right)
    return left == right


def _sql_compare(op: str, left: Any, right: Any) -> Optional[bool]:
    """
    Three-valued comparison: True / False / None (unknown).

    Comparison with NULL is unknown.
    """
    if left is None or right is None:
        return None
    left, right = _promote(left, right)
    if op == "=":
        return left == right
    if op in ("!=", "<>"):
        return left != right
    if op == "<":
        return left < right
    if op == "<=":
        return left <= right
    if op == ">":
        return left > right
    if op == ">=":
        return left >= right
    raise SQLSyntaxError(f"Unknown comparison operator {op!r}")


def _tri_and(a: Optional[bool], b: Optional[bool]) -> Optional[bool]:
    if a is False or b is False:
        return False
    if a is None or b is None:
        return None
    return True


def _tri_or(a: Optional[bool], b: Optional[bool]) -> Optional[bool]:
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def _tri_not(a: Optional[bool]) -> Optional[bool]:
    if a is None:
        return None
    return not a


def _in_list_tri(
    val: object, candidates: list, *, negated: bool
) -> Optional[bool]:
    if val is None:
        return None
    matched = False
    saw_null = False
    for candidate in candidates:
        if candidate is None:
            saw_null = True
            continue
        eq = _sql_compare("=", val, candidate)
        if eq is True:
            matched = True
            break
    if negated:
        if matched:
            return False
        if saw_null:
            return None
        return True
    if matched:
        return True
    if saw_null:
        return None
    return False


def _eval_where_tri(
    expr: Optional[WhereExpr],
    col_names: list[str],
    row: tuple,
    subq_map: Optional[SubqueryMap] = None,
    *,
    outer_env: Optional[dict[str, object]] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> Optional[bool]:
    if expr is None:
        return True

    if isinstance(expr, EqualWhere):
        return _sql_compare(
            "=",
            row[col_names.index(expr.column)],
            _bind_value(expr.value, outer_env or {}),
        )

    if isinstance(expr, CompareWhere):
        return _sql_compare(
            expr.op,
            row[col_names.index(expr.column)],
            _bind_value(expr.value, outer_env or {}),
        )

    if isinstance(expr, ColCompareWhere):
        left = row[col_names.index(expr.left)]
        right = row[col_names.index(expr.right)]
        return _sql_compare(expr.op, left, right)

    if isinstance(expr, RangeWhere):
        val = row[col_names.index(expr.column)]
        low = _sql_compare(">=", val, expr.low)
        high = _sql_compare("<=", val, expr.high)
        return _tri_and(low, high)

    if isinstance(expr, AndWhere):
        result: Optional[bool] = True
        for c in expr.conditions:
            result = _tri_and(
                result,
                _eval_where_tri(
                    c,
                    col_names,
                    row,
                    subq_map,
                    outer_env=outer_env,
                    subq_runtime=subq_runtime,
                ),
            )
        return result

    if isinstance(expr, LikeWhere):
        val = row[col_names.index(expr.column)]
        if val is None:
            return None
        if not isinstance(val, str):
            raise SQLSyntaxError(
                f"LIKE requires a TEXT column, got non-TEXT for "
                f"{expr.column!r}"
            )
        return like_match(val, expr.pattern)

    if isinstance(expr, InWhere):
        val = row[col_names.index(expr.column)]
        return _in_list_tri(val, expr.values, negated=False)

    if isinstance(expr, CompareSubqueryWhere):
        sq = (subq_map or {}).get(id(expr.subquery))
        if sq is None:
            raise SQLSyntaxError(
                "Internal error: scalar subquery not planned"
            )
        if sq.correlated:
            if subq_runtime is None or outer_env is None:
                raise SQLSyntaxError(
                    "Internal error: correlated scalar missing runtime"
                )
            scalar = _eval_subquery_for_row(
                sq,
                subq_runtime.tables,
                subq_runtime.trees,
                subq_runtime.indexes,
                subq_runtime.index_trees,
                outer_env,
            )
        else:
            if not sq.cached:
                raise SQLSyntaxError(
                    "Internal error: scalar subquery not cached"
                )
            scalar = sq.cached_scalar
        return _sql_compare(
            expr.op,
            row[col_names.index(expr.column)],
            scalar,
        )

    if isinstance(expr, InSubqueryWhere):
        val = row[col_names.index(expr.column)]
        sq = (subq_map or {}).get(id(expr.subquery))
        if sq is None:
            raise SQLSyntaxError(
                "Internal error: IN subquery not planned"
            )
        if sq.correlated:
            if subq_runtime is None or outer_env is None:
                raise SQLSyntaxError(
                    "Internal error: correlated IN missing runtime"
                )
            candidates = _eval_subquery_for_row(
                sq,
                subq_runtime.tables,
                subq_runtime.trees,
                subq_runtime.indexes,
                subq_runtime.index_trees,
                outer_env,
            )
            assert isinstance(candidates, list)
        else:
            if not sq.cached or sq.cached_values is None:
                raise SQLSyntaxError(
                    "Internal error: IN subquery not cached"
                )
            candidates = sq.cached_values
        return _in_list_tri(val, candidates, negated=expr.negated)

    if isinstance(expr, ExistsWhere):
        sq = (subq_map or {}).get(id(expr.subquery))
        if sq is None:
            raise SQLSyntaxError(
                "Internal error: EXISTS subquery not planned"
            )
        if sq.correlated:
            if subq_runtime is None or outer_env is None:
                raise SQLSyntaxError(
                    "Internal error: correlated EXISTS missing runtime"
                )
            found = _eval_subquery_for_row(
                sq,
                subq_runtime.tables,
                subq_runtime.trees,
                subq_runtime.indexes,
                subq_runtime.index_trees,
                outer_env,
            )
            assert isinstance(found, bool)
        else:
            if not sq.cached or sq.cached_exists is None:
                raise SQLSyntaxError(
                    "Internal error: EXISTS subquery not cached"
                )
            found = sq.cached_exists
        if expr.negated:
            return not found
        return found

    if isinstance(expr, BetweenWhere):
        val = row[col_names.index(expr.column)]
        return _tri_and(
            _sql_compare(">=", val, expr.low),
            _sql_compare("<=", val, expr.high),
        )

    if isinstance(expr, IsNullWhere):
        return row[col_names.index(expr.column)] is None

    if isinstance(expr, IsNotNullWhere):
        return row[col_names.index(expr.column)] is not None

    if isinstance(expr, NotWhere):
        return _tri_not(
            _eval_where_tri(
                expr.expr,
                col_names,
                row,
                subq_map,
                outer_env=outer_env,
                subq_runtime=subq_runtime,
            )
        )

    if isinstance(expr, BoolAnd):
        return _tri_and(
            _eval_where_tri(
                expr.left,
                col_names,
                row,
                subq_map,
                outer_env=outer_env,
                subq_runtime=subq_runtime,
            ),
            _eval_where_tri(
                expr.right,
                col_names,
                row,
                subq_map,
                outer_env=outer_env,
                subq_runtime=subq_runtime,
            ),
        )

    if isinstance(expr, BoolOr):
        return _tri_or(
            _eval_where_tri(
                expr.left,
                col_names,
                row,
                subq_map,
                outer_env=outer_env,
                subq_runtime=subq_runtime,
            ),
            _eval_where_tri(
                expr.right,
                col_names,
                row,
                subq_map,
                outer_env=outer_env,
                subq_runtime=subq_runtime,
            ),
        )

    raise SQLSyntaxError(
        f"Unknown WHERE expression type: {type(expr).__name__}"
    )


def eval_where(
    expr: Optional[WhereExpr],
    col_names: list[str],
    row: tuple,
    subq_map: Optional[SubqueryMap] = None,
    *,
    outer_env: Optional[dict[str, object]] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> bool:
    """
    Evaluate a WHERE expression against one decoded row.

    Only SQL TRUE keeps the row (unknown / false → not selected).
    """
    result = _eval_where_tri(
        expr,
        col_names,
        row,
        subq_map,
        outer_env=outer_env,
        subq_runtime=subq_runtime,
    )
    return result is True


def _apply_where_filter(
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
    plan: Plan,
    subq_map: Optional[SubqueryMap] = None,
    *,
    outer_env: Optional[dict[str, object]] = None,
    row_corr: Optional[str] = None,
    stop_after: Optional[int] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> list[tuple[int, bytes]]:
    if plan.where_filter is not None:
        matched: list[tuple[int, bytes]] = []
        for k, v in pairs:
            row = _decode_full_row(info, k, v)
            env = outer_env
            if row_corr is not None:
                env = _extend_outer_env(
                    outer_env, row_corr, info.col_names, row
                )
            if eval_where(
                plan.where_filter,
                info.col_names,
                row,
                subq_map,
                outer_env=env,
                subq_runtime=subq_runtime,
            ):
                matched.append((k, v))
                if stop_after is not None and len(matched) >= stop_after:
                    break
        return matched

    if not plan.filters and plan.condition is None:
        if stop_after is not None:
            return pairs[:stop_after]
        return pairs

    matched = []
    for k, v in pairs:
        row = _decode_full_row(info, k, v)
        if isinstance(plan.condition, EqualWhere):
            col_index = info.col_names.index(plan.condition.column)
            bound = _bind_value(plan.condition.value, outer_env or {})
            if not _sql_equals(row[col_index], bound):
                continue
        if not _row_matches_filters(info, row, plan.filters):
            continue
        matched.append((k, v))
        if stop_after is not None and len(matched) >= stop_after:
            break
    return matched


def _fetch_pairs(
    plan: Plan,
    info: TableInfo,
    tree: BPlusTree,
    indexes: Optional[dict[str, IndexInfo]] = None,
    index_trees: Optional[dict[str, BPlusTree]] = None,
    subq_map: Optional[SubqueryMap] = None,
    *,
    outer_env: Optional[dict[str, object]] = None,
    row_corr: Optional[str] = None,
    stop_after: Optional[int] = None,
    subq_runtime: Optional[SubqueryRuntime] = None,
) -> list[tuple[int, bytes]]:
    if indexes is None:
        indexes = {}
    if index_trees is None:
        index_trees = {}

    def _finish(pairs: list[tuple[int, bytes]]) -> list[tuple[int, bytes]]:
        return _apply_where_filter(
            info,
            pairs,
            plan,
            subq_map,
            outer_env=outer_env,
            row_corr=row_corr,
            stop_after=stop_after,
            subq_runtime=subq_runtime,
        )

    if plan.access_method == PK_POINT_LOOKUP:
        assert isinstance(plan.condition, EqualWhere)
        key_val = _bind_value(plan.condition.value, outer_env or {})
        if key_val is None:
            return []
        if not isinstance(key_val, int) or isinstance(key_val, bool):
            raise SQLSyntaxError(
                f"Primary key {plan.condition.column!r} comparisons "
                f"need an INT"
            )
        raw = tree.search(key_val)
        if raw is None:
            pairs = []
        else:
            pairs = [(key_val, raw)]
        return _finish(pairs)

    if plan.access_method == PK_RANGE_SCAN:
        assert isinstance(plan.condition, RangeWhere)
        pairs = tree.range_scan(plan.condition.low, plan.condition.high)
        return _finish(pairs)

    if plan.access_method == INDEX_LOOKUP:
        assert isinstance(plan.condition, EqualWhere)
        assert plan.index_name is not None
        bound = _bind_value(plan.condition.value, outer_env or {})
        if bound is None:
            # NULL equality is unknown — no index hit.
            return []
        if plan.index_name not in index_trees:
            raise SQLSyntaxError(
                f"Unknown index for INDEX_LOOKUP: {plan.index_name!r}"
            )
        idx_tree = index_trees[plan.index_name]
        low, high = index_key_range(bound)
        candidates = [
            pk_from_index_key(k) for k, _v in idx_tree.range_scan(low, high)
        ]
        col_index = info.col_names.index(plan.condition.column)
        pairs = []
        for pk in candidates:
            raw = tree.search(pk)
            if raw is None:
                continue
            row = _decode_full_row(info, pk, raw)
            if not _sql_equals(row[col_index], bound):
                continue
            pairs.append((pk, raw))
        return _finish(pairs)

    if plan.access_method == FULL_TABLE_SCAN:
        pairs = tree.range_scan(-(2**63), 2**63 - 1)
        return _finish(pairs)

    raise SQLSyntaxError(f"Unknown access method: {plan.access_method!r}")


def _decode_full_row(
    info: TableInfo, key: int, value: bytes
) -> tuple:
    """
    Decode a row, padding columns added by ALTER TABLE with DEFAULT / NULL.
    """
    rest = list(decode_row(info.non_key_types, value))
    while len(rest) < len(info.non_key_types):
        col_name = info.col_names[len(rest) + 1]
        rest.append(info.default_for(col_name))
    return (key, *rest)
