"""Cardinality estimates and physical operator choices."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, Sequence

from minidb.catalog.catalog import Catalog
from minidb.catalog.schema import TableSchema
from minidb.constants import DEFAULT_TABLE_ROWS
from minidb.execution.expressions import ExprCompiler, Scope, predicate
from minidb.execution.operators import HashJoin, NestedLoopJoin, Operator
from minidb.sql import ast
from minidb.sql.printer import format_expr

if TYPE_CHECKING:  # pragma: no cover
    from minidb.planner.planner import Planner


class Estimator:
    """Row-count estimates for the planner."""

    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog

    def table_rows(self, table: TableSchema) -> float:
        stats = self.catalog.get_stats(table.name)
        return float(stats.nrows) if stats is not None else float(DEFAULT_TABLE_ROWS)

    def selectivity_of(self, preds: Sequence[ast.Expr], table: Optional[TableSchema]) -> float:
        sel = 1.0
        for _ in preds:
            sel *= 0.5
        return sel

    def group_rows(self, input_rows: Optional[float], ngroups: int) -> Optional[float]:
        if input_rows is None:
            return None
        if ngroups == 0:
            return 1.0
        return max(1.0, input_rows / 10)

    def choose_access(self, table: TableSchema, ref_name: str, scope: Scope,
                      preds: list[ast.Expr], compiler: ExprCompiler) -> Any:
        """Return an index access choice, or ``None`` for a sequential scan."""
        return None


def choose_join(planner: "Planner", left: Operator, right: Operator, kind: str,
                equi: list[tuple[ast.Expr, ast.Expr]], residual: list[ast.Expr],
                all_exprs: list[ast.Expr], combined: Scope) -> Operator:
    """HashJoin when there is an equality condition, NestedLoopJoin otherwise."""
    comp = ExprCompiler(combined, planner.ctx)
    if equi:
        lc = ExprCompiler(left.scope, planner.ctx)
        rc = ExprCompiler(right.scope, planner.ctx)
        tests = [predicate(comp.compile(e)) for e in residual]
        residual_fn = None
        if tests:
            def residual_fn(row: tuple, _tests=tests) -> bool:
                return all(t(row) for t in _tests)
        text = " AND ".join(format_expr(e) for e in all_exprs)
        return HashJoin(left, right, kind, [lc.compile(l) for l, _ in equi], [rc.compile(r) for _, r in equi],
                        residual_fn, text)
    cond = None
    if all_exprs:
        tests = [predicate(comp.compile(e)) for e in all_exprs]

        def cond(row: tuple, _tests=tests) -> bool:
            return all(t(row) for t in _tests)
    text = " AND ".join(format_expr(e) for e in all_exprs)
    return NestedLoopJoin(left, right, kind, cond, text)
