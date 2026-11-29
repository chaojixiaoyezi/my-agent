"""R5-P2 回归：监督扫描按待提交 run 局部推迟，放行同域健康兄弟、保留规范提交保护与覆盖 fail-closed，并降噪到 DEBUG+/status 计数。"""
from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.direct_parent_lifecycle import (
    DIRECT_CHILD_WAIT_ATTR,
    DirectParentResumeDecision,
)
from agent_py_agent.agent.subagents.models import FailureType, SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)


@pytest.fixture(autouse=True)
def _retire_test_sqlite_connections():
    yield
    sqlite_pool.retire_idle_connections(now=float("inf"))


def _task(run_id: str, root: str, *, parent_id: str = "", status: str = "RUNNING") -> SubAgentTask:
    return SubAgentTask(
        id=run_id,
        goal="work",
        thought="",
        plan=[],
        status=status,
        root_id=root,
        parent_id=parent_id or root,
    )


def _make_agent(tmp_path) -> SimpleAgent:
    return SimpleAgent(
        AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
        tmp_path,
    )


def test_run_index_recovery_page_and_active_children_split_pending_from_healthy(tmp_path):
    index = SubagentRunIndex(tmp_path / "runs")
    index.upsert(_task("run-healthy", "root-a", status="PLANNING"))
    index.upsert(_task("run-sibling", "root-a", status="PENDING"))
    pending_task = _task("run-pending", "root-a", status="PLANNING")
    pending_task.task_workspace_dir = str(index.workspace)
    pending_task.agent_run_workspace_dir = str(index.workspace / "agents" / pending_task.id)
    index.upsert(pending_task)
    index.upsert(_task("child-healthy", "root-p", parent_id="parent-1", status="RUNNING"))
    pending_child = _task("child-pending", "root-p", parent_id="parent-1", status="RUNNING")
    pending_child.task_workspace_dir = str(index.workspace)
    pending_child.agent_run_workspace_dir = str(index.workspace / "agents" / pending_child.id)
    index.upsert(pending_child)

    index.mark_pending(pending_task.id, task=pending_task)
    index.mark_pending(pending_child.id, task=pending_child)

    page = index.recovery_page(limit=10, tolerate_pending=True)
    assert page.complete is True
    assert set(page.run_ids) == {"run-healthy", "run-sibling", "child-healthy"}
    assert set(page.pending_ids) == {"run-pending", "child-pending"}

    committed_children, pending_children = index.active_child_ids_with_pending("parent-1")
    assert committed_children == ["child-healthy"]
    assert pending_children == ["child-pending"]

    # 严格写路径仍拒绝未结提交，保留原有规范提交保护。
    with pytest.raises(SubagentRunIndexUnavailable) as exc:
        index.active_child_ids("parent-1")
    assert exc.value.pending_canonical_commit is True

    # 索引覆盖不完整时所有局部推迟读口也必须 fail-closed。
    with index.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
    with pytest.raises(SubagentRunIndexUnavailable, match="coverage is partial"):
        index.recovery_page(limit=10, tolerate_pending=True)
    with pytest.raises(SubagentRunIndexUnavailable, match="coverage is partial"):
        index.active_child_ids_with_pending("parent-1")


def test_supervision_partial_scope_defers_only_pending_run_while_healthy_sibling_proceeds(
    tmp_path, monkeypatch, caplog,
):
    agent = _make_agent(tmp_path)
    manager = agent.subagents
    healthy = manager.create_run(goal="健康孤儿", parent_id="root-1", root_id="root-1", depth=1, role="worker")
    pending = manager.create_run(goal="待提交孤儿", parent_id="root-1", root_id="root-1", depth=1, role="worker")
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    manager.persistence.run_index.mark_pending(pending.id, task=pending)

    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg_dispatch

    started_batches: list[list[str]] = []

    def fake_auto_start(_agent, tasks, _opts, **_kwargs):
        ids = [str(t.id) for t in tasks]
        started_batches.append(ids)
        return {"status": "started", "run_ids": ids, "reused_run_ids": []}

    monkeypatch.setattr(bg_dispatch, "auto_start_tasks", fake_auto_start)
    monkeypatch.setattr(
        capability_auto_sweep,
        "conversation_lifecycle_decisions",
        lambda _agent, tasks: {str(t.id): SimpleNamespace(allowed=True, should_cancel=False, should_complete=False) for t in tasks},
    )

    before_snapshot = capability_auto_sweep.supervision_pending_deferral_snapshot()
    with caplog.at_level(logging.DEBUG, logger=capability_auto_sweep.__name__):
        revive = capability_auto_sweep.auto_start_stalled_orphans(agent)

    assert revive["started"] == 1
    assert revive["run_ids"] == [healthy.id]
    assert started_batches == [[healthy.id]]
    assert revive["canonical_row_load_errors"] == 0
    deferred = revive.get("pending_deferred") or []
    assert [row["run_id"] for row in deferred] == [pending.id]
    assert deferred[0]["reason"] == "pending_canonical_commit"
    assert deferred[0]["effect_outcome"] == "not_started"
    assert deferred[0]["next_action"] == "retry_on_next_supervision_tick"

    # 预期推迟降级到 DEBUG，不再刷屏 INFO/WARNING。
    noisy = [
        rec for rec in caplog.records
        if rec.levelno >= logging.INFO and "supervision deferred pending runs" in rec.getMessage()
    ]
    assert noisy == []
    debug_records = [
        rec for rec in caplog.records
        if rec.levelno == logging.DEBUG and "supervision deferred pending runs" in rec.getMessage()
    ]
    assert debug_records

    after_snapshot = capability_auto_sweep.supervision_pending_deferral_snapshot()
    assert after_snapshot["total_events"] >= before_snapshot["total_events"] + 1
    assert after_snapshot["total_runs"] >= before_snapshot["total_runs"] + 1
    assert pending.id in after_snapshot["recent_run_ids"]
    status_exec = health_metrics.health_provider_snapshot("execution")
    assert "supervision_pending_deferrals" in status_exec
    assert status_exec["supervision_pending_deferrals"]["total_runs"] == after_snapshot["total_runs"]

    # 规范提交完成后，下一拍恢复拉起该子代理且无推迟。
    manager.persistence.run_index.upsert(pending)
    started_batches.clear()
    second = capability_auto_sweep.auto_start_stalled_orphans(agent)
    assert pending.id in second.get("run_ids", [])
    assert not second.get("pending_deferred")


def test_recovery_selection_and_direct_parent_wait_isolate_pending_without_blocking_siblings(
    tmp_path, monkeypatch, caplog,
):
    agent = _make_agent(tmp_path)
    manager = agent.subagents
    parent_ok = manager.create_run(goal="健康父代理", parent_id="root-p", root_id="root-p", depth=1, role="worker")
    parent_pending = manager.create_run(goal="待提交子代理的父级", parent_id="root-p", root_id="root-p", depth=1, role="worker")
    sibling_pending = manager.create_run(goal="未提交兄弟", parent_id="root-p", root_id="root-p", depth=1, role="worker")
    for parent in (parent_ok, parent_pending):
        manager.mutate(
            parent.id,
            lambda t: t.attributes.update(
                {
                    DIRECT_CHILD_WAIT_ATTR: {
                        "schema_version": "direct-child-wait.v1",
                        "state": "waiting",
                        "run_ids": ["child-x"],
                    },
                },
            ),
        )
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    manager.persistence.run_index.mark_pending(sibling_pending.id, task=sibling_pending)

    from agent_py_agent.agent.subagents import direct_parent_lifecycle

    reconciled: list[str] = []

    def fake_reconcile(_manager, run_id: str):
        if run_id == parent_pending.id:
            raise SubagentRunIndexUnavailable(
                "child pending canonical commit", pending_canonical_commit=True,
            )
        reconciled.append(run_id)
        return DirectParentResumeDecision(parent_run_id=run_id, marker_found=True, should_resume=True, reason="done")

    monkeypatch.setattr(direct_parent_lifecycle, "_reconcile_parent_wait", fake_reconcile)

    with caplog.at_level(logging.DEBUG, logger=capability_auto_sweep.__name__):
        wait_summary = capability_auto_sweep._reconcile_direct_parent_waits(agent)

    assert reconciled == [parent_ok.id]
    assert wait_summary["direct_parent_waits_checked"] == 1
    assert wait_summary["direct_parent_waits_released"] == 1
    assert wait_summary["direct_parent_waits_errors"] == 0
    assert wait_summary["canonical_row_load_errors"] == 0
    deferred_ids = {row["run_id"] for row in wait_summary.get("pending_deferred") or []}
    assert deferred_ids == {sibling_pending.id, parent_pending.id}
    assert not [
        rec for rec in caplog.records
        if rec.levelno >= logging.INFO and "supervision deferred pending runs" in rec.getMessage()
    ]

    # 非 pending_canonical_commit 的索引故障仍 fail-closed 外抛。
    monkeypatch.setattr(
        direct_parent_lifecycle,
        "_reconcile_parent_wait",
        lambda _manager, _run_id: (_ for _ in ()).throw(SubagentRunIndexUnavailable("corrupt index")),
    )
    with pytest.raises(SubagentRunIndexUnavailable, match="corrupt index"):
        capability_auto_sweep._reconcile_direct_parent_waits(agent)


def test_reclaim_dead_running_runs_preserves_host_termination_veto_on_pending_sibling(tmp_path, monkeypatch):
    agent = _make_agent(tmp_path)
    manager = agent.subagents
    running = manager.create_run(goal="运行中", parent_id="root-r", root_id="root-r", depth=1, role="worker")
    manager.mutate(running.id, lambda t: setattr(t, "status", "RUNNING"))
    pending = manager.create_run(goal="未提交兄弟", parent_id="root-r", root_id="root-r", depth=1, role="worker")
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    manager.persistence.run_index.mark_pending(pending.id, task=pending)

    host_check_called = []
    monkeypatch.setattr(
        capability_auto_sweep,
        "_fully_stalled_source_host_pids",
        lambda tasks: host_check_called.append(tasks) or {99999: "stalled"},
    )
    terminated = []
    monkeypatch.setattr(
        capability_auto_sweep,
        "_terminate_fully_stalled_source_hosts",
        lambda pids: terminated.append(pids) or {},
    )

    capability_auto_sweep._reclaim_dead_running_runs(agent)
    # 有未提交兄弟时必须保持宿主查杀否决，绝不误杀共享宿主。
    assert host_check_called == []
    assert terminated == [{}]


def test_redispatch_provider_supply_failures_defers_only_pending_and_supervise_surfaces_summary(
    tmp_path, monkeypatch, caplog,
):
    agent = _make_agent(tmp_path)
    manager = agent.subagents
    failed = manager.create_run(goal="供应中断失败", parent_id="root-s", root_id="root-s", depth=1, role="worker")
    manager.mutate(
        failed.id,
        lambda t: (setattr(t, "status", "FAILED"), setattr(t, "failure_type", FailureType.TRANSIENT_ERROR.value)),
    )
    pending = manager.create_run(goal="同域未提交", parent_id="root-s", root_id="root-s", depth=1, role="worker")
    manager.mutate(
        pending.id,
        lambda t: (setattr(t, "status", "FAILED"), setattr(t, "failure_type", FailureType.TRANSIENT_ERROR.value)),
    )
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    manager.persistence.run_index.mark_pending(pending.id, task=pending)

    from agent_py_agent.agent.agent_core.orchestration.background import dispatch as bg_dispatch
    from agent_py_agent.agent.backends import provider_backoff

    monkeypatch.setattr(provider_backoff, "provider_shared_backoff_open_seconds", lambda: 0.0)
    monkeypatch.setattr(
        capability_auto_sweep,
        "conversation_lifecycle_decisions",
        lambda _agent, tasks: {str(t.id): SimpleNamespace(allowed=True, should_cancel=False, should_complete=False) for t in tasks},
    )
    redispatched: list[list[str]] = []
    monkeypatch.setattr(
        bg_dispatch,
        "auto_start_tasks",
        lambda _agent, tasks, _opts, **_kw: (
            redispatched.append([str(t.id) for t in tasks])
            or {"status": "started", "run_ids": [str(t.id) for t in tasks], "reused_run_ids": []}
        ),
    )

    with caplog.at_level(logging.DEBUG, logger=capability_auto_sweep.__name__):
        res = capability_auto_sweep.redispatch_provider_supply_failures(agent)

    assert res["provider_supply_redispatched"] == 1
    assert redispatched == [[failed.id]]
    assert [row["run_id"] for row in res.get("pending_deferred") or []] == [pending.id]

    # 完整 supervise_stalled_orphans 同一拍汇总 pending_deferred 且 canonical_row_load_errors == 0。
    full = capability_auto_sweep.supervise_stalled_orphans(agent)
    assert full["canonical_row_load_errors"] == 0
    assert full.get("pending_deferred_count", 0) >= 1
    assert any(row["run_id"] == pending.id for row in full.get("pending_deferred") or [])


def test_partial_coverage_still_fails_closed_across_all_supervision_selectors(tmp_path, monkeypatch):
    agent = _make_agent(tmp_path)
    manager = agent.subagents
    manager.create_run(goal="健康任务", parent_id="root-c", root_id="root-c", depth=1, role="worker")
    monkeypatch.setattr(manager.persistence, "_start_run_index_maintenance", lambda **_kw: None)
    with manager.persistence.run_index.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")

    with pytest.raises(SubagentRunIndexUnavailable):
        capability_auto_sweep._select_supervision_current_runs(manager, statuses=("PLANNING",))
    with pytest.raises(SubagentRunIndexUnavailable):
        capability_auto_sweep._select_supervision_recovery_runs(manager)
    with pytest.raises(SubagentRunIndexUnavailable):
        capability_auto_sweep.auto_start_stalled_orphans(agent)
    with pytest.raises(SubagentRunIndexUnavailable):
        capability_auto_sweep.supervise_stalled_orphans(agent)
