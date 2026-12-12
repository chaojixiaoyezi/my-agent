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
    request, = agent.subagents.load(child.id).capability_requests
    assert request.status == "CLOSED" and request.constraints["resolution_code"] == "CHILD_MEMORY_WRITE_DENIED"
    assert "record_lesson" in outcome.output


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
    assert result.error_code == "CHILD_MEMORY_WRITE_DENIED" and "已拒绝" in result.output
    assert json.loads(result.output)["outcome"] == "denied"
    assert agent.subagents.load(child.id).capability_requests[0].status == "CLOSED"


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
    from agent_py_agent.agent.agent_core.runner.prompt_context_summary import (
        _direct_child_prompt_row,
    )
    from agent_py_agent.agent.subagents.direct_parent_lifecycle import _direct_child_context_row

    assert _direct_child_prompt_row(_direct_child_context_row(agent.subagents.load(child.id)))["lessons"] == lessons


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
    from agent_py_agent.agent.agent_core.runtime.guidance import _task_event_payload
    from agent_py_agent.agent.contracts.subagent_completion import (
        subagent_completion_context_from_observations,
    )
    from agent_py_agent.agent.conversation.background_context import model_visible_wake_signal
    from agent_py_agent.agent.conversation.context_budget import (
        BackgroundContextBudget,
        _bounded_subagent_completion_item,
    )

    visible = model_visible_wake_signal(wake.to_dict())["metadata"]
    foreground, issues = subagent_completion_context_from_observations(
        store.observations.recent(thread.thread_id), root_task_ids={child.root_id})
    assert not issues
    item, = foreground["items"]
    bounded = _bounded_subagent_completion_item(item, BackgroundContextBudget(), ref_limit=2)
    for payload in (visible, item, bounded, _task_event_payload(wake)):
        assert LESSON_A["title"] in payload["lessons"][0]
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


def test_bounded_handoff(agent):
    from agent_py_agent.agent.subagents.runner_completion_payload import completion_handoff_payload

    task = _child(agent)
    original = [str(i) + "核" * 400 for i in range(7)]
    handoff = completion_handoff_payload(task, None, {"lessons": original})
    assert handoff["lessons"] == [value[:295] + "…[截断]" for value in original[:5]]
    assert handoff["lessons_total"] == 7 and handoff["lessons_omitted"] == 2
    assert handoff["lessons_truncated"] and handoff["lessons_read_tool"] == "list_agents"
    assert "lessons" not in completion_handoff_payload(task, None, {"lessons": [None, {}, 4, " "]})


def test_curator_skips_child_thread(agent):
    from agent_py_agent.agent.conversation.agent_thread import ensure_subagent_thread
    from agent_py_agent.agent.conversation.learning_source import user_dialogue_projection
    from agent_py_agent.agent.memory_store.curator_inputs import (
        CuratorMessageSource,
        _audit_window_excluded_thread_ids,
        _collect_messages,
    )
    from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget

    store = agent.conversation_store
    child = _child(agent)
    child.attributes["learning_source"] = user_dialogue_projection()
    thread = ensure_subagent_thread(agent.subagents, child)
    main = store.threads.get_or_create(dict(canonical_user_id="test", channel=agent.home_paths.owner_provider,
        owner_id=agent.home_paths.owner_id, channel_conversation_id="sample", channel_user_id="test"))
    for target in (thread, main):
        store.messages.append(dict(thread_id=target.thread_id, role="user", content="核对",
                                   metadata={"learning_source": user_dialogue_projection()}))
    source = CuratorMessageSource(store)
    for budget in (None, RetentionScanBudget.default(SimpleNamespace(retention_scan_slice_ms=5000))):
        rows, errors = _collect_messages(source=source, cursors={}, limit=20, max_chars=8000, budget=budget)
        assert not errors and [row.thread_id for row in rows] == [main.thread_id]
    events = [SimpleNamespace(thread_id=t.thread_id) for t in (thread, main)]
    excluded, errors, _ = _audit_window_excluded_thread_ids(source, events)
    assert not errors and excluded == {thread.thread_id}


def test_old_lesson_requires_review(agent):
    from agent_py_agent.agent.memory_store.candidate_models import (
        CandidateObservation,
        MemoryCandidate,
        MemoryScope,
    )

    row = agent.memory_candidates.observe(CandidateObservation(
        candidate_type="lesson", origin="subagent_lesson", content="核对版本", subject_key="project.review",
        scope=MemoryScope("project", "project:review"), source_task_ids=("source",), source_run_ids=("child",),
        promotion_target="lesson"))
    old = MemoryCandidate.from_record({**row.to_record(), "promotion_mode": "auto_eligible"})
    assert old.promotion_mode == row.promotion_mode == "manual_required"


@pytest.mark.parametrize("tools", [["remember"], ["read_file", "update_persona"]])
def test_create_memory_refused(agent, tools):
    parent = "main-parent"
    agent._current_run_params = RunParams(request_id=parent, run_id=parent, task_id=parent)
    with bind_creation_tool_authority(agent.tools.runtime_snapshot(run_id=parent, wait_for_mcp=False)):
        result = CreateSubagentsTool(agent).execute(dict(items=[dict(goal="整理", allowed_tools=tools)], defer_start=True))
    assert not result.ok and result.error_code == "CHILD_MEMORY_WRITE_DENIED"
    assert result.effect_outcome == "not_started" and tools[-1] in result.output and "record_lesson" in result.output


def test_cwd_memory_refused(agent, bind_test_subagent_run):
    child = _child(agent)
    bind_test_subagent_run(agent, child.id)
    result = CapabilityRequestTool(agent).execute(dict(problem="核对", requested_tools=["run_command"],
        path_scope=[str(agent.home_paths.owner_home_dir / "workspace")], cwd_scope=[str(agent.home_paths.owner_memory_dir)]))
    assert not result.ok and result.error_code == "CHILD_MEMORY_WRITE_DENIED" and "record_lesson" in result.output
    assert not agent.subagents.load(child.id).capability_requests


def test_route_memory_denied(agent):
    manager = agent.subagents
    child = _child(agent)
    manager.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="核对", needed_capability="remember", requested_tools=["remember"]))
    router = SimpleNamespace(search=lambda *args, **kwargs: [])
    route = manager.capability.route_capability_requests
    preview, = route(router, run_ids=[child.id]).records
    assert manager.load(child.id).capability_requests[0].status == "OPEN"
    record, = route(router, run_ids=[child.id], apply=True).records
    request, = manager.load(child.id).capability_requests
    assert request.status == "CLOSED" and request.constraints["resolution_code"] == "CHILD_MEMORY_WRITE_DENIED"
    assert record.status == "DENIED" and "已拒绝" in record.message and "主代理" in record.message
    assert preview.status == "WOULD_DENY" and "已拒绝" not in preview.message


def test_revoked_memory_not_requeued(agent):
    from agent_py_agent.agent.subagents.capability_auto_grant import (
        current_context_grants,
        requeue_revoked_grants,
    )
    from agent_py_agent.agent.subagents.models import CapabilityGrant

    manager = agent.subagents
    child = _child(agent)
    request = manager.lifecycle.record_capability_request(child.id, RecordCapabilityRequestParams(
        problem="整理", needed_capability="remember", requested_tools=["remember"]))

    def legacy(task):
        task.capability_requests[0].status = "GRANTED"
        task.capability_grants.append(CapabilityGrant(id="old", request_id=request.id, grant_to_run_id=task.id,
            tools=["remember"], request_scope={"parent_tool_authority": {"parent_run_id": task.parent_id}}))

    manager.mutate(child.id, legacy)
    task = manager.load(child.id)
    denials = {}
    assert not list(current_context_grants(manager, task, denials=denials))
    assert not requeue_revoked_grants(manager, task, denials)
    task = manager.load(child.id)
    assert [r.status for r in task.capability_requests] == ["GRANTED"]
    assert task.capability_grants[0].request_scope["revoked_reason_code"] == "CHILD_MEMORY_WRITE_DENIED"


def _approved_command(agent, command, *, network="enabled"):
    from agent_py_agent.agent.tooling.controlled_exec import (
        ControlledExecToolRequest,
        execute_controlled_exec_tool,
    )

    child = _child(agent)
    owner = agent.home_paths.owner_home_dir
    workspace = owner / "workspace"
    boundary = _boundary(agent, child)
    boundary["network_access_mode"] = network
    boundary["controlled_exec_grants"] = [dict(grant_id="approved", request_id="req", run_id=child.id,
        command_allowlist=[command[0]], path_scope=[str(workspace)], output_budget={"timeout_seconds": 10})]
    return execute_controlled_exec_tool(ControlledExecToolRequest(
        params={"command": command, "cwd": str(workspace), "apply": True},
        workspace_root=owner, write_boundary=boundary))


def test_exec_temp_and_cache(agent, monkeypatch, tmp_path):
    from agent_py_agent.tests.test_host_files_access import _sandbox_ready

    if not _sandbox_ready():
        pytest.skip("当前平台没有可用的命令沙箱")
    cache = tmp_path / "build" / ".cache"
    cache.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(cache.parent))
    before = agent.home_paths.owner_memory_md.stat().st_mtime_ns
    temp = _approved_command(agent, ["mktemp"])
    cached = _approved_command(agent, ["touch", str(cache / "stamp")], network="disabled")
    denied = _approved_command(agent, ["touch", str(agent.home_paths.owner_memory_md)])
    persona = _approved_command(agent, ["touch", str(agent.home_paths.owner_agents_md)])
    assert not persona.ok
    assert (temp.ok, cached.ok, denied.ok) == (True, True, False), (temp.output, cached.output, denied.output)
    assert (cache / "stamp").exists() and agent.home_paths.owner_memory_md.stat().st_mtime_ns == before


@pytest.mark.parametrize("system", ["Windows", "Linux", "Darwin"])
def test_exec_unavailable(agent, monkeypatch, system):
    from agent_py_agent.agent.attempt import sandbox

    monkeypatch.setattr(sandbox.platform, "system", lambda: system)

    def unavailable(self):
        raise sandbox.SandboxUnavailableError("SANDBOX_UNAVAILABLE")

    monkeypatch.setattr(sandbox.AttemptExecutionSandbox, "require_ready", unavailable)
    result = _approved_command(agent, ["mktemp"])
    assert result.error_code == "SANDBOX_UNAVAILABLE" and result.effect_outcome == "not_started"
    label = "macOS" if system == "Darwin" else system
    assert label in result.output and "经验" not in result.output
    assert result.output.index("文件工具") < result.output.index("父级")


def _linux_spec(agent, bwrap):
    from agent_py_agent.agent.tooling.sandbox import SandboxSpec

    owner = agent.home_paths.owner_home_dir
    return SandboxSpec(owner_home=owner, workspace=owner / "workspace", bwrap_path=bwrap, full_access=True,
        read_only_paths=tuple(Path(path) for path in _boundary(agent, _child(agent))["locked_files"]))


def test_missing_memory_mounts(agent):
    from dataclasses import replace

    from agent_py_agent.agent.tooling.sandbox import build_bwrap_argv

    owner = agent.home_paths.owner_home_dir
    archive = owner / "memory_archive"
    assert not archive.exists()
    spec = _linux_spec(agent, "bwrap")
    argv = build_bwrap_argv(spec)
    index = argv.index(str(archive))
    assert argv[index - 1:index + 3] == ["--tmpfs", str(archive), "--remount-ro", str(archive)]
    for selected in (spec, replace(spec, full_access=False, write_roots=(owner,))):
        for target in (agent.home_paths.owner_memory_policy_json, agent.home_paths.owner_memory_hot_md):
            original = target.read_text()
            target.unlink()
            mounts = build_bwrap_argv(selected)
            assert any(mounts[i:i + 3] == ["--ro-bind", str(target), str(target)] for i in range(len(mounts)))
            assert target.read_text() == original


def test_linux_memory_creation(agent):
    import subprocess

    from agent_py_agent.agent.tooling.sandbox import build_bwrap_argv, find_bwrap, probe_sandbox

    bwrap = find_bwrap()
    if not bwrap:
        pytest.skip("需要 Linux 和可用的 bwrap 才能执行真实挂载测试")
    readiness = probe_sandbox(bwrap_path=bwrap)
    if not readiness.ready:
        pytest.skip(f"bwrap 隔离自检未通过 {readiness.code}")
    owner = agent.home_paths.owner_home_dir
    archive = owner / "memory_archive"
    assert not archive.exists()
    argv = build_bwrap_argv(_linux_spec(agent, bwrap))
    result = subprocess.run([*argv, "--", "sh", "-c",
        'touch ./ok && ! touch ../memory_archive/entry && ! touch ../memory.md'], timeout=10)
    assert result.returncode == 0 and (owner / "workspace/ok").exists()
    assert not (archive / "entry").exists()

def _lesson_child(agent, parent):
    task = agent.subagents.create_run(goal="复核", thought="收集", plan=["核对"], parent_id=parent.id,
        root_id=parent.root_id, depth=parent.depth + 1, allowed_tools=["read_file"])
    agent.subagents.add_child(parent.id, task.id)
    return SimpleNamespace(manager=agent.subagents, agent=agent, task=task, tool=RecordLessonTool(agent))


def _lesson_parent(agent):
    store = agent.conversation_store
    task = _child(agent)
    thread = store.threads.get_or_create(dict(canonical_user_id="test", channel=agent.home_paths.owner_provider,
        owner_id=agent.home_paths.owner_id, channel_conversation_id="sample", channel_user_id="test"))
    store.tasks.bind(dict(thread_id=thread.thread_id, task_id=task.id, goal="整理", status="active"))
    return SimpleNamespace(manager=agent.subagents, agent=agent, task=task, tool=RecordLessonTool(agent))


def _lesson_surfaces(parent):
    from agent_py_agent.agent.agent_core.runtime.guidance import _task_event_payload
    from agent_py_agent.agent.contracts.subagent_completion import (
        subagent_completion_context_from_observations,
    )
    from agent_py_agent.agent.conversation.background_context import model_visible_wake_signal

    store = parent.agent.conversation_store
    wake, = [item for item in store.wakes.pending() if item.source_agent_id == parent.task.id]
    foreground, issues = subagent_completion_context_from_observations(
        store.observations.recent(wake.thread_id), root_task_ids={parent.task.root_id})
    assert not issues
    item, = foreground["items"]
    return model_visible_wake_signal(wake.to_dict())["metadata"], item, _task_event_payload(wake)


def _done_lessons(*lessons):
    return SubAgentParsedOutput(found=True, ok=True, status="DONE", summary="已完成", lessons=list(lessons))


def test_grandchild_lesson_delivery(agent):
    parent = _lesson_parent(agent)
    child = _lesson_child(agent, parent.task)
    assert _record(child, LESSON_A).ok
    assert _natural_result(child, _done_lessons("共同经验")).ok
    assert _natural_result(parent, _done_lessons("自己的经验", "共同经验")).ok
    expected = ["自己的经验", "共同经验", _output(child)["lessons"][-1]]
    assert LESSON_A["title"] in expected[-1]
    for surface in _lesson_surfaces(parent):
        assert surface["lessons"] == expected
    assert _output(parent)["lessons"] == expected
    assert not agent.memory_candidates.list()


def test_deep_lesson_count_and_report(agent):
    from agent_py_agent.agent.agent_core.orchestration.tools.list_agents import ListAgentsTool
    from agent_py_agent.agent.agent_core.runner.prompt_context_summary import (
        _direct_child_prompt_row,
    )
    from agent_py_agent.agent.subagents.direct_parent_lifecycle import _direct_child_context_row

    parent = _lesson_parent(agent)
    child = _lesson_child(agent, parent.task)
    leaf = _lesson_child(agent, child.task)
    full = "核对" * 240 + "最后复核清单"
    assert _record(leaf, {**LESSON_A, "procedure": full}).ok
    assert _natural_result(leaf).ok
    assert _natural_result(child, _done_lessons("共同", "第二", "第三", "第四")).ok
    assert _natural_result(parent, _done_lessons("共同", "第五")).ok
    row = _direct_child_prompt_row(_direct_child_context_row(agent.subagents.load(leaf.task.id)))
    assert row["lessons"][0].endswith("…[截断]") and row["lessons_truncated"]
    for surface in _lesson_surfaces(parent):
        assert surface["lessons"] == ["共同", "第五", "第二", "第三", "第四"]
        assert surface["lessons_omitted"] == 1 and surface["lessons_total"] == 6
        assert surface["lessons_truncated"] and surface["lessons_read_tool"] == "list_agents"
    tool = ListAgentsTool(agent)
    for node, source in ((parent, child), (child, leaf), (leaf, None)):
        reply = tool.execute({"run_id": node.task.id})
        assert reply.ok
        report = json.loads(reply.result_envelope["tool_output_policy"]["live_prompt_output"])["lesson_report"]
        assert report["run_id"] == node.task.id and "output_json" not in report
        if source:
            assert report["child_run_ids"] == [source.task.id]
        else:
            assert full in report["lessons"][0]


def test_many_lessons_fit_background_budget(agent):
    from agent_py_agent.agent.conversation.context_budget import (
        BackgroundContextPayloadRequest,
        bounded_background_context_payload,
    )
    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    rows = [dict(task_id=f"child-{i}", root_task_id="root", completion_message="结果" * 250,
                 final_report_ref=f"reports/{i}/final_report.md", lessons=[str(j) + "甲" * 299 for j in range(5)])
            for i in range(12)]
    result = bounded_background_context_payload(BackgroundContextPayloadRequest(
        bundle={}, agent_tree={}, active_wake_signal={"metadata": {"batch": rows}}, pending_wake_signals=[],
        subagent_completions={"items": rows}))
    assert estimate_tokens(result) <= 8000
    assert not result["_projection"].get("protected_facts_exceed_budget")
    for projected in (result["active_wake_signal"]["metadata"]["batch"], result["subagent_completions"]["items"]):
        assert len(projected) == len(rows)
        for row, original in zip(projected, rows, strict=True):
            assert row["final_report_ref"] == original["final_report_ref"]
            assert row["lessons_truncated"] and row["lessons_read_tool"] == "list_agents"
            assert row["lessons_total"] == 5 and row["lessons_omitted"] == 5 - len(row["lessons"])
            assert row["lessons"][0].endswith("…[截断]")
    assert len(rows[0]["lessons"]) == 5 and len(rows[0]["lessons"][0]) == 300


def test_exec_owner_policy_shape(agent):
    from agent_py_agent.agent.common.owner_memory import owner_memory_roots
    from agent_py_agent.agent.tooling.controlled_exec import _child_sandbox

    owner = agent.home_paths.owner_home_dir
    spec = _child_sandbox({}, owner, SimpleNamespace(cwd=owner / "workspace")).spec
    assert spec.write_scope_denied_roots == (agent.home_paths.root / "owners",)
    assert spec.extra_write_roots == (owner,) and not spec.implicit_attempt_write_roots
    assert spec.protected_write_paths == tuple(owner_memory_roots(owner))


def test_failed_command_guidance(agent, monkeypatch):
    from agent_py_agent.agent.subagents.shell_gateway import plan_shell_command
    from agent_py_agent.agent.subagents.shell_gateway_execution import ShellGatewayExecutionResult
    from agent_py_agent.agent.tooling import controlled_exec

    def failed(request, **kwargs):
        return ShellGatewayExecutionResult(plan_shell_command(request), executed=True, exit_code=1)

    monkeypatch.setattr(controlled_exec, "execute_shell_command", failed)
    result = _approved_command(agent, ["pwd"])
    assert not result.ok and result.error_code == "COMMAND_FAILED" and result.effect_outcome == "failed"
    assert "record_lesson" in result.next_action and "record_lesson" in result.render_for_prompt()
    assert json.loads(result.output)["execution"]["exit_code"] == 1


def test_linux_missing_memory_files_ordinary_command(agent):
    from agent_py_agent.agent.tooling.registry_invoke import (
        AuthorizedToolDispatchRequest,
        _tool_params_with_runtime_boundary,
    )
    from agent_py_agent.agent.tooling.sandbox import find_bwrap, probe_sandbox
    from agent_py_agent.tests.test_host_files_access import _shell

    bwrap = find_bwrap()
    if not bwrap or not probe_sandbox(bwrap_path=bwrap).ready:
        pytest.skip("需要 Linux 和通过自检的 bwrap")
    home = agent.home_paths
    owner = home.owner_home_dir
    shell = _shell({"root": home.root, "main": owner}, scoped=True)
    params = _tool_params_with_runtime_boundary(AuthorizedToolDispatchRequest(
        tool_name="run_command", tool=shell, tool_params={}, workspace_root=owner,
        write_boundary=_boundary(agent, _child(agent))))
    sandbox = {key: value for key, value in params.items() if key.startswith("__sandbox_")}
    for run in (lambda: shell.execute({"command": "pwd", "working_dir": str(owner), **sandbox}),
                lambda: _approved_command(agent, ["pwd"])):
        home.owner_memory_policy_json.unlink()
        home.owner_memory_hot_md.unlink()
        result = run()
        assert result.ok, result.output
        assert home.owner_memory_hot_md.read_text().strip()
        assert json.loads(home.owner_memory_policy_json.read_text())["schema_version"] == "memory-policy.v1"


def test_identical_preview_prefixes_and_omissions_climb(agent):
    from agent_py_agent.agent.agent_core.orchestration.tools.list_agents import ListAgentsTool

    parent = _lesson_parent(agent)
    child = _lesson_child(agent, parent.task)
    leaf = _lesson_child(agent, child.task)
    prefix = "按清单核实" * 70
    entries = [prefix + "一", prefix + "二", "丙", "丁", "戊", "己", "庚"]
    assert _natural_result(leaf, _done_lessons(*entries)).ok
    assert _natural_result(child, _done_lessons(entries[0])).ok
    assert _natural_result(parent).ok
    for surface in _lesson_surfaces(parent):
        assert surface["lessons_total"] == 7 and surface["lessons_omitted"] == 2
        assert len(surface["lessons"]) == 5 and surface["lessons"][0] == surface["lessons"][1]
        assert surface["lessons"][0].endswith("…[截断]") and "lesson_keys" not in surface
    report = json.loads(ListAgentsTool(agent).execute({"run_id": leaf.task.id}).output)["lesson_report"]
    assert report["lessons"] == entries


def test_lesson_budget_measures_rendered_context():
    from agent_py_agent.agent.conversation.background_context import (
        PreparedBackgroundContext,
        render_background_context,
    )
    from agent_py_agent.agent.conversation.context_budget import BackgroundContextPayloadRequest
    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    rows = [dict(task_id=f"child-{i}", root_task_id="root", completion_message="结果" * 250,
                 final_report_ref=f"reports/{i}/final_report.md", lessons=[str(j) + "甲" * 299 for j in range(5)])
            for i in range(12)]
    payload = BackgroundContextPayloadRequest(
        bundle={}, agent_tree={}, active_wake_signal={"metadata": {"batch": rows}}, pending_wake_signals=[],
        subagent_completions={"items": rows})
    rendered = render_background_context(PreparedBackgroundContext(payload, (), {}, (), False))
    assert estimate_tokens(rendered) <= 8000 and "protected_facts_exceed_budget" not in rendered
    assert "lessons_truncated" in rendered and "list_agents" in rendered


def _read_lesson_report(agent, task):
    from agent_py_agent.agent.agent_core.orchestration.tools.list_agents import ListAgentsTool

    reply = ListAgentsTool(agent).execute({"run_id": task.id})
    assert reply.ok
    return json.loads(reply.result_envelope["tool_output_policy"]["live_prompt_output"])["lesson_report"]


def test_stopped_coordinator_delivers_worker_lessons(agent):
    from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
    from agent_py_agent.tests.test_gateway_agent_control_service import _stop_and_wait

    parent = _lesson_parent(agent)
    links = agent.conversation_store.tasks
    thread = links.thread_for(parent.task.id)
    root = dict(thread_id=thread.thread_id, task_id=parent.task.root_id)
    links.bind(dict(**root, goal="汇总", status="active"))
    links.select_workspace_task(root)
    agent.subagents.lifecycle.prepare_runner_attempt(parent.task.id)
    child = _lesson_child(agent, parent.task)
    assert _natural_result(child, _done_lessons("保留复核步骤")).ok
    scope = GatewayControlScope("test", agent.home_paths.owner_provider, "sample")
    result = _stop_and_wait(agent, scope=scope, run_id=parent.task.id, operation_id="stop-coordinator")
    assert result["status"] == "delivered"
    for surface in _lesson_surfaces(parent):
        assert surface["status"] == "CANCELLED"
        assert surface["lessons"] == ["保留复核步骤"]
    report = _read_lesson_report(agent, parent.task)
    assert report["child_run_ids"] == [child.task.id] and report["lessons"] == []


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_incomplete_child_lesson_sources(agent, monkeypatch, unreadable, partial):
    parent = _lesson_parent(agent)
    if partial:
        first = _lesson_child(agent, parent.task)
        assert _natural_result(first, _done_lessons("已核对")).ok
    worker = _lesson_child(agent, parent.task)
    if unreadable:
        assert _natural_result(worker, _done_lessons("待补读")).ok
        load = agent.subagents.list_runs_by_ids_report

        def missing(ids):
            report = load(ids)
            return SimpleNamespace(runs=[run for run in report.runs if run.id != worker.task.id],
                                   load_errors=[{"run_id": worker.task.id}])

        monkeypatch.setattr(agent.subagents, "list_runs_by_ids_report", missing)
    else:
        agent.subagents.mutate(worker.task.id, lambda task: setattr(task, "status", "RUNNING"))
    assert _natural_result(parent).ok
    for surface in _lesson_surfaces(parent):
        assert surface["lessons_truncated"] and surface["lesson_sources_pending"] == 1
        assert surface["lessons_read_tool"] == "list_agents"
        assert surface["lessons"] == (["已核对"] if partial else [])
        assert surface["lessons_total"] == int(partial) and surface["lessons_omitted"] == 0
    if unreadable:
        assert _output(parent)["lesson_snapshot_errors"] == 1
        monkeypatch.setattr(agent.subagents, "list_runs_by_ids_report", load)
    else:
        assert _natural_result(worker, _done_lessons("待补读")).ok
    assert worker.task.id in _read_lesson_report(agent, parent.task)["child_run_ids"]
    assert _read_lesson_report(agent, worker.task)["lessons"] == ["待补读"]


def test_recovered_coordinator_without_output_delivers_worker_lessons(agent, tmp_path):
    from agent_py_agent.agent.subagents.runner_completion_wake import RunnerCompletionNotifier
    from agent_py_agent.agent.subagents.services.runtime_closeout import advance_pending_closeout
    from agent_py_agent.tests.test_closeout_recovery_dependencies import _pending_task

    parent = _lesson_parent(agent)
    worker = _lesson_child(agent, parent.task)
    assert _natural_result(worker, _done_lessons("保留核对步骤")).ok
    task = agent.subagents.load(parent.task.id)
    saved, fact, _, _ = _pending_task(tmp_path, task.id)
    task.attributes.update(saved.attributes)
    task.status = saved.status
    fact["output_json"] = ""
    store = agent.conversation_store
    notifier = RunnerCompletionNotifier(store.tasks, store.wakes, agent.subagents.load, agent.subagents.save)
    outcome = advance_pending_closeout(None, task, fact, save_task=agent.subagents.save,
                                       notify_result=notifier.notify_result)
    assert outcome["advanced"]
    for surface in _lesson_surfaces(parent):
        assert surface["lessons"] == ["保留核对步骤"]


def test_foreground_lesson_section_budget():
    from agent_py_agent.agent.contracts.subagent_completion import COMPLETION_LESSON_COUNT
    from agent_py_agent.agent.gateway_parts.request_prompt import (
        _append_subagent_completions_prompt,
    )
    from agent_py_agent.agent.memory_archive.tokens import estimate_tokens

    rows = [dict(task_id=f"child-{i}", root_task_id="root", completion_message="完成",
                 lessons=[str(j) + "甲" * 299 for j in range(5)]) for i in range(12)]
    lines = []
    _append_subagent_completions_prompt(lines, {"items": rows})
    tokens = estimate_tokens("\n".join(lines))
    print(f"foreground_completion_tokens={tokens}")
    section = json.loads(lines[-1])
    assert [item["task_id"] for item in section["items"]] == [row["task_id"] for row in rows]
    assert sum(len(item["lessons"]) for item in section["items"]) == COMPLETION_LESSON_COUNT
    assert section["lessons_total"] == 60 and section["lessons_omitted"] == 55
    assert section["lessons_truncated"] and section["lessons_read_tool"] == "list_agents"
    for item in section["items"]:
        if len(item["lessons"]) < 5:
            assert item["lessons_truncated"] and item["lessons_read_tool"] == "list_agents"
            assert item["lessons_total"] == 5 and item["lessons_omitted"] == 5 - len(item["lessons"])
    assert all(len(row["lessons"]) == 5 for row in rows)
    assert tokens < 4000


def test_seed_restore_and_refusal_logs(agent, caplog, monkeypatch):
    import logging

    from agent_py_agent.agent.tooling.sandbox import MissingMemoryMount, build_bwrap_argv
    from agent_py_agent.agent.user_space import home_layout_v2

    caplog.set_level(logging.INFO, logger="agent_py_agent.agent.tooling.sandbox")
    target = agent.home_paths.owner_memory_hot_md
    relative = str(target.relative_to(agent.home_paths.owner_home_dir))
    spec = _linux_spec(agent, "bwrap")
    target.unlink()
    build_bwrap_argv(spec)
    build_bwrap_argv(spec)
    target.unlink()

    def unavailable(*args):
        raise OSError("synthetic private path")

    monkeypatch.setattr(home_layout_v2, "restore_owner_memory_seed", unavailable)
    with pytest.raises(MissingMemoryMount):
        build_bwrap_argv(spec)
    records = [r for r in caplog.records if getattr(r, "owner_relative_path", None) == relative]
    assert [(r.event, r.reason) for r in records] == [
        ("memory_seed_restored", "missing"), ("memory_mount_refused", "OSError")]
    assert "synthetic private path" not in caplog.text


def test_background_memory_refusal_explains_next_step(monkeypatch, tmp_path):
    from agent_py_agent.agent.tooling import shell
    from agent_py_agent.agent.tooling.sandbox import MissingMemoryMount

    reason = "无法恢复记忆导航文件，请改用已授权文件工具。"

    def reject(*args):
        raise MissingMemoryMount(reason)

    monkeypatch.setattr(shell, "_sandbox_network_plan", reject)
    outcome = shell.ShellTool(tmp_path)._start_background_command(
        "never", tmp_path, (None, None, None), shell.ProcessAccessScope("local/main", "thread", str(tmp_path)))
    assert not outcome.ok and outcome.effect_outcome == "not_started"
    assert outcome.error_code == "SANDBOX_UNAVAILABLE" and reason in outcome.output
