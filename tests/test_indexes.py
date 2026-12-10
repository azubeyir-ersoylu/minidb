"""Phase 8: secondary indexes stay in sync with their tables."""

from __future__ import annotations

import random

import pytest

from minidb import Database
from minidb.errors import ConstraintError, SemanticError
from minidb.storage import keys as K
from minidb.storage.btree import BTree
from tests.conftest import rows


def index_entries(db, name):
    idx = db.catalog.find_index(name)
    tree = BTree(db.pager, idx.root)
    return [K.rowid_from_index_key(k) for k, _ in tree.scan()]


def test_create_index_on_existing_rows(db):
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i % 7, f"v{i}") for i in range(100)])
    db.execute("CREATE INDEX ia ON t (a)")
    assert len(index_entries(db, "ia")) == 100
    assert db.check_integrity() == []
    assert rows(db, "SELECT COUNT(*) FROM t WHERE a = 3") == [(14,)]


def test_non_unique_duplicates_ordered_by_rowid(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.execute("INSERT INTO t VALUES (5), (1), (5), (5), (1)")
    assert index_entries(db, "ia") == [2, 5, 1, 3, 4]


def test_unique_index_creation_fails_on_duplicates(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("INSERT INTO t VALUES (1), (2), (1)")
    with pytest.raises(ConstraintError):
        db.execute("CREATE UNIQUE INDEX ua ON t (a)")
    assert db.catalog.find_index("ua") is None
    assert db.check_integrity() == []


def test_unique_index_enforced(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER)")
    db.execute("CREATE UNIQUE INDEX uab ON t (a, b)")
    db.execute("INSERT INTO t VALUES (1, 1), (1, 2), (NULL, 1), (NULL, 1)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (1, 2)")


def test_index_maintained_by_insert_update_delete(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b TEXT)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.execute("CREATE INDEX iba ON t (b, a)")
    rng = random.Random(3)
    for step in range(400):
        op = rng.random()
        if op < 0.5:
            db.execute("INSERT INTO t (a, b) VALUES (?, ?)", [rng.randint(0, 30), rng.choice(["x", "y", None])])
        elif op < 0.8:
            db.execute("UPDATE t SET a = ?, b = ? WHERE id % 7 = ?", [rng.randint(0, 30), rng.choice(["x", "z"]), rng.randint(0, 6)])
        else:
            db.execute("DELETE FROM t WHERE a = ?", [rng.randint(0, 30)])
    assert db.check_integrity() == []
    # The index answers must equal a full scan.
    for a in range(31):
        via_index = rows(db, "SELECT id FROM t WHERE a = ? ORDER BY id", [a])
        via_scan = rows(db, "SELECT id FROM t WHERE a + 0 = ? ORDER BY id", [a])
        assert via_index == via_scan


def test_drop_index(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.execute("DROP INDEX ia")
    db.execute("INSERT INTO t VALUES (1)")
    assert db.catalog.get_table("t").indexes == []
    with pytest.raises(SemanticError):
        db.execute("DROP INDEX ia")
    db.execute("DROP INDEX IF EXISTS ia")
    db.execute("CREATE INDEX IF NOT EXISTS ia ON t (a)")
    db.execute("CREATE INDEX IF NOT EXISTS ia ON t (a)")
    assert db.check_integrity() == []


def test_drop_table_frees_all_pages(db):
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i, "x" * 900) for i in range(300)])
    db.execute("DROP TABLE t")
    assert db.check_integrity() == []
    assert db.pager.freelist_count > 300


def test_indexes_persist(tmp_path):
    path = tmp_path / "i.db"
    with Database(path) as db:
        db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
        db.execute("CREATE INDEX ib ON t (b)")
        db.executemany("INSERT INTO t VALUES (?, ?)", [(i, f"k{i % 10}") for i in range(200)])
    with Database(path) as db:
        assert len(index_entries(db, "ib")) == 200
        db.execute("DELETE FROM t WHERE b = 'k3'")
        assert len(index_entries(db, "ib")) == 180
        assert db.check_integrity() == []


def test_text_and_real_index_keys(db):
    db.execute("CREATE TABLE t (r REAL, s TEXT)")
    db.execute("CREATE INDEX ir ON t (r)")
    db.execute("CREATE INDEX isx ON t (s)")
    db.execute("INSERT INTO t VALUES (1.5, 'b'), (-2, 'a'), (1e10, 'ç'), (NULL, NULL), (0, '')")
    assert rows(db, "SELECT r FROM t WHERE r > -1 ORDER BY r") == [(0.0,), (1.5,), (1e10,)]
    assert rows(db, "SELECT s FROM t WHERE s >= 'a' ORDER BY s") == [("a",), ("b",), ("ç",)]
    assert rows(db, "SELECT COUNT(*) FROM t WHERE r < 100") == [(3,)]
