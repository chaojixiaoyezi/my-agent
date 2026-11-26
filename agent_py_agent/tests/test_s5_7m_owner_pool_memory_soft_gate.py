# LLM: 真实 owner 池与登记本，单调时钟与持久事实读用替身；内存信号用可控样本函数与时钟，不读真实内存。
# 模块用途: 回归 S5-7 owner 池内存软闸：逼近预算时按 LRU 先逐出最冷的空闲非 pinned owner；pinned / 在途 / 有持久事实
#   的不逐出；没有可逐出 owner 时每拍只做有界的一次扫描；信号未知、未武装或余量充足时不提前逐出；/status 计数。
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import memory_headroom as mh
from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.owner_retention import release_idle_owner_agents
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, OwnerScopedAgentPool
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

GIB = 1024 ** 3
# 有效内存 100 GiB：新工作暂停水位 5 GiB，放行水位 8 GiB；低于 8 GiB 即算逼近预算。
MEMORY = 100 * GIB


class _Reader:
    def __init__(self, available):
        self.available, self.calls = available, 0

    def __call__(self):
        self.calls += 1
        if self.available is None:
            return mh._unavailable("test_unreadable")
        return {"available_bytes": int(self.available), "total_bytes": MEMORY, "footprint_bytes": 1,
                "source": "test", "error": ""}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    from agent_py_agent.agent import owner_scoped_pool as module
    from agent_py_agent.agent import owner_wake_discovery

    clock = [100.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(owner_wake_discovery, "_owner_has_hard_facts", lambda _home: False)
    monkeypatch.setattr(mh, "_GATE", None)
    config = AgentConfig(owner_agent_idle_seconds=60)
    pool = OwnerScopedAgentPool(config, tmp_path)
    pool._builder = lambda *_args: SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path))
    registry = ActiveOwnerRegistry()
    owners, agents, active, checked = [], [], set(), []
    for index, touched in enumerate((100.0, 110.0, 120.0, 130.0)):  # user0 最冷
        clock[0] = touched
        owner = OwnerIdentity.provider_user("test", f"user{index}")
        registry.record(owner)
        agents.append(pool.get(owner))
        owners.append(owner)

    def active_threads(identity):
        checked.append(identity)
        return 1 if identity in active else 0

    supervisor = SimpleNamespace(
        _base_agent=SimpleNamespace(config=config), _owner_pool=pool, _registry=registry,
        _active_threads_for_owner=active_threads, _curator_inflight={}, _owner_schedulers={},
    )
    clock[0] = 150.0  # 空闲 50 / 40 / 30 / 20 秒，都没到 owner_agent_idle_seconds=60
    reader = _Reader(50 * GIB)

    def arm():
        gate = mh.MemoryAdmissionGate(requested=500, memory_bytes=MEMORY, reader=reader, clock=lambda: 1000.0)
        monkeypatch.setattr(mh, "_GATE", gate)
        return gate

    return SimpleNamespace(pool=pool, owners=owners, agents=agents, supervisor=supervisor, clock=clock,
                           reader=reader, arm=arm, active=active, checked=checked)


def _resident(world):
    return [index for index, owner in enumerate(world.owners) if world.pool.peek(owner) is world.agents[index]]


def test_near_budget_the_coldest_idle_owner_goes_first(world, monkeypatch):
    monkeypatch.setattr(owner_retention, "OWNER_MEMORY_PRESSURE_SCAN_COUNT", 1)
    world.reader.available = 7 * GIB  # 高于暂停水位（新工作照常放行），低于放行水位：逼近预算
    gate = world.arm()
    assert release_idle_owner_agents(world.supervisor) == 1 and _resident(world) == [1, 2, 3]
    assert release_idle_owner_agents(world.supervisor) == 1 and _resident(world) == [2, 3]
    status = gate.status()
    assert status["state"] == "open" and status["under_pressure"] is True
    assert status["owner_pressure_evictions"] == 2 and world.reader.calls == 1


def test_pressure_keeps_owners_inside_the_idle_floor(world):
    world.clock[0] = 140.0  # user3 只空闲 10 秒，低于 OWNER_MEMORY_PRESSURE_IDLE_SECONDS
    world.reader.available = 1 * GIB
    world.arm()
    assert release_idle_owner_agents(world.supervisor) == 3 and _resident(world) == [3]


def test_pinned_active_and_durable_owners_are_never_evicted_under_pressure(world, monkeypatch, tmp_path):
    from agent_py_agent.agent import owner_wake_discovery

    world.reader.available = 1 * GIB
    world.arm()
    world.active.add(id(world.agents[0]))
    durable = tmp_path / "durable-owner"
    durable.mkdir()
    world.agents[2].home_paths = SimpleNamespace(owner_home_dir=durable)
    monkeypatch.setattr(owner_wake_discovery, "_owner_has_hard_facts", lambda home: Path(home) == durable)
    with world.pool.pin(world.agents[1], touch=False):
        assert release_idle_owner_agents(world.supervisor) == 1
    assert _resident(world) == [0, 1, 2]


def test_pressure_without_evictable_owners_scans_once_per_tick(world):
    world.clock[0] = 200.0  # 全部空闲超过 60 秒：常规回收先复核一遍
    world.reader.available = 1 * GIB
    gate = world.arm()
    world.active.update(id(agent) for agent in world.agents)
    scans = []
    real = world.pool.idle_candidates
    world.pool.idle_candidates = lambda seconds: scans.append(seconds) or real(seconds)
    for _ in range(3):
        before = len(world.checked)
        assert release_idle_owner_agents(world.supervisor) == 0
        # 每拍每个 owner 只复核一次：压力段跳过常规段已复核的候选，不重扫、不打转。
        assert len(world.checked) - before == 4
    assert len(scans) == 6 and world.reader.calls == 1
    assert _resident(world) == [0, 1, 2, 3] and gate.status()["owner_pressure_evictions"] == 0


@pytest.mark.parametrize("mode", ["unarmed", "unknown", "healthy"])
def test_no_early_eviction_without_a_known_low_signal(world, mode):
    if mode != "unarmed":
        world.reader.available = None if mode == "unknown" else 50 * GIB
        world.arm()
    assert release_idle_owner_agents(world.supervisor) == 0 and _resident(world) == [0, 1, 2, 3]


def test_normal_retention_unchanged_and_disabled_retention_stays_off(world):
    world.reader.available = 1 * GIB
    gate = world.arm()
    world.clock[0] = 175.0  # user0/user1 已过 60 秒走常规回收；user2/user3 只因内存压力提前逐出
    assert release_idle_owner_agents(world.supervisor) == 4 and _resident(world) == []
    assert gate.status()["owner_pressure_evictions"] == 2
    world.supervisor._base_agent = SimpleNamespace(config=SimpleNamespace(owner_agent_idle_seconds=0))
    for index, owner in enumerate(world.owners):
        world.agents[index] = world.pool.get(owner)
    world.clock[0] = 400.0
    assert release_idle_owner_agents(world.supervisor) == 0 and _resident(world) == [0, 1, 2, 3]
