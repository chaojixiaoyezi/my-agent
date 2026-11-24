"""S3-2b：新连接读库头不再全扫 /dev/fd。

锁定：
- 打开连接前取最低空闲 FD 号，新连接的库 FD 就在其后的一小段里；投影连接、只读冷库探针与唤醒静止探针都先试这一段，不全扫。
- 候选只是提示：别的 inode 的 FD 不被采纳，窗口落空时退回原全量扫描，照样读到头。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.io import sqlite_probe
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.io.sqlite_scope import connect_projection_sqlite

pytestmark = pytest.mark.skipif(os.name == "nt" or not os.path.isdir("/dev/fd"), reason="POSIX /dev/fd only")


# 函数用途: 清空进程级 FD 号提示，并记录对 /dev/fd 的全量扫描。
@pytest.fixture
def scans(monkeypatch):
    monkeypatch.setattr(sqlite_probe, "_HEADER_FD_HINTS", {})
    seen = []
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path) == "/dev/fd":
            seen.append(path)
        return real_scandir(path)

    monkeypatch.setattr(sqlite_probe.os, "scandir", scandir)
    return seen


def _database(path, journal="delete"):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA journal_mode={journal}")
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (1)")
        db.commit()
    return path


def test_the_next_open_gets_the_lowest_free_descriptor():
    expected = sqlite_probe.lowest_free_descriptor()
    descriptor = os.open(os.devnull, os.O_RDONLY)
    try:
        assert descriptor == expected
    finally:
        os.close(descriptor)


def test_projection_connection_reads_its_header_without_scanning(tmp_path, scans):
    path = _database(tmp_path / "private" / "projection.db")
    conn = connect_projection_sqlite(path)
    try:
        assert conn.execute("SELECT value FROM proof").fetchone() == (1,)
    finally:
        conn.close()
    assert scans == []


def test_readonly_cold_probe_reads_its_header_without_scanning(tmp_path, scans):
    path = _database(tmp_path / "private" / "cold.db", journal="wal")
    assert not any(os.path.exists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal"))
    with readonly_sqlite_connection(path, blocking=False, stable_wal_snapshot=True) as reader:
        assert reader.execute("SELECT value FROM proof").fetchone() == (1,)
    assert scans == []



def test_quiescent_wake_probe_reads_its_header_without_scanning(tmp_path, scans):
    from agent_py_agent.agent import owner_wake_discovery
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path

    owner_home = tmp_path / "owner"
    path = _database(runtime_db_path(owner_home), journal="wal")
    assert not any(os.path.exists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal"))
    with owner_wake_discovery._quiescent_probe_connection(owner_home) as conn:
        assert conn is not None and conn.execute("SELECT value FROM proof").fetchone()[0] == 1
    assert scans == []

def test_a_missed_window_falls_back_to_the_full_scan(tmp_path, scans):
    path = _database(tmp_path / "private" / "fallback.db")
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("SELECT 1").fetchone()
        # 窗口从连接之后才打开的目录 FD 起：库 FD 不在窗口里，窗口里别的 inode 也不能被当成库 FD。
        other = os.open(tmp_path / "private", os.O_RDONLY)
        try:
            header = sqlite_probe._opened_sqlite_header(path, near=other)
        finally:
            os.close(other)
    assert header[:16] == b"SQLite format 3\x00"
    assert len(scans) == 1
