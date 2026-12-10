"""The interactive shell (REPL) and script runner.

Statements may span several lines and end with ``;``.  Lines starting with
a dot are shell commands (``.tables``, ``.schema``, ...).  The same code
runs an interactive session (prompts, banner) and a piped script
(``python -m minidb app.db < script.sql``): only the prompts differ.

The shell talks to a *connection*, anything with ``execute(sql, params)``
returning an object with ``columns``, ``rows``, ``rowcount`` and
``statement`` - a local :class:`~minidb.database.Database` or the TCP
:class:`~minidb.server.client.Client`.
"""

from __future__ import annotations

import csv
import json
import sys
import time
from typing import Any, Callable, Iterable, Iterator, Optional, Protocol, Sequence, TextIO

from minidb.cli.formatting import format_table, row_count_line
from minidb.errors import MiniDBError

HELP = """\
.export TABLE FILE      Write TABLE to FILE as CSV (with a header row)
.help                   Show this message
.import FILE TABLE      Load CSV FILE (first row = column names) into TABLE,
                        creating TABLE if it does not exist
.indexes ?TABLE?        List indexes (of TABLE)
.quit / .exit           Leave the shell
.schema ?TABLE?         Show CREATE statements (of TABLE)
.tables                 List tables
.timer on|off           Print the run time of every statement

SQL statements end with ';' and may span several lines."""


class Connection(Protocol):
    def execute(self, sql: str, params: Sequence[Any] = ()) -> Any: ...


def split_statements(text: str) -> tuple[list[str], str]:
    """Cut complete ``;``-terminated statements off the front of ``text``.

    Semicolons inside string literals, quoted identifiers and comments do
    not count.  Returns ``(statements, remainder)``.
    """
    out: list[str] = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if text[j] == ch:
                    if j + 1 < n and text[j + 1] == ch:
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                break  # unterminated: wait for more input
            i = j + 1
            continue
        if ch == "[":
            j = text.find("]", i + 1)
            if j < 0:
                break
            i = j + 1
            continue
        if ch == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            if j < 0:
                break
            i = j + 1
            continue
        if ch == "/" and text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                break
            i = j + 2
            continue
        if ch == ";":
            out.append(text[start : i + 1])
            start = i + 1
        i += 1
    return out, text[start:]


def has_sql(text: str) -> bool:
    """True if ``text`` contains something other than whitespace/comments."""
    stmts, rest = split_statements(text + "\n;")
    body = "".join(stmts)[:-1] if stmts else rest
    i = 0
    while i < len(body):
        if body.startswith("--", i):
            j = body.find("\n", i)
            i = len(body) if j < 0 else j + 1
        elif body.startswith("/*", i):
            j = body.find("*/", i + 2)
            i = len(body) if j < 0 else j + 2
        elif body[i].isspace() or body[i] == ";":
            i += 1
        else:
            return True
    return False


class Shell:
    """Reads statements and dot commands, prints results."""

    def __init__(self, conn: Connection, out: TextIO, err: TextIO, interactive: bool = False) -> None:
        self.conn = conn
        self.out = out
        self.err = err
        self.interactive = interactive
        self.timer = False
        self.errors = 0
        self.done = False

    # ------------------------------------------------------------------
    def print(self, text: str = "") -> None:
        self.out.write(text + "\n")

    def error(self, text: str) -> None:
        self.errors += 1
        self.err.write(f"Error: {text}\n")
        self.err.flush()

    def run(self, lines: Iterable[str]) -> int:
        """Process every line; returns a process exit code."""
        buffer = ""
        for line in lines:
            if not has_sql(buffer) and line.strip().startswith("."):
                buffer = ""
                self.dot_command(line.strip())
                if self.done:
                    break
                continue
            buffer += line if line.endswith("\n") else line + "\n"
            statements, buffer = split_statements(buffer)
            for stmt in statements:
                if has_sql(stmt):
                    self.run_sql(stmt)
            self.out.flush()
        else:
            if has_sql(buffer):
                self.run_sql(buffer)
        self.out.flush()
        return 1 if self.errors and not self.interactive else 0

    def read_interactive(self, prompt_fn: Callable[[str], str] = input) -> Iterator[str]:
        """Yield lines typed by the user, showing primary/continuation prompts."""
        pending = ""
        while True:
            prompt = "minidb> " if not has_sql(pending) else "   ...> "
            try:
                line = prompt_fn(prompt)
            except EOFError:
                self.out.write("\n")
                return
            except KeyboardInterrupt:
                self.out.write("^C\n")
                pending = ""
                continue
            if not has_sql(pending) and line.strip().startswith("."):
                yield line
                continue
            pending += line + "\n"
            _, pending = split_statements(pending)
            yield line + "\n"

    # ------------------------------------------------------------------
    def run_sql(self, sql: str) -> None:
        sql = sql.lstrip()  # error positions are relative to the statement
        started = time.perf_counter()
        try:
            result = self.conn.execute(sql)
        except MiniDBError as exc:
            self.error(str(exc))
            return
        except (OSError, ValueError) as exc:
            self.error(f"{type(exc).__name__}: {exc}")
            return
        elapsed = time.perf_counter() - started
        self.show(result)
        if self.timer:
            self.print(f"Run Time: {elapsed:.4f} s")

    def show(self, result: Any) -> None:
        columns = list(result.columns)
        rows = result.rows
        if result.statement == "EXPLAIN":
            for (line,) in rows:
                self.print(line)
            return
        if columns:
            self.print(format_table(columns, rows))
            self.print(row_count_line(len(rows)))
        elif self.interactive and result.rowcount >= 0:
            self.print(f"{result.rowcount} row{'s' if result.rowcount != 1 else ''} affected")

    # ------------------------------------------------------------------
    # Dot commands
    # ------------------------------------------------------------------
    def dot_command(self, line: str) -> None:
        parts = line.split()
        cmd, args = parts[0].lower(), parts[1:]
        handler = {
            ".quit": self._quit,
            ".exit": self._quit,
            ".help": self._help,
            ".tables": self._tables,
            ".schema": self._schema,
            ".indexes": self._indexes,
            ".timer": self._timer,
            ".import": self._import,
            ".export": self._export,
        }.get(cmd)
        if handler is None:
            self.error(f"unknown command {cmd} (try .help)")
            return
        try:
            handler(args)
        except MiniDBError as exc:
            self.error(str(exc))
        except (OSError, ValueError, csv.Error) as exc:
            self.error(f"{type(exc).__name__}: {exc}")
        self.out.flush()

    def _quit(self, args: list[str]) -> None:
        self.done = True

    def _help(self, args: list[str]) -> None:
        self.print(HELP)

    def _tables(self, args: list[str]) -> None:
        rows = self.conn.execute("SELECT name FROM minidb_master WHERE type = 'table' ORDER BY name").rows
        if rows:
            self.print("  ".join(r[0] for r in rows))

    def _schema(self, args: list[str]) -> None:
        if args:
            rows = self.conn.execute(
                "SELECT sql FROM minidb_master WHERE sql IS NOT NULL AND LOWER(tbl_name) = LOWER(?) "
                "ORDER BY type DESC, name", [args[0]]).rows
            if not rows:
                raise ValueError(f"no such table: {args[0]}")
        else:
            rows = self.conn.execute(
                "SELECT sql FROM minidb_master WHERE sql IS NOT NULL ORDER BY tbl_name, type DESC, name").rows
        for (sql,) in rows:
            self.print(sql + ";")

    def _indexes(self, args: list[str]) -> None:
        sql = "SELECT name, tbl_name, definition FROM minidb_master WHERE type = 'index'"
        params: list[Any] = []
        if args:
            sql += " AND LOWER(tbl_name) = LOWER(?)"
            params.append(args[0])
        rows = self.conn.execute(sql + " ORDER BY tbl_name, name", params).rows
        table_rows = []
        for name, table, definition in rows:
            info = json.loads(definition)
            kind = "UNIQUE" if info["unique"] else ""
            if info.get("auto"):
                kind = (kind + " (auto)").strip()
            table_rows.append((name, table, ", ".join(info["columns"]), kind))
        if table_rows:
            self.print(format_table(["index", "table", "columns", "kind"], table_rows))

    def _timer(self, args: list[str]) -> None:
        if not args or args[0].lower() not in ("on", "off"):
            raise ValueError("usage: .timer on|off")
        self.timer = args[0].lower() == "on"

    def _table_columns(self, table: str) -> Optional[list[tuple[str, str]]]:
        rows = self.conn.execute(
            "SELECT definition FROM minidb_master WHERE type = 'table' AND LOWER(name) = LOWER(?)", [table]).rows
        if not rows:
            return None
        return [(c["name"], c["type"]) for c in json.loads(rows[0][0])["columns"]]

    def _import(self, args: list[str]) -> None:
        if len(args) != 2:
            raise ValueError("usage: .import FILE TABLE")
        path, table = args
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            header = next(reader, None)
            if not header:
                raise ValueError(f"{path} is empty")
            records = [r for r in reader if r]
        columns = self._table_columns(table)
        if columns is None:
            types = [_infer_type([r[i] if i < len(r) else "" for r in records]) for i in range(len(header))]
            defs = ", ".join(f'"{h}" {t}' for h, t in zip(header, types))
            self.conn.execute(f'CREATE TABLE "{table}" ({defs})')
            columns = list(zip(header, types))
        by_name = {name.lower(): (name, typ) for name, typ in columns}
        targets = []
        for h in header:
            if h.lower() not in by_name:
                raise ValueError(f"column {h} does not exist in table {table}")
            targets.append(by_name[h.lower()])
        names = ", ".join(f'"{name}"' for name, _ in targets)
        marks = ", ".join("?" for _ in targets)
        sql = f'INSERT INTO "{table}" ({names}) VALUES ({marks})'
        own_txn = not getattr(self.conn, "in_transaction", False)
        if own_txn:
            self.conn.execute("BEGIN")
        try:
            for lineno, record in enumerate(records, start=2):
                if len(record) != len(targets):
                    raise ValueError(f"{path}:{lineno}: expected {len(targets)} values, got {len(record)}")
                self.conn.execute(sql, [_convert(v, typ) for v, (_, typ) in zip(record, targets)])
        except BaseException:
            if own_txn:
                self.conn.execute("ROLLBACK")
            raise
        if own_txn:
            self.conn.execute("COMMIT")
        self.print(f"Imported {len(records)} row{'s' if len(records) != 1 else ''} into {table}")

    def _export(self, args: list[str]) -> None:
        if len(args) != 2:
            raise ValueError("usage: .export TABLE FILE")
        table, path = args
        if self._table_columns(table) is None:
            raise ValueError(f"no such table: {table}")
        result = self.conn.execute(f'SELECT * FROM "{table}"')
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(result.columns)
            for row in result.rows:
                writer.writerow(["" if v is None else v for v in row])
        self.print(f"Exported {len(result.rows)} row{'s' if len(result.rows) != 1 else ''} to {path}")


def _looks_int(s: str) -> bool:
    try:
        int(s)
        return True
    except ValueError:
        return False


def _looks_float(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


def _infer_type(values: list[str]) -> str:
    present = [v for v in values if v != ""]
    if present and all(_looks_int(v) for v in present):
        return "INTEGER"
    if present and all(_looks_float(v) for v in present):
        return "REAL"
    return "TEXT"


def _convert(value: str, typ: str) -> Any:
    """CSV text -> value for a column of type ``typ`` (empty = NULL)."""
    if value == "":
        return None
    if typ == "INTEGER":
        return int(value) if _looks_int(value) else float(value)
    if typ == "REAL":
        return float(value)
    if typ == "BOOLEAN":
        low = value.strip().lower()
        if low in ("1", "true", "t", "yes"):
            return 1
        if low in ("0", "false", "f", "no"):
            return 0
        raise ValueError(f"not a boolean: {value!r}")
    if typ == "ANY":
        if _looks_int(value):
            return int(value)
        if _looks_float(value):
            return float(value)
    return value


def banner(path: str) -> str:
    from minidb import __version__

    return f"MiniDB {__version__} - connected to {path}\nEnter \".help\" for usage hints. Statements end with ';'."


def run_shell(conn: Connection, label: str, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout,
              stderr: TextIO = sys.stderr) -> int:
    interactive = stdin.isatty()
    shell = Shell(conn, stdout, stderr, interactive=interactive)
    if interactive:
        stdout.write(banner(label) + "\n")
        return shell.run(shell.read_interactive())
    return shell.run(stdin)
