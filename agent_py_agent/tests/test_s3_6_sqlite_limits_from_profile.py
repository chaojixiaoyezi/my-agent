"""S3-6：SQLite 上限由容量画像派生。

锁定：
- 没有 apply 的进程（CLI、runner、测试）只按常数，来源为 constants。
- Gateway 启动后按总方案 §2.2 的派生值生效，现值为下限（60TUI-W1 起每库上限 4×C=72、每库缓存 18 高于现值 16）；
  普通车道的准入与缓存确实按生效值判定，续租/控制车道的保留上限不变。
- 运行时 SQLite 未含 WAL-reset 修复时，连接与缓存上限保持常数并说明原因（§2.4-1），FD 预留照常派生。
- 派生的 FD 预留至多占 F 的 1/4：NOFILE 抬不上去（F=256）时普通连接仍能打开；生效的预留真实参与 FD 准入。
- /status health 的 sqlite 段与 FD 清点公布生效值。
"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common import runtime_manifest
from agent_py_agent.agent.gateway_parts import status_health
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred
from agent_py_agent.cli import gateway_process

GIB = 1024 ** 3
CONSTANTS = {"per_db": 24, "per_process": 128, "cache_per_db": 16, "cache_per_process": 96, "fd_reserve": 64}
# 总方案 §2.2 表的 macOS 18C/128G（F=245,760）一列；60TUI-W1 起每库上限 clamp(4×C, 24, 288/4)=72，每库缓存 72/4=18。
MACOS = {"per_db": 72, "per_process": 288, "cache_per_db": 18, "cache_per_process": 144, "fd_reserve": 3840}


# 函数用途: 每个用例结束时恢复本进程的生效上限，并使用独立的容量账本。
@pytest.fixture(autouse=True)
def isolated_limits(monkeypatch):
    monkeypatch.setattr(sqlite_pool, "_APPLIED_LIMITS", sqlite_pool._APPLIED_LIMITS)
    monkeypatch.setattr(sqlite_pool, "_CAPACITY", sqlite_pool._CapacityLedger())


def _macos_profile():
    return cp.derive_capacity(18, 128 * GIB, 245760)


def _values(limits):
    return {key: limits[key] for key in CONSTANTS}


# 函数用途: 只记账、不开文件（fds=0），逐库预约到被拒；返回每库获准数（进程级上限先于每库上限判定，
#   撞到进程上限的那一库计到拒绝为止）与总数。
def _admission(tmp_path, databases):
    per_db, total = [], 0
    for index in range(databases):
        count = 0
        while True:
            try:
                sqlite_pool.reserve_sqlite_connection(tmp_path / f"db{index}.sqlite", fds=0)
            except RuntimeDatabaseDeferred as error:
                if error.reason == "sqlite_connection_capacity_process":
                    return [*per_db, count], total
                assert error.reason == "sqlite_connection_capacity_database"
                break
            count += 1
            total += 1
        per_db.append(count)
    return per_db, total


def test_processes_without_the_profile_use_the_constants(tmp_path):
    limits = sqlite_pool.sqlite_capacity_limits()
    assert _values(limits) == CONSTANTS and limits["source"] == "constants" and limits["reasons"] == []
    assert _admission(tmp_path, 8) == ([24, 24, 24, 24, 24, 8], 128)


def test_profile_limits_govern_admission_with_constants_as_floors(tmp_path):
    limits = sqlite_pool.apply_sqlite_capacity_profile(_macos_profile(), wal_reset_fixed=True)
    assert _values(limits) == MACOS and limits["source"] == "capacity_profile" and limits["reasons"] == []
    # 60TUI-W1：每库 72 = 进程上限 288 的 1/4，第 4 个库用满进程上限。
    assert _admission(tmp_path / "ordinary", 9) == ([72] * 4, 288)
    with sqlite_pool.sqlite_capacity_class("renewal"):
        assert _admission(tmp_path / "renewal", 5) == ([2, 2, 2, 2], 8)


def test_cache_admission_follows_the_applied_limits(tmp_path):
    ledger = sqlite_pool._CAPACITY
    path = sqlite_pool._absolute(tmp_path / "cache.sqlite")
    ticket = sqlite_pool.reserve_sqlite_connection(path, fds=0)
    ticket.opened()
    ledger.cache_total = 100
    assert not sqlite_pool.sqlite_cache_has_room(path) and ticket.offer_cache() is False
    sqlite_pool.apply_sqlite_capacity_profile(_macos_profile(), wal_reset_fixed=True)
    assert sqlite_pool.sqlite_cache_has_room(path) and ticket.offer_cache() is True
    ledger.cached[path] = 18
    assert not sqlite_pool.sqlite_cache_has_room(path)


def test_wal_reset_affected_sqlite_keeps_the_connection_limits(tmp_path):
    limits = sqlite_pool.apply_sqlite_capacity_profile(_macos_profile(), wal_reset_fixed=False)
    assert _values(limits) == {**CONSTANTS, "fd_reserve": 3840}
    assert limits["source"] == "capacity_profile" and limits["reasons"] == ["sqlite_wal_reset_affected"]
    assert _admission(tmp_path, 8) == ([24, 24, 24, 24, 24, 8], 128)


def test_fd_reserve_follows_the_profile_but_never_takes_the_whole_budget(tmp_path, monkeypatch):
    assert cp.derive_capacity(18, 128 * GIB, 256)["fd_reserve"] == {"value": 64, "bound": "fd_budget"}
    assert cp.derive_capacity(18, 128 * GIB, 512)["fd_reserve"] == {"value": 128, "bound": "fd_budget"}
    assert cp.derive_capacity(18, 128 * GIB, 1024)["fd_reserve"] == {"value": 256, "bound": "floor"}
    monkeypatch.setattr(sqlite_pool, "_open_fds", lambda: list(range(20)))
    monkeypatch.setattr(sqlite_pool, "FD_SAMPLE_INTERVAL_SECONDS", 0)
    # NOFILE 抬不上去：F=256 派生的预留不会把普通连接的 FD 全部划走。
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 256)
    sqlite_pool.apply_sqlite_capacity_profile(cp.derive_capacity(18, 128 * GIB, 256), wal_reset_fixed=True)
    assert sqlite_pool.sqlite_capacity_limits()["fd_reserve"] == 64
    sqlite_pool.reserve_sqlite_connection(tmp_path / "low.sqlite").release()
    # 生效的预留真实参与 FD 准入：20 个已开 FD + 4 + 3840 > 3850。
    monkeypatch.setattr(sqlite_pool, "_fd_soft_limit", lambda: 3850)
    sqlite_pool.apply_sqlite_capacity_profile(_macos_profile(), wal_reset_fixed=True)
    with pytest.raises(RuntimeDatabaseDeferred, match="fd_reserve_exhausted"):
        sqlite_pool.reserve_sqlite_connection(tmp_path / "high.sqlite")
    with sqlite_pool.sqlite_capacity_class("control"):
        sqlite_pool.reserve_sqlite_connection(tmp_path / "control.sqlite").release()


@pytest.mark.parametrize("fixed", [True, False], ids=["wal_reset_fixed", "wal_reset_affected"])
def test_gateway_startup_applies_the_profile_and_status_publishes_it(fixed, monkeypatch, capsys):
    monkeypatch.setattr(cp, "_PROFILE", None)
    monkeypatch.setattr(cp, "raise_nofile_soft_limit", lambda: {
        "before": 256, "hard": None, "platform_cap": 245760, "requested": 245760, "attempts": [],
        "effective": 245760, "reason": "raised", "usable": 245760})
    monkeypatch.setattr(cp, "effective_cpu_count", lambda: (18, "physical", []))
    monkeypatch.setattr(cp, "effective_memory_bytes", lambda: (128 * GIB, "physical", []))
    monkeypatch.setattr(cp, "_somaxconn", lambda: 128)
    monkeypatch.setattr(runtime_manifest, "sqlite_wal_reset_fixed", lambda version: fixed)
    gateway_process._initialize_capacity_profile()
    assert sqlite_pool.sqlite_capacity_limits()["source"] == "constants"
    gateway_process._apply_sqlite_capacity_limits()
    expected = MACOS if fixed else {**CONSTANTS, "fd_reserve": 3840}
    reasons = [] if fixed else ["sqlite_wal_reset_affected"]
    published = status_health._sqlite_summary()["limits"]
    assert _values(published) == expected and published["reasons"] == reasons
    fds = sqlite_pool.connection_budget_snapshot()["fds"]
    assert fds["total"] is None or fds["reserve"] == 3840
    lines = [line for line in capsys.readouterr().out.splitlines() if line.startswith("[gateway-sqlite-limits]")]
    assert lines == ["[gateway-sqlite-limits] per_db=%(per_db)s per_process=%(per_process)s "
                     "cache_per_db=%(cache_per_db)s cache_per_process=%(cache_per_process)s "
                     "fd_reserve=%(fd_reserve)s reasons=" % expected + (",".join(reasons) or "-")]


def test_gateway_run_applies_the_limits_right_after_the_profile():
    names = gateway_process._cmd_gateway_run_timed.__code__.co_names
    assert names.index("_initialize_capacity_profile") < names.index("_apply_sqlite_capacity_limits")
