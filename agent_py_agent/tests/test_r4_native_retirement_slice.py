"""连接退役分片在竞争下让出候选，已领取记录按物理关闭结算。"""

from __future__ import annotations

import gc
import queue
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import Future
from contextlib import closing
from weakref import WeakSet

import pytest

from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.storage_backend import StorageBackend


@pytest.fixture(autouse=True)
def isolate_retirement_state(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", sqlite_pool._Registry())
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, "_COLLECTED_RELEASES", queue.SimpleQueue())
    monkeypatch.setattr(sqlite_pool, "_EXTERNAL_POOLS", WeakSet())
    monkeypatch.setattr(sqlite_pool, "_ACTIVE_EXTERNAL_POOLS", OrderedDict())
    monkeypatch.setattr(sqlite_pool, "_EXTERNAL_IDLE_TICKET", None)
    # 这里直接驱动退役分片。屏蔽独立到期回调，避免测试的池被其它入口提前关闭。
    monkeypatch.setattr(sqlite_pool, "schedule_external_pool_retirement", lambda _deadline: None)
    monkeypatch.setattr(recovery_guard, "_PARKED", OrderedDict())
    # 进程级回收从全局 LRU 选记录，再回到同一代停放栈核销。
    monkeypatch.setattr(recovery_guard, "_PARKED_LRU", OrderedDict())
    monkeypatch.setattr(recovery_guard, "_PARKED_EPOCHS", {})
    monkeypatch.setattr(recovery_guard, "_UNCLOSED_PARKED", [])
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _seed(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL").close()
        conn.execute("CREATE TABLE proof (value INTEGER)").close()
        conn.commit()


def _native(path):
    _seed(path)
    return sqlite_pool.PooledSqlite(
        path,
        verify_open=lambda: sqlite3.connect(path, check_same_thread=False, cached_statements=0),
        ensure_schema=lambda _conn: None,
    )


def _parked(path):
    _seed(path)

    def open_connection():
        return sqlite_scope.connect_projection_sqlite(path, read_only=False, timeout=0)

    with sqlite_scope.scoped_connection(path, False, open_connection, shared="r4-retirement") as conn:
        with closing(conn.execute("SELECT count(*) FROM proof")) as cursor:
            assert cursor.fetchone() == (0,)
    with recovery_guard._PARKED_LOCK:
        [record] = [record for key, stack in recovery_guard._PARKED.items() if key[0] == path for record in stack]
        return record["conn"]


@pytest.fixture
def external(tmp_path):
    pytest.importorskip("sqlalchemy")
    backend = StorageBackend.for_path(tmp_path / "external.db")
    try:
        assert backend.scalar("SELECT 1") == 1
        [capacity] = sqlite_pool._external_pools()
        yield backend, capacity
    finally:
        backend.dispose()


def _slice(*, entries=1, now=float("inf")):
    return sqlite_pool.retire_idle_connections(
        now=now, max_entries=entries, deadline=time.monotonic() + 5,
    )


def _check_busy(lock, connection):
    reached = threading.Event()
    completed = Future()

    def sweep():
        reached.set()
        try:
            completed.set_result(_slice())
        except BaseException as error:
            completed.set_exception(error)

    worker = threading.Thread(target=sweep, daemon=True)
    try:
        with lock:
            worker.start()
            assert reached.wait(5)
            assert completed.result(timeout=1) == 0
            assert not sqlite_pool.physical_sqlite_close_confirmed(connection)
    finally:
        worker.join(6)
    assert not worker.is_alive()

    assert _slice() == 1
    assert sqlite_pool.physical_sqlite_close_confirmed(connection)


@pytest.mark.parametrize("kind", ["registry", "entry", "parked"])
def test_native_retirement_yields_to_busy_candidate(kind, tmp_path):
    if kind == "parked":
        _check_busy(recovery_guard._PARKED_LOCK, _parked(tmp_path / "parked.db"))
        return
    pool = _native(tmp_path / "native.db")
    with pool.checkout() as connection:
        pass
    registry = sqlite_pool._REGISTRY
    [entry] = registry.entries[pool.path]
    _check_busy(registry.lock if kind == "registry" else entry.lock, connection)


@pytest.mark.parametrize("kind", ["registry", "state", "queue"])
def test_external_retirement_yields_to_busy_candidate(kind, external):
    backend, capacity = external
    with capacity.lock:
        [record] = capacity.records.values()
    locks = {
        "registry": sqlite_pool._EXTERNAL_POOL_LOCK,
        "state": capacity.lock,
        "queue": backend.engine.pool._pool.mutex,
    }
    _check_busy(locks[kind], record.connection)


def test_retirement_slice_physically_closes_idle_and_preserves_leases(tmp_path, external):
    backend, capacity = external
    with capacity.lock:
        [external_first] = [record.connection for record in capacity.records.values()]
    pool = _native(tmp_path / "native.db")
    parked = _parked(tmp_path / "parked.db")
    with backend.connect() as external_live, pool.checkout() as native_live:
        # 先固定租期，再准备独立空闲连接，确保同一池中两种状态并存。
        assert external_live.connection.driver_connection is external_first
        assert backend.scalar("SELECT 1") == 1
        with capacity.lock:
            [external_idle] = [record.connection for record in capacity.records.values() if record.idle_since is not None]
        with pool.checkout() as native_idle:
            pass
        closed = [_slice() for _ in range(8)]
        assert sum(closed) == 3 and max(closed) == 1
        assert all(sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in (native_idle, parked, external_idle))
        with closing(native_live.execute("SELECT 1")) as cursor:
            assert cursor.fetchone() == (1,)
        assert external_live.exec_driver_sql("SELECT 1").scalar_one() == 1


def test_external_failed_close_is_counted_only_after_physical_confirmation(external, monkeypatch, caplog):
    _backend, capacity = external
    with capacity.lock:
        [record] = capacity.records.values()
        connection = record.connection
    close = capacity.close
    attempts = []

    def fail_first(conn):
        attempts.append(conn)
        if len(attempts) == 1:
            raise sqlite3.OperationalError("controlled failure before DBAPI close")
        close(conn)

    monkeypatch.setattr(capacity, "close", fail_first)
    assert _slice() == 0
    assert attempts == [connection]
    assert not sqlite_pool.physical_sqlite_close_confirmed(connection)
    with capacity.lock:
        assert id(connection) in capacity.records

    # pytest 保留异常栈及其 QueuePool owner；同步日志处理完就会释放这份测试专属引用。
    gc.collect()
    assert record.owner() is not None
    [failure] = [log for log in caplog.records if log.exc_info and isinstance(log.exc_info[1], sqlite3.OperationalError)]
    assert str(failure.exc_info[1]) == "controlled failure before DBAPI close"
    failure.exc_info = None
    gc.collect()
    assert record.owner() is None
    sqlite_pool.drain_collected_releases()
    assert attempts == [connection, connection]
    assert sqlite_pool.physical_sqlite_close_confirmed(connection)
    with capacity.lock:
        assert id(connection) not in capacity.records
