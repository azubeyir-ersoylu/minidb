"""Phase 9: cost-based planner - plan shapes *and* result correctness."""

from __future__ import annotations

import random

import pytest

from minidb import Database
from tests.conftest import rows


def plan(db, sql: str, params=()) -> list[str]:
    return [r[0] for r in db.execute("EXPLAIN " + sql, params).rows]


def plan_text(db, sql: str, params=()) -> str:
    return "\n".join(plan(db, sql, params))


@pytest.fixture
def big(db):
    db.execute("CREATE TABLE emp (id INTEGER PRIMARY KEY, dept INTEGER, salary INTEGER, active BOOLEAN, name TEXT)")
    db.execute("CREATE TABLE dept (id INTEGER PRIMARY KEY, title TEXT)")
    rng = random.Random(42)
    db.execute("BEGIN")
    db.executemany(
        "INSERT INTO emp VALUES (?, ?, ?, ?, ?)",
        [(i, rng.randint(1, 50), rng.randint(1000, 9000), rng.randint(0, 1), f"emp{i}") for i in range(1, 3001)],
    )
    db.executemany("INSERT INTO dept VALUES (?, ?)", [(i, f"dept{i}") for i in range(1, 51)])
    db.execute("COMMIT")
    db.execute("CREATE INDEX emp_dept ON emp (dept)")
    db.execute("CREATE INDEX emp_salary ON emp (salary)")
    db.execute("CREATE INDEX emp_active ON emp (active)")
    return db


def check_same(db, sql: str, reference_sql: str) -> list[tuple]:
    got = sorted(rows(db, sql), key=repr)
    assert got == sorted(rows(db, reference_sql), key=repr)
    return got


def test_seq_scan_without_index(big):
    lines = plan(big, "SELECT * FROM emp WHERE name = 'emp7'")
    assert lines[-1].strip().startswith("SeqScan emp")
    assert any(line.strip().startswith("Filter (name = 'emp7')") for line in lines)


def test_index_scan_for_equality(big):
    text = plan_text(big, "SELECT name FROM emp WHERE dept = 7")
    assert "IndexScan emp USING emp_dept (dept = 7)" in text
    assert "SeqScan" not in text
    check_same(big, "SELECT name FROM emp WHERE dept = 7", "SELECT name FROM emp WHERE dept + 0 = 7")


def test_primary_key_lookup(big):
    lines = plan(big, "SELECT name FROM emp WHERE id = 1234")
    assert "USING minidb_autoindex_emp_1 (id = 1234)" in lines[-1]
    assert "(est. rows=1)" in lines[-1]
    assert rows(big, "SELECT name FROM emp WHERE id = 1234") == [("emp1234",)]


def test_index_scan_for_ranges(big):
    for cond, ref in [
        ("salary > 8900", "salary + 0 > 8900"),
        ("salary >= 8900", "salary + 0 >= 8900"),
        ("salary < 1050", "salary + 0 < 1050"),
        ("salary <= 1050", "salary + 0 <= 1050"),
        ("salary BETWEEN 5000 AND 5040", "salary + 0 BETWEEN 5000 AND 5040"),
        ("1050 > salary", "1050 > salary + 0"),
        ("salary > 8000 AND salary < 8030", "salary + 0 > 8000 AND salary + 0 < 8030"),
    ]:
        sql = f"SELECT id FROM emp WHERE {cond}"
        assert "IndexScan emp USING emp_salary" in plan_text(big, sql), cond
        assert check_same(big, sql, f"SELECT id FROM emp WHERE {ref}"), cond


def test_wide_range_prefers_seq_scan(big):
    big.execute("ANALYZE")
    text = plan_text(big, "SELECT id FROM emp WHERE salary > 0")
    assert "SeqScan emp" in text and "IndexScan" not in text


def test_analyze_changes_plan_for_low_cardinality(big):
    sql = "SELECT id FROM emp WHERE active = 1"
    # Without statistics an equality on an indexed column looks selective.
    assert "IndexScan emp USING emp_active" in plan_text(big, sql)
    big.execute("ANALYZE emp")
    # Two distinct values over 3000 rows: a sequential scan is cheaper.
    assert "SeqScan emp" in plan_text(big, sql)
    stats = big.catalog.get_stats("emp")
    assert stats.nrows == 3000
    assert stats.columns["active"].ndistinct == 2
    assert stats.columns["dept"].min == 1 and stats.columns["dept"].max == 50
    check_same(big, sql, "SELECT id FROM emp WHERE active + 0 = 1")


def test_stats_persist_and_are_visible(tmp_path):
    path = tmp_path / "s.db"
    with Database(path) as db:
        db.execute("CREATE TABLE t (a INTEGER)")
        db.executemany("INSERT INTO t VALUES (?)", [(i % 4,) for i in range(40)])
        db.execute("ANALYZE")
    with Database(path) as db:
        assert db.catalog.get_stats("t").nrows == 40
        assert rows(db, "SELECT col, nrows, ndistinct FROM minidb_stat WHERE col = 'a'") == [("a", 40, 4)]


def test_composite_index_prefix_and_range(db):
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER, c TEXT)")
    db.executemany("INSERT INTO t VALUES (?, ?, ?)", [(i % 10, i, str(i)) for i in range(500)])
    db.execute("CREATE INDEX iab ON t (a, b)")
    text = plan_text(db, "SELECT c FROM t WHERE a = 3 AND b > 400")
    assert "USING iab (a = 3 AND b > 400)" in text
    check_same(db, "SELECT c FROM t WHERE a = 3 AND b > 400", "SELECT c FROM t WHERE a + 0 = 3 AND b + 0 > 400")
    # Only the second column constrained: index not usable.
    assert "SeqScan t" in plan_text(db, "SELECT c FROM t WHERE b = 5")


def test_parameters_in_index_conditions(big):
    sql = "SELECT COUNT(*) FROM emp WHERE dept = ? AND salary > ?"
    assert "IndexScan" in plan_text(big, sql, [3, 5000])
    assert rows(big, sql, [3, 5000]) == rows(big, "SELECT COUNT(*) FROM emp WHERE dept + 0 = ? AND salary + 0 > ?", [3, 5000])


def test_null_comparisons_with_index(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("CREATE INDEX ia ON t (a)")
    db.execute("INSERT INTO t VALUES (NULL), (1), (2), (NULL)")
    assert rows(db, "SELECT COUNT(*) FROM t WHERE a < 5") == [(2,)]
    assert rows(db, "SELECT COUNT(*) FROM t WHERE a = NULL") == [(0,)]
    assert rows(db, "SELECT COUNT(*) FROM t WHERE a > NULL") == [(0,)]


def test_hash_join_for_equi_join(big):
    text = plan_text(big, "SELECT e.name, d.title FROM emp e JOIN dept d ON e.dept = d.id")
    assert "HashJoin INNER ON (e.dept = d.id)" in text
    text = plan_text(big, "SELECT e.name, d.title FROM emp e JOIN dept d ON e.dept < d.id")
    assert "NestedLoopJoin INNER ON (e.dept < d.id)" in text


def test_nested_loop_for_tiny_inputs(db):
    db.execute("CREATE TABLE a (x INTEGER)")
    db.execute("CREATE TABLE b (x INTEGER)")
    db.execute("INSERT INTO a VALUES (1), (2)")
    db.execute("INSERT INTO b VALUES (2)")
    assert "HashJoin" in plan_text(db, "SELECT * FROM a JOIN b ON a.x = b.x")
    db.execute("ANALYZE")
    assert "NestedLoopJoin" in plan_text(db, "SELECT * FROM a JOIN b ON a.x = b.x")
    assert rows(db, "SELECT * FROM a JOIN b ON a.x = b.x") == [(2, 2)]


def test_predicate_pushdown_below_join(big):
    lines = plan(big, """SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id
                         WHERE d.title = 'dept3' AND e.salary > 8990""")
    join_line = next(i for i, l in enumerate(lines) if "Join" in l)
    join_depth = len(lines[join_line]) - len(lines[join_line].lstrip())
    # The single-table predicates sit below the join, next to their scans.
    filter_line = next(l for l in lines if "Filter (d.title = 'dept3')" in l)
    assert len(filter_line) - len(filter_line.lstrip()) > join_depth
    assert any("IndexScan emp AS e USING emp_salary" in l for l in lines)
    check_same(big, """SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id
                       WHERE d.title = 'dept3' AND e.salary > 8990""",
               """SELECT e.name FROM emp e, dept d WHERE e.dept + 0 = d.id + 0
                  AND d.title || '' = 'dept3' AND e.salary + 0 > 8990""")


def test_left_join_where_on_right_table_not_pushed(big):
    lines = plan(big, """SELECT d.title, e.id FROM dept d LEFT JOIN emp e ON e.dept = d.id
                         WHERE e.salary > 8990""")
    assert lines[0].strip().startswith("Project")
    assert lines[1].strip().startswith("Filter (e.salary > 8990)")
    assert "Join LEFT" in lines[2]
    # ON conditions on the right table are pushed into its access path.
    lines = plan(big, """SELECT d.title, e.id FROM dept d LEFT JOIN emp e ON e.dept = d.id AND e.salary > 8990""")
    assert any("IndexScan emp AS e USING emp_salary" in l for l in lines)


def test_explain_tree_is_indented(big):
    lines = plan(big, """SELECT d.title, COUNT(*) AS n FROM emp e JOIN dept d ON e.dept = d.id
                         WHERE e.salary > 5000 GROUP BY d.title ORDER BY n DESC LIMIT 5""")
    shapes = [(len(l) - len(l.lstrip()), l.strip().split(" ")[0]) for l in lines]
    assert shapes[0] == (0, "Limit")
    assert shapes[1] == (2, "Sort")
    assert shapes[2] == (4, "Project")
    assert shapes[3] == (6, "HashAggregate")
    assert shapes[4][1] == "HashJoin" and shapes[4][0] == 8
    assert all("est. rows=" in l for l in lines[3:])


def test_explain_dml(big):
    lines = plan(big, "DELETE FROM emp WHERE dept = 4")
    assert lines[0] == "Delete emp"
    assert "IndexScan emp USING emp_dept" in lines[1]
    lines = plan(big, "UPDATE emp SET salary = 0 WHERE id = 5")
    assert lines[0] == "Update emp"
    before = rows(big, "SELECT COUNT(*) FROM emp")
    assert before == [(3000,)]  # EXPLAIN never executes


def test_update_delete_through_index(big):
    big.execute("UPDATE emp SET salary = salary + 1 WHERE dept = 9")
    big.execute("DELETE FROM emp WHERE salary BETWEEN 2000 AND 2100")
    assert big.check_integrity() == []
    assert rows(big, "SELECT COUNT(*) FROM emp WHERE salary BETWEEN 2000 AND 2100") == [(0,)]


def test_random_queries_index_vs_scan(big):
    """Every index-planned query must return the same rows as a forced scan."""
    rng = random.Random(1)
    for _ in range(60):
        lo = rng.randint(900, 9100)
        hi = lo + rng.randint(0, 400)
        d = rng.randint(0, 52)
        op = rng.choice(["<", "<=", ">", ">=", "="])
        sql = f"SELECT id FROM emp WHERE dept = {d} OR salary {op} {lo}"
        check_same(big, sql, f"SELECT id FROM emp WHERE dept + 0 = {d} OR salary + 0 {op} {lo}")
        sql = f"SELECT id FROM emp WHERE salary BETWEEN {lo} AND {hi} AND dept {op} {d}"
        check_same(big, sql, f"SELECT id FROM emp WHERE salary + 0 BETWEEN {lo} AND {hi} AND dept + 0 {op} {d}")
