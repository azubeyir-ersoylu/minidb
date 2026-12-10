"""Shared fixtures.  Every database file lives inside pytest's ``tmp_path``."""

from __future__ import annotations

import pytest

from minidb import Database


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "test.db"


@pytest.fixture
def db(tmp_path, db_path):
    database = Database(db_path, temp_dir=str(tmp_path))
    try:
        yield database
    finally:
        database.close()


def rows(db: Database, sql: str, params=()) -> list[tuple]:
    """Run ``sql`` and return its rows."""
    return db.execute(sql, params).rows


@pytest.fixture
def people(db):
    """A small table used by many query tests."""
    db.execute("CREATE TABLE people (id INTEGER PRIMARY KEY, name TEXT NOT NULL, age INTEGER, city TEXT, score REAL)")
    db.execute(
        """INSERT INTO people (id, name, age, city, score) VALUES
           (1, 'Ada', 36, 'London', 9.5),
           (2, 'Linus', 28, 'Helsinki', 7.25),
           (3, 'Grace', 45, 'New York', 8.0),
           (4, 'Alan', NULL, 'London', NULL),
           (5, 'Barbara', 52, NULL, 6.5),
           (6, 'edsger', 28, 'Austin', 7.25)"""
    )
    return db
