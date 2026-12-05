"""回执车道在连接物理关闭期间可继续运行，物理确认责任由原存储工位保留。"""
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.tests.test_conveyor_m18_control_operation_retention import _receipt


@pytest.fixture(autouse=True)
def _isolated_sqlite_pool(monkeypatch):
    # 空闲连接登记与其缓存票据必须属于同一测试，避免继承前一台 Gateway 的缓存占用。
    registry = sqlite_pool._Registry()
    # 测试让回执维护车道发起退休，借用连接时的自动退休不参与这次交错。
    registry.next_retirement = float("inf")
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    yield
    registry.retire_idle(float("inf"))


def _dispatcher(tmp_path):
    dispatcher = object.__new__(_RequestDispatcher)
    dispatcher.paths = gateway_paths_from_root(tmp_path / "gateway")
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(
        gateway_control_operation_retention_days=7, retention_scan_slice_entries=64, retention_scan_slice_ms=100))
    dispatcher._next_connection_budget_log_at = float("inf")
    return dispatcher


def _pool(path):
    return sqlite_pool.PooledSqlite(path, verify_open=lambda: sqlite3.connect(
        path, check_same_thread=False, cached_statements=0), ensure_schema=lambda _: None)


def test_original_receipt_lane_runs_while_one_idle_physical_close_waits(tmp_path):
    dispatcher = _dispatcher(tmp_path)
    pool, active = _pool(tmp_path / "original.sqlite"), _pool(tmp_path / "live.sqlite")
    with pool.checkout() as original:
        pass
    (entry,) = sqlite_pool._REGISTRY.entries[pool.path]
    entry.idle_since = 0.0
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    calls, errors = [], []

    def slow_close(_connection):
        calls.append(threading.current_thread().name)
        entered.set()
        assert release.wait(15)

    def drive():
        try:
            dispatcher._retain_control_operations_once()
        except BaseException as exc:
            errors.append(exc)
        finally:
            returned.set()

    entry.prepare_close = slow_close
    caller = threading.Thread(target=drive)
    with active.checkout() as neighbor:
        try:
            caller.start()
            assert entered.wait(6) and returned.wait(2)
            future = sqlite_pool._REGISTRY.retirement_future
            assert future is not None and not future.done()
            assert not sqlite_pool.physical_sqlite_close_confirmed(original)
            receipt = _receipt(dispatcher.paths, "while-close-is-held")
            for _ in range(4):
                dispatcher._retain_control_operations_once()
                assert sqlite_pool._REGISTRY.retirement_future is future
            assert not receipt.exists()
            assert neighbor.execute("SELECT 1").fetchone() == (1,)
        finally:
            release.set()
            caller.join(timeout=6)
    assert not caller.is_alive() and not errors
    future.result(timeout=6)
    assert sqlite_pool.physical_sqlite_close_confirmed(original)
    assert calls == ["storage-idle-retirement"]


def test_failed_scheduled_close_keeps_physical_and_propagates_to_next_maintenance(tmp_path):
    dispatcher = _dispatcher(tmp_path)
    pool = _pool(tmp_path / "retry.sqlite")
    with pool.checkout() as connection:
        pass
    (entry,) = sqlite_pool._REGISTRY.entries[pool.path]
    entry.idle_since = 0.0
    attempts = []

    def fail_once(_connection):
        attempts.append(True)
        if len(attempts) == 1:
            raise OSError("injected physical close failure")

    entry.prepare_close = fail_once
    dispatcher._retain_control_operations_once()
    future = sqlite_pool._REGISTRY.retirement_future
    with pytest.raises(OSError, match="injected physical close failure"):
        future.result(timeout=6)
    assert not sqlite_pool.physical_sqlite_close_confirmed(connection)
    assert entry in sqlite_pool._REGISTRY.entries[pool.path]
    with pytest.raises(OSError, match="injected physical close failure"):
        dispatcher._retain_control_operations_once()
    dispatcher._retain_control_operations_once()
    sqlite_pool._REGISTRY.retirement_future.result(timeout=6)
    assert sqlite_pool.physical_sqlite_close_confirmed(connection)
    assert len(attempts) == 2 and pool.path not in sqlite_pool._REGISTRY.entries
