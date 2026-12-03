"""
Tests for the write-ahead log (WAL) — crash safety for page writes.
"""

import os
import struct
import tempfile
import unittest
import zlib

from pagedb_core.database import Database
from pagedb_core.pager import PAGE_SIZE, Pager
from pagedb_core.wal import (
    COMMIT_RECORD,
    PAGE_RECORD,
    WAL_MAGIC,
    Wal,
    encode_commit_record,
    encode_page_record,
    wal_path_for,
)


class TestWal(unittest.TestCase):
    """Each test gets a fresh temporary database path (and companion WAL)."""

    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.remove(self.path)
        self.wal_path = wal_path_for(self.path)

    def tearDown(self):
        for p in (self.path, self.wal_path):
            if os.path.exists(p):
                os.remove(p)

    # ------------------------------------------------------------------
    # Record encoding round trip
    # ------------------------------------------------------------------

    def test_log_record_round_trip(self):
        """A page record written to the WAL can be read back intact."""
        page_num = 3
        data = bytes([(i * 7) % 256 for i in range(PAGE_SIZE)])

        wal = Wal(self.wal_path)
        try:
            wal.append_page(page_num, data)
        finally:
            wal.close()

        # File should exist and be larger than one empty header.
        self.assertTrue(os.path.exists(self.wal_path))
        self.assertGreater(os.path.getsize(self.wal_path), 0)

        wal2 = Wal(self.wal_path)
        try:
            records = wal2.read_all_records()
        finally:
            wal2.close()

        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec["type"], PAGE_RECORD)
        self.assertEqual(rec["page_num"], page_num)
        self.assertEqual(rec["data"], data)

        # Checksum in the raw bytes must match crc32 of the payload.
        raw = encode_page_record(page_num, data)
        self.assertTrue(raw.startswith(WAL_MAGIC))
        stored_crc = struct.unpack_from("<I", raw, len(raw) - 4)[0]
        expected_crc = zlib.crc32(raw[8:-4]) & 0xFFFFFFFF
        self.assertEqual(stored_crc, expected_crc)

    # ------------------------------------------------------------------
    # Recovery: committed vs uncommitted
    # ------------------------------------------------------------------

    def test_recovery_applies_committed_changes(self):
        """
        Committed WAL records are re-applied to the main file on open.

        Simulate: main file still has zeros on page 1, but the WAL has a
        committed page-1 record.  Opening the Pager must restore the data.
        """
        # Create a tiny database with one allocated data page (all zeros).
        pager = Pager(self.path)
        page_num = pager.allocate_page()
        pager.commit()  # commit the allocate so recovery state is clean
        pager.close()

        # Manually append a committed page image that never hit the main file.
        new_data = b"R" * PAGE_SIZE
        with open(self.wal_path, "ab") as f:
            f.write(encode_page_record(page_num, new_data))
            f.write(encode_commit_record())
            f.flush()
            os.fsync(f.fileno())

        # Main file should still be zeros on that page.
        with open(self.path, "rb") as f:
            f.seek(page_num * PAGE_SIZE)
            on_disk = f.read(PAGE_SIZE)
        self.assertEqual(on_disk, b"\x00" * PAGE_SIZE)

        # Reopen — recovery must copy the committed WAL page into the main file.
        pager2 = Pager(self.path)
        try:
            self.assertEqual(pager2.read_page(page_num), new_data)
        finally:
            pager2.close()

        # After recovery the WAL should be cleared (checkpoint).
        self.assertTrue(
            not os.path.exists(self.wal_path)
            or os.path.getsize(self.wal_path) == 0
        )

    def test_recovery_ignores_uncommitted_changes(self):
        """Page records without a commit marker must not be applied."""
        pager = Pager(self.path)
        page_num = pager.allocate_page()
        original = b"O" * PAGE_SIZE
        pager.write_page(page_num, original)
        pager.commit()
        pager.close()

        # Uncommitted WAL noise that should be ignored.
        junk = b"J" * PAGE_SIZE
        with open(self.wal_path, "ab") as f:
            f.write(encode_page_record(page_num, junk))
            # deliberately NO commit record
            f.flush()
            os.fsync(f.fileno())

        pager2 = Pager(self.path)
        try:
            self.assertEqual(pager2.read_page(page_num), original)
        finally:
            pager2.close()

    def test_corrupted_record_is_ignored(self):
        """A record with a bad checksum is skipped; a later commit still works."""
        pager = Pager(self.path)
        page_num = pager.allocate_page()
        pager.commit()
        pager.close()

        good_data = b"G" * PAGE_SIZE
        bad_data = b"B" * PAGE_SIZE

        # Build a corrupted page record (flip the checksum).
        bad_rec = bytearray(encode_page_record(page_num, bad_data))
        bad_rec[-1] ^= 0xFF

        with open(self.wal_path, "ab") as f:
            f.write(bytes(bad_rec))
            f.write(encode_page_record(page_num, good_data))
            f.write(encode_commit_record())
            f.flush()
            os.fsync(f.fileno())

        pager2 = Pager(self.path)
        try:
            # Corrupted record ignored; committed good record applied.
            self.assertEqual(pager2.read_page(page_num), good_data)
        finally:
            pager2.close()

    # ------------------------------------------------------------------
    # Crash simulation: WAL written, main file write skipped
    # ------------------------------------------------------------------

    def test_crash_simulation(self):
        """
        Pretend we crashed after logging+committing but before the main
        file write.  Reopening must still restore the page from the WAL.
        """
        # Minimal valid database (header page only).
        pager = Pager(self.path)
        pager.commit()
        pager.close()

        # Grow the logical page count in a page-0 image, and prepare page 1.
        from pagedb_core.pager import FORMAT_VERSION

        header = bytearray(b"\x00" * PAGE_SIZE)
        header[0:8] = b"PAGEDB01"
        struct.pack_into(
            "<III", header, 8, PAGE_SIZE, 2, FORMAT_VERSION
        )  # page_count = 2
        page1 = b"Z" * PAGE_SIZE

        # Write ONLY to the WAL (skip the main-file write — the "crash").
        with open(self.wal_path, "ab") as f:
            f.write(encode_page_record(0, bytes(header)))
            f.write(encode_page_record(1, page1))
            f.write(encode_commit_record())
            f.flush()
            os.fsync(f.fileno())

        # Main file still has only 1 page of header with page_count == 1.
        with open(self.path, "rb") as f:
            raw_header = f.read(PAGE_SIZE)
        magic, page_size, page_count = struct.unpack_from("<8sII", raw_header)
        self.assertEqual(magic, b"PAGEDB01")
        self.assertEqual(page_count, 1)

        # Reopen recovers committed pages into the main file.
        pager2 = Pager(self.path)
        try:
            self.assertEqual(pager2.read_page(1), page1)
            # Allocating next should continue from recovered page_count.
            self.assertEqual(pager2.allocate_page(), 2)
            pager2.commit()
        finally:
            pager2.close()

    # ------------------------------------------------------------------
    # Database.execute commits INSERT / CREATE as one unit
    # ------------------------------------------------------------------

    def test_database_execute_commits(self):
        """INSERT/CREATE go through the WAL and survive a reopen."""
        db = Database(self.path)
        try:
            db.execute("CREATE TABLE users (id INT, name TEXT)")
            db.execute("INSERT INTO users VALUES (1, 'Alice')")
        finally:
            db.close()

        db2 = Database(self.path)
        try:
            result = db2.execute("SELECT * FROM users WHERE id = 1")
            self.assertEqual(result["rows"], [(1, "Alice")])
        finally:
            db2.close()

    def test_wal_path_next_to_db(self):
        """WAL file path is the database path with '-wal' appended."""
        self.assertEqual(wal_path_for("demo.db"), "demo.db-wal")
        self.assertEqual(self.wal_path, self.path + "-wal")


if __name__ == "__main__":
    unittest.main()
