"""能力申请端到端走原账本、父身份与下一片上下文，不让模型充当授权事实源。"""
import json
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.subagents.capability_auto_grant import auto_grant_open_requests
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    creation_tool_authority_snapshot,
)
from agent_py_agent.agent.subagents.direct_parent_lifecycle import (
    mark_parent_waiting_for_direct_children,
    parent_wait_blocks_dispatch,
)
from agent_py_agent.agent.subagents.services.lifecycle import (
    RecordCapabilityGrantParams,
    RecordCapabilityRequestParams,
)
from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


def _host(tmp_path, channel="feishu"):
    identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "test-worker")
    home = tmp_path / "home"
    owner = resolve_owner_home(home, identity).home_dir
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_plugins=False, my_agent_home=str(home),
        my_agent_owner_provider=identity.provider, my_agent_owner_kind=identity.owner_kind,
        my_agent_owner_id=identity.owner_id, access_mode="full-access" if channel == "local" else "workspace-write",
    ), owner)
    execute_approval_mode_operation(agent.home_paths, "set", "full-access" if channel == "local" else "auto")
    return agent, owner / "workspace" / "result"


def _child(agent, parent="main-parent", tools=None):
    snapshot = agent.tools.runtime_snapshot(run_id=parent, allowed_tools=tools, wait_for_mcp=False)
    return agent.subagents.create_run(
        goal="生成报告", thought="检查", plan=["写入"], parent_id=parent, root_id=parent, depth=1,
        allowed_tools=["read_file"], parent_access_mode=agent.config.access_mode,
        attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: creation_tool_authority_snapshot(snapshot)},
    )


def _ask(agent, child, target, bind):
    bind(agent, child.id)
    result = CapabilityRequestTool(agent).execute({
        "problem": "生成报告", "requested_tools": ["write_file"], "path_scope": [str(target)],
    })
    assert result.ok, result.error_code
    return json.loads(result.output), result.result_envelope


@pytest.mark.parametrize("channel", ["local", "feishu"])
@pytest.mark.parametrize("state", ["idle", "occupied", "yielded"])
def test_grant_without_parent_turn(tmp_path, bind_test_subagent_run, channel, state):
    agent, target = _host(tmp_path, channel)
    manager = agent.subagents
    store = agent.conversation_store
    parent = "main-parent"
    if state == "yielded":
        parent = manager.create_run(goal="汇总", thought="等待", plan=["收取"],
                                    allowed_tools=["write_file"], extra_write_roots=[str(target)]).id
    child = _child(agent, parent)
    if state == "yielded":
        assert mark_parent_waiting_for_direct_children(manager, parent, [child.id])
    if state == "occupied":
        thread = store.threads.get_or_create(dict(canonical_user_id="test", channel=channel,
            owner_id=agent.home_paths.owner_id, channel_conversation_id="sample", channel_user_id="test"))
        store.tasks.bind(dict(thread_id=thread.thread_id, task_id=parent, goal="汇总", status="active"))
        claim = store.claims.acquire(dict(thread_id=thread.thread_id, task_id=parent, reason="thread_goal_continue"))
        assert claim
    try:
        payload, envelope = _ask(agent, child, target, bind_test_subagent_run)
        assert payload["status"] == "GRANTED"
        assert envelope["runtime_transition"]["resume"] == "next_durable_slice"
        task = manager.load(child.id)
        grant, = task.capability_grants
        assert grant.request_scope["parent_tool_authority"]["parent_run_id"] == parent
        assert grant.request_scope["permission_mode"] == ("auto" if channel == "feishu" else "full-access")
        assert grant.request_scope["matched_rule"] == "owner_workspace"
        if state == "yielded":
            assert grant.request_scope["parent_state_revision"] > 0
        else:
            assert grant.request_scope["parent_snapshot_hash"] == task.attributes[DIRECT_PARENT_TOOL_AUTHORITY_ATTR]["snapshot_hash"]
        assert grant.request_id == payload["request_id"] and grant.tools == ["write_file"]
        assert grant.path_scope == [str(target)]
        context = manager.runner_context.build_execution_context(child.id)
        assert "write_file" in context.allowed_tools and str(target) in context.write_boundary["capability_write_roots"]
        if state == "yielded":
            assert parent_wait_blocks_dispatch(manager.load(parent))
    finally:
        if state == "occupied":
            store.claims.finish(dict(thread_id=thread.thread_id, claim_id=claim["claim_id"], status="finished"))


@pytest.mark.parametrize("case", ["tool", "revoked", "foreign", "control", "mode"])
def test_no_authority_no_grant_even_on_sweep(tmp_path, bind_test_subagent_run, case):
    agent, target = _host(tmp_path)
    manager = agent.subagents
    parent = "main-parent"
    if case == "revoked":
        parent = manager.create_run(goal="汇总", thought="等待", plan=["收取"], allowed_tools=["read_file"]).id
        request = manager.lifecycle.record_capability_request(parent, RecordCapabilityRequestParams(
            problem="汇总", needed_capability="write_file", requested_tools=["write_file"]))
        manager.lifecycle.record_capability_grant(parent, RecordCapabilityGrantParams(
            request_id=request.id, tools=["write_file"], path_scope=[str(target)]))
    child = _child(agent, parent, ["read_file"] if case == "tool" else None)
    if case == "revoked":
        manager.mutate(parent, lambda task: setattr(task.capability_grants[0], "expires_at", time.time() - 1))
    if case in {"tool", "revoked"}:
        target = Path(child.task_workspace_dir) / "output"
    elif case == "foreign":
        target = resolve_owner_home(agent.home_paths.root, OwnerIdentity.local_main()).home_dir / "workspace"
    elif case == "control":
        target = agent.home_paths.owner_tool_policy_json
    else:
        execute_approval_mode_operation(agent.home_paths, "set", "ask")
    payload, envelope = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN" and "runtime_transition" not in envelope
    assert payload["reason_code"] and payload["next_action"] == "route_capability_request"
    assert not auto_grant_open_requests(manager, child.id)
    assert not manager.load(child.id).capability_grants


def test_live_registry_narrows_creation(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    child = _child(agent)
    agent.tools.disabled_tool_names.add("write_file")
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["reason_code"] == "PARENT_TOOL_UNAVAILABLE"
    assert not agent.subagents.load(child.id).capability_grants


def test_grant_reuse_and_live_revocation(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    child = _child(agent)
    first, _ = _ask(agent, child, target, bind_test_subagent_run)
    second, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert first["request_id"] == second["request_id"]
    assert second["status"] == "GRANTED" and second["next_action"] == "runtime_context_refresh"
    execute_approval_mode_operation(agent.home_paths, "set", "ask")
    context = agent.subagents.runner_context.build_execution_context(child.id)
    assert "write_file" not in context.allowed_tools
    assert str(target) not in context.write_boundary["capability_write_roots"]
    assert len(agent.subagents.load(child.id).capability_grants) == 1


def test_retargeted_grant_never_rebound(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    child = _child(agent)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "GRANTED"
    target.symlink_to(target.parent / "other")
    context = agent.subagents.runner_context.build_execution_context(child.id)
    assert "write_file" not in context.allowed_tools
    assert str(target.resolve()) not in context.write_boundary["capability_write_roots"]


def test_catalog_match_cannot_supply_missing_parent_authority(tmp_path):
    from agent_py_agent.agent.capability.router import CapabilityCard, CapabilitySearchHit

    agent, target = _host(tmp_path)
    manager = agent.subagents
    child = _child(agent, tools=["read_file"])
    request = manager.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="生成报告", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    hit = CapabilitySearchHit(CapabilityCard("tool:write_file", "tool", "write_file", "写入"), 1.0, [])
    record = manager.capability._route_capability_request(
        manager.load(child.id), request, query="write_file", hits=[hit], selected_hits=[hit], apply=True)
    assert record.status == "PARENT_RESOLUTION_REQUIRED"
    assert not manager.load(child.id).capability_grants


def test_child_edge_change_before_commit(tmp_path, bind_test_subagent_run, monkeypatch):
    agent, target = _host(tmp_path)
    manager = agent.subagents
    child = _child(agent)
    original = manager.lifecycle.record_capability_grant

    def change_edge(run_id, params):
        manager.mutate(run_id, lambda task: setattr(task, "parent_id", "other-parent"))
        return original(run_id, params)

    monkeypatch.setattr(manager.lifecycle, "record_capability_grant", change_edge)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN" and payload["reason_code"] == "CAPABILITY_REQUEST_CHANGED"
    assert not manager.load(child.id).capability_grants


def test_declared_root_identity_is_checked_on_resume(tmp_path, bind_test_subagent_run):
    from agent_py_agent.agent.path_access_policy import freeze_delegable_scope

    agent, _ = _host(tmp_path, "local")
    project = tmp_path / "project"
    project.mkdir()
    parent = "main-parent"
    scope = freeze_delegable_scope({"allowed_write_roots": [str(project)]}, agent.home_paths.owner_home_dir,
                                  owner_id=agent.home_paths.owner_id, task_id=parent, run_id=parent)
    snapshot = agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False)
    child = agent.subagents.create_run(
        goal="更新项目", thought="验证", plan=["写入"], parent_id=parent, root_id=parent, depth=1,
        allowed_tools=["read_file"], parent_delegable_scope=scope, extra_write_roots=[str(project)],
        parent_access_mode="full-access",
        attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: creation_tool_authority_snapshot(snapshot)})
    payload, _ = _ask(agent, child, project / "output", bind_test_subagent_run)
    assert payload["status"] == "GRANTED"
    project.rename(tmp_path / "old")
    project.mkdir()
    context = agent.subagents.runner_context.build_execution_context(child.id)
    assert "write_file" not in context.allowed_tools


def test_path_only_grant_never_introduces_a_tool(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    child = _child(agent)
    bind_test_subagent_run(agent, child.id)
    result = CapabilityRequestTool(agent).execute({"problem": "读取资料", "path_scope": [str(target)]})
    payload = json.loads(result.output)
    assert payload["status"] == "GRANTED" and payload["granted_tools"] == ["read_file"]
    assert "write_file" not in agent.subagents.runner_context.build_execution_context(child.id).allowed_tools


def test_sibling_batch_uses_each_child_authority(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
        auto_capability_sweep,
    )
    from agent_py_agent.agent.conversation.models import WakeSignal

    agent, target = _host(tmp_path)
    children = [_child(agent), _child(agent), _child(agent, tools=["read_file"])]
    for child in children:
        agent.subagents.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
            problem="写入", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    signal = WakeSignal(wake_signal_id="wake", thread_id="thread", root_task_id="main-parent",
        parent_agent_id="main-parent", source_agent_id=children[0].id, reason="subagent_capability_request_open",
        urgency="urgent", metadata={"run_id": children[0].id, "events": [
            {"source_agent_id": c.id, "parent_agent_id": c.parent_id, "root_task_id": c.root_id,
             "reason": "subagent_capability_request_open", "metadata": {"run_id": c.id}} for c in children]})
    result = auto_capability_sweep(agent, signal)
    assert result["auto_granted"] == 2
    assert [len(agent.subagents.load(c.id).capability_grants) for c in children] == [1, 1, 0]


def test_parent_revoked_between_decision_and_resume(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    manager = agent.subagents
    parent = manager.create_run(goal="汇总", thought="等待", plan=["收取"], allowed_tools=["read_file"])
    request = manager.lifecycle.record_capability_request(parent.id, RecordCapabilityRequestParams(
        problem="汇总", needed_capability="write_file", requested_tools=["write_file"]))
    manager.lifecycle.record_capability_grant(parent.id, RecordCapabilityGrantParams(
        request_id=request.id, tools=["write_file"], path_scope=[str(target)]))
    child = _child(agent, parent.id)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "GRANTED"
    manager.mutate(parent.id, lambda task: setattr(task.capability_grants[0], "expires_at", time.time() - 1))
    context = manager.runner_context.build_execution_context(child.id)
    assert "write_file" not in context.allowed_tools and not context.write_boundary["capability_write_roots"]


@pytest.mark.parametrize("channel", ["feishu", "local"])
def test_repeated_request_after_revocation_reaches_parent(tmp_path, bind_test_subagent_run, channel):
    agent, target = _host(tmp_path, channel)
    child = _child(agent)
    store = agent.conversation_store
    thread = store.threads.get_or_create(dict(canonical_user_id="test", channel=channel,
        owner_id=agent.home_paths.owner_id, channel_conversation_id="review", channel_user_id="test"))
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=child.id, goal="整理", status="active"))
    first, _ = _ask(agent, child, target, bind_test_subagent_run)
    execute_approval_mode_operation(agent.home_paths, "set", "ask")
    second, envelope = _ask(agent, child, target, bind_test_subagent_run)
    assert first["request_id"] != second["request_id"]
    assert second["status"] == "OPEN" and second["next_action"] == "route_capability_request"
    assert second["reason_code"] == "OWNER_CONFIRMATION_REQUIRED" and "runtime_transition" not in envelope
    wakes = [w for w in store.wakes.pending() if w.reason == "subagent_capability_request_open"]
    wake, = wakes
    assert wake.metadata["request_id"] == second["request_id"]
    assert wake.metadata["parent_tool_authority"]["deferred_reason_code"] == second["reason_code"]
    again, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert again["request_id"] == second["request_id"]
    current = agent.subagents.load(child.id)
    assert [r.status for r in current.capability_requests] == ["GRANTED", "OPEN"]
    assert len(current.capability_grants) == 1
    execute_approval_mode_operation(agent.home_paths, "set", "auto")
    assert "write_file" not in agent.subagents.runner_context.build_execution_context(child.id).allowed_tools


def test_nested_write_tool_alone_cannot_extend_parent_roots(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    parent = agent.subagents.create_run(goal="汇总", thought="检查", plan=["汇总"], allowed_tools=["write_file"])
    child = _child(agent, parent.id)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN" and payload["reason_code"] == "PARENT_WRITE_LIMIT"
    assert not agent.subagents.load(child.id).capability_grants


def test_creation_evidence_removed_before_resume(tmp_path, bind_test_subagent_run):
    agent, target = _host(tmp_path)
    child = _child(agent)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "GRANTED"
    agent.subagents.mutate(child.id, lambda task: task.attributes.pop(DIRECT_PARENT_TOOL_AUTHORITY_ATTR))
    assert "write_file" not in agent.subagents.runner_context.build_execution_context(child.id).allowed_tools


def test_changed_target_before_persistence(tmp_path, bind_test_subagent_run, monkeypatch):
    agent, target = _host(tmp_path)
    child = _child(agent)
    original = agent.subagents.lifecycle.record_capability_grant

    def change_target(run_id, params):
        target.symlink_to(target.parent / "different")
        return original(run_id, params)

    monkeypatch.setattr(agent.subagents.lifecycle, "record_capability_grant", change_target)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN" and payload["reason_code"] == "CAPABILITY_PATH_CHANGED"
    assert not agent.subagents.load(child.id).capability_grants


def test_live_tool_rechecks_owner_without_child_revision(tmp_path, bind_test_subagent_run):
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.runtime.capability_refresh import (
        refresh_subagent_capabilities,
    )
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    agent, target = _host(tmp_path)
    child = _child(agent)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "GRANTED"

    def start(task):
        task.status = "RUNNING"
        task.runner_active_attempt_id = "active"

    agent.subagents.mutate(child.id, start)
    params = ToolLoopExecuteParams(user_prompt="生成报告", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=None,
        allowed_tools=["read_file"], write_boundary={}, task_attributes={}, request_id="request", run_id=child.id,
        task_id=child.root_id, one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[], attempt_id="active",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(allowed_tools=["read_file"], run_id=child.id))
    previous = set_current_subagent_context(agent, run_id=child.id, attempt_id="active")
    try:
        live = refresh_subagent_capabilities(agent, params)
        assert "write_file" in live.tool_runtime_snapshot.available_tool_names
        execute_approval_mode_operation(agent.home_paths, "set", "ask")
        checked = refresh_subagent_capabilities(agent, live, tool_name="write_file")
        assert "write_file" not in checked.tool_runtime_snapshot.available_tool_names
        assert str(target) not in checked.write_boundary["capability_write_roots"]
        from agent_py_agent.agent.tooling.executor import _missing_snapshot_runtime_decision

        decision = _missing_snapshot_runtime_decision(checked.tool_runtime_snapshot, "write_file")
        assert decision.evidence["reported_error_code"] == "OWNER_CONFIRMATION_REQUIRED"
        assert "确认模式" in decision.evidence["unavailable_reason"]
        current = agent.subagents.load(child.id)
        assert [r.status for r in current.capability_requests] == ["GRANTED", "OPEN"]
        assert current.capability_grants[0].request_scope["revoked_reason_code"] == "OWNER_CONFIRMATION_REQUIRED"
        checked = refresh_subagent_capabilities(agent, checked, tool_name="write_file")
        assert len(agent.subagents.load(child.id).capability_requests) == 2
    finally:
        restore_current_subagent_context(agent, previous)


def test_protected_sibling_run_is_not_parent_workspace(tmp_path, bind_test_subagent_run):
    agent, _ = _host(tmp_path)
    child = _child(agent)
    target = agent.home_paths.owner_runs_dir / "sibling" / "data"
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN" and payload["reason_code"] == "PARENT_WRITE_LIMIT"
    assert not agent.subagents.load(child.id).capability_grants


def test_explicit_resolution_respects_nested_write_limit(tmp_path):
    from agent_py_agent.agent.core import ResolveCapabilityRequestsTool
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    agent, target = _host(tmp_path)
    parent = agent.subagents.create_run(goal="汇总", thought="等待", plan=["检查"], allowed_tools=["write_file"])
    child = _child(agent, parent.id)
    req = agent.subagents.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="汇总", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    previous = set_current_subagent_context(agent, run_id=parent.id)
    try:
        result = ResolveCapabilityRequestsTool(agent).execute(
            dict(run_id=child.id, request_id=req.id, decision="grant", reason="汇总"))
        assert not result.ok and result.error_code == "PATH_OUTSIDE_WORKSPACE"
        assert json.loads(result.output)["errors"][0]["reason_code"] == "PARENT_WRITE_LIMIT"
        assert not agent.subagents.load(child.id).capability_grants
    finally:
        restore_current_subagent_context(agent, previous)


@pytest.mark.parametrize("response", ["batch", "invalid", "unavailable", "blocked", "removed"])
def test_waiting_parent_reviews_only_exact_children(tmp_path, monkeypatch, response):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
    from agent_py_agent.agent.conversation import auxiliary_model_call

    agent, target = _host(tmp_path)
    store = agent.conversation_store
    thread = store.threads.get_or_create(dict(canonical_user_id="test", channel="feishu",
        owner_id=agent.home_paths.owner_id, channel_conversation_id="review", channel_user_id="test"))
    parent = "main-parent"
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=parent, goal="汇总", status="active"))
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)
    children = [_child(agent, tools=["read_file"] if response == "unavailable" else None) for _ in range(2)]
    for child in children:
        store.tasks.bind(dict(thread_id=thread.thread_id, task_id=child.id, goal="确认", status="active"))
        out = CapabilityRequestTool(agent).execute(dict(run_id=child.id, problem="检查高风险操作",
            requested_tools=["write_file"], path_scope=[str(target)], risk_level="high"))
        assert json.loads(out.output)["status"] == "OPEN"
        if response == "blocked":
            agent.subagents.mutate(child.id, lambda task: setattr(task, "status", "BLOCKED"))
    calls = []

    def decide(request):
        calls.append(request)
        assert request.tools is None and request.run_id == parent
        if request.on_submitted:
            request.on_submitted("aux-review-call")
        assert len(json.loads(request.prompt)["requests"]) == 2
        if response == "removed":
            agent.tools.disabled_tool_names.add("write_file")
        return SimpleNamespace(text=json.dumps({"decisions": [
            {"index": 0, "decision": "grant", "reason": "可写入已分配范围"},
            {"index": 0 if response == "invalid" else 1, "decision": "deny", "reason": "请由父级汇总"},
        ]}))

    monkeypatch.setattr(auxiliary_model_call, "generate_auxiliary_model_response", decide)
    params = SimpleNamespace(request_id=parent, run_id=parent, task_id=parent, attempt_id="",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False),
        task_attributes={"conversation_thread_id": thread.thread_id}, live_archive_state={}, tool_context=[])
    request = SimpleNamespace(agent=agent, params=params)
    from agent_py_agent.agent.conversation.observation_index import conv_db_watermark_for_storage

    paths = tool_wait_input._input_watermark_paths(request)
    assert store.storage.wake_queue_dir / "urgent" not in paths
    assert conv_db_watermark_for_storage(store.storage) in paths
    tool_wait_input.reply_to_pending_input(request)
    tool_wait_input.reply_to_pending_input(request)
    assert len(calls) == (0 if response == "unavailable" else 1)
    tasks = [agent.subagents.load(c.id) for c in children]
    states = sorted(t.capability_requests[0].status for t in tasks)
    if response == "removed":
        assert "GRANTED" not in states
    else:
        assert states == (["CLOSED", "GRANTED"] if response in {"batch", "blocked"} else ["OPEN", "OPEN"])
    assert sum(len(t.capability_grants) for t in tasks) == int(response in {"batch", "blocked"})
    if response in {"batch", "blocked"}:
        grant, = [g for t in tasks for g in t.capability_grants]
        assert grant.request_scope["resolved_by"] == "parent_capability_review"
        assert grant.request_scope["auxiliary_call_id"] == "aux-review-call"
        assert sorted(grant.request_scope["batch_request_ids"]) == sorted(t.capability_requests[0].id for t in tasks)


@pytest.mark.parametrize("state", ["idle", "yielded"])
def test_parent_review_at_model_boundary(tmp_path, monkeypatch, state):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime import guidance
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.agent_core.runtime.turn_trigger import (
        TURN_TRIGGER_LIFECYCLE_WAKE,
        TurnTrigger,
    )
    from agent_py_agent.agent.conversation import auxiliary_model_call
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    agent, target = _host(tmp_path, "local")
    manager = agent.subagents
    parent = "main-parent"
    if state == "yielded":
        parent = manager.create_run(goal="汇总", thought="等待", plan=["检查"],
            allowed_tools=["write_file", "resolve_capability_requests"], extra_write_roots=[str(target)]).id
    child = _child(agent, parent)
    if state == "yielded":
        assert mark_parent_waiting_for_direct_children(manager, parent, [child.id])
    outcome = CapabilityRequestTool(agent).execute(dict(run_id=child.id, problem="核对写入",
        requested_tools=["write_file"], path_scope=[str(target)], risk_level="high"))
    assert json.loads(outcome.output)["status"] == "OPEN"
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)
    calls = []

    def decide(request):
        calls.append(request)
        return SimpleNamespace(text=json.dumps({"decisions": [{"index": 0, "decision": "deny", "reason": "由父级汇总"}]}))

    monkeypatch.setattr(auxiliary_model_call, "generate_auxiliary_model_response", decide)
    monkeypatch.setattr(guidance, "inject_pending_guidance", lambda *args, **kwargs: False)
    params = SimpleNamespace(request_id=parent, run_id=parent, task_id=parent, attempt_id="",
        context_scope="task_local" if state == "yielded" else "conversation",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False),
        task_attributes={}, live_archive_state={}, tool_context=[], runtime_injections=[],
        turn_trigger=TurnTrigger(TURN_TRIGGER_LIFECYCLE_WAKE, reason="subagent_capability_request_open")
        if state == "idle" else None)
    if state == "yielded":
        previous = set_current_subagent_context(agent, run_id=parent)
    try:
        guidance.refresh_runtime_direct_children_snapshot(agent, params)
        guidance.inject_pending_turn_input(agent, params)
        assert len(calls) == 1 and calls[0].tools is None
        assert manager.load(child.id).capability_requests[0].status == "CLOSED"
    finally:
        if state == "yielded":
            restore_current_subagent_context(agent, previous)


@pytest.mark.parametrize("nested", [False, True])
def test_authority_gap_names_next_decider(tmp_path, bind_test_subagent_run, nested):
    agent, target = _host(tmp_path)
    parent = "main-parent"
    if nested:
        parent = agent.subagents.create_run(goal="汇总", thought="核实", plan=["判断"], allowed_tools=["read_file"]).id
    child = _child(agent, parent, ["read_file"])
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "OPEN"
    assert payload["escalation_target"] == ("parent_of_parent" if nested else "owner")
    assert "write_file" in payload["message"]
    assert not agent.subagents.load(child.id).capability_grants


def _workspace_child(agent, **attrs):
    root = agent.home_paths.owner_runs_dir / "2026-12-12" / "shared"
    snapshot = agent.tools.runtime_snapshot(run_id="main-parent", wait_for_mcp=False)
    return agent.subagents.create_run(
        goal="整理", thought="核对", plan=["写入"], parent_id="main-parent", root_id="main-parent",
        depth=1, allowed_tools=["read_file", "write_file"], parent_access_mode=agent.config.access_mode,
        attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: creation_tool_authority_snapshot(snapshot),
                    "run_workspace": {"task_root": str(root), "work_dir": str(root / "work"),
                                      "output_dir": str(root / "output")}, **attrs})


@pytest.mark.parametrize("channel", ["feishu", "local"])
def test_child_task_guard_survives_settlement(tmp_path, bind_test_subagent_run, channel):
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.runtime.capability_refresh import (
        refresh_subagent_capabilities,
    )
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
        write_boundary_with_runtime_ledger,
    )
    from agent_py_agent.agent.tooling.write_boundary import validate_write_boundary

    agent, _ = _host(tmp_path, channel)
    child = _workspace_child(agent)
    owner = agent.home_paths.owner_home_dir
    other = owner / "tasks" / "2026-12-12" / "other-task"
    target = other / "work" / "agents" / "victim" / "canonical_state.json"
    target.parent.mkdir(parents=True)

    def start(task):
        task.status = "RUNNING"
        task.runner_active_attempt_id = "active"

    agent.subagents.mutate(child.id, start)
    bind_test_subagent_run(agent, child.id, attempt_id="active")
    params = ToolLoopExecuteParams(user_prompt="核对", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=None,
        allowed_tools=["read_file"], write_boundary={}, task_attributes={"agent_run_workspace_dir": child.agent_run_workspace_dir},
        request_id="request", run_id=child.id, task_id=child.root_id, one_shot_tool_calls=set(), executed_tools=[],
        archive_tool_calls=[], attempt_id="active", context_scope="task_local",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(allowed_tools=["read_file"], run_id=child.id))

    def assert_blocked():
        live = refresh_subagent_capabilities(agent, params)
        assert "write_file" in live.tool_runtime_snapshot.available_tool_names
        boundary = write_boundary_with_runtime_ledger(agent, live, for_tool_dispatch=True)
        assert validate_write_boundary("write_file", {"path": str(target), "content": "x"},
            workspace_root=Path(boundary.get("execution_cwd") or owner),
            workspace_roots=[Path(r) for r in boundary.get("execution_workspace_roots", [])],
            owner_scope_root=str(owner), write_boundary=boundary)

    assert_blocked()
    result = CapabilityRequestTool(agent).execute({
        "problem": "核对", "requested_tools": ["write_file"], "path_scope": [str(other)]})
    assert_blocked()
    body = json.loads(result.output)
    assert body["status"] == "OPEN" and body["reason_code"] == "PARENT_WRITE_LIMIT"
    assert not agent.subagents.load(child.id).capability_grants


@pytest.mark.parametrize("guard", ["audits", "custom"])
def test_child_guard_includes_other_layout_and_forbidden_roots(tmp_path, bind_test_subagent_run, guard):
    agent, target = _host(tmp_path)
    child = _workspace_child(agent)
    if guard == "custom":
        agent.subagents.mutate(child.id, lambda task: task.forbidden_write_roots.append(str(target)))
    else:
        target = agent.home_paths.owner_home_dir / guard
    body, _ = _ask(agent, child, target / "another", bind_test_subagent_run)
    assert body["status"] == "OPEN" and body["reason_code"] == "PARENT_WRITE_LIMIT"


@pytest.mark.parametrize("case", ["root", "work", "sibling", "own", "assigned", "implicit"])
def test_shared_root_is_not_a_child_workspace(tmp_path, bind_test_subagent_run, case):
    agent, _ = _host(tmp_path)
    other = _workspace_child(agent)
    root = Path(other.task_workspace_dir)
    assigned = root / "output" / "assigned"
    attrs = {}
    if case in {"assigned", "sibling"}:
        attrs["delegation_constraints"] = {"allowed_read_inputs": [str(root)],
            "allowed_output_dirs": [str(assigned if case == "assigned" else root)]}
    child = _workspace_child(agent, **attrs)
    own = Path(child.agent_run_workspace_dir)
    if case == "implicit":
        bind_test_subagent_run(agent, child.id)
        result = CapabilityRequestTool(agent).execute({"problem": "整理", "requested_tools": ["write_file"]})
        assert json.loads(result.output)["granted_path_scope"] == [str(own)]
        return
    target = {"root": root, "work": root / "work", "sibling": Path(other.agent_run_workspace_dir),
              "own": own, "assigned": assigned}[case]
    body, _ = _ask(agent, child, target, bind_test_subagent_run)
    if case in {"own", "assigned"}:
        assert body["status"] == "GRANTED" and body["granted_path_scope"] == [str(target)]
    else:
        assert body["status"] == "OPEN" and body["reason_code"] == "PARENT_WRITE_LIMIT"
        assert not agent.subagents.load(child.id).capability_grants


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_review_tracks_direct_parent_only(tmp_path, monkeypatch, channel):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.orchestration.tools import capability
    from agent_py_agent.agent.agent_core.runtime import guidance
    from agent_py_agent.agent.agent_core.tool_loop.tool_wait_input import _stamp
    from agent_py_agent.agent.conversation import auxiliary_model_call
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    agent, target = _host(tmp_path, channel)
    manager = agent.subagents
    tools = ["read_file", "write_file", "resolve_capability_requests"]
    parent, other = [manager.create_run(goal="汇总", thought="等待", plan=["核对"], allowed_tools=tools,
        extra_write_roots=[str(target)]).id for _ in range(2)]
    params = SimpleNamespace(request_id=parent, run_id=parent, task_id=parent, attempt_id="", context_scope="task_local",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent, allowed_tools=tools, wait_for_mcp=False),
        task_attributes={}, live_archive_state={}, tool_context=[])
    paths = guidance.approval_watermarks(agent, params)

    def stamp():
        return tuple(map(_stamp, paths))

    def submit(parent_id):
        child = _child(agent, parent_id)
        result = CapabilityRequestTool(agent).execute(dict(run_id=child.id, problem="核对",
            requested_tools=["write_file"], path_scope=[str(target)], risk_level="high"))
        assert json.loads(result.output)["status"] == "OPEN"
        return child.id

    calls, checked = [], []
    original = capability._review_candidate

    def candidate(agent, parent, item, available):
        checked.append(item["applicant"]["run_id"])
        return original(agent, parent, item, available)

    def defer(request):
        size = len(json.loads(request.prompt)["requests"])
        calls.append(size)
        return SimpleNamespace(text=json.dumps({"decisions": [
            {"index": i, "decision": "defer", "reason": "待定"} for i in range(size)]}))

    def review():
        old = set_current_subagent_context(agent, run_id=parent)
        try:
            guidance.review_pending_capabilities(agent, params)
        finally:
            restore_current_subagent_context(agent, old)

    monkeypatch.setattr(capability, "_review_candidate", candidate)
    monkeypatch.setattr(auxiliary_model_call, "generate_auxiliary_model_response", defer)
    before = stamp()
    submit(other)
    unrelated = stamp()
    first = submit(parent)
    assert stamp() != unrelated
    review()
    review()
    second = submit(parent)
    review()
    assert checked == [first, second] and calls == [1, 2]
    assert unrelated == before
    manager.mutate(first, lambda task: setattr(task, "status", "BLOCKED"))
    third = submit(parent)
    review()
    assert sorted(checked[2:]) == sorted([first, third]) and calls == [1, 2, 3]


@pytest.mark.parametrize("target_name, code, step", [
    ("SOUL.md", "PERSONA_WRITE_REQUIRES_TOOL", "update_persona"),
    ("config", "PATH_HOST_CONFIG_WRITE_BLOCKED", "user_config"),
    ("workspace/runtime", "PATH_HOST_STATE_WRITE_BLOCKED", "宿主运行状态"),
])
def test_gate_refusal_gives_actual_next_step(tmp_path, bind_test_subagent_run, target_name, code, step):
    agent, _ = _host(tmp_path)
    child = _child(agent)
    target = agent.home_paths.owner_home_dir / target_name
    body, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert body["status"] == "OPEN" and body["reason_code"] == code
    assert step in body["message"]


@pytest.mark.parametrize("channel", ["feishu", "local"])
@pytest.mark.parametrize("suffix", ["", "out", "work/agents/other"])
def test_explicit_business_scope(tmp_path, channel, suffix):
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.tool_runtime_ledger import (
        write_boundary_with_runtime_ledger,
    )
    from agent_py_agent.agent.core import ResolveCapabilityRequestsTool
    from agent_py_agent.agent.tooling.write_boundary import validate_write_boundary

    agent, _ = _host(tmp_path, channel)
    manager = agent.subagents
    child = _workspace_child(agent)
    owner = agent.home_paths.owner_home_dir
    root = owner / "tasks" / "2026-12-12" / "report"
    target = root / suffix
    target.mkdir(parents=True)
    req = manager.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="写报告", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    assert not auto_grant_open_requests(manager, child.id, registry=agent.tools)
    result = ResolveCapabilityRequestsTool(agent).execute(
        dict(run_id=child.id, request_id=req.id, decision="grant", reason="写入报告"))
    if suffix == "work/agents/other":
        assert not result.ok
        error = json.loads(result.output)["errors"][0]["error"]
        assert "未自动授权" not in error and "代理" in error and "请" in error
        assert not manager.load(child.id).capability_grants
        return
    assert result.ok, result.output
    context = manager.runner_context.build_execution_context(child.id)
    assert str(target) in context.write_boundary["capability_write_roots"]
    params = ToolLoopExecuteParams(user_prompt="整理", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=None,
        allowed_tools=context.allowed_tools, write_boundary=context.write_boundary,
        task_attributes={"agent_run_workspace_dir": child.agent_run_workspace_dir}, context_scope="task_local",
        request_id="request", run_id=child.id, task_id=child.root_id, one_shot_tool_calls=set(), executed_tools=[],
        archive_tool_calls=[], tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=child.id))
    boundary = write_boundary_with_runtime_ledger(agent, params, for_tool_dispatch=True)

    def blocked(path):
        return validate_write_boundary("write_file", {"path": str(path), "content": "x"},
            workspace_root=Path(boundary.get("execution_cwd") or owner),
            workspace_roots=[Path(r) for r in boundary.get("execution_workspace_roots", [])],
            owner_scope_root=str(owner), write_boundary=boundary)

    assert not blocked(target / "result.txt")
    assert blocked(root / "work/agents/other/canonical_state.json")


@pytest.mark.parametrize("channel", ["feishu", "local"])
@pytest.mark.parametrize("fault", ["policy", "parent"])
def test_transient_grant_recheck(tmp_path, bind_test_subagent_run, monkeypatch, channel, fault):
    from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
    from agent_py_agent.agent.agent_core.runtime.capability_refresh import (
        refresh_subagent_capabilities,
    )
    from agent_py_agent.agent.settings import owner_permission_config

    agent, target = _host(tmp_path, channel)
    manager = agent.subagents
    parent = manager.create_run(goal="汇总", thought="等待", plan=["核对"], allowed_tools=["write_file"],
                                extra_write_roots=[str(target)])
    child = _child(agent, parent.id)
    payload, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert payload["status"] == "GRANTED"

    def start(task):
        task.status = "RUNNING"
        task.runner_active_attempt_id = "active"

    manager.mutate(child.id, start)
    bind_test_subagent_run(agent, child.id, attempt_id="active")
    params = ToolLoopExecuteParams(user_prompt="核对", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="", tool_recommendations_section="", tool_context=[], effective_on_chunk=None,
        allowed_tools=["read_file"], write_boundary={}, task_attributes={}, request_id="request", run_id=child.id,
        task_id=child.root_id, one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[], attempt_id="active",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(allowed_tools=["read_file"], run_id=child.id))
    live = refresh_subagent_capabilities(agent, params)
    load = manager.load
    before = load(child.id)

    def fail_read(key, *args, **kwargs):
        if fault == "policy" or key == parent.id:
            raise OSError("暂时无法读取")
        return load(key, *args, **kwargs)

    with monkeypatch.context() as patch:
        if fault == "policy":
            patch.setattr(owner_permission_config, "read_owner_tool_policy", fail_read)
        else:
            patch.setattr(manager, "load", fail_read)
        checked = refresh_subagent_capabilities(agent, live, tool_name="write_file")
        assert "write_file" not in checked.tool_runtime_snapshot.available_tool_names
        assert str(target) not in checked.write_boundary["capability_write_roots"]
        assert load(child.id).state_revision == before.state_revision
        assert all("已失效" not in reason for name, _, reason in checked.tool_runtime_snapshot.unavailable_tools
                   if name == "write_file")
        result = CapabilityRequestTool(agent).execute({
            "problem": "生成报告", "requested_tools": ["write_file"], "path_scope": [str(target)]})
        assert json.loads(result.output)["request_id"] == payload["request_id"]
    after = load(child.id)
    assert after.capability_grants == before.capability_grants and after.capability_requests == before.capability_requests
    restored = refresh_subagent_capabilities(agent, checked, tool_name="write_file")
    assert "write_file" in restored.tool_runtime_snapshot.available_tool_names
    assert str(target) in restored.write_boundary["capability_write_roots"]


@pytest.mark.parametrize("change", ["parent", "snapshot", "read_error"])
def test_review_reoffers_newly_eligible(tmp_path, monkeypatch, bind_test_subagent_run, change):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.runtime.guidance import review_pending_capabilities
    from agent_py_agent.agent.conversation import auxiliary_model_call

    agent, target = _host(tmp_path)
    manager = agent.subagents
    base = ["read_file", "resolve_capability_requests"]
    full = [*base, "write_file"]
    parent = manager.create_run(goal="汇总", thought="等待", plan=["核对"],
        allowed_tools=base if change == "parent" else full, extra_write_roots=[str(target)])
    child = _child(agent, parent.id)
    out = CapabilityRequestTool(agent).execute(dict(run_id=child.id, problem="核对",
        requested_tools=["write_file"], path_scope=[str(target)], risk_level="high"))
    assert json.loads(out.output)["status"] == "OPEN"
    bind_test_subagent_run(agent, parent.id)
    calls = []

    def defer(request):
        calls.append(request)
        return SimpleNamespace(text='{"decisions":[{"index":0,"decision":"defer","reason":"待定"}]}')

    monkeypatch.setattr(auxiliary_model_call, "generate_auxiliary_model_response", defer)
    params = SimpleNamespace(request_id=parent.id, run_id=parent.id, task_id=parent.id, context_scope="task_local",
        tool_runtime_snapshot=agent.tools.runtime_snapshot(run_id=parent.id,
            allowed_tools=base if change == "snapshot" else full, wait_for_mcp=False),
        task_attributes=parent.attributes, live_archive_state={}, tool_context=[])
    with monkeypatch.context() as patch:
        if change == "read_error":
            original = manager.runner_context.build_execution_context

            def unavailable(run_id, **kwargs):
                if run_id == parent.id:
                    raise OSError("暂时无法读取")
                return original(run_id, **kwargs)

            patch.setattr(manager.runner_context, "build_execution_context", unavailable)
        review_pending_capabilities(agent, params)
    assert not calls
    if change == "parent":
        req = manager.lifecycle.record_capability_request(parent.id, RecordCapabilityRequestParams(
            problem="汇总", needed_capability="write_file", requested_tools=["write_file"]))
        manager.lifecycle.record_capability_grant(parent.id, RecordCapabilityGrantParams(
            request_id=req.id, tools=["write_file"], path_scope=[str(target)]))
    elif change == "snapshot":
        params.tool_runtime_snapshot = agent.tools.runtime_snapshot(run_id=parent.id, allowed_tools=full)
    review_pending_capabilities(agent, params)
    review_pending_capabilities(agent, params)
    assert len(calls) == 1


def test_unassigned_business_output_stays_with_direct_parent(tmp_path, bind_test_subagent_run):
    agent, _ = _host(tmp_path)
    child = _workspace_child(agent)
    target = agent.home_paths.owner_home_dir / "tasks/2026-12-12/report/out"
    body, _ = _ask(agent, child, target, bind_test_subagent_run)
    assert body["status"] == "OPEN" and body["escalation_target"] == "parent"
    assert "已分配" in body["message"] and "没有目标目录写权" not in body["message"]


def test_explicit_assignment_cannot_include_other_agent_state(tmp_path):
    from agent_py_agent.agent.core import ResolveCapabilityRequestsTool

    agent, _ = _host(tmp_path)
    target = agent.home_paths.owner_home_dir / "tasks/2026-12-12/report/work/agents/other"
    child = _workspace_child(agent, delegation_constraints={"allowed_output_dirs": [str(target)]})
    request = agent.subagents.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="写报告", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    result = ResolveCapabilityRequestsTool(agent).execute(
        dict(run_id=child.id, request_id=request.id, decision="grant", reason="写报告"))
    assert not result.ok and "代理运行状态" in result.output
    assert not agent.subagents.load(child.id).capability_grants
