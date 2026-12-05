"""
database.py — public SQL front-end: Database(path).execute(sql)

On-disk layout (one file shared by all tables)
----------------------------------------------
Page 0   : Pager header (magic, page size, page count, format version)
Page 1   : Catalog — free-list head, tables, schemas, roots, row counts,
           and secondary indexes (name, table, column, root)
Page 2+  : B+ tree nodes belonging to user tables / indexes (or free pages)

Each table owns its own B+ tree.  The first INT column is the key;
remaining columns are packed into the value (see rowcodec.py).

Each secondary index is also its own B+ tree in the same file.  Index
keys pack hash31(column_value) with the row primary key (see indexutil).

One database-wide free list (head on the catalog page) is shared by every
table's and index's tree so a page freed by DELETE/merge in any tree can
be reused by any later allocate.

Transactions
------------
Outside BEGIN ... COMMIT, each INSERT / CREATE TABLE / CREATE INDEX /
DROP INDEX / DELETE / UPDATE is autocommit (one WAL commit marker per
statement).

Inside an explicit transaction, page writes go to the WAL and the
in-memory cache, but the single COMMIT marker (and one fsync) is written
only when COMMIT runs.  ROLLBACK restores pager cache, page count,
catalog (including free-list head, indexes), and B+ tree roots to the
state captured at BEGIN.

An open transaction may dirty at most MAX_TXN_DIRTY_PAGES distinct pages
(default 2,000; overridable via Database(..., max_txn_dirty_pages=...)).
Exceeding the cap auto-rolls back and raises TransactionTooLargeError.
"""

import struct
import threading
from typing import Any, Union

from pagedb_core.btree import BPlusTree, FreePageList
from pagedb_core.errors import (
    DuplicateIndexError,
    DuplicateTableError,
    NotNullError,
    SQLSyntaxError,
    TransactionError,
    TransactionTooLargeError,
    UniqueViolationError,
    UnknownIndexError,
    UnknownTableError,
)
from pagedb_core.executor import (
    IndexInfo,
    TableInfo,
    _decode_full_row,
    execute_statement,
    unique_index_name,
)
from pagedb_core.file_lock import FileLock
from pagedb_core.indexutil import (
    INDEX_PK_MAX,
    index_key_range,
    make_index_key,
    pk_from_index_key,
)
from pagedb_core.pager import MAX_TXN_DIRTY_PAGES, PAGE_SIZE, Pager
from pagedb_core.parser import (
    AlterTableAddColumn,
    Begin,
    Commit,
    CreateIndex,
    CreateTable,
    Delete,
    DropIndex,
    DropTable,
    Insert,
    LiteralValue,
    Rollback,
    Update,
    parse,
)
from pagedb_core.rowcodec import (
    decode_default_value,
    encode_default_value,
)
from pagedb_core.tokenizer import tokenize

# Catalog column type tags (format version 7+).
_TYPE_TAG = {"INT": 1, "TEXT": 2, "REAL": 3, "BOOLEAN": 4}
_TAG_TYPE = {v: k for k, v in _TYPE_TAG.items()}

# Per-column flags in the catalog.
_FLAG_NOT_NULL = 1
_FLAG_UNIQUE = 2
_FLAG_HAS_DEFAULT = 4

# Per-index flags.
_IDX_FLAG_UNIQUE = 1

# Catalog lives on a fixed page so we can find schemas after reopen.
CATALOG_PAGE = 1
CATALOG_MAGIC = b"PGCAT001"


class Database:
    """
    Open (or create) a database file and run simple SQL statements.
    """

    def __init__(
        self, path: str, max_txn_dirty_pages: int = MAX_TXN_DIRTY_PAGES
    ):
        self.path = path
        self.max_txn_dirty_pages = max_txn_dirty_pages
        # Serialize statements from multiple threads on this object.
        self._thread_lock = threading.Lock()
        # Single-writer OS lock on the companion path+"-lock" file.
        self._file_lock = FileLock(path)
        self._file_lock.acquire()

        try:
            self.pager = Pager(path, max_txn_dirty_pages=max_txn_dirty_pages)
            self.tables: dict[str, TableInfo] = {}
            self.trees: dict[str, BPlusTree] = {}
            self.indexes: dict[str, IndexInfo] = {}
            self.index_trees: dict[str, BPlusTree] = {}
            # Shared by every SQL table/index tree; head persisted in catalog.
            self.free_list = FreePageList(self.pager, head=0)

            # Catalog snapshot taken at BEGIN (restored on ROLLBACK).
            self._txn_tables: dict[str, TableInfo] | None = None
            self._txn_indexes: dict[str, IndexInfo] | None = None
            self._txn_free_head: int | None = None

            # Brand-new file: only page 0 exists.  Allocate the catalog page.
            header = self.pager.read_page(0)
            page_count = struct.unpack_from("<I", header, 12)[0]

            if page_count == 1:
                page_num = self.pager.allocate_page()
                assert page_num == CATALOG_PAGE
                self._write_catalog()
            else:
                self._load_catalog()
        except BaseException:
            # Failed open must not leave the lock held (registry + OS).
            self._file_lock.release()
            raise

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(self, sql: str) -> Any:
        """
        Tokenize, parse, and run one SQL statement.  Return a result dict.

        Autocommit: INSERT, CREATE TABLE, CREATE INDEX, DROP INDEX, DELETE,
        and UPDATE each get a WAL commit marker.  Inside BEGIN ... COMMIT,
        markers wait for COMMIT.
        """
        with self._thread_lock:
            tokens = tokenize(sql)
            stmt = parse(tokens)

            # --- transaction control statements ---
            if isinstance(stmt, Begin):
                self._begin()
                return {"ok": True, "action": "begin"}

            if isinstance(stmt, Commit):
                self._commit()
                return {"ok": True, "action": "commit"}

            if isinstance(stmt, Rollback):
                self._rollback()
                return {"ok": True, "action": "rollback"}

            # Multi-row INSERT must be atomic even in autocommit mode:
            # wrap it in an implicit transaction so a mid-statement error
            # rolls back every row from that INSERT.
            implicit_multi_insert = (
                isinstance(stmt, Insert)
                and len(stmt.rows) > 1
                and not self.pager.in_transaction
            )
            if implicit_multi_insert:
                self._begin()

            # --- data / schema statements ---
            try:
                result = execute_statement(
                    stmt,
                    self.tables,
                    self.trees,
                    create_table_cb=self._create_table,
                    sync_root_cb=self._sync_root,
                    indexes=self.indexes,
                    index_trees=self.index_trees,
                    create_index_cb=self._create_index,
                    drop_index_cb=self._drop_index,
                    drop_table_cb=self._drop_table,
                    alter_table_cb=self._alter_table_add_column,
                )
            except TransactionTooLargeError as exc:
                # Undo every change since BEGIN so the DB stays consistent.
                if self.pager.in_transaction:
                    self._rollback()
                raise TransactionTooLargeError(
                    f"Transaction too large: exceeded MAX_TXN_DIRTY_PAGES "
                    f"({self.max_txn_dirty_pages}). The transaction was "
                    f"rolled back. Commit in smaller batches to stay under "
                    f"the limit."
                ) from exc
            except Exception:
                if implicit_multi_insert and self.pager.in_transaction:
                    self._rollback()
                raise

            if implicit_multi_insert:
                self._commit()
                return result

            # Autocommit only when we are NOT inside an explicit transaction.
            if (
                isinstance(
                    stmt,
                    (
                        CreateTable,
                        CreateIndex,
                        DropIndex,
                        DropTable,
                        AlterTableAddColumn,
                        Insert,
                        Delete,
                        Update,
                    ),
                )
                and not self.pager.in_transaction
            ):
                self.pager.commit()
            return result

    def close(self) -> None:
        """Flush and close the underlying file; release the writer lock."""
        with self._thread_lock:
            if getattr(self, "pager", None) is not None:
                self.pager.close()
                self.pager = None  # type: ignore[assignment]
            self.tables.clear()
            self.trees.clear()
            self.indexes.clear()
            self.index_trees.clear()
            self._txn_tables = None
            self._txn_indexes = None
            self._txn_free_head = None
            if getattr(self, "_file_lock", None) is not None:
                self._file_lock.release()

    def export_tree(self, table_name: str) -> dict:
        """
        Return the B+ tree structure for `table_name` (read-only).

        Raises UnknownTableError if the table is not in the catalog.
        """
        with self._thread_lock:
            tree = self.trees.get(table_name)
            if tree is None:
                raise UnknownTableError(f"Unknown table: {table_name!r}")
            return tree.export_structure()

    def index_lookup(
        self, index_name: str, value: Union[int, str]
    ) -> list[int]:
        """
        Return candidate primary keys for `value` from a secondary index.

        Scans the index key range for hash31(value), then returns the PK
        half of each packed key.  The caller must verify the real row
        column (hash collisions are possible).
        """
        with self._thread_lock:
            idx = self.indexes.get(index_name)
            if idx is None:
                raise UnknownIndexError(f"Unknown index: {index_name!r}")
            tree = self.index_trees[index_name]
            low, high = index_key_range(value)
            pairs = tree.range_scan(low, high)
            return [pk_from_index_key(k) for k, _v in pairs]

    # ------------------------------------------------------------------
    # BEGIN / COMMIT / ROLLBACK
    # ------------------------------------------------------------------

    def _begin(self) -> None:
        """Start an explicit transaction; nested BEGIN is an error."""
        if self.pager.in_transaction:
            raise TransactionError(
                "Already in a transaction (nested BEGIN is not supported)"
            )
        # Snapshot catalog so ROLLBACK can restore table list + roots,
        # indexes, row counts (planner estimates), and free-list head.
        self._txn_tables = {
            name: self._clone_table_info(info)
            for name, info in self.tables.items()
        }
        self._txn_indexes = {
            name: IndexInfo(
                info.name,
                info.table,
                info.column,
                info.root_page,
                is_unique=info.is_unique,
            )
            for name, info in self.indexes.items()
        }
        self._txn_free_head = self.free_list.head
        self.pager.begin_transaction()

    def _commit(self) -> None:
        """Durable COMMIT: one WAL fsync for the whole batch."""
        if not self.pager.in_transaction:
            raise TransactionError("No transaction in progress (COMMIT without BEGIN)")
        self.pager.commit_transaction()
        self._txn_tables = None
        self._txn_indexes = None
        self._txn_free_head = None

    def _rollback(self) -> None:
        """
        Undo everything since BEGIN.

        1. Restore pager cache + page_count + truncate WAL.
        2. Restore catalog (tables / indexes / trees / free-list head).
        """
        if not self.pager.in_transaction:
            raise TransactionError(
                "No transaction in progress (ROLLBACK without BEGIN)"
            )
        self.pager.rollback_transaction()
        self._restore_catalog_snapshot()
        self._txn_tables = None
        self._txn_indexes = None
        self._txn_free_head = None

    def _restore_catalog_snapshot(self) -> None:
        """Rebuild tables / indexes / trees / free_list from the BEGIN snapshot."""
        assert self._txn_tables is not None
        assert self._txn_indexes is not None
        assert self._txn_free_head is not None
        self.free_list.head = self._txn_free_head
        self.tables.clear()
        self.trees.clear()
        for name, info in self._txn_tables.items():
            restored = self._clone_table_info(info)
            self.tables[name] = restored
            # Re-attach trees at the old root so in-memory roots match disk.
            self.trees[name] = BPlusTree.attach(
                self.pager, restored.root_page, free_list=self.free_list
            )
        self.indexes.clear()
        self.index_trees.clear()
        for name, info in self._txn_indexes.items():
            restored_idx = IndexInfo(
                info.name,
                info.table,
                info.column,
                info.root_page,
                is_unique=info.is_unique,
            )
            self.indexes[name] = restored_idx
            self.index_trees[name] = BPlusTree.attach(
                self.pager, restored_idx.root_page, free_list=self.free_list
            )

    @staticmethod
    def _clone_table_info(info: TableInfo) -> TableInfo:
        return TableInfo(
            info.name,
            list(info.columns),
            info.root_page,
            info.row_count,
            schema_version=info.schema_version,
            not_null=set(info.not_null),
            unique_cols=set(info.unique_cols),
            defaults=dict(info.defaults),
        )

    # ------------------------------------------------------------------
    # CREATE TABLE / CREATE INDEX / DROP INDEX
    # ------------------------------------------------------------------

    def _create_table(self, stmt: CreateTable) -> None:
        if stmt.name in self.tables:
            raise DuplicateTableError(
                f"Table {stmt.name!r} already exists"
            )
        if not stmt.columns:
            raise SQLSyntaxError("CREATE TABLE needs at least one column")
        if stmt.columns[0].col_type != "INT":
            raise SQLSyntaxError(
                "First column must be INT (it is the primary key)"
            )

        columns = [(c.name, c.col_type) for c in stmt.columns]
        not_null = {c.name for c in stmt.columns if c.not_null}
        not_null.add(stmt.columns[0].name)
        unique_cols = {
            c.name
            for c in stmt.columns
            if c.unique and c.name != stmt.columns[0].name
        }
        defaults: dict[str, LiteralValue] = {
            c.name: c.default for c in stmt.columns if c.has_default
        }

        tree = BPlusTree.create_new_tree(self.pager, free_list=self.free_list)
        info = TableInfo(
            stmt.name,
            columns,
            tree.root,
            row_count=0,
            schema_version=1,
            not_null=not_null,
            unique_cols=unique_cols,
            defaults=defaults,
        )
        self.tables[stmt.name] = info
        self.trees[stmt.name] = tree

        # UNIQUE columns get an automatic secondary index.
        for col in stmt.columns:
            if col.unique and col.name != stmt.columns[0].name:
                self._create_unique_index(stmt.name, col.name)

        self._write_catalog()

    def _create_unique_index(self, table: str, column: str) -> None:
        name = unique_index_name(table, column)
        if name in self.indexes:
            raise DuplicateIndexError(
                f"Cannot create UNIQUE index {name!r}: name already exists"
            )
        self._build_index(
            name=name,
            table=table,
            column=column,
            is_unique=True,
        )

    def _build_index(
        self,
        name: str,
        table: str,
        column: str,
        is_unique: bool,
    ) -> None:
        info = self.tables[table]
        table_tree = self.trees[table]
        for pk, _payload in table_tree.range_scan(-(2**63), 2**63 - 1):
            if pk < 0 or pk > INDEX_PK_MAX:
                raise SQLSyntaxError(
                    f"Cannot create index {name!r}: table {table!r} "
                    f"has primary key {pk} outside 0..{INDEX_PK_MAX} "
                    f"(required when using secondary indexes)"
                )

        idx_tree = BPlusTree.create_new_tree(
            self.pager, free_list=self.free_list
        )
        col_index = info.col_names.index(column)
        seen: dict[LiteralValue, int] = {}
        for pk, payload in table_tree.range_scan(-(2**63), 2**63 - 1):
            full = _decode_full_row(info, pk, payload)
            value = full[col_index]
            if value is None:
                continue
            if is_unique:
                if value in seen:
                    raise UniqueViolationError(
                        f"UNIQUE constraint failed on column {column!r} "
                        f"of table {table!r}: value {value!r} already exists"
                    )
                seen[value] = pk
            idx_tree.insert(make_index_key(value, pk), b"")

        idx_info = IndexInfo(
            name, table, column, idx_tree.root, is_unique=is_unique
        )
        self.indexes[name] = idx_info
        self.index_trees[name] = idx_tree

    def _create_index(self, stmt: CreateIndex) -> None:
        if stmt.name in self.indexes:
            raise DuplicateIndexError(
                f"Index {stmt.name!r} already exists"
            )
        info = self.tables.get(stmt.table)
        if info is None:
            raise UnknownTableError(f"Unknown table: {stmt.table!r}")
        if stmt.column not in info.col_names:
            raise SQLSyntaxError(
                f"Unknown column {stmt.column!r} in table {stmt.table!r}"
            )
        if stmt.column == info.pk_name:
            raise SQLSyntaxError(
                f"Cannot create a secondary index on the primary key "
                f"column {stmt.column!r}"
            )

        self._build_index(
            name=stmt.name,
            table=stmt.table,
            column=stmt.column,
            is_unique=False,
        )
        self._write_catalog()

    def _drop_index(self, stmt: DropIndex) -> None:
        idx = self.indexes.get(stmt.name)
        if idx is None:
            raise UnknownIndexError(f"Unknown index: {stmt.name!r}")
        if idx.is_unique:
            raise SQLSyntaxError(
                f"Cannot DROP INDEX {stmt.name!r}: it enforces a UNIQUE "
                f"constraint (use DROP TABLE to remove the table)"
            )
        tree = self.index_trees[stmt.name]
        tree.free_entire_tree()
        del self.indexes[stmt.name]
        del self.index_trees[stmt.name]
        self._write_catalog()

    def _drop_table(self, stmt: DropTable) -> None:
        info = self.tables.get(stmt.name)
        if info is None:
            raise UnknownTableError(f"Unknown table: {stmt.name!r}")

        # Free every secondary index on this table first (including UNIQUE).
        for idx_name in list(self.indexes.keys()):
            idx = self.indexes[idx_name]
            if idx.table != stmt.name:
                continue
            self.index_trees[idx_name].free_entire_tree()
            del self.indexes[idx_name]
            del self.index_trees[idx_name]

        self.trees[stmt.name].free_entire_tree()
        del self.tables[stmt.name]
        del self.trees[stmt.name]
        self._write_catalog()

    def _alter_table_add_column(self, stmt: AlterTableAddColumn) -> None:
        info = self.tables.get(stmt.table)
        if info is None:
            raise UnknownTableError(f"Unknown table: {stmt.table!r}")
        col = stmt.column
        if col.name in info.col_names:
            raise SQLSyntaxError(
                f"Column {col.name!r} already exists in table {stmt.table!r}"
            )

        # NOT NULL without DEFAULT cannot fill existing rows.
        if col.not_null and not col.has_default and info.row_count > 0:
            raise NotNullError(
                f"Cannot ADD COLUMN {col.name!r} NOT NULL without DEFAULT "
                f"when table {stmt.table!r} already has rows"
            )

        # UNIQUE with a constant DEFAULT would collide across existing rows.
        if col.unique and info.row_count > 1:
            fill = col.default if col.has_default else None
            if fill is not None:
                raise UniqueViolationError(
                    f"Cannot ADD COLUMN {col.name!r} UNIQUE with DEFAULT "
                    f"{fill!r}: table {stmt.table!r} already has "
                    f"{info.row_count} rows"
                )

        info.columns.append((col.name, col.col_type))
        if col.not_null:
            info.not_null.add(col.name)
        if col.has_default:
            info.defaults[col.name] = col.default
        if col.unique:
            info.unique_cols.add(col.name)
            self._create_unique_index(stmt.table, col.name)

        info.schema_version += 1
        self._write_catalog()

    def _sync_root(self, table_name: str) -> None:
        """
        Persist catalog fields after a mutation.

        Updates table and index root page numbers if a split/merge moved
        them, and always rewrites the catalog so row_count and the shared
        free-list head stay durable too.
        """
        info = self.tables[table_name]
        tree = self.trees[table_name]
        info.root_page = tree.root
        for idx_name, idx in self.indexes.items():
            self.indexes[idx_name].root_page = self.index_trees[idx_name].root
        self._write_catalog()

    # ------------------------------------------------------------------
    # Catalog page (page 1)
    # ------------------------------------------------------------------

    def _write_catalog(self) -> None:
        """
        Serialize free-list head + every table schema + indexes into CATALOG_PAGE.

        Layout (packed sequentially, format version 7+):
            magic           8 bytes   PGCAT001
            free_list_head  uint32    (0 = none)
            num_tables      uint16
            for each table:
                root_page       uint32
                row_count       uint32
                schema_version  uint32
                name_len        uint8
                name            bytes
                num_cols        uint8
                for each column:
                    name_len    uint8
                    name        bytes
                    type        uint8   (1=INT, 2=TEXT, 3=REAL, 4=BOOLEAN)
                    flags       uint8   (NOT NULL / UNIQUE / HAS_DEFAULT)
                    [if HAS_DEFAULT: def_len uint16 + default bytes]
            num_indexes     uint16
            for each index:
                root_page   uint32
                flags       uint8   (bit0 = UNIQUE constraint index)
                name_len    uint8
                name        bytes
                table_len   uint8
                table       bytes
                column_len  uint8
                column      bytes
        """
        buf = bytearray(PAGE_SIZE)
        offset = 0

        buf[offset : offset + 8] = CATALOG_MAGIC
        offset += 8

        struct.pack_into("<I", buf, offset, self.free_list.head)
        offset += 4

        struct.pack_into("<H", buf, offset, len(self.tables))
        offset += 2

        for name, info in self.tables.items():
            name_bytes = name.encode("utf-8")
            if len(name_bytes) > 255:
                raise SQLSyntaxError(f"Table name too long: {name!r}")

            needed = 4 + 4 + 4 + 1 + len(name_bytes) + 1
            if offset + needed > PAGE_SIZE:
                raise SQLSyntaxError("Catalog page is full")

            struct.pack_into("<I", buf, offset, info.root_page)
            offset += 4
            struct.pack_into("<I", buf, offset, info.row_count)
            offset += 4
            struct.pack_into("<I", buf, offset, info.schema_version)
            offset += 4
            buf[offset] = len(name_bytes)
            offset += 1
            buf[offset : offset + len(name_bytes)] = name_bytes
            offset += len(name_bytes)

            buf[offset] = len(info.columns)
            offset += 1

            for col_name, col_type in info.columns:
                col_bytes = col_name.encode("utf-8")
                if len(col_bytes) > 255:
                    raise SQLSyntaxError(
                        f"Column name too long: {col_name!r}"
                    )
                flags = 0
                if col_name in info.not_null:
                    flags |= _FLAG_NOT_NULL
                if col_name in info.unique_cols:
                    flags |= _FLAG_UNIQUE
                default_bytes = b""
                if col_name in info.defaults:
                    flags |= _FLAG_HAS_DEFAULT
                    default_bytes = encode_default_value(
                        col_type, info.defaults[col_name]
                    )
                if offset + 1 + len(col_bytes) + 1 + 1 + (
                    2 + len(default_bytes) if default_bytes or (flags & _FLAG_HAS_DEFAULT) else 0
                ) > PAGE_SIZE:
                    raise SQLSyntaxError("Catalog page is full")
                buf[offset] = len(col_bytes)
                offset += 1
                buf[offset : offset + len(col_bytes)] = col_bytes
                offset += len(col_bytes)
                type_tag = _TYPE_TAG.get(col_type)
                if type_tag is None:
                    raise SQLSyntaxError(f"Unknown column type {col_type!r}")
                buf[offset] = type_tag
                offset += 1
                buf[offset] = flags
                offset += 1
                if flags & _FLAG_HAS_DEFAULT:
                    if len(default_bytes) > 65535:
                        raise SQLSyntaxError("DEFAULT value too long")
                    struct.pack_into("<H", buf, offset, len(default_bytes))
                    offset += 2
                    buf[offset : offset + len(default_bytes)] = default_bytes
                    offset += len(default_bytes)

        if offset + 2 > PAGE_SIZE:
            raise SQLSyntaxError("Catalog page is full")
        struct.pack_into("<H", buf, offset, len(self.indexes))
        offset += 2

        for name, info in self.indexes.items():
            name_bytes = name.encode("utf-8")
            table_bytes = info.table.encode("utf-8")
            col_bytes = info.column.encode("utf-8")
            for label, raw in (
                ("Index", name_bytes),
                ("Table", table_bytes),
                ("Column", col_bytes),
            ):
                if len(raw) > 255:
                    raise SQLSyntaxError(f"{label} name too long")
            needed = (
                4
                + 1
                + 1
                + len(name_bytes)
                + 1
                + len(table_bytes)
                + 1
                + len(col_bytes)
            )
            if offset + needed > PAGE_SIZE:
                raise SQLSyntaxError("Catalog page is full")

            struct.pack_into("<I", buf, offset, info.root_page)
            offset += 4
            buf[offset] = _IDX_FLAG_UNIQUE if info.is_unique else 0
            offset += 1
            buf[offset] = len(name_bytes)
            offset += 1
            buf[offset : offset + len(name_bytes)] = name_bytes
            offset += len(name_bytes)
            buf[offset] = len(table_bytes)
            offset += 1
            buf[offset : offset + len(table_bytes)] = table_bytes
            offset += len(table_bytes)
            buf[offset] = len(col_bytes)
            offset += 1
            buf[offset : offset + len(col_bytes)] = col_bytes
            offset += len(col_bytes)

        self.pager.write_page(CATALOG_PAGE, bytes(buf))

    def _load_catalog(self) -> None:
        """Rebuild free_list / tables / indexes / trees from the catalog page."""
        page = self.pager.read_page(CATALOG_PAGE)
        if page[:8] != CATALOG_MAGIC:
            raise SQLSyntaxError(
                f"Bad catalog magic in {self.path!r}: "
                f"expected {CATALOG_MAGIC!r}, got {page[:8]!r}"
            )

        offset = 8
        (free_head,) = struct.unpack_from("<I", page, offset)
        offset += 4
        self.free_list.head = free_head

        (num_tables,) = struct.unpack_from("<H", page, offset)
        offset += 2

        self.tables.clear()
        self.trees.clear()

        for _ in range(num_tables):
            (root_page,) = struct.unpack_from("<I", page, offset)
            offset += 4
            (row_count,) = struct.unpack_from("<I", page, offset)
            offset += 4
            (schema_version,) = struct.unpack_from("<I", page, offset)
            offset += 4

            name_len = page[offset]
            offset += 1
            name = page[offset : offset + name_len].decode("utf-8")
            offset += name_len

            num_cols = page[offset]
            offset += 1
            columns: list[tuple[str, str]] = []
            not_null: set[str] = set()
            unique_cols: set[str] = set()
            defaults: dict[str, LiteralValue] = {}
            for _ in range(num_cols):
                col_len = page[offset]
                offset += 1
                col_name = page[offset : offset + col_len].decode("utf-8")
                offset += col_len
                type_tag = page[offset]
                offset += 1
                col_type = _TAG_TYPE.get(type_tag)
                if col_type is None:
                    raise SQLSyntaxError(
                        f"Unknown column type tag {type_tag} in catalog"
                    )
                flags = page[offset]
                offset += 1
                columns.append((col_name, col_type))
                if flags & _FLAG_NOT_NULL:
                    not_null.add(col_name)
                if flags & _FLAG_UNIQUE:
                    unique_cols.add(col_name)
                if flags & _FLAG_HAS_DEFAULT:
                    (def_len,) = struct.unpack_from("<H", page, offset)
                    offset += 2
                    raw = page[offset : offset + def_len]
                    offset += def_len
                    defaults[col_name] = decode_default_value(col_type, raw)

            info = TableInfo(
                name,
                columns,
                root_page,
                row_count,
                schema_version=schema_version,
                not_null=not_null,
                unique_cols=unique_cols,
                defaults=defaults,
            )
            self.tables[name] = info
            self.trees[name] = BPlusTree.attach(
                self.pager, root_page, free_list=self.free_list
            )

        (num_indexes,) = struct.unpack_from("<H", page, offset)
        offset += 2

        self.indexes.clear()
        self.index_trees.clear()

        for _ in range(num_indexes):
            (root_page,) = struct.unpack_from("<I", page, offset)
            offset += 4
            flags = page[offset]
            offset += 1

            name_len = page[offset]
            offset += 1
            name = page[offset : offset + name_len].decode("utf-8")
            offset += name_len

            table_len = page[offset]
            offset += 1
            table = page[offset : offset + table_len].decode("utf-8")
            offset += table_len

            col_len = page[offset]
            offset += 1
            column = page[offset : offset + col_len].decode("utf-8")
            offset += col_len

            idx = IndexInfo(
                name,
                table,
                column,
                root_page,
                is_unique=bool(flags & _IDX_FLAG_UNIQUE),
            )
            self.indexes[name] = idx
            self.index_trees[name] = BPlusTree.attach(
                self.pager, root_page, free_list=self.free_list
            )
