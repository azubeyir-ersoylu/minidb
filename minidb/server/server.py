"""A small TCP server exposing one database over a JSON-lines protocol.

Protocol: every request and every response is one JSON object on one line
(UTF-8, ``\\n`` terminated).

Request::

    {"sql": "SELECT * FROM t WHERE id = ?", "params": [1]}

Response::

    {"ok": true, "columns": ["id", "name"], "rows": [[1, "ada"]],
     "rowcount": -1, "statement": "SELECT", "in_transaction": false}
    {"ok": false, "error": "no such table: x", "type": "SemanticError"}

Concurrency: one thread per client (``ThreadingTCPServer``).  The pager
and buffer pool are not thread-safe, so every database call is serialized
by a single global lock.  A transaction opened with ``BEGIN`` belongs to
the client that opened it: statements from other clients wait (up to
``busy_timeout`` seconds) until it commits or rolls back, and a client that
disconnects with an open transaction has it rolled back.

The server only ever binds to ``127.0.0.1``.
"""

from __future__ import annotations

import json
import socketserver
import sys
import threading
import time
from typing import Any, Optional

from minidb.database import Database
from minidb.errors import MiniDBError

HOST = "127.0.0.1"
MAX_LINE = 16 * 1024 * 1024


class _Handler(socketserver.StreamRequestHandler):
    server: "MiniDBServer"

    def handle(self) -> None:
        while True:
            line = self.rfile.readline(MAX_LINE + 1)
            if not line:
                return
            if len(line) > MAX_LINE:
                self._send({"ok": False, "error": "request too large", "type": "ProtocolError"})
                return
            if not line.strip():
                continue
            try:
                request = json.loads(line.decode("utf-8"))
                if not isinstance(request, dict):
                    raise ValueError("request must be a JSON object")
            except (ValueError, UnicodeDecodeError) as exc:
                self._send({"ok": False, "error": f"malformed request: {exc}", "type": "ProtocolError"})
                continue
            self._send(self.server.handle_request(self, request))

    def _send(self, response: dict[str, Any]) -> None:
        self.wfile.write(json.dumps(response, ensure_ascii=False).encode("utf-8") + b"\n")
        self.wfile.flush()

    def finish(self) -> None:
        try:
            super().finish()
        finally:
            self.server.client_gone(self)


class MiniDBServer(socketserver.ThreadingTCPServer):
    """Serves one :class:`Database` to many clients."""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, db_path: str, port: int = 0, busy_timeout: float = 5.0) -> None:
        self.db = Database(db_path)
        self.busy_timeout = busy_timeout
        self._cond = threading.Condition(threading.Lock())
        self._txn_owner: Optional[object] = None
        try:
            super().__init__((HOST, port), _Handler)
        except BaseException:
            self.db.close()
            raise

    @property
    def port(self) -> int:
        return self.server_address[1]

    def handle_request(self, client: object, request: dict[str, Any]) -> dict[str, Any]:
        sql = request.get("sql")
        params = request.get("params") or []
        if not isinstance(sql, str) or not isinstance(params, list):
            return {"ok": False, "error": "request needs 'sql' (string) and optional 'params' (list)",
                    "type": "ProtocolError"}
        deadline = time.monotonic() + self.busy_timeout
        with self._cond:
            while self._txn_owner is not None and self._txn_owner is not client:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": False, "error": "database is busy: another client has an open transaction",
                            "type": "DatabaseLockedError"}
                self._cond.wait(remaining)
            try:
                result = self.db.execute(sql, params)
                response = {
                    "ok": True,
                    "columns": result.columns,
                    "rows": [list(r) for r in result.rows],
                    "rowcount": result.rowcount,
                    "statement": result.statement,
                }
            except MiniDBError as exc:
                response = {"ok": False, "error": str(exc), "type": type(exc).__name__}
            except Exception as exc:  # noqa: BLE001 - never kill the server thread
                response = {"ok": False, "error": f"internal error: {exc}", "type": "MiniDBError"}
            self._txn_owner = client if self.db.in_transaction else None
            response["in_transaction"] = self.db.in_transaction
            self._cond.notify_all()
            return response

    def client_gone(self, client: object) -> None:
        """Roll back the transaction of a client that disconnected."""
        with self._cond:
            if self._txn_owner is client:
                try:
                    self.db.execute("ROLLBACK")
                except MiniDBError:  # pragma: no cover - defensive
                    pass
                self._txn_owner = None
                self._cond.notify_all()

    def close(self) -> None:
        """Stop accepting connections and close the database."""
        self.server_close()
        with self._cond:
            self.db.close()


def serve_forever(db_path: str, port: int = 5433) -> int:
    """Entry point for ``python -m minidb DB --serve``."""
    try:
        server = MiniDBServer(db_path, port)
    except (OSError, MiniDBError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"MiniDB server listening on {HOST}:{server.port} (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.close()
    return 0
