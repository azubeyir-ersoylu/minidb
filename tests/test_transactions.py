"""Phase 10: transactions, WAL, checkpoint, recovery and the file lock."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from minidb import Database
from minidb.constants import PAGE_SIZE, WAL_HEADER_SIZE
from minidb.errors import CorruptionError, DatabaseLockedError, SemanticError, TransactionError
from tests.conftest import rows

ROOT = Path(__file__).resolve().parent.parent
SUBPROCESS_TIMEOUT = 60


def wal_path(db_path) -> Path:
    return Path(str(db_path) + ".wal")


def open_db(path, **kw) -> Database:
    return Database(path, **kw)


# ---------------------------------------------------------------------------
# BEGIN / COMMIT / ROLLBACK
# ---------------------------------------------------------------------------

def test_commit_and_rollback(db):
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (1), (2)")
    assert rows(db, "SELECT COUNT(*) FROM t") == [(2,)]  # own writes are visible
    db.execute("COMMIT")
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (3)")
    db.execute("DELETE FROM t WHERE a = 1")
    db.execute("ROLLBACK")
    assert rows(db, "SELECT a FROM t ORDER BY a") == [(1,), (2,)]
    assert db.check_integrity() == []


def test_transaction_misuse(db):
    with pytest.raises(TransactionError):
        db.execute("COMMIT")
    with pytest.raises(TransactionError):
        db.execute("ROLLBACK")
    db.execute("BEGIN")
    with pytest.raises(TransactionError):
        db.execute("BEGIN")
    assert db.in_transaction
    db.execute("ROLLBACK")
    assert not db.in_transaction


def test_rollback_undoes_ddl(db):
    db.execute("CREATE TABLE keep (a INTEGER)")
    db.execute("INSERT INTO keep VALUES (1)")
    db.execute("BEGIN")
    db.execute("CREATE TABLE temp (b TEXT)")
    db.execute("INSERT INTO temp VALUES ('x')")
    db.execute("DROP TABLE keep")
    db.execute("ROLLBACK")
    assert db.catalog.find_table("temp") is None
    assert rows(db, "SELECT a FROM keep") == [(1,)]
    with pytest.raises(SemanticError):
        db.execute("SELECT * FROM temp")
    assert db.check_integrity() == []


def test_rollback_restores_free_list_and_page_count(db):
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i, "y" * 300) for i in range(200)])
    before = (db.pager.page_count, db.pager.freelist_count)
    db.execute("BEGIN")
    db.execute("DELETE FROM t WHERE a < 150")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i, "z" * 900) for i in range(300)])
    db.execute("ROLLBACK")
    assert (db.pager.page_count, db.pager.freelist_count) == before
    assert rows(db, "SELECT COUNT(*) FROM t") == [(200,)]
    assert db.check_integrity() == []


def test_close_rolls_back_open_transaction(db_path):
    with Database(db_path) as db:
        db.execute("CREATE TABLE t (a INTEGER)")
        db.execute("BEGIN")
        db.execute("INSERT INTO t VALUES (1)")
    with Database(db_path) as db:
        assert rows(db, "SELECT COUNT(*) FROM t") == [(0,)]


def test_failed_autocommit_statement_leaves_no_trace(db):
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY)")
    db.execute("INSERT INTO t VALUES (1)")
    pages = db.pager.page_count
    with pytest.raises(Exception):
        db.execute("INSERT INTO t VALUES (2), (3), (1)")
    assert rows(db, "SELECT id FROM t") == [(1,)]
    assert db.pager.page_count == pages
    assert not db.pager.in_transaction


# ---------------------------------------------------------------------------
# WAL and checkpoints
# ---------------------------------------------------------------------------

def test_commit_goes_to_wal_then_checkpoint(db_path):
    db = Database(db_path, wal_autocheckpoint=0)
    try:
        db.execute("CREATE TABLE t (a INTEGER)")
        main_size = os.path.getsize(db_path)
        db.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(50)])
        assert os.path.getsize(db_path) == main_size  # main file untouched
        assert os.path.getsize(wal_path(db_path)) > WAL_HEADER_SIZE
        assert db.checkpoint() > 0
        assert os.path.getsize(wal_path(db_path)) == WAL_HEADER_SIZE
        assert os.path.getsize(db_path) >= 3 * PAGE_SIZE
        assert rows(db, "SELECT COUNT(*) FROM t") == [(50,)]
    finally:
        db.close()
    # The WAL file is truncated in place, never deleted.
    assert wal_path(db_path).exists()
    assert os.path.getsize(wal_path(db_path)) == WAL_HEADER_SIZE


def test_autocheckpoint(db_path):
    with Database(db_path, wal_autocheckpoint=10) as db:
        db.execute("CREATE TABLE t (a INTEGER)")
        for i in range(30):
            db.execute("INSERT INTO t VALUES (?)", [i])
        assert db.wal.checkpoints >= 3
        assert db.wal.frames < 10


def test_recovery_after_crash(db_path):
    db = Database(db_path, wal_autocheckpoint=0)
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    db.execute("CREATE INDEX ib ON t (b)")
    db.executemany("INSERT INTO t VALUES (?, ?)", [(i, f"v{i}") for i in range(100)])
    db.execute("BEGIN")
    db.execute("INSERT INTO t VALUES (999, 'uncommitted')")
    db._simulate_crash()  # no checkpoint, no rollback
    assert os.path.getsize(db_path) == 0 or os.path.getsize(wal_path(db_path)) > WAL_HEADER_SIZE
    with Database(db_path) as db2:
        assert db2.recovered_transactions >= 102
        assert rows(db2, "SELECT COUNT(*) FROM t") == [(100,)]
        assert rows(db2, "SELECT COUNT(*) FROM t WHERE b = 'uncommitted'") == [(0,)]
        assert db2.check_integrity() == []


def _crashed_db_with_two_txns(db_path):
    """Commit txn A (rows 1..3) and txn B (rows 4..6), then 'crash'."""
    db = Database(db_path, wal_autocheckpoint=0)
    db.execute("CREATE TABLE t (a INTEGER)")
    db.checkpoint()
    db.execute("INSERT INTO t VALUES (1), (2), (3)")
    size_after_a = os.path.getsize(wal_path(db_path))
    db.execute("INSERT INTO t VALUES (4), (5), (6)")
    db._simulate_crash()
    return size_after_a


def test_torn_wal_tail_is_discarded(db_path):
    size_after_a = _crashed_db_with_two_txns(db_path)
    with open(wal_path(db_path), "r+b") as f:
        f.truncate(size_after_a + 1000)  # B is cut in the middle of a frame
    with Database(db_path) as db:
        assert rows(db, "SELECT a FROM t ORDER BY a") == [(1,), (2,), (3,)]
        assert db.check_integrity() == []


def test_corrupt_frame_discards_its_transaction(db_path):
    size_after_a = _crashed_db_with_two_txns(db_path)
    with open(wal_path(db_path), "r+b") as f:
        f.seek(size_after_a + 100)
        byte = f.read(1)
        f.seek(size_after_a + 100)
        f.write(bytes([byte[0] ^ 0xFF]))
    with Database(db_path) as db:
        assert rows(db, "SELECT a FROM t ORDER BY a") == [(1,), (2,), (3,)]


def test_garbage_after_last_commit_is_ignored(db_path):
    _crashed_db_with_two_txns(db_path)
    with open(wal_path(db_path), "ab") as f:
        f.write(os.urandom(5000))
    with Database(db_path) as db:
        assert rows(db, "SELECT COUNT(*) FROM t") == [(6,)]
    # After recovery + close the WAL is back to an empty header.
    assert os.path.getsize(wal_path(db_path)) == WAL_HEADER_SIZE


def test_missing_or_empty_wal_is_fine(db_path):
    with Database(db_path) as db:
        db.execute("CREATE TABLE t (a INTEGER)")
        db.execute("INSERT INTO t VALUES (1)")
    os.remove(wal_path(db_path))
    with Database(db_path) as db:
        assert rows(db, "SELECT a FROM t") == [(1,)]
    with open(wal_path(db_path), "wb"):
        pass
    with Database(db_path) as db:
        assert rows(db, "SELECT a FROM t") == [(1,)]


def test_recovery_repairs_torn_main_file_page(db_path):
    """A crash during checkpoint may tear pages; replaying the WAL fixes them."""
    db = Database(db_path, wal_autocheckpoint=0)
    db.execute("CREATE TABLE t (a INTEGER)")
    db.checkpoint()
    db.execute("INSERT INTO t VALUES (42)")
    images = {p: db.wal.read_page(p) for p in db.wal.index}
    db._simulate_crash()
    # Simulate a half-written checkpoint: garbage in the pages the WAL holds.
    with open(db_path, "r+b") as f:
        for pgno in images:
            f.seek(pgno * PAGE_SIZE + 10)
            f.write(b"\xde\xad" * 50)
    with Database(db_path) as db2:
        assert rows(db2, "SELECT a FROM t") == [(42,)]


def test_checksum_error_in_main_file(db_path):
    with Database(db_path) as db:
        db.execute("CREATE TABLE t (a TEXT)")
        db.executemany("INSERT INTO t VALUES (?)", [("x" * 100,) for _ in range(200)])
        root = db.catalog.get_table("t").root
    with open(db_path, "r+b") as f:
        f.seek(root * PAGE_SIZE + 50)
        f.write(b"\x00\xff\x00")
    with Database(db_path) as db:
        with pytest.raises(CorruptionError, match="checksum mismatch"):
            db.execute("SELECT COUNT(*) FROM t")


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------

def test_second_handle_in_same_process_is_rejected(db_path):
    with Database(db_path):
        with pytest.raises(DatabaseLockedError, match="locked"):
            Database(db_path)
    with Database(db_path):  # released on close
        pass


def test_stale_lock_file_does_not_block(db_path):
    Path(str(db_path) + ".lock").write_bytes(b"left over by a crashed process")
    with Database(db_path) as db:
        db.execute("CREATE TABLE t (a INTEGER)")


def _run_python(code: str, timeout: float = SUBPROCESS_TIMEOUT) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=timeout,
                          env=env, cwd=str(ROOT), stdin=subprocess.DEVNULL)


def test_second_process_gets_clear_error(db_path):
    code = textwrap.dedent(f"""
        import minidb
        try:
            minidb.connect({str(db_path)!r})
        except minidb.DatabaseLockedError as e:
            print("LOCKED:", e)
        else:
            print("OPENED")
    """)
    with Database(db_path):
        result = _run_python(code)
        assert "LOCKED: database is locked" in result.stdout, result.stderr
    result = _run_python(code)
    assert "OPENED" in result.stdout, result.stderr


def test_lock_released_when_process_dies(db_path):
    code = textwrap.dedent(f"""
        import sys, time, minidb
        db = minidb.connect({str(db_path)!r})
        print("open", flush=True)
        time.sleep(60)
    """)
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True, env=env,
                            cwd=str(ROOT), stdin=subprocess.DEVNULL)
    try:
        assert proc.stdout.readline().strip() == "open"
        with pytest.raises(DatabaseLockedError):
            Database(db_path)
        proc.kill()
        proc.wait(timeout=SUBPROCESS_TIMEOUT)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=SUBPROCESS_TIMEOUT)
        proc.stdout.close()
    with Database(db_path) as db:
        db.execute("CREATE TABLE ok (a INTEGER)")
