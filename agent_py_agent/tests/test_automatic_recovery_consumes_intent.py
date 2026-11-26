"""自动投影恢复消费结构异常意图：成功完成后在 EX 内删除；失败、延期或非结构意图原样保留。"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_recovery
from agent_py_agent.agent.io.sqlite_scope import connect_projection_sqlite, scoped_connection
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    close_runtime_connection,
    guarded_runtime_connect,
    request_runtime_db_recovery,
    runtime_db_recovery_pending,
)

_PROOF = {"canonical_rows": 1}


# 函数用途: 建一个只有一张表的可重建投影库。
def _projection(tmp_path: Path) -> Path:
    db = tmp_path / "projection.sqlite3"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("CREATE TABLE rows(id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO rows VALUES ('known')")
    return db


# 函数用途: 经代次门打开一条普通连接并做完整性检查，证明之后的打开不再被意图拦下。
def _guarded_integrity(db: Path) -> str:
    conn = guarded_runtime_connect(db, lambda: sqlite3.connect(db))
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        close_runtime_connection(conn)


# 函数用途: 结构异常误报（库其实健康）时自动恢复判 healthy，并消费意图，普通连接恢复可用。
def test_healthy_projection_consumes_structural_intent(tmp_path):
    db = _projection(tmp_path)
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    with pytest.raises(RuntimeDatabaseDeferred):
        _guarded_integrity(db)
    report = sqlite_recovery.recover_sqlite_database(db, automatic=True, rebuild_projection=lambda: _PROOF)
    assert report["status"] == "healthy", report
    assert not runtime_db_recovery_pending(db)
    assert _guarded_integrity(db) == "ok"


# 函数用途: 损坏投影自动重建发布后消费意图；之后的打开拿到新库，不会永久 recovery_pending。
def test_rebuilt_projection_consumes_intent_and_reopens(tmp_path):
    db = _projection(tmp_path)
    db.write_bytes(b"not a sqlite database")
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    report = sqlite_recovery.recover_sqlite_database(db, automatic=True, rebuild_projection=lambda: _PROOF)
    assert report["status"] == "recovered", report
    assert report["receipt"] == {"projection_rebuild": True, "canonical_replay_required": True}
    assert not runtime_db_recovery_pending(db)
    assert _guarded_integrity(db) == "ok"


# 函数用途: 生产路径端到端：投影工厂开库探头撞上结构异常，scoped_connection 自动重建后本次与之后的打开都拿到可用连接。
def test_scoped_connection_rebuilds_then_reopens(tmp_path):
    db = _projection(tmp_path)
    db.write_bytes(b"not a sqlite database")
    for _ in range(2):
        with scoped_connection(db, False, lambda: connect_projection_sqlite(db), rebuild_projection=lambda: _PROOF) as conn:
            assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not runtime_db_recovery_pending(db)


# 函数用途: 非结构异常签发的意图（人工排空）不归自动恢复消费，原样保留给原控制者。
def test_operator_intent_is_not_consumed(tmp_path):
    db = _projection(tmp_path)
    request_runtime_db_recovery(db)
    report = sqlite_recovery.recover_sqlite_database(db, automatic=True, rebuild_projection=lambda: _PROOF)
    assert report["status"] == "deferred", report
    assert runtime_db_recovery_pending(db)


# 函数用途: canonical 来源不可证时自动恢复失败，意图保留、损坏字节不动，不能把失败当完成放行连接。
def test_failed_automatic_recovery_keeps_intent(tmp_path):
    db = _projection(tmp_path)
    db.write_bytes(b"not a sqlite database")
    request_runtime_db_recovery(db, reason="sqlite_structural_error")
    report = sqlite_recovery.recover_sqlite_database(db, automatic=True, rebuild_projection=lambda: None)
    assert report["status"] == "requires_recovery", report
    assert runtime_db_recovery_pending(db)
    assert db.read_bytes() == b"not a sqlite database"
    with pytest.raises(RuntimeDatabaseDeferred):
        _guarded_integrity(db)
