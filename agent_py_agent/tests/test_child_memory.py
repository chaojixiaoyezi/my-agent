"""同一用户下，子运行只能交回经验，主会话决定是否记录。"""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime.record_lesson_tool import RecordLessonTool
from agent_py_agent.agent.agent_core.subagent.params import SpawnSubagentsParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.core import CreateSubagentsTool, ResolveCapabilityRequestsTool
from agent_py_agent.agent.subagents.capability_auto_grant import auto_grant_open_requests
from agent_py_agent.agent.subagents.capability_scope import bind_creation_tool_authority
from agent_py_agent.agent.subagents.models import SubAgentParsedOutput
from agent_py_agent.agent.subagents.services.lifecycle import RecordCapabilityRequestParams
from agent_py_agent.agent.subagents.services.takeover.run import TakeoverRunRequest
from agent_py_agent.agent.tooling.write_boundary import (
    validate_write_boundary,
    write_boundary_error_code,
)
from agent_py_agent.tests.test_approval_inheritance import _ask, _child, _host
from agent_py_agent.tests.test_subagent_lesson_ledger import (
    LESSON_A,
    _natural_result,
    _output,
    _record,
)


@pytest.fixture(params=["feishu", "local"])
def agent(tmp_path, request):
    return _host(tmp_path, request.param)[0]


def _boundary(agent, child=None):
    params = RunParams(request_id="main-parent", run_id="main-parent", task_id="main-parent")
    if child:
        ctx = agent.subagents.runner_context.build_execution_context(child.id)
        params = RunParams(context_scope="task_local", run_id=child.id, task_id=ctx.root_id or child.id,
            request_id="attempt", allowed_tools=ctx.allowed_tools, write_boundary=ctx.write_boundary,
            task_attributes={**child.attributes, "agent_run_workspace_dir": child.agent_run_workspace_dir})
    return write_boundary_with_runtime_ledger(agent, params, for_tool_dispatch=True)


def _check(agent, boundary, target):
    return validate_write_boundary("write_file", {"path": str(target), "content": "记录"},
        workspace_root=agent.home_paths.owner_home_dir,
        workspace_roots=[Path(root) for root in boundary.get("execution_workspace_roots", [])],
        owner_scope_root=boundary.get("effective_owner_scope_root", ""), write_boundary=boundary)


def _assert_protected(agent, child):
    owner = agent.home_paths.owner_home_dir
    boundary = _boundary(agent, child)
    assert not _check(agent, boundary, owner / "workspace/memory/notes.md")
    for name in ("memory.md", "memory/notes.md", "memory-hot.md", "memory/long_term/memory.jsonl",
                 "memory/candidates.jsonl", "memory_policy.json", "memory_archive/a", "MeMoRy/notes.md"):
        error = _check(agent, boundary, owner / name)
        assert write_boundary_error_code(error) == "CHILD_MEMORY_WRITE_DENIED", (name, error)
        assert "结果" in error and "主代理" in error
    assert str(owner / "memory") in boundary["locked_files"]


def test_auto_request_and_sweep(agent, bind_test_subagent_run):
    child = _child(agent)
    target = agent.home_paths.owner_memory_dir
    bind_test_subagent_run(agent, child.id)
    outcome = CapabilityRequestTool(agent).execute(dict(problem="整理", requested_tools=["write_file"],
                                                        path_scope=[str(target)]))
    assert not outcome.ok and outcome.error_code == "CHILD_MEMORY_WRITE_DENIED"
    assert "主代理" in outcome.output and "结果" in outcome.output
    assert not agent.subagents.load(child.id).capability_requests
    agent.subagents.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="整理", needed_capability="write_file", requested_tools=["write_file"], path_scope=[str(target)]))
    assert not auto_grant_open_requests(agent.subagents, child.id, registry=agent.tools)


@pytest.mark.parametrize("tool", ["remember", "write_file"])
def test_explicit_parent_cannot_grant(agent, tool):
    child = _child(agent)
    roots = [str(agent.home_paths.owner_memory_dir / "notes.md")] if tool == "write_file" else []
    req = agent.subagents.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="整理", needed_capability=tool, requested_tools=[tool], path_scope=roots))
    result = ResolveCapabilityRequestsTool(agent).execute(
        dict(run_id=child.id, request_id=req.id, decision="grant", reason="核对"))
    assert not result.ok and "主代理" in result.output and "结果" in result.output
    assert not agent.subagents.load(child.id).capability_grants


def test_granted_workspace_without_constraints(agent, bind_test_subagent_run):
    parent = "main-parent"
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)
    with bind_creation_tool_authority(agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False)):
        result = CreateSubagentsTool(agent).execute(
            {"items": [{"goal": "核对报告", "tool_preset": "read_only"}], "defer_start": True})
    assert result.ok, result.output
    manager = agent.subagents
    child = manager.load(json.loads(result.output)["created_run_ids"][0])
    assert "delegation_constraints" not in child.attributes
    target = agent.home_paths.owner_home_dir / "workspace/result"
    assert _ask(agent, child, target, bind_test_subagent_run)[0]["status"] == "GRANTED"
    assert "write_file" in manager.runner_context.build_execution_context(child.id).allowed_tools
    _assert_protected(agent, child)


@pytest.mark.parametrize("route", ["recursive", "worker", "coordinator", "takeover"])
def test_nonmain_runs(agent, route):
    manager = agent.subagents
    if route == "recursive":
        parent = _child(agent)
        child = manager.create_run(goal="复核", thought="检查", plan=["写入"], parent_id=parent.id,
            root_id=parent.root_id, depth=2, allowed_tools=["write_file"])
    else:
        role = "worker" if route == "takeover" else route
        child, = agent.spawn_subagents(params=SpawnSubagentsParams(goal="核对报告", count=1, role=role))
        assert not child.parent_id
        if route == "takeover":
            child.status = "TIMEOUT"
            manager.save(child)
            result = manager.create_takeover_run(TakeoverRunRequest(source_run_id=child.id, reason="retry"))
            child = manager.load(result.takeover_run_id)
    _assert_protected(agent, child)


def test_stored_tool_list_and_narrow_root(agent):
    owner = agent.home_paths.owner_home_dir
    tools = ["remember", "update_persona", "memory_search", "write_file", "record_lesson"]
    child = agent.subagents.create_run(goal="整理", thought="检查", plan=["生成"], allowed_tools=tools,
                                       extra_write_roots=[str(owner / "memory/daily")])
    ctx = agent.subagents.runner_context.build_execution_context(child.id)
    assert {"memory_search", "record_lesson", "write_file"} <= set(ctx.allowed_tools)
    assert not {"remember", "update_persona"}.intersection(ctx.allowed_tools)
    _assert_protected(agent, child)


def test_closeout_only_delivers_lessons(agent):
    child = _child(agent)
    ctx = SimpleNamespace(manager=agent.subagents, agent=agent, task=child, tool=RecordLessonTool(agent))
    assert _record(ctx, LESSON_A).ok
    result = _natural_result(ctx, SubAgentParsedOutput(found=True, ok=True, status="DONE", summary="已完成",
                                                     lessons=["回填前核对版本"]))
    assert result.ok and result.lesson_count == 2
    lessons = _output(ctx)["lessons"]
    assert lessons[0] == "回填前核对版本" and LESSON_A["title"] in lessons[1]
    assert not agent.memory_candidates.list()


def test_main_keeps_memory(agent):
    boundary = _boundary(agent)
    for target in (agent.home_paths.owner_memory_md, agent.home_paths.owner_memory_hot_md,
                   agent.home_paths.owner_memory_dir / "notes.md"):
        assert not _check(agent, boundary, target)
    assert "remember" in agent.tools.runtime_snapshot(run_id="main-parent", wait_for_mcp=False).available_tool_names


def test_conversation_and_background_keep_authority(agent):
    from agent_py_agent.agent.conversation.background_tool_policy import (
        background_tool_policy_decision,
    )

    params = RunParams(context_scope="conversation", request_id="request", run_id="main-parent", task_id="main-parent")
    boundary = write_boundary_with_runtime_ledger(agent, params, for_tool_dispatch=True)
    assert not _check(agent, boundary, agent.home_paths.owner_memory_md)
    assert "remember" in background_tool_policy_decision(
        SimpleNamespace(background_main_agent_allowed_tools=["remember", "update_persona"])).allowed_tools


def test_snapshot_and_dispatch_guard(agent):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RuntimeContextRequest
    from agent_py_agent.agent.agent_core.runtime.loop_support import _frozen_tool_snapshot
    from agent_py_agent.agent.tooling.registry_invoke import (
        RegistryToolInvokeRequest,
        invoke_registry_tool,
    )

    child = _child(agent)
    boundary = _boundary(agent, child)
    stale = agent.tools.runtime_snapshot(run_id=child.id, allowed_tools=["remember"], wait_for_mcp=False)
    result = invoke_registry_tool(RegistryToolInvokeRequest(
        tool_name="remember", arguments={"action": "list"}, tools=agent.tools.tools,
        workspace_root=agent.home_paths.owner_home_dir, workspace_roots=None, allowed_tools=["remember"],
        write_boundary=boundary, runtime_snapshot=stale, runtime=stale.runtime("remember"), run_id=child.id,
    ))
    assert not result.ok and result.error_code == "CHILD_MEMORY_WRITE_DENIED", result
    for scope in ("task_local", "control_plane"):
        snapshot = _frozen_tool_snapshot(agent, RuntimeContextRequest("核对", [], False, context_scope=scope,
            run_id=child.id, allowed_tools=["remember", "update_persona", "read_file"], write_boundary=boundary))
        assert snapshot.available_tool_names == {"read_file"}


def test_wake_delivers_lesson_to_main(agent):
    child = _child(agent)
    store = agent.conversation_store
    thread = store.threads.get_or_create(dict(canonical_user_id="test", channel=agent.home_paths.owner_provider,
        owner_id=agent.home_paths.owner_id, channel_conversation_id="sample", channel_user_id="test"))
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=child.id, goal="整理", status="active"))
    ctx = SimpleNamespace(manager=agent.subagents, agent=agent, task=child, tool=RecordLessonTool(agent))
    assert _record(ctx, LESSON_A).ok
    assert _natural_result(ctx).ok
    wake, = [item for item in store.wakes.pending() if item.source_agent_id == child.id]
    assert wake.thread_id == thread.thread_id and wake.parent_agent_id == child.parent_id
    assert wake.reason == "subagent_runner_finished"
    delivered = json.loads(Path(wake.metadata["output_json"]).read_text())
    assert LESSON_A["title"] in delivered["lessons"][0]
    assert not agent.memory_candidates.list()


def test_legacy_grant_is_inert(agent):
    from agent_py_agent.agent.subagents.models import CapabilityGrant

    child = _child(agent)
    target = str(agent.home_paths.owner_memory_dir / "daily")

    def legacy(task):
        task.base_allowed_tools = ["read_file"]
        task.allowed_tools.extend(["remember", "write_file"])
        task.capability_grants.append(CapabilityGrant(id="old", request_id="req", grant_to_run_id=task.id,
            tools=["remember", "write_file"], path_scope=[target]))

    agent.subagents.mutate(child.id, legacy)
    ctx = agent.subagents.runner_context.build_execution_context(child.id)
    assert not {"remember", "write_file"}.intersection(ctx.allowed_tools)
    assert target not in ctx.write_boundary["capability_write_roots"]
    _assert_protected(agent, child)


def test_shell_and_plugin_respect_absolute_memory_guard(agent):
    from agent_py_agent.agent.path_access_policy import PathAccessPolicy
    from agent_py_agent.agent.tooling.registry_invoke import (
        AuthorizedToolDispatchRequest,
        _tool_params_with_runtime_boundary,
    )
    from agent_py_agent.agent.tooling.workspace_write_scope import build_workspace_write_context
    from agent_py_agent.tests.test_host_files_access import _sandbox_ready, _shell

    home = agent.home_paths
    owner = home.owner_home_dir
    boundary = _boundary(agent, _child(agent))
    # 即使旧授权或项目根比禁写目录更窄，也不能覆盖绝对保护。
    boundary["allowed_write_roots"].append(str(home.owner_memory_daily_dir))
    context = build_workspace_write_context(cwd=owner, write_boundary=boundary,
        path_policy=PathAccessPolicy.from_values(owner_scope_root=owner, agent_home_root=home.root))
    assert not context.check(home.owner_memory_daily_dir / "note.md").allowed
    assert context.check(owner / "workspace/note.md").allowed
    shell = _shell({"root": home.root, "main": owner}, scoped=True)
    params = _tool_params_with_runtime_boundary(AuthorizedToolDispatchRequest(
        tool_name="run_command", tool=shell, tool_params={}, workspace_root=owner, write_boundary=boundary))
    assert str(home.owner_memory_dir) in params["__sandbox_protected_write_paths"]
    if not _sandbox_ready():
        pytest.skip("当前平台没有可用的命令沙箱")
    sandbox = {key: value for key, value in params.items() if key.startswith("__sandbox_")}

    def run(command):
        return shell.execute({"command": command, "working_dir": str(owner), **sandbox})

    before = home.owner_memory_md.read_bytes()
    assert run("printf ok > workspace/note.md").ok
    assert not run("printf test >> memory.md").ok
    assert not run("printf test > memory/daily/note.md").ok
    assert home.owner_memory_md.read_bytes() == before
    assert not (home.owner_memory_daily_dir / "note.md").exists()


def test_main_can_record_after_review(agent):
    from agent_py_agent.agent.capability.memory_tool import RememberTool

    store = agent.conversation_store
    thread = store.threads.get_or_create(dict(canonical_user_id="test", channel=agent.home_paths.owner_provider,
        owner_id=agent.home_paths.owner_id, channel_conversation_id="sample", channel_user_id="test"))
    store.messages.append(dict(thread_id=thread.thread_id, role="user", content="项目按版本核对",
                               metadata={"gateway_request_id": "review"}))
    agent._current_run_params = RunParams(context_scope="conversation", request_id="review", run_id="main-parent",
        task_id="main-parent", task_attributes={"conversation_thread_id": thread.thread_id})
    result = RememberTool(agent).execute(dict(content="项目按版本核对", kind="project", origin="user_explicit",
                                               subject_key="project.review"))
    assert result.ok, result.output
    candidate, = agent.memory_candidates.list()
    assert candidate.content == "项目按版本核对"


@pytest.mark.parametrize("route", ["default", "hierarchy", "split"])
def test_additional_creation_routes(agent, route):
    from agent_py_agent.agent.agent_core.failure_analysis_service import split_task
    from agent_py_agent.agent.subagents.services.hierarchy.scheduler import HierarchyScheduleRequest
    from agent_py_agent.cli._hierarchy import _parse_child_spec

    manager = agent.subagents
    if route == "default":
        children = agent.spawn_subagents(goal="核对交付")
    elif route == "hierarchy":
        parent, = agent.spawn_subagents(params=SpawnSubagentsParams(goal="整理", role="coordinator", count=1))
        scheduled = manager.hierarchy.schedule_child_runs(params=HierarchyScheduleRequest(
            parent_run_id=parent.id, apply=True, child_specs=[_parse_child_spec("worker:helper:核对报告")]))
        assert not scheduled.blocked, scheduled.reason
        children = [manager.load(run_id) for run_id in scheduled.created_run_ids]
    else:
        parent = _child(agent)
        children = split_task(parent, ["验证内容", "整理报告"])
        for child in children:
            manager.save(child)
    assert children
    for child in children:
        assert "delegation_constraints" not in child.attributes
        _assert_protected(agent, child)


def test_alias_rejected_and_read_preserved(agent, bind_test_subagent_run):
    owner = agent.home_paths.owner_home_dir
    alias = owner / "workspace/notes"
    alias.symlink_to(owner / "memory", target_is_directory=True)
    child = _child(agent)
    boundary = _boundary(agent, child)
    assert write_boundary_error_code(_check(agent, boundary, alias / "daily/a.md")) == "CHILD_MEMORY_WRITE_DENIED"
    bind_test_subagent_run(agent, child.id)
    result = CapabilityRequestTool(agent).execute(dict(problem="整理", requested_tools=["write_file"],
                                                        path_scope=[str(alias)]))
    assert not result.ok and result.error_code == "CHILD_MEMORY_WRITE_DENIED"
    result = CapabilityRequestTool(agent).execute(dict(problem="只读", requested_tools=["read_file"],
                                                        path_scope=[str(agent.home_paths.owner_memory_md)]))
    assert result.ok and json.loads(result.output)["status"] == "GRANTED", result.output
    assert not agent.subagents.runner_context.build_execution_context(child.id).write_boundary["capability_write_roots"]


def test_controlled_exec_keeps_memory_readonly(agent):
    from agent_py_agent.agent.tooling.controlled_exec import (
        ControlledExecToolRequest,
        execute_controlled_exec_tool,
    )
    from agent_py_agent.tests.test_host_files_access import _sandbox_ready

    if not _sandbox_ready():
        pytest.skip("当前平台没有可用的命令沙箱")
    child = _child(agent)
    boundary = _boundary(agent, child)
    owner = agent.home_paths.owner_home_dir
    workspace = owner / "workspace"
    boundary["controlled_exec_grants"] = [dict(grant_id="approved", request_id="req", run_id=child.id,
        command_allowlist=["touch"], path_scope=[str(workspace)], output_budget={"timeout_seconds": 10})]

    def run(path):
        return execute_controlled_exec_tool(ControlledExecToolRequest(
            params={"command": ["touch", str(path)], "cwd": str(workspace), "apply": True},
            workspace_root=owner, write_boundary=boundary))

    assert run(workspace / "output.txt").ok and (workspace / "output.txt").exists()
    target = owner / "memory/daily/child.txt"
    assert not run(target).ok and not target.exists()


def test_controlled_exec_memory_grant_refused(agent, bind_test_subagent_run):
    child = _child(agent)
    bind_test_subagent_run(agent, child.id)
    result = CapabilityRequestTool(agent).execute(dict(problem="整理", requested_tools=["controlled_exec"],
        path_scope=[str(agent.home_paths.owner_memory_dir)]))
    assert not result.ok and result.error_code == "CHILD_MEMORY_WRITE_DENIED"
