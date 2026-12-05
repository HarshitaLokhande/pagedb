"""Read and write fixed-size pages; WAL-aware durability."""

import os
import struct

from pagedb_core.errors import TransactionTooLargeError
from pagedb_core.wal import Wal, wal_path_for

PAGE_SIZE = 4096

# Cap on distinct dirty pages per explicit transaction (overridable).
MAX_TXN_DIRTY_PAGES = 2000

MAGIC = b"PAGEDB01"

# Bumped when on-disk layout changes incompatibly. Version 0 unsupported.
FORMAT_VERSION = 7

# Page-0 header: magic, page_size, page_count, format_version (little-endian).
HEADER_FORMAT = "<8sIII"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 20 bytes


class Pager:
    """
    Manages a database file as a sequence of fixed-size pages.

    Public methods
    --------------
    __init__(path)              open or create the file (runs WAL recovery)
    read_page(n)                return the bytes of page n
    write_page(n, data)         store exactly PAGE_SIZE bytes on page n
    allocate_page()             grow the file by one page; return its number
    commit()                    write a WAL commit marker (autocommit unit)
    begin_transaction()         start an explicit multi-statement transaction
    commit_transaction()        durable COMMIT for an explicit transaction
    rollback_transaction()      undo page/cache/WAL changes since BEGIN
    in_transaction              True while inside BEGIN ... COMMIT/ROLLBACK
    close()                     flush and close the underlying file
    """

    def __init__(
        self, path: str, max_txn_dirty_pages: int = MAX_TXN_DIRTY_PAGES
    ):
        """
        Open an existing database file, or create a brand-new one.

        Parameters
        ----------
        path : str
            Filesystem path to the .db file.
        max_txn_dirty_pages : int
            Cap on distinct dirty pages inside one explicit transaction.
        """
        self.path = path
        if max_txn_dirty_pages < 1:
            raise ValueError("max_txn_dirty_pages must be >= 1")
        self.max_txn_dirty_pages = max_txn_dirty_pages

        # page_number -> bytes; write-through outside txn, deferred inside.
        self._cache: dict[int, bytes] = {}

        self._wal = Wal(wal_path_for(path))

        self._in_transaction = False
        self._dirty: set[int] = set()  # pages changed since BEGIN
        self._txn_wal_pos = 0  # WAL file size at BEGIN (rollback bookmark)
        self._txn_cache_snapshot: dict[int, bytes] = {}
        self._txn_page_count = 0

        if os.path.exists(path):
            self._file = open(path, "r+b")  # read + write, binary
            # Main file may be shorter than a header after lost writes;
            # recover from WAL before reading the header.
            self._file.seek(0, os.SEEK_END)
            main_size = self._file.tell()
            self._file.seek(0)
            if main_size < HEADER_SIZE:
                self._page_count = 1  # provisional; page-0 redo fixes this
                self._recover()
                self._load_header()
            else:
                self._load_header()
                self._recover()
        else:
            self._file = open(path, "w+b")  # create, then read + write
            self._page_count = 1  # only the header page exists so far
            self._write_header()

    def _build_header_page(self) -> bytes:
        """Pack magic, page size, page count, and format version into a page."""
        header = struct.pack(
            HEADER_FORMAT, MAGIC, PAGE_SIZE, self._page_count, FORMAT_VERSION
        )
        return header + b"\x00" * (PAGE_SIZE - HEADER_SIZE)

    def _write_header(self) -> None:
        """Write (or rewrite) the header page via the normal WAL path."""
        self._write_page_internal(0, self._build_header_page(), use_wal=True)

    def _load_header(self) -> None:
        """Read page 0 from disk and restore the page count."""
        self._file.seek(0)
        raw = self._file.read(PAGE_SIZE)

        if len(raw) < HEADER_SIZE:
            raise ValueError(f"File '{self.path}' is too short to be a valid database")

        magic, page_size, page_count, format_version = struct.unpack_from(
            HEADER_FORMAT, raw
        )

        if magic != MAGIC:
            raise ValueError(
                f"Bad magic in '{self.path}': expected {MAGIC!r}, got {magic!r}"
            )
        if page_size != PAGE_SIZE:
            raise ValueError(
                f"Unexpected page size in '{self.path}': "
                f"expected {PAGE_SIZE}, got {page_size}"
            )
        if format_version != FORMAT_VERSION:
            raise ValueError(
                f"unsupported file format version: "
                f"got {format_version}, expected {FORMAT_VERSION}"
            )

        self._page_count = page_count
        # Pad short files to a full page before caching the header.
        if len(raw) < PAGE_SIZE:
            raw = raw + b"\x00" * (PAGE_SIZE - len(raw))
        self._cache[0] = raw

    def _write_page_internal(
        self, n: int, data: bytes, *, use_wal: bool
    ) -> None:
        """
        Persist one page.

        Autocommit (not in a transaction):
          WAL append + fsync, then write the main file (write-through).

        Inside an explicit transaction:
          WAL append *without* fsync, update the cache only.  The main
          file and the single batch fsync happen on COMMIT.  That way a
          crash before COMMIT leaves the main file untouched, and recovery
          discards the WAL pages (no commit marker).
        """
        data = bytes(data)

        if self._in_transaction:
            # Cap distinct dirty pages; rewriting an already-dirty page is free.
            if (
                n not in self._dirty
                and len(self._dirty) >= self.max_txn_dirty_pages
            ):
                raise TransactionTooLargeError(
                    f"Transaction too large: would exceed MAX_TXN_DIRTY_PAGES "
                    f"({self.max_txn_dirty_pages}). Commit in smaller batches."
                )

        if use_wal:
            # fsync per page outside txn; batch at COMMIT inside.
            self._wal.append_page(n, data, sync=not self._in_transaction)

        self._cache[n] = data

        if self._in_transaction:
            self._dirty.add(n)
        else:
            self._file.seek(n * PAGE_SIZE)
            self._file.write(data)
            self._file.flush()

    def _recover(self) -> None:
        """
        Re-apply committed WAL pages to the main file, then clear the WAL.

        Uncommitted page records and bad-checksum frames are already
        filtered out inside Wal.committed_pages().
        """
        pages = self._wal.committed_pages()
        for page_num, data in pages:
            if page_num == 0 and len(data) >= HEADER_SIZE:
                magic, page_size, page_count, format_version = struct.unpack_from(
                    HEADER_FORMAT, data
                )
                if (
                    magic == MAGIC
                    and page_size == PAGE_SIZE
                    and format_version == FORMAT_VERSION
                ):
                    self._page_count = max(self._page_count, page_count)

            # Redo may extend past the current main-file length.
            if page_num >= self._page_count:
                self._page_count = page_num + 1

            self._write_page_internal(page_num, data, use_wal=False)

        # Checkpoint once redo is durable in the main file.
        self._wal.checkpoint()
        if 0 in self._cache:
            _m, _ps, page_count, _ver = struct.unpack_from(
                HEADER_FORMAT, self._cache[0]
            )
            self._page_count = page_count

    def commit(self) -> None:
        """
        Mark the current WAL records as one durable transaction.

        Database.execute() calls this after INSERT / CREATE TABLE when
        *not* inside an explicit BEGIN ... COMMIT block (autocommit).
        """
        self._wal.commit()

    @property
    def in_transaction(self) -> bool:
        """True between BEGIN and COMMIT/ROLLBACK."""
        return self._in_transaction

    def begin_transaction(self) -> None:
        """
        Snapshot cache + page_count and remember the WAL end offset.

        From here until COMMIT/ROLLBACK, page writes stay in the cache
        (and the WAL) but do not touch the main database file yet.
        """
        self._in_transaction = True
        self._dirty = set()
        # Deep-copy so ROLLBACK can restore exact page images.
        self._txn_cache_snapshot = {
            page_num: bytes(data) for page_num, data in self._cache.items()
        }
        self._txn_page_count = self._page_count
        self._txn_wal_pos = self._wal.tell()

    def commit_transaction(self) -> None:
        """
        Make the open transaction durable.

        1. Append one COMMIT marker and fsync the WAL once (whole batch).
        2. Write every dirty page into the main database file.
        """
        # One fsync for all page records since BEGIN plus the commit marker.
        self._wal.commit()

        # Test hook: PAGEDB_CRASH_AT=after_wal_commit exits after durable
        # COMMIT marker but before main-file flush.
        if os.environ.get("PAGEDB_CRASH_AT") == "after_wal_commit":
            os._exit(1)

        for page_num in sorted(self._dirty):
            data = self._cache[page_num]
            self._file.seek(page_num * PAGE_SIZE)
            self._file.write(data)
        self._file.flush()

        self._dirty.clear()
        self._txn_cache_snapshot.clear()
        self._in_transaction = False

    def rollback_transaction(self) -> None:
        """
        Undo all page / cache / WAL changes since BEGIN.

        Restores the in-memory cache and page_count to the BEGIN snapshot,
        and truncates the WAL so uncommitted page records disappear.
        """
        # Restore cache to BEGIN snapshot; unsnapshotted dirty pages drop.
        self._cache = {
            page_num: bytes(data)
            for page_num, data in self._txn_cache_snapshot.items()
        }
        self._page_count = self._txn_page_count
        self._wal.truncate(self._txn_wal_pos)

        self._dirty.clear()
        self._txn_cache_snapshot.clear()
        self._in_transaction = False

    def _check_page_number(self, n: int) -> None:
        """Raise ValueError if n is not a valid existing page number."""
        if not isinstance(n, int) or n < 0 or n >= self._page_count:
            raise ValueError(
                f"Invalid page number {n}: "
                f"must be between 0 and {self._page_count - 1}"
            )

    def read_page(self, n: int) -> bytes:
        """
        Return the contents of page n (exactly PAGE_SIZE bytes).

        Looks in the cache first; if the page is not cached, reads it
        from disk and stores it in the cache.
        """
        self._check_page_number(n)

        # Return a copy so callers cannot mutate the cache.
        if n in self._cache:
            return bytes(self._cache[n])

        self._file.seek(n * PAGE_SIZE)
        data = self._file.read(PAGE_SIZE)

        if len(data) < PAGE_SIZE:
            data = data + b"\x00" * (PAGE_SIZE - len(data))

        self._cache[n] = data
        return bytes(data)

    def write_page(self, n: int, data: bytes) -> None:
        """
        Write exactly PAGE_SIZE bytes to page n.

        Outside a transaction this is write-through (WAL + cache + file).
        Inside a transaction the main file write is deferred until COMMIT.
        """
        self._check_page_number(n)

        if not isinstance(data, (bytes, bytearray)) or len(data) != PAGE_SIZE:
            raise ValueError(
                f"Page data must be exactly {PAGE_SIZE} bytes, "
                f"got {len(data) if hasattr(data, '__len__') else type(data)}"
            )

        self._write_page_internal(n, bytes(data), use_wal=True)

    def allocate_page(self) -> int:
        """
        Grow the file by one blank page and return its page number.

        The new page is filled with zeros.  The header's page_count is
        updated so the growth survives a reopen (after COMMIT / autocommit).
        """
        new_page_num = self._page_count
        self._page_count += 1

        self._write_header()

        blank = b"\x00" * PAGE_SIZE
        self._write_page_internal(new_page_num, blank, use_wal=True)

        return new_page_num

    def close(self) -> None:
        """Flush and close the file handles."""
        # Do not flush uncommitted dirty pages — recovery discards WAL
        # records without a commit marker after a crash.
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
        if self._wal is not None:
            self._wal.close()
        self._cache.clear()
        self._dirty.clear()
        self._in_transaction = False
