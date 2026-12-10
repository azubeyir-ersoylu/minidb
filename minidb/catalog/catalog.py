"""The catalog: schema persisted inside the database file itself.

Like ``sqlite_master``, every table and index is described by one row of
the system table ``minidb_master`` (a regular B+Tree rooted at page 1)::

    type        'table' or 'index'
    name        object name
    tbl_name    table the object belongs to
    rootpage    root page of the object's B+Tree
    sql         human readable CREATE statement (NULL for automatic indexes)
    definition  JSON description used to rebuild the schema objects

The JSON ``definition`` (rather than re-parsing ``sql``) keeps the storage
format independent of the SQL grammar.  Planner statistics written by
``ANALYZE`` live in a second system table, ``minidb_stat`` (page 2).
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from minidb.constants import AUTOINDEX_PREFIX, MASTER_ROOT_PAGE, MASTER_TABLE, STAT_ROOT_PAGE, STAT_TABLE
from minidb.errors import CorruptionError, SemanticError
from minidb.catalog.schema import (
    ANY,
    INTEGER,
    TEXT,
    Column,
    ColumnStats,
    IndexSchema,
    TableSchema,
    TableStats,
)
from minidb.storage.btree import BTree
from minidb.storage.keys import decode_rowid, encode_rowid
from minidb.storage.page import Node
from minidb.storage.pager import Pager
from minidb.storage.record import deserialize_record, serialize_record

MASTER_SCHEMA = TableSchema(
    name=MASTER_TABLE,
    columns=[
        Column("type", TEXT),
        Column("name", TEXT),
        Column("tbl_name", TEXT),
        Column("rootpage", INTEGER),
        Column("sql", TEXT),
        Column("definition", TEXT),
    ],
    root=MASTER_ROOT_PAGE,
    system=True,
)

STAT_SCHEMA = TableSchema(
    name=STAT_TABLE,
    columns=[
        Column("tbl", TEXT),
        Column("col", TEXT),
        Column("nrows", INTEGER),
        Column("ndistinct", INTEGER),
        Column("nnull", INTEGER),
        Column("minv", ANY),
        Column("maxv", ANY),
    ],
    root=STAT_ROOT_PAGE,
    system=True,
)


def next_rowid(tree: BTree) -> int:
    """Rowid for a new row: one more than the largest rowid in ``tree``."""
    last = tree.last_key()
    return 1 if last is None else decode_rowid(last) + 1


class Catalog:
    """In-memory view of the schema, backed by ``minidb_master``."""

    def __init__(self, pager: Pager) -> None:
        self.pager = pager
        self.master = BTree(pager, MASTER_ROOT_PAGE)
        self.stat_tree = BTree(pager, STAT_ROOT_PAGE)
        self.tables: dict[str, TableSchema] = {}
        self.indexes: dict[str, IndexSchema] = {}
        self.stats: dict[str, TableStats] = {}
        self.load()

    @staticmethod
    def initialize(pager: Pager) -> None:
        """Create the system tables in a brand-new database (inside a txn)."""
        master = pager.allocate(Node(is_leaf=True))
        stat = pager.allocate(Node(is_leaf=True))
        if (master, stat) != (MASTER_ROOT_PAGE, STAT_ROOT_PAGE):
            raise CorruptionError("system tables must occupy pages 1 and 2")

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------
    def load(self) -> None:
        """(Re)build the in-memory schema from the system tables."""
        self.tables = {MASTER_TABLE: MASTER_SCHEMA, STAT_TABLE: STAT_SCHEMA}
        self.indexes = {}
        pending: list[IndexSchema] = []
        for _, value in self.master.scan():
            typ, name, tbl_name, root, _sql, definition = deserialize_record(value)
            data = json.loads(definition)
            if typ == "table":
                self.tables[name.lower()] = TableSchema.from_json(name, root, data)
            elif typ == "index":
                pending.append(
                    IndexSchema(
                        name=name,
                        table=tbl_name,
                        columns=list(data["columns"]),
                        unique=bool(data["unique"]),
                        root=root,
                        auto=bool(data.get("auto", False)),
                    )
                )
            else:
                raise CorruptionError(f"unknown object type {typ!r} in {MASTER_TABLE}")
        for idx in pending:
            table = self.tables.get(idx.table.lower())
            if table is None:
                raise CorruptionError(f"index {idx.name} refers to missing table {idx.table}")
            table.indexes.append(idx)
            self.indexes[idx.name.lower()] = idx
        self._load_stats()

    def _load_stats(self) -> None:
        self.stats = {}
        for _, value in self.stat_tree.scan():
            tbl, col, nrows, ndistinct, nnull, minv, maxv = deserialize_record(value)
            stats = self.stats.setdefault(tbl.lower(), TableStats(nrows=0))
            if col is None:
                stats.nrows = nrows
            else:
                stats.columns[col.lower()] = ColumnStats(ndistinct=ndistinct, nnull=nnull, min=minv, max=maxv)

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------
    def find_table(self, name: str) -> TableSchema | None:
        return self.tables.get(name.lower())

    def get_table(self, name: str) -> TableSchema:
        table = self.tables.get(name.lower())
        if table is None:
            raise SemanticError(f"no such table: {name}")
        return table

    def find_index(self, name: str) -> IndexSchema | None:
        return self.indexes.get(name.lower())

    def user_tables(self) -> list[TableSchema]:
        return sorted((t for t in self.tables.values() if not t.system), key=lambda t: t.name.lower())

    def _name_taken(self, name: str) -> bool:
        return name.lower() in self.tables or name.lower() in self.indexes

    # ------------------------------------------------------------------
    # Master table helpers
    # ------------------------------------------------------------------
    def _insert_master(self, typ: str, name: str, tbl_name: str, root: int, sql: str | None, definition: Any) -> None:
        record = serialize_record([typ, name, tbl_name, root, sql, json.dumps(definition)])
        self.master.insert(encode_rowid(next_rowid(self.master)), record)
        self.pager.bump_schema_cookie()

    def _delete_master(self, predicate) -> None:
        doomed = [key for key, value in self.master.scan() if predicate(deserialize_record(value))]
        for key in doomed:
            self.master.delete(key)
        self.pager.bump_schema_cookie()

    # ------------------------------------------------------------------
    # DDL
    # ------------------------------------------------------------------
    def create_table(
        self,
        name: str,
        columns: list[Column],
        primary_key: Iterable[str] = (),
        uniques: Iterable[Iterable[str]] = (),
    ) -> TableSchema:
        """Create a table plus the automatic indexes for PRIMARY KEY / UNIQUE."""
        if name.lower().startswith("minidb_"):
            raise SemanticError(f"table name {name} is reserved for system tables")
        if self._name_taken(name):
            raise SemanticError(f"table {name} already exists")
        if not columns:
            raise SemanticError("a table needs at least one column")
        seen: set[str] = set()
        for col in columns:
            if col.name.lower() in seen:
                raise SemanticError(f"duplicate column name: {col.name}")
            seen.add(col.name.lower())
        pk = [c for c in primary_key]
        col_pk = [c.name for c in columns if c.primary_key]
        if pk and col_pk:
            raise SemanticError(f"table {name} has more than one primary key")
        pk = pk or col_pk
        if len(col_pk) > 1:
            raise SemanticError(f"table {name} has more than one primary key")
        by_name = {c.name.lower(): c for c in columns}
        for c in pk:
            if c.lower() not in by_name:
                raise SemanticError(f"primary key column {c} does not exist")
            col = by_name[c.lower()]
            col.primary_key = True
            col.not_null = True
        pk = [by_name[c.lower()].name for c in pk]
        unique_groups: list[list[str]] = []
        for group in uniques:
            resolved = []
            for c in group:
                if c.lower() not in by_name:
                    raise SemanticError(f"unique constraint column {c} does not exist")
                resolved.append(by_name[c.lower()].name)
            unique_groups.append(resolved)
        for col in columns:
            if col.unique and not (len(pk) == 1 and col.primary_key):
                if [col.name] not in unique_groups:
                    unique_groups.append([col.name])
        tree = BTree.create(self.pager)
        schema = TableSchema(name=name, columns=columns, root=tree.root, primary_key=pk, uniques=unique_groups)
        self._insert_master("table", name, name, tree.root, schema.to_sql(), schema.to_json())
        self.tables[name.lower()] = schema
        # Automatic indexes, deduplicated by column list.
        groups: list[list[str]] = []
        if pk:
            groups.append(pk)
        for group in unique_groups:
            if [g.lower() for g in group] not in [[x.lower() for x in g2] for g2 in groups]:
                groups.append(group)
        for n, group in enumerate(groups, start=1):
            self.create_index(f"{AUTOINDEX_PREFIX}{name}_{n}", name, group, unique=True, auto=True)
        return schema

    def drop_table(self, name: str) -> TableSchema:
        table = self.get_table(name)
        if table.system:
            raise SemanticError(f"cannot drop system table {table.name}")
        for idx in list(table.indexes):
            BTree(self.pager, idx.root).drop()
            del self.indexes[idx.name.lower()]
        BTree(self.pager, table.root).drop()
        lname = table.name.lower()
        self._delete_master(lambda row: row[2].lower() == lname)
        self._delete_stats(table.name)
        del self.tables[lname]
        return table

    def create_index(self, name: str, table_name: str, columns: list[str], unique: bool, auto: bool = False) -> IndexSchema:
        """Create an *empty* index; the caller fills it from existing rows."""
        table = self.get_table(table_name)
        if table.system:
            raise SemanticError("cannot index a system table")
        if self._name_taken(name):
            raise SemanticError(f"index {name} already exists")
        if not auto and name.lower().startswith("minidb_"):
            raise SemanticError(f"index name {name} is reserved")
        if not columns:
            raise SemanticError("an index needs at least one column")
        resolved = [table.columns[table.column_index(c)].name for c in columns]
        if len({c.lower() for c in resolved}) != len(resolved):
            raise SemanticError("an index cannot list the same column twice")
        tree = BTree.create(self.pager)
        idx = IndexSchema(name=name, table=table.name, columns=resolved, unique=unique, root=tree.root, auto=auto)
        self._insert_master("index", name, table.name, tree.root, idx.to_sql(), idx.to_json())
        table.indexes.append(idx)
        self.indexes[name.lower()] = idx
        return idx

    def drop_index(self, name: str) -> IndexSchema:
        idx = self.indexes.get(name.lower())
        if idx is None:
            raise SemanticError(f"no such index: {name}")
        if idx.auto:
            raise SemanticError(f"index {idx.name} belongs to a PRIMARY KEY or UNIQUE constraint and cannot be dropped")
        BTree(self.pager, idx.root).drop()
        lname = idx.name.lower()
        self._delete_master(lambda row: row[0] == "index" and row[1].lower() == lname)
        table = self.get_table(idx.table)
        table.indexes = [i for i in table.indexes if i.name.lower() != lname]
        del self.indexes[lname]
        return idx

    # ------------------------------------------------------------------
    # Statistics
    # ------------------------------------------------------------------
    def _delete_stats(self, table_name: str) -> None:
        lname = table_name.lower()
        doomed = [k for k, v in self.stat_tree.scan() if deserialize_record(v)[0].lower() == lname]
        for key in doomed:
            self.stat_tree.delete(key)
        self.stats.pop(lname, None)

    def set_stats(self, table_name: str, stats: TableStats) -> None:
        """Replace the stored statistics of a table."""
        table = self.get_table(table_name)
        self._delete_stats(table.name)
        rows: list[list[Any]] = [[table.name, None, stats.nrows, None, None, None, None]]
        for col in table.columns:
            cs = stats.columns.get(col.name.lower())
            if cs is not None:
                rows.append([table.name, col.name, stats.nrows, cs.ndistinct, cs.nnull, cs.min, cs.max])
        for row in rows:
            self.stat_tree.insert(encode_rowid(next_rowid(self.stat_tree)), serialize_record(row))
        self.stats[table.name.lower()] = stats

    def get_stats(self, table_name: str) -> TableStats | None:
        return self.stats.get(table_name.lower())
