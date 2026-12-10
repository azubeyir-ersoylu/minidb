"""Turns parsed SELECT / UPDATE / DELETE statements into operator trees.

Planning steps for a SELECT:

1. **Bind** the FROM clause: every table reference becomes a *source* with
   its own scope (columns + hidden rowid).
2. **Split** WHERE and INNER-JOIN ON conditions into conjuncts and find
   which sources each conjunct references.
3. **Predicate pushdown**: a conjunct that references a single source is
   evaluated directly on that source's access path, unless the source is
   the null-supplying side of a LEFT JOIN (then only its own ON conjuncts
   may be pushed).
4. **Access paths**: SeqScan or IndexScan per source, chosen by the cost
   model in :mod:`minidb.planner.cost`.
5. **Joins** are built left-deep in FROM order.  Equality conjuncts between
   the two sides become hash keys; the cost model picks HashJoin or
   NestedLoopJoin.
6. **Aggregation** (HashAggregate), HAVING, projection, DISTINCT, ORDER BY
   (Sort with external merge) and LIMIT/OFFSET follow.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from operator import itemgetter
from typing import Any, Callable, Hashable, Optional, Sequence

from minidb.catalog.catalog import Catalog
from minidb.catalog.schema import TableSchema
from minidb.constants import SORT_MEMORY_ROWS
from minidb.errors import SemanticError
from minidb.execution.aggregates import accumulator_factory
from minidb.execution.expressions import CompileContext, Compiled, ExprCompiler, Scope, ScopeColumn, predicate
from minidb.execution.operators import (
    Distinct,
    Filter,
    HashAggregate,
    Limit,
    Operator,
    Project,
    SeqScan,
    SingleRow,
    Sort,
)
from minidb.planner import cost
from minidb.sql import ast
from minidb.sql.printer import format_expr
from minidb.storage.btree import BTree
from minidb.storage.pager import Pager


@dataclass
class PlannerOptions:
    sort_memory_rows: int = SORT_MEMORY_ROWS
    temp_dir: Optional[str] = None


@dataclass
class Source:
    """A table reference in the FROM clause."""

    index: int
    ref: ast.TableRef
    table: TableSchema
    scope: Scope
    kind: Optional[str] = None  # join kind with everything to its left
    on: Optional[ast.Expr] = None

    @property
    def name(self) -> str:
        return self.ref.ref_name


@dataclass
class Pred:
    """One conjunct of a WHERE / ON condition."""

    expr: ast.Expr
    sources: set[int] = field(default_factory=set)


@dataclass
class PlannedQuery:
    root: Operator
    columns: list[str]


def split_conjuncts(expr: Optional[ast.Expr]) -> list[ast.Expr]:
    """``a AND b AND c`` -> ``[a, b, c]``."""
    if expr is None:
        return []
    if isinstance(expr, ast.Binary) and expr.op == "AND":
        return split_conjuncts(expr.left) + split_conjuncts(expr.right)
    return [expr]


def table_scope(table: TableSchema, ref_name: str, source: int) -> Scope:
    cols = [ScopeColumn(ref_name, c.name, False, source) for c in table.columns]
    cols.append(ScopeColumn(ref_name, "rowid", True, source))
    return Scope(cols)


class Planner:
    """Builds executable operator trees for one statement."""

    def __init__(self, catalog: Catalog, pager: Pager, ctx: CompileContext,
                 options: Optional[PlannerOptions] = None) -> None:
        self.catalog = catalog
        self.pager = pager
        self.ctx = ctx
        self.options = options or PlannerOptions()
        if ctx.run_subquery is None:
            ctx.run_subquery = self.run_subquery
        self.estimator = cost.Estimator(catalog)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def run_subquery(self, select: ast.Select) -> tuple[int, list[tuple]]:
        planned = Planner(self.catalog, self.pager, self.ctx, self.options).plan_select(select)
        return len(planned.columns), list(planned.root.rows())

    def compiler(self, scope: Scope) -> ExprCompiler:
        return ExprCompiler(scope, self.ctx)

    def make_filter(self, child: Operator, preds: Sequence[ast.Expr],
                    table: Optional[TableSchema] = None) -> Operator:
        if not preds:
            return child
        comp = self.compiler(child.scope)
        tests = [predicate(comp.compile(p)) for p in preds]
        text = " AND ".join(format_expr(p) for p in preds)
        if len(tests) == 1:
            test = tests[0]
        else:
            def test(row: tuple, _tests: list[Callable[[tuple], bool]] = tests) -> bool:
                for t in _tests:
                    if not t(row):
                        return False
                return True
        op = Filter(child, test, text)
        if child.est_rows is not None:
            op.est_rows = child.est_rows * self.estimator.selectivity_of(preds, table, child.scope)
        return op

    @staticmethod
    def _check_no_aggregate(expr: ast.Expr, clause: str) -> None:
        if ast.contains_aggregate(expr):
            raise SemanticError(f"aggregate functions are not allowed in {clause}")

    # ------------------------------------------------------------------
    # FROM binding
    # ------------------------------------------------------------------
    def bind_from(self, from_: Optional[ast.FromItem]) -> list[Source]:
        if from_ is None:
            return []
        flat: list[tuple[ast.TableRef, Optional[str], Optional[ast.Expr]]] = []

        def flatten(item: ast.FromItem) -> None:
            if isinstance(item, ast.TableRef):
                flat.append((item, None, None))
            else:
                flatten(item.left)
                if not isinstance(item.right, ast.TableRef):  # pragma: no cover - parser guarantees
                    raise SemanticError("unsupported join shape")
                flat.append((item.right, item.kind, item.on))

        flatten(from_)
        sources: list[Source] = []
        seen: set[str] = set()
        for i, (ref, kind, on) in enumerate(flat):
            table = self.catalog.find_table(ref.name)
            if table is None:
                where = f" (line {ref.line}, column {ref.column})" if ref.line else ""
                raise SemanticError(f"no such table: {ref.name}{where}")
            name = ref.ref_name.lower()
            if name in seen:
                raise SemanticError(f"ambiguous table name or alias: {ref.ref_name} (use an alias)")
            seen.add(name)
            sources.append(Source(i, ref, table, table_scope(table, ref.ref_name, i), kind, on))
        return sources

    # ------------------------------------------------------------------
    # Access paths and joins
    # ------------------------------------------------------------------
    def access_path(self, source: Source, preds: list[Pred]) -> Operator:
        """Cheapest way to read ``source`` with the pushed-down ``preds``."""
        tree = BTree(self.pager, source.table.root)
        exprs = [p.expr for p in preds]
        choice = self.estimator.choose_access(source.table, source.name, source.scope, exprs, self.compiler(source.scope))
        if choice is not None:
            op = choice.build(self.pager, source.table, tree, source.name, source.scope)
            remaining = [e for e in exprs if not any(e is used for used in choice.consumed)]
        else:
            op = SeqScan(source.table, tree, source.name, source.scope)
            op.est_rows = self.estimator.table_rows(source.table)
            remaining = exprs
        return self.make_filter(op, remaining, source.table)

    def build_join(self, left: Operator, right: Operator, kind: str, preds: list[Pred],
                   right_index: int, available: set[int]) -> Operator:
        left_sources = available - {right_index}
        combined = left.scope.concat(right.scope)
        equi: list[tuple[ast.Expr, ast.Expr]] = []
        residual: list[ast.Expr] = []
        for p in preds:
            e = p.expr
            if isinstance(e, ast.Binary) and e.op == "=":
                ls = combined.sources_of(e.left)
                rs = combined.sources_of(e.right)
                if ls and ls <= left_sources and rs == {right_index}:
                    equi.append((e.left, e.right))
                    continue
                if rs and rs <= left_sources and ls == {right_index}:
                    equi.append((e.right, e.left))
                    continue
            residual.append(e)
        all_exprs = [p.expr for p in preds]
        return cost.choose_join(self, left, right, kind, equi, residual, all_exprs, combined)

    # ------------------------------------------------------------------
    # SELECT
    # ------------------------------------------------------------------
    def plan_from_where(self, sources: list[Source], where: Optional[ast.Expr]) -> Operator:
        if not sources:
            plan: Operator = SingleRow()
            preds = split_conjuncts(where)
            for p in preds:
                self._check_no_aggregate(p, "WHERE")
            return self.make_filter(plan, preds)
        full = Scope([c for s in sources for c in s.scope.columns])
        pool: list[Pred] = []
        for c in split_conjuncts(where):
            self._check_no_aggregate(c, "WHERE")
            pool.append(Pred(c, full.sources_of(c)))
        left_on: dict[int, list[Pred]] = {s.index: [] for s in sources}
        for s in sources[1:]:
            for c in split_conjuncts(s.on):
                self._check_no_aggregate(c, "ON")
                p = Pred(c, full.sources_of(c))
                if p.sources and max(p.sources) > s.index:
                    raise SemanticError(f"ON clause refers to a table that is joined later: {format_expr(c)}")
                (left_on[s.index] if s.kind == "LEFT" else pool).append(p)
        # Predicate pushdown.
        local: dict[int, list[Pred]] = {s.index: [] for s in sources}
        for p in list(pool):
            if len(p.sources) == 1:
                (i,) = p.sources
                if sources[i].kind != "LEFT":
                    local[i].append(p)
                    pool.remove(p)
        for i, preds in left_on.items():
            for p in list(preds):
                if p.sources == {i}:
                    local[i].append(p)
                    preds.remove(p)
        plan = self.access_path(sources[0], local[0])
        available = {0}
        for s in sources[1:]:
            right = self.access_path(s, local[s.index])
            available.add(s.index)
            if s.kind == "LEFT":
                plan = self.build_join(plan, right, "LEFT", left_on[s.index], s.index, available)
                ready = [p for p in pool if p.sources <= available]
                pool = [p for p in pool if p not in ready]
                plan = self.make_filter(plan, [p.expr for p in ready])
            else:
                ready = [p for p in pool if p.sources <= available]
                pool = [p for p in pool if p not in ready]
                kind = "INNER" if ready else "CROSS"
                plan = self.build_join(plan, right, kind, ready, s.index, available)
        return self.make_filter(plan, [p.expr for p in pool])

    def expand_items(self, items: Sequence[ast.SelectItem], scope: Scope,
                     has_from: bool) -> list[tuple[ast.Expr, str, Optional[str]]]:
        """Expand ``*`` and name every output column: (expr, name, alias)."""
        out: list[tuple[ast.Expr, str, Optional[str]]] = []
        for item in items:
            if isinstance(item.expr, ast.Star):
                if not has_from:
                    raise SemanticError("no tables specified for *")
                idxs = scope.visible(item.expr.table)
                if not idxs:
                    raise SemanticError(f"no such table: {item.expr.table}")
                for i in idxs:
                    col = scope.columns[i]
                    out.append((ast.ColumnRef(col.table, col.name), col.name, None))
                continue
            if item.alias:
                name = item.alias
            elif isinstance(item.expr, ast.ColumnRef):
                name = item.expr.name
            else:
                name = item.text or format_expr(item.expr)
            out.append((item.expr, name, item.alias))
        return out

    def plan_select(self, sel: ast.Select) -> PlannedQuery:
        sources = self.bind_from(sel.from_)
        plan = self.plan_from_where(sources, sel.where)
        input_scope = plan.scope
        items = self.expand_items(sel.items, input_scope, bool(sources))
        comp_in = self.compiler(input_scope)

        has_agg = bool(sel.group_by) or any(ast.contains_aggregate(e) for e, _, _ in items) \
            or (sel.having is not None and ast.contains_aggregate(sel.having)) \
            or any(ast.contains_aggregate(o.expr) for o in sel.order_by)
        if sel.having is not None and not has_agg:
            raise SemanticError("a GROUP BY clause is required before HAVING")

        out_compiler: ExprCompiler
        simple_index: Callable[[ast.Expr], Optional[int]]
        if has_agg:
            agg_map: dict[Hashable, int] = {}
            group_funcs: list[Compiled] = []
            labels: list[str] = []
            for g in sel.group_by:
                g = self._resolve_group_term(g, items, input_scope)
                self._check_no_aggregate(g, "GROUP BY")
                key = comp_in.key_of(g)
                if key not in agg_map:
                    agg_map[key] = len(group_funcs)
                    group_funcs.append(comp_in.compile(g))
                    labels.append(format_expr(g))
            agg_calls: list[ast.FuncCall] = []
            exprs_with_aggs = [e for e, _, _ in items] + ([sel.having] if sel.having is not None else []) \
                + [o.expr for o in sel.order_by]
            for e in exprs_with_aggs:
                for sub in ast.walk(e):
                    if ast.is_aggregate(sub) and sub not in agg_calls:
                        agg_calls.append(sub)  # type: ignore[arg-type]
            agg_specs = []
            for call in agg_calls:
                for arg in call.args:
                    if ast.contains_aggregate(arg):
                        raise SemanticError(f"nested aggregate functions are not allowed: {format_expr(call)}")
                factory = accumulator_factory(call.name, call.star, call.distinct, len(call.args))
                arg_fn = None if call.star else comp_in.compile(call.args[0])
                agg_map[call] = len(group_funcs) + len(agg_specs)
                agg_specs.append((factory, arg_fn))
                labels.append(format_expr(call))
            agg_scope = Scope([ScopeColumn(None, label) for label in labels])
            plan = HashAggregate(plan, group_funcs, agg_specs, agg_scope, labels)
            plan.est_rows = self.estimator.group_rows(plan.children[0].est_rows, len(group_funcs))
            out_compiler = ExprCompiler(agg_scope, self.ctx, agg_map=agg_map, input_scope=input_scope)
            if sel.having is not None:
                test = predicate(out_compiler.compile(sel.having))
                having = Filter(plan, test, format_expr(sel.having))
                having.est_rows = plan.est_rows
                plan = having

            def simple_index(e: ast.Expr) -> Optional[int]:
                try:
                    return agg_map.get(comp_in.key_of(e)) if not isinstance(e, ast.Literal) else None
                except SemanticError:
                    return None
        else:
            out_compiler = comp_in

            def simple_index(e: ast.Expr) -> Optional[int]:
                return input_scope.resolve(e) if isinstance(e, ast.ColumnRef) else None

        project_exprs: list[Compiled] = [out_compiler.compile(e) for e, _, _ in items]
        indices: list[Optional[int]] = [simple_index(e) for e, _, _ in items]
        names = [name for _, name, _ in items]
        labels_out = list(names)

        # ORDER BY: map each term to an output column, adding hidden ones.
        order_keys: list[tuple[Compiled, bool]] = []
        order_labels: list[str] = []
        for term in sel.order_by:
            pos = self._order_position(term.expr, items, comp_in)
            if pos is None:
                if sel.distinct:
                    raise SemanticError("ORDER BY term must appear in the select list for SELECT DISTINCT")
                pos = len(project_exprs)
                project_exprs.append(out_compiler.compile(term.expr))
                indices.append(simple_index(term.expr))
                labels_out.append(format_expr(term.expr))
            order_keys.append((itemgetter(pos), term.desc))
            order_labels.append(labels_out[pos] + (" DESC" if term.desc else ""))

        n_out = len(names)
        proj_scope = Scope([ScopeColumn(None, n) for n in labels_out])
        est = plan.est_rows
        plan = Project(plan, project_exprs, proj_scope, labels_out,
                       indices=[i for i in indices] if all(i is not None for i in indices) else None)  # type: ignore[misc]
        plan.est_rows = est
        if sel.distinct:
            plan = Distinct(plan)
            plan.est_rows = est
        if order_keys:
            plan = Sort(plan, order_keys, order_labels, self.options.sort_memory_rows, self.options.temp_dir)
            plan.est_rows = est
        if sel.limit is not None or sel.offset is not None:
            limit = self._constant_int(sel.limit, "LIMIT") if sel.limit is not None else None
            offset = self._constant_int(sel.offset, "OFFSET") if sel.offset is not None else 0
            if limit is not None and limit < 0:
                limit = None
            plan = Limit(plan, limit, offset)
            if est is not None:
                plan.est_rows = min(est, limit) if limit is not None else est
        if len(labels_out) > n_out:
            plan = Project(plan, [itemgetter(i) for i in range(n_out)], Scope([ScopeColumn(None, n) for n in names]),
                           names, indices=list(range(n_out)))
            plan.est_rows = est
        return PlannedQuery(plan, names)

    def _resolve_group_term(self, g: ast.Expr, items: list[tuple[ast.Expr, str, Optional[str]]],
                            scope: Scope) -> ast.Expr:
        """GROUP BY accepts output column ordinals and aliases, like SQLite."""
        if isinstance(g, ast.Literal) and type(g.value) is int:
            k = g.value
            if not 1 <= k <= len(items):
                raise SemanticError(f"GROUP BY term out of range - should be between 1 and {len(items)}")
            return items[k - 1][0]
        if isinstance(g, ast.ColumnRef) and g.table is None and not scope.find(None, g.name):
            for expr, _, alias in items:
                if alias is not None and alias.lower() == g.name.lower():
                    return expr
        return g

    def _order_position(self, e: ast.Expr, items: list[tuple[ast.Expr, str, Optional[str]]],
                        comp: ExprCompiler) -> Optional[int]:
        if isinstance(e, ast.Literal) and type(e.value) is int:
            k = e.value
            if not 1 <= k <= len(items):
                raise SemanticError(f"ORDER BY term out of range - should be between 1 and {len(items)}")
            return k - 1
        if isinstance(e, ast.ColumnRef) and e.table is None:
            for j, (_, _, alias) in enumerate(items):
                if alias is not None and alias.lower() == e.name.lower():
                    return j
        key = comp.key_of(e)
        for j, (expr, _, _) in enumerate(items):
            try:
                if comp.key_of(expr) == key:
                    return j
            except SemanticError:
                continue
        return None

    def _constant_int(self, expr: ast.Expr, clause: str) -> int:
        value = self.compiler(Scope([])).compile(expr)(())
        if type(value) is float and value.is_integer():
            value = int(value)
        if type(value) is not int:
            raise SemanticError(f"{clause} must be an integer, got {value!r}")
        return value

    # ------------------------------------------------------------------
    # UPDATE / DELETE
    # ------------------------------------------------------------------
    def plan_table_rows(self, table: TableSchema, where: Optional[ast.Expr]) -> Operator:
        """Rows of ``table`` matching ``where`` (rowid is the last column)."""
        ref = ast.TableRef(table.name)
        source = Source(0, ref, table, table_scope(table, table.name, 0))
        preds = []
        for c in split_conjuncts(where):
            self._check_no_aggregate(c, "WHERE")
            preds.append(Pred(c, source.scope.sources_of(c)))
        return self.access_path(source, preds)

    def explain_lines(self, root: Operator) -> list[str]:
        return root.explain()


def constant_value(expr: ast.Expr, ctx: CompileContext) -> Any:
    """Evaluate an expression that may not reference any column."""
    return ExprCompiler(Scope([]), ctx).compile(expr)(())
