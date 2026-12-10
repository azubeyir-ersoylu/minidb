"""SQL value semantics: three-valued logic, comparison, arithmetic, LIKE, casts.

Runtime values are plain Python objects: ``None`` (NULL), ``int``
(INTEGER and BOOLEAN), ``float`` (REAL) and ``str`` (TEXT).  Boolean
results are the integers ``1``/``0`` (or ``None`` for unknown), like
SQLite.

Ordering follows SQLite: ``NULL < numbers < TEXT``; INTEGER and REAL are
compared numerically; TEXT is compared by code point (binary collation).
"""

from __future__ import annotations

import math
import operator
import re
from functools import lru_cache
from typing import Any, Callable

from minidb.constants import INT64_MAX, INT64_MIN
from minidb.errors import ExecutionError, TypeMismatchError

Value = Any

_NUMERIC_PREFIX = re.compile(r"^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")
_INT_PREFIX = re.compile(r"^\s*([+-]?\d+)")


def type_name(v: Value) -> str:
    """SQL type name of a runtime value (``typeof()``)."""
    if v is None:
        return "null"
    if type(v) is str:
        return "text"
    if type(v) is float:
        return "real"
    return "integer"


def check_int(v: int) -> int:
    """Raise on 64-bit integer overflow, otherwise return ``v``."""
    if v > INT64_MAX or v < INT64_MIN:
        raise ExecutionError("integer overflow")
    return v


def text_to_number(s: str) -> int | float:
    """SQLite style numeric conversion of TEXT (longest numeric prefix, else 0)."""
    m = _NUMERIC_PREFIX.match(s)
    if not m:
        return 0
    text = m.group(1)
    if re.fullmatch(r"[+-]?\d+", text):
        n = int(text)
        return n if INT64_MIN <= n <= INT64_MAX else float(n)
    return float(text)


# ---------------------------------------------------------------------------
# Truth values
# ---------------------------------------------------------------------------

def truth(v: Value) -> bool | None:
    """Three-valued truth of a value: ``None`` for NULL (unknown)."""
    if v is None:
        return None
    if type(v) is str:
        return text_to_number(v) != 0
    return v != 0


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def _make_comparison(pyop: Callable[[Any, Any], bool]) -> Callable[[Value, Value], int | None]:
    def compare(a: Value, b: Value) -> int | None:
        if a is None or b is None:
            return None
        ta = type(a)
        tb = type(b)
        if ta is tb or (ta is not str and tb is not str):
            return 1 if pyop(a, b) else 0
        # Different classes: every number sorts before every string.
        return 1 if pyop(ta is str, tb is str) else 0

    return compare


COMPARISONS: dict[str, Callable[[Value, Value], int | None]] = {
    "=": _make_comparison(operator.eq),
    "!=": _make_comparison(operator.ne),
    "<": _make_comparison(operator.lt),
    "<=": _make_comparison(operator.le),
    ">": _make_comparison(operator.gt),
    ">=": _make_comparison(operator.ge),
}


def sql_equal(a: Value, b: Value) -> int | None:
    return COMPARISONS["="](a, b)


def is_same(a: Value, b: Value) -> int:
    """``a IS b`` (NULL-safe equality)."""
    if a is None or b is None:
        return 1 if a is None and b is None else 0
    return 1 if COMPARISONS["="](a, b) else 0


def sort_rank(v: Value) -> tuple[int, Any]:
    """Python sort key implementing the SQL total order."""
    if v is None:
        return (0, 0)
    if type(v) is str:
        return (2, v)
    return (1, v)


# ---------------------------------------------------------------------------
# Arithmetic
# ---------------------------------------------------------------------------

def _numeric(op: str, v: Value) -> int | float:
    if type(v) is str:
        raise TypeMismatchError(f"cannot apply operator {op} to TEXT value {v!r}")
    return v


def add(a: Value, b: Value) -> Value:
    if a is None or b is None:
        return None
    r = _numeric("+", a) + _numeric("+", b)
    return check_int(r) if type(r) is int else r


def sub(a: Value, b: Value) -> Value:
    if a is None or b is None:
        return None
    r = _numeric("-", a) - _numeric("-", b)
    return check_int(r) if type(r) is int else r


def mul(a: Value, b: Value) -> Value:
    if a is None or b is None:
        return None
    r = _numeric("*", a) * _numeric("*", b)
    return check_int(r) if type(r) is int else r


def div(a: Value, b: Value) -> Value:
    """Division: NULL on division by zero, truncating for two integers."""
    if a is None or b is None:
        return None
    a = _numeric("/", a)
    b = _numeric("/", b)
    if b == 0:
        return None
    if type(a) is int and type(b) is int:
        q = abs(a) // abs(b)
        return check_int(q if (a >= 0) == (b >= 0) else -q)
    return a / b


def mod(a: Value, b: Value) -> Value:
    """Remainder with the sign of the dividend (C semantics), NULL for ``x % 0``."""
    if a is None or b is None:
        return None
    a = _numeric("%", a)
    b = _numeric("%", b)
    is_real = type(a) is float or type(b) is float
    if is_real and not (math.isfinite(a) and math.isfinite(b)):
        return None
    # Like SQLite, REAL operands are truncated to integers first.
    ia = int(a) if type(a) is float else a
    ib = int(b) if type(b) is float else b
    if ib == 0:
        return None
    r = abs(ia) % abs(ib)
    r = -r if ia < 0 else r
    return float(r) if is_real else r


def negate(a: Value) -> Value:
    if a is None:
        return None
    a = _numeric("-", a)
    return check_int(-a) if type(a) is int else -a


def to_text(v: Value) -> str | None:
    """TEXT rendering of a value (used by ``||`` and CAST)."""
    if v is None:
        return None
    if type(v) is str:
        return v
    if type(v) is float:
        if v == math.floor(v) and abs(v) < 1e15:
            return f"{v:.1f}"
        return repr(v)
    return str(v)


def concat(a: Value, b: Value) -> Value:
    if a is None or b is None:
        return None
    return to_text(a) + to_text(b)  # type: ignore[operator]


ARITHMETIC: dict[str, Callable[[Value, Value], Value]] = {
    "+": add,
    "-": sub,
    "*": mul,
    "/": div,
    "%": mod,
    "||": concat,
}


# ---------------------------------------------------------------------------
# LIKE
# ---------------------------------------------------------------------------

@lru_cache(maxsize=256)
def like_regex(pattern: str) -> re.Pattern[str]:
    """Translate a LIKE pattern (``%`` and ``_``) to a compiled regex.

    Matching is case-insensitive for ASCII letters only, like SQLite.
    """
    parts = []
    for ch in pattern:
        if ch == "%":
            parts.append(".*")
        elif ch == "_":
            parts.append(".")
        else:
            parts.append(re.escape(ch))
    return re.compile("".join(parts), re.IGNORECASE | re.ASCII | re.DOTALL)


def like(value: Value, pattern: Value) -> int | None:
    if value is None or pattern is None:
        return None
    return 1 if like_regex(to_text(pattern)).fullmatch(to_text(value)) else 0  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# CAST
# ---------------------------------------------------------------------------

def cast(v: Value, type_name_: str) -> Value:
    """``CAST(v AS type)`` with SQLite-like conversions."""
    from minidb.catalog.schema import ANY, BOOLEAN, INTEGER, REAL, TEXT, normalize_type

    target = normalize_type(type_name_)
    if v is None or target == ANY:
        return v
    if target in (INTEGER, BOOLEAN):
        if type(v) is str:
            m = _INT_PREFIX.match(v)
            n = int(m.group(1)) if m else 0
            if not m:
                num = text_to_number(v)
                n = int(num)
            return max(INT64_MIN, min(INT64_MAX, n))
        if type(v) is float:
            if math.isnan(v):
                return 0
            if v >= 9.223372036854775807e18:
                return INT64_MAX
            if v <= -9.223372036854775808e18:
                return INT64_MIN
            return int(v)
        return v
    if target == REAL:
        if type(v) is str:
            return float(text_to_number(v))
        return float(v)
    if target == TEXT:
        return to_text(v)
    return v
