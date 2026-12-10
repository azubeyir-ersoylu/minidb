"""Phase 6: NULL handling and three-valued logic."""

from __future__ import annotations

import pytest

from tests.conftest import rows


def value(db, expr: str):
    return db.execute(f"SELECT {expr}").scalar()


@pytest.mark.parametrize(
    "expr,expected",
    [
        ("NULL = NULL", None),
        ("NULL != 1", None),
        ("NULL < 1", None),
        ("NOT NULL", None),
        ("NULL AND 0", 0),
        ("0 AND NULL", 0),
        ("NULL AND 1", None),
        ("NULL OR 1", 1),
        ("1 OR NULL", 1),
        ("NULL OR 0", None),
        ("NULL IS NULL", 1),
        ("1 IS NULL", 0),
        ("NULL IS NOT NULL", 0),
        ("NULL IS NULL AND 1", 1),
        ("NULL IS 1", 0),
        ("NULL IS NOT 1", 1),
        ("1 IN (1, NULL)", 1),
        ("2 IN (1, NULL)", None),
        ("2 NOT IN (1, NULL)", None),
        ("2 NOT IN (1, 3)", 1),
        ("NULL IN (1, 2)", None),
        ("NULL IN ()", 0),
        ("NULL NOT IN ()", 1),
        ("NULL BETWEEN 1 AND 2", None),
        ("5 BETWEEN NULL AND 2", 0),
        ("1 BETWEEN NULL AND 2", None),
        ("NULL LIKE 'a'", None),
        ("'a' LIKE NULL", None),
        ("NULL + 1", None),
        ("NULL || 'x'", None),
        ("-NULL", None),
        ("CASE WHEN NULL THEN 1 ELSE 2 END", 2),
        ("CASE NULL WHEN NULL THEN 1 ELSE 2 END", 2),
        ("COALESCE(NULL, NULL, 3)", 3),
        ("NULLIF(1, 1)", None),
        ("ABS(NULL)", None),
    ],
)
def test_three_valued_logic(db, expr, expected):
    assert value(db, expr) == expected


def test_where_treats_unknown_as_false(people):
    # age is NULL for Alan: neither branch selects him.
    assert rows(people, "SELECT name FROM people WHERE age > 30 ORDER BY name") == [
        ("Ada",), ("Barbara",), ("Grace",)]
    assert rows(people, "SELECT name FROM people WHERE NOT (age > 30) ORDER BY name") == [
        ("Linus",), ("edsger",)]
    assert rows(people, "SELECT name FROM people WHERE age IS NULL") == [("Alan",)]
    assert rows(people, "SELECT COUNT(*) FROM people WHERE age = NULL") == [(0,)]


def test_not_in_subquery_with_null(people):
    # city contains a NULL, so NOT IN can never be TRUE.
    assert rows(people, "SELECT name FROM people WHERE 'Paris' NOT IN (SELECT city FROM people)") == []
    assert rows(people, "SELECT name FROM people WHERE 'Paris' NOT IN (SELECT city FROM people WHERE city IS NOT NULL)") != []


def test_nulls_sort_first_ascending_last_descending(people):
    asc = rows(people, "SELECT age FROM people ORDER BY age")
    assert asc[0] == (None,)
    desc = rows(people, "SELECT age FROM people ORDER BY age DESC")
    assert desc[-1] == (None,)


def test_aggregates_skip_nulls(people):
    assert rows(people, "SELECT COUNT(*), COUNT(age), COUNT(city), SUM(score) FROM people") == [(6, 5, 5, 38.5)]


def test_group_by_null_forms_one_group(db):
    db.execute("CREATE TABLE t (g TEXT, v INTEGER)")
    db.execute("INSERT INTO t VALUES (NULL, 1), (NULL, 2), ('a', 3)")
    assert sorted(rows(db, "SELECT g, SUM(v) FROM t GROUP BY g"), key=lambda r: (r[0] is not None, r[0])) == [
        (None, 3), ("a", 3)]


def test_distinct_treats_nulls_as_equal(db):
    db.execute("CREATE TABLE t (v INTEGER)")
    db.execute("INSERT INTO t VALUES (NULL), (NULL), (1)")
    assert len(rows(db, "SELECT DISTINCT v FROM t")) == 2


def test_null_join_keys_never_match(db):
    db.execute("CREATE TABLE a (k INTEGER)")
    db.execute("CREATE TABLE b (k INTEGER)")
    db.execute("INSERT INTO a VALUES (NULL), (1)")
    db.execute("INSERT INTO b VALUES (NULL), (1)")
    assert rows(db, "SELECT a.k, b.k FROM a JOIN b ON a.k = b.k") == [(1, 1)]
    assert sorted(rows(db, "SELECT a.k, b.k FROM a LEFT JOIN b ON a.k = b.k"), key=str) == sorted(
        [(None, None), (1, 1)], key=str)
