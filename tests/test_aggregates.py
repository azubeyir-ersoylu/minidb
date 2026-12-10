"""Phase 7: aggregates, GROUP BY and HAVING (SQLite semantics)."""

from __future__ import annotations

import pytest

from minidb.errors import ExecutionError, SemanticError
from tests.conftest import rows


def test_empty_table_aggregates(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    assert rows(db, "SELECT COUNT(*), COUNT(x), SUM(x), AVG(x), MIN(x), MAX(x), TOTAL(x) FROM t") == [
        (0, 0, None, None, None, None, 0.0)]


def test_all_null_aggregates(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    db.execute("INSERT INTO t VALUES (NULL), (NULL)")
    assert rows(db, "SELECT COUNT(*), COUNT(x), SUM(x), AVG(x), MIN(x), MAX(x) FROM t") == [
        (2, 0, None, None, None, None)]


def test_sum_and_avg_types(db):
    db.execute("CREATE TABLE t (i INTEGER, r REAL)")
    db.execute("INSERT INTO t VALUES (1, 0.5), (2, 1.5), (4, NULL)")
    (s_int, s_real, a_int, a_real) = rows(db, "SELECT SUM(i), SUM(r), AVG(i), AVG(r) FROM t")[0]
    assert (s_int, type(s_int)) == (7, int)
    assert (s_real, type(s_real)) == (2.0, float)
    assert type(a_int) is float and a_int == pytest.approx(7 / 3)
    assert a_real == 1.0


def test_sum_overflow_is_an_error(db):
    db.execute("CREATE TABLE t (i INTEGER)")
    db.execute("INSERT INTO t VALUES (9223372036854775807), (1)")
    with pytest.raises(ExecutionError, match="integer overflow"):
        db.execute("SELECT SUM(i) FROM t")
    # AVG uses the same exact integer sum, and TOTAL is REAL.
    assert rows(db, "SELECT TOTAL(i) FROM t")[0][0] == pytest.approx(9.223372036854776e18)


def test_count_distinct_and_distinct_aggregates(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    db.execute("INSERT INTO t VALUES (1), (1), (2), (NULL), (3), (3)")
    assert rows(db, "SELECT COUNT(DISTINCT x), SUM(DISTINCT x), AVG(DISTINCT x) FROM t") == [(3, 6, 2.0)]


def test_min_max_on_text_and_mixed(db):
    db.execute("CREATE TABLE t (v)")
    db.execute("INSERT INTO t VALUES ('b'), (5), ('a'), (2.5), (NULL)")
    assert rows(db, "SELECT MIN(v), MAX(v) FROM t") == [(2.5, "b")]


def test_group_by_having_order(db):
    db.execute("CREATE TABLE sales (region TEXT, product TEXT, amount INTEGER)")
    db.execute("""INSERT INTO sales VALUES ('n', 'a', 10), ('n', 'b', 20), ('s', 'a', 5),
                  ('s', 'a', 7), ('e', 'c', 100), ('n', 'a', 1)""")
    assert rows(db, """SELECT region, SUM(amount) AS total, COUNT(*) FROM sales GROUP BY region
                       HAVING SUM(amount) > 11 ORDER BY total""") == [("s", 12, 2), ("n", 31, 3), ("e", 100, 1)]
    assert rows(db, """SELECT region, product, MAX(amount) FROM sales GROUP BY region, product
                       ORDER BY region, product""") == [
        ("e", "c", 100), ("n", "a", 10), ("n", "b", 20), ("s", "a", 7)]
    # HAVING may use an aggregate that is not in the select list.
    assert rows(db, "SELECT region FROM sales GROUP BY region HAVING COUNT(*) = 1") == [("e",)]
    # ORDER BY an aggregate not in the select list.
    assert rows(db, "SELECT region FROM sales GROUP BY region ORDER BY MIN(amount) DESC") == [("e",), ("s",), ("n",)]


def test_group_by_expression_alias_and_ordinal(db):
    db.execute("CREATE TABLE t (x INTEGER)")
    db.execute("INSERT INTO t VALUES (1), (2), (3), (4), (5)")
    by_expr = sorted(rows(db, "SELECT x % 2, COUNT(*) FROM t GROUP BY x % 2"))
    by_alias = sorted(rows(db, "SELECT x % 2 AS parity, COUNT(*) FROM t GROUP BY parity"))
    by_ordinal = sorted(rows(db, "SELECT x % 2, COUNT(*) FROM t GROUP BY 1"))
    assert by_expr == by_alias == by_ordinal == [(0, 2), (1, 3)]


def test_expressions_over_aggregates(db):
    db.execute("CREATE TABLE t (g TEXT, v INTEGER)")
    db.execute("INSERT INTO t VALUES ('a', 1), ('a', 3), ('b', 10)")
    assert rows(db, "SELECT g, SUM(v) * 2 + COUNT(*), MAX(v) - MIN(v) FROM t GROUP BY g ORDER BY g") == [
        ("a", 10, 2), ("b", 21, 0)]
    assert rows(db, "SELECT COUNT(*) * 1.0 / 3 FROM t") == [(1.0,)]


def test_ungrouped_column_is_an_error(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER)")
    with pytest.raises(SemanticError, match="column b must appear in the GROUP BY clause"):
        db.execute("SELECT a, b FROM t GROUP BY a")
    with pytest.raises(SemanticError, match="GROUP BY"):
        db.execute("SELECT a, COUNT(*) FROM t")
    with pytest.raises(SemanticError, match="GROUP BY"):
        db.execute("SELECT * FROM t GROUP BY a")
    with pytest.raises(SemanticError, match="GROUP BY"):
        db.execute("SELECT a FROM t GROUP BY a HAVING b > 1")
    with pytest.raises(SemanticError, match="nested aggregate"):
        db.execute("SELECT SUM(COUNT(*)) FROM t")
    with pytest.raises(SemanticError, match="GROUP BY clause is required before HAVING"):
        db.execute("SELECT a FROM t HAVING a > 1")
    # Qualified and unqualified references to the same grouped column are fine.
    db.execute("INSERT INTO t VALUES (1, 2)")
    assert rows(db, "SELECT t.a, a + 1 FROM t GROUP BY a") == [(1, 2)]


def test_group_by_with_where(db):
    db.execute("CREATE TABLE t (g INTEGER, v INTEGER)")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i % 5, i) for i in range(100)])
    assert rows(db, "SELECT g, COUNT(*), SUM(v) FROM t WHERE v >= 50 GROUP BY g ORDER BY g") == [
        (0, 10, 725), (1, 10, 735), (2, 10, 745), (3, 10, 755), (4, 10, 765)]


def test_int_and_real_group_together(db):
    db.execute("CREATE TABLE t (k)")
    db.execute("INSERT INTO t VALUES (1), (1.0), ('1')")
    assert len(rows(db, "SELECT k, COUNT(*) FROM t GROUP BY k")) == 2
