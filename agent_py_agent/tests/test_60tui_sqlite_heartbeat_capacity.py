"""60TUI-W1：runner 心跳停止探针不再每拍新开 runtime.db 物理连接；SQLite 每库上限可配置并受 FD 预算截断。

锁定：
- 无自有作用域的线程（心跳池）里，停止探针第一次新开、归还后停放；之后各拍（换线程也一样）借停放连接，不再新开。
  未声明停放的普通借用照旧每次新开、归还即关（对照）。
- 有自有作用域时并入原作用域缓存项：不另开连接、不声明停放标签，作用域结束照旧物理关闭。
- 借用期间出错的连接物理关闭、不停放，额度随之归还。
- 推迟（RuntimeDatabaseDeferred，如每库准入拒绝）不当停止、不打 traceback，按进程节流成一行摘要并带合并次数；
  其它读取失败照旧逐次带 traceback，也不当停止。
- 派生每库上限 clamp(4×C, 24, 进程上限/4)，低 NOFILE 宿主上仍在进程上限与 FD 预算之内。
- 配置键 sqlite_connections_per_db：auto 取派生值，显式值优先，二者都受 FD 预算（按每连接 4 个 FD 折算）截断；
  无画像取现值 24；Gateway 启动把生效值交给连接账本，WAL-reset 未修复时不生效。
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runner import session_pool
from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common import runtime_manifest
from agent_py_agent.agent.io import sqlite_pool, sqlite_scope
from agent_py_agent.agent.runtime_db import recovery_guard, schema
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.cli import gateway_process

GIB = 1024 ** 3
LOGGER = session_pool.__name__


# 函数用途: 每个用例使用独立的生效上限与推迟告警节流状态，结束时关掉本用例留下的停放连接。
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._APPLIED_LIMITS)
    monkeypatch.setattr(session_pool, "_RUNNER_STOP_DEFERRED_LOG", {"next_at": 0.0, "merged": 0})
    yield
    for path in {key[0] for key in tuple(recovery_guard._PARKED)}:
        recovery_guard.retire_parked_runtime_connections(path)


# 类用途: 记下运行库工厂每一次真实物理打开（都经代次门入口）。
class _Opens:
    def __init__(self, monkeypatch):
        self.connections = []
        real = schema.guarded_runtime_connect

        def counting(path, connect, **kwargs):
            conn = real(path, connect, **kwargs)
            self.connections.append(conn)
            return conn

        monkeypatch.setattr(schema, "guarded_runtime_connect", counting)


# 函数用途: 在一条新线程里执行（模拟心跳池里没有自有作用域的工位），把结果或异常交回主线程。
def _in_thread(function):
    result, errors = [], []

    def run():
        try:
            result.append(function())
        except BaseException as error:  # noqa: BLE001 交回主线程断言
            errors.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(30)
    assert not worker.is_alive()
    if errors:
        raise errors[0]
    return result[0]


def _ordinary_held(repo) -> int:
    return sqlite_pool._CAPACITY.by_db[("sqlite", sqlite_pool._absolute(repo.db_path), "ordinary")]


def _lease(repo) -> session_pool.RunnerSessionPoolLease:
    return session_pool.RunnerSessionPoolLease(manager=SimpleNamespace(runtime_db=repo), run_id="run-1",
                                               attempt_id="attempt-1")


def test_heartbeat_stop_probe_reuses_one_parked_runtime_connection_across_ticks(tmp_path, monkeypatch, caplog):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    opens = _Opens(monkeypatch)
    caplog.set_level(logging.WARNING, logger=LOGGER)
    lease = _lease(repo)
    # 记录缺失：读取失败不当停止；每拍换一条线程，只有第一拍真正新开，之后都借停放连接。
    assert [_in_thread(lambda: session_pool._relay_runner_stop(lease)) for _ in range(5)] == [False] * 5
    assert len(opens.connections) == 1
    assert recovery_guard.parked_runtime_connections_present()

    # 普通借用接着用心跳停放的那一条；谁都没停放时才新开，用完即关。
    def plain():
        with sqlite_scope.sqlite_connection_reuse():
            return repo.agent_run_for_run_id("run-1")

    assert [_in_thread(plain) for _ in range(2)] == [None, None]
    assert len(opens.connections) == 1

    for path in {key[0] for key in tuple(recovery_guard._PARKED)}:
        recovery_guard.retire_parked_runtime_connections(path)
    assert sqlite_pool.physical_sqlite_close_confirmed(opens.connections[0])
    assert [_in_thread(plain) for _ in range(2)] == [None, None]
    assert len(opens.connections) == 3
    assert not recovery_guard.parked_runtime_connections_present()
    assert all(sqlite_pool.physical_sqlite_close_confirmed(conn) for conn in opens.connections)
    assert _ordinary_held(repo) == 0


def test_stop_probe_inside_an_owned_scope_merges_without_parking(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    opens = _Opens(monkeypatch)

    def turn():
        with sqlite_scope.sqlite_connection_scope(True):
            repo.agent_run_for_run_id("run-1")
            with schema.parked_runtime_connection_reuse():
                assert schema._RUNTIME_PARKING_OPENER.get() is None
                return repo.agent_run_for_run_id("run-1"), repo.get_attempt("attempt-1")

    assert _in_thread(turn) == (None, None)
    assert len(opens.connections) == 1
    assert not recovery_guard.parked_runtime_connections_present()
    assert sqlite_pool.physical_sqlite_close_confirmed(opens.connections[0])
    assert _ordinary_held(repo) == 0


def test_stop_probe_connection_failing_mid_borrow_is_closed_not_parked(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    opens = _Opens(monkeypatch)

    def failing():
        with schema.parked_runtime_connection_reuse():
            with repo._runtime_connection() as conn:
                conn.execute("SELECT * FROM no_such_table")

    with pytest.raises(sqlite3.OperationalError):
        _in_thread(failing)
    assert len(opens.connections) == 1
    assert not recovery_guard.parked_runtime_connections_present()
    assert sqlite_pool.physical_sqlite_close_confirmed(opens.connections[0])
    assert _ordinary_held(repo) == 0


def test_deferred_stop_read_is_not_a_stop_and_logs_one_summary_without_traceback(caplog):
    class _DeferredRepo:
        def agent_run_for_run_id(self, run_id):
            raise RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                          effect_scope="database_connection_admission", effect_outcome="not_started")

    class _BrokenRepo:
        def agent_run_for_run_id(self, run_id):
            raise RuntimeError("runtime probe broken")

    caplog.set_level(logging.WARNING, logger=LOGGER)
    lease = _lease(_DeferredRepo())
    assert [session_pool._relay_runner_stop(lease) for _ in range(5)] == [False] * 5
    [record] = [item for item in caplog.records if item.name == LOGGER]
    assert record.exc_info is None
    assert "reason=sqlite_connection_capacity_database" in record.getMessage() and "merged=0" in record.getMessage()

    # 节流窗口到期（不睡眠，直接推进下一条可打印时刻）：下一条摘要带上期间合并的 4 次。
    caplog.clear()
    session_pool._RUNNER_STOP_DEFERRED_LOG["next_at"] = 0.0
    assert session_pool._relay_runner_stop(lease) is False
    [record] = [item for item in caplog.records if item.name == LOGGER]
    assert record.exc_info is None and "merged=4" in record.getMessage()

    # 非推迟的读取失败仍逐次带 traceback，同样不当停止。
    caplog.clear()
    assert session_pool._relay_runner_stop(_lease(_BrokenRepo())) is False
    [record] = [item for item in caplog.records if item.name == LOGGER]
    assert record.exc_info is not None


def test_per_db_cap_derivation_scales_with_cpus_and_stays_within_process_and_fd_budget():
    macos = cp.derive_capacity(18, 128 * GIB, 245760)
    assert macos["sqlite_db_max"] == {"value": 72, "bound": "formula"}
    assert macos["sqlite_db_max"]["value"] * 4 <= macos["sqlite_process_max"]["value"]
    # NOFILE 抬不上去（F=256）：每库上限仍不超过进程上限的 1/4，按每连接 4 个 FD 折算也在 FD 预算之内。
    low = cp.derive_capacity(18, 128 * GIB, 256)
    per_db, process = low["sqlite_db_max"]["value"], low["sqlite_process_max"]["value"]
    assert low["sqlite_db_max"]["bound"] == "fd_budget" and per_db <= max(1, process // 4)
    assert per_db * sqlite_pool.SQLITE_FDS_PER_CONNECTION_COUNT <= 256 - low["fd_reserve"]["value"]


def test_sqlite_connections_per_db_key_auto_explicit_and_fd_bound(monkeypatch):
    derived = cp.derive_capacity(18, 128 * GIB, 245760)
    monkeypatch.setattr(cp, "_PROFILE", {"inputs": {"nofile": {"usable": 245760}}, "derived": derived})

    def resolve(value):
        config = SimpleNamespace(**dict.fromkeys(cp.AUTO_CAPACITY_KEYS, cp.CAPACITY_AUTO))
        config.sqlite_connections_per_db = value
        return cp.resolve_config_capacity(config)["sqlite_connections_per_db"]

    assert resolve("auto") == {"requested": "auto", "effective": 72, "source": "auto", "reason": "formula"}
    assert resolve(200) == {"requested": 200, "effective": 200, "source": "explicit", "reason": "explicit"}
    fd_connections = (245760 - derived["fd_reserve"]["value"]) // sqlite_pool.SQLITE_FDS_PER_CONNECTION_COUNT
    assert resolve(10 ** 6) == {"requested": 10 ** 6, "effective": fd_connections, "source": "explicit",
                                "reason": "sqlite_fd_budget"}
    monkeypatch.setattr(cp, "_PROFILE", None)
    assert resolve("auto") == {"requested": "auto", "effective": 24, "source": "auto", "reason": "no_profile"}


def test_agent_config_defaults_to_the_floor_without_profile_and_rejects_values_below_it(monkeypatch):
    from agent_py_agent.agent.settings.config import AgentConfig

    monkeypatch.setattr(cp, "_PROFILE", None)
    assert AgentConfig().sqlite_connections_per_db == 24
    assert AgentConfig(sqlite_connections_per_db=96).sqlite_connections_per_db == 96
    with pytest.raises(ValueError):
        AgentConfig(sqlite_connections_per_db=23)


def test_gateway_hands_the_configured_per_db_cap_to_the_ledger(tmp_path, monkeypatch):
    derived = cp.derive_capacity(18, 128 * GIB, 245760)
    monkeypatch.setattr(cp, "capacity_profile_status", lambda: {"derived": derived})
    monkeypatch.setattr(runtime_manifest, "sqlite_wal_reset_fixed", lambda _version: True)
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())
    gateway_process._apply_sqlite_capacity_limits(SimpleNamespace(sqlite_connections_per_db=100))
    limits = sqlite_pool.sqlite_capacity_limits()
    assert (limits["per_db"], limits["cache_per_db"], limits["per_process"]) == (100, 25, 288)
    path = tmp_path / "owner.sqlite"
    for _ in range(100):
        sqlite_pool.reserve_sqlite_connection(path, fds=0)
    with pytest.raises(RuntimeDatabaseDeferred, match="sqlite_connection_capacity_database"):
        sqlite_pool.reserve_sqlite_connection(path, fds=0)
    # 没有冻结配置时沿用派生值；WAL-reset 未修复时运维值同样不生效。
    gateway_process._apply_sqlite_capacity_limits(None)
    assert sqlite_pool.sqlite_capacity_limits()["per_db"] == 72
    limits = sqlite_pool.apply_sqlite_capacity_profile(derived, wal_reset_fixed=False, per_db=100)
    assert limits["per_db"] == 24 and limits["reasons"] == ["sqlite_wal_reset_affected"]
