"""Phase 4: the catalog persists schemas inside the database file."""

from __future__ import annotations

import pytest

from minidb.catalog.schema import BOOLEAN, INTEGER, REAL, TEXT, Column, ColumnStats, TableStats, normalize_type
from minidb.database import Database
from minidb.errors import SemanticError


def _users_columns() -> list[Column]:
    return [
        Column("id", INTEGER, primary_key=True),
        Column("email", TEXT, unique=True, not_null=True),
        Column("score", REAL, has_default=True, default=1.5),
        Column("active", BOOLEAN, has_default=True, default=1),
    ]


def test_create_table_persists(tmp_path):
    path = tmp_path / "cat.db"
    with Database(path) as db:
        db.pager.begin()
        db.catalog.create_table("users", _users_columns())
        db.catalog.create_index("idx_score", "users", ["score"], unique=False)
        db.pager.commit()
    with Database(path) as db:
        users = db.catalog.get_table("USERS")
        assert users.column_names == ["id", "email", "score", "active"]
        assert users.primary_key == ["id"]
        assert users.columns[0].not_null
        assert users.columns[2].has_default and users.columns[2].default == 1.5
        names = sorted(i.name for i in users.indexes)
        assert names == ["idx_score", "minidb_autoindex_users_1", "minidb_autoindex_users_2"]
        auto = {tuple(i.columns): i for i in users.indexes if i.auto}
        assert auto[("id",)].unique and auto[("email",)].unique
        assert db.catalog.find_index("idx_score").columns == ["score"]


def test_to_sql_round_trip_text(tmp_path):
    with Database(tmp_path / "s.db") as db:
        db.pager.begin()
        t = db.catalog.create_table("t", [Column("a", INTEGER), Column("b", TEXT, has_default=True, default="it's")],
                                    primary_key=["a", "b"], uniques=[["b"]])
        db.pager.commit()
        assert t.to_sql() == "CREATE TABLE t (a INTEGER NOT NULL, b TEXT NOT NULL DEFAULT 'it''s', PRIMARY KEY (a, b), UNIQUE (b))"


def test_drop_table_and_index(tmp_path):
    path = tmp_path / "drop.db"
    with Database(path) as db:
        db.pager.begin()
        db.catalog.create_table("a", [Column("x", INTEGER, unique=True)])
        db.catalog.create_table("b", [Column("y", TEXT)])
        db.catalog.create_index("iy", "b", ["y"], unique=False)
        db.pager.commit()
        pages_before = db.pager.freelist_count
        db.pager.begin()
        db.catalog.drop_table("a")
        db.catalog.drop_index("iy")
        db.pager.commit()
        assert db.pager.freelist_count == pages_before + 3
    with Database(path) as db:
        assert db.catalog.find_table("a") is None
        assert db.catalog.find_index("iy") is None
        assert db.catalog.get_table("b").indexes == []


def test_schema_errors(tmp_path):
    with Database(tmp_path / "e.db") as db:
        db.pager.begin()
        db.catalog.create_table("t", [Column("a", INTEGER)])
        with pytest.raises(SemanticError, match="already exists"):
            db.catalog.create_table("T", [Column("a", INTEGER)])
        with pytest.raises(SemanticError, match="duplicate column"):
            db.catalog.create_table("u", [Column("a", INTEGER), Column("A", TEXT)])
        with pytest.raises(SemanticError, match="reserved"):
            db.catalog.create_table("minidb_x", [Column("a", INTEGER)])
        with pytest.raises(SemanticError, match="more than one primary key"):
            db.catalog.create_table("v", [Column("a", INTEGER, primary_key=True), Column("b", INTEGER, primary_key=True)])
        with pytest.raises(SemanticError, match="no such table"):
            db.catalog.get_table("missing")
        with pytest.raises(SemanticError, match="no column"):
            db.catalog.create_index("i", "t", ["zzz"], unique=False)
        auto = db.catalog.create_table("w", [Column("a", INTEGER, unique=True)]).indexes[0]
        with pytest.raises(SemanticError, match="cannot be dropped"):
            db.catalog.drop_index(auto.name)
        with pytest.raises(SemanticError, match="system table"):
            db.catalog.drop_table("minidb_master")
        db.pager.rollback()


def test_rollback_and_reload_forgets_uncommitted_schema(tmp_path):
    with Database(tmp_path / "r.db") as db:
        db.pager.begin()
        db.catalog.create_table("keep", [Column("a", INTEGER)])
        db.pager.commit()
        db.pager.begin()
        db.catalog.create_table("gone", [Column("a", INTEGER)])
        db.pager.rollback()
        db.catalog.load()
        assert db.catalog.find_table("gone") is None
        assert db.catalog.find_table("keep") is not None


def test_stats_persist(tmp_path):
    path = tmp_path / "stats.db"
    with Database(path) as db:
        db.pager.begin()
        db.catalog.create_table("t", [Column("a", INTEGER), Column("b", TEXT)])
        db.catalog.set_stats("t", TableStats(nrows=100, columns={"a": ColumnStats(10, 2, 1, 50)}))
        db.pager.commit()
    with Database(path) as db:
        stats = db.catalog.get_stats("t")
        assert stats.nrows == 100
        assert stats.columns["a"] == ColumnStats(10, 2, 1, 50)


def test_many_tables_survive_reopen(tmp_path):
    path = tmp_path / "many.db"
    with Database(path) as db:
        db.pager.begin()
        for i in range(150):
            db.catalog.create_table(f"table_{i}", [Column("c", INTEGER), Column("d", TEXT, unique=True)])
        db.pager.commit()
    with Database(path) as db:
        assert len(db.catalog.user_tables()) == 150
        assert len(db.catalog.indexes) == 150


@pytest.mark.parametrize(
    "declared,expected",
    [("int", INTEGER), ("BIGINT", INTEGER), ("varchar(20)", TEXT), ("Double", REAL), ("bool", BOOLEAN), (None, "ANY")],
)
def test_normalize_type(declared, expected):
    assert normalize_type(declared) == expected


def test_unknown_type():
    with pytest.raises(SemanticError):
        normalize_type("BLOBBY")
