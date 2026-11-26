"""T7-01：受管派工池的 queued 启动回执在所有下游消费者里都算已接纳，原始 status 原样保留。"""
from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import hierarchy_tools
from agent_py_agent.agent.agent_core.orchestration import create_payload
from agent_py_agent.agent.agent_core.orchestration.background import dispatch as background_dispatch
from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
from agent_py_agent.agent.agent_core.orchestration.dispatch.start_receipt import auto_start_accepted
from agent_py_agent.agent.agent_core.runner import dispatch as runner_dispatch
from agent_py_agent.agent.conversation import agent_control
from agent_py_agent.agent.ingestion import source_worker
from agent_py_agent.agent.subagents import (
    direct_parent_lifecycle,
    runner_session_liveness,
    runner_start,
)

QUEUED = {"status": "queued", "acceptance_status": "accepted", "run_ids": ["run-a", "run-b"], "launch_id": "bg-1"}


# 函数用途: 已接纳只认 started 与 queued；失败、延期、阻塞、不需要、不可用和非字典都不算。
@pytest.mark.parametrize(("receipt", "accepted"), [
    ({"status": "started"}, True), ({"status": "queued"}, True), ({"status": "failed"}, False),
    ({"status": "deferred"}, False), ({"status": "blocked"}, False), ({"status": "not_needed"}, False),
    ({"status": "unavailable"}, False), (None, False), ("queued", False),
])
def test_accepted_predicate(receipt, accepted):
    assert auto_start_accepted(receipt) is accepted


# 函数用途: 用户插话续跑遇到池满排队回执时照常返回（status=queued），不再报 503 AGENT_RESUME_UNAVAILABLE。
def test_guidance_resume_accepts_queued_receipt(monkeypatch):
    task = SimpleNamespace(id="run-a")
    manager = SimpleNamespace(creation_guard=nullcontext, load=lambda _run_id: task)
    monkeypatch.setattr(runner_start, "assert_expected_runner_attempt", lambda *_a, **_k: None)
    monkeypatch.setattr(agent_control, "_reload_guidance_task", lambda _agent, current: current)
    monkeypatch.setattr(agent_control, "_task_is_terminal", lambda _task: False)
    monkeypatch.setattr(direct_parent_lifecycle, "release_parent_wait_for_user_guidance", lambda *_a: [])
    monkeypatch.setattr(runner_dispatch, "runner_launch_in_progress", lambda *_a: False)
    monkeypatch.setattr(runner_session_liveness, "has_fresh_runner_session", lambda _task: False)
    monkeypatch.setattr(background_dispatch, "auto_start_tasks", lambda *_a, **_k: dict(QUEUED, run_ids=["run-a"]))
    result = agent_control._resume_agent_for_guidance(
        SimpleNamespace(subagents=manager), task, expected_attempt_id="attempt-1")
    assert result["status"] == "queued" and result["run_ids"] == ["run-a"] and result["launch_id"] == "bg-1"


# 函数用途: create_subagents 回执把排队启动报成已接纳：没有待启动项，下一步继续独立工作并说明在排队。
def test_create_payload_treats_queued_as_accepted():
    tasks = [SimpleNamespace(id="run-a"), SimpleNamespace(id="run-b")]
    payload = create_payload._auto_start_payload(QUEUED)
    assert payload["status"] == "queued" and payload["acceptance_status"] == "accepted"
    assert payload["start_status"] == "accepted"
    lifecycle = create_payload._schedule_lifecycle_payload(tasks, QUEUED, {})
    assert lifecycle["start_status"] == "accepted" and lifecycle["start_accepted_run_ids"] == ["run-a", "run-b"]
    assert create_payload._pending_start_tasks(tasks, {}, QUEUED) == []
    action = create_payload._next_action(tasks, {}, QUEUED)
    assert action["action"] == "continue_independent_work" and "排队" in action["reason"]


# 函数用途: 递归派工（孙代理）回执同样把排队启动报成已接纳。
def test_hierarchy_payload_treats_queued_as_accepted():
    result = SimpleNamespace(created_run_ids=["run-a"], reused_run_ids=["run-b"], dispatch_run_ids=["run-a"])
    assert hierarchy_tools._pending_start_run_ids(result, QUEUED) == []
    lifecycle = hierarchy_tools._start_lifecycle_payload(result, QUEUED, {})
    assert lifecycle["start_status"] == "accepted" and lifecycle["start_accepted_run_ids"] == ["run-a", "run-b"]
    assert hierarchy_tools._schedule_auto_start_payload(QUEUED)["acceptance_status"] == "accepted"


# 函数用途: 孤儿复活把排队启动计为真正派出（复用的现存启动仍单列）。
def test_orphan_revival_counts_queued_dispatch():
    receipt = dict(QUEUED, reused_run_ids=["run-b"])
    assert capability_auto_sweep._split_auto_start_result(receipt) == (["run-a"], ["run-b"])


# 函数用途: 审计来源岗位唤醒拿到排队回执算唤醒成功。
def test_source_worker_wake_accepts_queued(monkeypatch):
    monkeypatch.setattr(source_worker, "ensure_audit_source_worker",
                        lambda _agent, _state: {"ok": True, "state": "waiting_for_worker", "run_id": "run-a"})
    monkeypatch.setattr(capability_auto_sweep, "auto_start_orphan_run", lambda _agent, _run_id: dict(QUEUED))
    assert source_worker.wake_audit_source_worker(SimpleNamespace(), SimpleNamespace()) is True
