"""Child process used by the crash tests (not collected by pytest).

Usage: ``python crash_worker.py <db path> <mode> <autocheckpoint> <rows per txn>``

* mode ``commits``: commit numbered transactions forever, printing
  ``committed <n>`` after each COMMIT returns.
* mode ``big``: open one transaction, print ``started``, then insert rows
  forever without committing.

The parent kills the process at an arbitrary moment and then verifies the
database: committed transactions must be complete, uncommitted ones absent.
"""

from __future__ import annotations

import random
import sys

import minidb


def main() -> None:
    path, mode, autocheckpoint, rows_per_txn = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
    rng = random.Random()
    db = minidb.connect(path, wal_autocheckpoint=autocheckpoint, cache_pages=64)
    db.execute("CREATE TABLE IF NOT EXISTS t (txn INTEGER, i INTEGER, pad TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS t_txn ON t (txn)")
    n = (db.execute("SELECT MAX(txn) FROM t").scalar() or 0) + 1
    print("ready", flush=True)
    if mode == "big":
        db.execute("BEGIN")
        i = 0
        while True:
            db.execute("INSERT INTO t VALUES (?, ?, ?)", [-1, i, "u" * rng.randint(0, 2000)])
            i += 1
            if i == 50:
                print("started", flush=True)
    while True:
        db.execute("BEGIN")
        for i in range(rows_per_txn):
            db.execute("INSERT INTO t VALUES (?, ?, ?)", [n, i, "p" * rng.randint(0, 1500)])
        if n % 3 == 0:
            # Some transactions also delete and update, to exercise merges.
            db.execute("DELETE FROM t WHERE txn = ? AND i % 2 = 1", [n])
            db.execute("UPDATE t SET pad = 'updated' WHERE txn = ?", [n])
        db.execute("COMMIT")
        print(f"committed {n}", flush=True)
        n += 1


if __name__ == "__main__":
    main()
