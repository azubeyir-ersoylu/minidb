"""Phase 1: pager, file header, buffer pool, free list and checksums."""

from __future__ import annotations

import pytest

from minidb.constants import FILE_MAGIC, PAGE_SIZE, USABLE_PAGE_SIZE
from minidb.errors import CorruptionError, StorageError
from minidb.storage.page import FreePage, Node, OverflowPage
from minidb.storage.pager import Pager, make_page_image, verify_page_image


def _leaf(*keys: bytes) -> Node:
    node = Node(is_leaf=True)
    for k in keys:
        node.keys.append(k)
        node.vals.append(b"v" + k)
    node.nbytes = node.recompute_size()
    return node


@pytest.fixture
def path(tmp_path):
    return tmp_path / "pager.db"


def test_new_file_has_header_after_commit(path):
    pager = Pager(path)
    try:
        assert pager.is_new
        pager.begin()
        pgno = pager.allocate(_leaf(b"a"))
        pager.commit()
        assert pgno == 1
    finally:
        pager.close()
    data = path.read_bytes()
    assert len(data) == 2 * PAGE_SIZE
    assert data[:16] == FILE_MAGIC


def test_pages_persist_across_reopen(path):
    with_pages = {}
    pager = Pager(path)
    try:
        pager.begin()
        for i in range(10):
            with_pages[pager.allocate(_leaf(bytes([i]) * 3))] = bytes([i]) * 3
        pager.commit()
    finally:
        pager.close()
    pager = Pager(path)
    try:
        assert not pager.is_new
        assert pager.page_count == 11
        for pgno, key in with_pages.items():
            node = pager.get(pgno)
            assert isinstance(node, Node) and node.keys == [key]
    finally:
        pager.close()


def test_checksum_round_trip():
    image = make_page_image(b"hello")
    assert len(image) == PAGE_SIZE
    assert verify_page_image(image, 1)[:5] == b"hello"
    broken = bytearray(image)
    broken[100] ^= 0xFF
    with pytest.raises(CorruptionError, match="checksum"):
        verify_page_image(bytes(broken), 1)


def test_corrupted_page_is_detected_on_read(path):
    pager = Pager(path)
    pager.begin()
    pgno = pager.allocate(_leaf(b"key"))
    pager.commit()
    pager.close()
    raw = bytearray(path.read_bytes())
    raw[pgno * PAGE_SIZE + 20] ^= 0x55
    path.write_bytes(bytes(raw))
    pager = Pager(path)
    try:
        with pytest.raises(CorruptionError, match="checksum mismatch"):
            pager.get(pgno)
    finally:
        pager.close()


def test_corrupted_header_is_detected(path):
    pager = Pager(path)
    pager.begin()
    pager.allocate(_leaf(b"x"))
    pager.commit()
    pager.close()
    raw = bytearray(path.read_bytes())
    raw[30] ^= 0x01
    path.write_bytes(bytes(raw))
    with pytest.raises(CorruptionError):
        Pager(path)


def test_bad_magic_is_rejected(path):
    path.write_bytes(make_page_image(b"NOT A DATABASE FILE AT ALL") + b"\x00" * PAGE_SIZE)
    with pytest.raises(CorruptionError, match="magic"):
        Pager(path)


def test_free_list_reuses_pages(path):
    pager = Pager(path)
    try:
        pager.begin()
        pages = [pager.allocate(_leaf(bytes([i]))) for i in range(5)]
        pager.commit()
        pager.begin()
        pager.free(pages[1])
        pager.free(pages[3])
        pager.commit()
        assert pager.freelist_count == 2
        count_before = pager.page_count
        pager.begin()
        a = pager.allocate(_leaf(b"n1"))
        b = pager.allocate(_leaf(b"n2"))
        c = pager.allocate(_leaf(b"n3"))
        pager.commit()
        assert {a, b} == {pages[1], pages[3]}
        assert c == count_before
        assert pager.freelist_count == 0
    finally:
        pager.close()


def test_free_list_survives_reopen(path):
    pager = Pager(path)
    pager.begin()
    pages = [pager.allocate(_leaf(bytes([i]))) for i in range(4)]
    pager.free(pages[2])
    pager.commit()
    pager.close()
    pager = Pager(path)
    try:
        assert pager.freelist_head == pages[2]
        assert isinstance(pager.get(pages[2]), FreePage)
        pager.begin()
        assert pager.allocate(_leaf(b"z")) == pages[2]
        pager.commit()
    finally:
        pager.close()


def test_lru_eviction_keeps_cache_bounded(path):
    pager = Pager(path, cache_pages=8)
    try:
        pager.begin()
        pages = [pager.allocate(_leaf(i.to_bytes(2, "big"))) for i in range(50)]
        pager.commit()
        assert pager.cached_page_count() <= 8
        for p in pages:
            pager.get(p)
        assert pager.cached_page_count() <= 8
        assert pager.stats["evictions"] > 0
        # The most recently used page is a cache hit.
        hits = pager.stats["hits"]
        pager.get(pages[-1])
        assert pager.stats["hits"] == hits + 1
    finally:
        pager.close()


def test_dirty_pages_are_never_evicted(path):
    pager = Pager(path, cache_pages=8)
    try:
        pager.begin()
        pages = [pager.allocate(_leaf(i.to_bytes(2, "big"))) for i in range(40)]
        assert len(pager.dirty_page_numbers()) == 40
        for i, p in enumerate(pages):
            assert pager.get(p).keys == [i.to_bytes(2, "big")]
        pager.commit()
        assert pager.dirty_page_numbers() == []
    finally:
        pager.close()


def test_rollback_discards_changes(path):
    pager = Pager(path)
    try:
        pager.begin()
        p = pager.allocate(_leaf(b"orig"))
        pager.commit()
        pager.begin()
        node = pager.get_for_write(p)
        node.keys[0] = b"changed"
        q = pager.allocate(_leaf(b"new"))
        assert pager.page_count == q + 1
        pager.rollback()
        assert pager.get(p).keys == [b"orig"]
        assert pager.page_count == q
    finally:
        pager.close()


def test_statement_rollback_keeps_earlier_statements(path):
    pager = Pager(path)
    try:
        pager.begin()
        p = pager.allocate(_leaf(b"one"))
        pager.commit()
        pager.begin()
        pager.begin_statement()
        pager.get_for_write(p).keys[0] = b"two"
        pager.release_statement()
        pager.begin_statement()
        pager.get_for_write(p).keys[0] = b"three"
        extra = pager.allocate(_leaf(b"tmp"))
        pager.rollback_statement()
        assert pager.get(p).keys == [b"two"]
        assert pager.page_count == extra
        pager.commit()
        assert pager.get(p).keys == [b"two"]
    finally:
        pager.close()


def test_write_outside_transaction_fails(path):
    pager = Pager(path)
    try:
        with pytest.raises(StorageError):
            pager.allocate(_leaf(b"a"))
    finally:
        pager.close()


def test_out_of_range_page(path):
    pager = Pager(path)
    try:
        with pytest.raises(CorruptionError):
            pager.get(99)
    finally:
        pager.close()


def test_overflow_page_round_trip(path):
    pager = Pager(path)
    try:
        pager.begin()
        payload = bytes(range(256)) * 10
        p = pager.allocate(OverflowPage(0, payload))
        pager.commit()
    finally:
        pager.close()
    pager = Pager(path)
    try:
        page = pager.get(p)
        assert isinstance(page, OverflowPage)
        assert page.payload == payload and page.next_page == 0
    finally:
        pager.close()


def test_usable_size_constant():
    assert USABLE_PAGE_SIZE == PAGE_SIZE - 4
