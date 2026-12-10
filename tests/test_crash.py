"""Phase 10 (slow): kill a writer process at random moments and verify.

After every kill the database is reopened (running WAL recovery) and must
contain *every* transaction the child reported as committed, *complete*,
and nothing from transactions that never committed.
"""

from __future__ import annotations

import os
import queue
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from minidb import Database

ROOT = Path(__file__).resolve().parent.parent
WORKER = Path(__file__).resolve().parent / "crash_worker.py"
ROWS_PER_TXN = 20
LINE_TIMEOUT = 60

pytestmark = pytest.mark.slow


class Worker:
    """A child process whose stdout lines are read with a timeout."""

    def __init__(self, db_path: Path, mode: str, autocheckpoint: int) -> None:
        env = dict(os.environ, PYTHONPATH=str(ROOT))
        self.proc = subprocess.Popen(
            [sys.executable, str(WORKER), str(db_path), mode, str(autocheckpoint), str(ROWS_PER_TXN)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            env=env,
            cwd=str(ROOT),
        )
        self.lines: "queue.Queue[str | None]" = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self) -> None:
        for line in self.proc.stdout:  # type: ignore[union-attr]
            self.lines.put(line.strip())
        self.lines.put(None)

    def read_line(self) -> str:
        line = self.lines.get(timeout=LINE_TIMEOUT)
        if line is None:
            raise AssertionError(f"worker exited early: {self.proc.stderr.read()}")  # type: ignore[union-attr]
        return line

    def kill(self) -> None:
        self.proc.kill()  # TerminateProcess on Windows: no cleanup in the child
        self.proc.wait(timeout=LINE_TIMEOUT)
        self.proc.stdout.close()  # type: ignore[union-attr]
        self.proc.stderr.close()  # type: ignore[union-attr]


def expected_rows(txn: int) -> int:
    return ROWS_PER_TXN // 2 if txn % 3 == 0 else ROWS_PER_TXN


def verify(db_path: Path, reported: int) -> int:
    with Database(db_path) as db:
        assert db.check_integrity() == []
        counts = dict(db.execute("SELECT txn, COUNT(*) FROM t GROUP BY txn").rows)
        assert -1 not in counts, "rows of an uncommitted transaction survived"
        last = max(counts) if counts else 0
        assert last >= reported, f"committed transaction {reported} was lost (found up to {last})"
        assert sorted(counts) == list(range(1, last + 1)), "a committed transaction is missing"
        for txn, n in counts.items():
            assert n == expected_rows(txn), f"transaction {txn} is incomplete: {n} rows"
        updated = db.execute("SELECT COUNT(*) FROM t WHERE txn % 3 = 0 AND pad != 'updated'").scalar()
        assert updated == 0
        return last


@pytest.mark.parametrize("autocheckpoint", [3, 25, 100000])
def test_kill_during_commits(tmp_path, autocheckpoint):
    db_path = tmp_path / "crash.db"
    rng = random.Random(autocheckpoint)
    reported = 0
    for _round in range(10):
        worker = Worker(db_path, "commits", autocheckpoint)
        try:
            assert worker.read_line() == "ready"
            target = reported + rng.randint(1, 6)
            while True:
                line = worker.read_line()
                assert line.startswith("committed ")
                reported = int(line.split()[1])
                if reported >= target:
                    break
            # Let the child get somewhere inside its next transaction, commit
            # or checkpoint before pulling the plug.
            time.sleep(rng.random() * 0.05)
        finally:
            worker.kill()
        reported = verify(db_path, reported)


def test_kill_during_large_uncommitted_transaction(tmp_path):
    db_path = tmp_path / "big.db"
    worker = Worker(db_path, "commits", 50)
    try:
        assert worker.read_line() == "ready"
        reported = 0
        while reported < 4:
            reported = int(worker.read_line().split()[1])
    finally:
        worker.kill()
    reported = verify(db_path, reported)
    for _ in range(3):
        worker = Worker(db_path, "big", 50)
        try:
            assert worker.read_line() == "ready"
            assert worker.read_line() == "started"
        finally:
            worker.kill()
        assert verify(db_path, reported) == reported
