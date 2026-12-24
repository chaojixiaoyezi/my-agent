"""空闲优化不得吞掉本拍新发布的续作，游标装载也不能吃掉第一片的扫描时间。"""
import json
import os
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.gateway_parts import compact_operations
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.user_space import owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops as loops


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "example")])
def owners(tmp_path, request):
    base = ensure_my_agent_home(tmp_path)
    identity = request.param
    if identity == OwnerIdentity.local_main():
        return base, base
    return base, home_paths_with_owner(base, ensure_owner_home(base.root, identity))


@pytest.mark.parametrize("hint", ["absent", "no_result"])
def test_negative_probe_race_gets_a_targeted_followup_before_audit(owners, monkeypatch, hint):
    base, target = owners
    config = NS(owner_maintenance_scan_interval_seconds=60, owner_agent_pool_max_agents=64)
    loop = loops._GatewayOwnerMaintenanceController(NS(agent=NS(home_paths=base, config=config)))
    loop._startup_started_at = -1000
    loop._last_maintenance_audit = 200_000
    alarms, calls = [], []
    if hint == "no_result":
        loop._wake_hints = NS(index=NS(due_owners=lambda *a, **k: ()), note_maintenance=lambda *a, **k: None,
                              base_untouched=lambda now: False,
                              timer=NS(schedule=lambda key, at: alarms.append(key)))
    monkeypatch.setattr(loop, "_advance_base_scheduler_history", lambda: None)
    monkeypatch.setattr(loop, "_maintain_egress_audit", lambda *args: None)
    monkeypatch.setattr(compact_operations, "idle_compact_maintenance_tick", lambda *a, **k: None)
    marker = target.owner_data_dir / "maintenance.json"
    marker.write_text(json.dumps({"last_attempt_at": 200_000}))
    read_due = loops.owner_maintenance_due
    published = []

    def probe(path, *, now):
        due = read_due(path, now=now)
        if path == target.owner_home_dir and not published:
            assert not due
            marker.write_text(json.dumps({"last_attempt_at": now, "maintenance_partial": True}))
            published.append(True)
        return due

    def maintain(home, *, now):
        if not probe(home.owner_home_dir, now=now):
            return owner_maintenance.OwnerMaintenanceResult(False, "not_due")
        calls.append(home.owner_home_dir)
        marker.write_text(json.dumps({"last_attempt_at": now}))
        return owner_maintenance.OwnerMaintenanceResult(True, "success")

    monkeypatch.setattr(loops, "owner_maintenance_due", probe)
    monkeypatch.setattr(loops, "run_owner_retention_if_due", maintain)
    reports = []
    if base is target:
        loop._maintain_base_owner(200_000, reports, float("inf"))
    else:
        loop._run_scoped_owner(OwnerIdentity.provider_user("feishu", "example"), 200_000, reports)
    assert published and not calls and reports[0].status == "not_due"
    assert loop._scheduler_history_wait() < 1
    if hint == "no_result":
        loop._published_maintenance_audit = loop._last_maintenance_audit
        loop._publish_scheduler_history_continuation(loop._wake_hints)
        assert len(alarms) == 1
    assert loop.tick(now=200_001)["scanned"] == 0
    assert calls == [target.owner_home_dir] and loop._scheduler_history_wait() == 60


@pytest.mark.parametrize("shared", [True, False])
def test_cursor_load_does_not_consume_the_first_retention_slice(owners, monkeypatch, shared):
    _, home = owners
    old = home.owner_cache_dir / "expired"
    old.write_text("synthetic")
    os.utime(old, (1, 1))
    policy = json.loads(home.owner_retention_json.read_text())
    home.owner_retention_json.write_text(json.dumps({**policy, "cache_days": 1}))
    clock = [100.0]
    load = budgets.load_scan_cursor

    def slow_cursor(home):
        cursor = load(home)
        clock[0] += 1
        return cursor

    monkeypatch.setattr(budgets, "time", NS(monotonic=lambda: clock[0]))
    monkeypatch.setattr(budgets, "load_scan_cursor", slow_cursor)
    report = owner_maintenance.run_owner_retention_if_due(home, now=200_000, include_global_indexes=shared)
    assert report.apply_outcome == "applied"
    assert not old.exists()
    assert not report.retention.scan_partial
