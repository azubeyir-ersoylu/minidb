"""A disk-based B+Tree mapping ``bytes`` keys to ``bytes`` values.

Design

* All entries live in the leaves; internal nodes only hold *separator*
  keys.  For an internal node with keys ``k0..kn-1`` and children
  ``c0..cn``, every key in ``ci`` is ``< ki`` and every key in ``ci+1`` is
  ``>= ki``.
* Leaves are linked left-to-right (``next_leaf``) so range scans never go
  back up the tree.
* Node capacity is measured in bytes (keys have variable length).  A node
  that grows past the usable page size is split at its byte midpoint; a
  non-root node that shrinks below ``NODE_UNDERFLOW_BYTES`` is merged with
  a sibling or, if the two do not fit in one page, the entries are
  redistributed evenly between them.
* The root page number never changes: when the root splits, its content
  moves to a new page and the root becomes the parent of the two halves;
  when an internal root is left with a single child, the child is pulled
  up into the root.  The catalog can therefore store root page numbers
  permanently.
* Values longer than ``MAX_INLINE_VALUE`` live in overflow chains.

Tables use rowid keys (8 bytes); indexes use ``encode_key(columns) +
encode_rowid(rowid)`` keys with empty values.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from typing import Iterator, Optional

from minidb.constants import (
    MAX_INLINE_VALUE,
    MAX_KEY_SIZE,
    NODE_HEADER_SIZE,
    NODE_UNDERFLOW_BYTES,
    USABLE_PAGE_SIZE,
)
from minidb.errors import CorruptionError, DuplicateKeyError, KeyTooLargeError
from minidb.storage.overflow import free_chain, read_chain, write_chain
from minidb.storage.page import LeafValue, Node, OverflowRef, internal_cell_size, leaf_cell_size
from minidb.storage.pager import Pager

Split = Optional[tuple[bytes, int]]


def _split_point(sizes: list[int]) -> int:
    """Index ``m`` such that ``sizes[:m]`` holds about half of the bytes."""
    half = sum(sizes) / 2
    acc = 0
    for i, s in enumerate(sizes):
        acc += s
        if acc >= half:
            return i + 1
    return len(sizes)


class BTree:
    """A B+Tree whose root lives at a fixed page number."""

    def __init__(self, pager: Pager, root: int) -> None:
        self.pager = pager
        self.root = root

    @classmethod
    def create(cls, pager: Pager) -> "BTree":
        """Allocate an empty tree (a single empty root leaf)."""
        return cls(pager, pager.allocate(Node(is_leaf=True)))

    # ------------------------------------------------------------------
    # Values
    # ------------------------------------------------------------------
    def _store_value(self, value: bytes) -> LeafValue:
        if len(value) > MAX_INLINE_VALUE:
            return write_chain(self.pager, value)
        return value

    def _load_value(self, stored: LeafValue) -> bytes:
        if type(stored) is bytes:
            return stored
        return read_chain(self.pager, stored)  # type: ignore[arg-type]

    def _free_value(self, stored: LeafValue) -> None:
        if type(stored) is not bytes:
            free_chain(self.pager, stored)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------
    def _find_leaf(self, key: bytes) -> tuple[int, Node]:
        pgno = self.root
        node = self.pager.get(pgno)
        while not node.is_leaf:  # type: ignore[union-attr]
            pgno = node.children[bisect_right(node.keys, key)]  # type: ignore[union-attr]
            node = self.pager.get(pgno)
        return pgno, node  # type: ignore[return-value]

    def get(self, key: bytes) -> bytes | None:
        """Return the value stored under ``key`` or ``None``."""
        _, leaf = self._find_leaf(key)
        keys = leaf.keys
        i = bisect_left(keys, key)
        if i < len(keys) and keys[i] == key:
            return self._load_value(leaf.vals[i])
        return None

    def contains(self, key: bytes) -> bool:
        _, leaf = self._find_leaf(key)
        i = bisect_left(leaf.keys, key)
        return i < len(leaf.keys) and leaf.keys[i] == key

    def first_key(self) -> bytes | None:
        node = self.pager.get(self.root)
        while not node.is_leaf:  # type: ignore[union-attr]
            node = self.pager.get(node.children[0])  # type: ignore[union-attr]
        return node.keys[0] if node.keys else None  # type: ignore[union-attr]

    def last_key(self) -> bytes | None:
        node = self.pager.get(self.root)
        while not node.is_leaf:  # type: ignore[union-attr]
            node = self.pager.get(node.children[-1])  # type: ignore[union-attr]
        return node.keys[-1] if node.keys else None  # type: ignore[union-attr]

    # ------------------------------------------------------------------
    # Insert
    # ------------------------------------------------------------------
    def insert(self, key: bytes, value: bytes, replace: bool = False) -> None:
        """Insert ``key -> value``.

        Raises :class:`DuplicateKeyError` if the key exists and ``replace``
        is false; with ``replace`` the old value is overwritten.
        """
        if len(key) > MAX_KEY_SIZE:
            raise KeyTooLargeError(f"key of {len(key)} bytes exceeds the {MAX_KEY_SIZE} byte limit")
        split = self._insert(self.root, key, value, replace, True)
        if split is not None:
            self._grow_root(split)

    def _insert(self, pgno: int, key: bytes, value: bytes, replace: bool, rightmost: bool) -> Split:
        pager = self.pager
        node: Node = pager.get(pgno)  # type: ignore[assignment]
        if node.is_leaf:
            keys = node.keys
            i = bisect_left(keys, key)
            if i < len(keys) and keys[i] == key:
                if not replace:
                    raise DuplicateKeyError("key already exists")
                stored = self._store_value(value)
                node = pager.get_for_write(pgno)  # type: ignore[assignment]
                old = node.vals[i]
                node.vals[i] = stored
                node.nbytes += leaf_cell_size(key, stored) - leaf_cell_size(key, old)
                self._free_value(old)
            else:
                stored = self._store_value(value)
                node = pager.get_for_write(pgno)  # type: ignore[assignment]
                node.keys.insert(i, key)
                node.vals.insert(i, stored)
                node.nbytes += leaf_cell_size(key, stored)
            if node.nbytes > USABLE_PAGE_SIZE:
                append = rightmost and i == len(node.keys) - 1
                return self._split_leaf(node, append)
            return None
        i = bisect_right(node.keys, key)
        last = i == len(node.children) - 1
        split = self._insert(node.children[i], key, value, replace, rightmost and last)
        if split is None:
            return None
        sep, right = split
        node = pager.get_for_write(pgno)  # type: ignore[assignment]
        node.keys.insert(i, sep)
        node.children.insert(i + 1, right)
        node.nbytes += internal_cell_size(sep)
        if node.nbytes > USABLE_PAGE_SIZE:
            return self._split_internal(node, append=rightmost and last)
        return None

    def _split_leaf(self, node: Node, append: bool = False) -> tuple[bytes, int]:
        """Split a full leaf.

        Normally the split is at the byte midpoint.  When the new key was
        appended to the right-most leaf (ascending inserts, e.g. rowids) the
        left node is kept full and only the new key moves right, so
        sequential loads produce ~100% full pages instead of ~50%.
        """
        sizes = [leaf_cell_size(k, v) for k, v in zip(node.keys, node.vals)]
        if append:
            m = len(sizes) - 1
        else:
            m = min(max(1, _split_point(sizes)), len(sizes) - 1)
        right = Node(is_leaf=True)
        right.keys = node.keys[m:]
        right.vals = node.vals[m:]
        right.next_leaf = node.next_leaf
        right.nbytes = NODE_HEADER_SIZE + sum(sizes[m:])
        del node.keys[m:]
        del node.vals[m:]
        node.nbytes = NODE_HEADER_SIZE + sum(sizes[:m])
        right_pgno = self.pager.allocate(right)
        node.next_leaf = right_pgno
        return right.keys[0], right_pgno

    def _split_internal(self, node: Node, append: bool = False) -> tuple[bytes, int]:
        sizes = [internal_cell_size(k) for k in node.keys]
        if append:
            m = len(sizes) - 2  # keep the left node full (ascending inserts)
        else:
            m = min(max(1, _split_point(sizes) - 1), len(sizes) - 2)
        sep = node.keys[m]
        right = Node(is_leaf=False)
        right.keys = node.keys[m + 1 :]
        right.children = node.children[m + 1 :]
        right.nbytes = NODE_HEADER_SIZE + sum(sizes[m + 1 :])
        del node.keys[m:]
        del node.children[m + 1 :]
        node.nbytes = NODE_HEADER_SIZE + sum(sizes[:m])
        return sep, self.pager.allocate(right)

    def _grow_root(self, split: tuple[bytes, int]) -> None:
        """The root split: move its content to a new page, keep its number."""
        sep, right_pgno = split
        root: Node = self.pager.get_for_write(self.root)  # type: ignore[assignment]
        left = Node(root.is_leaf)
        left.keys, left.vals, left.children = root.keys, root.vals, root.children
        left.next_leaf, left.nbytes = root.next_leaf, root.nbytes
        left_pgno = self.pager.allocate(left)
        root.is_leaf = False
        root.keys = [sep]
        root.vals = []
        root.children = [left_pgno, right_pgno]
        root.next_leaf = 0
        root.nbytes = NODE_HEADER_SIZE + internal_cell_size(sep)

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------
    def delete(self, key: bytes) -> bool:
        """Remove ``key``; return whether it was present."""
        found, split = self._delete(self.root, key)
        if split is not None:
            self._grow_root(split)
        if found:
            self._shrink_root()
        return found

    @staticmethod
    def _needs_rebalance(node: Node) -> bool:
        return node.nbytes < NODE_UNDERFLOW_BYTES or not node.keys

    def _delete(self, pgno: int, key: bytes) -> tuple[bool, Split]:
        pager = self.pager
        node: Node = pager.get(pgno)  # type: ignore[assignment]
        if node.is_leaf:
            i = bisect_left(node.keys, key)
            if i == len(node.keys) or node.keys[i] != key:
                return False, None
            node = pager.get_for_write(pgno)  # type: ignore[assignment]
            k = node.keys.pop(i)
            v = node.vals.pop(i)
            node.nbytes -= leaf_cell_size(k, v)
            self._free_value(v)
            return True, None
        i = bisect_right(node.keys, key)
        found, split = self._delete(node.children[i], key)
        if not found:
            return False, None
        if split is not None:
            sep, right = split
            node = pager.get_for_write(pgno)  # type: ignore[assignment]
            node.keys.insert(i, sep)
            node.children.insert(i + 1, right)
            node.nbytes += internal_cell_size(sep)
        else:
            node = pager.get(pgno)  # type: ignore[assignment]
            child: Node = pager.get(node.children[i])  # type: ignore[assignment]
            if self._needs_rebalance(child) and len(node.children) > 1:
                node = pager.get_for_write(pgno)  # type: ignore[assignment]
                self._rebalance(node, i)
        if node.nbytes > USABLE_PAGE_SIZE:
            node = pager.get_for_write(pgno)  # type: ignore[assignment]
            return True, self._split_internal(node)
        return True, None

    def _rebalance(self, parent: Node, i: int) -> None:
        """Fix the under-full child ``i`` of ``parent`` (already writable)."""
        pager = self.pager
        li = i - 1 if i > 0 else i
        ri = li + 1
        left_pgno, right_pgno = parent.children[li], parent.children[ri]
        left: Node = pager.get_for_write(left_pgno)  # type: ignore[assignment]
        right: Node = pager.get_for_write(right_pgno)  # type: ignore[assignment]
        sep = parent.keys[li]
        if left.is_leaf:
            if left.nbytes + right.nbytes - NODE_HEADER_SIZE <= USABLE_PAGE_SIZE:
                left.keys.extend(right.keys)
                left.vals.extend(right.vals)
                left.next_leaf = right.next_leaf
                left.nbytes += right.nbytes - NODE_HEADER_SIZE
                self._remove_from_parent(parent, li)
                pager.free(right_pgno)
                return
            keys = left.keys + right.keys
            vals = left.vals + right.vals
            sizes = [leaf_cell_size(k, v) for k, v in zip(keys, vals)]
            m = min(max(1, _split_point(sizes)), len(keys) - 1)
            left.keys, left.vals = keys[:m], vals[:m]
            right.keys, right.vals = keys[m:], vals[m:]
            left.nbytes = NODE_HEADER_SIZE + sum(sizes[:m])
            right.nbytes = NODE_HEADER_SIZE + sum(sizes[m:])
            new_sep = right.keys[0]
        else:
            if left.nbytes + right.nbytes - NODE_HEADER_SIZE + internal_cell_size(sep) <= USABLE_PAGE_SIZE:
                left.keys.append(sep)
                left.keys.extend(right.keys)
                left.children.extend(right.children)
                left.nbytes += right.nbytes - NODE_HEADER_SIZE + internal_cell_size(sep)
                self._remove_from_parent(parent, li)
                pager.free(right_pgno)
                return
            keys = left.keys + [sep] + right.keys
            children = left.children + right.children
            sizes = [internal_cell_size(k) for k in keys]
            m = min(max(1, _split_point(sizes) - 1), len(keys) - 2)
            left.keys, left.children = keys[:m], children[: m + 1]
            right.keys, right.children = keys[m + 1 :], children[m + 1 :]
            left.nbytes = NODE_HEADER_SIZE + sum(sizes[:m])
            right.nbytes = NODE_HEADER_SIZE + sum(sizes[m + 1 :])
            new_sep = keys[m]
        parent.keys[li] = new_sep
        parent.nbytes += internal_cell_size(new_sep) - internal_cell_size(sep)

    @staticmethod
    def _remove_from_parent(parent: Node, li: int) -> None:
        sep = parent.keys.pop(li)
        parent.children.pop(li + 1)
        parent.nbytes -= internal_cell_size(sep)

    def _shrink_root(self) -> None:
        """Pull the only child of an internal root up into the root page."""
        pager = self.pager
        while True:
            root: Node = pager.get(self.root)  # type: ignore[assignment]
            if root.is_leaf or root.keys:
                return
            child_pgno = root.children[0]
            child: Node = pager.get(child_pgno)  # type: ignore[assignment]
            root = pager.get_for_write(self.root)  # type: ignore[assignment]
            root.is_leaf = child.is_leaf
            root.keys = list(child.keys)
            root.vals = list(child.vals)
            root.children = list(child.children)
            root.next_leaf = child.next_leaf
            root.nbytes = child.nbytes
            pager.free(child_pgno)

    # ------------------------------------------------------------------
    # Scans
    # ------------------------------------------------------------------
    def scan(
        self,
        lo: bytes | None = None,
        hi: bytes | None = None,
        lo_inclusive: bool = True,
        hi_inclusive: bool = False,
    ) -> Iterator[tuple[bytes, bytes]]:
        """Yield ``(key, value)`` pairs in key order within the given bounds.

        The tree must not be modified while the iterator is in use.
        """
        if lo is None:
            node = self.pager.get(self.root)
            while not node.is_leaf:  # type: ignore[union-attr]
                node = self.pager.get(node.children[0])  # type: ignore[union-attr]
            idx = 0
        else:
            _, node = self._find_leaf(lo)  # type: ignore[assignment]
            idx = bisect_left(node.keys, lo) if lo_inclusive else bisect_right(node.keys, lo)  # type: ignore[union-attr]
        load = self._load_value
        get = self.pager.get
        while True:
            keys = node.keys  # type: ignore[union-attr]
            vals = node.vals  # type: ignore[union-attr]
            n = len(keys)
            if hi is None:
                while idx < n:
                    v = vals[idx]
                    yield keys[idx], (v if type(v) is bytes else load(v))
                    idx += 1
            else:
                while idx < n:
                    k = keys[idx]
                    if k > hi or (k == hi and not hi_inclusive):
                        return
                    v = vals[idx]
                    yield k, (v if type(v) is bytes else load(v))
                    idx += 1
            nxt = node.next_leaf  # type: ignore[union-attr]
            if not nxt:
                return
            node = get(nxt)
            idx = 0

    def scan_prefix(self, prefix: bytes) -> Iterator[tuple[bytes, bytes]]:
        """Yield every entry whose key starts with ``prefix``."""
        for k, v in self.scan(lo=prefix):
            if not k.startswith(prefix):
                return
            yield k, v

    def cursor(self) -> "Cursor":
        return Cursor(self)

    def count(self) -> int:
        """Number of entries (walks every leaf)."""
        node = self.pager.get(self.root)
        while not node.is_leaf:  # type: ignore[union-attr]
            node = self.pager.get(node.children[0])  # type: ignore[union-attr]
        total = 0
        while True:
            total += len(node.keys)  # type: ignore[union-attr]
            if not node.next_leaf:  # type: ignore[union-attr]
                return total
            node = self.pager.get(node.next_leaf)  # type: ignore[union-attr]

    def __len__(self) -> int:
        return self.count()

    # ------------------------------------------------------------------
    # Whole-tree operations
    # ------------------------------------------------------------------
    def page_numbers(self) -> list[int]:
        """Every page owned by the tree (nodes and overflow pages)."""
        out: list[int] = []
        stack = [self.root]
        while stack:
            pgno = stack.pop()
            out.append(pgno)
            node: Node = self.pager.get(pgno)  # type: ignore[assignment]
            if node.is_leaf:
                for v in node.vals:
                    if type(v) is not bytes:
                        p = v.first_page  # type: ignore[union-attr]
                        while p:
                            out.append(p)
                            p = self.pager.get(p).next_page  # type: ignore[union-attr]
            else:
                stack.extend(node.children)
        return out

    def drop(self) -> None:
        """Free every page of the tree, the root included."""
        for pgno in self.page_numbers():
            self.pager.free(pgno)

    def clear(self) -> None:
        """Remove every entry but keep the (now empty) root page."""
        pages = self.page_numbers()
        for pgno in pages:
            if pgno != self.root:
                self.pager.free(pgno)
        self.pager.put(self.root, Node(is_leaf=True))

    # ------------------------------------------------------------------
    # Invariants
    # ------------------------------------------------------------------
    def check_invariants(self) -> int:
        """Validate the structure of the tree; return the number of entries.

        Checked: keys strictly increasing and inside the separator bounds
        of their subtree, internal nodes have ``len(keys) + 1`` children and
        at least one key, non-root leaves are non-empty, every leaf is at
        the same depth, node sizes are accurate and fit in a page, the leaf
        chain visits exactly the leaves in key order, overflow chains have
        the advertised length and no page is used twice.
        """
        seen: set[int] = set()
        leaves: list[int] = []
        depths: set[int] = set()
        count = 0

        def fail(msg: str) -> None:
            raise CorruptionError(f"B+Tree invariant violated: {msg}")

        def visit(pgno: int, lo: bytes | None, hi: bytes | None, depth: int) -> None:
            nonlocal count
            if pgno in seen:
                fail(f"page {pgno} referenced twice")
            seen.add(pgno)
            node = self.pager.get(pgno)
            if not isinstance(node, Node):
                fail(f"page {pgno} is not a node")
            assert isinstance(node, Node)
            if node.nbytes != node.recompute_size():
                fail(f"page {pgno}: cached size {node.nbytes} != {node.recompute_size()}")
            if node.nbytes > USABLE_PAGE_SIZE:
                fail(f"page {pgno} overflows")
            keys = node.keys
            for a, b in zip(keys, keys[1:]):
                if not a < b:
                    fail(f"page {pgno}: keys not strictly increasing")
            if keys:
                if lo is not None and keys[0] < lo:
                    fail(f"page {pgno}: key below lower bound")
                if hi is not None and keys[-1] >= hi:
                    fail(f"page {pgno}: key above upper bound")
            if node.is_leaf:
                if pgno != self.root and not keys:
                    fail(f"empty non-root leaf {pgno}")
                if len(node.vals) != len(keys):
                    fail(f"page {pgno}: value count mismatch")
                for v in node.vals:
                    if isinstance(v, OverflowRef):
                        if len(read_chain(self.pager, v)) != v.total_len:
                            fail("overflow chain length mismatch")
                depths.add(depth)
                leaves.append(pgno)
                count += len(keys)
                return
            if len(node.children) != len(keys) + 1:
                fail(f"page {pgno}: {len(node.children)} children for {len(keys)} keys")
            if not keys:
                fail(f"internal page {pgno} has no keys")
            for j, child in enumerate(node.children):
                visit(child, keys[j - 1] if j > 0 else lo, keys[j] if j < len(keys) else hi, depth + 1)

        visit(self.root, None, None, 0)
        if len(depths) > 1:
            fail(f"leaves at different depths {sorted(depths)}")
        chain: list[int] = []
        pgno = leaves[0]
        while pgno:
            chain.append(pgno)
            if len(chain) > len(leaves):
                fail("leaf chain is longer than the number of leaves")
            pgno = self.pager.get(pgno).next_leaf  # type: ignore[union-attr]
        if chain != leaves:
            fail("leaf chain does not match in-order leaves")
        return count


class Cursor:
    """A movable position inside a :class:`BTree` (forward iteration).

    Usage::

        cur = tree.cursor()
        cur.seek(b"k")          # first entry with key >= b"k"
        while cur.valid:
            print(cur.key, cur.value)
            cur.next()
    """

    def __init__(self, tree: BTree) -> None:
        self.tree = tree
        self._leaf: Node | None = None
        self._idx = 0

    def first(self) -> "Cursor":
        node = self.tree.pager.get(self.tree.root)
        while not node.is_leaf:  # type: ignore[union-attr]
            node = self.tree.pager.get(node.children[0])  # type: ignore[union-attr]
        self._leaf, self._idx = node, 0  # type: ignore[assignment]
        self._skip_exhausted()
        return self

    def seek(self, key: bytes) -> "Cursor":
        _, leaf = self.tree._find_leaf(key)
        self._leaf, self._idx = leaf, bisect_left(leaf.keys, key)
        self._skip_exhausted()
        return self

    def _skip_exhausted(self) -> None:
        while self._leaf is not None and self._idx >= len(self._leaf.keys):
            nxt = self._leaf.next_leaf
            self._leaf = self.tree.pager.get(nxt) if nxt else None  # type: ignore[assignment]
            self._idx = 0

    @property
    def valid(self) -> bool:
        return self._leaf is not None

    @property
    def key(self) -> bytes:
        if self._leaf is None:
            raise IndexError("cursor is not positioned on an entry")
        return self._leaf.keys[self._idx]

    @property
    def value(self) -> bytes:
        if self._leaf is None:
            raise IndexError("cursor is not positioned on an entry")
        return self.tree._load_value(self._leaf.vals[self._idx])

    def next(self) -> None:
        if self._leaf is None:
            return
        self._idx += 1
        self._skip_exhausted()
