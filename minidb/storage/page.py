"""In-memory page objects and their on-disk (de)serialization.

The buffer pool caches *parsed* page objects instead of raw bytes, so a hot
B+Tree node is decoded once and then manipulated as Python lists.  A page
is serialized back to bytes only when it has to be written (commit).

Page layouts (all integers big-endian, ``USABLE_PAGE_SIZE`` bytes followed
by a 4 byte CRC32 appended by the pager):

B+Tree node::

    u8   type        (PAGE_TYPE_LEAF or PAGE_TYPE_INTERNAL)
    u16  cell count
    u32  link        (leaf: next leaf page, 0 = none;
                      internal: right-most child)
    cells, packed back to back:
      leaf:      varint key_len, key, u8 flag,
                 flag 0: varint value_len, value
                 flag 1: u32 total_len, u32 first overflow page
      internal:  u32 left child, varint key_len, key

Overflow page::

    u8 type, u32 next overflow page (0 = last), u16 payload length, payload

Free page::

    u8 type, u32 next free page (0 = end of free list)
"""

from __future__ import annotations

import struct
from typing import NamedTuple, Union

from minidb.constants import (
    NODE_HEADER_SIZE,
    OVERFLOW_HEADER_SIZE,
    PAGE_TYPE_FREE,
    PAGE_TYPE_INTERNAL,
    PAGE_TYPE_LEAF,
    PAGE_TYPE_OVERFLOW,
    USABLE_PAGE_SIZE,
)
from minidb.errors import CorruptionError
from minidb.storage.record import decode_varint, encode_varint, varint_size

_NODE_HDR = struct.Struct(">BHI")
_U32 = struct.Struct(">I")
_OVF_REF = struct.Struct(">II")
_OVF_HDR = struct.Struct(">BIH")
_FREE_HDR = struct.Struct(">BI")


class OverflowRef(NamedTuple):
    """Leaf value stored out of line in a chain of overflow pages."""

    total_len: int
    first_page: int


LeafValue = Union[bytes, OverflowRef]


def leaf_cell_size(key: bytes, value: LeafValue) -> int:
    """Serialized size of one leaf cell."""
    n = varint_size(len(key)) + len(key) + 1
    if type(value) is bytes:
        return n + varint_size(len(value)) + len(value)
    return n + 8


def internal_cell_size(key: bytes) -> int:
    """Serialized size of one internal cell (child pointer + key)."""
    return 4 + varint_size(len(key)) + len(key)


class Node:
    """A B+Tree node (leaf or internal) held in the buffer pool.

    Attributes:
        is_leaf: leaf or internal node.
        keys: sorted list of keys.
        vals: leaf only, one value per key.
        children: internal only, ``len(keys) + 1`` child page numbers.
        next_leaf: leaf only, page number of the right sibling (0 = none).
        nbytes: current serialized size, maintained incrementally.
    """

    __slots__ = ("is_leaf", "keys", "vals", "children", "next_leaf", "nbytes")

    def __init__(self, is_leaf: bool) -> None:
        self.is_leaf = is_leaf
        self.keys: list[bytes] = []
        self.vals: list[LeafValue] = []
        self.children: list[int] = []
        self.next_leaf = 0
        self.nbytes = NODE_HEADER_SIZE

    def clone(self) -> "Node":
        n = Node(self.is_leaf)
        n.keys = list(self.keys)
        n.vals = list(self.vals)
        n.children = list(self.children)
        n.next_leaf = self.next_leaf
        n.nbytes = self.nbytes
        return n

    def recompute_size(self) -> int:
        """Recalculate :attr:`nbytes` from scratch (used by invariant checks)."""
        if self.is_leaf:
            total = NODE_HEADER_SIZE + sum(leaf_cell_size(k, v) for k, v in zip(self.keys, self.vals))
        else:
            total = NODE_HEADER_SIZE + sum(internal_cell_size(k) for k in self.keys)
        return total

    def serialize(self) -> bytes:
        parts: list[bytes] = []
        append = parts.append
        if self.is_leaf:
            append(_NODE_HDR.pack(PAGE_TYPE_LEAF, len(self.keys), self.next_leaf))
            for k, v in zip(self.keys, self.vals):
                append(encode_varint(len(k)))
                append(k)
                if type(v) is bytes:
                    append(b"\x00")
                    append(encode_varint(len(v)))
                    append(v)
                else:
                    append(b"\x01")
                    append(_OVF_REF.pack(v.total_len, v.first_page))
        else:
            append(_NODE_HDR.pack(PAGE_TYPE_INTERNAL, len(self.keys), self.children[-1]))
            for k, c in zip(self.keys, self.children):
                append(_U32.pack(c))
                append(encode_varint(len(k)))
                append(k)
        data = b"".join(parts)
        if len(data) > USABLE_PAGE_SIZE:
            raise CorruptionError(f"node of {len(data)} bytes does not fit in a page")
        return data


def parse_node(data: bytes) -> Node:
    """Decode a leaf or internal node page."""
    ptype, ncells, link = _NODE_HDR.unpack_from(data, 0)
    pos = NODE_HEADER_SIZE
    node = Node(ptype == PAGE_TYPE_LEAF)
    keys = node.keys
    try:
        if node.is_leaf:
            vals = node.vals
            for _ in range(ncells):
                klen, pos = decode_varint(data, pos)
                keys.append(bytes(data[pos : pos + klen]))
                pos += klen
                flag = data[pos]
                pos += 1
                if flag == 0:
                    vlen, pos = decode_varint(data, pos)
                    vals.append(bytes(data[pos : pos + vlen]))
                    pos += vlen
                else:
                    vals.append(OverflowRef(*_OVF_REF.unpack_from(data, pos)))
                    pos += 8
            node.next_leaf = link
        else:
            children = node.children
            for _ in range(ncells):
                children.append(_U32.unpack_from(data, pos)[0])
                pos += 4
                klen, pos = decode_varint(data, pos)
                keys.append(bytes(data[pos : pos + klen]))
                pos += klen
            children.append(link)
    except (IndexError, struct.error):
        raise CorruptionError("truncated B+Tree node") from None
    if pos > USABLE_PAGE_SIZE:
        raise CorruptionError("B+Tree node overruns its page")
    node.nbytes = pos
    return node


class OverflowPage:
    """One link of an overflow chain holding part of a large value."""

    __slots__ = ("next_page", "payload")

    def __init__(self, next_page: int, payload: bytes) -> None:
        self.next_page = next_page
        self.payload = payload

    def clone(self) -> "OverflowPage":
        return OverflowPage(self.next_page, self.payload)

    def serialize(self) -> bytes:
        return _OVF_HDR.pack(PAGE_TYPE_OVERFLOW, self.next_page, len(self.payload)) + self.payload


def parse_overflow(data: bytes) -> OverflowPage:
    _, nxt, length = _OVF_HDR.unpack_from(data, 0)
    if OVERFLOW_HEADER_SIZE + length > USABLE_PAGE_SIZE:
        raise CorruptionError("overflow page length out of range")
    return OverflowPage(nxt, bytes(data[OVERFLOW_HEADER_SIZE : OVERFLOW_HEADER_SIZE + length]))


class FreePage:
    """A page on the free list."""

    __slots__ = ("next_free",)

    def __init__(self, next_free: int) -> None:
        self.next_free = next_free

    def clone(self) -> "FreePage":
        return FreePage(self.next_free)

    def serialize(self) -> bytes:
        return _FREE_HDR.pack(PAGE_TYPE_FREE, self.next_free)


PageObject = Union[Node, OverflowPage, FreePage]


def parse_page(data: bytes) -> PageObject:
    """Dispatch on the type byte and decode a non-header page."""
    ptype = data[0]
    if ptype == PAGE_TYPE_LEAF or ptype == PAGE_TYPE_INTERNAL:
        return parse_node(data)
    if ptype == PAGE_TYPE_OVERFLOW:
        return parse_overflow(data)
    if ptype == PAGE_TYPE_FREE:
        return FreePage(_FREE_HDR.unpack_from(data, 0)[1])
    raise CorruptionError(f"unknown page type 0x{ptype:02x}")
