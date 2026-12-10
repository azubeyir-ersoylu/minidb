"""Render AST expressions back to SQL text (used by EXPLAIN and messages)."""

from __future__ import annotations

from minidb.sql import ast


def _lit(v: object) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, str):
        return "'" + v.replace("'", "''") + "'"
    return repr(v)


def format_expr(e: ast.Expr) -> str:
    """Return a readable, fully parenthesized-where-needed SQL string."""
    if isinstance(e, ast.Literal):
        return _lit(e.value)
    if isinstance(e, ast.Param):
        return "?"
    if isinstance(e, ast.ColumnRef):
        return e.display()
    if isinstance(e, ast.Star):
        return f"{e.table}.*" if e.table else "*"
    if isinstance(e, ast.Unary):
        if e.op == "NOT":
            return f"NOT {format_expr(e.operand)}"
        return f"{e.op}{format_expr(e.operand)}"
    if isinstance(e, ast.Binary):
        op = {"ISNOT": "IS NOT"}.get(e.op, e.op)
        left = format_expr(e.left)
        right = format_expr(e.right)
        if isinstance(e.left, ast.Binary) and e.left.op in ("AND", "OR") and e.op != e.left.op:
            left = f"({left})"
        if isinstance(e.right, ast.Binary) and e.right.op in ("AND", "OR") and e.op != e.right.op:
            right = f"({right})"
        return f"{left} {op} {right}"
    if isinstance(e, ast.FuncCall):
        if e.star:
            return f"{e.name}(*)"
        inner = ", ".join(format_expr(a) for a in e.args)
        return f"{e.name}({'DISTINCT ' if e.distinct else ''}{inner})"
    if isinstance(e, ast.InList):
        items = ", ".join(format_expr(i) for i in e.items)
        return f"{format_expr(e.expr)} {'NOT ' if e.negated else ''}IN ({items})"
    if isinstance(e, ast.InSubquery):
        return f"{format_expr(e.expr)} {'NOT ' if e.negated else ''}IN (subquery)"
    if isinstance(e, ast.Between):
        return (f"{format_expr(e.expr)} {'NOT ' if e.negated else ''}BETWEEN "
                f"{format_expr(e.low)} AND {format_expr(e.high)}")
    if isinstance(e, ast.Like):
        return f"{format_expr(e.expr)} {'NOT ' if e.negated else ''}LIKE {format_expr(e.pattern)}"
    if isinstance(e, ast.IsNull):
        return f"{format_expr(e.expr)} IS {'NOT ' if e.negated else ''}NULL"
    if isinstance(e, ast.ScalarSubquery):
        return "(subquery)"
    if isinstance(e, ast.Exists):
        return f"{'NOT ' if e.negated else ''}EXISTS (subquery)"
    if isinstance(e, ast.Case):
        parts = ["CASE"]
        if e.operand is not None:
            parts.append(format_expr(e.operand))
        for cond, res in e.whens:
            parts.append(f"WHEN {format_expr(cond)} THEN {format_expr(res)}")
        if e.default is not None:
            parts.append(f"ELSE {format_expr(e.default)}")
        parts.append("END")
        return " ".join(parts)
    if isinstance(e, ast.Cast):
        return f"CAST({format_expr(e.expr)} AS {e.type_name})"
    return repr(e)
