"""Client for the MiniDB JSON-lines server.

Example::

    from minidb.server.client import Client

    with Client("127.0.0.1", 5433) as c:
        c.execute("CREATE TABLE t (a INTEGER)")
        c.execute("INSERT INTO t VALUES (?)", [1])
        print(c.execute("SELECT * FROM t").rows)
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass, field
from typing import Any, Sequence

from minidb import errors


@dataclass
class RemoteResult:
    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    rowcount: int = -1
    statement: str = ""

    def __iter__(self):  # type: ignore[no-untyped-def]
        return iter(self.rows)

    def scalar(self) -> Any:
        return self.rows[0][0] if self.rows and self.rows[0] else None


def _remote_error(type_name: str, message: str) -> errors.MiniDBError:
    """Rebuild the server-side exception class (message already has positions)."""
    cls = getattr(errors, type_name, None)
    if not (isinstance(cls, type) and issubclass(cls, errors.MiniDBError)):
        return errors.MiniDBError(message)
    if cls is errors.SQLSyntaxError:
        exc = errors.SQLSyntaxError.__new__(errors.SQLSyntaxError)
        Exception.__init__(exc, message)
        exc.line = exc.column = 0
        return exc
    return cls(message)


class Client:
    """A blocking connection to a MiniDB server (one request at a time)."""

    def __init__(self, host: str = "127.0.0.1", port: int = 5433, timeout: float = 30.0) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._file = self._sock.makefile("rwb")
        self.in_transaction = False

    def execute(self, sql: str, params: Sequence[Any] = ()) -> RemoteResult:
        """Send one request; raise the server-side error class on failure."""
        payload = json.dumps({"sql": sql, "params": list(params)}, ensure_ascii=False).encode("utf-8") + b"\n"
        self._file.write(payload)
        self._file.flush()
        line = self._file.readline()
        if not line:
            raise errors.MiniDBError("connection closed by the server")
        response = json.loads(line.decode("utf-8"))
        if "in_transaction" in response:
            self.in_transaction = bool(response["in_transaction"])
        if not response.get("ok"):
            raise _remote_error(response.get("type", ""), response.get("error", "unknown error"))
        return RemoteResult(
            columns=list(response.get("columns", [])),
            rows=[tuple(r) for r in response.get("rows", [])],
            rowcount=response.get("rowcount", -1),
            statement=response.get("statement", ""),
        )

    def close(self) -> None:
        try:
            self._file.close()
        finally:
            self._sock.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
