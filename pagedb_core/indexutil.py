"""
indexutil.py — stable hash keys for secondary indexes.

Each index entry is a B+ tree key that packs:
    key = (hash31(column_value) << 31) | primary_key

so every entry is unique even when many rows share the same column value.
The stored value is always empty bytes; the caller of index_lookup verifies
the real row value after reading candidate primary keys.

NULL values are not indexed (UNIQUE allows multiple NULLs; equality
lookups on NULL use IS NULL / full scan, not INDEX_LOOKUP).
"""

from __future__ import annotations

import hashlib
import struct
from typing import Union

# Primary keys used with secondary indexes must fit in 31 bits.
INDEX_PK_BITS = 31
INDEX_PK_MAX = (1 << INDEX_PK_BITS) - 1  # 2**31 - 1
INDEX_PK_MASK = INDEX_PK_MAX

IndexValue = Union[None, int, float, str, bool]


def hash31(value: IndexValue) -> int:
    """
    Stable 31-bit hash of a column value.

    Uses SHA-256 (not Python's randomized hash()) so the same value always
    maps to the same bucket across process restarts.
    """
    if value is None:
        raise TypeError("NULL values are not hashed for secondary indexes")
    if isinstance(value, bool):
        payload = b"B" + (b"\x01" if value else b"\x00")
    elif isinstance(value, int):
        payload = b"I" + struct.pack("<q", value)
    elif isinstance(value, float):
        payload = b"R" + struct.pack("<d", value)
    elif isinstance(value, str):
        payload = b"T" + value.encode("utf-8")
    else:
        raise TypeError(
            f"Index hash needs INT/TEXT/REAL/BOOLEAN value, "
            f"got {type(value).__name__}"
        )
    digest = hashlib.sha256(payload).digest()
    return int.from_bytes(digest[:4], "big") & INDEX_PK_MASK


def make_index_key(value: IndexValue, pk: int) -> int:
    """
    Build the unique B+ tree key for (column value, primary key).

    Requires 0 <= pk <= INDEX_PK_MAX.  value must not be NULL.
    """
    if not isinstance(pk, int) or isinstance(pk, bool) or pk < 0 or pk > INDEX_PK_MAX:
        raise ValueError(
            f"Primary key for index must be between 0 and {INDEX_PK_MAX}, "
            f"got {pk!r}"
        )
    return (hash31(value) << INDEX_PK_BITS) | pk


def pk_from_index_key(key: int) -> int:
    """Extract the primary key from a packed index key."""
    return key & INDEX_PK_MASK


def index_key_range(value: IndexValue) -> tuple[int, int]:
    """
    Inclusive [low, high] range covering every possible PK for hash31(value).
    """
    base = hash31(value) << INDEX_PK_BITS
    return base, base | INDEX_PK_MASK
