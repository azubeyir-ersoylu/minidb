"""Phase 3: B+Tree insert/search/delete, splits, merges, cursors and stress."""

from __future__ import annotations

import random
from bisect import bisect_left

import pytest

from minidb.constants import MAX_INLINE_VALUE, MAX_KEY_SIZE
from minidb.errors import DuplicateKeyError, KeyTooLargeError
from minidb.storage.btree import BTree
from minidb.storage.page import Node
from minidb.storage.pager import Pager


@pytest.fixture
def pager(tmp_path):
    p = Pager(tmp_path / "tree.db", cache_pages=64)
    p.begin()
    yield p
    p.close()


def k(i: int, width: int = 8) -> bytes:
    return i.to_bytes(width, "big")


def depth(tree: BTree) -> int:
    d = 1
    node = tree.pager.get(tree.root)
    while not node.is_leaf:
        node = tree.pager.get(node.children[0])
        d += 1
    return d


def test_empty_tree(pager):
    tree = BTree.create(pager)
    assert tree.get(b"x") is None
    assert list(tree.scan()) == []
    assert tree.first_key() is None and tree.last_key() is None
    assert tree.check_invariants() == 0
    assert not tree.delete(b"x")


def test_insert_and_get(pager):
    tree = BTree.create(pager)
    for i in range(100):
        tree.insert(k(i), b"value-%d" % i)
    for i in range(100):
        assert tree.get(k(i)) == b"value-%d" % i
    assert tree.get(k(1000)) is None
    assert tree.check_invariants() == 100


def test_duplicate_key_rejected_and_replace(pager):
    tree = BTree.create(pager)
    tree.insert(b"a", b"1")
    with pytest.raises(DuplicateKeyError):
        tree.insert(b"a", b"2")
    tree.insert(b"a", b"3", replace=True)
    assert tree.get(b"a") == b"3"


def test_key_too_large(pager):
    tree = BTree.create(pager)
    tree.insert(b"x" * MAX_KEY_SIZE, b"ok")
    with pytest.raises(KeyTooLargeError):
        tree.insert(b"x" * (MAX_KEY_SIZE + 1), b"")


def test_splits_grow_tree_and_keep_order(pager):
    tree = BTree.create(pager)
    order = list(range(5000))
    random.Random(1).shuffle(order)
    for i in order:
        tree.insert(k(i), b"v" * 20)
    assert depth(tree) >= 2
    assert tree.check_invariants() == 5000
    assert [key for key, _ in tree.scan()] == [k(i) for i in range(5000)]
    assert tree.first_key() == k(0) and tree.last_key() == k(4999)


def test_long_keys_make_deep_tree(pager):
    tree = BTree.create(pager)
    keys = sorted({random.Random(3).randbytes(400) + k(i) for i in range(3000)})
    for key in keys:
        tree.insert(key, b"")
    assert depth(tree) >= 3
    assert tree.check_invariants() == len(keys)


def test_delete_everything_merges_back_to_single_leaf(pager):
    tree = BTree.create(pager)
    n = 4000
    for i in range(n):
        tree.insert(k(i), b"payload" * 5)
    order = list(range(n))
    random.Random(2).shuffle(order)
    for j, i in enumerate(order):
        assert tree.delete(k(i))
        if j % 500 == 0:
            tree.check_invariants()
    assert tree.check_invariants() == 0
    root = pager.get(tree.root)
    assert isinstance(root, Node) and root.is_leaf and root.keys == []
    # All other pages went back to the free list.
    assert pager.freelist_count == pager.page_count - 2


def test_freed_pages_are_reused(pager):
    tree = BTree.create(pager)
    for i in range(3000):
        tree.insert(k(i), b"x" * 30)
    size_after_first_fill = pager.page_count
    for i in range(3000):
        tree.delete(k(i))
    for i in range(3000):
        tree.insert(k(i), b"x" * 30)
    assert pager.page_count <= size_after_first_fill + 2


def test_range_scan_bounds(pager):
    tree = BTree.create(pager)
    for i in range(0, 1000, 2):
        tree.insert(k(i), k(i))
    got = [key for key, _ in tree.scan(lo=k(100), hi=k(110))]
    assert got == [k(i) for i in (100, 102, 104, 106, 108)]
    got = [key for key, _ in tree.scan(lo=k(100), hi=k(110), lo_inclusive=False, hi_inclusive=True)]
    assert got == [k(i) for i in (102, 104, 106, 108, 110)]
    got = [key for key, _ in tree.scan(lo=k(101), hi=k(105))]
    assert got == [k(102), k(104)]
    assert [key for key, _ in tree.scan(lo=k(5000))] == []
    assert len(list(tree.scan(hi=k(10)))) == 5


def test_prefix_scan(pager):
    tree = BTree.create(pager)
    for word in [b"apple", b"apply", b"apt", b"banana", b"ap"]:
        tree.insert(word, b"")
    assert [key for key, _ in tree.scan_prefix(b"app")] == [b"apple", b"apply"]


def test_cursor(pager):
    tree = BTree.create(pager)
    for i in range(0, 3000, 3):
        tree.insert(k(i), b"%d" % i)
    cur = tree.cursor().seek(k(1000))
    seen = []
    while cur.valid and len(seen) < 4:
        seen.append((cur.key, cur.value))
        cur.next()
    assert seen == [(k(i), b"%d" % i) for i in (1002, 1005, 1008, 1011)]
    cur = tree.cursor().first()
    assert cur.key == k(0)
    cur = tree.cursor().seek(k(99999))
    assert not cur.valid


def test_overflow_values(pager):
    tree = BTree.create(pager)
    big = {i: random.Random(i).randbytes(MAX_INLINE_VALUE * (i % 7 + 1) + i) for i in range(60)}
    for i, v in big.items():
        tree.insert(k(i), v)
    assert tree.check_invariants() == 60
    for i, v in big.items():
        assert tree.get(k(i)) == v
    assert dict((key, v) for key, v in tree.scan()) == {k(i): v for i, v in big.items()}
    free_before = pager.freelist_count
    for i in range(0, 60, 2):
        tree.delete(k(i))
    assert pager.freelist_count > free_before
    tree.insert(k(1), b"small", replace=True)
    assert tree.get(k(1)) == b"small"
    assert tree.check_invariants() == 30


def test_persistence(tmp_path):
    path = tmp_path / "persist.db"
    pager = Pager(path)
    pager.begin()
    tree = BTree.create(pager)
    for i in range(2000):
        tree.insert(k(i), b"row %d" % i)
    root = tree.root
    pager.commit()
    pager.close()
    pager = Pager(path)
    try:
        tree = BTree(pager, root)
        assert tree.check_invariants() == 2000
        assert tree.get(k(1234)) == b"row 1234"
    finally:
        pager.close()


def test_drop_and_clear(pager):
    tree = BTree.create(pager)
    for i in range(2000):
        tree.insert(k(i), b"z" * 50)
    used = len(tree.page_numbers())
    tree.clear()
    assert tree.check_invariants() == 0
    assert pager.freelist_count == used - 1
    tree.drop()
    assert pager.freelist_count == used


def _random_key(rng: random.Random) -> bytes:
    # Mix of short and long keys to exercise byte-based splitting.
    if rng.random() < 0.1:
        return rng.randbytes(rng.randint(100, 400))
    return rng.randint(0, 20000).to_bytes(4, "big")


def _random_value(rng: random.Random) -> bytes:
    r = rng.random()
    if r < 0.02:
        return rng.randbytes(rng.randint(MAX_INLINE_VALUE + 1, 6000))
    return rng.randbytes(rng.randint(0, 60))


@pytest.mark.slow
def test_stress_50k_random_operations(tmp_path):
    """50,000 seeded random operations checked against a dict + sorted list."""
    rng = random.Random(20240601)
    pager = Pager(tmp_path / "stress.db", cache_pages=128)
    try:
        pager.begin()
        tree = BTree.create(pager)
        model: dict[bytes, bytes] = {}
        sorted_keys: list[bytes] = []
        for step in range(1, 50_001):
            op = rng.random()
            if op < 0.45 or not model:
                key, value = _random_key(rng), _random_value(rng)
                if key in model:
                    with pytest.raises(DuplicateKeyError):
                        tree.insert(key, value)
                    tree.insert(key, value, replace=True)
                else:
                    tree.insert(key, value)
                    sorted_keys.insert(bisect_left(sorted_keys, key), key)
                model[key] = value
            elif op < 0.80:
                if rng.random() < 0.8:
                    key = sorted_keys[rng.randrange(len(sorted_keys))]
                else:
                    key = _random_key(rng)
                expected = key in model
                assert tree.delete(key) == expected
                if expected:
                    del model[key]
                    sorted_keys.pop(bisect_left(sorted_keys, key))
            elif op < 0.95:
                key = sorted_keys[rng.randrange(len(sorted_keys))] if rng.random() < 0.7 else _random_key(rng)
                assert tree.get(key) == model.get(key)
            else:
                lo = _random_key(rng)
                hi = _random_key(rng)
                if lo > hi:
                    lo, hi = hi, lo
                got = [key for key, _ in tree.scan(lo=lo, hi=hi)]
                expected_keys = sorted_keys[bisect_left(sorted_keys, lo) : bisect_left(sorted_keys, hi)]
                assert got == expected_keys
            if step % 1000 == 0:
                assert tree.check_invariants() == len(model)
            if step % 5000 == 0:
                pager.commit()
                pager.begin()
        assert tree.check_invariants() == len(model)
        assert list(tree.scan()) == [(key, model[key]) for key in sorted_keys]
        pager.commit()
    finally:
        pager.close()


def test_sequential_inserts_fill_pages(pager):
    """Appends to the right-most leaf keep the left page full (append split)."""
    tree = BTree.create(pager)
    for i in range(5000):
        tree.insert(k(i), b"v" * 20)
    tree.check_invariants()
    leaves = []
    node = pager.get(tree.root)
    while not node.is_leaf:
        node = pager.get(node.children[0])
    while True:
        leaves.append(node)
        if not node.next_leaf:
            break
        node = pager.get(node.next_leaf)
    fill = sum(n.nbytes for n in leaves[:-1]) / (len(leaves[:-1]) * 4092)
    assert fill > 0.95
