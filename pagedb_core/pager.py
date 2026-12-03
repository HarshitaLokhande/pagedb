"""
pager.py — reads and writes fixed-size pages to a database file.

Think of the database file as a notebook where every page is exactly
PAGE_SIZE bytes.  Page 0 is special: it stores a tiny header that tells
us the page size and how many pages the file currently has.

Every durable page write goes to the write-ahead log first (see wal.py),
then to the main file.  On open we run WAL recovery and checkpoint.
"""

import os
import struct

from pagedb_core.wal import Wal, wal_path_for

# Every page in the file is exactly this many bytes (4 KiB).
PAGE_SIZE = 4096

# Magic string written at the start of page 0 so we can recognize our files.
MAGIC = b"PAGEDB01"

# Header layout inside page 0:
#   bytes 0-7   : MAGIC          (8 bytes)
#   bytes 8-11  : page_size      (unsigned int, little-endian)
#   bytes 12-15 : page_count     (unsigned int, little-endian)
# "<"  = little-endian, "8s" = 8-byte string, "I" = unsigned 32-bit int
HEADER_FORMAT = "<8sII"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 16 bytes


class Pager:
    """
    Manages a database file as a sequence of fixed-size pages.

    Public methods
    --------------
    __init__(path)       open or create the file (runs WAL recovery)
    read_page(n)         return the bytes of page n
    write_page(n, data)  store exactly PAGE_SIZE bytes on page n
    allocate_page()      grow the file by one page; return its number
    commit()             write a WAL commit marker (end of one SQL unit)
    close()              flush and close the underlying file
    """

    def __init__(self, path: str):
        """
        Open an existing database file, or create a brand-new one.

        Parameters
        ----------
        path : str
            Filesystem path to the .db file.
        """
        self.path = path

        # Small in-memory cache: page_number -> page_bytes.
        # write_page always updates both the cache AND the disk (write-through).
        self._cache: dict[int, bytes] = {}

        # Companion WAL file, e.g. demo.db-wal
        self._wal = Wal(wal_path_for(path))

        if os.path.exists(path):
            # --- reopen an existing file ---
            self._file = open(path, "r+b")  # read + write, binary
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
        """Pack the magic, page size, and page count into a full page."""
        header = struct.pack(HEADER_FORMAT, MAGIC, PAGE_SIZE, self._page_count)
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

        magic, page_size, page_count = struct.unpack_from(HEADER_FORMAT, raw)

        if magic != MAGIC:
            raise ValueError(
                f"Bad magic in '{self.path}': expected {MAGIC!r}, got {magic!r}"
            )
        if page_size != PAGE_SIZE:
            raise ValueError(
                f"Unexpected page size in '{self.path}': "
                f"expected {PAGE_SIZE}, got {page_size}"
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

        When use_wal is True (normal path), append to the WAL and fsync
        *before* touching the main file.  Recovery uses use_wal=False so
        redoing pages does not grow the log again.
        """
        data = bytes(data)
        if use_wal:
            self._wal.append_page(n, data)

        self._cache[n] = data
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
                magic, page_size, page_count = struct.unpack_from(
                    HEADER_FORMAT, data
                )
                if magic == MAGIC and page_size == PAGE_SIZE:
                    self._page_count = max(self._page_count, page_count)

            # Allow redo of pages that did not exist in the main file yet.
            if page_num >= self._page_count:
                self._page_count = page_num + 1

            self._write_page_internal(page_num, data, use_wal=False)

        # Checkpoint: durable redo is in the main file; drop the log.
        self._wal.checkpoint()
        # Header in cache/file may have been updated by redo; reload count.
        if 0 in self._cache:
            _m, _ps, page_count = struct.unpack_from(
                HEADER_FORMAT, self._cache[0]
            )
            self._page_count = page_count

    def commit(self) -> None:
        """
        Mark the current WAL records as one durable transaction.

        Database.execute() calls this after INSERT / CREATE TABLE.
        """
        self._wal.commit()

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

        This is a *write-through* cache: the data goes into the WAL, then
        the cache, then the main database file.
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
        updated so the growth survives a reopen.
        """
        new_page_num = self._page_count
        self._page_count += 1

        # Persist the new page count in the header (WAL + main file).
        self._write_header()

        # Write a zero-filled page (WAL + main file).
        blank = b"\x00" * PAGE_SIZE
        self._write_page_internal(new_page_num, blank, use_wal=True)

        return new_page_num

    def close(self) -> None:
        """Flush any pending writes and close the file handles."""
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
        if self._wal is not None:
            self._wal.close()
        self._cache.clear()
