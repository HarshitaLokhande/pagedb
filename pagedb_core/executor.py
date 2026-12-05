"""
executor.py — run parsed SQL statements against open B+ trees.

The Database owns the catalog and open trees; this module focuses on
"given a statement and a table schema + tree, do the work."

SELECT / UPDATE / DELETE go through the planner first.  The plan's
access_method decides how we read rows, so EXPLAIN always matches
what really runs.  After every access-path fetch, the full WHERE
expression (when present) is re-checked on each row.

Secondary indexes (Day 19) are maintained here on INSERT / UPDATE /
DELETE; CREATE INDEX / DROP INDEX are handled via Database callbacks.
"""

import re
from typing import Any, Optional, Union

from pagedb_core.btree import BPlusTree
from pagedb_core.errors import (
    ColumnCountError,
    SQLSyntaxError,
    UnknownTableError,
)
from pagedb_core.indexutil import (
    INDEX_PK_MAX,
    index_key_range,
    make_index_key,
    pk_from_index_key,
)
from pagedb_core.parser import (
    AndWhere,
    Begin,
    BetweenWhere,
    BoolAnd,
    BoolOr,
    Commit,
    CompareWhere,
    CreateIndex,
    CreateTable,
    Delete,
    DropIndex,
    EqualWhere,
    Explain,
    InWhere,
    Insert,
    LikeWhere,
    NotWhere,
    RangeWhere,
    Rollback,
    Select,
    Statement,
    Update,
    WhereExpr,
)
from pagedb_core.planner import (
    FULL_TABLE_SCAN,
    INDEX_LOOKUP,
    PK_FIRST,
    PK_LAST,
    PK_POINT_LOOKUP,
    PK_RANGE_SCAN,
    Plan,
    ROW_COUNT,
    format_plan_lines,
    plan_statement,
)
from pagedb_core.rowcodec import decode_row, encode_row


# In-memory description of one table (mirrors what the catalog stores).
class TableInfo:
    def __init__(
        self,
        name: str,
        columns: list[tuple[str, str]],
        root_page: int,
        row_count: int = 0,
    ):
        self.name = name
        self.columns = columns  # [(name, "INT"|"TEXT"), ...]
        self.root_page = root_page
        # Live row count — kept up to date by INSERT / DELETE and
        # persisted in the catalog so EXPLAIN full-scan estimates work
        # after reopen / rollback.
        self.row_count = row_count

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


class IndexInfo:
    """In-memory description of one secondary index (mirrors the catalog)."""

    def __init__(
        self,
        name: str,
        table: str,
        column: str,
        root_page: int,
    ):
        self.name = name
        self.table = table
        self.column = column
        self.root_page = root_page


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
) -> Any:
    """
    Dispatch one statement.

    create_table_cb(CreateTable) -> None
        Database allocates a tree + writes the catalog.
    sync_root_cb(table_name)
        After inserts/deletes/updates, persist roots + row_count + indexes.
    create_index_cb / drop_index_cb
        Database allocates or frees an index tree and updates the catalog.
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

    # BEGIN / COMMIT / ROLLBACK are handled in Database.execute so the
    # pager and catalog stay in sync.  Reaching here is a programming error.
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
    """Secondary indexes pack the PK into 31 bits — refuse out-of-range PKs."""
    if not table_indexes:
        return
    if pk < 0 or pk > INDEX_PK_MAX:
        raise SQLSyntaxError(
            f"Primary key must be between 0 and {INDEX_PK_MAX} "
            f"(2**31-1) when the table has a secondary index, got {pk}"
        )


def _row_column_value(info: TableInfo, full_row: tuple, column: str):
    return full_row[info.col_names.index(column)]


def _index_insert(
    idx: IndexInfo,
    index_trees: dict[str, BPlusTree],
    value,
    pk: int,
) -> None:
    index_trees[idx.name].insert(make_index_key(value, pk), b"")


def _index_delete(
    idx: IndexInfo,
    index_trees: dict[str, BPlusTree],
    value,
    pk: int,
) -> None:
    index_trees[idx.name].delete(make_index_key(value, pk))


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
    """Build a plan and return readable lines — do not touch any data."""
    plan = plan_statement(stmt.statement, tables, indexes)
    return {
        "ok": True,
        "action": "explain",
        "lines": format_plan_lines(plan),
        "plan": plan,
    }


def _normalize_insert_values(
    info: TableInfo,
    columns: Optional[list[str]],
    values: list[Union[int, str]],
) -> list[Union[int, str]]:
    """
    Map one VALUES tuple into schema column order.

    With no column list, values must match the table width.
    With a column list, it must be a permutation of every table column
    (reordering only — there are no defaults / NULLs).
    """
    if columns is None:
        if len(values) != len(info.columns):
            raise ColumnCountError(
                f"Table {info.name!r} has {len(info.columns)} columns, "
                f"but INSERT gave {len(values)} values"
            )
        return list(values)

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
    if set(columns) != set(info.col_names):
        missing = [c for c in info.col_names if c not in columns]
        raise SQLSyntaxError(
            f"INSERT column list must include every column; "
            f"missing {missing}"
        )

    ordered: list[Union[int, str]] = [0] * len(info.columns)
    name_to_i = {name: i for i, name in enumerate(info.col_names)}
    for col, value in zip(columns, values):
        ordered[name_to_i[col]] = value
    return ordered


def _insert_one_row(
    info: TableInfo,
    tree: BPlusTree,
    values: list[Union[int, str]],
    table_indexes: list[IndexInfo],
    index_trees: dict[str, BPlusTree],
    sync_root_cb,
) -> None:
    # Type-check each value against the schema.
    for (col_name, col_type), value in zip(info.columns, values):
        if col_type == "INT" and not isinstance(value, int):
            raise SQLSyntaxError(
                f"Column {col_name!r} is INT, got {value!r}"
            )
        if col_type == "TEXT" and not isinstance(value, str):
            raise SQLSyntaxError(
                f"Column {col_name!r} is TEXT, got {value!r}"
            )

    pk = values[0]
    assert isinstance(pk, int)
    _require_indexable_pk(pk, table_indexes)

    # B+ tree insert replaces an existing key; only bump the count for
    # a brand-new primary key.  If replacing, drop old secondary keys first.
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
            info, tree, ordered, table_indexes, index_trees, sync_root_cb
        )

    return {
        "ok": True,
        "action": "insert",
        "table": stmt.table,
        "rowcount": len(rows),
    }


def _exec_select(
    stmt: Select,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    plan = plan_statement(stmt, tables, indexes)

    # --- Aggregate shortcuts (no row scan) ---
    if plan.access_method == ROW_COUNT:
        return _aggregate_result(plan, [(info.row_count,)])

    if plan.access_method == PK_FIRST:
        entry = tree.first_entry()
        if entry is None:
            return _aggregate_result(plan, [])
        return _aggregate_result(plan, [(entry[0],)])

    if plan.access_method == PK_LAST:
        entry = tree.last_entry()
        if entry is None:
            return _aggregate_result(plan, [])
        return _aggregate_result(plan, [(entry[0],)])

    # --- Fetch matching rows via the shared plan ---
    pairs = _fetch_pairs(plan, info, tree, indexes, index_trees)

    # Aggregates over a scanned set (COUNT / MIN / MAX with WHERE, or
    # MIN/MAX on a non-key column).
    if plan.aggregate is not None:
        return _exec_aggregate_over_pairs(plan, info, pairs)

    rows = [_decode_full_row(info, k, v) for k, v in pairs]

    # ORDER BY: PK uses leaf order (reverse for DESC); others SORT.
    # Sort/limit use full rows before projection so ORDER BY can use
    # columns that are not in the SELECT list.
    if plan.order_by is not None:
        if plan.needs_sort:
            col_index = info.col_names.index(plan.order_by.column)
            reverse = plan.order_by.direction == "DESC"
            rows.sort(key=lambda r: r[col_index], reverse=reverse)
        elif plan.order_by.direction == "DESC":
            # Already in ascending PK order from the B+ tree — flip it.
            rows.reverse()

    if plan.limit is not None:
        rows = rows[: plan.limit]

    if stmt.select_list is None:
        return {"columns": info.col_names, "rows": rows}

    out_cols: list[str] = []
    indices: list[int] = []
    for col, alias in stmt.select_list:
        indices.append(info.col_names.index(col))
        out_cols.append(alias if alias is not None else col)
    projected = [tuple(row[i] for i in indices) for row in rows]
    return {"columns": out_cols, "rows": projected}


def _aggregate_column_label(plan: Plan) -> str:
    assert plan.aggregate is not None
    if plan.aggregate.func == "COUNT":
        return "COUNT(*)"
    return f"{plan.aggregate.func}({plan.aggregate.column})"


def _aggregate_result(plan: Plan, rows: list[tuple]) -> dict:
    """One-column aggregate result; honor LIMIT 0 by returning no rows."""
    if plan.limit is not None:
        rows = rows[: plan.limit]
    return {"columns": [_aggregate_column_label(plan)], "rows": rows}


def _exec_aggregate_over_pairs(
    plan: Plan,
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
) -> dict:
    """Compute COUNT / MIN / MAX over already-fetched (key, value) pairs."""
    assert plan.aggregate is not None
    agg = plan.aggregate

    if agg.func == "COUNT":
        return _aggregate_result(plan, [(len(pairs),)])

    if not pairs:
        return _aggregate_result(plan, [])

    assert agg.column is not None
    col_index = info.col_names.index(agg.column)
    values = [
        _decode_full_row(info, k, v)[col_index] for k, v in pairs
    ]
    if agg.func == "MIN":
        return _aggregate_result(plan, [(min(values),)])
    if agg.func == "MAX":
        return _aggregate_result(plan, [(max(values),)])

    raise SQLSyntaxError(f"Unknown aggregate: {agg.func!r}")


def _exec_delete(
    stmt: Delete,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
    indexes: dict[str, IndexInfo],
    index_trees: dict[str, BPlusTree],
) -> dict:
    """
    DELETE matching rows.

    We collect keys first, then delete them.  That way a range/full scan
    is not disturbed by pages changing under our feet mid-walk.
    """
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    table_indexes = _indexes_on_table(indexes, stmt.table)
    plan = plan_statement(stmt, tables, indexes)

    # Snapshot matching (key, payload) before any mutation.
    pairs = _fetch_pairs(plan, info, tree, indexes, index_trees)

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
            # Root may shrink after a merge — keep the catalog honest.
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
    """
    UPDATE matching rows' non-key columns.

    Collect matches first (same reason as DELETE), then rewrite each
    row with tree.insert (upsert).  Changing the primary key is refused.
    Indexed columns that change also update their secondary trees.
    """
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    table_indexes = _indexes_on_table(indexes, stmt.table)
    plan = plan_statement(stmt, tables, indexes)

    # Refuse updating the primary key — keys identify rows in the tree.
    for col_name, _value in stmt.assignments:
        if col_name == info.pk_name:
            raise SQLSyntaxError(
                f"Cannot UPDATE the primary key column {info.pk_name!r}"
            )
        if col_name not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {col_name!r} in table {info.name!r}"
            )

    # Type-check the new values against the schema.
    type_by_name = dict(info.columns)
    for col_name, value in stmt.assignments:
        col_type = type_by_name[col_name]
        if col_type == "INT" and not isinstance(value, int):
            raise SQLSyntaxError(
                f"Column {col_name!r} is INT, got {value!r}"
            )
        if col_type == "TEXT" and not isinstance(value, str):
            raise SQLSyntaxError(
                f"Column {col_name!r} is TEXT, got {value!r}"
            )

    assignment_map = dict(stmt.assignments)

    # Snapshot (key, old payload) before mutating — same plan as SELECT.
    pairs = _fetch_pairs(plan, info, tree, indexes, index_trees)

    updated = 0
    for key, old_payload in pairs:
        old_full = _decode_full_row(info, key, old_payload)
        # Start from the current non-key values, then apply SET clauses.
        values = list(decode_row(info.non_key_types, old_payload))
        for col_name, new_value in stmt.assignments:
            # Non-key columns are indices 1.. in col_names; values[] is 0-based
            # over non-key columns only.
            col_index = info.col_names.index(col_name) - 1
            values[col_index] = new_value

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
    """True when every residual equality filter matches the decoded row."""
    for filt in filters:
        col_index = info.col_names.index(filt.column)
        if full_row[col_index] != filt.value:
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


def eval_where(
    expr: Optional[WhereExpr],
    col_names: list[str],
    row: tuple,
) -> bool:
    """
    Evaluate a WHERE expression against one decoded row.

    Comparisons are NULL-free (pagedb has no NULLs): INT and TEXT use
    normal Python == / != / ordered compares.  LIKE is TEXT-only.
    """
    if expr is None:
        return True

    if isinstance(expr, EqualWhere):
        return row[col_names.index(expr.column)] == expr.value

    if isinstance(expr, CompareWhere):
        left = row[col_names.index(expr.column)]
        right = expr.value
        if expr.op == "=":
            return left == right
        if expr.op in ("!=", "<>"):
            return left != right
        if expr.op == "<":
            return left < right
        if expr.op == "<=":
            return left <= right
        if expr.op == ">":
            return left > right
        if expr.op == ">=":
            return left >= right
        raise SQLSyntaxError(f"Unknown comparison operator {expr.op!r}")

    if isinstance(expr, RangeWhere):
        val = row[col_names.index(expr.column)]
        return expr.low <= val <= expr.high

    if isinstance(expr, AndWhere):
        return all(
            eval_where(c, col_names, row) for c in expr.conditions
        )

    if isinstance(expr, LikeWhere):
        val = row[col_names.index(expr.column)]
        if not isinstance(val, str):
            raise SQLSyntaxError(
                f"LIKE requires a TEXT column, got non-TEXT for "
                f"{expr.column!r}"
            )
        return like_match(val, expr.pattern)

    if isinstance(expr, InWhere):
        return row[col_names.index(expr.column)] in expr.values

    if isinstance(expr, BetweenWhere):
        val = row[col_names.index(expr.column)]
        return expr.low <= val <= expr.high

    if isinstance(expr, NotWhere):
        return not eval_where(expr.expr, col_names, row)

    if isinstance(expr, BoolAnd):
        return eval_where(expr.left, col_names, row) and eval_where(
            expr.right, col_names, row
        )

    if isinstance(expr, BoolOr):
        return eval_where(expr.left, col_names, row) or eval_where(
            expr.right, col_names, row
        )

    raise SQLSyntaxError(
        f"Unknown WHERE expression type: {type(expr).__name__}"
    )


def _apply_where_filter(
    info: TableInfo,
    pairs: list[tuple[int, bytes]],
    plan: Plan,
) -> list[tuple[int, bytes]]:
    """
    Re-check the full WHERE (or legacy residual equalities) on fetched rows.

    Access methods may over-fetch (index hash collisions, PK point plus
    extra AND terms, full scans).  The filter is the source of truth.
    """
    if plan.where_filter is not None:
        matched: list[tuple[int, bytes]] = []
        for k, v in pairs:
            row = _decode_full_row(info, k, v)
            if eval_where(plan.where_filter, info.col_names, row):
                matched.append((k, v))
        return matched

    if not plan.filters and plan.condition is None:
        return pairs

    # Legacy path: equality condition + residual EqualWhere filters.
    matched = []
    for k, v in pairs:
        row = _decode_full_row(info, k, v)
        if isinstance(plan.condition, EqualWhere):
            col_index = info.col_names.index(plan.condition.column)
            if row[col_index] != plan.condition.value:
                continue
        if not _row_matches_filters(info, row, plan.filters):
            continue
        matched.append((k, v))
    return matched


def _fetch_pairs(
    plan: Plan,
    info: TableInfo,
    tree: BPlusTree,
    indexes: Optional[dict[str, IndexInfo]] = None,
    index_trees: Optional[dict[str, BPlusTree]] = None,
) -> list[tuple[int, bytes]]:
    """
    Read (key, value) pairs using the plan's access method.

    Maps PK_POINT_LOOKUP / PK_RANGE_SCAN / INDEX_LOOKUP / FULL_TABLE_SCAN
    onto BPlusTree.search / range_scan / secondary index lookup, then
    re-checks the full WHERE filter.  INDEX_LOOKUP also re-checks the
    real column value so hash collisions never return wrong rows.
    """
    if indexes is None:
        indexes = {}
    if index_trees is None:
        index_trees = {}

    if plan.access_method == PK_POINT_LOOKUP:
        assert isinstance(plan.condition, EqualWhere)
        assert isinstance(plan.condition.value, int)
        raw = tree.search(plan.condition.value)
        if raw is None:
            pairs: list[tuple[int, bytes]] = []
        else:
            pairs = [(plan.condition.value, raw)]
        return _apply_where_filter(info, pairs, plan)

    if plan.access_method == PK_RANGE_SCAN:
        assert isinstance(plan.condition, RangeWhere)
        pairs = tree.range_scan(plan.condition.low, plan.condition.high)
        return _apply_where_filter(info, pairs, plan)

    if plan.access_method == INDEX_LOOKUP:
        assert isinstance(plan.condition, EqualWhere)
        assert plan.index_name is not None
        if plan.index_name not in index_trees:
            raise SQLSyntaxError(
                f"Unknown index for INDEX_LOOKUP: {plan.index_name!r}"
            )
        idx_tree = index_trees[plan.index_name]
        low, high = index_key_range(plan.condition.value)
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
            # Hash collisions must never return wrong rows.
            if row[col_index] != plan.condition.value:
                continue
            pairs.append((pk, raw))
        return _apply_where_filter(info, pairs, plan)

    if plan.access_method == FULL_TABLE_SCAN:
        pairs = tree.range_scan(-(2**63), 2**63 - 1)
        return _apply_where_filter(info, pairs, plan)

    raise SQLSyntaxError(f"Unknown access method: {plan.access_method!r}")


def _decode_full_row(
    info: TableInfo, key: int, value: bytes
) -> tuple:
    rest = decode_row(info.non_key_types, value)
    return (key, *rest)
