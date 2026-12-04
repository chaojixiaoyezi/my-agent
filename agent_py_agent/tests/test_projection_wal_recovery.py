"""Gateway 派生投影的 SQLite 崩溃恢复与提交边界。"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import recovery_pending_index as recovery
from agent_py_agent.agent.gateway_parts import request_ready_index as ready
from agent_py_agent.agent.gateway_parts.request_ready_schema import initialize_ready_index
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseRecoveryRequired,
    runtime_db_recovery_pending,
)


@pytest.mark.parametrize("database", ["request-ready.sqlite3", "recovery_pending.sqlite3"])
def test_expired_after_successful_write_keeps_the_transaction(tmp_path, monkeypatch, database):
    path = tmp_path / database
    expired = False

    def check(deadline):
        if deadline is not None and expired:
            raise BlockingIOError("local IO resource budget expired")

    monkeypatch.setattr(recovery, "check_io_deadline", check)
    with recovery.private_projection_connection(path, deadline=time.monotonic() + 10) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)
        db.execute("CREATE TABLE projection (value INTEGER)")
        db.execute("INSERT INTO projection VALUES (1)")
        expired = True

    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("SELECT value FROM projection").fetchall() == [(1,)]


def test_ready_publish_crossing_slice_keeps_row_and_retries_notification(tmp_path, monkeypatch):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    request = inbox / "queued.json"
    request.write_text(json.dumps({
        "id": "queued", "kind": "ask", "status": "pending", "user_id": "user", "created_at": 1.0,
    }), encoding="utf-8")
    exhausted = False
    original_checkpoint = ready._write_ready_checkpoint

    def write_checkpoint(*args):
        nonlocal exhausted
        result = original_checkpoint(*args)
        exhausted = True
        return result

    def expired(budget):
        return exhausted and budget.deadline is not None

    monkeypatch.setattr(ready, "_write_ready_checkpoint", write_checkpoint)
    monkeypatch.setattr(ready._ReadyDeadline, "expired", expired)
    notifications = []
    assert ready.reconcile_ready_slice(
        inbox, deadline=time.monotonic() + 10, on_ready=lambda: notifications.append(True),
    )
    assert [path for path, _ in ready.select_ready_requests(inbox).candidates] == [request]
    assert notifications == []
    ready.reconcile_ready_slice(inbox, on_ready=lambda: notifications.append(True))
    assert notifications == [True]


@pytest.mark.parametrize("is_ready", [True, False], ids=["request-ready", "recovery-pending"])
def test_legacy_hot_journal_reports_extended_code_and_maintenance_recovers(tmp_path, is_ready):
    inbox = tmp_path / "requests" / "pending"
    index = recovery.RecoveryPendingIndex(tmp_path)
    if is_ready:
        inbox.mkdir(parents=True)
        path = ready._database(inbox)
        with closing(sqlite3.connect(path)) as db, db:
            initialize_ready_index(db)
    else:
        path = index.path
        index.begin("receipt", "committed")
        discard_budgeted_writer(path)

    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        db.execute("CREATE TABLE crash_probe (value BLOB)")
        db.execute("INSERT INTO crash_probe VALUES ('committed')")

    # Cache spill 确保在子进程退出前数据库已修改，SQLite 必须恢复原行。
    code = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=3')
db.execute('BEGIN IMMEDIATE')
db.execute("UPDATE crash_probe SET value='uncommitted'")
db.executemany('INSERT INTO crash_probe VALUES (?)', [(b'x' * 4096,)] * 100)
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, os.fspath(path)], check=True, timeout=15)

    with pytest.raises(ProjectionReadUnavailableError) as caught:
        if is_ready:
            ready.select_ready_requests(inbox)
        else:
            index.page("receipt")
    error = caught.value
    assert (error.database, error.operation) == (path.name, "query")
    assert (error.sqlite_errorcode, error.sqlite_errorname) == (776, "SQLITE_READONLY_ROLLBACK")
    assert error.retryable and error.reason == "sqlite_hot_journal"
    assert path.with_name(path.name + "-journal").exists()

    if is_ready:
        ready.reconcile_ready_slice(inbox)
    else:
        index.refresh("receipt", tmp_path / "input_receipts")
        assert [key for key, _ in index.page("receipt")] == ["committed"]

    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT value FROM crash_probe").fetchall() == [("committed",)]
    assert not path.with_name(path.name + "-journal").exists()


def test_legacy_read_lock_defers_wal_migration_until_next_slice(tmp_path):
    inbox = tmp_path / "requests" / "pending"
    inbox.mkdir(parents=True)
    path = ready._database(inbox)
    with closing(sqlite3.connect(path)) as reader:
        with reader:
            initialize_ready_index(reader)
        reader.execute("BEGIN")
        assert reader.execute("PRAGMA user_version").fetchone() == (3,)

        deferrals = []
        assert ready.reconcile_ready_slice(inbox, on_deferred=deferrals.append)
        assert len(deferrals) == 1 and deferrals[0].sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        reader.rollback()

    ready.reconcile_ready_slice(inbox)
    with recovery.private_projection_connection(path, read_only=True) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA user_version").fetchone() == (3,)


def test_readiness_writer_keeps_orphaned_wal_attached_to_its_original_generation(tmp_path):
    path = tmp_path / "request-ready.sqlite3"
    code = """
import os, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE projection (value INTEGER)')
    db.execute('INSERT INTO projection VALUES (1)')
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, os.fspath(path)], check=True, timeout=15)
    path.rename(tmp_path / "detached.sqlite3")
    leaves = [path.with_name(path.name + suffix) for suffix in ("-wal", "-shm")]
    before = [leaf.read_bytes() for leaf in leaves]
    for _ in range(2):
        with pytest.raises(RuntimeDatabaseRecoveryRequired) as caught, recovery.private_projection_connection(path):
            pytest.fail("SQLite must not open an unverified generation")
        assert caught.value.reason == "connection_generation_conflict"
        assert caught.value.effect_outcome == "not_started"
    assert runtime_db_recovery_pending(path)
    assert not path.exists()
    assert [leaf.read_bytes() for leaf in leaves] == before
