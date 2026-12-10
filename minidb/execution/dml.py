"""Row-level writes: constraint checks, type coercion and index maintenance.

:class:`TableAccess` is the only code path that modifies a table's rows,
so every secondary index is kept in sync on INSERT, UPDATE and DELETE:

* insert: the row goes into the table B+Tree under a new rowid, then one
  entry ``encode_key(indexed values) + encode_rowid(rowid)`` per index;
* delete: the index entries of the old row are removed, then the row;
* update: only indexes whose key changed are touched.

Constraints are checked *before* anything is written for a row, and the
whole statement is additionally protected by the pager's statement
savepoint, so a failure never leaves a half-modified table behind.
"""

from __future__ import annotations

import math
from typing import Any, Iterator, Optional, Sequence

from minidb.catalog.schema import ANY, BOOLEAN, INTEGER, REAL, TEXT, Column, IndexSchema, TableSchema
from minidb.constants import INT64_MAX, INT64_MIN, MAX_KEY_SIZE
from minidb.errors import ConstraintError, KeyTooLargeError, SemanticError, TypeMismatchError
from minidb.storage import keys as K
from minidb.storage.btree import BTree
from minidb.storage.pager import Pager
from minidb.storage.record import deserialize_record, serialize_record

Row = tuple


def _describe(value: Any) -> str:
    if isinstance(value, str):
        short = value if len(value) <= 20 else value[:17] + "..."
        return f"TEXT {short!r}"
    if isinstance(value, float):
        return f"REAL {value!r}"
    return f"INTEGER {value!r}"


def coerce_value(table: TableSchema, column: Column, value: Any) -> Any:
    """Check ``value`` against the declared type of ``column``.

    Conversions that lose nothing are applied (INTEGER -> REAL, integral
    REAL -> INTEGER, 0/1 -> BOOLEAN); anything else is a type mismatch.
    """
    if value is None:
        return None
    t = type(value)
    if t is bool:
        value = int(value)
        t = int
    if t is float and value != value:  # NaN is stored as NULL, like SQLite
        return None
    ctype = column.type
    if ctype == ANY:
        return value
    if ctype == INTEGER:
        if t is int:
            return value
        if t is float and math.isfinite(value) and value.is_integer() and INT64_MIN <= value <= INT64_MAX:
            return int(value)
    elif ctype == REAL:
        if t is float:
            return value
        if t is int:
            return float(value)
    elif ctype == TEXT:
        if t is str:
            return value
    elif ctype == BOOLEAN:
        if t is int and value in (0, 1):
            return value
        if t is float and value in (0.0, 1.0):
            return int(value)
    raise TypeMismatchError(
        f"type mismatch: column {table.name}.{column.name} is {ctype}, got {_describe(value)}"
    )


class TableAccess:
    """Read and write the rows of one table, keeping its indexes in sync."""

    def __init__(self, pager: Pager, table: TableSchema) -> None:
        if table.system:
            self._system = True
        else:
            self._system = False
        self.pager = pager
        self.table = table
        self.tree = BTree(pager, table.root)
        self.indexes: list[tuple[IndexSchema, BTree, list[int]]] = [
            (idx, BTree(pager, idx.root), [table.column_index(c) for c in idx.columns])
            for idx in table.indexes
        ]
        self._auto_pk: Optional[tuple[int, BTree]] = None
        if len(table.primary_key) == 1:
            pos = table.column_index(table.primary_key[0])
            if table.columns[pos].type == INTEGER:
                for idx, tree, positions in self.indexes:
                    if idx.auto and positions == [pos]:
                        self._auto_pk = (pos, tree)
                        break

    def _check_writable(self) -> None:
        if self._system:
            raise SemanticError(f"table {self.table.name} is a read-only system table")

    # ------------------------------------------------------------------
    # Reading
    # ------------------------------------------------------------------
    def fetch(self, rowid: int) -> Optional[Row]:
        value = self.tree.get(K.encode_rowid(rowid))
        return None if value is None else deserialize_record(value)

    def scan(self) -> Iterator[tuple[int, Row]]:
        for key, value in self.tree.scan():
            yield K.decode_rowid(key), deserialize_record(value)

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------
    def prepare(self, values: Sequence[Any]) -> list[Any]:
        """Type-check and NOT NULL-check a full row (in column order)."""
        table = self.table
        out = []
        for col, value in zip(table.columns, values):
            v = coerce_value(table, col, value)
            if v is None and col.not_null:
                raise ConstraintError(f"NOT NULL constraint failed: {table.name}.{col.name}")
            out.append(v)
        return out

    def fill_auto_primary_key(self, values: list[Any]) -> None:
        """``INTEGER PRIMARY KEY`` left NULL gets ``max(pk) + 1``."""
        if self._auto_pk is None:
            return
        pos, tree = self._auto_pk
        if values[pos] is not None:
            return
        last = tree.last_key()
        if last is None:
            values[pos] = 1
        else:
            current = K.decode_number(last, 0)
            values[pos] = int(current) + 1

    @staticmethod
    def _index_prefix(positions: list[int], row: Sequence[Any]) -> bytes:
        return K.encode_key([row[p] for p in positions])

    def _check_key_size(self, idx: IndexSchema, prefix: bytes) -> None:
        size = len(prefix) + K.ROWID_SIZE
        if size > MAX_KEY_SIZE:
            raise KeyTooLargeError(
                f"index key too large for index {idx.name}: {size} bytes (limit {MAX_KEY_SIZE})"
            )

    def _check_unique(self, idx: IndexSchema, tree: BTree, positions: list[int], row: Sequence[Any],
                      prefix: bytes, ignore_rowid: Optional[int]) -> None:
        if not idx.unique:
            return
        if any(row[p] is None for p in positions):
            return  # NULLs are distinct from each other
        for key, _ in tree.scan_prefix(prefix):
            if K.rowid_from_index_key(key) != ignore_rowid:
                cols = ", ".join(f"{self.table.name}.{c}" for c in idx.columns)
                raise ConstraintError(f"UNIQUE constraint failed: {cols}")

    # ------------------------------------------------------------------
    # Writing
    # ------------------------------------------------------------------
    def next_rowid(self) -> int:
        last = self.tree.last_key()
        if last is None:
            return 1
        rowid = K.decode_rowid(last) + 1
        if rowid > INT64_MAX:
            raise ConstraintError("rowid space exhausted")
        return rowid

    def insert(self, row: Sequence[Any]) -> int:
        """Insert an already prepared row; returns its rowid."""
        self._check_writable()
        prefixes = []
        for idx, tree, positions in self.indexes:
            prefix = self._index_prefix(positions, row)
            self._check_key_size(idx, prefix)
            self._check_unique(idx, tree, positions, row, prefix, None)
            prefixes.append(prefix)
        rowid = self.next_rowid()
        encoded = K.encode_rowid(rowid)
        self.tree.insert(encoded, serialize_record(row))
        for (idx, tree, _), prefix in zip(self.indexes, prefixes):
            tree.insert(prefix + encoded, b"")
        return rowid

    def delete(self, rowid: int, row: Sequence[Any]) -> None:
        self._check_writable()
        encoded = K.encode_rowid(rowid)
        for _, tree, positions in self.indexes:
            tree.delete(self._index_prefix(positions, row) + encoded)
        self.tree.delete(encoded)

    def update(self, rowid: int, old: Sequence[Any], new: Sequence[Any]) -> None:
        """Replace row ``rowid`` (currently ``old``) with the prepared ``new``."""
        self._check_writable()
        encoded = K.encode_rowid(rowid)
        changed = []
        for idx, tree, positions in self.indexes:
            old_prefix = self._index_prefix(positions, old)
            new_prefix = self._index_prefix(positions, new)
            if old_prefix != new_prefix:
                self._check_key_size(idx, new_prefix)
                self._check_unique(idx, tree, positions, new, new_prefix, rowid)
                changed.append((tree, old_prefix, new_prefix))
        for tree, old_prefix, new_prefix in changed:
            tree.delete(old_prefix + encoded)
            tree.insert(new_prefix + encoded, b"")
        self.tree.insert(encoded, serialize_record(new), replace=True)

    def build_index(self, idx: IndexSchema) -> int:
        """Fill a freshly created index from the existing rows."""
        tree = BTree(self.pager, idx.root)
        positions = [self.table.column_index(c) for c in idx.columns]
        count = 0
        for rowid, row in self.scan():
            prefix = self._index_prefix(positions, row)
            self._check_key_size(idx, prefix)
            self._check_unique(idx, tree, positions, row, prefix, None)
            tree.insert(prefix + K.encode_rowid(rowid), b"")
            count += 1
        self.indexes.append((idx, tree, positions))
        return count
