"""Minimized cases for bugs and incompatibilities found during development.

Each test documents how the problem was found.  The differential-test
cases are the shrunk reproductions printed by ``tests/test_differential.py``.
"""

from __future__ import annotations

import sqlite3

import pytest

from tests.conftest import rows


def test_total_never_overflows(db):
    """Found by test_aggregates: TOTAL used the exact integer path of SUM."""
    db.execute("CREATE TABLE t (i INTEGER)")
    db.execute("INSERT INTO t VALUES (9223372036854775807), (9223372036854775807)")
    assert rows(db, "SELECT TOTAL(i) FROM t")[0][0] == pytest.approx(1.8446744073709552e19)


def test_double_minus_is_a_comment_not_negation(db):
    """Found by the differential generator: it produced `--5` for -(-5).

    `--` starts a comment in SQL (in SQLite too); the generator now emits
    `-(-5)`.  Both spellings are pinned down here.
    """
    assert rows(db, "SELECT 1 --5") == [(1,)]
    assert rows(db, "SELECT -(-5), - -5") == [(5, 5)]


def test_constant_group_by_expression_groups_by_value(db, tmp_path):
    """Differential test seed 30000 (shrunk): SQLite treats `GROUP BY -(-5)`
    as an out-of-range column ordinal, MiniDB groups by the value.
    Documented in docs/SQLITE_DIFFERENCES.md; the generator avoids it."""
    db.execute("CREATE TABLE t0 (id INTEGER PRIMARY KEY, c0 REAL)")
    db.execute("INSERT INTO t0 VALUES (1, 0.5), (2, -0.25)")
    sql = "SELECT a.id, -(-5), SUM(a.c0) FROM t0 a GROUP BY a.id, -(-5) ORDER BY 1"
    assert rows(db, sql) == [(1, 5, 0.5), (2, 5, -0.25)]
    lite = sqlite3.connect(":memory:")
    try:
        lite.execute("CREATE TABLE t0 (id INTEGER PRIMARY KEY, c0 REAL)")
        with pytest.raises(sqlite3.OperationalError, match="out of range"):
            lite.execute(sql)
    finally:
        lite.close()
    # A plain integer literal is an ordinal in both engines.
    assert rows(db, "SELECT c0, COUNT(*) FROM t0 GROUP BY 1 ORDER BY 1") == [(-0.25, 1), (0.5, 1)]


def test_tied_sort_keys_are_not_an_error(db):
    """Found while writing test_joins: rows with equal sort keys may come out
    in any order, tests must sort on every distinguishing column."""
    db.execute("CREATE TABLE t (k INTEGER, v INTEGER)")
    db.execute("INSERT INTO t VALUES (1, 2), (1, 1), (0, 5)")
    assert rows(db, "SELECT k, v FROM t ORDER BY k, v") == [(0, 5), (1, 1), (1, 2)]


def test_index_range_scan_skips_nulls(db):
    """NULL sorts below every number in index keys; `a < 5` must not return it."""
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.execute("INSERT INTO t VALUES (NULL), (3), (NULL), (7)")
    assert rows(db, "SELECT a FROM t WHERE a < 5") == [(3,)]
    assert rows(db, "SELECT a FROM t WHERE a <= 7 ORDER BY a DESC") == [(7,), (3,)]


def test_hash_join_keys_follow_sql_equality(db):
    """1 = 1.0 must match, 1 = '1' must not (no affinity in MiniDB)."""
    db.execute("CREATE TABLE a (x)")
    db.execute("CREATE TABLE b (y)")
    db.execute("INSERT INTO a VALUES (1), ('1'), (2.5)")
    db.execute("INSERT INTO b VALUES (1.0), (1), ('2.5')")
    assert sorted(rows(db, "SELECT a.x, b.y FROM a JOIN b ON a.x = b.y"), key=repr) == sorted(
        [(1, 1.0), (1, 1)], key=repr)


def test_failed_ddl_inside_transaction_restores_catalog(db):
    """A failing CREATE INDEX inside BEGIN must not leave a half-registered index."""
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("INSERT INTO t VALUES (1), (1)")
    db.execute("BEGIN")
    with pytest.raises(Exception):
        db.execute("CREATE UNIQUE INDEX u ON t (a)")
    assert db.catalog.find_index("u") is None
    db.execute("CREATE INDEX u ON t (a)")
    db.execute("COMMIT")
    assert db.check_integrity() == []
