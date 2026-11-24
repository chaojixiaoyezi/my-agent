"""S3-4：普通 SQLite 连接准入改为有界 FIFO 等待，事务内不等待。

锁定：
- 普通车道碰到每库上限时不再立即拒绝：等到别人归还就准入；等待有上限，到期仍以原原因拒绝（not_started）。
- 非阻塞打开（timeout=0）、existing_only 那样传 admission_wait_seconds=0 的调用方保持立即判定。
- 本线程借出着处在事务中的受管连接（运行库连接或池的写借出）时不等待，拒绝上标 skipped_in_transaction。
- 等待可被取消提前结束，调用方看到的仍是 RuntimeDatabaseDeferred。
- 仍会在事务内等待的旧路径（只读投影）由断言计数 wait_in_transaction 暴露；/status 公布准入计数。
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db.recovery_guard import (
    RuntimeDatabaseDeferred,
    guarded_runtime_connect,
)

_WAIT = 0.4


# 函数用途: 每库只许 1 条连接、独立账本，等待上限缩到 _WAIT 秒。
@pytest.fixture(autouse=True)
def one_per_database(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "SQLITE_CONNECTIONS_PER_DB_COUNT", 1)
    monkeypatch.setattr(sqlite_pool, "SQLITE_POOLED_CAPACITY_WAIT_SECONDS", _WAIT)


def _counts():
    return health_metrics.SQLITE_ADMISSION.snapshot()


def _delta(before, label):
    return _counts().get(label, 0) - before.get(label, 0)


def _hold(path):
    return sqlite_pool.reserve_sqlite_connection(path, fds=0)


def _open_and_close(path):
    sqlite_pool.open_budgeted_sqlite(path).close()  # 在创建线程里关闭
    return "opened"


def _in_thread(target):
    box = {}

    def run():
        started = time.monotonic()
        try:
            box["value"] = target()
        except BaseException as error:  # noqa: BLE001 - 交给主线程断言
            box["error"] = error
        box["elapsed"] = time.monotonic() - started

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


def test_ordinary_open_waits_for_a_release_instead_of_refusing(tmp_path):
    path = tmp_path / "busy.sqlite"
    before = _counts()
    holder = _hold(path)
    thread, box = _in_thread(lambda: _open_and_close(path))
    time.sleep(0.1)
    assert thread.is_alive()  # 排队等待，而不是立即拒绝
    holder.release()
    thread.join(5)
    assert box.get("value") == "opened", box
    assert _delta(before, "waited_admitted") == 1


def test_wait_is_bounded_and_refuses_with_the_original_reason(tmp_path):
    path = tmp_path / "full.sqlite"
    before = _counts()
    holder = _hold(path)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeDatabaseDeferred) as refused:
            guarded_runtime_connect(path, lambda: sqlite3.connect(path))
        elapsed = time.monotonic() - started
    finally:
        holder.release()
    assert refused.value.reason == "sqlite_connection_capacity_database"
    assert refused.value.effect_outcome == "not_started"
    assert _WAIT * 0.9 <= elapsed < _WAIT + 2.0
    assert _delta(before, "waited_refused") == 1


@pytest.mark.parametrize("opener", ["budgeted_timeout_0", "guarded_wait_0"])
def test_non_blocking_callers_keep_the_immediate_decision(tmp_path, opener):
    path = tmp_path / "nonblocking.sqlite"
    holder = _hold(path)
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity_database"):
            if opener == "budgeted_timeout_0":
                sqlite_pool.open_budgeted_sqlite(path, timeout=0)
            else:
                guarded_runtime_connect(path, lambda: sqlite3.connect(path), admission_wait_seconds=0.0)
        assert time.monotonic() - started < _WAIT / 2
    finally:
        holder.release()


@pytest.mark.parametrize("holder_kind", ["runtime_connection", "pooled_write"])
def test_caller_inside_a_transaction_is_refused_without_waiting(tmp_path, holder_kind):
    full, own = tmp_path / "full.sqlite", tmp_path / "own.sqlite"
    before = _counts()
    holder = _hold(full)
    try:
        if holder_kind == "runtime_connection":
            conn = guarded_runtime_connect(own, lambda: sqlite3.connect(own, isolation_level=None))
            conn.execute("BEGIN IMMEDIATE")
            try:
                assert sqlite_pool.thread_holds_sqlite_transaction()
                started = time.monotonic()
                with pytest.raises(RuntimeDatabaseDeferred) as refused:
                    sqlite_pool.open_budgeted_sqlite(full)
            finally:
                conn.execute("ROLLBACK")
                recovery_guard.close_runtime_connection(conn)
        else:
            pool = sqlite_pool.PooledSqlite(
                own, verify_open=lambda: sqlite3.connect(own, check_same_thread=False, cached_statements=0),
                ensure_schema=lambda db: None)
            with pool.checkout(write=True):
                assert sqlite_pool.thread_holds_sqlite_transaction()
                started = time.monotonic()
                with pytest.raises(RuntimeDatabaseDeferred) as refused:
                    sqlite_pool.open_budgeted_sqlite(full)
        elapsed = time.monotonic() - started
    finally:
        holder.release()
    assert refused.value.reason == "sqlite_connection_capacity_database"
    assert refused.value.admission_wait == "skipped_in_transaction" and elapsed < _WAIT / 2
    assert _delta(before, "skipped_in_transaction") == 1 and _delta(before, "wait_in_transaction") == 0
    assert not sqlite_pool.thread_holds_sqlite_transaction()


def test_cancellation_ends_the_wait_with_the_admission_refusal(tmp_path):
    path = tmp_path / "cancel.sqlite"
    holder = _hold(path)
    token = CancellationToken()

    def open_bound():
        with bind_cancellation_token(token):
            return _open_and_close(path)

    try:
        thread, box = _in_thread(open_bound)
        time.sleep(0.05)
        token.cancel("stop")
        thread.join(5)
    finally:
        holder.release()
    assert isinstance(box.get("error"), RuntimeDatabaseDeferred), box
    assert box["error"].reason == "sqlite_connection_capacity_database" and box["elapsed"] < _WAIT


def test_readonly_wait_inside_a_transaction_trips_the_assertion_counter(tmp_path):
    full, own = tmp_path / "full.sqlite", tmp_path / "own.sqlite"
    before = _counts()
    holder = _hold(full)
    conn = guarded_runtime_connect(own, lambda: sqlite3.connect(own, isolation_level=None))
    conn.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(RuntimeDatabaseDeferred):
            sqlite_pool.reserve_readonly_sqlite_connection(full, deadline=time.monotonic() + 0.1)
    finally:
        conn.execute("ROLLBACK")
        recovery_guard.close_runtime_connection(conn)
        holder.release()
    assert _delta(before, "wait_in_transaction") == 1
    admission = status_health._sqlite_summary()["admission"]
    assert admission.get("wait_in_transaction", 0) >= 1
    assert admission.get("attempt_refused:sqlite_connection_capacity_database", 0) >= 1


@pytest.mark.parametrize(("existing_only", "expected"), [(True, 0.0), (False, None)])
def test_existing_only_runtime_open_never_waits_for_admission(tmp_path, monkeypatch, existing_only, expected):
    from types import SimpleNamespace

    from agent_py_agent.agent.runtime_db import schema

    seen = []

    def refuse(path, connect, **options):
        seen.append(options.get("admission_wait_seconds"))
        raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database")

    monkeypatch.setattr(schema, "guarded_runtime_connect", refuse)
    db_path = tmp_path / "runtime.db"
    db_path.touch()
    owner = SimpleNamespace(db_path=db_path, read_only=False, existing_only=existing_only)
    with pytest.raises(RuntimeDatabaseDeferred):
        schema.RuntimeSchemaMixin._runtime_connect(owner)
    assert seen == [expected]
