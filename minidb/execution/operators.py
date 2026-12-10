"""Physical operators in the Volcano (iterator) model.

Every operator exposes the classic ``open() / next() / close()`` interface
and produces rows (Python tuples) one at a time, pulling from its
children on demand.  Internally each operator is a Python generator
(:meth:`Operator.rows`); a parent iterates its child's generator directly,
which keeps the per-row overhead low while preserving the pull-based,
pipelined execution of the Volcano model.

Rows coming out of a table scan carry the table's columns followed by the
hidden ``rowid`` column.
"""

from __future__ import annotations

import heapq
import os
import struct
import tempfile
from operator import itemgetter
from typing import Any, Callable, Iterator, Optional, Sequence

from minidb.catalog.schema import IndexSchema, TableSchema
from minidb.constants import SORT_MEMORY_ROWS
from minidb.execution.aggregates import Accumulator
from minidb.execution.expressions import Compiled, Scope
from minidb.storage import keys as K
from minidb.storage.btree import BTree
from minidb.storage.record import deserialize_record, serialize_record

Row = tuple
_RUN_ENTRY = struct.Struct(">II")
#: Maximum number of sorted runs merged at once.
MERGE_FAN_IN = 64


class Operator:
    """Base class of all physical operators."""

    def __init__(self, scope: Scope, children: Sequence["Operator"] = ()) -> None:
        self.scope = scope
        self.children = list(children)
        self.est_rows: Optional[float] = None
        self._it: Optional[Iterator[Row]] = None

    # --- Volcano interface -------------------------------------------------
    def open(self) -> None:
        self._it = self.rows()

    def next(self) -> Optional[Row]:
        if self._it is None:
            raise RuntimeError("operator is not open")
        return next(self._it, None)

    def close(self) -> None:
        if self._it is not None:
            close = getattr(self._it, "close", None)
            if close is not None:
                close()
            self._it = None

    def __iter__(self) -> Iterator[Row]:
        return self.rows()

    # --- to implement --------------------------------------------------------
    def rows(self) -> Iterator[Row]:  # pragma: no cover - interface
        raise NotImplementedError

    def describe(self) -> str:  # pragma: no cover - interface
        raise NotImplementedError

    # --- EXPLAIN -------------------------------------------------------------
    def explain(self, depth: int = 0) -> list[str]:
        line = "  " * depth + self.describe()
        if self.est_rows is not None:
            line += f"  (est. rows={_fmt_rows(self.est_rows)})"
        out = [line]
        for child in self.children:
            out.extend(child.explain(depth + 1))
        return out


def _fmt_rows(n: float) -> str:
    return str(int(round(n))) if n >= 1 else f"{n:.2g}"


# ---------------------------------------------------------------------------
# Leaves
# ---------------------------------------------------------------------------

class SingleRow(Operator):
    """Produces exactly one empty row (``SELECT`` without ``FROM``)."""

    def __init__(self) -> None:
        super().__init__(Scope([]))

    def rows(self) -> Iterator[Row]:
        yield ()

    def describe(self) -> str:
        return "SingleRow"


class SeqScan(Operator):
    """Full scan of a table's B+Tree in rowid order."""

    def __init__(self, table: TableSchema, tree: BTree, ref_name: str, scope: Scope) -> None:
        super().__init__(scope)
        self.table = table
        self.tree = tree
        self.ref_name = ref_name

    def rows(self) -> Iterator[Row]:
        decode = K.decode_rowid
        for key, value in self.tree.scan():
            yield deserialize_record(value) + (decode(key),)

    def describe(self) -> str:
        alias = f" AS {self.ref_name}" if self.ref_name.lower() != self.table.name.lower() else ""
        return f"SeqScan {self.table.name}{alias}"


class IndexScan(Operator):
    """Range scan over a secondary index, fetching rows by rowid.

    The scanned range is ``eq_values`` (equality on a prefix of the index
    columns) optionally followed by a lower and/or upper bound on the next
    index column.  Bounds are constant expressions evaluated at open time.
    """

    def __init__(
        self,
        table: TableSchema,
        tree: BTree,
        index: IndexSchema,
        index_tree: BTree,
        ref_name: str,
        scope: Scope,
        eq_values: Sequence[Compiled] = (),
        lower: Optional[tuple[Compiled, bool]] = None,
        upper: Optional[tuple[Compiled, bool]] = None,
        condition_text: str = "",
    ) -> None:
        super().__init__(scope)
        self.table = table
        self.tree = tree
        self.index = index
        self.index_tree = index_tree
        self.ref_name = ref_name
        self.eq_values = list(eq_values)
        self.lower = lower
        self.upper = upper
        self.condition_text = condition_text

    def key_range(self) -> Optional[tuple[Optional[bytes], Optional[bytes], bool]]:
        """Compute ``(lo, hi, lo_inclusive)`` or ``None`` if the range is empty."""
        eqs = [f(()) for f in self.eq_values]
        if any(v is None for v in eqs):
            return None  # col = NULL is never true
        prefix = K.encode_key(eqs)
        null_bound = K.prefix_upper_bound(prefix + K.encode_value(None))
        lo: Optional[bytes] = prefix
        hi: Optional[bytes] = K.prefix_upper_bound(prefix) if prefix else None
        if self.lower is not None or self.upper is not None:
            lo = null_bound  # comparisons never match NULL
        if self.lower is not None:
            value = self.lower[0](())
            if value is None:
                return None
            enc = prefix + K.encode_value(value)
            lo = enc if self.lower[1] else K.prefix_upper_bound(enc)
        if self.upper is not None:
            value = self.upper[0](())
            if value is None:
                return None
            enc = prefix + K.encode_value(value)
            hi = K.prefix_upper_bound(enc) if self.upper[1] else enc
        return lo, hi, True

    def rows(self) -> Iterator[Row]:
        rng = self.key_range()
        if rng is None:
            return
        lo, hi, _ = rng
        get = self.tree.get
        enc_rowid = K.encode_rowid
        rowid_of = K.rowid_from_index_key
        for key, _ in self.index_tree.scan(lo=lo, hi=hi):
            rowid = rowid_of(key)
            value = get(enc_rowid(rowid))
            if value is None:  # pragma: no cover - index out of sync
                continue
            yield deserialize_record(value) + (rowid,)

    def describe(self) -> str:
        alias = f" AS {self.ref_name}" if self.ref_name.lower() != self.table.name.lower() else ""
        cond = f" ({self.condition_text})" if self.condition_text else ""
        return f"IndexScan {self.table.name}{alias} USING {self.index.name}{cond}"


# ---------------------------------------------------------------------------
# Row-at-a-time operators
# ---------------------------------------------------------------------------

class Filter(Operator):
    def __init__(self, child: Operator, test: Callable[[Row], bool], text: str) -> None:
        super().__init__(child.scope, [child])
        self.test = test
        self.text = text

    def rows(self) -> Iterator[Row]:
        test = self.test
        for row in self.children[0].rows():
            if test(row):
                yield row

    def describe(self) -> str:
        return f"Filter ({self.text})"


class Project(Operator):
    """Computes the output expressions of each row.

    When every output expression is a plain column reference the planner
    passes their positions in ``indices`` and a single ``itemgetter`` is
    used instead of calling one closure per column.
    """

    def __init__(self, child: Operator, exprs: Sequence[Compiled], scope: Scope, labels: Sequence[str],
                 indices: Optional[Sequence[int]] = None) -> None:
        super().__init__(scope, [child])
        self.exprs = list(exprs)
        self.labels = list(labels)
        self.indices = list(indices) if indices is not None else None

    def rows(self) -> Iterator[Row]:
        idx = self.indices
        if idx:
            if len(idx) == 1:
                i0 = idx[0]
                for row in self.children[0].rows():
                    yield (row[i0],)
                return
            getter = itemgetter(*idx)
            for row in self.children[0].rows():
                yield getter(row)
            return
        exprs = self.exprs
        for row in self.children[0].rows():
            yield tuple([e(row) for e in exprs])

    def describe(self) -> str:
        return "Project [" + ", ".join(self.labels) + "]"


class Limit(Operator):
    def __init__(self, child: Operator, limit: Optional[int], offset: int) -> None:
        super().__init__(child.scope, [child])
        self.limit = limit
        self.offset = max(0, offset)

    def rows(self) -> Iterator[Row]:
        if self.limit is not None and self.limit <= 0:
            return
        skipped = 0
        produced = 0
        for row in self.children[0].rows():
            if skipped < self.offset:
                skipped += 1
                continue
            yield row
            produced += 1
            if self.limit is not None and produced >= self.limit:
                return

    def describe(self) -> str:
        parts = []
        if self.limit is not None:
            parts.append(f"limit={self.limit}")
        if self.offset:
            parts.append(f"offset={self.offset}")
        return "Limit " + " ".join(parts)


class Distinct(Operator):
    def __init__(self, child: Operator) -> None:
        super().__init__(child.scope, [child])

    def rows(self) -> Iterator[Row]:
        seen: set[Row] = set()
        for row in self.children[0].rows():
            if row not in seen:
                seen.add(row)
                yield row

    def describe(self) -> str:
        return "Distinct"


# ---------------------------------------------------------------------------
# Joins
# ---------------------------------------------------------------------------

class NestedLoopJoin(Operator):
    """Joins every left row with every right row satisfying ``condition``.

    The right input does not depend on the left one (no correlation), so it
    is materialized once and re-scanned from memory for each left row.
    Supports INNER, CROSS and LEFT (outer) joins.
    """

    def __init__(self, left: Operator, right: Operator, kind: str,
                 condition: Optional[Callable[[Row], bool]], text: str) -> None:
        super().__init__(left.scope.concat(right.scope), [left, right])
        self.kind = kind
        self.condition = condition
        self.text = text

    def rows(self) -> Iterator[Row]:
        right_rows = list(self.children[1].rows())
        cond = self.condition
        null_row = (None,) * len(self.children[1].scope)
        left_outer = self.kind == "LEFT"
        for lrow in self.children[0].rows():
            matched = False
            for rrow in right_rows:
                row = lrow + rrow
                if cond is None or cond(row):
                    matched = True
                    yield row
            if left_outer and not matched:
                yield lrow + null_row

    def describe(self) -> str:
        cond = f" ON ({self.text})" if self.text else ""
        return f"NestedLoopJoin {self.kind}{cond}"


class HashJoin(Operator):
    """Equi-join: builds a hash table on the right input, probes with the left.

    NULL keys never match.  ``residual`` is checked on the combined row for
    the remaining (non-equality) join conditions.  INNER and LEFT joins.
    """

    def __init__(self, left: Operator, right: Operator, kind: str,
                 left_keys: Sequence[Compiled], right_keys: Sequence[Compiled],
                 residual: Optional[Callable[[Row], bool]], text: str) -> None:
        super().__init__(left.scope.concat(right.scope), [left, right])
        self.kind = kind
        self.left_keys = list(left_keys)
        self.right_keys = list(right_keys)
        self.residual = residual
        self.text = text

    @staticmethod
    def _key(funcs: list[Compiled], row: Row) -> Optional[tuple]:
        key = []
        for f in funcs:
            v = f(row)
            if v is None:
                return None
            # Numbers and strings never compare equal in SQL.
            key.append((type(v) is str, v))
        return tuple(key)

    def rows(self) -> Iterator[Row]:
        table: dict[tuple, list[Row]] = {}
        rkeys = self.right_keys
        for rrow in self.children[1].rows():
            k = self._key(rkeys, rrow)
            if k is not None:
                table.setdefault(k, []).append(rrow)
        lkeys = self.left_keys
        residual = self.residual
        left_outer = self.kind == "LEFT"
        null_row = (None,) * len(self.children[1].scope)
        for lrow in self.children[0].rows():
            k = self._key(lkeys, lrow)
            matched = False
            if k is not None:
                for rrow in table.get(k, ()):
                    row = lrow + rrow
                    if residual is None or residual(row):
                        matched = True
                        yield row
            if left_outer and not matched:
                yield lrow + null_row

    def describe(self) -> str:
        return f"HashJoin {self.kind} ON ({self.text})"


# ---------------------------------------------------------------------------
# Sorting
# ---------------------------------------------------------------------------

class Sort(Operator):
    """ORDER BY with an external merge sort.

    Rows are buffered in memory; when the buffer reaches ``memory_rows`` it
    is sorted and written to a temporary *run* file.  At the end all runs
    are merged with a k-way heap merge (multi-pass if there are more than
    ``MERGE_FAN_IN`` runs).  Sort keys are order-preserving byte strings,
    so comparisons are plain ``bytes`` comparisons.  Temporary files are
    always closed and deleted, even if the consumer stops early.
    """

    def __init__(self, child: Operator, keys: Sequence[tuple[Compiled, bool]], labels: Sequence[str],
                 memory_rows: int = SORT_MEMORY_ROWS, temp_dir: Optional[str] = None) -> None:
        super().__init__(child.scope, [child])
        self.keys = list(keys)
        self.labels = list(labels)
        self.memory_rows = max(1, memory_rows)
        self.temp_dir = temp_dir
        self.runs_written = 0

    def _sort_key(self) -> Callable[[Row], bytes]:
        funcs = self.keys
        enc = K.encode_value
        inv = K.INVERT_TABLE
        if len(funcs) == 1:
            f, desc = funcs[0]
            if desc:
                return lambda row: enc(f(row)).translate(inv)
            return lambda row: enc(f(row))

        def key(row: Row) -> bytes:
            parts = []
            for f, desc in funcs:
                e = enc(f(row))
                parts.append(e.translate(inv) if desc else e)
            return b"".join(parts)
        return key

    def _write_run(self, entries: list[tuple[bytes, Row]], files: list[str]) -> str:
        fd, path = tempfile.mkstemp(prefix="minidb-sort-", suffix=".run", dir=self.temp_dir)
        files.append(path)
        with os.fdopen(fd, "wb") as f:
            for key, row in entries:
                rec = serialize_record(row)
                f.write(_RUN_ENTRY.pack(len(key), len(rec)))
                f.write(key)
                f.write(rec)
        self.runs_written += 1
        return path

    @staticmethod
    def _read_run(path: str, handles: list[Any]) -> Iterator[tuple[bytes, Row]]:
        f = open(path, "rb", buffering=1 << 16)
        handles.append(f)
        size = _RUN_ENTRY.size
        while True:
            header = f.read(size)
            if not header:
                return
            klen, rlen = _RUN_ENTRY.unpack(header)
            key = f.read(klen)
            yield key, deserialize_record(f.read(rlen))

    def rows(self) -> Iterator[Row]:
        keyfn = self._sort_key()
        first = itemgetter(0)
        files: list[str] = []
        handles: list[Any] = []
        try:
            buf: list[tuple[bytes, Row]] = []
            runs: list[str] = []
            limit = self.memory_rows
            for row in self.children[0].rows():
                buf.append((keyfn(row), row))
                if len(buf) >= limit:
                    buf.sort(key=first)
                    runs.append(self._write_run(buf, files))
                    buf = []
            buf.sort(key=first)
            if not runs:
                for _, row in buf:
                    yield row
                return
            if buf:
                runs.append(self._write_run(buf, files))
                buf = []
            # Multi-pass merge until few enough runs remain.
            while len(runs) > MERGE_FAN_IN:
                group, runs = runs[:MERGE_FAN_IN], runs[MERGE_FAN_IN:]
                group_handles: list[Any] = []
                merged = heapq.merge(*(self._read_run(p, group_handles) for p in group), key=first)
                runs.append(self._write_run(list(merged), files))
                for h in group_handles:
                    h.close()
            for _, row in heapq.merge(*(self._read_run(p, handles) for p in runs), key=first):
                yield row
        finally:
            for h in handles:
                h.close()
            for path in files:
                try:
                    os.remove(path)
                except OSError:  # pragma: no cover - best effort cleanup
                    pass

    def describe(self) -> str:
        return "Sort [" + ", ".join(self.labels) + "]"


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

class HashAggregate(Operator):
    """GROUP BY using a hash table of per-group accumulators.

    Output rows are ``group values + aggregate results``.  Without GROUP BY
    exactly one row is produced, even for empty input.
    """

    def __init__(self, child: Operator, group_exprs: Sequence[Compiled],
                 aggregates: Sequence[tuple[Callable[[], Accumulator], Optional[Compiled]]],
                 scope: Scope, labels: Sequence[str]) -> None:
        super().__init__(scope, [child])
        self.group_exprs = list(group_exprs)
        self.aggregates = list(aggregates)
        self.labels = list(labels)

    def rows(self) -> Iterator[Row]:
        groups: dict[tuple, tuple[tuple, list[Accumulator]]] = {}
        gexprs = self.group_exprs
        aggs = self.aggregates
        factories = [f for f, _ in aggs]
        args = [a for _, a in aggs]
        for row in self.children[0].rows():
            gvals = tuple([g(row) for g in gexprs])
            key = tuple([(type(v) is str, v) for v in gvals])
            entry = groups.get(key)
            if entry is None:
                entry = (gvals, [f() for f in factories])
                groups[key] = entry
            accs = entry[1]
            for i, arg in enumerate(args):
                accs[i].add(None if arg is None else arg(row))
        if not groups and not gexprs:
            groups[()] = ((), [f() for f in factories])
        for gvals, accs in groups.values():
            yield gvals + tuple(a.result() for a in accs)

    def describe(self) -> str:
        return "HashAggregate [" + ", ".join(self.labels) + "]"


class Materialize(Operator):
    """Rows computed ahead of time (used for INSERT ... SELECT)."""

    def __init__(self, rows: list[Row], scope: Scope) -> None:
        super().__init__(scope)
        self._rows = rows

    def rows(self) -> Iterator[Row]:
        return iter(self._rows)

    def describe(self) -> str:
        return f"Materialize ({len(self._rows)} rows)"
