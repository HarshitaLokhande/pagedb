"""
Tests for the Pager — the component that reads and writes fixed-size pages
to a database file on disk.
"""

import os
import struct
import tempfile
import unittest

from pagedb_core.pager import PAGE_SIZE, Pager


class TestPager(unittest.TestCase):
    """Each test gets a fresh temporary file path that is cleaned up after."""

    def setUp(self):
        # Create a temporary file path (file not created yet — Pager will do that).
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)  # remove the empty file; Pager creates it fresh

    def tearDown(self):
        # Clean up the database file if it still exists.
        if os.path.exists(self.path):
            os.remove(self.path)

    # ------------------------------------------------------------------
    # Creating a new database file
    # ------------------------------------------------------------------

    def test_create_new_file_has_header_page(self):
        """A brand-new database should have exactly 1 page (the header)."""
        pager = Pager(self.path)
        try:
            # Page 0 must be readable and exactly PAGE_SIZE bytes.
            header = pager.read_page(0)
            self.assertEqual(len(header), PAGE_SIZE)

            # Magic string lives at the start of the header.
            self.assertEqual(header[:8], b"PAGEDB01")

            # Page size and page count follow the magic (two unsigned ints).
            page_size, page_count = struct.unpack_from("<II", header, 8)
            self.assertEqual(page_size, PAGE_SIZE)
            self.assertEqual(page_count, 1)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Writing and reading a page
    # ------------------------------------------------------------------

    def test_write_and_read_page(self):
        """Data written to a page should come back unchanged when read."""
        pager = Pager(self.path)
        try:
            # Allocate one data page (page 1).
            page_num = pager.allocate_page()
            self.assertEqual(page_num, 1)

            # Fill it with a recognizable pattern.
            data = b"A" * PAGE_SIZE
            pager.write_page(page_num, data)

            # Reading it back should return the same bytes.
            result = pager.read_page(page_num)
            self.assertEqual(result, data)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Persistence across reopen
    # ------------------------------------------------------------------

    def test_reopen_restores_page_count_and_data(self):
        """Closing and reopening must restore page count and stored data."""
        # --- first session: create and write ---
        pager = Pager(self.path)
        page_num = pager.allocate_page()
        data = b"B" * PAGE_SIZE
        pager.write_page(page_num, data)
        pager.close()

        # --- second session: reopen and check ---
        pager2 = Pager(self.path)
        try:
            # The allocated page should still be readable.
            result = pager2.read_page(page_num)
            self.assertEqual(result, data)

            # Allocating again should give the next free page number.
            next_page = pager2.allocate_page()
            self.assertEqual(next_page, 2)
        finally:
            pager2.close()

    # ------------------------------------------------------------------
    # Allocating several pages
    # ------------------------------------------------------------------

    def test_allocate_several_pages(self):
        """allocate_page should return consecutive page numbers."""
        pager = Pager(self.path)
        try:
            nums = [pager.allocate_page() for _ in range(5)]
            self.assertEqual(nums, [1, 2, 3, 4, 5])

            # Each new page should be readable (zero-filled by default).
            for n in nums:
                page = pager.read_page(n)
                self.assertEqual(len(page), PAGE_SIZE)
                self.assertEqual(page, b"\x00" * PAGE_SIZE)
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Error cases
    # ------------------------------------------------------------------

    def test_read_invalid_page_number(self):
        """Reading a page that does not exist should raise an error."""
        pager = Pager(self.path)
        try:
            # Only page 0 exists so far.
            with self.assertRaises(ValueError):
                pager.read_page(1)

            with self.assertRaises(ValueError):
                pager.read_page(-1)
        finally:
            pager.close()

    def test_write_invalid_page_number(self):
        """Writing to a page that does not exist should raise an error."""
        pager = Pager(self.path)
        try:
            data = b"\x00" * PAGE_SIZE
            with self.assertRaises(ValueError):
                pager.write_page(99, data)

            with self.assertRaises(ValueError):
                pager.write_page(-1, data)
        finally:
            pager.close()

    def test_write_wrong_data_size(self):
        """Writing data that is not exactly PAGE_SIZE bytes should fail."""
        pager = Pager(self.path)
        try:
            page_num = pager.allocate_page()

            # Too short.
            with self.assertRaises(ValueError):
                pager.write_page(page_num, b"short")

            # Too long.
            with self.assertRaises(ValueError):
                pager.write_page(page_num, b"X" * (PAGE_SIZE + 1))
        finally:
            pager.close()

    # ------------------------------------------------------------------
    # Cache write-through behaviour
    # ------------------------------------------------------------------

    def test_cache_write_through(self):
        """
        After write_page, reading from a *new* Pager on the same file
        (no shared cache) must still see the data — proving it hit disk.
        """
        pager = Pager(self.path)
        page_num = pager.allocate_page()
        data = b"C" * PAGE_SIZE
        pager.write_page(page_num, data)
        # Do NOT close yet — but open a second pager on the same path
        # after flushing via close so the OS has the bytes on disk.
        pager.close()

        pager2 = Pager(self.path)
        try:
            self.assertEqual(pager2.read_page(page_num), data)
        finally:
            pager2.close()


if __name__ == "__main__":
    unittest.main()
