"""普通写入看本连接的已交帧数，长日志仍交给原工位。"""
import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("n", (4500, 45000))
@pytest.mark.parametrize("scope,owner", (
    ("user", "local/main"), ("user", "providers/feishu/users/book"), ("gateway", "gateway"),
))
def test_no_file_probe_for_small_commits_and_larger_peer_seen(tmp_path, monkeypatch, n, scope, owner):
    root = tmp_path / owner
    root.mkdir(parents=True)
    path = kept_files.db_path_for_root(root, scope)
    wal = f"{path}-wal"
    stats, notified = [], []
    real_stat = os.stat

    def observe(file, **kwargs):
        if str(file) == wal:
            stats.append(file)
        return real_stat(file, **kwargs)

    try:
        with sqlite_connection_scope(True), closing(sqlite3.connect(path, isolation_level=None)) as peer:
            with kept_files.transaction(root, scope=scope) as db:
                db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY,body BLOB)")
                db.execute("WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                           "INSERT INTO history SELECT i,zeroblob(90) FROM h", (n,))
            peer.execute("PRAGMA wal_autocheckpoint=0")
            peer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            monkeypatch.setattr(os, "stat", observe)
            monkeypatch.setattr(sqlite_pool, "schedule_wal_checkpoint", lambda file, fn: notified.append(file))
            for i in range(3):
                with kept_files.transaction(root, scope=scope, durable=False) as db:
                    db.execute("UPDATE history SET body=? WHERE id=1", (bytes([i]),))
            assert not notified
            if sqlite3.sqlite_version_info >= (3, 53, 1):
                assert not stats
            else:
                assert len(stats) == 3
            peer.execute("UPDATE history SET body=zeroblob(?)", (36000000 // n,))
            with kept_files.transaction(root, scope=scope, durable=False) as db:
                db.execute("UPDATE history SET body=x'11' WHERE id=2")
            assert notified == [path]
            assert peer.execute("SELECT body FROM history WHERE id=2").fetchone() == (b"\x11",)
    finally:
        kept_files.close_connections(root, scope=scope)


@pytest.mark.parametrize("n", (4500, 45000))
def test_read_frames_does_not_copy_and_old_driver_does_not_issue_pragma(tmp_path, monkeypatch, n):
    path = tmp_path / "history.db"
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY)")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        before = path.stat().st_size
        db.execute("WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                   "INSERT INTO history SELECT i FROM h", (n,))
        if sqlite3.sqlite_version_info >= (3, 53, 1):
            assert sqlite_pool.committed_wal_frames(db) > 0
            assert path.stat().st_size == before
        sql = []
        db.set_trace_callback(sql.append)
        monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 51, 0))
        assert sqlite_pool.committed_wal_frames(db) is None
        assert sql == []
        assert path.stat().st_size == before
