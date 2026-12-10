"""Phase 5: lexer and recursive-descent parser."""

from __future__ import annotations

import pytest

from minidb.errors import SQLSyntaxError
from minidb.sql import ast
from minidb.sql.lexer import FLOAT, IDENT, INTEGER, KEYWORD, STRING, tokenize
from minidb.sql.parser import parse, parse_expression, parse_one

C = lambda name, table=None: ast.ColumnRef(table, name)  # noqa: E731
L = ast.Literal


# ---------------------------------------------------------------------------
# Lexer
# ---------------------------------------------------------------------------

def test_tokens_and_positions():
    toks = tokenize("SELECT a,\n  'it''s' FROM t -- comment\nWHERE x >= 1.5e3")
    kinds = [(t.kind, t.value) for t in toks[:-1]]
    assert kinds == [
        (KEYWORD, "SELECT"), (IDENT, "a"), ("OP", ","), (STRING, "it's"), (KEYWORD, "FROM"),
        (IDENT, "t"), (KEYWORD, "WHERE"), (IDENT, "x"), ("OP", ">="), (FLOAT, "1.5e3"),
    ]
    string_tok = toks[3]
    assert (string_tok.line, string_tok.column) == (2, 3)
    assert (toks[6].line, toks[6].column) == (3, 1)


def test_keywords_case_insensitive_identifiers_preserved():
    toks = tokenize("select Name from Users")
    assert toks[0].kind == KEYWORD and toks[0].value == "SELECT"
    assert toks[1].kind == IDENT and toks[1].value == "Name"


def test_quoted_identifiers():
    toks = tokenize('"select" [my col] `x``y`')
    assert [(t.kind, t.value) for t in toks[:-1]] == [(IDENT, "select"), (IDENT, "my col"), (IDENT, "x`y")]


def test_block_comments_and_numbers():
    toks = tokenize("/* multi\nline */ 42 .5 7.")
    assert [(t.kind, t.value) for t in toks[:-1]] == [(INTEGER, "42"), (FLOAT, ".5"), (FLOAT, "7.")]
    assert toks[0].line == 2


@pytest.mark.parametrize(
    "sql,line,col",
    [("SELECT 'abc", 1, 8), ("SELECT\n  #", 2, 3), ("SELECT /* x", 1, 8), ("SELECT 12abc", 1, 8)],
)
def test_lexer_errors_have_positions(sql, line, col):
    with pytest.raises(SQLSyntaxError) as info:
        tokenize(sql)
    assert (info.value.line, info.value.column) == (line, col)
    assert f"line {line}, column {col}" in str(info.value)


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

def test_precedence():
    assert parse_expression("1 + 2 * 3") == ast.Binary("+", L(1), ast.Binary("*", L(2), L(3)))
    assert parse_expression("a OR b AND c") == ast.Binary("OR", C("a"), ast.Binary("AND", C("b"), C("c")))
    assert parse_expression("NOT a = 1") == ast.Unary("NOT", ast.Binary("=", C("a"), L(1)))
    assert parse_expression("a < 1 = b > 2") == ast.Binary("=", ast.Binary("<", C("a"), L(1)), ast.Binary(">", C("b"), L(2)))
    assert parse_expression("'a' || 'b' * 2") == ast.Binary("*", ast.Binary("||", L("a"), L("b")), L(2))
    assert parse_expression("(1 + 2) * 3") == ast.Binary("*", ast.Binary("+", L(1), L(2)), L(3))
    assert parse_expression("1 - 2 - 3") == ast.Binary("-", ast.Binary("-", L(1), L(2)), L(3))


def test_negative_literals_and_extremes():
    assert parse_expression("-5") == L(-5)
    assert parse_expression("-9223372036854775808") == L(-(2**63))
    assert parse_expression("- 2.5") == L(-2.5)
    assert parse_expression("-a") == ast.Unary("-", C("a"))
    with pytest.raises(SQLSyntaxError, match="out of range"):
        parse_expression("9223372036854775808")


def test_predicates():
    assert parse_expression("a BETWEEN 1 AND 2 AND b") == ast.Binary(
        "AND", ast.Between(C("a"), L(1), L(2)), C("b"))
    assert parse_expression("a NOT BETWEEN 1 AND 2") == ast.Between(C("a"), L(1), L(2), negated=True)
    assert parse_expression("a IN (1, 2)") == ast.InList(C("a"), (L(1), L(2)))
    assert parse_expression("a NOT IN ()") == ast.InList(C("a"), (), negated=True)
    assert parse_expression("name LIKE 'a%'") == ast.Like(C("name"), L("a%"))
    assert parse_expression("name NOT LIKE 'a%'") == ast.Like(C("name"), L("a%"), negated=True)
    assert parse_expression("a IS NULL") == ast.IsNull(C("a"))
    assert parse_expression("a IS NOT NULL") == ast.IsNull(C("a"), negated=True)
    assert parse_expression("a IS NOT b") == ast.Binary("ISNOT", C("a"), C("b"))
    assert parse_expression("a <> b") == ast.Binary("!=", C("a"), C("b"))
    sub = parse_expression("x IN (SELECT y FROM t)")
    assert isinstance(sub, ast.InSubquery) and isinstance(sub.query, ast.Select)


def test_functions_and_literals():
    assert parse_expression("COUNT(*)") == ast.FuncCall("COUNT", (), star=True)
    assert parse_expression("count(DISTINCT a)") == ast.FuncCall("COUNT", (C("a"),), distinct=True)
    assert parse_expression("t.a") == C("a", "t")
    assert parse_expression("TRUE") == L(1) and parse_expression("FALSE") == L(0)
    assert parse_expression("NULL") == L(None)
    assert parse_expression("'it''s'") == L("it's")
    assert parse_expression("CASE WHEN a THEN 1 ELSE 2 END") == ast.Case(None, ((C("a"), L(1)),), L(2))
    assert parse_expression("CAST(a AS TEXT)") == ast.Cast(C("a"), "TEXT")
    with pytest.raises(SQLSyntaxError, match=r"SUM\(\*\)"):
        parse_expression("SUM(*)")


# ---------------------------------------------------------------------------
# Statements
# ---------------------------------------------------------------------------

def test_create_table():
    stmt = parse_one("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY,
            name VARCHAR(30) NOT NULL DEFAULT 'anon',
            score REAL DEFAULT -1.5,
            flag BOOLEAN DEFAULT TRUE,
            email TEXT UNIQUE,
            UNIQUE (name, email)
        )""")
    assert isinstance(stmt, ast.CreateTable)
    assert stmt.if_not_exists and stmt.name == "users"
    id_col, name_col, score_col, flag_col, email_col = stmt.columns
    assert id_col.primary_key and id_col.type_name == "INTEGER"
    assert name_col.type_name == "VARCHAR(30)" and name_col.not_null and name_col.default == L("anon")
    assert score_col.default == L(-1.5)
    assert flag_col.default == L(1)
    assert email_col.unique
    assert stmt.uniques == (("name", "email"),)


def test_create_table_composite_pk():
    stmt = parse_one("CREATE TABLE t (a INT, b TEXT, PRIMARY KEY (a, b))")
    assert stmt.primary_key == ("a", "b")


def test_index_statements():
    assert parse_one("CREATE UNIQUE INDEX i ON t (a, b)") == ast.CreateIndex("i", "t", ("a", "b"), unique=True)
    assert parse_one("CREATE INDEX IF NOT EXISTS i ON t(a)") == ast.CreateIndex("i", "t", ("a",), if_not_exists=True)
    assert parse_one("DROP INDEX IF EXISTS i") == ast.DropIndex("i", True)
    assert parse_one("DROP TABLE t") == ast.DropTable("t")


def test_insert():
    stmt = parse_one("INSERT INTO t (a, b) VALUES (1, 'x'), (2, NULL)")
    assert stmt == ast.Insert("t", ("a", "b"), rows=((L(1), L("x")), (L(2), L(None))))
    stmt = parse_one("INSERT INTO t SELECT * FROM u")
    assert stmt.query is not None and stmt.columns is None


def test_update_delete():
    assert parse_one("UPDATE t SET a = a + 1, b = 'z' WHERE id = 3") == ast.Update(
        "t", (("a", ast.Binary("+", C("a"), L(1))), ("b", L("z"))), ast.Binary("=", C("id"), L(3)))
    assert parse_one("DELETE FROM t") == ast.Delete("t", None)


def test_full_select():
    stmt = parse_one("""
        SELECT DISTINCT u.name AS n, COUNT(*) total, o.*
        FROM users u
        INNER JOIN orders AS o ON o.user_id = u.id
        LEFT OUTER JOIN items i ON i.order_id = o.id
        WHERE u.age > 18
        GROUP BY u.name
        HAVING COUNT(*) > 1
        ORDER BY n DESC, 2
        LIMIT 10 OFFSET 5
    """)
    assert isinstance(stmt, ast.Select)
    assert stmt.distinct
    assert stmt.items[0] == ast.SelectItem(C("name", "u"), "n")
    assert stmt.items[1].alias == "total"
    assert stmt.items[2].expr == ast.Star("o")
    join = stmt.from_
    assert isinstance(join, ast.Join) and join.kind == "LEFT"
    assert isinstance(join.left, ast.Join) and join.left.kind == "INNER"
    assert join.left.left == ast.TableRef("users", "u")
    assert stmt.group_by == (C("name", "u"),)
    assert stmt.order_by == (ast.OrderItem(C("n"), True), ast.OrderItem(L(2), False))
    assert stmt.limit == L(10) and stmt.offset == L(5)


def test_select_item_text_used_for_names():
    stmt = parse_one("SELECT a + 1, b FROM t")
    assert stmt.items[0].text == "a + 1"


def test_limit_comma_form():
    stmt = parse_one("SELECT a FROM t LIMIT 5, 10")
    assert stmt.limit == L(10) and stmt.offset == L(5)


def test_comma_join_is_cross():
    stmt = parse_one("SELECT * FROM a, b")
    assert stmt.from_.kind == "CROSS"


def test_transactions_and_misc():
    assert parse("BEGIN; COMMIT; ROLLBACK; BEGIN TRANSACTION; END") == [
        ast.Begin(), ast.Commit(), ast.Rollback(), ast.Begin(), ast.Commit()]
    assert parse_one("EXPLAIN SELECT 1") == ast.Explain(ast.Select((ast.SelectItem(L(1)),)))
    assert parse_one("ANALYZE") == ast.Analyze(None)
    assert parse_one("ANALYZE t") == ast.Analyze("t")


def test_script_with_comments_and_empty_statements():
    stmts = parse(";; -- nothing\nSELECT 1; ; SELECT 2 -- trailing\n;")
    assert len(stmts) == 2


def test_parameters_are_numbered():
    stmt = parse_one("SELECT ? + ? FROM t WHERE a = ?")
    assert stmt.items[0].expr == ast.Binary("+", ast.Param(0), ast.Param(1))
    assert stmt.where == ast.Binary("=", C("a"), ast.Param(2))


@pytest.mark.parametrize(
    "sql,line,col,fragment",
    [
        ("SELECT * FORM t", 1, 10, "unexpected"),
        ("SELECT a FROM t WHERE", 1, 22, "end of input"),
        ("SELECT a,\nFROM t", 2, 1, "expected an expression"),
        ("INSERT INTO t VALUES (1, 2", 1, 27, "expected ')'"),
        ("CREATE TABLE t (a INT,\n  PRIMARY KEY a)", 2, 15, "expected '('"),
        ("UPDATE t a = 1", 1, 10, "expected SET"),
        ("SELECT * FROM t LEFT JOIN u", 1, 28, "ON clause"),
        ("DROP VIEW v", 1, 6, "expected TABLE or INDEX"),
        ("FOO BAR", 1, 1, "expected a statement"),
    ],
)
def test_syntax_errors_report_line_and_column(sql, line, col, fragment):
    with pytest.raises(SQLSyntaxError) as info:
        parse(sql)
    err = info.value
    assert fragment in str(err)
    assert (err.line, err.column) == (line, col), str(err)


def test_ast_nodes_are_hashable_and_structural():
    a = parse_expression("t.a + 1")
    b = parse_expression("t.a  +  1")
    assert a == b and hash(a) == hash(b)
