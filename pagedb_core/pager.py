"""
pager.py — reads and writes fixed-size pages to a database file.

Think of the database file as a notebook where every page is exactly
PAGE_SIZE bytes.  Page 0 is special: it stores a tiny header that tells
us the page size and how many pages the file currently has.
"""

import os
import struct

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
    __init__(path)       open or create the file
    read_page(n)         return the bytes of page n
    write_page(n, data)  store exactly PAGE_SIZE bytes on page n
    allocate_page()      grow the file by one page; return its number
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

        if os.path.exists(path):
            # --- reopen an existing file ---
            self._file = open(path, "r+b")  # read + write, binary
            self._load_header()
        else:
            # --- create a brand-new file ---
            self._file = open(path, "w+b")  # create, then read + write
            self._page_count = 1  # only the header page exists so far
            self._write_header()
            # Make sure page 0 occupies a full PAGE_SIZE on disk.
            self._file.seek(0)
            self._file.write(self._build_header_page())
            self._file.flush()

    # ------------------------------------------------------------------
    # Header helpers
    # ------------------------------------------------------------------

    def _build_header_page(self) -> bytes:
        """Pack the magic, page size, and page count into a full page."""
        header = struct.pack(HEADER_FORMAT, MAGIC, PAGE_SIZE, self._page_count)
        # Pad with zeros so the result is exactly PAGE_SIZE bytes.
        return header + b"\x00" * (PAGE_SIZE - HEADER_SIZE)

    def _write_header(self) -> None:
        """Write (or rewrite) the header page to disk and update the cache."""
        page = self._build_header_page()
        self._cache[0] = page
        self._file.seek(0)
        self._file.write(page)
        self._file.flush()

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

        This is a *write-through* cache: the data goes into the cache
        AND is immediately written to disk.
        """
        self._check_page_number(n)

        if not isinstance(data, (bytes, bytearray)) or len(data) != PAGE_SIZE:
            raise ValueError(
                f"Page data must be exactly {PAGE_SIZE} bytes, "
                f"got {len(data) if hasattr(data, '__len__') else type(data)}"
            )

        data = bytes(data)  # make sure we store an immutable copy

        # Update the cache.
        self._cache[n] = data

        # Write through to disk.
        self._file.seek(n * PAGE_SIZE)
        self._file.write(data)
        self._file.flush()

    def allocate_page(self) -> int:
        """
        Grow the file by one blank page and return its page number.

        The new page is filled with zeros.  The header's page_count is
        updated so the growth survives a reopen.
        """
        new_page_num = self._page_count
        self._page_count += 1

        # Persist the new page count in the header.
        self._write_header()

        # Write a zero-filled page to disk (and into the cache).
        blank = b"\x00" * PAGE_SIZE
        self._cache[new_page_num] = blank
        self._file.seek(new_page_num * PAGE_SIZE)
        self._file.write(blank)
        self._file.flush()

        return new_page_num

    def close(self) -> None:
        """Flush any pending writes and close the file handle."""
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
        self._cache.clear()
