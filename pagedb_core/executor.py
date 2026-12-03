"""
executor.py — run parsed SQL statements against open B+ trees.

The Database owns the catalog and open trees; this module focuses on
"given a statement and a table schema + tree, do the work."
"""

from typing import Any, Union

from pagedb_core.btree import BPlusTree
from pagedb_core.errors import (
    ColumnCountError,
    SQLSyntaxError,
    UnknownTableError,
)
from pagedb_core.parser import (
    Begin,
    Commit,
    CreateTable,
    Delete,
    EqualWhere,
    Insert,
    RangeWhere,
    Rollback,
    Select,
    Statement,
    Update,
)
from pagedb_core.rowcodec import decode_row, encode_row


# In-memory description of one table (mirrors what the catalog stores).
class TableInfo:
    def __init__(self, name: str, columns: list[tuple[str, str]], root_page: int):
        self.name = name
        self.columns = columns  # [(name, "INT"|"TEXT"), ...]
        self.root_page = root_page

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


def execute_statement(
    stmt: Statement,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    create_table_cb,
    sync_root_cb,
) -> Any:
    """
    Dispatch one statement.

    create_table_cb(CreateTable) -> None
        Database allocates a tree + writes the catalog.
    sync_root_cb(table_name)
        After inserts/deletes, persist a new root page number if it changed.
    """
    if isinstance(stmt, CreateTable):
        create_table_cb(stmt)
        return {"ok": True, "action": "create_table", "table": stmt.name}

    if isinstance(stmt, Insert):
        return _exec_insert(stmt, tables, trees, sync_root_cb)

    if isinstance(stmt, Select):
        return _exec_select(stmt, tables, trees)

    if isinstance(stmt, Delete):
        return _exec_delete(stmt, tables, trees, sync_root_cb)

    if isinstance(stmt, Update):
        return _exec_update(stmt, tables, trees, sync_root_cb)

    # BEGIN / COMMIT / ROLLBACK are handled in Database.execute so the
    # pager and catalog stay in sync.  Reaching here is a programming error.
    if isinstance(stmt, (Begin, Commit, Rollback)):
        raise SQLSyntaxError(
            f"{type(stmt).__name__} must be handled by Database.execute"
        )

    raise SQLSyntaxError(f"Unsupported statement type: {type(stmt).__name__}")


def _get_table(
    tables: dict[str, TableInfo], name: str
) -> TableInfo:
    info = tables.get(name)
    if info is None:
        raise UnknownTableError(f"Unknown table: {name!r}")
    return info


def _exec_insert(
    stmt: Insert,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]

    if len(stmt.values) != len(info.columns):
        raise ColumnCountError(
            f"Table {info.name!r} has {len(info.columns)} columns, "
            f"but INSERT gave {len(stmt.values)} values"
        )

    # Type-check each value against the schema.
    for (col_name, col_type), value in zip(info.columns, stmt.values):
        if col_type == "INT" and not isinstance(value, int):
            raise SQLSyntaxError(
                f"Column {col_name!r} is INT, got {value!r}"
            )
        if col_type == "TEXT" and not isinstance(value, str):
            raise SQLSyntaxError(
                f"Column {col_name!r} is TEXT, got {value!r}"
            )

    pk = stmt.values[0]
    assert isinstance(pk, int)
    payload = encode_row(info.non_key_types, list(stmt.values[1:]))
    tree.insert(pk, payload)
    sync_root_cb(stmt.table)

    return {"ok": True, "action": "insert", "table": stmt.table}


def _exec_select(
    stmt: Select,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
) -> dict:
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]
    columns = info.col_names

    if stmt.where is None:
        # Full table scan via a very wide range.
        pairs = tree.range_scan(-(2**63), 2**63 - 1)
        rows = [_decode_full_row(info, k, v) for k, v in pairs]
        return {"columns": columns, "rows": rows}

    if isinstance(stmt.where, EqualWhere):
        return _select_equal(info, tree, stmt.where)

    if isinstance(stmt.where, RangeWhere):
        return _select_range(info, tree, stmt.where)

    raise SQLSyntaxError("Unknown WHERE clause type")


def _exec_delete(
    stmt: Delete,
    tables: dict[str, TableInfo],
    trees: dict[str, BPlusTree],
    sync_root_cb,
) -> dict:
    """
    DELETE matching rows.

    We collect keys first, then delete them.  That way a range/full scan
    is not disturbed by pages changing under our feet mid-walk.
    """
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]

    # Snapshot matching keys before any mutation.
    keys = [k for k, _v in _collect_matching_pairs(info, tree, stmt.where)]

    deleted = 0
    for key in keys:
        if tree.delete(key):
            deleted += 1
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
) -> dict:
    """
    UPDATE matching rows' non-key columns.

    Collect matches first (same reason as DELETE), then rewrite each
    row with tree.insert (upsert).  Changing the primary key is refused.
    """
    info = _get_table(tables, stmt.table)
    tree = trees[stmt.table]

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

    # Snapshot (key, old payload) before mutating.
    pairs = _collect_matching_pairs(info, tree, stmt.where)

    updated = 0
    for key, old_payload in pairs:
        # Start from the current non-key values, then apply SET clauses.
        values = list(decode_row(info.non_key_types, old_payload))
        for col_name, new_value in stmt.assignments:
            # Non-key columns are indices 1.. in col_names; values[] is 0-based
            # over non-key columns only.
            col_index = info.col_names.index(col_name) - 1
            values[col_index] = new_value

        new_payload = encode_row(info.non_key_types, values)
        tree.insert(key, new_payload)
        sync_root_cb(stmt.table)
        updated += 1

    return {
        "ok": True,
        "action": "update",
        "table": stmt.table,
        "rowcount": updated,
    }


def _collect_matching_pairs(
    info: TableInfo,
    tree: BPlusTree,
    where: Union[EqualWhere, RangeWhere],
) -> list[tuple[int, bytes]]:
    """
    Return (key, value) pairs that satisfy WHERE — without modifying the tree.

    Same routing as SELECT: PK equality → search; PK range → range_scan;
    non-key equality → full scan + filter.
    """
    if isinstance(where, EqualWhere):
        return _pairs_equal(info, tree, where)
    if isinstance(where, RangeWhere):
        return _pairs_range(info, tree, where)
    raise SQLSyntaxError("Unknown WHERE clause type")


def _pairs_equal(
    info: TableInfo, tree: BPlusTree, where: EqualWhere
) -> list[tuple[int, bytes]]:
    if where.column == info.pk_name:
        if not isinstance(where.value, int):
            raise SQLSyntaxError(
                f"Primary key {info.pk_name!r} comparisons need an INT"
            )
        raw = tree.search(where.value)
        if raw is None:
            return []
        return [(where.value, raw)]

    if where.column not in info.col_names:
        raise SQLSyntaxError(
            f"Unknown column {where.column!r} in table {info.name!r}"
        )
    col_index = info.col_names.index(where.column)
    pairs = tree.range_scan(-(2**63), 2**63 - 1)
    matched: list[tuple[int, bytes]] = []
    for k, v in pairs:
        row = _decode_full_row(info, k, v)
        if row[col_index] == where.value:
            matched.append((k, v))
    return matched


def _pairs_range(
    info: TableInfo, tree: BPlusTree, where: RangeWhere
) -> list[tuple[int, bytes]]:
    if where.column != info.pk_name:
        raise SQLSyntaxError(
            f"Range queries must use the primary key column "
            f"{info.pk_name!r}, got {where.column!r}"
        )
    return tree.range_scan(where.low, where.high)


def _decode_full_row(
    info: TableInfo, key: int, value: bytes
) -> tuple:
    rest = decode_row(info.non_key_types, value)
    return (key, *rest)


def _select_equal(
    info: TableInfo, tree: BPlusTree, where: EqualWhere
) -> dict:
    columns = info.col_names

    # Fast path: filter on the primary key -> B+ tree search.
    if where.column == info.pk_name:
        if not isinstance(where.value, int):
            raise SQLSyntaxError(
                f"Primary key {info.pk_name!r} comparisons need an INT"
            )
        raw = tree.search(where.value)
        if raw is None:
            return {"columns": columns, "rows": []}
        row = _decode_full_row(info, where.value, raw)
        return {"columns": columns, "rows": [row]}

    # Slow path: non-key column -> scan and filter in Python.
    if where.column not in info.col_names:
        raise SQLSyntaxError(
            f"Unknown column {where.column!r} in table {info.name!r}"
        )
    col_index = info.col_names.index(where.column)
    pairs = tree.range_scan(-(2**63), 2**63 - 1)
    rows = []
    for k, v in pairs:
        row = _decode_full_row(info, k, v)
        if row[col_index] == where.value:
            rows.append(row)
    return {"columns": columns, "rows": rows}


def _select_range(
    info: TableInfo, tree: BPlusTree, where: RangeWhere
) -> dict:
    # Range queries must use the primary key so we can call range_scan.
    if where.column != info.pk_name:
        raise SQLSyntaxError(
            f"Range queries must use the primary key column "
            f"{info.pk_name!r}, got {where.column!r}"
        )
    pairs = tree.range_scan(where.low, where.high)
    rows = [_decode_full_row(info, k, v) for k, v in pairs]
    return {"columns": info.col_names, "rows": rows}
