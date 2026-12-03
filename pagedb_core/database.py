"""
database.py — public SQL front-end: Database(path).execute(sql)

On-disk layout (one file shared by all tables)
----------------------------------------------
Page 0   : Pager header (magic, page size, page count)
Page 1   : Catalog — table names, column schemas, each table's root page
Page 2+  : B+ tree nodes belonging to user tables

Each table owns its own B+ tree.  The first INT column is the key;
remaining columns are packed into the value (see rowcodec.py).
"""

import struct
from typing import Any

from pagedb_core.btree import BPlusTree
from pagedb_core.errors import DuplicateTableError, SQLSyntaxError
from pagedb_core.executor import TableInfo, execute_statement
from pagedb_core.pager import PAGE_SIZE, Pager
from pagedb_core.parser import CreateTable, Insert, parse
from pagedb_core.tokenizer import tokenize

# Catalog lives on a fixed page so we can find schemas after reopen.
CATALOG_PAGE = 1
CATALOG_MAGIC = b"PGCAT001"


class Database:
    """
    Open (or create) a database file and run simple SQL statements.
    """

    def __init__(self, path: str):
        self.path = path
        self.pager = Pager(path)
        self.tables: dict[str, TableInfo] = {}
        self.trees: dict[str, BPlusTree] = {}

        # Brand-new file: only page 0 exists.  Allocate the catalog page.
        header = self.pager.read_page(0)
        page_count = struct.unpack_from("<I", header, 12)[0]

        if page_count == 1:
            page_num = self.pager.allocate_page()
            assert page_num == CATALOG_PAGE
            self._write_catalog()
        else:
            self._load_catalog()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def execute(self, sql: str) -> Any:
        """
        Tokenize, parse, and run one SQL statement.  Return a result dict.

        INSERT and CREATE TABLE are one WAL transaction: after the statement
        finishes, we write a commit marker so recovery can redo those pages.
        """
        tokens = tokenize(sql)
        stmt = parse(tokens)
        result = execute_statement(
            stmt,
            self.tables,
            self.trees,
            create_table_cb=self._create_table,
            sync_root_cb=self._sync_root,
        )
        # SELECT (and anything read-only) does not need a commit marker.
        if isinstance(stmt, (CreateTable, Insert)):
            self.pager.commit()
        return result

    def close(self) -> None:
        """Flush and close the underlying file."""
        self.pager.close()
        self.tables.clear()
        self.trees.clear()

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

        tree = BPlusTree.create_new_tree(self.pager)
        info = TableInfo(stmt.name, list(stmt.columns), tree.root)
        self.tables[stmt.name] = info
        self.trees[stmt.name] = tree
        self._write_catalog()

    def _sync_root(self, table_name: str) -> None:
        """If a split created a new root, save it in the catalog."""
        info = self.tables[table_name]
        tree = self.trees[table_name]
        if info.root_page != tree.root:
            info.root_page = tree.root
            self._write_catalog()

    # ------------------------------------------------------------------
    # Catalog page (page 1)
    # ------------------------------------------------------------------

    def _write_catalog(self) -> None:
        """
        Serialize every table schema + root page into CATALOG_PAGE.

        Layout (packed sequentially):
            magic          8 bytes   PGCAT001
            num_tables     uint16
            for each table:
                root_page  uint32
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

        struct.pack_into("<H", buf, offset, len(self.tables))
        offset += 2

        for name, info in self.tables.items():
            name_bytes = name.encode("utf-8")
            if len(name_bytes) > 255:
                raise SQLSyntaxError(f"Table name too long: {name!r}")

            # Need enough room for this table's fixed header at least.
            needed = 4 + 1 + len(name_bytes) + 1
            if offset + needed > PAGE_SIZE:
                raise SQLSyntaxError("Catalog page is full")

            struct.pack_into("<I", buf, offset, info.root_page)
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
        """Rebuild self.tables / self.trees from the catalog page."""
        page = self.pager.read_page(CATALOG_PAGE)
        if page[:8] != CATALOG_MAGIC:
            raise SQLSyntaxError(
                f"Bad catalog magic in {self.path!r}: "
                f"expected {CATALOG_MAGIC!r}, got {page[:8]!r}"
            )

        offset = 8
        (num_tables,) = struct.unpack_from("<H", page, offset)
        offset += 2

        self.tables.clear()
        self.trees.clear()

        for _ in range(num_tables):
            (root_page,) = struct.unpack_from("<I", page, offset)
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

            info = TableInfo(name, columns, root_page)
            self.tables[name] = info
            self.trees[name] = BPlusTree.attach(self.pager, root_page)
