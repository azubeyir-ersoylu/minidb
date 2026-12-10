"""Phase 7: SELECT features end to end."""

from __future__ import annotations

import pytest

from minidb.errors import ExecutionError, SemanticError, TypeMismatchError
from tests.conftest import rows


def test_select_star_and_columns(people):
    result = people.execute("SELECT * FROM people WHERE id = 1")
    assert result.columns == ["id", "name", "age", "city", "score"]
    assert result.rows == [(1, "Ada", 36, "London", 9.5)]


def test_aliases_and_expression_names(people):
    result = people.execute("SELECT name AS n, age + 1, p.city FROM people p WHERE p.id = 2")
    assert result.columns == ["n", "age + 1", "city"]
    assert result.rows == [("Linus", 29, "Helsinki")]


def test_order_by_multiple_keys(people):
    assert rows(people, "SELECT age, name FROM people WHERE age IS NOT NULL ORDER BY age DESC, name") == [
        (52, "Barbara"), (45, "Grace"), (36, "Ada"), (28, "Linus"), (28, "edsger")]


def test_order_by_alias_ordinal_and_hidden_expression(people):
    assert rows(people, "SELECT name AS who FROM people ORDER BY who LIMIT 2") == [("Ada",), ("Alan",)]
    assert rows(people, "SELECT name, age FROM people ORDER BY 2 DESC LIMIT 1") == [("Barbara", 52)]
    assert rows(people, "SELECT name FROM people WHERE age IS NOT NULL ORDER BY age * -1 LIMIT 1") == [("Barbara",)]
    with pytest.raises(SemanticError, match="out of range"):
        people.execute("SELECT name FROM people ORDER BY 3")


def test_text_ordering_is_binary(people):
    # Upper case sorts before lower case (binary collation).
    names = [r[0] for r in rows(people, "SELECT name FROM people ORDER BY name")]
    assert names == sorted(names)
    assert names[-1] == "edsger"


def test_limit_offset(people):
    assert rows(people, "SELECT id FROM people ORDER BY id LIMIT 2 OFFSET 3") == [(4,), (5,)]
    assert rows(people, "SELECT id FROM people ORDER BY id LIMIT 3, 2") == [(4,), (5,)]
    assert rows(people, "SELECT id FROM people ORDER BY id LIMIT 0") == []
    assert len(rows(people, "SELECT id FROM people LIMIT -1")) == 6
    assert rows(people, "SELECT id FROM people ORDER BY id LIMIT 5 OFFSET 10") == []
    with pytest.raises(SemanticError, match="LIMIT must be an integer"):
        people.execute("SELECT id FROM people LIMIT 'x'")


def test_distinct(people):
    assert sorted(rows(people, "SELECT DISTINCT age FROM people WHERE age IS NOT NULL")) == [(28,), (36,), (45,), (52,)]
    assert rows(people, "SELECT DISTINCT city FROM people WHERE city = 'London'") == [("London",)]
    with pytest.raises(SemanticError, match="DISTINCT"):
        people.execute("SELECT DISTINCT name FROM people ORDER BY age")


def test_where_operators(people):
    q = lambda w: [r[0] for r in rows(people, f"SELECT id FROM people WHERE {w} ORDER BY id")]  # noqa: E731
    assert q("age BETWEEN 28 AND 36") == [1, 2, 6]
    assert q("age NOT BETWEEN 28 AND 36") == [3, 5]
    assert q("city IN ('London', 'Austin')") == [1, 4, 6]
    assert q("city NOT IN ('London', 'Austin')") == [2, 3]
    assert q("name LIKE 'a%'") == [1, 4]
    assert q("name LIKE '_d%'") == [1, 6]
    assert q("name NOT LIKE '%a%'") == [2, 6]
    assert q("age >= 45 OR city = 'Austin'") == [3, 5, 6]
    assert q("NOT (age < 40)") == [3, 5]
    assert q("score = 7.25 AND age = 28") == [2, 6]
    assert q("id IN (SELECT id FROM people WHERE age > 40)") == [3, 5]
    assert q("id = (SELECT MAX(id) FROM people)") == [6]
    assert q("EXISTS (SELECT 1 FROM people WHERE age > 100)") == []


def test_like_is_ascii_case_insensitive(db):
    assert db.execute("SELECT 'ABC' LIKE 'abc', 'Ébc' LIKE 'ébc', 'a%b' LIKE 'a%', 'x.y' LIKE 'x_y'").rows == [(1, 0, 1, 1)]


def test_arithmetic_semantics(db):
    assert db.execute("SELECT 7 / 2, -7 / 2, 7 % 3, -7 % 3, 7.0 / 2, 1 / 0, 1 % 0, 5.5 % 2, 2 * 3 + 1").rows == [
        (3, -3, 1, -1, 3.5, None, None, 1.0, 7)]
    assert db.execute("SELECT 'a' || 'b' || 1, 1 + 2.5, -(3)").rows == [("ab1", 3.5, -3)]
    with pytest.raises(ExecutionError, match="integer overflow"):
        db.execute("SELECT 9223372036854775807 + 1")
    with pytest.raises(ExecutionError, match="integer overflow"):
        db.execute("SELECT -9223372036854775808 / -1")
    with pytest.raises(ExecutionError, match="integer overflow"):
        db.execute("SELECT 4611686018427387904 * 2")
    with pytest.raises(TypeMismatchError):
        db.execute("SELECT 'a' + 1")


def test_comparisons_across_types(db):
    assert db.execute("SELECT 1 = 1.0, 2 < 'a', 'a' > 99999, 'b' > 'a', 'B' < 'a'").rows == [(1, 1, 1, 1, 1)]


def test_scalar_functions(db):
    assert db.execute(
        "SELECT ABS(-3), LENGTH('héllo'), UPPER('abc'), LOWER('ÀBC'), SUBSTR('hello', 2, 3), "
        "ROUND(2.5), ROUND(3.14159, 2), TRIM('  x  '), REPLACE('aaa', 'a', 'b'), TYPEOF(1.5), "
        "COALESCE(NULL, 'z'), IFNULL(NULL, 1), MIN(3, 1, 2), MAX('a', 'b'), INSTR('hello', 'l'), "
        "CAST('42abc' AS INTEGER), CAST(3.9 AS INTEGER), CAST(5 AS TEXT), CAST('2.5' AS REAL)"
    ).rows == [(3, 5, "ABC", "Àbc", "ell", 3.0, 3.14, "x", "bbb", "real", "z", 1, 1, "b", 3, 42, 3, "5", 2.5)]
    with pytest.raises(SemanticError, match="no such function"):
        db.execute("SELECT NOPE(1)")
    with pytest.raises(SemanticError, match="wrong number of arguments"):
        db.execute("SELECT ABS(1, 2)")


def test_case_expression(people):
    assert rows(people, """
        SELECT name, CASE WHEN age < 30 THEN 'young' WHEN age < 50 THEN 'mid' ELSE 'other' END
        FROM people ORDER BY id LIMIT 3""") == [("Ada", "mid"), ("Linus", "young"), ("Grace", "mid")]
    assert rows(people, "SELECT CASE city WHEN 'London' THEN 1 ELSE 0 END FROM people WHERE id = 1") == [(1,)]


def test_select_without_from(db):
    result = db.execute("SELECT 1 + 1 AS two, 'x'")
    assert result.columns == ["two", "'x'"]
    assert result.rows == [(2, "x")]
    assert db.execute("SELECT 1 WHERE 0").rows == []


def test_rowid_is_hidden_but_selectable(people):
    assert "rowid" not in people.execute("SELECT * FROM people").columns
    assert rows(people, "SELECT rowid, name FROM people WHERE id = 3") == [(3, "Grace")]


def test_parameters(people):
    assert rows(people, "SELECT name FROM people WHERE age > ? AND city = ?", [30, "London"]) == [("Ada",)]
    with pytest.raises(ExecutionError, match="parameter"):
        people.execute("SELECT ?", [])
    with pytest.raises(ExecutionError, match="parameter"):
        people.execute("SELECT 1", [5])


def test_semantic_errors(people):
    people.execute("CREATE TABLE other (id INTEGER, name TEXT)")
    with pytest.raises(SemanticError, match="ambiguous column name: name"):
        people.execute("SELECT name FROM people, other")
    with pytest.raises(SemanticError, match="no such column: zzz"):
        people.execute("SELECT zzz FROM people")
    with pytest.raises(SemanticError, match="no such table or alias: q"):
        people.execute("SELECT q.name FROM people")
    with pytest.raises(SemanticError, match="aggregate functions are not allowed in WHERE"):
        people.execute("SELECT name FROM people WHERE COUNT(*) > 1")
    with pytest.raises(SemanticError, match="ambiguous table name"):
        people.execute("SELECT * FROM people JOIN people ON 1")
    with pytest.raises(SemanticError, match="one column"):
        people.execute("SELECT * FROM people WHERE id IN (SELECT id, name FROM people)")
    with pytest.raises(SemanticError, match="no such (column|table or alias)"):
        # correlated subqueries are not supported
        people.execute("SELECT name FROM people p WHERE EXISTS (SELECT 1 FROM other o WHERE o.id = p.id)")


def test_insert_select_and_update_delete(people):
    people.execute("CREATE TABLE copy (id INTEGER, name TEXT)")
    assert people.execute("INSERT INTO copy SELECT id, name FROM people WHERE age > 30").rowcount == 3
    assert people.execute("UPDATE copy SET name = name || '!' WHERE id > 1").rowcount == 2
    assert rows(people, "SELECT name FROM copy ORDER BY id") == [("Ada",), ("Grace!",), ("Barbara!",)]
    assert people.execute("DELETE FROM copy WHERE name LIKE '%!'").rowcount == 2
    assert rows(people, "SELECT COUNT(*) FROM copy") == [(1,)]
    # Self-referencing insert must not loop forever (rows are materialized first).
    people.execute("INSERT INTO copy SELECT id + 100, name FROM copy")
    assert rows(people, "SELECT COUNT(*) FROM copy") == [(2,)]


def test_update_uses_old_values(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER)")
    db.execute("INSERT INTO t VALUES (1, 2)")
    db.execute("UPDATE t SET a = b, b = a")
    assert rows(db, "SELECT a, b FROM t") == [(2, 1)]


def test_long_text_values(db):
    db.execute("CREATE TABLE docs (id INTEGER PRIMARY KEY, body TEXT)")
    body = "lorem ipsum " * 5000
    db.execute("INSERT INTO docs VALUES (1, ?)", [body])
    assert rows(db, "SELECT body FROM docs") == [(body,)]
    db.execute("UPDATE docs SET body = 'short'")
    assert rows(db, "SELECT body FROM docs") == [("short",)]


def test_executemany_and_script(db):
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    assert db.executemany("INSERT INTO t VALUES (?, ?)", [(i, str(i)) for i in range(50)]) == 50
    results = db.execute_script("SELECT COUNT(*) FROM t; SELECT MAX(a) FROM t")
    assert [r.scalar() for r in results] == [50, 49]
