"""Random SQL generator and comparison harness for differential testing.

The generator only produces SQL inside the subset where MiniDB promises
SQLite-compatible results (see ``docs/SQLITE_DIFFERENCES.md``):

* columns are INTEGER, REAL or TEXT (no BOOLEAN);
* comparisons, BETWEEN, IN, CASE branches and COALESCE only combine values
  of the *same* declared type;
* integers stay small, so no expression can overflow 64 bits;
* aggregate queries only select GROUP BY columns and aggregates;
* LIMIT/OFFSET only appear when ORDER BY covers every output column;
* ``%`` is only applied to integers, ``LIKE`` only to TEXT with constant
  patterns, and only ASCII text is generated.

Queries are generated as small structured objects (not just strings) so
that a failing case can be *shrunk* automatically.
"""

from __future__ import annotations

import math
import random
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Optional

from minidb import Database

INTEGER, REAL, TEXT = "INTEGER", "REAL", "TEXT"
TYPES = (INTEGER, REAL, TEXT)
TEXT_POOL = ["", "a", "b", "A", "B", "ab", "Ab", "aB", "abc", "ba", "b_c", "a%b", "zz", "Zebra", "apple",
             "Apple", "x y", "mid"]
LIKE_PATTERNS = ["a%", "%b", "_", "%a_%", "A%", "%", "ab", "_b%", "%c", "Z%", "%e%", "__"]


# ---------------------------------------------------------------------------
# Schema and data
# ---------------------------------------------------------------------------

@dataclass
class Table:
    name: str
    columns: list[tuple[str, str]]  # (name, type); columns[0] is the INTEGER PRIMARY KEY "id"
    rows: list[tuple] = field(default_factory=list)
    indexes: list[tuple[str, list[str]]] = field(default_factory=list)

    def ddl(self) -> list[str]:
        cols = ", ".join(f"{n} {t}" + (" PRIMARY KEY" if n == "id" else "") for n, t in self.columns)
        out = [f"CREATE TABLE {self.name} ({cols})"]
        for idx_name, cols_ in self.indexes:
            out.append(f"CREATE INDEX {idx_name} ON {self.name} ({', '.join(cols_)})")
        return out

    def insert_sql(self) -> str:
        return f"INSERT INTO {self.name} VALUES ({', '.join('?' for _ in self.columns)})"


def random_value(rng: random.Random, typ: str, null_rate: float = 0.15) -> Any:
    if rng.random() < null_rate:
        return None
    if typ == INTEGER:
        return rng.randint(-20, 20)
    if typ == REAL:
        return rng.choice([round(rng.uniform(-20, 20), 2), float(rng.randint(-5, 5)), 0.5, -0.25])
    return rng.choice(TEXT_POOL)


def random_schema(rng: random.Random, ntables: Optional[int] = None) -> list[Table]:
    tables = []
    for t in range(ntables or rng.randint(2, 3)):
        cols = [("id", INTEGER)]
        for c in range(rng.randint(2, 4)):
            cols.append((f"c{c}", rng.choice(TYPES)))
        # Make sure every table has at least one INTEGER and one TEXT column.
        if not any(typ == INTEGER for _, typ in cols[1:]):
            cols.append((f"c{len(cols) - 1}", INTEGER))
        if not any(typ == TEXT for _, typ in cols[1:]):
            cols.append((f"c{len(cols) - 1}", TEXT))
        table = Table(f"t{t}", cols)
        nrows = rng.randint(0, 40) if rng.random() < 0.1 else rng.randint(15, 45)
        null_rate = rng.choice([0.0, 0.1, 0.15, 0.3, 0.5])
        for rid in range(1, nrows + 1):
            table.rows.append((rid,) + tuple(random_value(rng, typ, null_rate) for _, typ in cols[1:]))
        for i in range(rng.randint(0, 2)):
            col = rng.choice(cols[1:])[0]
            table.indexes.append((f"{table.name}_idx{i}", [col]))
        tables.append(table)
    return tables


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

@dataclass
class Scope:
    """Columns visible to an expression: (qualified name, type)."""

    columns: list[tuple[str, str]]

    def of_type(self, typ: str) -> list[str]:
        return [n for n, t in self.columns if t == typ]


class ExprGen:
    def __init__(self, rng: random.Random, tables: list[Table]) -> None:
        self.rng = rng
        self.tables = tables

    def literal(self, typ: str) -> str:
        rng = self.rng
        if rng.random() < 0.05:
            return "NULL"
        if typ == INTEGER:
            return str(rng.randint(-25, 25))
        if typ == REAL:
            return repr(rng.choice([round(rng.uniform(-20, 20), 2), 0.5, 2.0, -1.5]))
        return "'" + rng.choice(TEXT_POOL).replace("'", "''") + "'"

    def expr(self, typ: str, scope: Scope, depth: int = 2) -> str:
        rng = self.rng
        cols = scope.of_type(typ)
        r = rng.random()
        if depth <= 0 or r < 0.45:
            if cols and rng.random() < 0.8:
                return rng.choice(cols)
            return self.literal(typ)
        if rng.random() < 0.06:
            sub = self.scalar_subquery(typ)
            if sub is not None:
                return sub
        if typ == INTEGER:
            choice = rng.randint(0, 7)
            if choice <= 2:
                op = rng.choice(["+", "-", "*", "/", "%"])
                return f"({self.expr(INTEGER, scope, depth - 1)} {op} {self.expr(INTEGER, scope, depth - 1)})"
            if choice == 3:
                return f"-({self.expr(INTEGER, scope, depth - 1)})"
            if choice == 4:
                return f"ABS({self.expr(INTEGER, scope, depth - 1)})"
            if choice == 5:
                return f"LENGTH({self.expr(TEXT, scope, depth - 1)})"
            if choice == 6:
                return f"COALESCE({self.expr(INTEGER, scope, depth - 1)}, {self.expr(INTEGER, scope, depth - 1)})"
            return (f"CASE WHEN {self.pred(scope, depth - 1)} THEN {self.expr(INTEGER, scope, depth - 1)} "
                    f"ELSE {self.expr(INTEGER, scope, depth - 1)} END")
        if typ == REAL:
            choice = rng.randint(0, 4)
            if choice <= 2:
                op = rng.choice(["+", "-", "*", "/"])
                return f"({self.expr(REAL, scope, depth - 1)} {op} {self.expr(REAL, scope, depth - 1)})"
            if choice == 3:
                return f"ABS({self.expr(REAL, scope, depth - 1)})"
            return f"COALESCE({self.expr(REAL, scope, depth - 1)}, {self.expr(REAL, scope, depth - 1)})"
        choice = rng.randint(0, 3)
        if choice == 0:
            return f"({self.expr(TEXT, scope, depth - 1)} || {self.expr(TEXT, scope, depth - 1)})"
        if choice == 1:
            return f"{rng.choice(['UPPER', 'LOWER'])}({self.expr(TEXT, scope, depth - 1)})"
        if choice == 2:
            return f"COALESCE({self.expr(TEXT, scope, depth - 1)}, {self.expr(TEXT, scope, depth - 1)})"
        return (f"CASE WHEN {self.pred(scope, depth - 1)} THEN {self.expr(TEXT, scope, depth - 1)} "
                f"ELSE {self.expr(TEXT, scope, depth - 1)} END")

    def scalar_subquery(self, typ: str) -> Optional[str]:
        """An uncorrelated subquery returning one value of type ``typ``."""
        rng = self.rng
        table = rng.choice(self.tables)
        sub_scope = Scope([(f"s.{c}", t) for c, t in table.columns])
        where = f" WHERE {self.pred(sub_scope, 0, allow_subquery=False)}" if rng.random() < 0.5 else ""
        if typ == INTEGER and rng.random() < 0.4:
            return f"(SELECT COUNT(*) FROM {table.name} s{where})"
        cols = [c for c, t in table.columns if t == typ]
        if not cols:
            return None
        agg = rng.choice(["MIN", "MAX"])
        return f"(SELECT {agg}(s.{rng.choice(cols)}) FROM {table.name} s{where})"

    def any_type(self, scope: Scope) -> str:
        present = [t for t in TYPES if scope.of_type(t)]
        return self.rng.choice(present or list(TYPES))

    def pred(self, scope: Scope, depth: int = 2, allow_subquery: bool = True) -> str:
        rng = self.rng
        r = rng.random()
        if depth > 0 and r < 0.25:
            op = rng.choice(["AND", "OR"])
            return f"({self.pred(scope, depth - 1, allow_subquery)} {op} {self.pred(scope, depth - 1, allow_subquery)})"
        if depth > 0 and r < 0.30:
            return f"NOT ({self.pred(scope, depth - 1, allow_subquery)})"
        if allow_subquery and r < 0.34:
            table = rng.choice(self.tables)
            sub_scope = Scope([(f"s.{c}", t) for c, t in table.columns])
            neg = "NOT " if rng.random() < 0.4 else ""
            return f"{neg}EXISTS (SELECT 1 FROM {table.name} s WHERE {self.pred(sub_scope, 0, allow_subquery=False)})"
        typ = self.any_type(scope)
        kind = rng.random()
        e = self.expr(typ, scope, 1)
        if kind < 0.45:
            op = rng.choice(["=", "!=", "<", "<=", ">", ">=", "<>"])
            return f"{e} {op} {self.expr(typ, scope, 1)}"
        if kind < 0.55:
            return f"{e} IS {'NOT ' if rng.random() < 0.5 else ''}NULL"
        if kind < 0.65:
            neg = "NOT " if rng.random() < 0.3 else ""
            return f"{e} {neg}BETWEEN {self.expr(typ, scope, 0)} AND {self.expr(typ, scope, 0)}"
        if kind < 0.77:
            items = ", ".join(self.literal(typ) for _ in range(rng.randint(1, 4)))
            neg = "NOT " if rng.random() < 0.3 else ""
            return f"{e} {neg}IN ({items})"
        if kind < 0.87 and allow_subquery:
            sub_table = rng.choice(self.tables)
            sub_cols = [c for c, t in sub_table.columns if t == typ]
            if sub_cols:
                sub_scope = Scope([(f"s.{c}", t) for c, t in sub_table.columns])
                where = f" WHERE {self.pred(sub_scope, 0, allow_subquery=False)}" if rng.random() < 0.6 else ""
                neg = "NOT " if rng.random() < 0.3 else ""
                return f"{e} {neg}IN (SELECT s.{rng.choice(sub_cols)} FROM {sub_table.name} s{where})"
        text_cols = scope.of_type(TEXT)
        if text_cols:
            neg = "NOT " if rng.random() < 0.25 else ""
            return f"{rng.choice(text_cols)} {neg}LIKE '{rng.choice(LIKE_PATTERNS)}'"
        return f"{e} IS NOT NULL"


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

@dataclass
class Query:
    """A structured SELECT that can be rendered and shrunk."""

    items: list[str]
    from_: str
    where: list[str] = field(default_factory=list)
    group_by: list[str] = field(default_factory=list)
    having: Optional[str] = None
    order_by: list[tuple[int, bool]] = field(default_factory=list)  # (1-based output position, desc)
    limit: Optional[int] = None
    offset: Optional[int] = None
    distinct: bool = False

    def sql(self) -> str:
        parts = ["SELECT " + ("DISTINCT " if self.distinct else "") + ", ".join(self.items), "FROM " + self.from_]
        if self.where:
            parts.append("WHERE " + " AND ".join(f"({w})" for w in self.where))
        if self.group_by:
            parts.append("GROUP BY " + ", ".join(self.group_by))
        if self.having:
            parts.append("HAVING " + self.having)
        if self.order_by:
            parts.append("ORDER BY " + ", ".join(f"{p}{' DESC' if d else ''}" for p, d in self.order_by))
        if self.limit is not None:
            parts.append(f"LIMIT {self.limit}")
            if self.offset is not None:
                parts.append(f"OFFSET {self.offset}")
        return " ".join(parts)

    @property
    def fully_ordered(self) -> bool:
        return {p for p, _ in self.order_by} >= set(range(1, len(self.items) + 1))


class QueryGen:
    def __init__(self, rng: random.Random, tables: list[Table]) -> None:
        self.rng = rng
        self.tables = tables
        self.exprs = ExprGen(rng, tables)

    def _from(self) -> tuple[str, Scope]:
        rng = self.rng
        n = 1 if rng.random() < 0.45 else (2 if rng.random() < 0.8 else 3)
        n = min(n, len(self.tables))
        chosen = rng.sample(self.tables, n)
        aliases = ["a", "b", "c"]
        scope_cols: list[tuple[str, str]] = []
        text = ""
        for i, table in enumerate(chosen):
            alias = aliases[i]
            cols = [(f"{alias}.{c}", t) for c, t in table.columns]
            if i == 0:
                text = f"{table.name} {alias}"
            else:
                kind = rng.choice(["JOIN", "LEFT JOIN", "INNER JOIN", "JOIN", "LEFT JOIN"])
                left_ints = [n_ for n_, t in scope_cols if t == INTEGER]
                right_ints = [n_ for n_, t in cols if t == INTEGER]
                on = f"{rng.choice(left_ints)} = {rng.choice(right_ints)}"
                if rng.random() < 0.3:
                    on += f" AND {self.exprs.pred(Scope(scope_cols + cols), 0, allow_subquery=False)}"
                if rng.random() < 0.08:
                    kind, on = "CROSS JOIN", ""
                text += f" {kind} {table.name} {alias}" + (f" ON {on}" if on else "")
            scope_cols.extend(cols)
        return text, Scope(scope_cols)

    def query(self) -> Query:
        rng = self.rng
        from_, scope = self._from()
        where = [self.exprs.pred(scope, 2) for _ in range(rng.choice([0, 1, 1, 2]))]
        if rng.random() < 0.35:
            return self._aggregate_query(from_, scope, where)
        items = []
        for _ in range(rng.randint(1, 4)):
            items.append(self.exprs.expr(self.exprs.any_type(scope), scope, rng.choice([0, 0, 1, 2])))
        q = Query(items, from_, where, distinct=rng.random() < 0.15)
        self._order_and_limit(q)
        return q

    def _aggregate_query(self, from_: str, scope: Scope, where: list[str]) -> Query:
        rng = self.rng
        group_cols = rng.sample([c for c, _ in scope.columns], k=min(len(scope.columns), rng.choice([0, 1, 1, 2])))
        if rng.random() < 0.2:
            # Grouping expressions must mention a column: SQLite treats a
            # constant integer expression in GROUP BY as a column ordinal.
            for _ in range(10):
                expr = self.exprs.expr(rng.choice([INTEGER, TEXT]), scope, 1)
                if "." in expr and "SELECT" not in expr:
                    group_cols.append(expr)
                    break
        items = list(group_cols)
        num_cols = scope.of_type(INTEGER) + scope.of_type(REAL)
        aggs = []
        for _ in range(rng.randint(1, 3)):
            kind = rng.randint(0, 7)
            if kind == 0 or not num_cols:
                aggs.append("COUNT(*)")
            elif kind == 1:
                aggs.append(f"COUNT({rng.choice([c for c, _ in scope.columns])})")
            elif kind == 2:
                aggs.append(f"SUM({rng.choice(num_cols)})")
            elif kind == 3:
                aggs.append(f"AVG({rng.choice(num_cols)})")
            elif kind == 4:
                aggs.append(f"MIN({rng.choice([c for c, _ in scope.columns])})")
            elif kind == 5:
                aggs.append(f"MAX({rng.choice([c for c, _ in scope.columns])})")
            elif kind == 6:
                aggs.append(f"COUNT(DISTINCT {rng.choice([c for c, _ in scope.columns])})")
            else:
                ints = scope.of_type(INTEGER)
                aggs.append(f"SUM({self.exprs.expr(INTEGER, scope, 1)})" if ints else "COUNT(*)")
        items += aggs
        having = None
        if group_cols and rng.random() < 0.4:
            having = rng.choice(["COUNT(*) > 1", "COUNT(*) >= 2", f"{aggs[0]} IS NOT NULL", "COUNT(*) < 3"])
        q = Query(items, from_, where, group_by=group_cols, having=having)
        self._order_and_limit(q)
        return q

    def _order_and_limit(self, q: Query) -> None:
        rng = self.rng
        n = len(q.items)
        r = rng.random()
        if r < 0.35:
            return
        positions = list(range(1, n + 1))
        rng.shuffle(positions)
        if r < 0.75:
            q.order_by = [(p, rng.random() < 0.4) for p in positions]  # full order
            if rng.random() < 0.5:
                q.limit = rng.randint(0, 10)
                if rng.random() < 0.5:
                    q.offset = rng.randint(0, 5)
        else:
            q.order_by = [(p, rng.random() < 0.4) for p in positions[: rng.randint(1, n)]]


# ---------------------------------------------------------------------------
# Running and comparing
# ---------------------------------------------------------------------------

def values_equal(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, str) or isinstance(b, str):
        return a == b
    if type(a) is not type(b):
        return False
    if isinstance(a, float):
        return math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-9)
    return a == b


def rows_equal(r1: tuple, r2: tuple) -> bool:
    return len(r1) == len(r2) and all(values_equal(a, b) for a, b in zip(r1, r2))


def _canon(v: Any) -> tuple:
    if v is None:
        return (0, 0)
    if isinstance(v, str):
        return (2, v)
    if isinstance(v, float):
        return (1, round(v, 6))
    return (1, v)


def canonical(rows: list[tuple]) -> list[tuple]:
    return sorted(rows, key=lambda r: tuple(_canon(v) for v in r))


def compare_results(query: Query, mine: list[tuple], theirs: list[tuple]) -> Optional[str]:
    """``None`` if the results agree, otherwise a description of the difference."""
    if len(mine) != len(theirs):
        return f"row count differs: minidb={len(mine)} sqlite={len(theirs)}"
    if query.order_by and query.fully_ordered:
        for i, (a, b) in enumerate(zip(mine, theirs)):
            if not rows_equal(a, b):
                return f"row {i} differs: minidb={a!r} sqlite={b!r}"
        return None
    for a, b in zip(canonical(mine), canonical(theirs)):
        if not rows_equal(a, b):
            return f"multiset differs: minidb has {a!r} where sqlite has {b!r}"
    if query.order_by:
        keys = [p - 1 for p, _ in query.order_by]
        for i, (a, b) in enumerate(zip(mine, theirs)):
            if not rows_equal(tuple(a[k] for k in keys), tuple(b[k] for k in keys)):
                return f"order differs at row {i}: minidb={a!r} sqlite={b!r}"
    return None


class Engines:
    """The same schema and data loaded into MiniDB and SQLite."""

    def __init__(self, tables: list[Table], path: str, temp_dir: Optional[str] = None) -> None:
        self.tables = tables
        self.mini = Database(path, temp_dir=temp_dir, sort_memory_rows=200)
        self.lite = sqlite3.connect(":memory:")
        try:
            self.mini.execute("BEGIN")
            for t in tables:
                for stmt in t.ddl():
                    self.mini.execute(stmt)
                    self.lite.execute(stmt)
                if t.rows:
                    self.mini.executemany(t.insert_sql(), t.rows)
                    self.lite.executemany(t.insert_sql(), t.rows)
            self.mini.execute("COMMIT")
            self.lite.commit()
        except BaseException:
            self.close()
            raise

    def run(self, sql: str) -> tuple[Any, Any]:
        """Run on both; each side is a row list or an exception."""
        try:
            mine: Any = self.mini.execute(sql).rows
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            mine = exc
        try:
            theirs: Any = self.lite.execute(sql).fetchall()
        except Exception as exc:  # noqa: BLE001
            theirs = exc
        return mine, theirs

    def close(self) -> None:
        self.mini.close()
        self.lite.close()


def check(engines: Engines, query: Query) -> Optional[str]:
    mine, theirs = engines.run(query.sql())
    if isinstance(mine, Exception) or isinstance(theirs, Exception):
        if isinstance(mine, Exception) and isinstance(theirs, Exception):
            return None  # both reject it: fine
        return f"error mismatch: minidb={mine!r} sqlite={theirs!r}"
    return compare_results(query, mine, theirs)


# ---------------------------------------------------------------------------
# Shrinking
# ---------------------------------------------------------------------------

def shrink(tables: list[Table], query: Query, fails: Callable[[list[Table], Query], bool]) -> tuple[list[Table], Query]:
    """Greedy delta-debugging: drop query parts and data rows while it still fails."""
    changed = True
    while changed:
        changed = False
        candidates: list[Query] = []
        for i in range(len(query.where)):
            candidates.append(replace(query, where=query.where[:i] + query.where[i + 1 :]))
        if query.having:
            candidates.append(replace(query, having=None))
        if query.limit is not None:
            candidates.append(replace(query, limit=None, offset=None))
        if query.offset is not None:
            candidates.append(replace(query, offset=None))
        if query.distinct:
            candidates.append(replace(query, distinct=False))
        if query.order_by and query.limit is None:
            candidates.append(replace(query, order_by=[]))
        for cand in candidates:
            if fails(tables, cand):
                query = cand
                changed = True
                break
        if changed:
            continue
        for ti, table in enumerate(tables):
            chunk = max(1, len(table.rows) // 2)
            while chunk >= 1 and not changed:
                for start in range(0, len(table.rows), chunk):
                    rows = table.rows[:start] + table.rows[start + chunk :]
                    cand_tables = list(tables)
                    cand_tables[ti] = replace(table, rows=rows)
                    if fails(cand_tables, query):
                        tables = cand_tables
                        changed = True
                        break
                chunk //= 2
            if changed:
                break
    return tables, query


def repro_script(tables: list[Table], query: Query) -> str:
    lines = []
    for t in tables:
        lines.extend(s + ";" for s in t.ddl())
        for row in t.rows:
            vals = ", ".join("NULL" if v is None else (repr(v) if not isinstance(v, str) else "'" + v.replace("'", "''") + "'")
                             for v in row)
            lines.append(f"INSERT INTO {t.name} VALUES ({vals});")
    lines.append(query.sql() + ";")
    return "\n".join(lines)
