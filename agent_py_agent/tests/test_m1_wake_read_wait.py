"""The runtime notification reads through a real native close, within its existing deadline."""

import logging
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db import recovery_guard, schema
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli.gateway_loops import _OwnerWakeHints
from agent_py_agent.tests.test_s2w4_due_wakeup import context_for

OWNERS = [
    ("local", "main", "main", "owners/local/main"),
    ("feishu", "user", "ou_wake_wait_fixture", "owners/providers/feishu/users/ou_wake_wait_fixture"),
]


def _sqlite_error(error):
    return dict(
        type=type(error).__name__, reason=getattr(error, "reason", None),
        code=getattr(error, "sqlite_errorcode", None), name=getattr(error, "sqlite_errorname", None),
        detail=str(error),
    )


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_short_exclusive_hold_does_not_drop_the_immediate_wake_hint(tmp_path, monkeypatch, caplog, owner):
    """别处短暂独占整个库（真实场景：关掉最后一条连接约 2 毫秒）时，通知线程等它放开，当场登记提示。"""
    ctx, _, _ = context_for(tmp_path, owner_maintenance_scan_interval_seconds=60)
    path = tmp_path / owner[3] / "runtime.db"
    due = time.time() + 60
    repo = RuntimeRepository(path)
    hints = _OwnerWakeHints(ctx)
    repo.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=due)  # 提交通知要由已建好的提示端收到
    reading, finished = threading.Event(), threading.Event()
    read_header, refresh = schema._read_runtime_schema_generation, hints._refresh_runtime

    def announce_then_read(conn, *, metadata_present=None):
        if threading.current_thread() is hints._runtime_work_thread:
            reading.set()
        return read_header(conn, metadata_present=metadata_present)

    def refresh_then_tell(*args, **kwargs):
        try:
            return refresh(*args, **kwargs)
        finally:
            finished.set()

    # 时限放宽到秒级：这里验证等到了锁，不验证机器快慢。
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 30.0)
    monkeypatch.setattr(schema, "_read_runtime_schema_generation", announce_then_read)
    monkeypatch.setattr(hints, "_refresh_runtime", refresh_then_tell)
    try:
        with closing(_rollback_exclusive(path)) as exclusive, caplog.at_level(logging.WARNING):
            hints.start()
            assert reading.wait(30), "notification did not reach its first read"
            assert not finished.wait(0.05), "the read gave up while the database was still held"
            exclusive.rollback()
            assert finished.wait(30), "the read did not continue after the release"
        warnings = [row.getMessage() for row in caplog.records if "RUNTIME_WAKE_NOTICE_REFRESH_FAILED" in row.getMessage()]
        armed = hints.index.row(owner[:3])
        assert not warnings and armed is not None and armed.get("next_wake_at") == due
    finally:
        hints.close()


def _rollback_exclusive(path):
    writer = sqlite3.connect(path, timeout=0)
    try:
        assert writer.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        writer.execute("BEGIN EXCLUSIVE").close()
        writer.execute("UPDATE wake_queue SET retry_after=? WHERE root_task_id=?", (987, "wake-wait-fixture")).close()
    except BaseException:
        writer.close()
        raise
    return writer


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_wake_page_contention_exhausts_only_its_existing_deadline(tmp_path, monkeypatch, owner):
    path = tmp_path / owner[3] / "runtime.db"
    writer = RuntimeRepository(path)
    due = time.time() + 60
    wake = writer.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=due)
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    timeouts = []
    original = schema._read_runtime_schema_generation

    def observe(conn, *, metadata_present=None):
        timeouts.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return original(conn, metadata_present=metadata_present)

    with monkeypatch.context() as patch, closing(_rollback_exclusive(path)) as exclusive:
        patch.setattr(schema, "_read_runtime_schema_generation", observe)
        entered = time.monotonic()
        deadline = entered + 0.080
        with pytest.raises((sqlite3.OperationalError, ProjectionReadUnavailableError)) as caught:
            reader.runtime_wake_page(deadline=deadline)
        elapsed = (time.monotonic() - entered) * 1000.0
        error = _sqlite_error(caught.value)
        assert exclusive.in_transaction
        assert len(timeouts) == 1
        assert error["name"] == "SQLITE_BUSY" or error["reason"] in {"sqlite_read_busy", "projection_read_deadline"}
        # 只等一次，时长取自调用方剩下的时限；不设墙钟上限，慢机器的调度延迟不算失败。
        assert 0 < timeouts[0] <= 80 and elapsed >= 60
        exclusive.rollback()
    row, cursor = reader.runtime_wake_page(deadline=time.monotonic() + 1)
    assert (row["wake_id"], row["next_due_at"], row["retry_after"], cursor) == (wake["wake_id"], due, 0.0, None)


@pytest.mark.parametrize("owner", OWNERS, ids=["tui", "feishu"])
def test_existing_only_no_deadline_and_foreground_or_discovery_keep_zero_wait(tmp_path, monkeypatch, owner):
    path = tmp_path / owner[3] / "runtime.db"
    repo = RuntimeRepository(path)
    repo.upsert_wake(root_task_id="wake-wait-fixture", next_due_at=time.time() + 60)
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    waits = []
    original = schema._read_runtime_schema_generation

    def observe(conn, *, metadata_present=None):
        waits.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return original(conn, metadata_present=metadata_present)

    with monkeypatch.context() as patch, closing(_rollback_exclusive(path)) as exclusive:
        patch.setattr(schema, "_read_runtime_schema_generation", observe)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.next_runtime_wake()
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.runtime_wake_deadline_for_discovery(now=time.time(), deadline=time.monotonic() + 1)
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            reader.closed_gateway_task_binding(owner_id="fixture", task_id="fixture", run_id="fixture",
                                               agent_run_id="fixture", attempt_id="fixture", deadline=time.monotonic() + 1)
        assert waits == [0, 0, 0] and exclusive.in_transaction
        exclusive.rollback()


def test_existing_only_deadline_does_not_leave_a_longer_wait_on_reused_reader(tmp_path):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_reuse

    path = tmp_path / "runtime.db"
    writer = RuntimeRepository(path)
    with writer._short_parked_runtime_connection("fixture-reuse-writer") as conn:
        # Nudge a real WAL-backed transaction, so the original stable reader can be reused.
        conn.execute("CREATE TABLE fixture_scope (value INTEGER)").close()
        conn.commit()
    reader = RuntimeRepository(path, read_only=True, existing_only=True)
    try:
        with sqlite_connection_reuse():
            with reader._runtime_connection(deadline=time.monotonic() + 1, busy_wait=True) as timed:
                native = timed._target
                budget = timed.execute("PRAGMA busy_timeout").fetchone()[0]
            with reader._runtime_connection() as untimed:
                assert untimed._target is native
                assert untimed.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        assert 0 < budget <= 1000
    finally:
        recovery_guard.retire_parked_runtime_connections(path)
