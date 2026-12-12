"""S3 复审 P2 收口（D-P2-1/3/5/6/7/8）。

- D-P2-1：open_budgeted_sqlite 的 before_connect 在准入之后、打开之前调用；运行列表投影的"打开前 FD 快照"改在这里取，
  快照与打开之间不再夹着准入等待。
- D-P2-3：非阻塞的唤醒任务索引初始化（新建与从 canonical 重建两条路）持着排他门，打开临时库时不在容量准入上等（timeout=0）。
- D-P2-5：不等待（wait=0）的普通打开也先回收一条闲置连接再试一次，只是不排队。
- D-P2-6：借用期间记过语句错误的池连接不放回共享空闲栈。
- D-P2-7：执行详情的结束时刻读不成时间时按未命中处理，不抛 ValueError。
- D-P2-8：工具批部分提交失败、等已提交项之前，同样归还本线程作用域的空闲缓存连接。
"""
from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import store_wake_publication
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.business_execution_observation import (
    execution_lifecycle,
)
from agent_py_agent.agent.conversation.store_layout import ConversationStorage
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection
from agent_py_agent.agent.io.sqlite_scope import (
    scoped_connection,
    sqlite_connection_factory,
    sqlite_connection_scope,
)
from agent_py_agent.agent.tooling import owner_tool_scheduler
from agent_py_agent.agent.workflows import run_summary_index
from agent_py_agent.tests.test_s2_6c_archived_history_hint import (  # noqa: F401 - archived 是夹具
    _execution,
    _lifecycle_service,
    archived,
)


@pytest.fixture
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", 0.4)


def _admission_order(monkeypatch, order):
    real = sqlite_pool.reserve_sqlite_connection_waiting

    def reserve(*args, **kwargs):
        ticket = real(*args, **kwargs)
        order.append("admitted")
        return ticket

    monkeypatch.setattr(sqlite_pool, "reserve_sqlite_connection_waiting", reserve)


# D-P2-1
def test_before_connect_runs_after_admission(tmp_path, monkeypatch):
    order = []
    _admission_order(monkeypatch, order)
    sqlite_pool.open_budgeted_sqlite(tmp_path / "hook.sqlite", before_connect=lambda: order.append("snapshot")).close()
    assert order == ["admitted", "snapshot"]


def test_run_list_projection_takes_its_fd_snapshot_after_admission(tmp_path, monkeypatch):
    order = []
    _admission_order(monkeypatch, order)
    real_witness = run_summary_index.lowest_free_descriptor
    real_connect = sqlite3.connect

    def observe_fd_witness():
        order.append("witness")
        return real_witness()

    def connect(target, **options):
        order.append("connect")
        return real_connect(target, **options)

    monkeypatch.setattr(run_summary_index, "lowest_free_descriptor", observe_fd_witness)
    monkeypatch.setattr(sqlite3, "connect", connect)
    owner = tmp_path / "owner"
    owner.mkdir(mode=0o700)
    with run_summary_index.index_connection(owner, "runs.sqlite3"):
        pass
    assert order[0] == "admitted" and order[-1] == "connect"
    witnesses = order[1:-1]
    if os.name == "posix":
        assert witnesses and all(item == "witness" for item in witnesses)
    else:
        assert not witnesses


# D-P2-3
def _record_temporary_opens(monkeypatch):
    seen, real = [], sqlite_pool.open_budgeted_sqlite

    def spy(path, *args, **options):
        if Path(path).name.startswith(".task-responsibility-"):
            seen.append(options.get("timeout"))
        return real(path, *args, **options)

    monkeypatch.setattr(sqlite_pool, "open_budgeted_sqlite", spy)
    return seen


@pytest.mark.parametrize(("blocking", "admission_wait"), [(False, 0), (True, 5.0)], ids=["nonblocking", "blocking"])
def test_wake_index_creation_waits_for_admission_only_when_blocking(tmp_path, monkeypatch, blocking, admission_wait):
    storage = ConversationStorage(tmp_path / "conversations")
    storage.wake_task_index_path.unlink()  # 缺索引、无旧账：初始化原子新建
    seen = _record_temporary_opens(monkeypatch)
    store_wake_publication._initialize_task_index(storage, blocking=blocking)
    assert seen == [admission_wait]
    assert store_wake_publication._task_index_coverage(storage) == "complete"


def test_nonblocking_wake_index_rebuild_defers_admission(tmp_path, monkeypatch):
    storage = ConversationStorage(tmp_path / "conversations")
    with closing(sqlite3.connect(storage.wake_task_index_path)) as db, db:
        db.execute("UPDATE metadata SET value='unknown' WHERE key='coverage'")  # 覆盖未知：初始化从 canonical 重建
    seen = _record_temporary_opens(monkeypatch)
    store_wake_publication._initialize_task_index(storage, blocking=False)
    assert seen == []
    assert store_wake_publication._task_index_coverage(storage) == "unknown"
    store_wake_publication._initialize_task_index(storage, blocking=True)
    assert seen == [5.0, 5.0]
    assert store_wake_publication._task_index_coverage(storage) == "complete"


def _pool(path, factory=sqlite3.Connection):
    return sqlite_pool.PooledSqlite(
        path, verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0, factory=factory),
        ensure_schema=lambda db: None)


# D-P2-5
def test_zero_wait_open_still_evicts_one_idle_connection(tmp_path, one_per_database):
    path = tmp_path / "zero-wait.sqlite"
    with _pool(path).checkout(write=True) as db:
        db.execute("SELECT 1").fetchone()
    # 借出已归还到共享空闲栈，额度仍被它占着。
    ticket = sqlite_pool.reserve_sqlite_connection_waiting(path, wait_seconds=0)
    ticket.release()


# D-P2-6
def test_pooled_connection_with_a_statement_error_is_not_reused(tmp_path):
    pool = _pool(tmp_path / "lease-error.sqlite", factory=TrackedSQLiteConnection)
    with pool.checkout() as db:
        first = db
        with pytest.raises(sqlite3.OperationalError):
            db.execute("SELEC 1")
    with pool.checkout() as db:
        assert db is not first
        assert db.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError):
        first.execute("SELECT 1")  # 记过错误的那条已物理关闭


# D-P2-7
def test_unparsable_ended_at_is_reported_as_not_found(archived):  # noqa: F811
    execution = {**_execution("gone"), "ended_at": "not-a-time"}
    with pytest.raises(BusinessError) as raised:
        execution_lifecycle(_lifecycle_service(archived), execution)
    assert raised.value.code == "OBSERVATION_NOT_FOUND"


# D-P2-8
def test_partial_submit_failure_releases_idle_connections_before_waiting(tmp_path, monkeypatch):
    observed = []
    real_settle = owner_tool_scheduler._settle_futures

    def settle(futures, **kwargs):
        scope = sqlite_scope._SQLITE_ACTIVE_SCOPE.get()
        observed.append(sum(not entry.in_use for entry in scope.entries.values()))
        return real_settle(futures, **kwargs)

    monkeypatch.setattr(owner_tool_scheduler, "_settle_futures", settle)
    path = tmp_path / "submit.db"

    def submit(item):
        if item == "second":
            raise RuntimeError("submit failed")
        from concurrent.futures import Future
        future = Future()
        future.set_result(item)
        return future

    with sqlite_connection_scope(True):
        with scoped_connection(path, False, lambda: sqlite3.connect(path, factory=sqlite_connection_factory())) as conn:
            conn.execute("SELECT 1").fetchone()
        with pytest.raises(RuntimeError, match="submit failed"):
            owner_tool_scheduler.execute_work_items(["first", "second"], submit)
    assert observed == [0]
