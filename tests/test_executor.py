"""Phase 7: operators in isolation (Volcano interface, external sort)."""

from __future__ import annotations

import os
import random

import pytest

from minidb import Database
from minidb.execution.expressions import Scope, ScopeColumn
from minidb.execution.operators import Distinct, Limit, Materialize, Sort
from operator import itemgetter


def _scope(n: int) -> Scope:
    return Scope([ScopeColumn(None, f"c{i}") for i in range(n)])


def test_volcano_open_next_close():
    op = Limit(Materialize([(1,), (2,), (3,)], _scope(1)), limit=2, offset=0)
    op.open()
    assert op.next() == (1,)
    assert op.next() == (2,)
    assert op.next() is None
    op.close()
    with pytest.raises(RuntimeError):
        op.next()


def test_distinct_operator():
    op = Distinct(Materialize([(1, "a"), (1, "a"), (1.0, "a"), (2, None), (2, None)], _scope(2)))
    assert list(op) == [(1, "a"), (2, None)]


def _files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("minidb-sort-"))


def test_external_sort_spills_and_cleans_up(tmp_path):
    rng = random.Random(5)
    data = [(rng.randint(0, 1000), rng.choice(["x", "y", None]), i) for i in range(2500)]
    sort = Sort(Materialize(data, _scope(3)), [(itemgetter(0), False), (itemgetter(2), True)], ["c0", "c2 DESC"],
                memory_rows=100, temp_dir=str(tmp_path))
    it = sort.rows()
    first = next(it)
    # While merging, the run files exist on disk.
    assert len(_files(tmp_path)) > 1
    out = [first] + list(it)
    assert out == sorted(data, key=lambda r: (r[0], -r[2]))
    assert sort.runs_written >= 25
    assert _files(tmp_path) == []


def test_external_sort_multi_pass_merge(tmp_path):
    data = [(i * 7919 % 10007,) for i in range(3000)]
    sort = Sort(Materialize(data, _scope(1)), [(itemgetter(0), False)], ["c0"], memory_rows=20, temp_dir=str(tmp_path))
    assert list(sort) == sorted(data)
    assert sort.runs_written > 150  # 150 initial runs + intermediate merge runs
    assert _files(tmp_path) == []


def test_sort_files_removed_when_consumer_stops_early(tmp_path):
    data = [(i % 97, i) for i in range(1000)]
    sort = Sort(Materialize(data, _scope(2)), [(itemgetter(0), True)], ["c0 DESC"], memory_rows=50,
                temp_dir=str(tmp_path))
    it = sort.rows()
    assert next(it)[0] == 96
    assert _files(tmp_path)
    it.close()
    assert _files(tmp_path) == []


def test_sql_order_by_uses_external_sort(tmp_path):
    with Database(tmp_path / "s.db", sort_memory_rows=64, temp_dir=str(tmp_path)) as db:
        db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
        values = [(random.Random(i).randint(-500, 500), f"s{i % 13}") for i in range(1000)]
        db.executemany("INSERT INTO t VALUES (?, ?)", values)
        got = db.execute("SELECT a, b FROM t ORDER BY b DESC, a").rows
        expected = sorted(values, key=lambda r: r[0])
        expected = sorted(expected, key=lambda r: r[1], reverse=True)
        assert got == expected
        assert db.execute("SELECT a FROM t ORDER BY a LIMIT 3").rows == [(v,) for v in sorted(a for a, _ in values)[:3]]
    leftovers = [p for p in os.listdir(tmp_path) if p.startswith("minidb-sort-")]
    assert leftovers == []


def test_hash_join_and_nested_loop_agree(db):
    db.execute("CREATE TABLE a (k INTEGER, v TEXT)")
    db.execute("CREATE TABLE b (k INTEGER, w TEXT)")
    rng = random.Random(9)
    db.executemany("INSERT INTO a VALUES (?, ?)", [(rng.randint(0, 20), f"a{i}") for i in range(200)])
    db.executemany("INSERT INTO b VALUES (?, ?)", [(rng.choice([None, *range(25)]), f"b{i}") for i in range(150)])
    hash_rows = sorted(db.execute("SELECT a.v, b.w FROM a JOIN b ON a.k = b.k").rows)
    # "+ 0" hides the equality from the hash-join detector -> nested loop.
    nl_rows = sorted(db.execute("SELECT a.v, b.w FROM a JOIN b ON a.k + 0 = b.k + 0 AND 1").rows)
    assert hash_rows == nl_rows and hash_rows
    hash_left = sorted(db.execute("SELECT a.v, b.w FROM a LEFT JOIN b ON a.k = b.k").rows, key=str)
    nl_left = sorted(db.execute("SELECT a.v, b.w FROM a LEFT JOIN b ON a.k >= b.k AND a.k <= b.k").rows, key=str)
    assert hash_left == nl_left
