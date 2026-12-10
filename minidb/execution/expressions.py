"""Name resolution (scopes) and compilation of expressions into closures.

Instead of interpreting the AST for every row, each expression is compiled
once into a tree of Python closures ``f(row) -> value``.  Column
references become ``operator.itemgetter`` calls, constants are captured
in the closure, and comparisons against a constant get a specialised
closure.  This is the single most important performance trick of the
executor.
"""

from __future__ import annotations

import math
import operator
from dataclasses import dataclass, field
from typing import Any, Callable, Hashable, Optional, Sequence

from minidb.errors import ExecutionError, SemanticError, TypeMismatchError
from minidb.execution import values as V
from minidb.sql import ast

Row = tuple
Compiled = Callable[[Row], Any]


def _pos(expr: Any) -> str:
    line = getattr(expr, "line", 0)
    if line:
        return f" (line {line}, column {getattr(expr, 'column', 0)})"
    return ""


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------

@dataclass
class ScopeColumn:
    """One column of an operator's output row."""

    table: Optional[str]  # reference name (alias or table name)
    name: str
    hidden: bool = False  # the implicit rowid column
    source: int = 0  # index of the FROM item that produced it


class Scope:
    """Maps column references to positions in a row."""

    def __init__(self, columns: Sequence[ScopeColumn]) -> None:
        self.columns = list(columns)
        self._by_name: dict[str, list[int]] = {}
        for i, col in enumerate(self.columns):
            self._by_name.setdefault(col.name.lower(), []).append(i)

    def __len__(self) -> int:
        return len(self.columns)

    def concat(self, other: "Scope") -> "Scope":
        return Scope(self.columns + other.columns)

    def find(self, table: Optional[str], name: str) -> list[int]:
        candidates = self._by_name.get(name.lower(), [])
        if table is not None:
            t = table.lower()
            candidates = [i for i in candidates if (self.columns[i].table or "").lower() == t]
        visible = [i for i in candidates if not self.columns[i].hidden]
        return visible or candidates

    def resolve(self, ref: ast.ColumnRef) -> int:
        matches = self.find(ref.table, ref.name)
        if not matches:
            if ref.table is not None and not any(
                (c.table or "").lower() == ref.table.lower() for c in self.columns
            ):
                raise SemanticError(f"no such table or alias: {ref.table}{_pos(ref)}")
            raise SemanticError(f"no such column: {ref.display()}{_pos(ref)}")
        if len(matches) > 1:
            raise SemanticError(f"ambiguous column name: {ref.display()}{_pos(ref)}")
        return matches[0]

    def visible(self, table: Optional[str] = None) -> list[int]:
        out = [i for i, c in enumerate(self.columns) if not c.hidden]
        if table is not None:
            t = table.lower()
            out = [i for i in out if (self.columns[i].table or "").lower() == t]
        return out

    def sources_of(self, expr: ast.Expr) -> set[int]:
        """FROM-item indexes referenced by ``expr`` (subqueries excluded)."""
        out: set[int] = set()
        for e in ast.walk(expr):
            if isinstance(e, ast.ColumnRef):
                out.add(self.columns[self.resolve(e)].source)
        return out


# ---------------------------------------------------------------------------
# Compilation context
# ---------------------------------------------------------------------------

@dataclass
class CompileContext:
    """Things expressions need besides the row: parameters and subqueries."""

    params: Sequence[Any] = ()
    #: Callback that plans and fully runs a subquery: returns (ncols, rows).
    run_subquery: Optional[Callable[[ast.Select], tuple[int, list[Row]]]] = None
    used_params: set[int] = field(default_factory=set)


# ---------------------------------------------------------------------------
# Scalar functions
# ---------------------------------------------------------------------------

_ASCII_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def _null_if_any(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any) -> Any:
        for a in args:
            if a is None:
                return None
        return fn(*args)

    return wrapper


def _abs(x: Any) -> Any:
    if type(x) is str:
        raise TypeMismatchError("ABS() of a TEXT value")
    return V.check_int(abs(x)) if type(x) is int else abs(x)


def _round(x: Any, digits: Any = 0) -> Any:
    if type(x) is str or type(digits) is str:
        raise TypeMismatchError("ROUND() of a TEXT value")
    digits = int(digits)
    x = float(x)
    if not math.isfinite(x):
        return x
    scale = 10.0 ** digits
    r = math.floor(abs(x) * scale + 0.5) / scale
    return math.copysign(r, x) if r != 0 else 0.0


def _substr(s: Any, start: Any, length: Any = None) -> Any:
    s = V.to_text(s)
    start = int(start)
    n = len(s)
    if length is None:
        if start > 0:
            return s[start - 1 :]
        if start == 0:
            return s
        return s[max(0, n + start) :]
    length = int(length)
    if start > 0:
        begin = start - 1
    elif start == 0:
        begin = 0
        length -= 1
    else:
        begin = n + start
    if length < 0:
        end = begin
        begin = max(0, begin + length)
        return s[begin:end]
    if begin < 0:
        length += begin
        begin = 0
    return s[begin : begin + max(0, length)]


def _trim(kind: str) -> Callable[..., Any]:
    def fn(s: Any, chars: Any = " ") -> Any:
        s = V.to_text(s)
        chars = V.to_text(chars)
        if kind == "both":
            return s.strip(chars)
        if kind == "left":
            return s.lstrip(chars)
        return s.rstrip(chars)

    return fn


def _scalar_minmax(pick_max: bool) -> Callable[..., Any]:
    def fn(*args: Any) -> Any:
        if any(a is None for a in args):
            return None
        return (max if pick_max else min)(args, key=V.sort_rank)

    return fn


def _coalesce(*args: Any) -> Any:
    for a in args:
        if a is not None:
            return a
    return None


def _nullif(a: Any, b: Any) -> Any:
    return None if V.sql_equal(a, b) == 1 else a


def _instr(s: Any, sub: Any) -> Any:
    return V.to_text(s).find(V.to_text(sub)) + 1


def _length(x: Any) -> Any:
    return len(V.to_text(x))


# name -> (min args, max args (None = unlimited), implementation)
FUNCTIONS: dict[str, tuple[int, Optional[int], Callable[..., Any]]] = {
    "ABS": (1, 1, _null_if_any(_abs)),
    "LENGTH": (1, 1, _null_if_any(_length)),
    "UPPER": (1, 1, _null_if_any(lambda s: V.to_text(s).translate(_ASCII_UPPER))),
    "LOWER": (1, 1, _null_if_any(lambda s: V.to_text(s).translate(_ASCII_LOWER))),
    "COALESCE": (2, None, _coalesce),
    "IFNULL": (2, 2, _coalesce),
    "NULLIF": (2, 2, _nullif),
    "SUBSTR": (2, 3, _null_if_any(_substr)),
    "SUBSTRING": (2, 3, _null_if_any(_substr)),
    "ROUND": (1, 2, _null_if_any(_round)),
    "TRIM": (1, 2, _null_if_any(_trim("both"))),
    "LTRIM": (1, 2, _null_if_any(_trim("left"))),
    "RTRIM": (1, 2, _null_if_any(_trim("right"))),
    "REPLACE": (3, 3, _null_if_any(lambda s, a, b: V.to_text(s).replace(V.to_text(a), V.to_text(b)) if V.to_text(a) else V.to_text(s))),
    "INSTR": (2, 2, _null_if_any(_instr)),
    "TYPEOF": (1, 1, V.type_name),
    "MIN": (2, None, _scalar_minmax(False)),
    "MAX": (2, None, _scalar_minmax(True)),
}


# ---------------------------------------------------------------------------
# The compiler
# ---------------------------------------------------------------------------

class ExprCompiler:
    """Compile AST expressions against a :class:`Scope`.

    ``agg_map`` switches the compiler to *post-aggregation* mode: the row
    is then the output of a HashAggregate and every column reference must
    be covered by a GROUP BY expression or sit inside an aggregate.
    """

    def __init__(
        self,
        scope: Scope,
        ctx: CompileContext,
        agg_map: Optional[dict[Hashable, int]] = None,
        input_scope: Optional[Scope] = None,
    ) -> None:
        self.scope = scope
        self.ctx = ctx
        self.agg_map = agg_map
        # In aggregate mode, keys are computed against the pre-aggregation scope.
        self.input_scope = input_scope or scope

    def key_of(self, expr: ast.Expr) -> Hashable:
        """Resolution-aware identity of an expression (``a`` == ``t.a``)."""
        if isinstance(expr, ast.ColumnRef):
            return ("col", self.input_scope.resolve(expr))
        return expr

    # ------------------------------------------------------------------
    def compile(self, expr: ast.Expr) -> Compiled:
        if self.agg_map is not None:
            slot = self.agg_map.get(self.key_of(expr)) if not isinstance(expr, ast.Literal) else None
            if slot is not None:
                return operator.itemgetter(slot)
            if isinstance(expr, ast.ColumnRef):
                raise SemanticError(
                    f"column {expr.display()} must appear in the GROUP BY clause "
                    f"or be used in an aggregate function{_pos(expr)}"
                )
        method = getattr(self, "_c_" + type(expr).__name__, None)
        if method is None:
            raise SemanticError(f"unsupported expression: {type(expr).__name__}")
        return method(expr)

    def is_constant(self, expr: ast.Expr) -> bool:
        return isinstance(expr, (ast.Literal, ast.Param))

    def constant_value(self, expr: ast.Expr) -> Any:
        return self.compile(expr)(())

    # --- leaves --------------------------------------------------------
    def _c_Literal(self, e: ast.Literal) -> Compiled:
        v = e.value
        return lambda row: v

    def _c_Param(self, e: ast.Param) -> Compiled:
        if e.index >= len(self.ctx.params):
            raise ExecutionError(f"missing value for parameter {e.index + 1}")
        self.ctx.used_params.add(e.index)
        v = self.ctx.params[e.index]
        if type(v) is bool:
            v = int(v)
        elif type(v) is float and v != v:
            v = None
        elif v is not None and type(v) not in (int, float, str):
            raise ExecutionError(f"unsupported parameter type {type(v).__name__}")
        return lambda row: v

    def _c_ColumnRef(self, e: ast.ColumnRef) -> Compiled:
        return operator.itemgetter(self.scope.resolve(e))

    def _c_Star(self, e: ast.Star) -> Compiled:
        raise SemanticError("* is only allowed in a select list or COUNT(*)")

    # --- operators -----------------------------------------------------
    def _c_Unary(self, e: ast.Unary) -> Compiled:
        f = self.compile(e.operand)
        if e.op == "NOT":
            def not_(row: Row) -> Any:
                t = V.truth(f(row))
                return None if t is None else (0 if t else 1)
            return not_
        if e.op == "-":
            return lambda row: V.negate(f(row))

        def plus(row: Row) -> Any:
            v = f(row)
            if type(v) is str:
                raise TypeMismatchError("unary + applied to TEXT")
            return v
        return plus

    def _c_Binary(self, e: ast.Binary) -> Compiled:
        op = e.op
        lf = self.compile(e.left)
        rf = self.compile(e.right)
        truth = V.truth
        if op == "AND":
            def and_(row: Row) -> Any:
                a = truth(lf(row))
                if a is False:
                    return 0
                b = truth(rf(row))
                if b is False:
                    return 0
                if a is None or b is None:
                    return None
                return 1
            return and_
        if op == "OR":
            def or_(row: Row) -> Any:
                a = truth(lf(row))
                if a is True:
                    return 1
                b = truth(rf(row))
                if b is True:
                    return 1
                if a is None or b is None:
                    return None
                return 0
            return or_
        if op == "IS":
            return lambda row: V.is_same(lf(row), rf(row))
        if op == "ISNOT":
            return lambda row: 1 - V.is_same(lf(row), rf(row))
        if op in V.COMPARISONS:
            cmp = V.COMPARISONS[op]
            if self.is_constant(e.right):
                c = rf(())
                if c is None:
                    return lambda row: None
                return lambda row: cmp(lf(row), c)
            return lambda row: cmp(lf(row), rf(row))
        fn = V.ARITHMETIC.get(op)
        if fn is None:
            raise SemanticError(f"unknown operator {op}")
        return lambda row: fn(lf(row), rf(row))

    def _c_Between(self, e: ast.Between) -> Compiled:
        f, lo, hi = self.compile(e.expr), self.compile(e.low), self.compile(e.high)
        ge, le = V.COMPARISONS[">="], V.COMPARISONS["<="]
        negated = e.negated

        def between(row: Row) -> Any:
            v = f(row)
            a = ge(v, lo(row))
            if a == 0:
                return 1 if negated else 0
            b = le(v, hi(row))
            if b == 0:
                return 1 if negated else 0
            if a is None or b is None:
                return None
            return 0 if negated else 1
        return between

    def _c_Like(self, e: ast.Like) -> Compiled:
        f, p = self.compile(e.expr), self.compile(e.pattern)
        if e.negated:
            def not_like(row: Row) -> Any:
                r = V.like(f(row), p(row))
                return None if r is None else 1 - r
            return not_like
        return lambda row: V.like(f(row), p(row))

    def _c_IsNull(self, e: ast.IsNull) -> Compiled:
        f = self.compile(e.expr)
        if e.negated:
            return lambda row: 0 if f(row) is None else 1
        return lambda row: 1 if f(row) is None else 0

    @staticmethod
    def _membership(negated: bool) -> Callable[[Any, Any, bool, bool], Any]:
        def result(v: Any, found: bool, has_null: bool, empty: bool) -> Any:
            if empty:
                return 1 if negated else 0
            if v is None:
                return None
            if found:
                return 0 if negated else 1
            if has_null:
                return None
            return 1 if negated else 0
        return result  # type: ignore[return-value]

    def _c_InList(self, e: ast.InList) -> Compiled:
        f = self.compile(e.expr)
        result = self._membership(e.negated)
        if not e.items:
            return lambda row: result(None, False, False, True)
        if all(self.is_constant(i) for i in e.items):
            consts = [self.compile(i)(()) for i in e.items]
            has_null = any(c is None for c in consts)
            nums = frozenset(c for c in consts if c is not None and type(c) is not str)
            texts = frozenset(c for c in consts if type(c) is str)

            def in_const(row: Row) -> Any:
                v = f(row)
                if v is None:
                    return result(None, False, has_null, False)
                found = (v in texts) if type(v) is str else (v in nums)
                return result(v, found, has_null, False)
            return in_const
        items = [self.compile(i) for i in e.items]
        eq = V.COMPARISONS["="]

        def in_list(row: Row) -> Any:
            v = f(row)
            if v is None:
                return None
            has_null = False
            for item in items:
                r = eq(v, item(row))
                if r == 1:
                    return result(v, True, False, False)
                if r is None:
                    has_null = True
            return result(v, False, has_null, False)
        return in_list

    def _subquery_rows(self, query: ast.Select) -> Callable[[], tuple[int, list[Row]]]:
        if self.ctx.run_subquery is None:
            raise SemanticError("subqueries are not allowed here")
        runner = self.ctx.run_subquery
        cache: list[tuple[int, list[Row]]] = []

        def get() -> tuple[int, list[Row]]:
            if not cache:
                cache.append(runner(query))
            return cache[0]
        return get

    def _c_InSubquery(self, e: ast.InSubquery) -> Compiled:
        f = self.compile(e.expr)
        get = self._subquery_rows(e.query)
        result = self._membership(e.negated)
        state: list[Any] = []

        def materialize() -> tuple[frozenset, frozenset, bool, bool]:
            if not state:
                ncols, rows = get()
                if ncols != 1:
                    raise SemanticError(f"subquery in IN must return one column, not {ncols}")
                vals = [r[0] for r in rows]
                state.append((
                    frozenset(v for v in vals if v is not None and type(v) is not str),
                    frozenset(v for v in vals if type(v) is str),
                    any(v is None for v in vals),
                    not vals,
                ))
            return state[0]

        def in_sub(row: Row) -> Any:
            nums, texts, has_null, empty = materialize()
            v = f(row)
            if empty:
                return result(v, False, False, True)
            if v is None:
                return None
            found = (v in texts) if type(v) is str else (v in nums)
            return result(v, found, has_null, False)
        return in_sub

    def _c_ScalarSubquery(self, e: ast.ScalarSubquery) -> Compiled:
        get = self._subquery_rows(e.query)

        def scalar(row: Row) -> Any:
            ncols, rows = get()
            if ncols != 1:
                raise SemanticError(f"scalar subquery must return one column, not {ncols}")
            return rows[0][0] if rows else None
        return scalar

    def _c_Exists(self, e: ast.Exists) -> Compiled:
        get = self._subquery_rows(e.query)
        negated = e.negated
        return lambda row: (0 if get()[1] else 1) if negated else (1 if get()[1] else 0)

    def _c_Case(self, e: ast.Case) -> Compiled:
        whens = [(self.compile(c), self.compile(r)) for c, r in e.whens]
        default = self.compile(e.default) if e.default is not None else (lambda row: None)
        truth = V.truth
        if e.operand is not None:
            base = self.compile(e.operand)
            eq = V.COMPARISONS["="]

            def simple_case(row: Row) -> Any:
                v = base(row)
                for cond, res in whens:
                    if eq(v, cond(row)) == 1:
                        return res(row)
                return default(row)
            return simple_case

        def searched_case(row: Row) -> Any:
            for cond, res in whens:
                if truth(cond(row)) is True:
                    return res(row)
            return default(row)
        return searched_case

    def _c_Cast(self, e: ast.Cast) -> Compiled:
        f = self.compile(e.expr)
        target = e.type_name
        V.cast(None, target)  # validates the type name early
        return lambda row: V.cast(f(row), target)

    def _c_FuncCall(self, e: ast.FuncCall) -> Compiled:
        if ast.is_aggregate(e):
            raise SemanticError(f"misuse of aggregate function {e.name}(){_pos(e)}")
        spec = FUNCTIONS.get(e.name)
        if spec is None:
            raise SemanticError(f"no such function: {e.name}{_pos(e)}")
        lo, hi, fn = spec
        n = len(e.args)
        if n < lo or (hi is not None and n > hi) or e.distinct:
            raise SemanticError(f"wrong number of arguments to function {e.name}(){_pos(e)}")
        args = [self.compile(a) for a in e.args]
        if n == 1:
            a0 = args[0]
            return lambda row: fn(a0(row))
        return lambda row: fn(*[a(row) for a in args])


def predicate(f: Compiled) -> Callable[[Row], bool]:
    """Wrap a compiled expression for use in WHERE: only TRUE passes."""
    truth = V.truth

    def test(row: Row) -> bool:
        return truth(f(row)) is True
    return test
