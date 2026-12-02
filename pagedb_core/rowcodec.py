"""
rowcodec.py — pack / unpack the non-key columns into B+ tree value bytes.

The primary key (first INT column) is stored as the B+ tree *key*.
Everything else is packed into the *value*, which may be at most
MAX_VALUE_SIZE (100) bytes.
"""

import struct
from typing import Union

from pagedb_core.btree import MAX_VALUE_SIZE
from pagedb_core.errors import ValueTooLongError

# One-byte type tags inside the value blob.
_TAG_INT = 1
_TAG_TEXT = 2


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
            if len(data) > 255:
                raise ValueTooLongError(
                    f"TEXT value is {len(data)} bytes; max single field is 255"
                )
            out.append(_TAG_TEXT)
            out.append(len(data))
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
            length = data[i]
            i += 1
            text = data[i : i + length].decode("utf-8")
            i += length
            values.append(text)
        else:
            raise ValueError(f"Unknown column type {col_type!r}")

    return values
