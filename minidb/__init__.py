"""MiniDB: a small SQLite-like relational database engine in pure Python.

Quick start::

    import minidb

    with minidb.connect("example.db") as db:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
        db.execute("INSERT INTO t (name) VALUES ('hello')")
        print(db.execute("SELECT * FROM t").rows)
"""

from minidb.database import Database, Result, connect
from minidb.errors import (
    ConstraintError,
    CorruptionError,
    DatabaseLockedError,
    ExecutionError,
    MiniDBError,
    SemanticError,
    SQLSyntaxError,
    TransactionError,
    TypeMismatchError,
)

__version__ = "0.1.0"

__all__ = [
    "Database",
    "Result",
    "connect",
    "MiniDBError",
    "SQLSyntaxError",
    "SemanticError",
    "ConstraintError",
    "TypeMismatchError",
    "ExecutionError",
    "TransactionError",
    "CorruptionError",
    "DatabaseLockedError",
]
