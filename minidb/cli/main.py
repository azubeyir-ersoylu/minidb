"""Command line entry point: ``python -m minidb``.

Usage::

    python -m minidb app.db                    # interactive shell
    python -m minidb app.db < script.sql       # run a script
    python -m minidb app.db -c "SELECT 1;"     # run one command string
    python -m minidb app.db --serve --port 5433  # TCP server (127.0.0.1)
    python -m minidb --connect 127.0.0.1:5433  # shell against a server
"""

from __future__ import annotations

import argparse
import io
import sys
from typing import Optional, Sequence

from minidb.errors import MiniDBError


def _configure_streams() -> None:
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        if isinstance(stream, io.TextIOWrapper):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):  # pragma: no cover - exotic streams
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="minidb", description="MiniDB - a small SQLite-like database in Python")
    parser.add_argument("database", nargs="?", help="database file (created if missing)")
    parser.add_argument("-c", "--command", help="run this SQL / dot command string and exit")
    parser.add_argument("--serve", action="store_true", help="serve the database over TCP on 127.0.0.1")
    parser.add_argument("--port", type=int, default=5433, help="TCP port for --serve (0 = pick a free port)")
    parser.add_argument("--connect", metavar="HOST:PORT", help="open a shell on a running MiniDB server")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_streams()
    args = build_parser().parse_args(argv)
    from minidb.cli.repl import Shell, run_shell

    if args.connect:
        from minidb.server.client import Client

        host, _, port = args.connect.rpartition(":")
        try:
            client = Client(host or "127.0.0.1", int(port))
        except (OSError, ValueError) as exc:
            print(f"Error: cannot connect to {args.connect}: {exc}", file=sys.stderr)
            return 1
        with client:
            return run_shell(client, args.connect)

    if not args.database:
        print("Error: a database file is required (python -m minidb FILE)", file=sys.stderr)
        return 2

    from minidb.database import Database

    if args.serve:
        from minidb.server.server import serve_forever

        return serve_forever(args.database, args.port)

    try:
        db = Database(args.database)
    except MiniDBError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    with db:
        if args.command is not None:
            shell = Shell(db, sys.stdout, sys.stderr, interactive=False)
            return shell.run(args.command.splitlines(keepends=True))
        return run_shell(db, args.database)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
