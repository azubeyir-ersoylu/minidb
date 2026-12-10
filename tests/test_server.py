"""Phase 14 (bonus): TCP server with a JSON-lines protocol."""

from __future__ import annotations

import json
import os
import queue
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from minidb import Database
from minidb.errors import ConstraintError, DatabaseLockedError, SemanticError, SQLSyntaxError
from minidb.server.client import Client
from minidb.server.server import MiniDBServer

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 30


@pytest.fixture
def server(tmp_path):
    srv = MiniDBServer(str(tmp_path / "srv.db"), port=0, busy_timeout=2.0)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        thread.join(timeout=TIMEOUT)
        srv.close()


def connect(srv: MiniDBServer) -> Client:
    return Client("127.0.0.1", srv.port, timeout=TIMEOUT)


def test_binds_to_localhost_and_random_port(server):
    host, port = server.server_address
    assert host == "127.0.0.1"
    assert port > 0


def test_basic_round_trip(server):
    with connect(server) as c:
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT, score REAL)")
        assert c.execute("INSERT INTO t VALUES (?, ?, ?), (2, 'Zübeyir', NULL)", [1, "ada", 9.5]).rowcount == 2
        result = c.execute("SELECT id, name, score FROM t ORDER BY id")
        assert result.columns == ["id", "name", "score"]
        assert result.rows == [(1, "ada", 9.5), (2, "Zübeyir", None)]


def test_errors_are_rebuilt_on_the_client(server):
    with connect(server) as c:
        c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
        c.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(ConstraintError, match="UNIQUE"):
            c.execute("INSERT INTO t VALUES (1)")
        with pytest.raises(SemanticError, match="no such table"):
            c.execute("SELECT * FROM nope")
        with pytest.raises(SQLSyntaxError, match="line 1"):
            c.execute("SELEC 1")
        assert c.execute("SELECT COUNT(*) FROM t").scalar() == 1  # connection still usable


def test_malformed_request_keeps_connection(server):
    with socket.create_connection(("127.0.0.1", server.port), timeout=TIMEOUT) as sock:
        f = sock.makefile("rwb")
        f.write(b"this is not json\n")
        f.flush()
        response = json.loads(f.readline())
        assert response["ok"] is False and response["type"] == "ProtocolError"
        f.write(b'{"sql": "SELECT 1 + 1"}\n')
        f.flush()
        assert json.loads(f.readline())["rows"] == [[2]]
        f.close()


def test_many_clients_in_parallel(server):
    with connect(server) as c:
        c.execute("CREATE TABLE hits (client INTEGER, n INTEGER)")
    errors: "queue.Queue[BaseException]" = queue.Queue()

    def worker(cid: int) -> None:
        try:
            with connect(server) as c:
                for n in range(40):
                    c.execute("INSERT INTO hits VALUES (?, ?)", [cid, n])
                    if n % 10 == 0:
                        c.execute("SELECT COUNT(*) FROM hits WHERE client = ?", [cid])
        except BaseException as exc:  # pragma: no cover - surfaced below
            errors.put(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=TIMEOUT)
        assert not t.is_alive()
    assert errors.empty(), errors.get()
    with connect(server) as c:
        assert c.execute("SELECT COUNT(*) FROM hits").scalar() == 320
        assert c.execute("SELECT COUNT(DISTINCT client) FROM hits").scalar() == 8
    assert server.db.check_integrity() == []


def test_transaction_belongs_to_one_client(server):
    with connect(server) as a, connect(server) as b:
        a.execute("CREATE TABLE t (v INTEGER)")
        a.execute("BEGIN")
        a.execute("INSERT INTO t VALUES (1)")
        assert a.in_transaction
        # b has to wait for a's transaction; with nobody committing it times out.
        with pytest.raises(DatabaseLockedError, match="busy"):
            b.execute("SELECT COUNT(*) FROM t")
        result: "queue.Queue[object]" = queue.Queue()
        waiter = threading.Thread(target=lambda: result.put(b.execute("SELECT COUNT(*) FROM t").scalar()))
        waiter.start()
        a.execute("COMMIT")
        waiter.join(timeout=TIMEOUT)
        assert result.get(timeout=TIMEOUT) == 1
        assert not a.in_transaction


def test_disconnect_rolls_back_open_transaction(server):
    with connect(server) as a:
        a.execute("CREATE TABLE t (v INTEGER)")
        a.execute("BEGIN")
        a.execute("INSERT INTO t VALUES (42)")
    with connect(server) as b:
        # The server noticed the disconnect and rolled back a's work.
        assert b.execute("SELECT COUNT(*) FROM t").scalar() == 0
        b.execute("INSERT INTO t VALUES (1)")


def _start_server_process(db_path: Path) -> tuple[subprocess.Popen, int]:
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "minidb", str(db_path), "--serve", "--port", "0"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                            text=True, env=env, cwd=str(ROOT))
    lines: "queue.Queue[str]" = queue.Queue()
    threading.Thread(target=lambda: lines.put(proc.stdout.readline()), daemon=True).start()
    try:
        first = lines.get(timeout=TIMEOUT)
    except queue.Empty:
        proc.kill()
        raise
    assert "listening on 127.0.0.1:" in first, proc.stderr.read() if proc.poll() is not None else first
    return proc, int(first.split("127.0.0.1:")[1].split()[0])


def test_server_process_and_cli_connect(tmp_path):
    db_path = tmp_path / "remote.db"
    proc, port = _start_server_process(db_path)
    try:
        with Client("127.0.0.1", port, timeout=TIMEOUT) as c:
            c.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
            c.execute("INSERT INTO notes (body) VALUES ('hello'), ('world')")
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
        shell = subprocess.run(
            [sys.executable, "-m", "minidb", "--connect", f"127.0.0.1:{port}"],
            input=".tables\nSELECT body FROM notes ORDER BY id;\nSELECT nope;\n".encode("utf-8"),
            capture_output=True, timeout=TIMEOUT, env=env, cwd=str(ROOT),
        )
        stdout = shell.stdout.decode("utf-8")
        assert "notes" in stdout
        assert "| hello |" in stdout and "| world |" in stdout
        assert "no such column: nope" in shell.stderr.decode("utf-8")
        assert shell.returncode == 1
    finally:
        proc.kill()
        proc.wait(timeout=TIMEOUT)
        proc.stdout.close()
        proc.stderr.close()
    # Killing the server lost nothing that was committed.
    with Database(db_path) as db:
        assert db.execute("SELECT COUNT(*) FROM notes").scalar() == 2


def test_connect_to_closed_port_fails_cleanly():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONIOENCODING="utf-8")
    result = subprocess.run([sys.executable, "-m", "minidb", "--connect", f"127.0.0.1:{port}"],
                            input=b"", capture_output=True, timeout=TIMEOUT, env=env, cwd=str(ROOT))
    assert result.returncode == 1
    assert "cannot connect" in result.stderr.decode("utf-8")
