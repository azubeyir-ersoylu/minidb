"""Varint coding and row (record) serialization.

A *record* is the byte representation of one table row.  Layout::

    varint  column count
    repeated per column:
        u8      type tag
        payload (depends on the tag)

=========  ======  ==============================================
type tag   value   payload
=========  ======  ==============================================
0          NULL    none
1          INT     zig-zag varint (64-bit signed range)
2          REAL    8 byte little-endian IEEE-754 double
3          TEXT    varint byte length followed by UTF-8 bytes
4          INT 0   none (compact form for the very common 0)
5          INT 1   none (compact form for 1, i.e. TRUE)
=========  ======  ==============================================

BOOLEAN values are stored as the integers 0 and 1, exactly like SQLite.
"""

from __future__ import annotations

import struct
from typing import Any, Sequence

from minidb.constants import INT64_MAX, INT64_MIN
from minidb.errors import CorruptionError, ExecutionError

Value = Any  # None | int | float | str

TAG_NULL = 0
TAG_INT = 1
TAG_REAL = 2
TAG_TEXT = 3
TAG_ZERO = 4
TAG_ONE = 5

_DOUBLE = struct.Struct("<d")


def encode_varint(n: int) -> bytes:
    """Encode a non-negative integer using 7 bits per byte (LEB128 style)."""
    if n < 0:
        raise ValueError("varint must be non-negative")
    if n < 0x80:
        return bytes((n,))
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def decode_varint(buf: bytes | bytearray | memoryview, pos: int) -> tuple[int, int]:
    """Decode a varint starting at ``pos``; return ``(value, next_pos)``."""
    try:
        b = buf[pos]
        if b < 0x80:
            return b, pos + 1
        result = b & 0x7F
        shift = 7
        pos += 1
        while True:
            b = buf[pos]
            pos += 1
            result |= (b & 0x7F) << shift
            if b < 0x80:
                return result, pos
            shift += 7
            if shift > 70:
                raise CorruptionError("varint too long")
    except IndexError:
        raise CorruptionError("truncated varint") from None


def varint_size(n: int) -> int:
    """Number of bytes :func:`encode_varint` produces for ``n``."""
    size = 1
    while n >= 0x80:
        n >>= 7
        size += 1
    return size


def zigzag(n: int) -> int:
    """Map a signed integer onto a non-negative one (0,-1,1,-2 -> 0,1,2,3)."""
    return (n << 1) if n >= 0 else ((-n << 1) - 1)


def unzigzag(n: int) -> int:
    """Inverse of :func:`zigzag`."""
    return (n >> 1) if not (n & 1) else -((n + 1) >> 1)


def serialize_record(values: Sequence[Value]) -> bytes:
    """Serialize a row of Python values into the record format."""
    parts: list[bytes] = [encode_varint(len(values))]
    append = parts.append
    for v in values:
        if v is None:
            append(b"\x00")
        elif type(v) is int or type(v) is bool:
            v = int(v)
            if v == 0:
                append(b"\x04")
            elif v == 1:
                append(b"\x05")
            else:
                if v < INT64_MIN or v > INT64_MAX:
                    raise ExecutionError("integer overflow: value does not fit in 64 bits")
                append(b"\x01")
                append(encode_varint(zigzag(v)))
        elif type(v) is float:
            append(b"\x02")
            append(_DOUBLE.pack(v))
        elif type(v) is str:
            data = v.encode("utf-8")
            append(b"\x03")
            append(encode_varint(len(data)))
            append(data)
        else:
            raise ExecutionError(f"cannot store value of Python type {type(v).__name__}")
    return b"".join(parts)


def deserialize_record(buf: bytes | bytearray | memoryview) -> tuple[Value, ...]:
    """Decode a record produced by :func:`serialize_record` into a tuple."""
    n, pos = decode_varint(buf, 0)
    out: list[Value] = []
    append = out.append
    try:
        for _ in range(n):
            tag = buf[pos]
            pos += 1
            if tag == TAG_NULL:
                append(None)
            elif tag == TAG_ZERO:
                append(0)
            elif tag == TAG_ONE:
                append(1)
            elif tag == TAG_INT:
                z, pos = decode_varint(buf, pos)
                append(unzigzag(z))
            elif tag == TAG_REAL:
                append(_DOUBLE.unpack_from(buf, pos)[0])
                pos += 8
            elif tag == TAG_TEXT:
                length, pos = decode_varint(buf, pos)
                end = pos + length
                if end > len(buf):
                    raise CorruptionError("truncated text value in record")
                append(bytes(buf[pos:end]).decode("utf-8"))
                pos = end
            else:
                raise CorruptionError(f"unknown record type tag {tag}")
    except (IndexError, struct.error):
        raise CorruptionError("truncated record") from None
    return tuple(out)
