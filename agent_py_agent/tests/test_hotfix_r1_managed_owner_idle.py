"""受管 owner 调度轮询与异步空闲回收的交错回归。"""
import time
from contextlib import ExitStack
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent_py_agent.agent.gateway_parts import owner_retention
from agent_py_agent.agent.gateway_parts.managed_owner_runtime import ManagedOwnerPool
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool, PoolCapacityExceededError
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import GatewayRunContext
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
            assert leases.enter_context(managed.pin(agent, touch=False)) is agent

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


@pytest.mark.parametrize("poller", ["orphan", "curator", "both"])
def test_passive_maintenance_releases_managed_shared_slot(managed_host, monkeypatch, poller):  # noqa: F811
    supervisor = managed_host.supervisor
    owner = managed_host.owners["alice"]
    ordinary = OwnerIdentity.provider_user("test", "ordinary")
    base = supervisor._base_agent
    base.config.owner_agent_idle_seconds = 2
    root = base.home_paths.root
    shared = supervisor._owner_pool = OwnerScopedAgentPool(base.config, root, max_agents=1)
    managed = supervisor._managed_owner_pool = ManagedOwnerPool(
        root, host_options=base.config, shared_pool=shared, max_agents=1,
    )
    context = GatewayRunContext(agent=base, paths=base.home_paths, config_path=root / "config.yaml")
    reconciler = gateway_loops._GatewayOrphanReconciler(context)
    reconciler._owner_pool = shared
    reconciler._managed_owner_pool = managed
    assert supervisor._registry.record(owner)
    agent = managed.get(owner)
    with pytest.raises(PoolCapacityExceededError):
        shared.get(ordinary)

    now = time.monotonic() + 3
    monkeypatch.setattr(time, "monotonic", lambda: now)
    owner_retention.tick_owner_retirement(supervisor, slow_seconds=1)
    maintenance = supervisor._owner_retire_maintenance
    facts, _, _ = maintenance.future.result(timeout=5)
    assert [candidate.agent for candidate in facts] == [agent]

    if poller in ("orphan", "both"):
        assert reconciler.interval > 0
        # 控制器不再提供同步全扫；使用原登记身份进入生产巡检车道，不续空闲期。
        registered = reconciler._registry.hard_snapshot()
        assert owner in registered
        report = reconciler._sweep_owner(owner, "/".join(reconciler._owner_key(owner)))
        assert report["owner"] == "local/user/alice"
        assert report.get("state") != "owner_pool_unavailable"
        assert not any(report.get(key) for key in ("running_reclaimed", "watch_respawned", "orphans_revived"))
    if poller in ("curator", "both"):
        gateway_loops._pin_loaded_curator_agent(supervisor, agent, shared)
        try:
            assert id(agent) in supervisor._curator_pin_stacks
            curator = agent.memory_curator
            # 固定策展当地的午间，避免真实挂钟跨进日终任务的到期窗口。
            curator_zone = ZoneInfo(curator.timezone_name) if curator.timezone_name else None
            poll_at = datetime(2026, 1, 15, 12, tzinfo=curator_zone).astimezone()
            result = curator.run_if_due(now=poll_at)
            assert result.status == "not_due", result
            with pytest.raises(PoolCapacityExceededError):
                shared.get(ordinary)
        finally:
            gateway_loops._release_curator_pin(supervisor, id(agent))

    owner_retention.tick_owner_retirement(supervisor, slow_seconds=1)
    maintenance.future.result(timeout=5)
    assert managed.peek(owner) is None
    assert shared.get(ordinary) is not None
