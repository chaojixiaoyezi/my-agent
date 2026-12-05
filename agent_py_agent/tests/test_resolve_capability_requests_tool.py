"""R4 子项②钉子测试：主代理对未决 capability_request 的显式 grant/deny 回路。

复刻 R4 GoAttack 根因之二（docs/audits/R4-goattack-20260611.md）：子代理提交
capability_request 后主代理无处理手段，请求一直 OPEN、子代理永久阻塞。
resolve_capability_requests 必须：grant 落 path_scope+写工具并即时生效到写边界、
deny 走协议终态 CLOSED 且原因可审计、越界目录结构化拒绝、两种处理都唤醒子代理。
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.services.lifecycle import (
    RecordCapabilityGrantParams,
    RecordCapabilityRequestParams,
)
from agent_py_agent.tests._tool_runtime_harness import execute_approved_registry_test_call


def _agent_and_blocked_task(td: str):
    agent = SimpleAgent(
        AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
        Path(td),
    )
    task = agent.subagents.create_run(
        goal="写后端基础设施文件",
        thought="目标目录被锁,需要父级解锁",
        plan=["申请权限", "写文件"],
        allowed_tools=["write_file"],
    )
    request = agent.subagents.lifecycle.record_capability_request(
        task.id,
        RecordCapabilityRequestParams(
            problem="required_file_refs 目标路径不在 allowed_write_roots,无法写入",
            needed_capability="unlock_output_directory",
            capability_type="filesystem",
            path_scope=[str(Path(task.task_workspace_dir) / "output" / "goattack-python")],
        ),
    )
    return agent, task, request


def _tool(agent: SimpleAgent):
    from agent_py_agent.agent.core import ResolveCapabilityRequestsTool

    return ResolveCapabilityRequestsTool(agent)


def _enable_background_continuation(agent, task):
    from agent_py_agent.agent.subagents.process_control import (
        BackgroundStartUpdate,
        build_background_start_record,
    )

    task = agent.subagents.load(task.id)
    task.attributes["background_start"] = build_background_start_record(
        None, BackgroundStartUpdate(launch_id="previous-capability-launch", status="finished"),
    )
    agent.subagents.save(task)


@pytest.mark.parametrize("decision", ["grant", "deny"])
def test_resolved_background_child_starts_after_durable_wake_without_waiting(tmp_path, monkeypatch, decision):
    from threading import Event

    from agent_py_agent.agent.agent_core.orchestration.background import dispatch

    agent, task, _request = _agent_and_blocked_task(str(tmp_path))
    _enable_background_continuation(agent, task)
    store = agent.conversation_store
    thread = store.threads.get_or_create({"channel": "internal", "channel_conversation_id": "immediate"})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task.id})
    entered, release, finished = Event(), Event(), Event()
    observed = []

    def worker(request):
        try:
            current = agent.subagents.load(task.id)
            observed.append((current.attributes["capability_resolution_wake"], request.run_ids,
                             request.params.expected_attempt_ids[task.id]))
            entered.set()
            assert release.wait(5)
        finally:
            finished.set()

    monkeypatch.setattr(dispatch, "_use_inprocess_autostart", lambda _agent: True)
    monkeypatch.setattr(dispatch, "_background_dispatch_worker", worker)
    try:
        result = _tool(agent).execute({"run_id": task.id, "decision": decision, "reason": "继续原后台任务"})
        assert result.ok, result.output
        payload = json.loads(result.output)
        assert payload["continuation"]["status"] == "queued"
        assert payload["continuation"]["dispatch"]["started"] == 1
        assert "diagnostics" not in payload["continuation"]
        assert entered.wait(2) and not finished.is_set()
        wake, run_ids, attempt_id = observed[0]
        assert wake["status"] == "raised" and wake["decision"] == decision
        assert store.wakes.pending_one(wake["wake_signal_id"]) is not None
        assert run_ids == [task.id]
        assert agent.subagents.runtime_db.get_attempt(attempt_id)["status"] == "pending"
        assert _tool(agent).execute({"run_id": task.id, "decision": decision, "reason": "重复裁决"}).ok
        assert len(observed) == 1
    finally:
        release.set()
        assert finished.wait(2) if entered.is_set() else True


def test_resolved_storage_only_child_does_not_start_runner(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep

    agent, task, _request = _agent_and_blocked_task(str(tmp_path))
    monkeypatch.setattr(capability_auto_sweep, "auto_start_orphan_run", lambda *_args: pytest.fail("未配置后台启动"))
    result = _tool(agent).execute({"run_id": task.id, "decision": "grant", "reason": "仅裁决存储任务"})
    assert result.ok and json.loads(result.output)["continuation"]["status"] == "queued"
    assert agent.subagents.load(task.id).status == "PENDING"


@pytest.mark.parametrize("status", ["PAUSED", "CANCELLED"])
def test_immediate_capability_continuation_rechecks_control_after_wake(tmp_path, monkeypatch, status):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.agent_core.orchestration.tools import capability

    agent, task, _request = _agent_and_blocked_task(str(tmp_path))
    _enable_background_continuation(agent, task)
    original = capability._wake_subagent

    def wake_then_stop(actual, ctx):
        original(actual, ctx)
        agent.subagents.lifecycle.set_status(task.id, status)

    monkeypatch.setattr(capability, "_wake_subagent", wake_then_stop)
    monkeypatch.setattr(dispatch, "_start_background_dispatch", lambda *_args, **_kwargs: pytest.fail("控制已关闭执行"))
    result = _tool(agent).execute({"run_id": task.id, "decision": "grant", "reason": "与控制交错"})
    assert result.ok
    assert json.loads(result.output)["continuation"]["dispatch"]["started"] == 0
    assert agent.subagents.load(task.id).status == status


def test_grant_accepts_current_owner_tasks_but_rejects_other_owner(tmp_path):
    agent, task, _request = _agent_and_blocked_task(str(tmp_path))
    target = agent.home_paths.owner_home_dir / "tasks" / "new-task" / "output"
    result = _tool(agent).execute({"run_id": task.id, "decision": "grant", "reason": "同一 owner 的任务目录",
                                  "write_roots": [str(target)]})
    assert result.ok, result.output
    assert agent.subagents.load(task.id).capability_grants[-1].path_scope == [str(target)]
    other = agent.home_paths.root / "owners" / "local" / "other" / "tasks" / "output"
    request = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem="隔离范围", needed_capability="filesystem", capability_type="filesystem", path_scope=[str(other)],
    ))
    result = _tool(agent).execute({"run_id": task.id, "request_id": request.id, "decision": "grant", "reason": "不得跨 owner"})
    assert not result.ok and result.error_code == "PATH_OUTSIDE_WORKSPACE"


# LLM: 只在 tmp_path 的真实 canonical/ConversationStore 上冻结旧结果和授权的交错；不启动模型或宿主进程。
# 函数用途: 复现旧 runner 已按 OPEN 构造 BLOCKED、父级在旧结果保存前授权的边界。
def _capability_closeout_race(tmp_path, *, grant=True, real_attempt=False):
    agent, task, request = _agent_and_blocked_task(str(tmp_path))
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": "race-owner", "channel": "local",
        "channel_conversation_id": "race-thread", "channel_user_id": "race-owner",
    })
    parent_id = "parent-capability-race"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": parent_id, "status": "active"})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task.id, "status": "active"})
    current = (agent.subagents.lifecycle.prepare_runner_attempt(task.id)
               if real_attempt else agent.subagents.load(task.id))
    attempt_id = current.runner_active_attempt_id if real_attempt else "attempt-original"
    current.status = "RUNNING"
    current.runner_active_attempt_id = attempt_id
    current.runner_attempts = 1
    current.attributes.update({
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": parent_id,
        "runner_session": {
            "session_id": "session-original", "attempt_id": attempt_id,
            "status": "running", "heartbeat_at": time.time(), "ended_at": 0.0,
        },
    })
    agent.subagents.save(current)
    old_result_task = agent.subagents.load(task.id)
    old_result_task.status = "BLOCKED"
    old_result_task.failure_type = "capability_request"
    old_result_task.runner_active_attempt_id = ""
    old_result_task.turn_end_reason = "blocked"
    result = SimpleNamespace(
        run_id=task.id, status="BLOCKED", dry_run=False, turn_end_reason="blocked",
    )
    if real_attempt:
        repo = agent.subagents.runtime_db
        assert repo is not None
        run = repo.agent_run_for_run_id(task.id)
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=attempt_id, status="done")
    if grant:
        granted = _tool(agent).execute({
            "run_id": task.id, "request_id": request.id, "decision": "grant", "reason": "同一任务授权",
        })
        assert granted.ok, granted.output
        assert json.loads(granted.output)["continuation"]["status"] == "already_running"
    agent.subagents.save(old_result_task)
    assert agent.subagents.load(task.id).status == ("PENDING" if grant else "BLOCKED")
    return agent, old_result_task, result


def test_capability_closeout_race_notifier_projects_current_run(tmp_path):
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path)
    store = agent.conversation_store
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert store.tasks.load(old_task.id).status == "active"
    assert result.status == "BLOCKED"  # 原工作片历史不能被重新解释成成功或下一工作片。
    wakes = [w for w in store.wakes.pending(limit=0) if w.reason == "subagent_runner_finished"]
    assert len(wakes) == 1 and wakes[0].metadata["status"] == "BLOCKED"
    store.wakes.mark_handled(wakes[0].wake_signal_id)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert not [w for w in store.wakes.pending(limit=0) if w.reason == "subagent_runner_finished"]
    assert store.tasks.load(old_task.id).status == "active"


def test_capability_closeout_race_worker_reads_canonical_after_session(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.agent.agent_core.runner.worker import _continue_pending_run_after_session

    agent, old_task, result = _capability_closeout_race(tmp_path)
    current = agent.subagents.load(old_task.id)
    session = {**current.attributes["runner_session"], "status": "completed", "ended_at": time.time()}
    assert agent.subagents.save_runner_session(old_task.id, session, now=time.time())
    started = []

    def start_next_slice(_worker, run_id):
        started.append(run_id)
        current = agent.subagents.load(run_id)
        current.runner_active_attempt_id = "attempt-next"
        current.attributes["runner_session"] = {**session, "attempt_id": "attempt-next", "status": "running"}
        agent.subagents.save(current)
        return {"started": 1, "run_ids": [run_id]}

    monkeypatch.setattr(capability_auto_sweep, "auto_start_orphan_run", start_next_slice)
    _continue_pending_run_after_session(agent, old_task.id, attempt_id="attempt-original")
    assert started == [old_task.id]
    _continue_pending_run_after_session(agent, old_task.id, attempt_id="attempt-original")
    assert started == [old_task.id]


@pytest.mark.parametrize("transition", ["completed", "cancelled", "new_attempt"])
def test_capability_closeout_race_wake_write_preserves_finished_session(tmp_path, transition):
    from agent_py_agent.agent.agent_core.orchestration.tools.capability import (
        _record_resolution_wake,
        _ResolveContext,
    )

    agent, old_task, _result = _capability_closeout_race(tmp_path)
    stale = agent.subagents.load(old_task.id)
    finished = {**stale.attributes["runner_session"], "status": "completed", "ended_at": time.time()}
    assert agent.subagents.save_runner_session(old_task.id, finished, now=time.time())
    if transition != "completed":
        current = agent.subagents.load(old_task.id)
        current.status = "CANCELLED" if transition == "cancelled" else "RUNNING"
        current.runner_active_attempt_id = "attempt-next" if transition == "new_attempt" else ""
        current.attributes["runner_session"] = {
            **finished, "status": "cancelled" if transition == "cancelled" else "running",
            "attempt_id": current.runner_active_attempt_id or "attempt-original",
        }
        agent.subagents.save(current)
        finished = agent.subagents.load(old_task.id).attributes["runner_session"]
    _record_resolution_wake(
        agent, _ResolveContext(stale, "grant", {}, "已授权"), status="raised", wake_signal_id="wake-grant",
    )
    current = agent.subagents.load(old_task.id)
    assert current.attributes["runner_session"] == finished
    assert current.attributes["capability_resolution_wake"]["wake_signal_id"] == "wake-grant"
    assert current.status == {"completed": "PENDING", "cancelled": "CANCELLED", "new_attempt": "RUNNING"}[transition]


@pytest.mark.parametrize("current_status", ["CANCELLED", "ABANDONED", "TAKEN_OVER", "RUNNING", "PENDING"])
def test_capability_closeout_race_old_attempt_cannot_change_new_control_or_launch(tmp_path, monkeypatch, current_status):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.agent.agent_core.runner.worker import _continue_pending_run_after_session
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path)
    current = agent.subagents.load(old_task.id)
    current.status = current_status
    current.attributes["runner_session"] = {
        **current.attributes["runner_session"], "attempt_id": "attempt-newer",
        "status": "completed" if current_status == "PENDING" else "running",
    }
    current.runner_active_attempt_id = "attempt-newer" if current_status == "RUNNING" else ""
    agent.subagents.save(current)
    expected_link = "active" if current_status in {"RUNNING", "PENDING"} else current_status.lower()
    store = agent.conversation_store
    store.tasks.update_status({"task_id": old_task.id, "status": expected_link})
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert store.tasks.load(old_task.id).status == expected_link
    monkeypatch.setattr(capability_auto_sweep, "auto_start_orphan_run", lambda *_args: pytest.fail("旧执行轮不能派工"))
    _continue_pending_run_after_session(agent, old_task.id, attempt_id="attempt-original")
    assert agent.subagents.load(old_task.id).status == current_status


def test_capability_closeout_race_ungranted_blocked_stays_waiting(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.agent.agent_core.runner.worker import _continue_pending_run_after_session

    agent, task, _request = _agent_and_blocked_task(str(tmp_path))
    current = agent.subagents.load(task.id)
    current.status = "BLOCKED"
    agent.subagents.save(current)
    monkeypatch.setattr(capability_auto_sweep, "auto_start_orphan_run", lambda *_args: pytest.fail("OPEN 请求不能派工"))
    _continue_pending_run_after_session(agent, task.id, attempt_id="attempt-old")
    assert agent.subagents.load(task.id).capability_requests[0].status == "OPEN"


def test_capability_closeout_race_stop_during_projection_cas_is_preserved(tmp_path, monkeypatch):
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path)
    store = agent.conversation_store
    update = store.tasks.update_status

    def stop_before_reopen(request):
        if request.get("expected_status") == "blocked" and request["status"] == "active":
            update({"task_id": old_task.id, "status": "cancelled"})
        return update(request)

    monkeypatch.setattr(store.tasks, "update_status", stop_before_reopen)
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert store.tasks.load(old_task.id).status == "cancelled"


def test_capability_closeout_race_grant_between_projection_read_and_write(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch.conversation_lifecycle_gate import (
        conversation_lifecycle_decisions,
    )
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path, grant=False)
    store = agent.conversation_store
    update = store.tasks.update_status
    observed = []

    def grant_before_blocked_projection(request):
        if request["status"] != "BLOCKED":
            return update(request)
        granted = _tool(agent).execute({"run_id": old_task.id, "decision": "grant", "reason": "收口期间授权"})
        assert granted.ok, granted.output
        link = update(request)
        current = agent.subagents.load(old_task.id)
        decision = conversation_lifecycle_decisions(agent, [current])[old_task.id]
        observed.append((decision.allowed, decision.should_cancel, current.status))
        assert old_task.id in store.threads.load(link.thread_id).active_task_ids
        return link

    monkeypatch.setattr(store.tasks, "update_status", grant_before_blocked_projection)
    monkeypatch.setattr(store.tasks, "_disable_task_progress_policies", lambda *_args, **_kwargs: pytest.fail("BLOCKED 不能关闭进度策略"))
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert observed == [(False, False, "PENDING")]
    assert store.tasks.load(old_task.id).status == "active"


def test_capability_closeout_race_ungranted_notifier_keeps_blocked(tmp_path):
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path, grant=False)
    store = agent.conversation_store
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id="attempt-original") == "delivered"
    assert agent.subagents.load(old_task.id).status == "BLOCKED"
    assert store.tasks.load(old_task.id).status == "BLOCKED"


@pytest.mark.parametrize("parent_status", ["active", "interrupted", "cancelled"])
def test_capability_closeout_race_real_dispatch_reopens_done_run_once(tmp_path, monkeypatch, parent_status):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.agent_core.runner.worker import _continue_pending_run_after_session
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier

    agent, old_task, result = _capability_closeout_race(tmp_path, real_attempt=True)
    manager = agent.subagents
    repo = manager.runtime_db
    original = manager.load(old_task.id)
    old_attempt_id = original.attributes["runner_session"]["attempt_id"]
    before = repo.agent_run_for_run_id(old_task.id)
    assert before["status"] == "done"
    assert repo.get_attempt(old_attempt_id)["status"] == "done"
    assert len(repo.attempts_for_run(before["agent_run_id"])) == 1
    store = agent.conversation_store
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, manager.load, manager.save)
    assert notifier.notify_result(old_task, result, {}, attempt_id=old_attempt_id) == "delivered"
    session = {**original.attributes["runner_session"], "status": "completed", "ended_at": time.time()}
    assert manager.save_runner_session(old_task.id, session, now=time.time())
    for wake in store.wakes.pending(limit=0):
        store.wakes.mark_handled(wake.wake_signal_id)
    store.tasks.update_status({"task_id": original.attributes["conversation_task_id"], "status": parent_status})
    started = []

    # LLM: 只替换真实线程/模型入口；保留原 auto-start、creation guard、RuntimeDB 排队与准确 attempt 激活。
    # 函数用途: 消费调度器实际登记的新 attempt，证明同 run 接续不依赖把旧 done 账改成 created。
    def fake_worker(_agent, request, _mark_errors):
        next_id = request.params.expected_attempt_ids[old_task.id]
        assert next_id != old_attempt_id and repo.get_attempt(next_id)["status"] == "pending"
        prepared = manager.lifecycle.prepare_runner_attempt(old_task.id, expected_attempt_id=next_id)
        started.append(prepared.runner_active_attempt_id)
        return {"status": "started", "run_ids": request.run_ids}

    monkeypatch.setattr(dispatch, "_use_inprocess_autostart", lambda _agent: True)
    monkeypatch.setattr(dispatch, "_start_inprocess_dispatch", fake_worker)
    _continue_pending_run_after_session(agent, old_task.id, attempt_id=old_attempt_id)
    if parent_status != "active":
        assert not started
        assert len(repo.attempts_for_run(before["agent_run_id"])) == 1
        assert repo.agent_run_for_run_id(old_task.id)["status"] == "done"
        assert manager.load(old_task.id).status == "PENDING"
        return
    assert len(started) == 1
    after = repo.agent_run_for_run_id(old_task.id)
    assert after["agent_run_id"] == before["agent_run_id"]
    assert after["current_attempt_id"] == started[0]
    assert after["current_attempt_generation"] == before["current_attempt_generation"] + 1
    attempts = repo.attempts_for_run(before["agent_run_id"])
    assert len(attempts) == 2 and {row["status"] for row in attempts} == {"done", "running"}
    assert _tool(agent).execute({"run_id": old_task.id, "decision": "grant", "reason": "重复裁决"}).ok
    assert notifier.notify_result(old_task, result, {}, attempt_id=old_attempt_id) == "delivered"
    _continue_pending_run_after_session(agent, old_task.id, attempt_id=old_attempt_id)
    assert len(repo.attempts_for_run(before["agent_run_id"])) == 2
    assert store.tasks.load(old_task.id).status == "active"
    assert not store.wakes.pending(limit=0)


def test_parent_resolution_is_mutating_within_existing_authority() -> None:
    """Parent grant/deny cannot trigger a duplicate end-user dangerous approval."""
    from agent_py_agent.agent.core import ResolveCapabilityRequestsTool
    from agent_py_agent.agent.tooling.models import tool_effect_for_runtime_policy

    policy = ResolveCapabilityRequestsTool.runtime_policy
    assert tool_effect_for_runtime_policy(policy, {"decision": "grant"}) == "mutating"
    assert tool_effect_for_runtime_policy(policy, {"decision": "deny"}) == "mutating"


def test_grant_resolves_request_and_extends_write_boundary():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        result = _tool(agent).execute(
            {"run_id": task.id, "decision": "grant", "reason": "解锁产物目录"}
        )
        payload = json.loads(result.output)
        assert result.ok and payload["ok"]
        assert payload["resolved"][0]["status"] == "GRANTED"

        reloaded = agent.subagents.load(task.id)
        assert reloaded.status == "PENDING"
        assert reloaded.capability_requests[0].status == "GRANTED"
        assert reloaded.capability_grants, "grant 必须落进任务"
        # grant 即时生效:runner 写边界包含解锁目录(filesystem grant 自动并写工具)
        boundary = agent.subagents.runner_context._build_write_boundary(reloaded)
        granted_dir = str(Path(task.task_workspace_dir) / "output" / "goattack-python")
        assert granted_dir in boundary["allowed_write_roots"]
        assert boundary["capability_write_roots"] == [granted_dir]
        # 唤醒账本落盘
        assert reloaded.attributes["capability_resolution_wake"]["decision"] == "grant"


def test_grant_uses_root_runtime_snapshot_as_tool_authority():
    """A root parent may grant an exact registered tool and the same run receives it."""
    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="读取文件",
            thought="需要父级工具授权",
            plan=["申请", "读取"],
            allowed_tools=["capability_request"],
        )
        request = agent.subagents.lifecycle.record_capability_request(
            task.id,
            RecordCapabilityRequestParams(
                problem="当前快照没有 read_file",
                needed_capability="read_file",
                capability_type="tool",
                requested_tools=["read_file"],
            ),
        )

        result = _tool(agent).execute(
            {
                "run_id": task.id,
                "request_id": request.id,
                "decision": "grant",
                "reason": "read_file 在父级当前运行时快照内",
            }
        )
        payload = json.loads(result.output)
        reloaded = agent.subagents.load(task.id)

        assert result.ok and payload["ok"]
        assert payload["resolved"][0]["parent_tool_authority"][
            "all_requested_tools_grantable"
        ] is True
        assert reloaded.capability_requests[0].status == "GRANTED"
        assert reloaded.capability_grants[0].tools == ["read_file"]
        assert reloaded.status == "PENDING"


def test_grant_prefers_exact_parent_creation_snapshot_over_child_process_registry():
    """A root child grant reads the creating turn snapshot, not its worker process tool pool."""
    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="读取文件",
            thought="请求父级已有能力",
            plan=["申请", "继续"],
            parent_id="root-turn-exact",
            root_id="root-turn-exact",
            allowed_tools=["capability_request"],
            attributes={
                "direct_parent_tool_authority": {
                    "schema_version": "direct_parent_tool_authority.v1",
                    "parent_run_id": "root-turn-exact",
                    "available_tool_names": ["read_file"],
                    "snapshot_hash": "sha256:exact",
                    "owner_type": "main_agent",
                }
            },
        )
        request = agent.subagents.lifecycle.record_capability_request(
            task.id,
            RecordCapabilityRequestParams(
                problem="当前 child 没有 read_file",
                needed_capability="read_file",
                capability_type="tool",
                requested_tools=["read_file"],
            ),
        )

        result = _tool(agent).execute(
            {
                "run_id": task.id,
                "request_id": request.id,
                "decision": "grant",
                "reason": "创建该 child 的父回合快照含 read_file",
            }
        )
        payload = json.loads(result.output)

        assert result.ok
        authority = payload["resolved"][0]["parent_tool_authority"]
        assert authority["authority_source"] == "parent_creation_runtime_snapshot"
        assert authority["snapshot_error_code"] == ""


def test_grant_rejects_tool_outside_parent_runtime_snapshot():
    """Model prose cannot grant a tool absent from the direct parent's runtime snapshot."""
    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="调用不存在工具",
            thought="测试父级上限",
            plan=["申请"],
            allowed_tools=["capability_request"],
        )
        request = agent.subagents.lifecycle.record_capability_request(
            task.id,
            RecordCapabilityRequestParams(
                problem="需要一个未注册工具",
                needed_capability="not_registered_tool",
                capability_type="tool",
                requested_tools=["not_registered_tool"],
            ),
        )

        result = _tool(agent).execute(
            {
                "run_id": task.id,
                "request_id": request.id,
                "decision": "grant",
                "reason": "模拟模型错误批准",
            }
        )
        payload = json.loads(result.output)
        reloaded = agent.subagents.load(task.id)

        assert result.ok is False and payload["ok"] is False
        assert payload["errors"][0]["unavailable_tools"] == ["not_registered_tool"]
        assert payload["errors"][0]["error_code"] == result.error_code == "MISSING_CAPABILITY"
        assert result.effect_outcome == "failed"
        assert reloaded.capability_requests[0].status == "OPEN"
        assert reloaded.capability_grants == []


def test_mcp_grant_enters_next_runner_tool_snapshot():
    """requested_mcp_tools must affect the next immutable runner snapshot, not only audit JSON."""
    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="调用 MCP 工具",
            thought="测试 MCP grant 生效",
            plan=["申请", "继续"],
            allowed_tools=["capability_request"],
        )
        request = agent.subagents.lifecycle.record_capability_request(
            task.id,
            RecordCapabilityRequestParams(
                problem="当前角色快照没有精确工具",
                needed_capability="read_file",
                capability_type="mcp",
                requested_mcp_tools=["read_file"],
            ),
        )

        result = _tool(agent).execute(
            {
                "run_id": task.id,
                "request_id": request.id,
                "decision": "grant",
                "reason": "精确工具在父级快照内",
            }
        )
        reloaded = agent.subagents.load(task.id)
        _skills, tools, grants = agent.subagents.runner_context._extract_granted_caps(reloaded)

        assert result.ok
        assert reloaded.capability_grants[0].mcp_tools == ["read_file"]
        assert "read_file" in tools
        assert grants[0]["mcp_tools"] == ["read_file"]


def test_nested_parent_can_regrant_only_its_effective_mcp_tool():
    """A prior MCP grant is durable parent authority for the exact grandchild tool."""
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        parent = agent.subagents.create_run(
            goal="父代理",
            thought="先获得精确工具再派孙代理",
            plan=["申请", "分派"],
            allowed_tools=["capability_request", "resolve_capability_requests"],
        )
        parent_request = agent.subagents.lifecycle.record_capability_request(
            parent.id,
            RecordCapabilityRequestParams(
                problem="父代理需要 read_file",
                needed_capability="read_file",
                capability_type="mcp",
                requested_mcp_tools=["read_file"],
            ),
        )
        agent.subagents.lifecycle.record_capability_grant(
            parent.id,
            RecordCapabilityGrantParams(
                request_id=parent_request.id,
                grant_type="mcp",
                mcp_tools=["read_file"],
                reason="根代理授予精确工具",
            ),
        )
        child = agent.subagents.create_run(
            goal="孙代理读取文件",
            thought="需要直属父级授权",
            plan=["申请", "读取"],
            parent_id=parent.id,
            root_id=parent.root_id,
            allowed_tools=["capability_request"],
        )
        child_request = agent.subagents.lifecycle.record_capability_request(
            child.id,
            RecordCapabilityRequestParams(
                problem="孙代理需要 read_file",
                needed_capability="read_file",
                capability_type="mcp",
                requested_mcp_tools=["read_file"],
            ),
        )

        previous = set_current_subagent_context(agent, run_id=parent.id)
        try:
            result = _tool(agent).execute(
                {
                    "run_id": child.id,
                    "request_id": child_request.id,
                    "decision": "grant",
                    "reason": "工具属于直属父级有效权限",
                }
            )
        finally:
            restore_current_subagent_context(agent, previous)

        payload = json.loads(result.output)
        reloaded_parent = agent.subagents.load(parent.id)
        reloaded_child = agent.subagents.load(child.id)
        assert result.ok and payload["ok"]
        assert "read_file" in reloaded_parent.allowed_tools
        assert payload["resolved"][0]["parent_tool_authority"]["authority_source"] == (
            "parent_run_execution_context"
        )
        assert reloaded_child.capability_grants[0].mcp_tools == ["read_file"]
        assert "read_file" in reloaded_child.allowed_tools


def test_deny_closes_request_with_auditable_reason_and_wakes():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        result = _tool(agent).execute(
            {"run_id": task.id, "decision": "deny", "reason": "写自己的 output 目录即可"}
        )
        payload = json.loads(result.output)
        assert result.ok and payload["ok"]
        assert payload["resolved"][0]["status"] == "CLOSED"

        reloaded = agent.subagents.load(task.id)
        assert reloaded.status == "PENDING"
        assert reloaded.capability_requests[0].status == "CLOSED"
        assert reloaded.capability_requests[0].constraints["denial_reason"] == "写自己的 output 目录即可"
        assert reloaded.attributes["capability_resolution_wake"]["decision"] == "deny"


def test_resolution_requeues_legacy_done_child_with_open_request():
    """OPEN 请求是结构化阻塞事实，能纠正旧版误写的 DONE。"""
    with tempfile.TemporaryDirectory() as td:
        agent, task, _request = _agent_and_blocked_task(td)
        task = agent.subagents.load(task.id)
        task.status = "DONE"
        task.verification_status = "VERIFIED"
        task.failure_type = "capability_request"
        agent.subagents.save(task)

        result = _tool(agent).execute(
            {"run_id": task.id, "decision": "grant", "reason": "继续同一任务"}
        )
        payload = json.loads(result.output)
        reloaded = agent.subagents.load(task.id)

        assert result.ok is True
        assert payload["continuation"]["previous_status"] == "DONE"
        assert payload["continuation"]["next_status"] == "PENDING"
        assert reloaded.status == "PENDING"
        assert reloaded.verification_status == "UNVERIFIED"
        assert reloaded.failure_type == ""


def test_grant_rejects_out_of_workspace_roots_structurally():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        result = _tool(agent).execute(
            {
                "run_id": task.id,
                "decision": "grant",
                "reason": "测试越界",
                "write_roots": ["/etc/cron.d"],
            }
        )
        payload = json.loads(result.output)
        assert not payload["ok"]
        assert payload["errors"][0]["rejected_write_roots"] == ["/etc/cron.d"]
        # D2：确定的拒绝带登记表里的码并声明确定失败，宿主不能再把它当成结果未知。
        assert payload["errors"][0]["error_code"] == result.error_code == "PATH_OUTSIDE_WORKSPACE"
        assert result.effect_outcome == "failed"
        reloaded = agent.subagents.load(task.id)
        # 越界授权不落 grant、请求保持未决
        assert reloaded.capability_requests[0].status == "OPEN"
        assert not reloaded.capability_grants


# LLM: 走原 ToolExecutor + tool_operation_coordinator + LocalStore 操作账，只在 tmp_path 内执行；不启动模型或进程。
# 函数用途: 以固定操作号执行一次 resolve_capability_requests，返回工具结果与持久操作行，供 D2 回归核对终态。
def _resolve_through_operation_ledger(tmp_path, agent, arguments):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call

    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    execution = execute_canonical_test_call(
        tmp_path, tools={"resolve_capability_requests": _tool(agent)}, tool_name="resolve_capability_requests",
        arguments=arguments, operation_store=store, operation_store_required=True, operation_id="op-d2",
    )
    return execution.result, store.get_tool_operation(owner_id="test-owner", run_id="test-run", operation_id="op-d2")


# LLM: 为测试夹具中的父级代理绑定已证明的前台执行身份与活动 TaskLink。
# 函数用途: 对齐后 031(2) 权限门，让受权注册表调用安全放行并练习底层错误处理分支。
def _bind_test_parent_foreground(
    agent: SimpleAgent,
    task_id: str = "test-run",
    thread_id: str = "thread-test-run",
) -> None:
    from types import SimpleNamespace

    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {"channel": "local", "channel_conversation_id": thread_id}
    )
    store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": task_id, "goal": "父任务", "status": "active"}
    )
    agent._current_run_params = SimpleNamespace(
        run_id=task_id,
        task_id=task_id,
        request_id=task_id,
        task_attributes={
            "conversation_task_id": task_id,
            "conversation_thread_id": thread.thread_id,
        },
    )


def test_out_of_bounds_grant_settles_operation_failed_not_unknown(tmp_path):
    """D2（2026-09-30 真实模型 G03）：越界 grant 经原执行器和操作账落成 failed，不是 UNKNOWN/manual_review。"""
    agent, task, request = _agent_and_blocked_task(str(tmp_path / "ws"))
    _bind_test_parent_foreground(agent, "test-run")
    task.parent_id = "test-run"
    agent.subagents.save(task)
    result, record = _resolve_through_operation_ledger(
        tmp_path, agent, {"run_id": task.id, "decision": "grant", "reason": "越界", "write_roots": ["/etc/hosts"]},
    )

    assert result.ok is False and result.handler_executed is True
    assert result.error_code == "PATH_OUTSIDE_WORKSPACE" and result.effect_outcome == "failed"
    assert record.status == "failed" and not record.unknown_reason
    assert record.error_code == "PATH_OUTSIDE_WORKSPACE"
    reloaded = agent.subagents.load(task.id)
    assert next(item for item in reloaded.capability_requests if item.id == request.id).status == "OPEN"
    assert reloaded.capability_grants == []


def test_tool_beyond_parent_grant_settles_operation_failed_not_unknown(tmp_path):
    """MISSING_CAPABILITY 不在执行前确定失败白名单里，只靠 effect_outcome=failed 才不被记成结果未知。"""
    agent = SimpleAgent(
        AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"), tmp_path / "ws",
    )
    _bind_test_parent_foreground(agent, "test-run")
    task = agent.subagents.create_run(goal="调用不存在工具", thought="父级上限", plan=["申请"],
                                      allowed_tools=["capability_request"])
    agent.subagents.lifecycle.record_capability_request(
        task.id,
        RecordCapabilityRequestParams(problem="需要未注册工具", needed_capability="not_registered_tool",
                                      capability_type="tool", requested_tools=["not_registered_tool"]),
    )
    result, record = _resolve_through_operation_ledger(
        tmp_path, agent, {"run_id": task.id, "decision": "grant", "reason": "超出父级"},
    )

    assert result.error_code == "MISSING_CAPABILITY" and result.effect_outcome == "failed"
    assert record.status == "failed" and not record.unknown_reason
    assert agent.subagents.load(task.id).capability_grants == []


def test_unavailable_skill_grant_is_a_coded_deterministic_refusal(tmp_path):
    agent = SimpleAgent(
        AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"), tmp_path,
    )
    task = agent.subagents.create_run(goal="要一个不存在的 Skill", thought="t", plan=["申请"],
                                      allowed_tools=["capability_request"])
    agent.subagents.lifecycle.record_capability_request(
        task.id,
        RecordCapabilityRequestParams(problem="需要 Skill", needed_capability="skill", capability_type="skill",
                                      requested_skills=["no-such-skill-d2"]),
    )
    result = _tool(agent).execute({"run_id": task.id, "decision": "grant", "reason": "测试"})
    payload = json.loads(result.output)

    assert payload["errors"][0]["error_code"] == result.error_code == "MISSING_CAPABILITY"
    assert result.effect_outcome == "failed"


def test_judgment_exception_is_coded_and_grants_nothing(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.tools.capability import (
        ResolveCapabilityRequestsTool,
    )

    agent, task, _request = _agent_and_blocked_task(str(tmp_path))

    def broken_grant(self, ctx, request):
        raise RuntimeError("judge failed")

    monkeypatch.setattr(ResolveCapabilityRequestsTool, "_mark_grant", broken_grant)
    result = _tool(agent).execute({"run_id": task.id, "decision": "grant", "reason": "测试"})
    payload = json.loads(result.output)

    assert payload["errors"][0]["error_code"] == result.error_code == "TOOL_RUNTIME_ERROR"
    assert result.effect_outcome == "failed"
    assert agent.subagents.load(task.id).capability_grants == []


def test_grant_cannot_use_broad_agent_workspace_to_cross_owner_wall():
    """直属父级的显式 grant 也不能把 scoped owner 扩到宿主 workspace。"""
    with tempfile.TemporaryDirectory() as td:
        host_root = Path(td)
        owner_root = host_root / "owners" / "alice"
        owner_root.mkdir(parents=True)
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            owner_root,
        )
        agent.workspace_root = host_root
        agent.subagents.owner_scope_root = str(owner_root)
        task = agent.subagents.create_run(
            goal="读取宿主全局目录",
            thought="申请扩大目录范围",
            plan=["申请权限"],
        )
        request = agent.subagents.lifecycle.record_capability_request(
            task.id,
            RecordCapabilityRequestParams(
                problem="需要读取 owner 外的宿主目录",
                needed_capability="host_workspace_access",
                capability_type="filesystem",
                path_scope=[str(host_root)],
            ),
        )

        result = _tool(agent).execute(
            {"run_id": task.id, "decision": "grant", "reason": "模拟错误的父级批准"}
        )
        payload = json.loads(result.output)
        reloaded = agent.subagents.load(task.id)

        assert result.ok is False and payload["ok"] is False
        # RF-W1：根目录来自申请自身的结构性拒绝结清为暂存重定向（CLOSED），死申请不再永久挡住续跑；
        # 仍不授任何目录/工具，回执保留登记拒绝码与确定失败。
        assert payload["errors"] == [] and payload["resolved"] == []
        assert payload["redirected"][0]["rejected_write_roots"] == [str(host_root.resolve())]
        assert result.error_code == "PATH_OUTSIDE_WORKSPACE" and result.effect_outcome == "failed"
        closed = next(item for item in reloaded.capability_requests if item.id == request.id)
        assert closed.status == "CLOSED" and closed.constraints["resolution_kind"] == "staging_redirect"
        assert reloaded.capability_grants == []


def test_missing_params_and_no_pending_requests_error_clearly():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        tool = _tool(agent)
        assert not tool.execute({"run_id": task.id, "decision": "grant"}).ok  # 缺 reason
        assert not tool.execute({"run_id": task.id, "decision": "ignore", "reason": "x"}).ok
        missing = tool.execute({"run_id": "subagent-missing", "decision": "grant", "reason": "x"})
        # run_id 打错 → 报错并给真实子代理名册(带未决申请标注)供自纠
        assert not missing.ok and task.id in missing.output and "未决申请" in missing.output
        # 处理完后再次调用 → 幂等 no-op 成功(不再制造业务失败去喂工具熔断器),
        # 带子代理状态实情 + 申请账目 + 下一步指引(真机 0/22 编队拖死链的钉子)
        assert tool.execute({"run_id": task.id, "decision": "deny", "reason": "拒绝"}).ok
        again = tool.execute({"run_id": task.id, "decision": "deny", "reason": "再次"})
        payload = json.loads(again.output)
        assert again.ok and payload["ok"] and payload["status"] == "no_pending_requests"
        assert payload["capability_request_status_counts"].get("CLOSED") == 1
        assert "cancel_subagents" in payload["note"]


def test_request_id_mismatch_lists_actual_pending_ids():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        wrong = _tool(agent).execute(
            {"run_id": task.id, "decision": "grant", "reason": "x", "request_id": "capreq-nope"}
        )
        # 有未决申请但 request_id 对不上 → 报错并列出真实 request_id 供自纠(不是笼统失败)
        assert not wrong.ok and request.id in wrong.output


def test_parent_cannot_resolve_grandchild_capability_request():
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        parent = agent.subagents.create_run(goal="父", thought="", plan=["分工"])
        child = agent.subagents.create_run(
            goal="子",
            thought="",
            plan=["继续分工"],
            parent_id=parent.id,
            root_id=parent.id,
        )
        grandchild = agent.subagents.create_run(
            goal="孙",
            thought="",
            plan=["申请权限"],
            parent_id=child.id,
            root_id=parent.id,
        )
        request = agent.subagents.lifecycle.record_capability_request(
            grandchild.id,
            RecordCapabilityRequestParams(
                problem="目标目录不可写",
                needed_capability="unlock_output_directory",
                capability_type="filesystem",
                path_scope=[str(Path(grandchild.task_workspace_dir) / "output")],
            ),
        )
        previous = set_current_subagent_context(agent, run_id=parent.id)
        try:
            result = _tool(agent).execute(
                {
                    "run_id": grandchild.id,
                    "decision": "deny",
                    "reason": "越级裁决",
                }
            )
        finally:
            restore_current_subagent_context(agent, previous)

        assert result.ok is False
        reloaded = agent.subagents.load(grandchild.id)
        assert next(item for item in reloaded.capability_requests if item.id == request.id).status == "OPEN"


def test_cancelled_child_closes_leftover_open_request():
    with tempfile.TemporaryDirectory() as td:
        agent, task, request = _agent_and_blocked_task(td)
        _bind_test_parent_foreground(agent, "task-test-run", thread_id="thread-test-run")
        task = agent.subagents.load(task.id)
        task.status = "BLOCKED"
        task.parent_id = "task-test-run"
        agent.subagents.save(task)
        # seq 253 闭合：MANAGED authority 门要求 run 登记真实权威链。
        repo = agent.subagents.runtime_db
        record = repo.record_run_creation(
            owner_id="owner-a",
            goal="cancel gate test-run",
            conversation_task_id="task-test-run",
            thread_id="thread-test-run",
            run_id="test-run",
            role="assistant",
        )
        result = execute_approved_registry_test_call(
            agent.tools,
            "cancel_subagents",
            {"run_ids": [task.id], "reason": "救不回来,了结"},
            attempt_id=str(record["attempt_id"]),
        )
        assert result.ok
        reloaded = agent.subagents.load(task.id)
        assert reloaded.status == "CANCELLED"
        assert [r.status for r in reloaded.capability_requests] == ["CLOSED"]
        assert reloaded.capability_requests[0].constraints["denial_reason"].startswith("subagent_cancelled")
        assert reloaded.attributes["cancel_subagents"]["closed_capability_request_ids"] == [request.id]


def test_capability_request_submission_notifies_parent_thread():
    # R4 根因:子代理提交请求后主代理全程不知道。提交端必须发 requires_main_agent 观察。
    from agent_py_agent.agent import runtime_context as runner_context
    from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool

    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="测试提交推送", thought="t", plan=["p"], allowed_tools=["write_file"],
        )
        store = agent.conversation_store
        thread = store.tasks.thread_for(task.id)
        if thread is None and hasattr(store, "open_thread_for_task"):
            store.open_thread_for_task(task.id)

        token = runner_context.push_subagent_run_id(agent, task.id) if hasattr(runner_context, "push_subagent_run_id") else None
        try:
            result = CapabilityRequestTool(agent).execute(
                {
                    "run_id": task.id,
                    "problem": "目标目录不可写",
                    "needed_capability": "unlock_output_directory",
                    "capability_type": "generic",
                    "path_scope": [str(Path(task.task_workspace_dir) / "output")],
                }
            )
        finally:
            if token is not None and hasattr(runner_context, "pop_subagent_run_id"):
                runner_context.pop_subagent_run_id(agent, token)
        assert result.ok, result.output

        reloaded = agent.subagents.load(task.id)
        assert reloaded.capability_requests, "请求必须落账"
        # 通知失败时会落结构化错误账本;成功时不应有错误记录
        notify_error = reloaded.attributes.get("capability_request_notify_error")
        thread_now = store.tasks.thread_for(task.id)
        if thread_now is not None:
            assert notify_error is None, f"有 thread 时通知不应失败: {notify_error}"


def test_capability_request_wake_carries_parent_tool_authority_and_separate_approval_fact():
    """The parent wake exposes exact grantability without turning grant into user approval."""
    from agent_py_agent.agent import runtime_context as runner_context
    from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool

    with tempfile.TemporaryDirectory() as td:
        agent = SimpleAgent(
            AgentConfig(enable_tools=True, memory_path="memory.jsonl", subagent_workspace="subs"),
            Path(td),
        )
        task = agent.subagents.create_run(
            goal="测试 MCP 权限申请通知",
            thought="提交非自动授权请求",
            plan=["申请"],
            allowed_tools=["capability_request"],
        )
        store = agent.conversation_store
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "owner-capability-test",
                "channel": "internal",
                "channel_conversation_id": "capability-test-thread",
                "channel_user_id": "owner-capability-test",
            }
        )
        store.tasks.bind(
            {
                "thread_id": thread.thread_id,
                "task_id": task.id,
                "goal": task.goal,
            }
        )
        previous = runner_context.set_current_subagent_context(agent, run_id=task.id)
        try:
            result = CapabilityRequestTool(agent).execute(
                {
                    "problem": "角色快照没有 read_file",
                    "needed_capability": "read_file",
                    "capability_type": "mcp",
                    "requested_mcp_tools": ["read_file"],
                }
            )
        finally:
            runner_context.restore_current_subagent_context(agent, previous)

        assert result.ok
        events = store.observations.unhandled_requiring_main(limit=20)
        event = next(item for item in events if item.event_type == "subagent_capability_request_open")
        authority = event.metadata["parent_tool_authority"]
        request_scope = event.metadata["capability_request"]

        assert request_scope["requested_mcp_tools"] == ["read_file"]
        assert authority["grantable_tools"] == ["read_file"]
        assert authority["all_requested_tools_grantable"] is True
        assert authority["capability_resolution_requires_user_approval"] is False
        assert authority["dangerous_tool_call_approval_is_separate"] is True


# LLM: 只创建隔离echo宿主及canonical申请，不调用模型、网络或启动runner；范围字段使用合成值供原grant writer传输验证。
# 函数用途: 为504的命令-only和已有工具目录解锁构造一条独立申请。
def _scope_transport_request(tmp_path, *, tools, kind='shell', commands=None):
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=True,
        subagent_workspace='subs'), tmp_path)
    task = agent.subagents.create_run(goal='合成范围授权', thought='验证原结构字段',
                                      plan=['申请', '等待'], allowed_tools=tools)
    root = str((Path(task.task_workspace_dir)/'authorized-A').resolve())
    request = agent.subagents.lifecycle.record_capability_request(task.id,
        RecordCapabilityRequestParams(problem='合成权限缺口', needed_capability='synthetic-scope',
            capability_type=kind, requested_tools=tools if commands else [],
            requested_commands=commands or [], path_scope=[root],
            network_scope=['https://scope.invalid'] if commands else [],
            output_budget={'max_stdout_bytes': 4096} if commands else {}, risk_level='low',
            constraints={'synthetic_constraint': 'kept'}, alternatives_attempted=['synthetic-alternative'],
            escalation_target='parent'))
    return agent, task, request, root


def test_command_only_path_grant_never_adds_filesystem_edit_tools(tmp_path):
    agent, task, request, _root = _scope_transport_request(tmp_path, tools=['run_command'], commands=['printf synthetic'])
    result = _tool(agent).execute({'run_id':task.id,'request_id':request.id,'decision':'grant','reason':'命令范围原样授予'})
    assert result.ok, result.output
    grant = agent.subagents.load(task.id).capability_grants[0]
    assert grant.tools == ['run_command']
    assert not {'write_file','edit_file','apply_patch'} & set(grant.tools)
    assert agent.subagents.runner_context._build_write_boundary(agent.subagents.load(task.id))['capability_write_roots'] == []


def test_explicit_grant_preserves_original_command_network_budget_and_request_snapshot(tmp_path):
    from agent_py_agent.agent.subagents.capability_scope import (
        request_scope_snapshot,
        scoped_constraints,
    )

    agent, task, request, root = _scope_transport_request(tmp_path, tools=['run_command'], commands=['printf synthetic'])
    result = _tool(agent).execute({'run_id':task.id,'request_id':request.id,'decision':'grant','reason':'保留原范围'})
    assert result.ok, result.output
    grant = agent.subagents.load(task.id).capability_grants[0]
    assert grant.command_allowlist == ['printf']
    assert grant.network_scope == request.network_scope
    assert grant.output_budget == request.output_budget
    assert grant.constraints == scoped_constraints(request)
    assert grant.risk_level == request.risk_level
    assert grant.path_scope == [root]
    assert grant.reason == '保留原范围'
    for key,value in request_scope_snapshot(request).items():
        assert grant.request_scope[key] == value
    assert grant.request_scope['resolved_by'] == 'resolve_capability_requests'
    assert grant.request_scope['parent_tool_authority'] == json.loads(result.output)['resolved'][0]['parent_tool_authority']


def test_directory_only_reuses_exact_existing_effective_file_tool(tmp_path):
    agent, task, request, root = _scope_transport_request(tmp_path, tools=['write_file'], kind='filesystem')
    result = _tool(agent).execute({'run_id':task.id,'request_id':request.id,'decision':'grant','reason':'解锁目录不新增工具'})
    assert result.ok, result.output
    current = agent.subagents.load(task.id)
    assert current.capability_grants[0].tools == ['write_file']
    assert set(current.allowed_tools) == set(task.allowed_tools)
    assert agent.subagents.runner_context._build_write_boundary(agent.subagents.load(task.id))['capability_write_roots'] == [root]


@pytest.mark.parametrize('blocked', ['child_never_had_file_tool', 'child_disabled', 'parent_revoked'])
def test_directory_only_never_restores_missing_or_revoked_file_tools(tmp_path, blocked):
    agent, task, request, _root = _scope_transport_request(tmp_path,
        tools=['read_file'] if blocked == 'child_never_had_file_tool' else ['write_file'], kind='filesystem')
    if blocked == 'child_disabled':
        current = agent.subagents.load(task.id)
        current.effective_permissions = {**current.effective_permissions, 'disabled_tools':['write_file']}
        agent.subagents.save(current)
    elif blocked == 'parent_revoked':
        agent.tools.disabled_tool_names.add('write_file')
    result = _tool(agent).execute({'run_id':task.id,'request_id':request.id,'decision':'grant','reason':'目录授权不恢复撤销工具'})
    assert result.ok, result.output
    current = agent.subagents.load(task.id)
    assert current.capability_grants[0].tools == []
    assert agent.subagents.runner_context._build_write_boundary(agent.subagents.load(task.id))['capability_write_roots'] == []


def test_capability_open_wake_uses_exact_canonical_urgent_value():
    from agent_py_agent.agent.conversation.store_layout import wake_urgency
    from agent_py_agent.agent.subagents.model_capabilities import CapabilityRequest
    from agent_py_agent.agent.subagents.runner_completion_wake import _capability_open_signal

    request = CapabilityRequest('synthetic-request', 'synthetic-child', 'p', 'n')
    task = SimpleNamespace(id='synthetic-child', parent_id='synthetic-parent', root_id='synthetic-root',
                           attributes={'conversation_request_id': 'canonical-request'})
    signal = _capability_open_signal(SimpleNamespace(thread_id='synthetic-thread'), task, request, object())
    assert signal['metadata']['conversation_request_id'] == 'canonical-request'
    from agent_py_agent.agent.subagents.runner_completion_wake import _capability_open_observation
    observation = _capability_open_observation(SimpleNamespace(thread_id='synthetic-thread'), task, request)
    assert observation['metadata']['conversation_request_id'] == 'canonical-request'
    assert signal['urgency'] == 'urgent'
    assert wake_urgency(signal['urgency']) == 'urgent'
    assert signal['dedupe_key'] == 'capability-open:synthetic-child:synthetic-request'


@pytest.mark.parametrize('outside_owner', [False, True])
def test_command_only_cwd_scope_uses_original_safe_directory_gate(tmp_path, outside_owner):
    agent, task, _request, root = _scope_transport_request(tmp_path, tools=['run_command'], commands=['printf synthetic'])
    cwd = str((tmp_path / 'outside-owner').resolve()) if outside_owner else root
    request = agent.subagents.lifecycle.record_capability_request(task.id,
        RecordCapabilityRequestParams(problem='合成cwd-only缺口', needed_capability='synthetic-cwd',
            capability_type='shell', requested_tools=['run_command'], requested_commands=['printf synthetic'],
            cwd_scope=[cwd]))
    result = _tool(agent).execute({'run_id':task.id,'request_id':request.id,'decision':'grant','reason':'原目录门核cwd'})
    current = agent.subagents.load(task.id)
    if outside_owner:
        assert not result.ok, result.output
        # RF-W1：cwd 来自申请自身，结构性越界结清为暂存重定向（CLOSED），不授任何目录或命令。
        assert json.loads(result.output)['redirected'][0]['error_code'] == 'PATH_OUTSIDE_WORKSPACE'
        assert not current.capability_grants
        assert next(item for item in current.capability_requests if item.id == request.id).status == 'CLOSED'
    else:
        assert result.ok, result.output
        assert current.capability_grants[0].path_scope == [cwd]
        assert current.capability_grants[0].tools == ['run_command']
        assert current.capability_grants[0].request_scope['cwd_scope'] == [cwd]


def test_partial_grant_reports_independent_open_gap_without_changing_dispatch(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch
    from agent_py_agent.agent.agent_core.orchestration.tools.pending_requests import (
        ListPendingRequestsTool,
    )
    from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input
    from agent_py_agent.agent.subagents.services.lifecycle import RecordCapabilityGapParams

    agent, task, request = _agent_and_blocked_task(str(tmp_path))
    missing = agent.subagents.lifecycle.record_capability_request(task.id, RecordCapabilityRequestParams(
        problem='独立技能缺口', needed_capability='missing-package', capability_type='skill',
        requested_skills=['missing-package']))
    gap = agent.subagents.lifecycle.record_capability_gap(task.id, RecordCapabilityGapParams(
        missing_capability='synthetic-private-value', why_failed='synthetic-private-value', request_id=missing.id,
        gap_type='skill', requested_scope={'capability_type': 'skill', 'requested_skills': ['missing-package'],
                                          'authorization': 'synthetic-private-value'}))
    _enable_background_continuation(agent, task)
    monkeypatch.setattr(dispatch, '_start_background_dispatch', lambda *a, **k: pytest.fail('OPEN gap must retain dispatch gate'))
    result = _tool(agent).execute({'run_id': task.id, 'request_id': request.id,
                                  'decision': 'grant', 'reason': '只批准可授予的目录权限'})
    assert result.ok, result.output
    payload = json.loads(result.output)
    assert payload['continuation']['status'] == 'queued'
    assert payload['continuation']['dispatch']['status'] == 'not_needed'
    diagnostics = payload['continuation']['diagnostics']
    assert diagnostics['reason_code'] == 'OPEN_CAPABILITY_GAP'
    assert diagnostics['execution_ready'] is False and diagnostics['retry_same_resolution'] is False
    assert diagnostics['unresolved_gaps'] == [{'gap_id': gap.id, 'request_id': missing.id, 'status': 'OPEN',
        'scope': {'capability_type': 'skill', 'requested_tools': [], 'requested_skills': ['missing-package'],
                  'requested_mcp_tools': []}}]
    assert 'synthetic-private-value' not in result.output
    example = diagnostics['inspection_example']
    assert example['tool'] == ListPendingRequestsTool.model_spec.name
    assert validate_tool_input(example['arguments'], ListPendingRequestsTool.model_spec.input_schema).ok
    current = agent.subagents.load(task.id)
    assert next(item for item in current.capability_requests if item.id == request.id).status == 'GRANTED'
    assert next(item for item in current.capability_requests if item.id == missing.id).status == 'GAP'
    assert next(item for item in current.capability_gaps if item.id == gap.id).status == 'OPEN'
    repeated = _tool(agent).execute({'run_id': task.id, 'request_id': request.id,
                                    'decision': 'grant', 'reason': '重复查询裁决'})
    again = json.loads(repeated.output)
    assert again['status'] == 'no_pending_requests'
    assert again['continuation']['diagnostics']['unresolved_gaps'][0]['gap_id'] == gap.id


def test_unresolved_gap_diagnostics_are_bounded_and_do_not_echo_free_text():
    from agent_py_agent.agent.agent_core.orchestration.tools.capability import (
        _describe_unresolved_gaps,
    )
    from agent_py_agent.agent.subagents.model_capabilities import CapabilityGap

    gaps = [CapabilityGap(id=f'gap-{i}', run_id='run', missing_capability='private-value',
        source_task='private-value', why_failed='private-value', request_id=f'request-{i}',
        requested_scope={'capability_type': 'tool', 'requested_tools': [f'tool-{j}' for j in range(20)],
                         'network_scope': ['private-value'], 'password': 'private-value'}) for i in range(12)]
    continuation = {'status': 'queued', 'dispatch': {'status': 'not_needed', 'started': 0}}
    _describe_unresolved_gaps(SimpleNamespace(capability_gaps=gaps), continuation)
    details = continuation['diagnostics']
    assert details['open_gap_count'] == 12 and details['truncated'] is True
    assert len(details['unresolved_gaps']) == 8
    assert len(details['unresolved_gaps'][0]['scope']['requested_tools']) == 8
    assert 'private-value' not in json.dumps(continuation)
    assert continuation['status'] == 'queued' and continuation['dispatch']['status'] == 'not_needed'
