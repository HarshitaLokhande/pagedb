"""
rowcodec.py — pack / unpack the non-key columns into B+ tree value bytes.

The primary key (first INT column) is stored as the B+ tree *key*.
Everything else is packed into the *value*, which may be at most
MAX_VALUE_SIZE (1000) bytes.
"""

import struct
from typing import Union

from pagedb_core.btree import MAX_VALUE_SIZE
from pagedb_core.errors import ValueTooLongError

# One-byte type tags inside the value blob.
_TAG_INT = 1
_TAG_TEXT = 2

# TEXT fields: tag (1) + uint16 length (2) + UTF-8 bytes.
# Cap a single TEXT so tag+length+data still fits in MAX_VALUE_SIZE.
_TEXT_LENGTH_FORMAT = "<H"  # unsigned 16-bit little-endian
_TEXT_LENGTH_SIZE = struct.calcsize(_TEXT_LENGTH_FORMAT)  # 2
_TEXT_OVERHEAD = 1 + _TEXT_LENGTH_SIZE  # tag + length
MAX_TEXT_BYTES = MAX_VALUE_SIZE - _TEXT_OVERHEAD  # 997


def encode_row(
    col_types: list[str], values: list[Union[int, str]]
) -> bytes:
    """
    Encode non-key columns.

    `col_types` and `values` are for columns AFTER the primary key.
    """
    out = bytearray()

    for col_type, value in zip(col_types, values):
        if col_type == "INT":
            if not isinstance(value, int):
                raise TypeError(f"Expected INT, got {value!r}")
            out.append(_TAG_INT)
            out.extend(struct.pack("<q", value))
        elif col_type == "TEXT":
            if not isinstance(value, str):
                raise TypeError(f"Expected TEXT, got {value!r}")
            data = value.encode("utf-8")
            if len(data) > MAX_TEXT_BYTES:
                raise ValueTooLongError(
                    f"TEXT value is {len(data)} bytes; "
                    f"max single field is {MAX_TEXT_BYTES}"
                )
            out.append(_TAG_TEXT)
            out.extend(struct.pack(_TEXT_LENGTH_FORMAT, len(data)))
            out.extend(data)
        else:
            raise ValueError(f"Unknown column type {col_type!r}")

    if len(out) > MAX_VALUE_SIZE:
        raise ValueTooLongError(
            f"Row value is {len(out)} bytes (max {MAX_VALUE_SIZE})"
        )
    return bytes(out)


def decode_row(col_types: list[str], data: bytes) -> list[Union[int, str]]:
    """Decode non-key columns from a B+ tree value blob."""
    values: list[Union[int, str]] = []
    i = 0

    for col_type in col_types:
        if i >= len(data):
            raise ValueError("Truncated row value")

        tag = data[i]
        i += 1

        if col_type == "INT":
            if tag != _TAG_INT:
                raise ValueError("Corrupt row: expected INT tag")
            (num,) = struct.unpack_from("<q", data, i)
            i += 8
            values.append(num)
        elif col_type == "TEXT":
            if tag != _TAG_TEXT:
                raise ValueError("Corrupt row: expected TEXT tag")
            (length,) = struct.unpack_from(_TEXT_LENGTH_FORMAT, data, i)
            i += _TEXT_LENGTH_SIZE
            text = data[i : i + length].decode("utf-8")
            i += length
            values.append(text)
        else:
            raise ValueError(f"Unknown column type {col_type!r}")

    return values
