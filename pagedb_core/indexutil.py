"""Stable hash keys for secondary indexes."""

from __future__ import annotations

import hashlib
import struct
from typing import Union

# Index PKs must fit in 31 bits.
INDEX_PK_BITS = 31
INDEX_PK_MAX = (1 << INDEX_PK_BITS) - 1  # 2**31 - 1
INDEX_PK_MASK = INDEX_PK_MAX

IndexValue = Union[None, int, float, str, bool]


def hash31(value: IndexValue) -> int:
    """Stable 31-bit SHA-256 hash (not Python's randomized hash())."""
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
    """Pack hash31(value) with pk; requires 0 <= pk <= INDEX_PK_MAX, non-NULL."""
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
    """Inclusive [low, high] covering every PK for hash31(value)."""
    base = hash31(value) << INDEX_PK_BITS
    return base, base | INDEX_PK_MASK
