"""Order-preserving ("memcomparable") key encoding.

B+Tree keys are plain ``bytes`` and are compared with ``bytes`` comparison,
which runs in C and is therefore much faster than comparing Python tuples
of mixed types.  The encoding guarantees::

    encode_key(a) < encode_key(b)  <=>  a < b   (SQL ordering)

with the SQLite ordering ``NULL < numbers < TEXT``.  INTEGER and REAL are
compared numerically with each other, exactly, even above 2**53.

Encoding of one value:

* NULL  -> ``0x05``
* number -> ``0x10`` + 8 byte order-preserving double + 2 byte remainder.
  The double is ``float(value)``; the remainder is ``value - int(double)``
  (always in ``[-1024, 1024]`` for 64-bit integers, 0 for REAL values) and
  breaks ties between integers that round to the same double.
* TEXT -> ``0x20`` + UTF-8 bytes with ``00`` escaped as ``00 FF`` +
  terminator ``00 00``.

Every component is prefix-free, so composite keys are the plain
concatenation of their parts, and flipping every bit of a component
reverses its order (used for ``ORDER BY ... DESC``).
"""

from __future__ import annotations

import math
import struct
from typing import Any, Iterable

TAG_NULL = 0x05
TAG_NUM = 0x10
TAG_TEXT = 0x20

_NUM = struct.Struct(">BQH")
_DOUBLE_BITS = struct.Struct(">Q")
_DOUBLE = struct.Struct(">d")
_ROWID = struct.Struct(">Q")
_SIGN = 1 << 63
_MASK64 = (1 << 64) - 1
_NULL_BYTES = bytes((TAG_NULL,))
_TEXT_TAG = bytes((TAG_TEXT,))
_TEXT_END = b"\x00\x00"

#: Translation table that flips every bit (used for descending keys).
INVERT_TABLE = bytes(255 - i for i in range(256))

ROWID_SIZE = 8


def _encode_number(v: int | float) -> bytes:
    if type(v) is float:
        if v != v:  # NaN never reaches storage, but keep the encoder total
            raise ValueError("NaN cannot be encoded")
        d = v + 0.0  # normalises -0.0 to 0.0
        rem = 0
    else:
        d = float(v)
        rem = v - int(d) if not math.isinf(d) else 0
    bits = _DOUBLE_BITS.unpack(_DOUBLE.pack(d))[0]
    if bits & _SIGN:
        bits = ~bits & _MASK64
    else:
        bits |= _SIGN
    return _NUM.pack(TAG_NUM, bits, rem + 0x8000)


def encode_value(v: Any) -> bytes:
    """Encode a single SQL value."""
    if v is None:
        return _NULL_BYTES
    t = type(v)
    if t is int or t is float or t is bool:
        return _encode_number(v)
    if t is str:
        return _TEXT_TAG + v.encode("utf-8").replace(b"\x00", b"\x00\xff") + _TEXT_END
    raise TypeError(f"cannot encode key value of type {t.__name__}")


def encode_key(values: Iterable[Any]) -> bytes:
    """Encode a tuple of SQL values into one comparable byte string."""
    return b"".join([encode_value(v) for v in values])


def encode_desc(v: Any) -> bytes:
    """Encode a value so that byte order is the *reverse* of SQL order."""
    return encode_value(v).translate(INVERT_TABLE)


def decode_number(data: bytes, offset: int = 0) -> int | float:
    """Decode a number component written by :func:`encode_value`.

    Integers and integral REAL values share an encoding, so an integral
    value always comes back as ``int``.
    """
    tag, bits, rem = _NUM.unpack_from(data, offset)
    if tag != TAG_NUM:
        raise ValueError("not a number key component")
    if bits & _SIGN:
        bits &= ~_SIGN & _MASK64
    else:
        bits = ~bits & _MASK64
    d = _DOUBLE.unpack(_DOUBLE_BITS.pack(bits))[0]
    if math.isfinite(d) and d == int(d):
        return int(d) + (rem - 0x8000)
    return d


def encode_rowid(rowid: int) -> bytes:
    """Encode a signed 64-bit rowid as 8 order-preserving bytes."""
    return _ROWID.pack((rowid + _SIGN) & _MASK64)


def decode_rowid(data: bytes, offset: int = 0) -> int:
    """Decode 8 bytes produced by :func:`encode_rowid`."""
    return _ROWID.unpack_from(data, offset)[0] - _SIGN


def rowid_from_index_key(key: bytes) -> int:
    """Index keys are ``encode_key(columns) + encode_rowid(rowid)``."""
    return _ROWID.unpack_from(key, len(key) - ROWID_SIZE)[0] - _SIGN


def prefix_upper_bound(prefix: bytes) -> bytes | None:
    """Smallest byte string greater than every string starting with ``prefix``.

    Returns ``None`` if no such bound exists (prefix of all ``0xFF``).
    """
    p = bytearray(prefix)
    while p:
        if p[-1] != 0xFF:
            p[-1] += 1
            return bytes(p)
        p.pop()
    return None
