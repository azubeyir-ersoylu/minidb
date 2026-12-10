"""Phase 6: PRIMARY KEY, NOT NULL, UNIQUE, DEFAULT and type checking."""

from __future__ import annotations

import pytest

from minidb import Database
from minidb.errors import ConstraintError, KeyTooLargeError, SemanticError, TypeMismatchError
from tests.conftest import rows


def test_primary_key_is_unique_and_not_null(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO t VALUES (1, 'a')")
    with pytest.raises(ConstraintError, match="UNIQUE constraint failed: t.id"):
        db.execute("INSERT INTO t VALUES (1, 'b')")
    db.execute("CREATE TABLE s (code TEXT PRIMARY KEY)")
    with pytest.raises(ConstraintError, match="NOT NULL constraint failed: s.code"):
        db.execute("INSERT INTO s VALUES (NULL)")


def test_integer_primary_key_autofill(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO t (v) VALUES ('a'), ('b')")
    db.execute("INSERT INTO t VALUES (10, 'c')")
    db.execute("INSERT INTO t (v) VALUES ('d')")
    assert rows(db, "SELECT id, v FROM t ORDER BY id") == [(1, "a"), (2, "b"), (10, "c"), (11, "d")]


def test_composite_primary_key(db):
    db.execute("CREATE TABLE t (a INTEGER, b TEXT, PRIMARY KEY (a, b))")
    db.execute("INSERT INTO t VALUES (1, 'x'), (1, 'y'), (2, 'x')")
    with pytest.raises(ConstraintError, match="t.a, t.b"):
        db.execute("INSERT INTO t VALUES (1, 'y')")
    with pytest.raises(ConstraintError, match="NOT NULL"):
        db.execute("INSERT INTO t VALUES (3, NULL)")


def test_unique_allows_multiple_nulls(db):
    db.execute("CREATE TABLE t (email TEXT UNIQUE)")
    db.execute("INSERT INTO t VALUES (NULL), (NULL), ('a@x')")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES ('a@x')")
    assert rows(db, "SELECT COUNT(*) FROM t") == [(3,)]


def test_unique_treats_int_and_real_as_equal(db):
    db.execute("CREATE TABLE t (x REAL UNIQUE)")
    db.execute("INSERT INTO t VALUES (3)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (3.0)")


def test_table_level_unique(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER, UNIQUE (a, b))")
    db.execute("INSERT INTO t VALUES (1, 1), (1, 2)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (1, 2)")


def test_defaults(db):
    db.execute(
        "CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT DEFAULT 'anon', n INTEGER DEFAULT (2 * 21), "
        "r REAL DEFAULT 1, flag BOOLEAN DEFAULT TRUE, nothing TEXT)"
    )
    db.execute("INSERT INTO t (id) VALUES (1)")
    db.execute("INSERT INTO t (id, name, nothing) VALUES (2, NULL, 'x')")
    assert rows(db, "SELECT * FROM t ORDER BY id") == [
        (1, "anon", 42, 1.0, 1, None),
        (2, None, 42, 1.0, 1, "x"),
    ]


def test_default_must_match_type(db):
    with pytest.raises(TypeMismatchError):
        db.execute("CREATE TABLE t (n INTEGER DEFAULT 'abc')")
    with pytest.raises(SemanticError, match="not constant"):
        db.execute("CREATE TABLE t (n INTEGER DEFAULT (x + 1))")


def test_type_checking(db):
    db.execute("CREATE TABLE t (i INTEGER, r REAL, s TEXT, b BOOLEAN, a ANY)")
    db.execute("INSERT INTO t VALUES (1, 2, 'x', TRUE, 'anything')")
    db.execute("INSERT INTO t VALUES (3.0, 2.5, 'y', 0, 4.5)")
    assert rows(db, "SELECT i, r, b, a FROM t") == [(1, 2.0, 1, "anything"), (3, 2.5, 0, 4.5)]
    assert [type(v) for v in rows(db, "SELECT i, r FROM t")[1]] == [int, float]
    bad = [
        "INSERT INTO t (i) VALUES (1.5)",
        "INSERT INTO t (i) VALUES ('1')",
        "INSERT INTO t (r) VALUES ('2.5')",
        "INSERT INTO t (s) VALUES (5)",
        "INSERT INTO t (b) VALUES (2)",
        "INSERT INTO t (b) VALUES ('true')",
    ]
    for sql in bad:
        with pytest.raises(TypeMismatchError, match="type mismatch"):
            db.execute(sql)
    with pytest.raises(TypeMismatchError):
        db.execute("UPDATE t SET s = 1")


def test_untyped_column_accepts_anything(db):
    db.execute("CREATE TABLE t (x)")
    db.execute("INSERT INTO t VALUES (1), ('a'), (2.5), (NULL)")
    assert rows(db, "SELECT x FROM t ORDER BY x") == [(None,), (1,), (2.5,), ("a",)]


def test_multi_row_insert_is_atomic(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (2), (3), (1), (4)")
    assert rows(db, "SELECT id FROM t") == [(1,)]


def test_update_violation_rolls_back_whole_statement(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, u INTEGER UNIQUE)")
    db.execute("INSERT INTO t VALUES (1, 10), (2, 20), (3, 30)")
    with pytest.raises(ConstraintError):
        db.execute("UPDATE t SET u = 20 WHERE id >= 1")
    assert rows(db, "SELECT id, u FROM t ORDER BY id") == [(1, 10), (2, 20), (3, 30)]


def test_update_keeps_unique_when_value_unchanged(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, u TEXT UNIQUE, n INTEGER)")
    db.execute("INSERT INTO t VALUES (1, 'a', 0)")
    db.execute("UPDATE t SET n = n + 1, u = 'a'")
    assert rows(db, "SELECT * FROM t") == [(1, "a", 1)]


def test_not_null_on_update(db):
    db.execute("CREATE TABLE t (a TEXT NOT NULL)")
    db.execute("INSERT INTO t VALUES ('x')")
    with pytest.raises(ConstraintError):
        db.execute("UPDATE t SET a = NULL")


def test_index_key_size_limit(db):
    db.execute("CREATE TABLE t (s TEXT UNIQUE, other TEXT)")
    db.execute("INSERT INTO t VALUES (?, 'ok')", ["x" * 400])
    with pytest.raises(KeyTooLargeError, match="index key too large"):
        db.execute("INSERT INTO t VALUES (?, 'no')", ["y" * 600])
    # A long value in an unindexed column is fine (overflow pages).
    db.execute("INSERT INTO t VALUES ('short', ?)", ["z" * 20000])
    assert rows(db, "SELECT LENGTH(other) FROM t WHERE s = 'short'") == [(20000,)]


def test_constraint_errors_inside_transaction_keep_earlier_work(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(ConstraintError):
        db.execute("INSERT INTO t VALUES (2), (1)")
    db.execute("INSERT INTO t VALUES (3)")
    db.execute("COMMIT")
    assert rows(db, "SELECT id FROM t ORDER BY id") == [(1,), (3,)]


def test_constraints_survive_reopen(tmp_path):
    path = tmp_path / "c.db"
    with Database(path) as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, e TEXT UNIQUE NOT NULL)")
        db.execute("INSERT INTO t VALUES (1, 'a')")
    with Database(path) as db:
        with pytest.raises(ConstraintError):
            db.execute("INSERT INTO t VALUES (2, 'a')")
        with pytest.raises(ConstraintError):
            db.execute("INSERT INTO t VALUES (3, NULL)")


def test_insert_column_count_errors(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER)")
    with pytest.raises(SemanticError, match="2 target columns but 1"):
        db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(SemanticError, match="no column"):
        db.execute("INSERT INTO t (zz) VALUES (1)")
    with pytest.raises(SemanticError, match="more than once"):
        db.execute("INSERT INTO t (a, a) VALUES (1, 2)")


def test_system_tables_are_read_only(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    assert rows(db, "SELECT type, name FROM minidb_master WHERE name = 't'") == [("table", "t")]
    with pytest.raises(SemanticError, match="read-only"):
        db.execute("DELETE FROM minidb_master")
    with pytest.raises(SemanticError, match="read-only"):
        db.execute("INSERT INTO minidb_stat (tbl) VALUES ('x')")
