"""Abstract syntax tree produced by the parser.

All nodes are frozen dataclasses: they are immutable and hashable, and two
structurally equal expressions compare equal (source positions are
excluded from comparisons).  The planner relies on this to match, for
example, a ``SELECT`` expression against a ``GROUP BY`` expression.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional, Union


# ---------------------------------------------------------------------------
# Expressions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Expr:
    """Base class of expression nodes."""


@dataclass(frozen=True)
class Literal(Expr):
    value: Any


@dataclass(frozen=True)
class Param(Expr):
    """A ``?`` placeholder; ``index`` is 0-based."""

    index: int


@dataclass(frozen=True)
class ColumnRef(Expr):
    table: Optional[str]
    name: str
    line: int = field(default=0, compare=False)
    column: int = field(default=0, compare=False)

    def display(self) -> str:
        return f"{self.table}.{self.name}" if self.table else self.name


@dataclass(frozen=True)
class Star(Expr):
    """``*`` or ``t.*`` in a select list."""

    table: Optional[str] = None


@dataclass(frozen=True)
class Unary(Expr):
    op: str  # '-', '+', 'NOT'
    operand: Expr


@dataclass(frozen=True)
class Binary(Expr):
    op: str  # + - * / % || = != < <= > >= AND OR IS ISNOT
    left: Expr
    right: Expr


@dataclass(frozen=True)
class FuncCall(Expr):
    name: str  # upper case
    args: tuple[Expr, ...]
    distinct: bool = False
    star: bool = False  # COUNT(*)
    line: int = field(default=0, compare=False)
    column: int = field(default=0, compare=False)


@dataclass(frozen=True)
class InList(Expr):
    expr: Expr
    items: tuple[Expr, ...]
    negated: bool = False


@dataclass(frozen=True)
class InSubquery(Expr):
    expr: Expr
    query: "Select"
    negated: bool = False


@dataclass(frozen=True)
class Between(Expr):
    expr: Expr
    low: Expr
    high: Expr
    negated: bool = False


@dataclass(frozen=True)
class Like(Expr):
    expr: Expr
    pattern: Expr
    negated: bool = False


@dataclass(frozen=True)
class IsNull(Expr):
    expr: Expr
    negated: bool = False


@dataclass(frozen=True)
class ScalarSubquery(Expr):
    query: "Select"


@dataclass(frozen=True)
class Exists(Expr):
    query: "Select"
    negated: bool = False


@dataclass(frozen=True)
class Case(Expr):
    operand: Optional[Expr]
    whens: tuple[tuple[Expr, Expr], ...]
    default: Optional[Expr]


@dataclass(frozen=True)
class Cast(Expr):
    expr: Expr
    type_name: str


AGGREGATE_FUNCTIONS = frozenset({"COUNT", "SUM", "AVG", "MIN", "MAX", "TOTAL"})


def is_aggregate(expr: Expr) -> bool:
    """True if ``expr`` is an aggregate function call (COUNT, SUM, ...)."""
    if not isinstance(expr, FuncCall) or expr.name not in AGGREGATE_FUNCTIONS:
        return False
    # MIN/MAX with two or more arguments are the scalar variants.
    return not (expr.name in ("MIN", "MAX") and len(expr.args) > 1)


def walk(expr: Expr):
    """Yield ``expr`` and all of its sub-expressions (not entering subqueries)."""
    stack = [expr]
    while stack:
        e = stack.pop()
        yield e
        if isinstance(e, Unary):
            stack.append(e.operand)
        elif isinstance(e, Binary):
            stack.extend((e.left, e.right))
        elif isinstance(e, FuncCall):
            stack.extend(e.args)
        elif isinstance(e, InList):
            stack.append(e.expr)
            stack.extend(e.items)
        elif isinstance(e, InSubquery):
            stack.append(e.expr)
        elif isinstance(e, Between):
            stack.extend((e.expr, e.low, e.high))
        elif isinstance(e, Like):
            stack.extend((e.expr, e.pattern))
        elif isinstance(e, IsNull):
            stack.append(e.expr)
        elif isinstance(e, Case):
            if e.operand is not None:
                stack.append(e.operand)
            for cond, res in e.whens:
                stack.extend((cond, res))
            if e.default is not None:
                stack.append(e.default)
        elif isinstance(e, Cast):
            stack.append(e.expr)


def contains_aggregate(expr: Expr) -> bool:
    return any(is_aggregate(e) for e in walk(expr))


# ---------------------------------------------------------------------------
# SELECT
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SelectItem:
    expr: Expr
    alias: Optional[str] = None
    text: str = field(default="", compare=False)  # source text, used as column name


@dataclass(frozen=True)
class TableRef:
    name: str
    alias: Optional[str] = None
    line: int = field(default=0, compare=False)
    column: int = field(default=0, compare=False)

    @property
    def ref_name(self) -> str:
        return self.alias or self.name


@dataclass(frozen=True)
class Join:
    left: "FromItem"
    right: "FromItem"
    kind: str  # 'INNER', 'LEFT', 'CROSS'
    on: Optional[Expr] = None


FromItem = Union[TableRef, Join]


@dataclass(frozen=True)
class OrderItem:
    expr: Expr
    desc: bool = False


@dataclass(frozen=True)
class Select:
    items: tuple[SelectItem, ...]
    from_: Optional[FromItem] = None
    where: Optional[Expr] = None
    group_by: tuple[Expr, ...] = ()
    having: Optional[Expr] = None
    order_by: tuple[OrderItem, ...] = ()
    limit: Optional[Expr] = None
    offset: Optional[Expr] = None
    distinct: bool = False


# ---------------------------------------------------------------------------
# Other statements
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ColumnDef:
    name: str
    type_name: Optional[str]
    not_null: bool = False
    primary_key: bool = False
    unique: bool = False
    default: Optional[Expr] = None


@dataclass(frozen=True)
class CreateTable:
    name: str
    columns: tuple[ColumnDef, ...]
    primary_key: tuple[str, ...] = ()
    uniques: tuple[tuple[str, ...], ...] = ()
    if_not_exists: bool = False


@dataclass(frozen=True)
class DropTable:
    name: str
    if_exists: bool = False


@dataclass(frozen=True)
class CreateIndex:
    name: str
    table: str
    columns: tuple[str, ...]
    unique: bool = False
    if_not_exists: bool = False


@dataclass(frozen=True)
class DropIndex:
    name: str
    if_exists: bool = False


@dataclass(frozen=True)
class Insert:
    table: str
    columns: Optional[tuple[str, ...]]
    rows: Optional[tuple[tuple[Expr, ...], ...]] = None
    query: Optional[Select] = None


@dataclass(frozen=True)
class Update:
    table: str
    assignments: tuple[tuple[str, Expr], ...]
    where: Optional[Expr] = None


@dataclass(frozen=True)
class Delete:
    table: str
    where: Optional[Expr] = None


@dataclass(frozen=True)
class Begin:
    pass


@dataclass(frozen=True)
class Commit:
    pass


@dataclass(frozen=True)
class Rollback:
    pass


@dataclass(frozen=True)
class Explain:
    statement: "Statement"


@dataclass(frozen=True)
class Analyze:
    table: Optional[str] = None


Statement = Union[
    Select, CreateTable, DropTable, CreateIndex, DropIndex, Insert, Update, Delete,
    Begin, Commit, Rollback, Explain, Analyze,
]
