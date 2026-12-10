"""Exception hierarchy used throughout MiniDB."""

from __future__ import annotations


class MiniDBError(Exception):
    """Base class for every error raised by MiniDB."""


class StorageError(MiniDBError):
    """Low level I/O or file format problem."""


class CorruptionError(StorageError):
    """A page or log record failed validation (bad checksum, bad magic...)."""


class DatabaseLockedError(MiniDBError):
    """Another process (or handle) already has the database open."""


class SQLSyntaxError(MiniDBError):
    """The SQL text could not be tokenized or parsed.

    Attributes:
        line: 1-based line of the offending token.
        column: 1-based column of the offending token.
    """

    def __init__(self, message: str, line: int, column: int) -> None:
        super().__init__(f"{message} (line {line}, column {column})")
        self.line = line
        self.column = column


class SemanticError(MiniDBError):
    """The SQL is well formed but meaningless (unknown table, bad GROUP BY...)."""


class ConstraintError(MiniDBError):
    """A NOT NULL, UNIQUE or PRIMARY KEY constraint was violated."""


class TypeMismatchError(MiniDBError):
    """A value does not match the declared type of its column."""


class ExecutionError(MiniDBError):
    """A runtime failure while evaluating a statement (e.g. integer overflow)."""


class TransactionError(MiniDBError):
    """Misuse of BEGIN / COMMIT / ROLLBACK."""


class KeyTooLargeError(MiniDBError):
    """An encoded B+Tree key exceeds :data:`minidb.constants.MAX_KEY_SIZE`."""


class DuplicateKeyError(MiniDBError):
    """A B+Tree insert found the key already present."""
