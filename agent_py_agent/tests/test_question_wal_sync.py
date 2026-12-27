"""同样一次跨过千帧的 NORMAL 提交，比较原自动检查点和当前网关实际发出的同步。"""
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files
from scripts.history_gate.counter import CounterFile, compile_counter


def _grow(db, count):
    db.execute(
        "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
        "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 9000000 // count),
    )


def _automatic(db, count):
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA wal_autocheckpoint=1000")
    _grow(db, count)


def _normal(root, count):
    with kept_files.transaction(root, scope="gateway", durable=False) as conn:
        assert conn.execute("PRAGMA synchronous").fetchone() == (1,)
        _grow(conn, count)


def _write(root, count, page, automatic):
    root.mkdir()
    path = kept_files.db_path_for_root(root, "gateway")
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(f"PRAGMA page_size={page}")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        with kept_files.transaction(root, scope="gateway") as conn:
            assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        # 先写一帧，排除创建 WAL 头自身的同步。
        db.execute("INSERT INTO history VALUES(0, x'')")
        before = path.stat().st_size
        if automatic:
            _automatic(db, count)
            assert path.stat().st_size > before
        else:
            _normal(root, count)
            assert path.stat().st_size == before
        size = Path(f"{path}-wal").stat().st_size
        assert 32 + 1000 * (page + 24) <= size < sqlite_pool.SQLITE_JOURNAL_SIZE_LIMIT_BYTES
        assert db.execute("SELECT count(*) FROM history WHERE id>0").fetchone() == (count,)
        kept_files.close_connections(root, scope="gateway")


def _measure(root, count, page):
    release = threading.Event()
    original = sqlite_pool.checkpoint_wal

    def hold(conn):
        assert release.wait(10)
        return original(conn)

    sqlite_pool.checkpoint_wal = hold
    try:
        _write(root / "baseline", count, page, True)
        _write(root / "current", count, page, False)
    finally:
        release.set()


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("page", (4096, 8192))
def test_gateway_syncs_at_old_frame_boundary_without_copying(tmp_path, count, page):
    with CounterFile(tmp_path, compile_counter(tmp_path)) as counter:
        with counter.phase("plain.1"):
            subprocess.run([sys.executable, "-m", "agent_py_agent.tests.test_question_wal_sync",
                            str(tmp_path), str(count), str(page)], env={**os.environ, **counter.env}, check=True)
        counter.rows()
        counts = [sum(n for _, _, _, op, path, frames, n in counter.detail
                      if op in ("fsync", "fdatasync") and path.endswith("-wal")
                      and "test_question_wal_sync.py:" + fn in frames) for fn in ("_automatic", "_normal")]
        print(page, count, counts)
        # 原生计数按调用栈合并。原路径同一栈的第二次同步针对主库，前台只需完成日志同步。
        assert counts[0] > 0 and counts[1] > 0


@pytest.mark.parametrize("page", (4096, 8192))
def test_sync_is_after_commit_and_before_return_at_frame_1000(tmp_path, page, monkeypatch):
    path = kept_files.db_path_for_root(tmp_path, "gateway")
    wal = Path(f"{path}-wal")
    actual_sync = os.fsync
    release, finished = threading.Event(), threading.Event()
    checkpoints = []
    original = sqlite_pool.checkpoint_wal

    def hold(db):
        checkpoints.append(threading.get_ident())
        try:
            assert release.wait(10)
            return original(db)
        finally:
            finished.set()

    def observe(fd):
        if os.path.samestat(os.fstat(fd), wal.stat()):
            synced.append((conn.in_transaction, wal.stat().st_size))
        return actual_sync(fd)

    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute(f"PRAGMA page_size={page}")
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        _grow(writer, 45000)
        with kept_files.transaction(tmp_path, scope="gateway") as conn:
            assert conn.execute("PRAGMA synchronous").fetchone() == (2,)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        writer.execute("PRAGMA synchronous=NORMAL")
        writer.executemany("UPDATE history SET body=? WHERE id=1", ((bytes([5 + i % 2]) * 200,) for i in range(998)))
        assert wal.stat().st_size == 32 + 998 * (page + 24)
        synced = []
        monkeypatch.setattr(os, "fsync", observe)
        monkeypatch.setattr(sqlite_pool, "checkpoint_wal", hold)
        try:
            for i in (999, 1000):
                with kept_files.transaction(tmp_path, scope="gateway", durable=False) as conn:
                    conn.execute("UPDATE history SET body=? WHERE id=1", (bytes([i % 3 + 2]) * 200,))
                assert wal.stat().st_size == 32 + i * (page + 24)
                expected = [] if i < 1000 else [(False, 32 + i * (page + 24))]
                assert synced == expected
            assert writer.execute("SELECT body FROM history WHERE id=1").fetchone() == (bytes([3]) * 200,)
        finally:
            release.set()
            if synced:
                assert finished.wait(5)
            kept_files.close_connections(tmp_path, scope="gateway")
        assert len(checkpoints) == 1 and checkpoints[0] != threading.get_ident()
        assert wal.stat().st_size == 0


@pytest.mark.parametrize("count", (4500, 45000))
def test_sync_failure_reports_committed_write_and_leaves_copy_scheduled(tmp_path, count, caplog, monkeypatch):
    path = kept_files.db_path_for_root(tmp_path, "gateway")
    with kept_files.transaction(tmp_path, scope="gateway") as db:
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
    copied = threading.Event()
    committed = []
    original = sqlite_pool.checkpoint_wal
    sync = os.fsync

    def fail_wal(fd):
        if os.path.samestat(os.fstat(fd), Path(f"{path}-wal").stat()):
            raise OSError("模拟日志同步失败")
        return sync(fd)

    def copy(conn):
        result = original(conn)
        if result.truncated:
            copied.set()
        return result

    monkeypatch.setattr(os, "fsync", fail_wal)
    monkeypatch.setattr(sqlite_pool, "checkpoint_wal", copy)
    try:
        with kept_files.transaction(tmp_path, scope="gateway", durable=False) as db:
            _grow(db, count)
            kept_files.after_commit(tmp_path, lambda: committed.append(True))
        assert committed == [True]
        assert "GATEWAY_WAL_SYNC_FAILED" in caplog.text and "已提交" in caplog.text
        assert "模拟日志同步失败" in caplog.text
        assert copied.wait(5)
        with closing(sqlite3.connect(path)) as reader:
            assert reader.execute("SELECT count(*) FROM history").fetchone() == (count,)
    finally:
        kept_files.close_connections(tmp_path, scope="gateway")


if __name__ == "__main__":
    _measure(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))
