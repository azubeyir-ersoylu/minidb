"""Phase 11: the command line shell, driven through stdin redirection."""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest

from minidb import Database
from minidb.cli.repl import Shell, has_sql, split_statements

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 60


def run_cli(args: list[str], script: str = "", cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "minidb", *args],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=TIMEOUT,
        env=env,
        cwd=str(cwd or ROOT),
    )


def out(result: subprocess.CompletedProcess) -> str:
    return result.stdout.decode("utf-8").replace("\r\n", "\n")


def err(result: subprocess.CompletedProcess) -> str:
    return result.stderr.decode("utf-8").replace("\r\n", "\n")


# ---------------------------------------------------------------------------
# Statement splitting (no subprocess)
# ---------------------------------------------------------------------------

def test_split_statements():
    stmts, rest = split_statements("SELECT 'a;b'; SELECT \"x;\" -- c;\n; SELECT 1 /* ; */ ;  SELECT")
    assert stmts == ["SELECT 'a;b';", " SELECT \"x;\" -- c;\n;", " SELECT 1 /* ; */ ;"]
    assert rest == "  SELECT"
    assert split_statements("SELECT 'unterminated;") == ([], "SELECT 'unterminated;")


def test_has_sql():
    assert not has_sql("  -- just a comment\n /* and this */ ; ")
    assert has_sql("-- c\nSELECT 1")


def test_shell_in_process(tmp_path):
    with Database(tmp_path / "x.db") as db:
        stdout, stderr = io.StringIO(), io.StringIO()
        shell = Shell(db, stdout, stderr)
        code = shell.run(["CREATE TABLE t (a INTEGER);\n", "INSERT INTO t VALUES (1),\n", "(2);\n",
                          "SELECT a FROM t ORDER BY a;\n", ".tables\n", "SELECT bad;\n"])
        assert code == 1
        assert "| 1 |" in stdout.getvalue() and "(2 rows)" in stdout.getvalue()
        assert "Error: no such column: bad" in stderr.getvalue()


# ---------------------------------------------------------------------------
# Through the real entry point
# ---------------------------------------------------------------------------

def test_script_via_stdin(tmp_path):
    db = tmp_path / "cli.db"
    script = """
-- comments are fine
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT);
INSERT INTO users (name, city) VALUES
    ('Ada', 'London'),
    ('Zübeyir', 'İstanbul'),
    ('Semi; Colon', NULL);
SELECT id, name, city
FROM users
ORDER BY id;
"""
    result = run_cli([str(db)], script)
    assert result.returncode == 0, err(result)
    assert out(result) == (
        "+----+-------------+----------+\n"
        "| id | name        | city     |\n"
        "+----+-------------+----------+\n"
        "|  1 | Ada         | London   |\n"
        "|  2 | Zübeyir     | İstanbul |\n"
        "|  3 | Semi; Colon | NULL     |\n"
        "+----+-------------+----------+\n"
        "(3 rows)\n"
    )
    # Data persisted for the next invocation.
    again = run_cli([str(db)], "SELECT COUNT(*) AS n FROM users;")
    assert "| 3 |" in out(again)


def test_errors_go_to_stderr_and_processing_continues(tmp_path):
    result = run_cli([str(tmp_path / "e.db")], "SELECT * FROM missing;\nSELECT 42 AS answer;\nSELEC 1;\n")
    assert result.returncode == 1
    assert "Error: no such table: missing" in err(result)
    assert "syntax" not in out(result)
    assert "line 1, column 1" in err(result)
    assert "|     42 |" in out(result)


def test_dot_commands(tmp_path):
    script = """
CREATE TABLE a (id INTEGER PRIMARY KEY, x TEXT UNIQUE);
CREATE TABLE b (y REAL);
CREATE INDEX b_y ON b (y);
.tables
.schema b
.indexes
.timer on
SELECT 1;
.timer off
.help
.bogus
"""
    result = run_cli([str(tmp_path / "d.db")], script)
    text = out(result)
    assert "a  b" in text
    assert "CREATE TABLE b (y REAL);\nCREATE INDEX b_y ON b (y);" in text
    assert "| minidb_autoindex_a_1 | a     | id      | UNIQUE (auto) |" in text
    assert "| b_y                  | b     | y       |               |" in text
    assert "Run Time:" in text
    assert ".import FILE TABLE" in text
    assert "unknown command .bogus" in err(result)


def test_quit_stops_reading(tmp_path):
    result = run_cli([str(tmp_path / "q.db")], "SELECT 1 AS a;\n.quit\nSELECT 2 AS b;\n")
    assert "| a |" in out(result) and "| b |" not in out(result)
    assert result.returncode == 0


def test_statement_without_final_semicolon_runs_at_eof(tmp_path):
    result = run_cli([str(tmp_path / "s.db")], "SELECT 7 AS seven")
    assert "|     7 |" in out(result)


def test_command_option(tmp_path):
    result = run_cli([str(tmp_path / "c.db"), "-c", "CREATE TABLE t (a INTEGER); INSERT INTO t VALUES (5); SELECT a FROM t;"])
    assert result.returncode == 0
    assert "| 5 |" in out(result)


def test_explain_output_is_raw(tmp_path):
    result = run_cli([str(tmp_path / "x.db")], "CREATE TABLE t (a INTEGER);\nEXPLAIN SELECT a FROM t WHERE a > 1;\n")
    lines = out(result).splitlines()
    assert lines[0].startswith("Project [a]")
    assert lines[1].startswith("  Filter (a > 1)")


def test_import_and_export_round_trip(tmp_path):
    src = tmp_path / "people.csv"
    src.write_text("name,age,score,city\nAda,36,9.5,London\nZübeyir,30,,İstanbul\n\"Smith, J\",41,7,\n",
                   encoding="utf-8")
    dst = tmp_path / "out.csv"
    script = f"""
.import {src} people
SELECT name, age, score, city FROM people ORDER BY age;
.schema people
.export people {dst}
"""
    result = run_cli([str(tmp_path / "imp.db")], script)
    assert result.returncode == 0, err(result)
    text = out(result)
    assert "Imported 3 rows into people" in text
    assert "CREATE TABLE people (name TEXT, age INTEGER, score REAL, city TEXT);" in text
    assert "| Zübeyir  |  30 |  NULL | İstanbul |" in text
    assert "Exported 3 rows" in text
    with open(dst, newline="", encoding="utf-8") as f:
        exported = list(csv.reader(f))
    assert exported[0] == ["name", "age", "score", "city"]
    assert ["Smith, J", "41", "7.0", ""] in exported


def test_import_into_existing_table(tmp_path):
    src = tmp_path / "rows.csv"
    src.write_text("id,flag\n1,true\n2,0\n", encoding="utf-8")
    script = f"""CREATE TABLE t (id INTEGER PRIMARY KEY, flag BOOLEAN);
.import {src} t
SELECT * FROM t ORDER BY id;
.import {tmp_path / 'missing.csv'} t
"""
    result = run_cli([str(tmp_path / "e.db")], script)
    assert "|  1 |    1 |" in out(result) and "|  2 |    0 |" in out(result)
    assert "Error:" in err(result)


def test_locked_database_reports_error(tmp_path):
    path = tmp_path / "busy.db"
    with Database(path):
        result = run_cli([str(path)], "SELECT 1;")
    assert result.returncode == 1
    assert "database is locked" in err(result)


def test_missing_database_argument():
    result = run_cli([], "")
    assert result.returncode == 2
    assert "database file is required" in err(result)
