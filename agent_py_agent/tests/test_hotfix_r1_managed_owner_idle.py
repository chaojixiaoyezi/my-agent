"""受管 owner 调度轮询与异步空闲回收的交错回归。"""
import time
from contextlib import ExitStack

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool, PoolCapacityExceededError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gw_stress_remediation_cold_owner import managed_host  # noqa: F401


@pytest.mark.parametrize("activity", ["poll", "touch", "pin"])
def test_managed_owner_idle_retirement_after_scheduler_sync(managed_host, monkeypatch, activity):  # noqa: F811
    supervisor = managed_host.supervisor
    owner = managed_host.owners["alice"]
    ordinary_owner = OwnerIdentity.provider_user("test", "ordinary")
    base = supervisor._base_agent
    root = base.home_paths.root
    shared = supervisor._owner_pool = OwnerScopedAgentPool(base.config, root, max_agents=1)
    managed = supervisor._managed_owner_pool = ManagedOwnerPool(
        root, host_options=base.config, shared_pool=shared, max_agents=1,
    )
    assert supervisor._registry.record(owner)
    agent = managed.get(owner)
    supervisor._sync_owner_schedulers()
    assert id(agent) in supervisor._owner_schedulers
    with pytest.raises(PoolCapacityExceededError):
        shared.get(ordinary_owner)

    # 第一拍先记录空闲代次和时间戳，再按正常顺序执行受管 owner 调度同步。
    now = time.monotonic() + base.config.owner_agent_idle_seconds + 1
    monkeypatch.setattr(time, "monotonic", lambda: now)
    owner_retention.tick_owner_retirement(supervisor, slow_seconds=1)
    maintenance = supervisor._owner_retire_maintenance
    facts, _, _ = maintenance.future.result(timeout=5)
    assert [candidate.agent for candidate in facts] == [agent]
    supervisor._sync_owner_schedulers()
    assert id(agent) in supervisor._owner_schedulers

    with ExitStack() as leases:
        if activity == "touch":
            assert managed.get_cached_only(owner, touch=True) is agent
        elif activity == "pin":
            assert leases.enter_context(managed.pin(agent)) is agent

        # 下一拍消费原回收证明。真活动或现有租约应保住实例，单纯轮询则释放共享槽位。
        owner_retention.tick_owner_retirement(supervisor, slow_seconds=1)
        maintenance.future.result(timeout=5)
        if activity == "poll":
            assert managed.peek(owner) is None
            assert not supervisor._registry.snapshot()
            assert id(agent) not in supervisor._owner_schedulers
            assert shared.get(ordinary_owner) is not None
        else:
            assert managed.peek(owner) is agent
            assert supervisor._registry.snapshot() == [owner]
            assert id(agent) in supervisor._owner_schedulers
            with pytest.raises(PoolCapacityExceededError):
                shared.get(ordinary_owner)
