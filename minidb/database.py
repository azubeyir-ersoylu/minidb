"""Public entry point: the :class:`Database` connection object.

Example::

    import minidb

    with minidb.connect("app.db") as db:
        db.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
        db.execute("INSERT INTO users (name) VALUES (?), (?)", ["ada", "linus"])
        for row in db.execute("SELECT id, name FROM users ORDER BY name"):
            print(row)

Transactions: every statement outside ``BEGIN ... COMMIT`` runs in its own
(autocommit) transaction.  Inside an explicit transaction a failing
statement is rolled back on its own and the transaction stays open.

Durability: commits go to a write-ahead log (``<db>.wal``) and are
fsync-ed before ``COMMIT`` returns; a lock file (``<db>.lock``) keeps a
second process from opening the same database.
"""

from __future__ import annotations

import os
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterable, Iterator, Optional, Sequence

from minidb.catalog.catalog import Catalog
from minidb.catalog.schema import Column, ColumnStats, TableStats, normalize_type
from minidb.constants import DEFAULT_CACHE_PAGES, SORT_MEMORY_ROWS, WAL_AUTOCHECKPOINT_FRAMES
from minidb.errors import ExecutionError, SemanticError, TransactionError
from minidb.execution import values as V
from minidb.execution.dml import TableAccess, coerce_value
from minidb.execution.expressions import CompileContext, ExprCompiler, Scope
from minidb.planner.planner import Planner, PlannerOptions, constant_value
from minidb.sql import ast
from minidb.sql.parser import Parser
from minidb.storage.pager import Pager
from minidb.txn.lock import FileLock
from minidb.txn.wal import WriteAheadLog

_PARSE_CACHE_SIZE = 256


@dataclass
class Result:
    """Outcome of one statement.

    Attributes:
        columns: output column names (empty for statements without rows).
        rows: the result rows as tuples.
        rowcount: rows inserted/updated/deleted, ``-1`` for other statements.
        statement: the kind of statement (``"SELECT"``, ``"INSERT"``, ...).
    """

    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    rowcount: int = -1
    statement: str = ""

    def __iter__(self) -> Iterator[tuple]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    def fetchall(self) -> list[tuple]:
        return list(self.rows)

    def fetchone(self) -> Optional[tuple]:
        return self.rows[0] if self.rows else None

    def scalar(self) -> Any:
        """First column of the first row (or ``None``)."""
        return self.rows[0][0] if self.rows and self.rows[0] else None


class Database:
    """A connection to a MiniDB database file.

    Use it as a context manager so the file (and its lock) are always
    released::

        with Database("app.db") as db:
            ...
    """

    def __init__(
        self,
        path: str | os.PathLike[str],
        cache_pages: int = DEFAULT_CACHE_PAGES,
        sort_memory_rows: int = SORT_MEMORY_ROWS,
        temp_dir: Optional[str] = None,
        wal_autocheckpoint: int = WAL_AUTOCHECKPOINT_FRAMES,
    ) -> None:
        self.path = os.path.abspath(os.fspath(path))
        self.options = PlannerOptions(sort_memory_rows=sort_memory_rows, temp_dir=temp_dir)
        self._explicit_txn = False
        self._parse_cache: OrderedDict[str, tuple[list[ast.Statement], int]] = OrderedDict()
        self._lock = FileLock(self.path)
        self._lock.acquire()
        self._wal: Optional[WriteAheadLog] = None
        self.pager: Optional[Pager] = None  # type: ignore[assignment]
        try:
            self._wal = WriteAheadLog(self.path, autocheckpoint=wal_autocheckpoint)
            self.recovered_transactions = self._wal.recover()
            self.pager = Pager(self.path, cache_pages=cache_pages)
            self._wal.attach(self.pager)
            if self.pager.is_new:
                self.pager.begin()
                Catalog.initialize(self.pager)
                self.pager.commit()
            self.catalog = Catalog(self.pager)
        except BaseException:
            self._release_handles()
            raise

    def _release_handles(self) -> None:
        if self.pager is not None:
            self.pager.close()
        if self._wal is not None:
            self._wal.close()
        self._lock.release()

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------
    def close(self) -> None:
        """Close the database.

        An open transaction is rolled back, the WAL is checkpointed into the
        main file and the lock is released.
        """
        if self.pager is None or self.pager.closed:
            return
        try:
            if self.pager.in_transaction:
                self.pager.rollback()
            self._explicit_txn = False
            if self._wal is not None:
                self._wal.checkpoint()
        finally:
            self._release_handles()

    def checkpoint(self) -> int:
        """Copy committed WAL pages into the main file; returns the page count."""
        self._check_open()
        if self.pager.in_transaction:
            raise TransactionError("cannot checkpoint inside a transaction")
        return self._wal.checkpoint() if self._wal is not None else 0

    def _simulate_crash(self) -> None:
        """Testing aid: drop every handle as if the process had died.

        Nothing is rolled back or checkpointed; dirty pages are simply lost.
        """
        self._release_handles()

    @property
    def wal(self) -> Optional[WriteAheadLog]:
        return self._wal

    @property
    def closed(self) -> bool:
        return self.pager is None or self.pager.closed

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def in_transaction(self) -> bool:
        return self._explicit_txn

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def _parse(self, sql: str) -> tuple[list[ast.Statement], int]:
        cached = self._parse_cache.get(sql)
        if cached is not None:
            self._parse_cache.move_to_end(sql)
            return cached
        parser = Parser(sql)
        statements = parser.parse_script()
        entry = (statements, parser.param_count)
        self._parse_cache[sql] = entry
        if len(self._parse_cache) > _PARSE_CACHE_SIZE:
            self._parse_cache.popitem(last=False)
        return entry

    def _check_open(self) -> None:
        if self.pager is None or self.pager.closed:
            raise ExecutionError("database is closed")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> Result:
        """Run every statement in ``sql``; return the result of the last one."""
        results = self.execute_script(sql, params)
        return results[-1] if results else Result()

    def execute_script(self, sql: str, params: Sequence[Any] = ()) -> list[Result]:
        """Run every statement in ``sql`` and return all results."""
        self._check_open()
        statements, nparams = self._parse(sql)
        params = list(params)
        if nparams != len(params):
            raise ExecutionError(f"statement uses {nparams} parameter(s) but {len(params)} were supplied")
        return [self._run(stmt, params) for stmt in statements]

    def executemany(self, sql: str, seq_of_params: Iterable[Sequence[Any]]) -> int:
        """Run ``sql`` once per parameter tuple; returns the total row count."""
        self._check_open()
        statements, nparams = self._parse(sql)
        total = 0
        for params in seq_of_params:
            params = list(params)
            if nparams != len(params):
                raise ExecutionError(f"statement uses {nparams} parameter(s) but {len(params)} were supplied")
            for stmt in statements:
                result = self._run(stmt, params)
                if result.rowcount > 0:
                    total += result.rowcount
        return total

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[tuple]:
        """Shortcut returning the rows of the last statement."""
        return self.execute(sql, params).rows

    def check_integrity(self) -> list[str]:
        """Verify the whole file; returns a list of problems (empty = healthy).

        Checks every B+Tree's invariants, that each index holds exactly one
        entry per table row, and that every page is accounted for exactly
        once (B+Tree / overflow pages, the free list, the header).
        """
        from minidb.storage import keys as K
        from minidb.storage.btree import BTree
        from minidb.storage.page import FreePage

        self._check_open()
        problems: list[str] = []
        owner: dict[int, str] = {0: "header"}

        def claim(pages: list[int], what: str) -> None:
            for p in pages:
                if p in owner:
                    problems.append(f"page {p} used by both {owner[p]} and {what}")
                owner[p] = what

        for table in self.catalog.tables.values():
            tree = BTree(self.pager, table.root)
            try:
                tree.check_invariants()
                claim(tree.page_numbers(), f"table {table.name}")
            except Exception as exc:  # report and continue
                problems.append(f"table {table.name}: {exc}")
                continue
            if table.system:
                continue
            access = TableAccess(self.pager, table)
            for idx, itree, positions in access.indexes:
                try:
                    itree.check_invariants()
                    claim(itree.page_numbers(), f"index {idx.name}")
                except Exception as exc:
                    problems.append(f"index {idx.name}: {exc}")
                    continue
                expected = sorted(
                    K.encode_key([row[p] for p in positions]) + K.encode_rowid(rowid) for rowid, row in access.scan()
                )
                actual = [k for k, _ in itree.scan()]
                if expected != actual:
                    problems.append(f"index {idx.name} does not match table {table.name}")
        pgno = self.pager.freelist_head
        free_pages: list[int] = []
        while pgno and len(free_pages) <= self.pager.page_count:
            free_pages.append(pgno)
            page = self.pager.get(pgno)
            if not isinstance(page, FreePage):
                problems.append(f"free list page {pgno} is not a free page")
                break
            pgno = page.next_free
        if len(free_pages) != self.pager.freelist_count:
            problems.append(f"free list has {len(free_pages)} pages, header says {self.pager.freelist_count}")
        claim(free_pages, "free list")
        missing = [p for p in range(self.pager.page_count) if p not in owner]
        if missing:
            problems.append(f"{len(missing)} page(s) are not referenced by anything: {missing[:10]}")
        return problems

    def begin(self) -> None:
        self.execute("BEGIN")

    def commit(self) -> None:
        self.execute("COMMIT")

    def rollback(self) -> None:
        self.execute("ROLLBACK")

    # ------------------------------------------------------------------
    # Statement execution
    # ------------------------------------------------------------------
    def _run(self, stmt: ast.Statement, params: Sequence[Any]) -> Result:
        if isinstance(stmt, ast.Begin):
            if self._explicit_txn:
                raise TransactionError("cannot start a transaction within a transaction")
            self.pager.begin()
            self._explicit_txn = True
            return Result(statement="BEGIN")
        if isinstance(stmt, ast.Commit):
            if not self._explicit_txn:
                raise TransactionError("cannot commit - no transaction is active")
            try:
                self.pager.commit()
            except BaseException:
                self.pager.rollback()
                self.catalog.load()
                raise
            finally:
                self._explicit_txn = False
            return Result(statement="COMMIT")
        if isinstance(stmt, ast.Rollback):
            if not self._explicit_txn:
                raise TransactionError("cannot rollback - no transaction is active")
            self.pager.rollback()
            self._explicit_txn = False
            self.catalog.load()
            return Result(statement="ROLLBACK")

        read_only = isinstance(stmt, (ast.Select, ast.Explain))
        if self._explicit_txn:
            if read_only:
                return self._dispatch(stmt, params)
            self.pager.begin_statement()
            try:
                result = self._dispatch(stmt, params)
            except BaseException:
                self.pager.rollback_statement()
                self.catalog.load()
                raise
            self.pager.release_statement()
            return result
        if read_only:
            return self._dispatch(stmt, params)
        self.pager.begin()
        try:
            result = self._dispatch(stmt, params)
            self.pager.commit()
        except BaseException:
            self.pager.rollback()
            self.catalog.load()
            raise
        return result

    def _context(self, params: Sequence[Any]) -> CompileContext:
        return CompileContext(params=params)

    def _planner(self, params: Sequence[Any]) -> Planner:
        return Planner(self.catalog, self.pager, self._context(params), self.options)

    def _dispatch(self, stmt: ast.Statement, params: Sequence[Any]) -> Result:
        handler = getattr(self, "_exec_" + type(stmt).__name__, None)
        if handler is None:  # pragma: no cover - parser produces known nodes only
            raise SemanticError(f"unsupported statement {type(stmt).__name__}")
        return handler(stmt, params)

    # --- queries -----------------------------------------------------------
    def _exec_Select(self, stmt: ast.Select, params: Sequence[Any]) -> Result:
        planned = self._planner(params).plan_select(stmt)
        return Result(columns=planned.columns, rows=list(planned.root.rows()), statement="SELECT")

    def _exec_Explain(self, stmt: ast.Explain, params: Sequence[Any]) -> Result:
        inner = stmt.statement
        planner = self._planner(params)
        if isinstance(inner, ast.Select):
            lines = planner.plan_select(inner).root.explain()
        elif isinstance(inner, (ast.Update, ast.Delete)):
            table = self.catalog.get_table(inner.table)
            head = ("Update " if isinstance(inner, ast.Update) else "Delete ") + table.name
            lines = [head] + planner.plan_table_rows(table, inner.where).explain(1)
        elif isinstance(inner, ast.Insert):
            head = f"Insert {self.catalog.get_table(inner.table).name}"
            if inner.query is not None:
                lines = [head] + planner.plan_select(inner.query).root.explain(1)
            else:
                lines = [head, f"  Values ({len(inner.rows or ())} rows)"]
        else:
            lines = [type(inner).__name__]
        return Result(columns=["QUERY PLAN"], rows=[(line,) for line in lines], statement="EXPLAIN")

    # --- DDL -----------------------------------------------------------------
    def _exec_CreateTable(self, stmt: ast.CreateTable, params: Sequence[Any]) -> Result:
        if stmt.if_not_exists and self.catalog.find_table(stmt.name) is not None:
            return Result(statement="CREATE TABLE")
        ctx = self._context(params)
        columns = []
        for cdef in stmt.columns:
            col = Column(
                name=cdef.name,
                type=normalize_type(cdef.type_name),
                not_null=cdef.not_null,
                primary_key=cdef.primary_key,
                unique=cdef.unique,
            )
            if cdef.default is not None:
                for e in ast.walk(cdef.default):
                    if isinstance(e, ast.ColumnRef):
                        raise SemanticError(f"default value of column {cdef.name} is not constant")
                value = constant_value(cdef.default, ctx)
                from minidb.catalog.schema import TableSchema

                probe = TableSchema(stmt.name, [col], 0)
                col.default = coerce_value(probe, col, value)
                col.has_default = True
            columns.append(col)
        self.catalog.create_table(stmt.name, columns, list(stmt.primary_key), [list(u) for u in stmt.uniques])
        return Result(statement="CREATE TABLE")

    def _exec_DropTable(self, stmt: ast.DropTable, params: Sequence[Any]) -> Result:
        if stmt.if_exists and self.catalog.find_table(stmt.name) is None:
            return Result(statement="DROP TABLE")
        self.catalog.drop_table(stmt.name)
        return Result(statement="DROP TABLE")

    def _exec_CreateIndex(self, stmt: ast.CreateIndex, params: Sequence[Any]) -> Result:
        if stmt.if_not_exists and self.catalog.find_index(stmt.name) is not None:
            return Result(statement="CREATE INDEX")
        table = self.catalog.get_table(stmt.table)
        access = TableAccess(self.pager, table)
        idx = self.catalog.create_index(stmt.name, table.name, list(stmt.columns), stmt.unique)
        access.build_index(idx)
        return Result(statement="CREATE INDEX")

    def _exec_DropIndex(self, stmt: ast.DropIndex, params: Sequence[Any]) -> Result:
        if stmt.if_exists and self.catalog.find_index(stmt.name) is None:
            return Result(statement="DROP INDEX")
        self.catalog.drop_index(stmt.name)
        return Result(statement="DROP INDEX")

    def _exec_Analyze(self, stmt: ast.Analyze, params: Sequence[Any]) -> Result:
        tables = [self.catalog.get_table(stmt.table)] if stmt.table else self.catalog.user_tables()
        for table in tables:
            if table.system:
                raise SemanticError("cannot analyze a system table")
            access = TableAccess(self.pager, table)
            ncols = len(table.columns)
            distinct: list[set[Any]] = [set() for _ in range(ncols)]
            nulls = [0] * ncols
            mins: list[Any] = [None] * ncols
            maxs: list[Any] = [None] * ncols
            nrows = 0
            for _, row in access.scan():
                nrows += 1
                for i, v in enumerate(row):
                    if v is None:
                        nulls[i] += 1
                        continue
                    distinct[i].add((type(v) is str, v))
                    if mins[i] is None or V.sort_rank(v) < V.sort_rank(mins[i]):
                        mins[i] = v
                    if maxs[i] is None or V.sort_rank(v) > V.sort_rank(maxs[i]):
                        maxs[i] = v
            stats = TableStats(nrows=nrows)
            for i, col in enumerate(table.columns):
                stats.columns[col.name.lower()] = ColumnStats(len(distinct[i]), nulls[i], mins[i], maxs[i])
            self.catalog.set_stats(table.name, stats)
        return Result(statement="ANALYZE")

    # --- DML -----------------------------------------------------------------
    def _exec_Insert(self, stmt: ast.Insert, params: Sequence[Any]) -> Result:
        table = self.catalog.get_table(stmt.table)
        access = TableAccess(self.pager, table)
        ncols = len(table.columns)
        if stmt.columns is not None:
            positions = [table.column_index(c) for c in stmt.columns]
            if len(set(positions)) != len(positions):
                raise SemanticError("a column is listed more than once in INSERT")
        else:
            positions = list(range(ncols))
        planner = self._planner(params)
        if stmt.query is not None:
            planned = planner.plan_select(stmt.query)
            if len(planned.columns) != len(positions):
                raise SemanticError(
                    f"table {table.name} has {len(positions)} target columns but the SELECT returns "
                    f"{len(planned.columns)}"
                )
            source_rows: list[tuple] = list(planned.root.rows())
        else:
            comp = ExprCompiler(Scope([]), planner.ctx)
            source_rows = []
            for values in stmt.rows or ():
                if len(values) != len(positions):
                    raise SemanticError(
                        f"table {table.name} has {len(positions)} target columns but {len(values)} values were supplied"
                    )
                source_rows.append(tuple(comp.compile(e)(()) for e in values))
        template = [c.default if c.has_default else None for c in table.columns]
        count = 0
        for values in source_rows:
            row = list(template)
            for pos, v in zip(positions, values):
                row[pos] = v
            access.fill_auto_primary_key(row)
            access.insert(access.prepare(row))
            count += 1
        return Result(rowcount=count, statement="INSERT")

    def _exec_Update(self, stmt: ast.Update, params: Sequence[Any]) -> Result:
        table = self.catalog.get_table(stmt.table)
        access = TableAccess(self.pager, table)
        planner = self._planner(params)
        plan = planner.plan_table_rows(table, stmt.where)
        comp = ExprCompiler(plan.scope, planner.ctx)
        assignments = []
        seen: set[int] = set()
        for name, expr in stmt.assignments:
            pos = table.column_index(name)
            if pos in seen:
                raise SemanticError(f"column {name} is assigned more than once")
            seen.add(pos)
            if ast.contains_aggregate(expr):
                raise SemanticError("aggregate functions are not allowed in UPDATE")
            assignments.append((pos, comp.compile(expr)))
        targets = list(plan.rows())  # materialize first (Halloween problem)
        for row in targets:
            rowid = row[-1]
            old = row[:-1]
            new = list(old)
            for pos, fn in assignments:
                new[pos] = fn(row)
            access.update(rowid, old, access.prepare(new))
        return Result(rowcount=len(targets), statement="UPDATE")

    def _exec_Delete(self, stmt: ast.Delete, params: Sequence[Any]) -> Result:
        table = self.catalog.get_table(stmt.table)
        access = TableAccess(self.pager, table)
        plan = self._planner(params).plan_table_rows(table, stmt.where)
        targets = list(plan.rows())
        for row in targets:
            access.delete(row[-1], row[:-1])
        return Result(rowcount=len(targets), statement="DELETE")


def connect(path: str | os.PathLike[str], **options: Any) -> Database:
    """Open (or create) a database file.  Same as ``Database(path, ...)``."""
    return Database(path, **options)
