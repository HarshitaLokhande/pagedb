"""Write-ahead log for crash-safe page writes."""

from __future__ import annotations

import os
import struct
import zlib
from typing import Any

# Duplicated from pager to avoid a circular import.
PAGE_SIZE = 4096

WAL_MAGIC = b"WALREC01"

PAGE_RECORD = 1
COMMIT_RECORD = 2

# PAGE: magic+type+page_num+data+crc32; COMMIT: magic+type+crc32.
# CRC covers bytes after magic and before the crc (rejects torn tails).
_PAGE_HEADER = "<8sBI"  # magic, type, page_num
_PAGE_HEADER_SIZE = struct.calcsize(_PAGE_HEADER)  # 13
_CRC_SIZE = 4
PAGE_RECORD_SIZE = _PAGE_HEADER_SIZE + PAGE_SIZE + _CRC_SIZE

_COMMIT_HEADER = "<8sB"  # magic, type
_COMMIT_HEADER_SIZE = struct.calcsize(_COMMIT_HEADER)  # 9
COMMIT_RECORD_SIZE = _COMMIT_HEADER_SIZE + _CRC_SIZE


def wal_path_for(db_path: str) -> str:
    """Return the WAL file path that sits next to the database file."""
    return db_path + "-wal"


def encode_page_record(page_num: int, data: bytes) -> bytes:
    """
    Pack one PAGE record (page number + full page + checksum).

    `data` must be exactly PAGE_SIZE bytes.
    """
    if len(data) != PAGE_SIZE:
        raise ValueError(
            f"WAL page data must be {PAGE_SIZE} bytes, got {len(data)}"
        )
    header = struct.pack(_PAGE_HEADER, WAL_MAGIC, PAGE_RECORD, page_num)
    body = header + data
    checksum = zlib.crc32(body[8:]) & 0xFFFFFFFF  # skip magic
    return body + struct.pack("<I", checksum)


def encode_commit_record() -> bytes:
    """Pack one COMMIT marker record with a checksum."""
    header = struct.pack(_COMMIT_HEADER, WAL_MAGIC, COMMIT_RECORD)
    checksum = zlib.crc32(header[8:]) & 0xFFFFFFFF  # just the type byte
    return header + struct.pack("<I", checksum)


class Wal:
    """
    Append-only write-ahead log stored in its own file.

    Public methods
    --------------
    append_page(n, data)   log a full page image (fsync optional)
    commit()               log a commit marker, then flush + fsync
    tell()                 current end-of-file byte offset
    truncate(pos)          shrink the log back to `pos` (for ROLLBACK)
    read_all_records()     parse every valid-looking record (for tests)
    committed_pages()      page images from fully committed transactions
    checkpoint()           truncate the log to empty (after recovery)
    close()                close the file handle
    """

    def __init__(self, path: str):
        """
        Open (or create) the WAL file at `path`.

        We always open read/write so recovery can read existing bytes and
        later appends can continue in the same handle when needed.
        """
        self.path = path
        # r+b when present (truncate on checkpoint); else create w+b.
        if os.path.exists(path):
            self._file = open(path, "r+b")
        else:
            self._file = open(path, "w+b")

    def append_page(
        self, page_num: int, data: bytes, *, sync: bool = True
    ) -> None:
        """
        Append a PAGE record.

        When sync=True (autocommit path), flush + fsync immediately.
        Inside an explicit transaction we pass sync=False and fsync once
        at COMMIT time for the whole batch.
        """
        record = encode_page_record(page_num, data)
        self._append_raw(record, sync=sync)

    def commit(self) -> None:
        """Append a COMMIT marker and force it onto durable storage."""
        self._append_raw(encode_commit_record(), sync=True)

    def tell(self) -> int:
        """Return the current end-of-file offset (used as a ROLLBACK bookmark)."""
        self._file.seek(0, os.SEEK_END)
        return self._file.tell()

    def truncate(self, pos: int) -> None:
        """
        Discard everything after `pos`.

        ROLLBACK calls this to drop page records written since BEGIN.
        """
        if pos < 0:
            raise ValueError(f"WAL truncate position must be >= 0, got {pos}")
        self._file.seek(pos)
        self._file.truncate()
        self._file.flush()
        os.fsync(self._file.fileno())

    def _append_raw(self, record: bytes, *, sync: bool) -> None:
        """Write bytes at end of file; optionally fsync for durability."""
        # Test hook: PAGEDB_CRASH_AT=torn_wal writes a half record then exits.
        if os.environ.get("PAGEDB_CRASH_AT") == "torn_wal":
            half = max(1, len(record) // 2)
            self._file.seek(0, os.SEEK_END)
            self._file.write(record[:half])
            self._file.flush()
            os.fsync(self._file.fileno())
            os._exit(1)

        self._file.seek(0, os.SEEK_END)
        self._file.write(record)
        self._file.flush()
        if sync:
            os.fsync(self._file.fileno())

    def read_all_records(self) -> list[dict[str, Any]]:
        """
        Scan the WAL and return every record that parses and checksums.

        Corrupted or truncated tails are stopped at (not returned).
        Used by tests and by committed_pages().
        """
        self._file.seek(0)
        blob = self._file.read()
        records: list[dict[str, Any]] = []
        offset = 0

        while offset < len(blob):
            if offset + _COMMIT_HEADER_SIZE > len(blob):
                break

            magic = blob[offset : offset + 8]
            if magic != WAL_MAGIC:
                # Unknown magic — stop (no resync).
                break

            rec_type = blob[offset + 8]

            if rec_type == PAGE_RECORD:
                if offset + PAGE_RECORD_SIZE > len(blob):
                    break  # torn write at end of file
                raw = blob[offset : offset + PAGE_RECORD_SIZE]
                payload = raw[8:-4]  # type + page_num + data
                stored_crc = struct.unpack_from("<I", raw, len(raw) - 4)[0]
                if (zlib.crc32(payload) & 0xFFFFFFFF) != stored_crc:
                    # Bad checksum: skip one frame and keep scanning.
                    offset += PAGE_RECORD_SIZE
                    continue

                _magic, _typ, page_num = struct.unpack_from(
                    _PAGE_HEADER, raw, 0
                )
                data = raw[_PAGE_HEADER_SIZE : _PAGE_HEADER_SIZE + PAGE_SIZE]
                records.append(
                    {
                        "type": PAGE_RECORD,
                        "page_num": page_num,
                        "data": bytes(data),
                    }
                )
                offset += PAGE_RECORD_SIZE

            elif rec_type == COMMIT_RECORD:
                if offset + COMMIT_RECORD_SIZE > len(blob):
                    break
                raw = blob[offset : offset + COMMIT_RECORD_SIZE]
                payload = raw[8:-4]
                stored_crc = struct.unpack_from("<I", raw, len(raw) - 4)[0]
                if (zlib.crc32(payload) & 0xFFFFFFFF) != stored_crc:
                    offset += COMMIT_RECORD_SIZE
                    continue
                records.append({"type": COMMIT_RECORD})
                offset += COMMIT_RECORD_SIZE

            else:
                break

        return records

    def committed_pages(self) -> list[tuple[int, bytes]]:
        """
        Return (page_num, data) pairs from transactions that have a commit.

        We walk records in order.  Page images accumulate in a buffer; when
        we see COMMIT, those pages become durable redo work.  Page records
        after the last commit (no marker yet) are dropped.
        """
        pending: list[tuple[int, bytes]] = []
        applied: list[tuple[int, bytes]] = []

        for rec in self.read_all_records():
            if rec["type"] == PAGE_RECORD:
                pending.append((rec["page_num"], rec["data"]))
            elif rec["type"] == COMMIT_RECORD:
                applied.extend(pending)
                pending.clear()

        return applied

    def checkpoint(self) -> None:
        """Clear the WAL after recovery (or when the log is no longer needed)."""
        self._file.seek(0)
        self._file.truncate(0)
        self._file.flush()
        os.fsync(self._file.fileno())

    def close(self) -> None:
        """Flush and close the WAL file handle."""
        if self._file is not None and not self._file.closed:
            self._file.flush()
            self._file.close()
