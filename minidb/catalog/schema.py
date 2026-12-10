"""Schema objects: columns, tables, indexes and planner statistics."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from minidb.errors import SemanticError

#: Canonical column types.
INTEGER = "INTEGER"
REAL = "REAL"
TEXT = "TEXT"
BOOLEAN = "BOOLEAN"
ANY = "ANY"

_TYPE_ALIASES = {
    "INT": INTEGER,
    "INTEGER": INTEGER,
    "BIGINT": INTEGER,
    "SMALLINT": INTEGER,
    "TINYINT": INTEGER,
    "REAL": REAL,
    "FLOAT": REAL,
    "DOUBLE": REAL,
    "NUMERIC": REAL,
    "DECIMAL": REAL,
    "TEXT": TEXT,
    "VARCHAR": TEXT,
    "CHAR": TEXT,
    "STRING": TEXT,
    "CLOB": TEXT,
    "BOOLEAN": BOOLEAN,
    "BOOL": BOOLEAN,
    "ANY": ANY,
}


def normalize_type(declared: str | None) -> str:
    """Map a declared SQL type name (``VARCHAR(20)``, ``bigint``...) to a canonical type."""
    if not declared:
        return ANY
    base = re.sub(r"\(.*\)$", "", declared.strip()).strip().upper()
    base = base.split()[0] if base else base
    if base == "DOUBLE PRECISION":
        return REAL
    try:
        return _TYPE_ALIASES[base]
    except KeyError:
        raise SemanticError(f"unknown column type: {declared}") from None


def quote_ident(name: str) -> str:
    """Quote an identifier for generated SQL if it is not a plain word."""
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return name
    return '"' + name.replace('"', '""') + '"'


def sql_literal(value: Any) -> str:
    """Render a Python value as a SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return repr(value)


@dataclass
class Column:
    """One column of a table."""

    name: str
    type: str = ANY
    not_null: bool = False
    has_default: bool = False
    default: Any = None
    primary_key: bool = False
    unique: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "not_null": self.not_null,
            "has_default": self.has_default,
            "default": self.default,
            "primary_key": self.primary_key,
            "unique": self.unique,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Column":
        return cls(**data)


@dataclass
class IndexSchema:
    """A secondary index (B+Tree keyed by column values + rowid)."""

    name: str
    table: str
    columns: list[str]
    unique: bool
    root: int
    auto: bool = False

    def to_sql(self) -> str | None:
        if self.auto:
            return None
        cols = ", ".join(quote_ident(c) for c in self.columns)
        unique = "UNIQUE " if self.unique else ""
        return f"CREATE {unique}INDEX {quote_ident(self.name)} ON {quote_ident(self.table)} ({cols})"

    def to_json(self) -> dict[str, Any]:
        return {"columns": self.columns, "unique": self.unique, "auto": self.auto}


@dataclass
class TableSchema:
    """A table: its columns, constraints, B+Tree root and indexes."""

    name: str
    columns: list[Column]
    root: int
    primary_key: list[str] = field(default_factory=list)
    uniques: list[list[str]] = field(default_factory=list)
    indexes: list[IndexSchema] = field(default_factory=list)
    system: bool = False

    def __post_init__(self) -> None:
        self._positions = {c.name.lower(): i for i, c in enumerate(self.columns)}

    def column_index(self, name: str) -> int:
        """Position of column ``name`` (case-insensitive)."""
        try:
            return self._positions[name.lower()]
        except KeyError:
            raise SemanticError(f"table {self.name} has no column named {name}") from None

    def has_column(self, name: str) -> bool:
        return name.lower() in self._positions

    @property
    def column_names(self) -> list[str]:
        return [c.name for c in self.columns]

    def to_sql(self) -> str:
        parts = []
        single_pk = len(self.primary_key) == 1
        for c in self.columns:
            text = quote_ident(c.name)
            if c.type != ANY:
                text += " " + c.type
            if c.primary_key and single_pk:
                text += " PRIMARY KEY"
            if c.not_null and not (c.primary_key and single_pk):
                text += " NOT NULL"
            if c.unique:
                text += " UNIQUE"
            if c.has_default:
                text += " DEFAULT " + sql_literal(c.default)
            parts.append(text)
        if len(self.primary_key) > 1:
            parts.append("PRIMARY KEY (" + ", ".join(quote_ident(c) for c in self.primary_key) + ")")
        column_uniques = {(c.name.lower(),) for c in self.columns if c.unique}
        for group in self.uniques:
            if tuple(g.lower() for g in group) not in column_uniques:
                parts.append("UNIQUE (" + ", ".join(quote_ident(c) for c in group) + ")")
        return f"CREATE TABLE {quote_ident(self.name)} (" + ", ".join(parts) + ")"

    def to_json(self) -> dict[str, Any]:
        return {
            "columns": [c.to_json() for c in self.columns],
            "primary_key": self.primary_key,
            "uniques": self.uniques,
        }

    @classmethod
    def from_json(cls, name: str, root: int, data: dict[str, Any]) -> "TableSchema":
        return cls(
            name=name,
            columns=[Column.from_json(c) for c in data["columns"]],
            root=root,
            primary_key=list(data.get("primary_key", [])),
            uniques=[list(u) for u in data.get("uniques", [])],
        )


@dataclass
class ColumnStats:
    """Per-column statistics gathered by ``ANALYZE``."""

    ndistinct: int
    nnull: int
    min: Any = None
    max: Any = None


@dataclass
class TableStats:
    """Per-table statistics gathered by ``ANALYZE``."""

    nrows: int
    columns: dict[str, ColumnStats] = field(default_factory=dict)
