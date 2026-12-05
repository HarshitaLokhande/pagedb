"""
rowcodec.py — pack / unpack the non-key columns into B+ tree value bytes.

The primary key (first INT column) is stored as the B+ tree *key*.
Everything else is packed into the *value*, which may be at most
MAX_VALUE_SIZE (1000) bytes.

Format (file format version 7+):
    stored_count   uint8   — how many non-key values follow
    for each value:
        tag + payload (NULL / INT / TEXT / REAL / BOOLEAN)

ALTER TABLE ADD COLUMN leaves old rows alone.  Readers decode
`stored_count` fields from the blob and fill any newer columns from
DEFAULT / NULL using the catalog schema.
"""

import struct
from typing import Union

from pagedb_core.btree import MAX_VALUE_SIZE
from pagedb_core.errors import ValueTooLongError

# One-byte type tags inside the value blob.
_TAG_NULL = 0
_TAG_INT = 1
_TAG_TEXT = 2
_TAG_REAL = 3
_TAG_BOOL = 4

# TEXT fields: tag (1) + uint16 length (2) + UTF-8 bytes.
# Cap a single TEXT so tag+length+data still fits in MAX_VALUE_SIZE
# after the leading stored_count byte.
_TEXT_LENGTH_FORMAT = "<H"  # unsigned 16-bit little-endian
_TEXT_LENGTH_SIZE = struct.calcsize(_TEXT_LENGTH_FORMAT)  # 2
_TEXT_OVERHEAD = 1 + _TEXT_LENGTH_SIZE  # tag + length
# Leave one byte for the stored_count prefix on the whole value.
MAX_TEXT_BYTES = MAX_VALUE_SIZE - 1 - _TEXT_OVERHEAD  # 996

SqlValue = Union[None, int, float, str, bool]


def _is_int(value: object) -> bool:
    """True for plain ints, not bool (bool is a subclass of int)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_real(value: object) -> bool:
    return isinstance(value, float) or _is_int(value)


def _append_value(out: bytearray, col_type: str, value: SqlValue) -> None:
    if value is None:
        out.append(_TAG_NULL)
        return

    if col_type == "INT":
        if not _is_int(value):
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
    elif col_type == "REAL":
        if not _is_real(value) or isinstance(value, bool):
            raise TypeError(f"Expected REAL, got {value!r}")
        out.append(_TAG_REAL)
        out.extend(struct.pack("<d", float(value)))
    elif col_type == "BOOLEAN":
        if not isinstance(value, bool):
            raise TypeError(f"Expected BOOLEAN, got {value!r}")
        out.append(_TAG_BOOL)
        out.append(1 if value else 0)
    else:
        raise ValueError(f"Unknown column type {col_type!r}")


def _read_value(col_type: str, data: bytes, i: int) -> tuple[SqlValue, int]:
    if i >= len(data):
        raise ValueError("Truncated row value")
    tag = data[i]
    i += 1

    if tag == _TAG_NULL:
        return None, i

    if col_type == "INT":
        if tag != _TAG_INT:
            raise ValueError("Corrupt row: expected INT tag")
        (num,) = struct.unpack_from("<q", data, i)
        return num, i + 8
    if col_type == "TEXT":
        if tag != _TAG_TEXT:
            raise ValueError("Corrupt row: expected TEXT tag")
        (length,) = struct.unpack_from(_TEXT_LENGTH_FORMAT, data, i)
        i += _TEXT_LENGTH_SIZE
        text = data[i : i + length].decode("utf-8")
        return text, i + length
    if col_type == "REAL":
        if tag != _TAG_REAL:
            raise ValueError("Corrupt row: expected REAL tag")
        (num,) = struct.unpack_from("<d", data, i)
        return num, i + 8
    if col_type == "BOOLEAN":
        if tag != _TAG_BOOL:
            raise ValueError("Corrupt row: expected BOOLEAN tag")
        return bool(data[i]), i + 1
    raise ValueError(f"Unknown column type {col_type!r}")


def encode_row(
    col_types: list[str],
    values: list[SqlValue],
) -> bytes:
    """
    Encode non-key columns.

    `col_types` and `values` are for columns AFTER the primary key.
    """
    if len(values) != len(col_types):
        raise ValueError(
            f"encode_row got {len(values)} values for {len(col_types)} types"
        )
    if len(values) > 255:
        raise ValueError("Too many columns to encode in one row")

    out = bytearray()
    out.append(len(values))
    for col_type, value in zip(col_types, values):
        _append_value(out, col_type, value)

    if len(out) > MAX_VALUE_SIZE:
        raise ValueTooLongError(
            f"Row value is {len(out)} bytes (max {MAX_VALUE_SIZE})"
        )
    return bytes(out)


def decode_row(col_types: list[str], data: bytes) -> list[SqlValue]:
    """
    Decode the stored non-key prefix from a value blob.

    Returns exactly `stored_count` values (may be shorter than `col_types`
    after ALTER TABLE ADD COLUMN).  The executor pads missing columns.
    """
    if not data:
        raise ValueError("Empty row value")
    count = data[0]
    if count > len(col_types):
        raise ValueError(
            f"Row has {count} columns but schema only has {len(col_types)}"
        )

    values: list[SqlValue] = []
    i = 1
    for col_type in col_types[:count]:
        value, i = _read_value(col_type, data, i)
        values.append(value)
    return values


def read_stored_count(data: bytes) -> int:
    """Return the number of non-key columns stored in a value blob."""
    if not data:
        raise ValueError("Empty row value")
    return data[0]


def encode_default_value(col_type: str, value: SqlValue) -> bytes:
    """Encode a single DEFAULT literal for the catalog (no count prefix)."""
    out = bytearray()
    _append_value(out, col_type, value)
    return bytes(out)


def decode_default_value(col_type: str, data: bytes) -> SqlValue:
    """Decode a single DEFAULT literal from the catalog."""
    value, _i = _read_value(col_type, data, 0)
    return value
