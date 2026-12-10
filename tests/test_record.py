"""Phase 2: varints, record serialization, key encoding and overflow chains."""

from __future__ import annotations

import random

import pytest

from minidb.constants import INT64_MAX, INT64_MIN, OVERFLOW_PAYLOAD_SIZE
from minidb.errors import CorruptionError, ExecutionError
from minidb.storage import keys
from minidb.storage.overflow import free_chain, read_chain, write_chain
from minidb.storage.pager import Pager
from minidb.storage.record import (
    decode_varint,
    deserialize_record,
    encode_varint,
    serialize_record,
    unzigzag,
    varint_size,
    zigzag,
)


@pytest.mark.parametrize("n", [0, 1, 127, 128, 255, 300, 16383, 16384, 2**32, 2**64 - 1])
def test_varint_round_trip(n):
    data = encode_varint(n)
    assert len(data) == varint_size(n)
    assert decode_varint(data + b"junk", 0) == (n, len(data))


def test_varint_small_values_use_one_byte():
    assert encode_varint(0) == b"\x00"
    assert encode_varint(127) == b"\x7f"
    assert len(encode_varint(128)) == 2


def test_truncated_varint():
    with pytest.raises(CorruptionError):
        decode_varint(b"\x80\x80", 0)


@pytest.mark.parametrize("n", [0, 1, -1, 2, -2, INT64_MAX, INT64_MIN, 123456789, -987654321])
def test_zigzag(n):
    assert zigzag(n) >= 0
    assert unzigzag(zigzag(n)) == n


def test_record_round_trip_all_types():
    row = (None, 0, 1, -1, 42, INT64_MAX, INT64_MIN, 3.5, -0.25, 1e300, "", "héllo wörld ✓", "x" * 5000)
    assert deserialize_record(serialize_record(row)) == row


def test_record_types_are_preserved():
    out = deserialize_record(serialize_record([1, 1.0, "1"]))
    assert [type(v) for v in out] == [int, float, str]


def test_booleans_stored_as_integers():
    out = deserialize_record(serialize_record([True, False]))
    assert out == (1, 0)
    assert type(out[0]) is int


def test_record_rejects_out_of_range_integer():
    with pytest.raises(ExecutionError, match="overflow"):
        serialize_record([INT64_MAX + 1])


def test_record_rejects_unknown_type():
    with pytest.raises(ExecutionError):
        serialize_record([b"bytes"])


def test_empty_record():
    assert deserialize_record(serialize_record([])) == ()


def test_corrupt_record():
    with pytest.raises(CorruptionError):
        deserialize_record(b"\x01\x09")
    with pytest.raises(CorruptionError):
        deserialize_record(b"\x01\x03\x10ab")


def test_random_records_round_trip():
    rng = random.Random(7)
    for _ in range(500):
        row = []
        for _ in range(rng.randint(0, 12)):
            kind = rng.randint(0, 3)
            if kind == 0:
                row.append(None)
            elif kind == 1:
                row.append(rng.randint(INT64_MIN, INT64_MAX))
            elif kind == 2:
                row.append(rng.uniform(-1e12, 1e12))
            else:
                row.append("".join(chr(rng.randint(32, 0x2FFF)) for _ in range(rng.randint(0, 30))))
        assert list(deserialize_record(serialize_record(row))) == row


# ---------------------------------------------------------------------------
# Key encoding
# ---------------------------------------------------------------------------

def _sql_sort_key(v):
    if v is None:
        return (0, 0)
    if isinstance(v, (int, float)):
        return (1, v)
    return (2, v.encode("utf-8"))


def test_key_order_matches_sql_order():
    rng = random.Random(11)
    values: list = [None, 0, 0.0, -0.0, 1, -1, 0.5, -0.5, 2**53, 2**53 + 1, float(2**53), INT64_MAX,
                    INT64_MIN, float(INT64_MAX), 1e300, -1e300, "", "a", "a\x00", "a\x00b", "ab", "b", "é", "z"]
    for _ in range(300):
        values.append(rng.choice([rng.randint(-10**6, 10**6), rng.uniform(-1e6, 1e6),
                                  rng.randint(INT64_MIN, INT64_MAX),
                                  "".join(rng.choice("ab\x00ç") for _ in range(rng.randint(0, 4)))]))
    for a in values:
        for b in rng.sample(values, 40):
            ka, kb = keys.encode_value(a), keys.encode_value(b)
            sa, sb = _sql_sort_key(a), _sql_sort_key(b)
            assert (ka < kb) == (sa < sb), (a, b)
            assert (ka == kb) == (sa == sb), (a, b)


def test_int_and_real_keys_are_equal():
    assert keys.encode_value(3) == keys.encode_value(3.0)
    assert keys.encode_value(2**63 - 1) != keys.encode_value(float(2**63))


def test_composite_keys_and_prefixes():
    k1 = keys.encode_key(["a", 1])
    k2 = keys.encode_key(["a", 2])
    k3 = keys.encode_key(["ab", 0])
    assert k1 < k2 < k3
    prefix = keys.encode_key(["a"])
    assert k1.startswith(prefix) and k2.startswith(prefix) and not k3.startswith(prefix)
    upper = keys.prefix_upper_bound(prefix)
    assert k1 < upper and k2 < upper and k3 > upper


def test_descending_encoding_reverses_order():
    vals = [None, -5, 0, 2.5, 7, "", "a", "ab", "b"]
    enc = sorted(vals, key=lambda v: keys.encode_desc(v))
    assert enc == list(reversed(vals))


def test_rowid_encoding():
    ids = [INT64_MIN, -5, 0, 1, 2, 1000, INT64_MAX]
    encoded = [keys.encode_rowid(i) for i in ids]
    assert encoded == sorted(encoded)
    for i, e in zip(ids, encoded):
        assert keys.decode_rowid(e) == i
    assert keys.rowid_from_index_key(keys.encode_key(["x"]) + keys.encode_rowid(77)) == 77


# ---------------------------------------------------------------------------
# Overflow chains
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("size", [0, 10, OVERFLOW_PAYLOAD_SIZE, OVERFLOW_PAYLOAD_SIZE + 1, 50_000])
def test_overflow_chain_round_trip(tmp_path, size):
    data = bytes(random.Random(size).getrandbits(8) for _ in range(size))
    pager = Pager(tmp_path / "ovf.db")
    try:
        pager.begin()
        ref = write_chain(pager, data)
        pager.commit()
        assert read_chain(pager, ref) == data
        pager.begin()
        freed = free_chain(pager, ref)
        pager.commit()
        assert freed == max(1, -(-size // OVERFLOW_PAYLOAD_SIZE))
        assert pager.freelist_count == freed
    finally:
        pager.close()
