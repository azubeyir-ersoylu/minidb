"""Cost model: cardinality estimates, access path and join selection.

The model is deliberately simple (in the spirit of System R / early
SQLite) and counts *row visits*:

* SeqScan cost      = N                         (every row is read once)
* IndexScan cost    = log2(N) + M * INDEX_ROW_COST
  where M is the estimated number of matching rows; the factor accounts
  for the random B+Tree lookup per row (index entry -> table row).
* HashJoin cost     = L + R * HASH_BUILD_COST   (build on the right input)
* NestedLoop cost   = L * R                     (every pair is evaluated)

Selectivities come from ``ANALYZE`` statistics when available
(row count, distinct values, NULL count, min/max per column) and fall
back to fixed guesses otherwise.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Optional, Sequence

from minidb.catalog.catalog import Catalog
from minidb.catalog.schema import IndexSchema, TableSchema, TableStats
from minidb.constants import (
    DEFAULT_EQ_ROWS,
    DEFAULT_RANGE_SELECTIVITY,
    DEFAULT_TABLE_ROWS,
    HASH_BUILD_COST,
    INDEX_ROW_COST,
)
from minidb.execution.expressions import Compiled, ExprCompiler, Scope, predicate
from minidb.execution.operators import HashJoin, IndexScan, NestedLoopJoin, Operator
from minidb.sql import ast
from minidb.sql.printer import format_expr
from minidb.storage.btree import BTree
from minidb.storage.pager import Pager

if TYPE_CHECKING:  # pragma: no cover
    from minidb.planner.planner import Planner

_FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "=": "="}


def is_constant(expr: ast.Expr) -> bool:
    """True if ``expr`` can be evaluated once at plan/open time."""
    for e in ast.walk(expr):
        if isinstance(e, (ast.ColumnRef, ast.InSubquery, ast.ScalarSubquery, ast.Exists, ast.Star)):
            return False
        if isinstance(e, ast.FuncCall) and ast.is_aggregate(e):
            return False
    return True


@dataclass
class ColumnCondition:
    """``column <op> constant`` extracted from a WHERE conjunct."""

    column: int  # position in the table
    op: str  # '=', '<', '<=', '>', '>='
    value: ast.Expr
    source: ast.Expr  # the conjunct it came from


def column_conditions(expr: ast.Expr, scope: Scope, table: TableSchema) -> list[ColumnCondition]:
    """Decompose a conjunct into indexable column conditions (maybe none)."""

    def column_pos(e: ast.Expr) -> Optional[int]:
        if isinstance(e, ast.ColumnRef):
            try:
                idx = scope.resolve(e)
            except Exception:
                return None
            if idx < len(table.columns):
                return idx
        return None

    if isinstance(expr, ast.Binary) and expr.op in _FLIP:
        left, right = column_pos(expr.left), column_pos(expr.right)
        if left is not None and is_constant(expr.right):
            return [ColumnCondition(left, expr.op, expr.right, expr)]
        if right is not None and is_constant(expr.left):
            return [ColumnCondition(right, _FLIP[expr.op], expr.left, expr)]
    if isinstance(expr, ast.Between) and not expr.negated:
        pos = column_pos(expr.expr)
        if pos is not None and is_constant(expr.low) and is_constant(expr.high):
            return [ColumnCondition(pos, ">=", expr.low, expr), ColumnCondition(pos, "<=", expr.high, expr)]
    return []


@dataclass
class IndexChoice:
    """An IndexScan candidate with its estimated cost."""

    index: IndexSchema
    eq: list[ColumnCondition]
    lower: Optional[ColumnCondition]
    upper: Optional[ColumnCondition]
    rows: float
    cost: float
    consumed: list[ast.Expr] = field(default_factory=list)
    compiler: Optional[ExprCompiler] = None

    def build(self, pager: Pager, table: TableSchema, tree: BTree, ref_name: str, scope: Scope) -> Operator:
        comp = self.compiler
        assert comp is not None
        parts = [f"{table.columns[c.column].name} = {format_expr(c.value)}" for c in self.eq]
        if self.lower is not None:
            parts.append(f"{table.columns[self.lower.column].name} {self.lower.op} {format_expr(self.lower.value)}")
        if self.upper is not None:
            parts.append(f"{table.columns[self.upper.column].name} {self.upper.op} {format_expr(self.upper.value)}")
        op = IndexScan(
            table,
            tree,
            self.index,
            BTree(pager, self.index.root),
            ref_name,
            scope,
            eq_values=[comp.compile(c.value) for c in self.eq],
            lower=(comp.compile(self.lower.value), self.lower.op == ">=") if self.lower else None,
            upper=(comp.compile(self.upper.value), self.upper.op == "<=") if self.upper else None,
            condition_text=" AND ".join(parts),
        )
        op.est_rows = self.rows
        return op


class Estimator:
    """Row-count estimates and access path selection for the planner."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    # ------------------------------------------------------------------
    # Basic statistics
    # ------------------------------------------------------------------
    def stats(self, table: Optional[TableSchema]) -> Optional[TableStats]:
        return self.catalog.get_stats(table.name) if table is not None else None

    def table_rows(self, table: TableSchema) -> float:
        stats = self.stats(table)
        return float(stats.nrows) if stats is not None else float(DEFAULT_TABLE_ROWS)

    def _distinct(self, table: TableSchema, column: int) -> Optional[int]:
        stats = self.stats(table)
        if stats is None:
            return None
        cs = stats.columns.get(table.columns[column].name.lower())
        return cs.ndistinct if cs is not None else None

    def eq_selectivity(self, table: TableSchema, column: int) -> float:
        n = self.table_rows(table)
        nd = self._distinct(table, column)
        if nd is not None:
            return 1.0 / max(1, nd)
        if self._is_unique_column(table, column):
            return 1.0 / max(1.0, n)
        return min(1.0, DEFAULT_EQ_ROWS / max(1.0, n))

    def _is_unique_column(self, table: TableSchema, column: int) -> bool:
        name = table.columns[column].name.lower()
        return any(i.unique and len(i.columns) == 1 and i.columns[0].lower() == name for i in table.indexes)

    def range_selectivity(self, table: TableSchema, column: int, lower: Optional[ColumnCondition],
                          upper: Optional[ColumnCondition]) -> float:
        """Fraction of rows inside a range; uses min/max for numeric columns."""
        stats = self.stats(table)
        cs = stats.columns.get(table.columns[column].name.lower()) if stats else None
        lo_val = _literal_number(lower.value) if lower else None
        hi_val = _literal_number(upper.value) if upper else None
        if cs is not None and isinstance(cs.min, (int, float)) and isinstance(cs.max, (int, float)) \
                and (lo_val is not None or lower is None) and (hi_val is not None or upper is None):
            span = float(cs.max) - float(cs.min)
            if span <= 0:
                return 1.0
            lo = max(float(cs.min), lo_val) if lo_val is not None else float(cs.min)
            hi = min(float(cs.max), hi_val) if hi_val is not None else float(cs.max)
            frac = (hi - lo) / span if hi >= lo else 0.0
            non_null = 1.0 - (cs.nnull / stats.nrows if stats and stats.nrows else 0.0)
            return max(1.0 / max(1, stats.nrows if stats else 1), min(1.0, frac) * non_null)
        if lower is not None and upper is not None:
            return DEFAULT_RANGE_SELECTIVITY / 2
        return DEFAULT_RANGE_SELECTIVITY

    def selectivity_of(self, preds: Sequence[ast.Expr], table: Optional[TableSchema],
                       scope: Optional[Scope] = None) -> float:
        """Combined selectivity of conjuncts (assumed independent)."""
        sel = 1.0
        for p in preds:
            sel *= self._pred_selectivity(p, table, scope)
        return sel

    def _pred_selectivity(self, p: ast.Expr, table: Optional[TableSchema], scope: Optional[Scope]) -> float:
        if table is not None and scope is not None:
            conds = column_conditions(p, scope, table)
            if conds:
                if len(conds) == 1 and conds[0].op == "=":
                    return self.eq_selectivity(table, conds[0].column)
                lower = next((c for c in conds if c.op in (">", ">=")), None)
                upper = next((c for c in conds if c.op in ("<", "<=")), None)
                return self.range_selectivity(table, conds[0].column, lower, upper)
        if isinstance(p, ast.Binary) and p.op == "=":
            return 0.1
        if isinstance(p, ast.Binary) and p.op in ("<", "<=", ">", ">="):
            return 0.33
        if isinstance(p, ast.Between):
            return 0.25
        if isinstance(p, ast.Like):
            return 0.25
        if isinstance(p, ast.IsNull):
            return 0.9 if p.negated else 0.1
        if isinstance(p, (ast.InList,)):
            return min(1.0, 0.1 * max(1, len(p.items)))
        return 0.5

    def group_rows(self, input_rows: Optional[float], ngroups: int) -> Optional[float]:
        if input_rows is None:
            return None
        if ngroups == 0:
            return 1.0
        return max(1.0, input_rows / 10)

    # ------------------------------------------------------------------
    # Access paths
    # ------------------------------------------------------------------
    def choose_access(self, table: TableSchema, ref_name: str, scope: Scope,
                      preds: list[ast.Expr], compiler: ExprCompiler) -> Optional[IndexChoice]:
        """Best IndexScan for ``preds``, or ``None`` if a SeqScan is cheaper."""
        n = self.table_rows(table)
        seq_cost = n
        conditions: list[ColumnCondition] = []
        for p in preds:
            conditions.extend(column_conditions(p, scope, table))
        if not conditions:
            return None
        best: Optional[IndexChoice] = None
        for index in table.indexes:
            choice = self._index_candidate(table, index, conditions, n)
            if choice is not None and (best is None or choice.cost < best.cost):
                best = choice
        if best is None or best.cost >= seq_cost:
            return None
        best.compiler = compiler
        return best

    def _index_candidate(self, table: TableSchema, index: IndexSchema, conds: list[ColumnCondition],
                         n: float) -> Optional[IndexChoice]:
        positions = [table.column_index(c) for c in index.columns]
        eq: list[ColumnCondition] = []
        lower = upper = None
        for pos in positions:
            match = next((c for c in conds if c.column == pos and c.op == "="), None)
            if match is not None:
                eq.append(match)
                continue
            lower = _tightest(c for c in conds if c.column == pos and c.op in (">", ">="))
            upper = _tightest(c for c in conds if c.column == pos and c.op in ("<", "<="))
            break
        if not eq and lower is None and upper is None:
            return None
        sel = 1.0
        for c in eq:
            sel *= self.eq_selectivity(table, c.column)
        if index.unique and len(eq) == len(positions):
            sel = min(sel, 1.0 / max(1.0, n))
        if lower is not None or upper is not None:
            col = (lower or upper).column  # type: ignore[union-attr]
            sel *= self.range_selectivity(table, col, lower, upper)
        rows = max(1.0 if (eq and index.unique and len(eq) == len(positions)) else 0.0, n * sel)
        cost = math.log2(n + 2) + rows * INDEX_ROW_COST
        consumed: list[ast.Expr] = []
        for c in eq + [x for x in (lower, upper) if x is not None]:
            # BETWEEN produces two conditions from one conjunct; it is fully
            # consumed only if both of its bounds are used.
            if isinstance(c.source, ast.Between):
                used = [x for x in (lower, upper) if x is not None and x.source is c.source]
                if len(used) < 2:
                    continue
            if not any(c.source is s for s in consumed):
                consumed.append(c.source)
        return IndexChoice(index, eq, lower, upper, rows, cost, consumed)


def _literal_number(expr: ast.Expr) -> Optional[float]:
    if isinstance(expr, ast.Literal) and isinstance(expr.value, (int, float)) and not isinstance(expr.value, bool):
        return float(expr.value)
    return None


def _tightest(conds: Any) -> Optional[ColumnCondition]:
    """Pick one bound among several (the first literal one, else the first)."""
    conds = list(conds)
    if not conds:
        return None
    return conds[0]


# ---------------------------------------------------------------------------
# Joins
# ---------------------------------------------------------------------------

def _all(tests: list[Callable[[tuple], bool]]) -> Optional[Callable[[tuple], bool]]:
    if not tests:
        return None
    if len(tests) == 1:
        return tests[0]

    def check(row: tuple) -> bool:
        for t in tests:
            if not t(row):
                return False
        return True
    return check


def join_estimate(left_rows: float, right_rows: float, kind: str, has_equi: bool, nresidual: int) -> float:
    if kind == "CROSS" and not has_equi and nresidual == 0:
        return left_rows * right_rows
    est = left_rows * right_rows * (0.1 if has_equi else 1.0) * (0.5 ** nresidual)
    if has_equi:
        est = max(min(left_rows, right_rows), est) if est > 0 else 0.0
        est = min(est, left_rows * right_rows)
    if kind == "LEFT":
        est = max(est, left_rows)
    return est


def choose_join(planner: "Planner", left: Operator, right: Operator, kind: str,
                equi: list[tuple[ast.Expr, ast.Expr]], residual: list[ast.Expr],
                all_exprs: list[ast.Expr], combined: Scope) -> Operator:
    """Pick HashJoin or NestedLoopJoin by estimated cost."""
    comp = ExprCompiler(combined, planner.ctx)
    left_rows = left.est_rows if left.est_rows is not None else float(DEFAULT_TABLE_ROWS)
    right_rows = right.est_rows if right.est_rows is not None else float(DEFAULT_TABLE_ROWS)
    text = " AND ".join(format_expr(e) for e in all_exprs)
    nested_cost = left_rows * right_rows
    hash_cost = left_rows + right_rows * HASH_BUILD_COST
    est = join_estimate(left_rows, right_rows, kind, bool(equi), len(residual))
    if equi and hash_cost < nested_cost:
        lc = ExprCompiler(left.scope, planner.ctx)
        rc = ExprCompiler(right.scope, planner.ctx)
        residual_fn = _all([predicate(comp.compile(e)) for e in residual])
        left_keys: list[Compiled] = [lc.compile(l) for l, _ in equi]
        right_keys: list[Compiled] = [rc.compile(r) for _, r in equi]
        op: Operator = HashJoin(left, right, kind, left_keys, right_keys, residual_fn, text)
    else:
        cond = _all([predicate(comp.compile(e)) for e in all_exprs])
        op = NestedLoopJoin(left, right, kind, cond, text)
    op.est_rows = est
    return op
