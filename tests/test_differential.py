"""Phase 12: differential testing against Python's built-in sqlite3.

Random schemas, data and queries (seeded, so every run is reproducible)
are executed by both engines and the results compared.  On a mismatch the
case is shrunk automatically and printed as a ready-to-run SQL script;
shrunk cases found during development live in ``test_regressions.py``.
"""

from __future__ import annotations

import itertools
import random
import sqlite3

import pytest

from tests.sqlgen import (
    INTEGER,
    Engines,
    ExprGen,
    Query,
    QueryGen,
    Scope,
    Table,
    canonical,
    check,
    random_schema,
    random_value,
    repro_script,
    rows_equal,
    shrink,
)

NUM_SCHEMAS = 12
QUERIES_PER_SCHEMA = 200


def _report(tmp_path, tables: list[Table], query: Query, problem: str) -> str:
    counter = itertools.count()

    def fails(cand_tables: list[Table], cand_query: Query) -> bool:
        engines = Engines(cand_tables, str(tmp_path / f"shrink{next(counter)}.db"), temp_dir=str(tmp_path))
        try:
            return check(engines, cand_query) is not None
        finally:
            engines.close()

    small_tables, small_query = shrink(tables, query, fails)
    return f"{problem}\n\nMinimized reproduction:\n{repro_script(small_tables, small_query)}"


def run_differential(tmp_path, seeds: range, queries_per_schema: int) -> int:
    total = 0
    for seed in seeds:
        rng = random.Random(seed)
        tables = random_schema(rng)
        engines = Engines(tables, str(tmp_path / f"diff{seed}.db"), temp_dir=str(tmp_path))
        failure = None
        try:
            gen = QueryGen(rng, tables)
            for _ in range(queries_per_schema):
                query = gen.query()
                total += 1
                problem = check(engines, query)
                if problem is not None:
                    failure = (query, problem)
                    break
        finally:
            engines.close()
        if failure is not None:
            pytest.fail(f"seed {seed}: " + _report(tmp_path, tables, *failure), pytrace=False)
    return total


def test_differential_smoke(tmp_path):
    """A quick slice of the differential test that runs with the fast suite."""
    assert run_differential(tmp_path, range(9000, 9002), 40) == 80


@pytest.mark.slow
def test_differential_queries(tmp_path):
    total = run_differential(tmp_path, range(1000, 1000 + NUM_SCHEMAS), QUERIES_PER_SCHEMA)
    assert total >= 2000


@pytest.mark.slow
def test_differential_dml(tmp_path):
    """Random INSERT / UPDATE / DELETE streams leave both engines identical."""
    statements = 0
    for seed in range(5000, 5006):
        rng = random.Random(seed)
        tables = random_schema(rng)
        engines = Engines(tables, str(tmp_path / f"dml{seed}.db"), temp_dir=str(tmp_path))
        try:
            exprs = ExprGen(rng, tables)
            next_id = {t.name: len(t.rows) + 1 for t in tables}
            for step in range(120):
                table = rng.choice(tables)
                scope = Scope([(c, typ) for c, typ in table.columns])
                kind = rng.random()
                if kind < 0.35:
                    values = [next_id[table.name]] + [random_value(rng, typ) for _, typ in table.columns[1:]]
                    next_id[table.name] += 1
                    marks = ", ".join("?" for _ in values)
                    sql, params = f"INSERT INTO {table.name} VALUES ({marks})", values
                elif kind < 0.75:
                    col, typ = rng.choice(table.columns[1:])
                    sql = f"UPDATE {table.name} SET {col} = {exprs.expr(typ, scope, 1)}"
                    if rng.random() < 0.8:
                        sql += f" WHERE {exprs.pred(scope, 1)}"
                    params = []
                else:
                    sql = f"DELETE FROM {table.name} WHERE {exprs.pred(scope, 1)}"
                    params = []
                mine_err = theirs_err = None
                try:
                    engines.mini.execute(sql, params)
                except Exception as exc:  # noqa: BLE001
                    mine_err = exc
                try:
                    engines.lite.execute(sql, params)
                except sqlite3.Error as exc:
                    theirs_err = exc
                assert (mine_err is None) == (theirs_err is None), f"{sql}: minidb={mine_err!r} sqlite={theirs_err!r}"
                statements += 1
                if step % 10 == 9 or step == 119:
                    for t in tables:
                        q = f"SELECT * FROM {t.name} ORDER BY id"
                        mine = engines.mini.execute(q).rows
                        theirs = engines.lite.execute(q).fetchall()
                        assert len(mine) == len(theirs), f"seed {seed} after {sql}"
                        for a, b in zip(mine, theirs):
                            assert rows_equal(a, b), f"seed {seed} after {sql}: {a!r} != {b!r}"
            assert engines.mini.check_integrity() == []
        finally:
            engines.close()
    assert statements == 6 * 120


def test_shrinker_minimizes_a_failing_case():
    """The shrinker removes every query part and row not needed to fail."""
    rng = random.Random(7)
    tables = random_schema(rng, ntables=2)
    target = tables[0].rows[5]
    query = Query(["a.id"], f"{tables[0].name} a", where=["a.id > 0", "a.id < 1000"], order_by=[(1, True)],
                  distinct=True)

    def fails(cand_tables, cand_query):
        # Pretend the bug needs the row `target` and the first WHERE term.
        return target in cand_tables[0].rows and "a.id > 0" in cand_query.where

    small_tables, small_query = shrink(tables, query, fails)
    assert small_tables[0].rows == [target]
    assert small_tables[1].rows == []
    assert small_query.where == ["a.id > 0"]
    assert not small_query.distinct and not small_query.order_by
    script = repro_script(small_tables, small_query)
    assert script.endswith("SELECT a.id FROM t0 a WHERE (a.id > 0);")
