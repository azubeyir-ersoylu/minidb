"""Render result sets as aligned text tables."""

from __future__ import annotations

from typing import Any, Sequence


def format_value(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, float):
        return repr(v)
    return str(v)


def format_table(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Box-drawn table with numbers right-aligned and text left-aligned.

    ::

        +----+-------+
        | id | name  |
        +----+-------+
        |  1 | Ada   |
        +----+-------+
    """
    cells = [[format_value(v) for v in row] for row in rows]
    widths = [len(c) for c in columns]
    for row in cells:
        for i, text in enumerate(row):
            widths[i] = max(widths[i], len(text))
    numeric = [
        all(isinstance(r[i], (int, float)) or r[i] is None for r in rows) and any(r[i] is not None for r in rows)
        for i in range(len(columns))
    ]
    border = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
    lines = [border, "| " + " | ".join(c.ljust(w) for c, w in zip(columns, widths)) + " |", border]
    for row in cells:
        parts = [(text.rjust(w) if numeric[i] else text.ljust(w)) for i, (text, w) in enumerate(zip(row, widths))]
        lines.append("| " + " | ".join(parts) + " |")
    if cells:
        lines.append(border)
    return "\n".join(lines)


def row_count_line(n: int) -> str:
    return f"({n} row{'s' if n != 1 else ''})"
