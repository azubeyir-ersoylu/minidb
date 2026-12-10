"""Aggregate function accumulators (SQLite semantics).

* COUNT(*) counts rows; COUNT(x) counts non-NULL values; empty set -> 0.
* SUM / MIN / MAX / AVG skip NULLs and return NULL for an empty set.
* SUM of integers is an integer (64-bit overflow raises), otherwise REAL.
* AVG always returns REAL.  TOTAL is SUM that returns 0.0 for an empty set.
* ``DISTINCT`` aggregates feed every distinct non-NULL value once.
"""

from __future__ import annotations

import math
from typing import Any, Callable, Optional

from minidb.errors import SemanticError, TypeMismatchError
from minidb.execution import values as V


class Accumulator:
    """State of one aggregate for one group."""

    __slots__ = ()

    def add(self, v: Any) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def result(self) -> Any:  # pragma: no cover - interface
        raise NotImplementedError


class CountStar(Accumulator):
    __slots__ = ("n",)

    def __init__(self) -> None:
        self.n = 0

    def add(self, v: Any) -> None:
        self.n += 1

    def result(self) -> Any:
        return self.n


class Count(Accumulator):
    __slots__ = ("n",)

    def __init__(self) -> None:
        self.n = 0

    def add(self, v: Any) -> None:
        if v is not None:
            self.n += 1

    def result(self) -> Any:
        return self.n


class Sum(Accumulator):
    __slots__ = ("int_sum", "float_sum", "is_float", "seen", "compensation")

    def __init__(self) -> None:
        self.int_sum = 0
        self.float_sum = 0.0
        self.compensation = 0.0
        self.is_float = False
        self.seen = False

    def add(self, v: Any) -> None:
        if v is None:
            return
        if type(v) is str:
            raise TypeMismatchError("cannot SUM/AVG a TEXT value")
        self.seen = True
        if type(v) is float:
            if not self.is_float:
                self.is_float = True
                self.float_sum = float(self.int_sum)
                self.compensation = 0.0
            self._add_float(v)
        elif self.is_float:
            self._add_float(float(v))
        else:
            self.int_sum = V.check_int(self.int_sum + v)

    def _add_float(self, x: float) -> None:
        # Kahan-Babuska (Neumaier) summation keeps REAL sums accurate.
        t = self.float_sum + x
        if math.isfinite(t):
            if abs(self.float_sum) >= abs(x):
                self.compensation += (self.float_sum - t) + x
            else:
                self.compensation += (x - t) + self.float_sum
        self.float_sum = t

    def total(self) -> Any:
        if self.is_float:
            return self.float_sum + self.compensation
        return self.int_sum

    def result(self) -> Any:
        return self.total() if self.seen else None


class Total(Sum):
    """Like SUM but always REAL (never overflows) and 0.0 for an empty set."""

    __slots__ = ()

    def __init__(self) -> None:
        super().__init__()
        self.is_float = True

    def result(self) -> Any:
        return float(self.total()) if self.seen else 0.0


class Avg(Accumulator):
    __slots__ = ("sum", "n")

    def __init__(self) -> None:
        self.sum = Sum()
        self.n = 0

    def add(self, v: Any) -> None:
        if v is None:
            return
        self.sum.add(v)
        self.n += 1

    def result(self) -> Any:
        if not self.n:
            return None
        total = self.sum.total()
        if type(total) is int:
            return total / self.n
        return total / self.n


class Min(Accumulator):
    __slots__ = ("best", "key")

    def __init__(self) -> None:
        self.best: Any = None
        self.key: Any = None

    def add(self, v: Any) -> None:
        if v is None:
            return
        k = V.sort_rank(v)
        if self.key is None or k < self.key:
            self.best, self.key = v, k

    def result(self) -> Any:
        return self.best


class Max(Min):
    __slots__ = ()

    def add(self, v: Any) -> None:
        if v is None:
            return
        k = V.sort_rank(v)
        if self.key is None or k > self.key:
            self.best, self.key = v, k


class Distinct(Accumulator):
    """Wraps another accumulator and feeds it each distinct value once."""

    __slots__ = ("inner", "seen")

    def __init__(self, inner: Accumulator) -> None:
        self.inner = inner
        self.seen: set[Any] = set()

    def add(self, v: Any) -> None:
        if v is None or v in self.seen:
            return
        self.seen.add(v)
        self.inner.add(v)

    def result(self) -> Any:
        return self.inner.result()


_FACTORIES: dict[str, Callable[[], Accumulator]] = {
    "COUNT": Count,
    "SUM": Sum,
    "TOTAL": Total,
    "AVG": Avg,
    "MIN": Min,
    "MAX": Max,
}


def accumulator_factory(name: str, star: bool, distinct: bool, nargs: int) -> Callable[[], Accumulator]:
    """Return a zero-argument constructor for the requested aggregate."""
    if star:
        return CountStar
    factory: Optional[Callable[[], Accumulator]] = _FACTORIES.get(name)
    if factory is None:
        raise SemanticError(f"no such aggregate function: {name}")
    if nargs != 1:
        raise SemanticError(f"wrong number of arguments to function {name}()")
    if distinct:
        inner = factory
        return lambda: Distinct(inner())
    return factory
