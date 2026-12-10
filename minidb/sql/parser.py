"""Recursive-descent SQL parser producing :mod:`minidb.sql.ast` nodes.

Operator precedence, lowest first (same as SQLite)::

    OR
    AND
    NOT
    =  ==  !=  <>  IS [NOT]  [NOT] IN  [NOT] LIKE  [NOT] BETWEEN  IS [NOT] NULL
    <  <=  >  >=
    +  -
    *  /  %
    ||
    unary -  +
"""

from __future__ import annotations

from typing import Optional

from minidb.constants import INT64_MAX, INT64_MIN
from minidb.errors import SQLSyntaxError
from minidb.sql import ast
from minidb.sql.lexer import EOF, FLOAT, IDENT, INTEGER, KEYWORD, OP, PARAM, STRING, Token, tokenize


class Parser:
    """Parses one SQL string (possibly several ``;``-separated statements)."""

    def __init__(self, sql: str) -> None:
        self.sql = sql
        self.tokens = tokenize(sql)
        self.pos = 0
        self.param_count = 0

    # ------------------------------------------------------------------
    # Token helpers
    # ------------------------------------------------------------------
    @property
    def tok(self) -> Token:
        return self.tokens[self.pos]

    def peek(self, offset: int = 1) -> Token:
        return self.tokens[min(self.pos + offset, len(self.tokens) - 1)]

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        if tok.kind != EOF:
            self.pos += 1
        return tok

    def error(self, message: str, tok: Optional[Token] = None) -> SQLSyntaxError:
        tok = tok or self.tok
        return SQLSyntaxError(message, tok.line, tok.column)

    def is_kw(self, *words: str) -> bool:
        return self.tok.kind == KEYWORD and self.tok.value in words

    def is_op(self, *ops: str) -> bool:
        return self.tok.kind == OP and self.tok.value in ops

    def accept_kw(self, *words: str) -> bool:
        if self.is_kw(*words):
            self.advance()
            return True
        return False

    def accept_op(self, op: str) -> bool:
        if self.is_op(op):
            self.advance()
            return True
        return False

    def expect_kw(self, word: str) -> Token:
        if not self.is_kw(word):
            raise self.error(f"expected {word} but found {self.tok.describe()}")
        return self.advance()

    def expect_op(self, op: str) -> Token:
        if not self.is_op(op):
            raise self.error(f"expected '{op}' but found {self.tok.describe()}")
        return self.advance()

    def expect_ident(self, what: str = "identifier") -> str:
        if self.tok.kind != IDENT:
            raise self.error(f"expected {what} but found {self.tok.describe()}")
        return self.advance().value

    def is_word(self, word: str) -> bool:
        """Contextual (non-reserved) keyword check, e.g. KEY or TRANSACTION."""
        return self.tok.kind == IDENT and self.tok.value.upper() == word

    # ------------------------------------------------------------------
    # Statements
    # ------------------------------------------------------------------
    def parse_script(self) -> list[ast.Statement]:
        statements: list[ast.Statement] = []
        while True:
            while self.accept_op(";"):
                pass
            if self.tok.kind == EOF:
                return statements
            statements.append(self.parse_statement())
            if self.tok.kind != EOF and not self.is_op(";"):
                raise self.error(f"unexpected {self.tok.describe()} after end of statement")

    def parse_statement(self) -> ast.Statement:
        tok = self.tok
        if tok.kind != KEYWORD:
            raise self.error(f"expected a statement but found {tok.describe()}")
        word = tok.value
        if word == "SELECT":
            return self.parse_select()
        if word == "INSERT":
            return self.parse_insert()
        if word == "UPDATE":
            return self.parse_update()
        if word == "DELETE":
            return self.parse_delete()
        if word == "CREATE":
            return self.parse_create()
        if word == "DROP":
            return self.parse_drop()
        if word == "BEGIN":
            self.advance()
            if self.is_word("TRANSACTION"):
                self.advance()
            return ast.Begin()
        if word in ("COMMIT", "END"):
            self.advance()
            if self.is_word("TRANSACTION"):
                self.advance()
            return ast.Commit()
        if word == "ROLLBACK":
            self.advance()
            if self.is_word("TRANSACTION"):
                self.advance()
            return ast.Rollback()
        if word == "EXPLAIN":
            self.advance()
            inner = self.parse_statement()
            if isinstance(inner, ast.Explain):
                raise self.error("EXPLAIN cannot be nested", tok)
            return ast.Explain(inner)
        if word == "ANALYZE":
            self.advance()
            if self.tok.kind == IDENT:
                return ast.Analyze(self.advance().value)
            return ast.Analyze(None)
        raise self.error(f"expected a statement but found {tok.describe()}")

    # --- CREATE / DROP -------------------------------------------------
    def parse_if_not_exists(self) -> bool:
        if self.accept_kw("IF"):
            self.expect_kw("NOT")
            self.expect_kw("EXISTS")
            return True
        return False

    def parse_create(self) -> ast.Statement:
        self.expect_kw("CREATE")
        if self.accept_kw("UNIQUE"):
            self.expect_kw("INDEX")
            return self.parse_create_index(unique=True)
        if self.accept_kw("INDEX"):
            return self.parse_create_index(unique=False)
        if self.accept_kw("TABLE"):
            return self.parse_create_table()
        raise self.error(f"expected TABLE or INDEX after CREATE but found {self.tok.describe()}")

    def parse_name_list(self) -> tuple[str, ...]:
        self.expect_op("(")
        names = [self.expect_ident("column name")]
        if self.accept_kw("ASC", "DESC"):
            pass
        while self.accept_op(","):
            names.append(self.expect_ident("column name"))
            self.accept_kw("ASC", "DESC")
        self.expect_op(")")
        return tuple(names)

    def parse_create_index(self, unique: bool) -> ast.CreateIndex:
        if_not_exists = self.parse_if_not_exists()
        name = self.expect_ident("index name")
        self.expect_kw("ON")
        table = self.expect_ident("table name")
        columns = self.parse_name_list()
        return ast.CreateIndex(name, table, columns, unique, if_not_exists)

    def parse_create_table(self) -> ast.CreateTable:
        if_not_exists = self.parse_if_not_exists()
        name = self.expect_ident("table name")
        self.expect_op("(")
        columns: list[ast.ColumnDef] = []
        primary_key: tuple[str, ...] = ()
        uniques: list[tuple[str, ...]] = []
        while True:
            if self.is_word("CONSTRAINT"):
                self.advance()
                self.expect_ident("constraint name")
            if self.is_kw("PRIMARY"):
                tok = self.advance()
                if not self.is_word("KEY"):
                    raise self.error(f"expected KEY but found {self.tok.describe()}")
                self.advance()
                if primary_key:
                    raise self.error("table has more than one primary key", tok)
                primary_key = self.parse_name_list()
            elif self.is_kw("UNIQUE"):
                self.advance()
                uniques.append(self.parse_name_list())
            else:
                if columns and (primary_key or uniques):
                    raise self.error("column definitions must come before table constraints")
                columns.append(self.parse_column_def())
            if self.accept_op(","):
                continue
            self.expect_op(")")
            break
        if not columns:
            raise self.error("a table needs at least one column")
        return ast.CreateTable(name, tuple(columns), primary_key, tuple(uniques), if_not_exists)

    def parse_column_def(self) -> ast.ColumnDef:
        name = self.expect_ident("column name")
        type_words: list[str] = []
        while self.tok.kind == IDENT and not self.is_word("CONSTRAINT"):
            type_words.append(self.advance().value)
        type_name: Optional[str] = " ".join(type_words) if type_words else None
        if type_name is not None and self.accept_op("("):
            args = [self.advance().value]
            while self.accept_op(","):
                args.append(self.advance().value)
            self.expect_op(")")
            type_name += "(" + ",".join(args) + ")"
        not_null = primary_key = unique = False
        default: Optional[ast.Expr] = None
        while True:
            if self.is_word("CONSTRAINT"):
                self.advance()
                self.expect_ident("constraint name")
            if self.is_kw("PRIMARY"):
                self.advance()
                if not self.is_word("KEY"):
                    raise self.error(f"expected KEY but found {self.tok.describe()}")
                self.advance()
                self.accept_kw("ASC", "DESC")
                primary_key = True
            elif self.is_kw("NOT"):
                self.advance()
                self.expect_kw("NULL")
                not_null = True
            elif self.is_kw("NULL"):
                self.advance()
            elif self.is_kw("UNIQUE"):
                self.advance()
                unique = True
            elif self.is_kw("DEFAULT"):
                self.advance()
                if self.accept_op("("):
                    default = self.parse_expr()
                    self.expect_op(")")
                else:
                    default = self.parse_unary()
            else:
                break
        return ast.ColumnDef(name, type_name, not_null, primary_key, unique, default)

    def parse_drop(self) -> ast.Statement:
        self.expect_kw("DROP")
        if self.accept_kw("TABLE"):
            if_exists = self.parse_if_exists()
            return ast.DropTable(self.expect_ident("table name"), if_exists)
        if self.accept_kw("INDEX"):
            if_exists = self.parse_if_exists()
            return ast.DropIndex(self.expect_ident("index name"), if_exists)
        raise self.error(f"expected TABLE or INDEX after DROP but found {self.tok.describe()}")

    def parse_if_exists(self) -> bool:
        if self.accept_kw("IF"):
            self.expect_kw("EXISTS")
            return True
        return False

    # --- DML -------------------------------------------------------------
    def parse_insert(self) -> ast.Insert:
        self.expect_kw("INSERT")
        self.expect_kw("INTO")
        table = self.expect_ident("table name")
        columns: Optional[tuple[str, ...]] = None
        if self.is_op("("):
            columns = self.parse_name_list()
        if self.is_kw("SELECT"):
            return ast.Insert(table, columns, query=self.parse_select())
        self.expect_kw("VALUES")
        rows = [self.parse_value_row()]
        while self.accept_op(","):
            rows.append(self.parse_value_row())
        return ast.Insert(table, columns, rows=tuple(rows))

    def parse_value_row(self) -> tuple[ast.Expr, ...]:
        self.expect_op("(")
        values = [self.parse_expr()]
        while self.accept_op(","):
            values.append(self.parse_expr())
        self.expect_op(")")
        return tuple(values)

    def parse_update(self) -> ast.Update:
        self.expect_kw("UPDATE")
        table = self.expect_ident("table name")
        self.expect_kw("SET")
        assignments = []
        while True:
            col = self.expect_ident("column name")
            self.expect_op("=")
            assignments.append((col, self.parse_expr()))
            if not self.accept_op(","):
                break
        where = self.parse_expr() if self.accept_kw("WHERE") else None
        return ast.Update(table, tuple(assignments), where)

    def parse_delete(self) -> ast.Delete:
        self.expect_kw("DELETE")
        self.expect_kw("FROM")
        table = self.expect_ident("table name")
        where = self.parse_expr() if self.accept_kw("WHERE") else None
        return ast.Delete(table, where)

    # --- SELECT ----------------------------------------------------------
    def parse_select(self) -> ast.Select:
        self.expect_kw("SELECT")
        distinct = False
        if self.accept_kw("DISTINCT"):
            distinct = True
        else:
            self.accept_kw("ALL")
        items = [self.parse_select_item()]
        while self.accept_op(","):
            items.append(self.parse_select_item())
        from_ = self.parse_from() if self.accept_kw("FROM") else None
        where = self.parse_expr() if self.accept_kw("WHERE") else None
        group_by: list[ast.Expr] = []
        having = None
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            group_by.append(self.parse_expr())
            while self.accept_op(","):
                group_by.append(self.parse_expr())
        if self.is_kw("HAVING"):
            tok = self.advance()
            if not group_by and from_ is None:
                raise self.error("HAVING requires a FROM clause", tok)
            having = self.parse_expr()
        order_by: list[ast.OrderItem] = []
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            order_by.append(self.parse_order_item())
            while self.accept_op(","):
                order_by.append(self.parse_order_item())
        limit = offset = None
        if self.accept_kw("LIMIT"):
            limit = self.parse_expr()
            if self.accept_kw("OFFSET"):
                offset = self.parse_expr()
            elif self.accept_op(","):
                # LIMIT <offset>, <count>
                offset, limit = limit, self.parse_expr()
        return ast.Select(
            items=tuple(items),
            from_=from_,
            where=where,
            group_by=tuple(group_by),
            having=having,
            order_by=tuple(order_by),
            limit=limit,
            offset=offset,
            distinct=distinct,
        )

    def parse_select_item(self) -> ast.SelectItem:
        if self.is_op("*"):
            self.advance()
            return ast.SelectItem(ast.Star(None), text="*")
        if self.tok.kind == IDENT and self.peek().kind == OP and self.peek().value == "." \
                and self.peek(2).kind == OP and self.peek(2).value == "*":
            table = self.advance().value
            self.advance()
            self.advance()
            return ast.SelectItem(ast.Star(table), text=f"{table}.*")
        start = self.tok.pos
        expr = self.parse_expr()
        end = self.tokens[self.pos - 1].end
        text = self.sql[start:end]
        alias = None
        if self.accept_kw("AS"):
            if self.tok.kind in (IDENT, STRING):
                alias = self.advance().value
            else:
                raise self.error(f"expected an alias but found {self.tok.describe()}")
        elif self.tok.kind == IDENT:
            alias = self.advance().value
        return ast.SelectItem(expr, alias, text)

    def parse_order_item(self) -> ast.OrderItem:
        expr = self.parse_expr()
        desc = False
        if self.accept_kw("DESC"):
            desc = True
        else:
            self.accept_kw("ASC")
        return ast.OrderItem(expr, desc)

    def parse_table_ref(self) -> ast.TableRef:
        tok = self.tok
        if tok.kind == OP and tok.value == "(":
            raise self.error("subqueries in FROM are not supported")
        name = self.expect_ident("table name")
        alias = None
        if self.accept_kw("AS"):
            alias = self.expect_ident("alias")
        elif self.tok.kind == IDENT:
            alias = self.advance().value
        return ast.TableRef(name, alias, tok.line, tok.column)

    def parse_from(self) -> ast.FromItem:
        left: ast.FromItem = self.parse_table_ref()
        while True:
            if self.accept_op(","):
                left = ast.Join(left, self.parse_table_ref(), "CROSS")
                continue
            if self.accept_kw("CROSS"):
                self.expect_kw("JOIN")
                left = ast.Join(left, self.parse_table_ref(), "CROSS")
                continue
            kind = None
            if self.accept_kw("LEFT"):
                self.accept_kw("OUTER")
                self.expect_kw("JOIN")
                kind = "LEFT"
            elif self.accept_kw("INNER"):
                self.expect_kw("JOIN")
                kind = "INNER"
            elif self.accept_kw("JOIN"):
                kind = "INNER"
            if kind is None:
                return left
            right = self.parse_table_ref()
            on = None
            if self.accept_kw("ON"):
                on = self.parse_expr()
            elif kind == "LEFT":
                raise self.error(f"LEFT JOIN requires an ON clause, found {self.tok.describe()}")
            left = ast.Join(left, right, kind if on is not None else "CROSS", on)

    # ------------------------------------------------------------------
    # Expressions
    # ------------------------------------------------------------------
    def parse_expr(self) -> ast.Expr:
        return self.parse_or()

    def parse_or(self) -> ast.Expr:
        left = self.parse_and()
        while self.accept_kw("OR"):
            left = ast.Binary("OR", left, self.parse_and())
        return left

    def parse_and(self) -> ast.Expr:
        left = self.parse_not()
        while self.accept_kw("AND"):
            left = ast.Binary("AND", left, self.parse_not())
        return left

    def parse_not(self) -> ast.Expr:
        if self.accept_kw("NOT"):
            return ast.Unary("NOT", self.parse_not())
        return self.parse_comparison()

    def parse_comparison(self) -> ast.Expr:
        left = self.parse_relational()
        while True:
            tok = self.tok
            if tok.kind == OP and tok.value in ("=", "==", "!=", "<>"):
                self.advance()
                op = "=" if tok.value in ("=", "==") else "!="
                left = ast.Binary(op, left, self.parse_relational())
            elif self.is_kw("IS"):
                self.advance()
                negated = self.accept_kw("NOT")
                if self.accept_kw("NULL"):
                    left = ast.IsNull(left, negated)
                else:
                    left = ast.Binary("ISNOT" if negated else "IS", left, self.parse_relational())
            elif self.is_kw("NOT") and self.peek().kind == KEYWORD and self.peek().value in ("IN", "LIKE", "BETWEEN"):
                self.advance()
                left = self.parse_postfix_predicate(left, negated=True)
            elif self.is_kw("IN", "LIKE", "BETWEEN"):
                left = self.parse_postfix_predicate(left, negated=False)
            else:
                return left

    def parse_postfix_predicate(self, left: ast.Expr, negated: bool) -> ast.Expr:
        if self.accept_kw("IN"):
            self.expect_op("(")
            if self.is_kw("SELECT"):
                query = self.parse_select()
                self.expect_op(")")
                return ast.InSubquery(left, query, negated)
            items: list[ast.Expr] = []
            if not self.is_op(")"):
                items.append(self.parse_expr())
                while self.accept_op(","):
                    items.append(self.parse_expr())
            self.expect_op(")")
            return ast.InList(left, tuple(items), negated)
        if self.accept_kw("LIKE"):
            return ast.Like(left, self.parse_relational(), negated)
        self.expect_kw("BETWEEN")
        low = self.parse_relational()
        self.expect_kw("AND")
        high = self.parse_relational()
        return ast.Between(left, low, high, negated)

    def parse_relational(self) -> ast.Expr:
        left = self.parse_additive()
        while self.tok.kind == OP and self.tok.value in ("<", "<=", ">", ">="):
            op = self.advance().value
            left = ast.Binary(op, left, self.parse_additive())
        return left

    def parse_additive(self) -> ast.Expr:
        left = self.parse_multiplicative()
        while self.tok.kind == OP and self.tok.value in ("+", "-"):
            op = self.advance().value
            left = ast.Binary(op, left, self.parse_multiplicative())
        return left

    def parse_multiplicative(self) -> ast.Expr:
        left = self.parse_concat()
        while self.tok.kind == OP and self.tok.value in ("*", "/", "%"):
            op = self.advance().value
            left = ast.Binary(op, left, self.parse_concat())
        return left

    def parse_concat(self) -> ast.Expr:
        left = self.parse_unary()
        while self.accept_op("||"):
            left = ast.Binary("||", left, self.parse_unary())
        return left

    def parse_unary(self) -> ast.Expr:
        tok = self.tok
        if tok.kind == OP and tok.value in ("-", "+"):
            self.advance()
            nxt = self.tok
            if tok.value == "-" and nxt.kind == INTEGER:
                self.advance()
                value = -int(nxt.value)
                if value < INT64_MIN:
                    raise self.error("integer literal out of range", nxt)
                return ast.Literal(value)
            if tok.value == "-" and nxt.kind == FLOAT:
                self.advance()
                return ast.Literal(-float(nxt.value))
            operand = self.parse_unary()
            return ast.Unary(tok.value, operand)
        return self.parse_primary()

    def parse_primary(self) -> ast.Expr:
        tok = self.tok
        kind = tok.kind
        if kind == INTEGER:
            self.advance()
            value = int(tok.value)
            if value > INT64_MAX:
                raise self.error("integer literal out of range", tok)
            return ast.Literal(value)
        if kind == FLOAT:
            self.advance()
            return ast.Literal(float(tok.value))
        if kind == STRING:
            self.advance()
            return ast.Literal(tok.value)
        if kind == PARAM:
            self.advance()
            self.param_count += 1
            return ast.Param(self.param_count - 1)
        if kind == KEYWORD:
            word = tok.value
            if word == "NULL":
                self.advance()
                return ast.Literal(None)
            if word == "TRUE":
                self.advance()
                return ast.Literal(1)
            if word == "FALSE":
                self.advance()
                return ast.Literal(0)
            if word == "EXISTS":
                self.advance()
                self.expect_op("(")
                query = self.parse_select()
                self.expect_op(")")
                return ast.Exists(query)
            if word == "CASE":
                return self.parse_case()
            if word == "CAST":
                self.advance()
                self.expect_op("(")
                expr = self.parse_expr()
                self.expect_kw("AS")
                type_name = self.expect_ident("type name")
                self.expect_op(")")
                return ast.Cast(expr, type_name)
            raise self.error(f"expected an expression but found keyword {word}")
        if kind == OP and tok.value == "(":
            self.advance()
            if self.is_kw("SELECT"):
                query = self.parse_select()
                self.expect_op(")")
                return ast.ScalarSubquery(query)
            expr = self.parse_expr()
            self.expect_op(")")
            return expr
        if kind == IDENT:
            self.advance()
            if self.is_op("("):
                return self.parse_function(tok)
            if self.is_op(".") and self.peek().kind == IDENT:
                self.advance()
                col = self.advance()
                return ast.ColumnRef(tok.value, col.value, col.line, col.column)
            return ast.ColumnRef(None, tok.value, tok.line, tok.column)
        if kind == EOF:
            raise self.error("unexpected end of input, expected an expression")
        raise self.error(f"expected an expression but found {tok.describe()}")

    def parse_function(self, name_tok: Token) -> ast.Expr:
        name = name_tok.value.upper()
        self.expect_op("(")
        if self.is_op("*"):
            self.advance()
            self.expect_op(")")
            if name != "COUNT":
                raise self.error(f"{name}(*) is not allowed, only COUNT(*)", name_tok)
            return ast.FuncCall(name, (), star=True, line=name_tok.line, column=name_tok.column)
        distinct = self.accept_kw("DISTINCT")
        args: list[ast.Expr] = []
        if not self.is_op(")"):
            args.append(self.parse_expr())
            while self.accept_op(","):
                args.append(self.parse_expr())
        self.expect_op(")")
        return ast.FuncCall(name, tuple(args), distinct=distinct, line=name_tok.line, column=name_tok.column)

    def parse_case(self) -> ast.Case:
        self.expect_kw("CASE")
        operand = None
        if not self.is_kw("WHEN"):
            operand = self.parse_expr()
        whens = []
        while self.accept_kw("WHEN"):
            cond = self.parse_expr()
            self.expect_kw("THEN")
            whens.append((cond, self.parse_expr()))
        if not whens:
            raise self.error("CASE needs at least one WHEN")
        default = self.parse_expr() if self.accept_kw("ELSE") else None
        self.expect_kw("END")
        return ast.Case(operand, tuple(whens), default)


def parse(sql: str) -> list[ast.Statement]:
    """Parse a script of ``;``-separated statements."""
    return Parser(sql).parse_script()


def parse_one(sql: str) -> ast.Statement:
    """Parse exactly one statement."""
    statements = parse(sql)
    if len(statements) != 1:
        raise SQLSyntaxError(f"expected exactly one statement, got {len(statements)}", 1, 1)
    return statements[0]


def parse_expression(sql: str) -> ast.Expr:
    """Parse a standalone expression (used by tests and DEFAULT handling)."""
    parser = Parser(sql)
    expr = parser.parse_expr()
    if parser.tok.kind != EOF:
        raise parser.error(f"unexpected {parser.tok.describe()} after expression")
    return expr
