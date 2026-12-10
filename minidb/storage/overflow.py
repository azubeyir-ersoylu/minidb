"""Overflow page chains for values that do not fit inside a B+Tree leaf.

A value longer than :data:`~minidb.constants.MAX_INLINE_VALUE` is cut into
pieces of ``OVERFLOW_PAYLOAD_SIZE`` bytes; each piece goes to its own page
and the pages are linked through their ``next_page`` field.  The leaf only
stores an :class:`~minidb.storage.page.OverflowRef` (total length + first
page number).
"""

from __future__ import annotations

from minidb.constants import OVERFLOW_PAYLOAD_SIZE
from minidb.errors import CorruptionError
from minidb.storage.page import OverflowPage, OverflowRef
from minidb.storage.pager import Pager


def write_chain(pager: Pager, data: bytes) -> OverflowRef:
    """Store ``data`` in freshly allocated overflow pages."""
    chunks = [data[i : i + OVERFLOW_PAYLOAD_SIZE] for i in range(0, len(data), OVERFLOW_PAYLOAD_SIZE)]
    if not chunks:
        chunks = [b""]
    next_page = 0
    # Allocate back to front so each page can point at its successor.
    for chunk in reversed(chunks):
        next_page = pager.allocate(OverflowPage(next_page, chunk))
    return OverflowRef(len(data), next_page)


def read_chain(pager: Pager, ref: OverflowRef) -> bytes:
    """Reassemble a value from its overflow chain."""
    parts: list[bytes] = []
    pgno = ref.first_page
    remaining = ref.total_len
    seen = 0
    while pgno:
        page = pager.get(pgno)
        if not isinstance(page, OverflowPage):
            raise CorruptionError(f"page {pgno} is not an overflow page")
        parts.append(page.payload)
        remaining -= len(page.payload)
        pgno = page.next_page
        seen += 1
        if seen > pager.page_count:
            raise CorruptionError("cycle in overflow chain")
    data = b"".join(parts)
    if len(data) != ref.total_len:
        raise CorruptionError("overflow chain length does not match its reference")
    return data


def free_chain(pager: Pager, ref: OverflowRef) -> int:
    """Return every page of the chain to the free list; returns the count."""
    pgno = ref.first_page
    count = 0
    while pgno:
        page = pager.get(pgno)
        if not isinstance(page, OverflowPage):
            raise CorruptionError(f"page {pgno} is not an overflow page")
        nxt = page.next_page
        pager.free(pgno)
        pgno = nxt
        count += 1
    return count
