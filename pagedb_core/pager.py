"""
pager.py — reads and writes fixed-size pages to a database file.

Think of the database file as a notebook where every page is exactly
PAGE_SIZE bytes.  Page 0 is special: it stores a tiny header that tells
us the page size and how many pages the file currently has.

Every durable page write goes to the write-ahead log first (see wal.py),
then to the main file.  On open we run WAL recovery and checkpoint.

Explicit transactions (BEGIN / COMMIT / ROLLBACK) change the write path:
inside a transaction we log pages and update the in-memory cache, but we
defer writing the main file and defer the single WAL fsync until COMMIT.
"""

import os
import struct

from pagedb_core.errors import TransactionTooLargeError
from pagedb_core.wal import Wal, wal_path_for

# Every page in the file is exactly this many bytes (4 KiB).
PAGE_SIZE = 4096

# Default cap on distinct dirty pages inside one explicit transaction.
# Database.__init__ can override this per connection.
MAX_TXN_DIRTY_PAGES = 2000

# Magic string written at the start of page 0 so we can recognize our files.
MAGIC = b"PAGEDB01"

# On-disk format version.  Bumped when the page / value layout changes in
# a way that old files cannot be read (variable-length leaves, then
# TEXT fields using a 2-byte length for larger values, then catalog
# row counts for the query planner, then a database-wide free-list head
# in the catalog, then secondary-index catalog entries, then schema
# constraints / REAL / BOOLEAN / NULL row encoding / schema_version).
# Version 0 / missing = pre-variable-record files (no longer supported).
FORMAT_VERSION = 7

# Header layout inside page 0:
#   bytes 0-7   : MAGIC           (8 bytes)
#   bytes 8-11  : page_size       (unsigned int, little-endian)
#   bytes 12-15 : page_count      (unsigned int, little-endian)
#   bytes 16-19 : format_version  (unsigned int, little-endian)
# "<"  = little-endian, "8s" = 8-byte string, "I" = unsigned 32-bit int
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

        # Small in-memory cache: page_number -> page_bytes.
        # Outside a transaction, write_page is write-through (cache + disk).
        # Inside a transaction, we update the cache only and flush on COMMIT.
        self._cache: dict[int, bytes] = {}

        # Companion WAL file, e.g. demo.db-wal
        self._wal = Wal(wal_path_for(path))

        # Explicit transaction state (BEGIN / COMMIT / ROLLBACK).
        self._in_transaction = False
        self._dirty: set[int] = set()  # pages changed since BEGIN
        self._txn_wal_pos = 0  # WAL file size at BEGIN (rollback bookmark)
        self._txn_cache_snapshot: dict[int, bytes] = {}
        self._txn_page_count = 0

        if os.path.exists(path):
            # --- reopen an existing file ---
            self._file = open(path, "r+b")  # read + write, binary
            # If the main file was never fsync'd (or lost every write since
            # the last fsync), it can be shorter than a header even though
            # the WAL holds a committed page-0 image.  In that case run
            # recovery *before* reading the header so redo can rebuild it.
            self._file.seek(0, os.SEEK_END)
            main_size = self._file.tell()
            self._file.seek(0)
            if main_size < HEADER_SIZE:
                self._page_count = 1  # provisional; page-0 redo fixes this
                self._recover()
                self._load_header()
            else:
                self._load_header()
                # Redo any committed pages that may not have reached the main file.
                self._recover()
        else:
            # --- create a brand-new file ---
            self._file = open(path, "w+b")  # create, then read + write
            self._page_count = 1  # only the header page exists so far
            # Initial header write also goes through the WAL.
            self._write_header()

    # ------------------------------------------------------------------
    # Header helpers
    # ------------------------------------------------------------------

    def _build_header_page(self) -> bytes:
        """Pack magic, page size, page count, and format version into a page."""
        header = struct.pack(
            HEADER_FORMAT, MAGIC, PAGE_SIZE, self._page_count, FORMAT_VERSION
        )
        # Pad with zeros so the result is exactly PAGE_SIZE bytes.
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
        # Put the header into the cache so later reads are fast.
        # If the file was shorter than a full page, pad it.
        if len(raw) < PAGE_SIZE:
            raw = raw + b"\x00" * (PAGE_SIZE - len(raw))
        self._cache[0] = raw

    # ------------------------------------------------------------------
    # WAL-aware page write + recovery
    # ------------------------------------------------------------------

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
            # Cap distinct dirty pages so one open txn cannot grow without bound.
            # Re-writing an already-dirty page does not count against the limit.
            if (
                n not in self._dirty
                and len(self._dirty) >= self.max_txn_dirty_pages
            ):
                raise TransactionTooLargeError(
                    f"Transaction too large: would exceed MAX_TXN_DIRTY_PAGES "
                    f"({self.max_txn_dirty_pages}). Commit in smaller batches."
                )

        if use_wal:
            # One fsync per page outside a txn; batch fsync at COMMIT inside.
            self._wal.append_page(n, data, sync=not self._in_transaction)

        self._cache[n] = data

        if self._in_transaction:
            # Defer the main-file write until COMMIT.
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
            # A recovered header may raise the official page_count.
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

            # Allow redo of pages that did not exist in the main file yet.
            if page_num >= self._page_count:
                self._page_count = page_num + 1

            self._write_page_internal(page_num, data, use_wal=False)

        # Checkpoint: durable redo is in the main file; drop the log.
        self._wal.checkpoint()
        # Header in cache/file may have been updated by redo; reload count.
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

    # ------------------------------------------------------------------
    # Explicit transactions
    # ------------------------------------------------------------------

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
        # Deep-copy page bytes so ROLLBACK can restore exact images.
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
        # Single fsync for every page record logged since BEGIN, plus the
        # commit marker itself.
        self._wal.commit()

        # ------------------------------------------------------------------
        # TEST HOOK (inactive by default):
        # If PAGEDB_CRASH_AT=after_wal_commit, hard-exit *after* the WAL
        # commit marker is durable but *before* dirty pages are flushed to
        # the main .db file.  Real crash-recovery tests use this window.
        # Production / normal runs never set this variable.
        # ------------------------------------------------------------------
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
        # Put the cache back exactly as it was at BEGIN.  Pages that were
        # only dirtied during the txn and were not in the snapshot simply
        # vanish from the cache; the next read loads the old disk image.
        self._cache = {
            page_num: bytes(data)
            for page_num, data in self._txn_cache_snapshot.items()
        }
        self._page_count = self._txn_page_count
        self._wal.truncate(self._txn_wal_pos)

        self._dirty.clear()
        self._txn_cache_snapshot.clear()
        self._in_transaction = False

    # ------------------------------------------------------------------
    # Validation helper
    # ------------------------------------------------------------------

    def _check_page_number(self, n: int) -> None:
        """Raise ValueError if n is not a valid existing page number."""
        if not isinstance(n, int) or n < 0 or n >= self._page_count:
            raise ValueError(
                f"Invalid page number {n}: "
                f"must be between 0 and {self._page_count - 1}"
            )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def read_page(self, n: int) -> bytes:
        """
        Return the contents of page n (exactly PAGE_SIZE bytes).

        Looks in the cache first; if the page is not cached, reads it
        from disk and stores it in the cache.
        """
        self._check_page_number(n)

        # Cache hit — return a copy so callers cannot mutate our cache.
        if n in self._cache:
            return bytes(self._cache[n])

        # Cache miss — read from disk.
        self._file.seek(n * PAGE_SIZE)
        data = self._file.read(PAGE_SIZE)

        if len(data) < PAGE_SIZE:
            # File was truncated somehow; pad with zeros.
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

        # Persist the new page count in the header (WAL + main file / cache).
        self._write_header()

        # Write a zero-filled page (WAL + main file / cache).
        blank = b"\x00" * PAGE_SIZE
        self._write_page_internal(new_page_num, blank, use_wal=True)

        return new_page_num

    def close(self) -> None:
        """Flush and close the file handles."""
        # Important: do NOT flush uncommitted dirty pages to the main file.
        # Leaving them only in the WAL (with no commit marker) lets recovery
        # discard an open transaction after a crash or abrupt exit.
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
        if self._wal is not None:
            self._wal.close()
        self._cache.clear()
        self._dirty.clear()
        self._in_transaction = False
