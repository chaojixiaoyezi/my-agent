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
