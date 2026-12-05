"""
database.py — public SQL front-end: Database(path).execute(sql)

On-disk layout (one file shared by all tables)
----------------------------------------------
Page 0   : Pager header (magic, page size, page count, format version)
Page 1   : Catalog — free-list head, table names, schemas, roots, row counts
Page 2+  : B+ tree nodes belonging to user tables (or free-list pages)

Each table owns its own B+ tree.  The first INT column is the key;
remaining columns are packed into the value (see rowcodec.py).

One database-wide free list (head on the catalog page) is shared by every
table's tree so a page freed by DELETE/merge in any table can be reused
by any later allocate.

Transactions
------------
Outside BEGIN ... COMMIT, each INSERT / CREATE TABLE / DELETE / UPDATE
is autocommit (one WAL commit marker per statement).

Inside an explicit transaction, page writes go to the WAL and the
in-memory cache, but the single COMMIT marker (and one fsync) is written
only when COMMIT runs.  ROLLBACK restores pager cache, page count,
catalog (including free-list head), and B+ tree roots to the state
captured at BEGIN.

An open transaction may dirty at most MAX_TXN_DIRTY_PAGES distinct pages
(default 2,000; overridable via Database(..., max_txn_dirty_pages=...)).
Exceeding the cap auto-rolls back and raises TransactionTooLargeError.
"""

import struct
import threading
from typing import Any

from pagedb_core.btree import BPlusTree, FreePageList
from pagedb_core.errors import (
    DuplicateTableError,
    SQLSyntaxError,
    TransactionError,
    TransactionTooLargeError,
    UnknownTableError,
)
from pagedb_core.executor import TableInfo, execute_statement
from pagedb_core.file_lock import FileLock
from pagedb_core.pager import MAX_TXN_DIRTY_PAGES, PAGE_SIZE, Pager
from pagedb_core.parser import (
    Begin,
    Commit,
    CreateTable,
    Delete,
    Insert,
    Rollback,
    Update,
    parse,
)
from pagedb_core.tokenizer import tokenize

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
            # Shared by every SQL table tree; head persisted in the catalog.
            self.free_list = FreePageList(self.pager, head=0)

            # Catalog snapshot taken at BEGIN (restored on ROLLBACK).
            self._txn_tables: dict[str, TableInfo] | None = None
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

        Autocommit: INSERT, CREATE TABLE, DELETE, and UPDATE each get a
        WAL commit marker.  Inside BEGIN ... COMMIT, markers wait for COMMIT.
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

            # --- data / schema statements ---
            try:
                result = execute_statement(
                    stmt,
                    self.tables,
                    self.trees,
                    create_table_cb=self._create_table,
                    sync_root_cb=self._sync_root,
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
            # Autocommit only when we are NOT inside an explicit transaction.
            if (
                isinstance(stmt, (CreateTable, Insert, Delete, Update))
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
            self._txn_tables = None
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
        # row counts (planner estimates), and the shared free-list head.
        self._txn_tables = {
            name: TableInfo(
                info.name,
                list(info.columns),
                info.root_page,
                info.row_count,
            )
            for name, info in self.tables.items()
        }
        self._txn_free_head = self.free_list.head
        self.pager.begin_transaction()

    def _commit(self) -> None:
        """Durable COMMIT: one WAL fsync for the whole batch."""
        if not self.pager.in_transaction:
            raise TransactionError("No transaction in progress (COMMIT without BEGIN)")
        self.pager.commit_transaction()
        self._txn_tables = None
        self._txn_free_head = None

    def _rollback(self) -> None:
        """
        Undo everything since BEGIN.

        1. Restore pager cache + page_count + truncate WAL.
        2. Restore catalog (tables / trees / free-list head) from BEGIN.
        """
        if not self.pager.in_transaction:
            raise TransactionError(
                "No transaction in progress (ROLLBACK without BEGIN)"
            )
        self.pager.rollback_transaction()
        self._restore_catalog_snapshot()
        self._txn_tables = None
        self._txn_free_head = None

    def _restore_catalog_snapshot(self) -> None:
        """Rebuild self.tables / self.trees / free_list from the BEGIN snapshot."""
        assert self._txn_tables is not None
        assert self._txn_free_head is not None
        self.free_list.head = self._txn_free_head
        self.tables.clear()
        self.trees.clear()
        for name, info in self._txn_tables.items():
            restored = TableInfo(
                info.name,
                list(info.columns),
                info.root_page,
                info.row_count,
            )
            self.tables[name] = restored
            # Re-attach trees at the old root so in-memory roots match disk.
            self.trees[name] = BPlusTree.attach(
                self.pager, restored.root_page, free_list=self.free_list
            )

    # ------------------------------------------------------------------
    # CREATE TABLE
    # ------------------------------------------------------------------

    def _create_table(self, stmt: CreateTable) -> None:
        if stmt.name in self.tables:
            raise DuplicateTableError(
                f"Table {stmt.name!r} already exists"
            )
        if not stmt.columns:
            raise SQLSyntaxError("CREATE TABLE needs at least one column")
        if stmt.columns[0][1] != "INT":
            raise SQLSyntaxError(
                "First column must be INT (it is the primary key)"
            )

        tree = BPlusTree.create_new_tree(self.pager, free_list=self.free_list)
        info = TableInfo(
            stmt.name, list(stmt.columns), tree.root, row_count=0
        )
        self.tables[stmt.name] = info
        self.trees[stmt.name] = tree
        self._write_catalog()

    def _sync_root(self, table_name: str) -> None:
        """
        Persist catalog fields after a mutation.

        Updates the root page number if a split/merge moved it, and always
        rewrites the catalog so row_count and the shared free-list head
        stay durable too.
        """
        info = self.tables[table_name]
        tree = self.trees[table_name]
        info.root_page = tree.root
        self._write_catalog()

    # ------------------------------------------------------------------
    # Catalog page (page 1)
    # ------------------------------------------------------------------

    def _write_catalog(self) -> None:
        """
        Serialize free-list head + every table schema into CATALOG_PAGE.

        Layout (packed sequentially, format version 5+):
            magic           8 bytes   PGCAT001
            free_list_head  uint32    (0 = none)
            num_tables      uint16
            for each table:
                root_page  uint32
                row_count  uint32
                name_len   uint8
                name       bytes
                num_cols   uint8
                for each column:
                    name_len  uint8
                    name      bytes
                    type      uint8   (1=INT, 2=TEXT)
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

            # Need enough room for this table's fixed header at least.
            needed = 4 + 4 + 1 + len(name_bytes) + 1
            if offset + needed > PAGE_SIZE:
                raise SQLSyntaxError("Catalog page is full")

            struct.pack_into("<I", buf, offset, info.root_page)
            offset += 4
            struct.pack_into("<I", buf, offset, info.row_count)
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
                if offset + 1 + len(col_bytes) + 1 > PAGE_SIZE:
                    raise SQLSyntaxError("Catalog page is full")
                buf[offset] = len(col_bytes)
                offset += 1
                buf[offset : offset + len(col_bytes)] = col_bytes
                offset += len(col_bytes)
                type_tag = 1 if col_type == "INT" else 2
                buf[offset] = type_tag
                offset += 1

        self.pager.write_page(CATALOG_PAGE, bytes(buf))

    def _load_catalog(self) -> None:
        """Rebuild free_list / self.tables / self.trees from the catalog page."""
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

            name_len = page[offset]
            offset += 1
            name = page[offset : offset + name_len].decode("utf-8")
            offset += name_len

            num_cols = page[offset]
            offset += 1
            columns: list[tuple[str, str]] = []
            for _ in range(num_cols):
                col_len = page[offset]
                offset += 1
                col_name = page[offset : offset + col_len].decode("utf-8")
                offset += col_len
                type_tag = page[offset]
                offset += 1
                col_type = "INT" if type_tag == 1 else "TEXT"
                columns.append((col_name, col_type))

            info = TableInfo(name, columns, root_page, row_count)
            self.tables[name] = info
            self.trees[name] = BPlusTree.attach(
                self.pager, root_page, free_list=self.free_list
            )
