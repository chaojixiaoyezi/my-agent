"""LLM: focused tests for formal subagent capability requests.

函数/模块用途: 验证 runner 能通过 capability_request 工具记录正式能力申请，且不能替其他 run_id 越权写入。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.capability_request_tool import CapabilityRequestTool
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
)
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.role_templates import ROLE_BASE_TOOLS
from agent_py_agent.agent.subagents.services.hierarchy.scheduler import (
    HierarchyChildSpec,
    HierarchyScheduleRequest,
)


def _agent_with_current_run(bind_test_subagent_run, tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    parent = manager.create_run(goal="root", thought="decide", plan=["delegate"])
    task = manager.create_run(
        goal="need controlled exec",
        thought="ask parent",
        plan=["request"],
        parent_id=parent.id,
        root_id=parent.id,
        depth=1,
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)
    return agent, manager, task


def test_capability_request_tool_records_open_request(bind_test_subagent_run, tmp_path):
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要执行 pwd 和 python3 生成真实环境证据。",
            "needed_capability": "controlled_exec",
            "capability_type": "shell",
            "requested_tools": ["controlled_exec"],
            "requested_commands": ["pwd", "python3"],
            "path_scope": [str(tmp_path)],
            "output_budget": {"stdout_bytes": 1024, "stderr_bytes": 512},
            "risk_level": "low",
        }
    )

    assert result.ok is True
    payload = json.loads(result.output)
    loaded = manager.load(task.id)
    request = loaded.capability_requests[0]
    assert payload["request_id"] == request.id
    assert payload["next_action"] == "route_capability_request"
    assert request.status == "OPEN"
    assert request.needed_capability == "controlled_exec"
    assert request.requested_tools == ["controlled_exec"]
    assert request.requested_commands == ["pwd", "python3"]
    assert request.output_budget["stdout_bytes"] == 1024


def test_capability_request_tool_canonicalizes_unique_parent_mcp_leaf_name(bind_test_subagent_run, tmp_path):
    """A user-natural short MCP name becomes the one exact parent registry name, never fuzzy."""
    manager = SubAgentManager(tmp_path / "subs")
    parent_id = "gateway-request-1"
    task = manager.create_run(
        goal="need desktop tools",
        thought="ask root parent",
        plan=["request"],
        parent_id=parent_id,
        root_id=parent_id,
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)
    task.attributes[DIRECT_PARENT_TOOL_AUTHORITY_ATTR] = {
        "schema_version": "direct_parent_tool_authority.v1",
        "parent_run_id": task.parent_id,
        "available_tool_names": [
            "mcp__computer_use__list_windows",
            "mcp__computer_use__take_screenshot_with_ocr",
        ],
        "snapshot_hash": "sha256:test",
        "owner_type": "main_agent",
    }
    manager.save(task)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要列出窗口并截图识字。",
            "capability_type": "mcp",
            "requested_mcp_tools": ["list_windows", "take_screenshot_with_ocr"],
        }
    )

    request = manager.load(task.id).capability_requests[0]
    assert result.ok is True
    assert request.status == "OPEN"
    assert request.requested_mcp_tools == [
        "mcp__computer_use__list_windows",
        "mcp__computer_use__take_screenshot_with_ocr",
    ]


def test_capability_request_tool_does_not_guess_ambiguous_mcp_leaf_name(bind_test_subagent_run, tmp_path):
    """Two parent servers with the same leaf keep the short name unresolved and fail closed later."""
    manager = SubAgentManager(tmp_path / "subs")
    parent_id = "gateway-request-2"
    task = manager.create_run(
        goal="need desktop tools",
        thought="ask root parent",
        plan=["request"],
        parent_id=parent_id,
        root_id=parent_id,
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)
    task.attributes[DIRECT_PARENT_TOOL_AUTHORITY_ATTR] = {
        "schema_version": "direct_parent_tool_authority.v1",
        "parent_run_id": task.parent_id,
        "available_tool_names": [
            "mcp__desktop_a__list_windows",
            "mcp__desktop_b__list_windows",
        ],
        "snapshot_hash": "sha256:test",
        "owner_type": "main_agent",
    }
    manager.save(task)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要列出窗口。",
            "capability_type": "mcp",
            "requested_mcp_tools": ["list_windows"],
        }
    )

    assert result.ok is True
    assert manager.load(task.id).capability_requests[0].requested_mcp_tools == [
        "list_windows"
    ]


def test_capability_request_tool_moves_unique_mcp_leaf_out_of_generic_tools(bind_test_subagent_run, tmp_path):
    """MiniMax may use requested_tools for a desktop short name; host canonicalization stays exact."""
    manager = SubAgentManager(tmp_path / "subs")
    parent_id = "gateway-request-3"
    task = manager.create_run(
        goal="need desktop tools",
        thought="ask root parent",
        plan=["request"],
        parent_id=parent_id,
        root_id=parent_id,
        attributes={
            DIRECT_PARENT_TOOL_AUTHORITY_ATTR: {
                "schema_version": "direct_parent_tool_authority.v1",
                "parent_run_id": parent_id,
                "available_tool_names": [
                    "mcp__computer_use__list_windows",
                    "mcp__computer_use__take_screenshot",
                ],
                "snapshot_hash": "sha256:test",
                "owner_type": "main_agent",
            }
        },
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要列出窗口并截图。",
            "capability_type": "tool",
            "requested_tools": ["list_windows", "take_screenshot"],
        }
    )

    request = manager.load(task.id).capability_requests[0]
    assert result.ok is True
    assert request.requested_tools == []
    assert request.requested_mcp_tools == [
        "mcp__computer_use__list_windows",
        "mcp__computer_use__take_screenshot",
    ]


def test_capability_request_tool_scopes_cross_run_writes_to_current_runner(bind_test_subagent_run, tmp_path):
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)
    other = manager.create_run(goal="other", thought="separate", plan=["noop"])

    result = CapabilityRequestTool(agent).execute(
        {
            "run_id": other.id,
            "problem": "试图替别的 run 申请工具。",
            "needed_capability": "controlled_exec",
        }
    )

    payload = json.loads(result.output)
    assert result.ok is True
    assert payload["run_id"] == task.id
    assert "explicit_scope_overridden_by_current_runner" in payload["scope_warnings"]
    assert payload["scope_resolution"]["ignored_explicit"]["run_id"] == other.id
    assert len(manager.load(task.id).capability_requests) == 1
    assert manager.load(other.id).capability_requests == []


def test_capability_request_tool_rejects_ignored_alias_without_structured_target(bind_test_subagent_run, tmp_path):
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "旧字段不应当成正式能力名。",
            "capability": "controlled_exec",
        }
    )

    assert result.ok is False
    assert result.error_code == "CAPABILITY_REQUEST_INVALID"
    assert json.loads(result.output)["json_path"] == "$.capability"
    assert result.effect_outcome == "not_started"
    assert manager.load(task.id).capability_requests == []


def test_capability_request_tool_rejects_prose_only_tool_request(bind_test_subagent_run, tmp_path):
    """模型在 prose 里说出工具名不构成权限目标，也不得写账或唤醒父级。"""
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要 create_subagents，但当前工具快照里没有它。",
            "needed_capability": "subagent_orchestration",
            "capability_type": "tool",
            "expected_output": "能够创建下级代理",
        }
    )

    assert result.ok is False
    assert result.error_code == "TOOL_PARAMETER_REQUIRED"
    assert "requested_tools" in result.output
    assert manager.load(task.id).capability_requests == []


def test_capability_request_tool_does_not_parse_stringified_object_fields(bind_test_subagent_run, tmp_path):
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "字符串 JSON 不应作为结构字段。",
            "needed_capability": "controlled_exec",
            "output_budget": '{"stdout_bytes": 1024}',
            "constraints": '{"delete_policy":"trash_only"}',
        }
    )

    assert result.ok is False
    assert result.error_code == "CAPABILITY_REQUEST_INVALID"
    details = json.loads(result.output)
    assert [issue["path"] for issue in details["issues"]] == ["$.output_budget", "$.constraints"]
    assert details["recorded"] is False
    assert manager.load(task.id).capability_requests == []


def test_capability_request_tool_blocks_root_run_requests(bind_test_subagent_run, tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    root = manager.create_run(
        goal="root owns decisions",
        thought="decide",
        plan=["delegate"],
        role="coordinator",
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, root.id)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "root 想删除任务目录里的临时文件。",
            "needed_capability": "delete_file",
            "requested_tools": ["delete_file"],
        }
    )

    assert result.ok is False
    assert result.error_code == "TOOL_NOT_ALLOWED"
    assert "root run 不走 capability_request" in result.output
    assert manager.load(root.id).capability_requests == []


def test_capability_request_tool_reports_typed_required_parameter_errors(bind_test_subagent_run, tmp_path):
    agent, _manager, _task = _agent_with_current_run(bind_test_subagent_run, tmp_path)

    missing_problem = CapabilityRequestTool(agent).execute({})

    assert missing_problem.ok is False
    assert missing_problem.error_code == "CAPABILITY_REQUEST_INVALID"
    details = json.loads(missing_problem.output)
    assert details["json_path"] == "$.problem"
    assert details["actual_type"] == "missing"
    assert details["expected_type"] == "string"


def test_top_level_worker_can_request_capability(bind_test_subagent_run, tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    task = manager.create_run(
        goal="top-level child needs network",
        thought="ask main parent",
        plan=["request"],
        role="worker",
    )
    agent = SimpleNamespace(subagents=manager)
    bind_test_subagent_run(agent, task.id)

    result = CapabilityRequestTool(agent).execute(
        {
            "problem": "需要 web_fetch 核验网页。",
            "needed_capability": "network",
            "requested_tools": ["web_fetch"],
        }
    )

    assert result.ok is True
    assert manager.load(task.id).capability_requests[0].requested_tools == ["web_fetch"]


def test_capability_request_tool_is_registered_for_simple_agent(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)

    root_specs = {spec.name: spec for spec in agent.tools.specs(include_orchestration=True)}
    child_specs = {
        spec.name: spec
        for spec in agent.tools.specs(
            allowed_tools=["capability_request"],
            include_orchestration=True,
        )
    }

    assert "capability_request" in agent.tools.tools
    assert "capability_request" not in root_specs
    assert child_specs["capability_request"].category == "orchestration"


def test_root_tool_search_cannot_rediscover_child_only_capability_request(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    snapshot = agent.tools.runtime_snapshot(run_id="gateway-request")

    hits = agent.tools.search_deferred_specs(
        "正式能力申请 capability request",
        runtime_snapshot=snapshot,
    )

    assert "capability_request" not in snapshot.available_tool_names
    assert all(spec.name != "capability_request" for spec in hits)


def test_capability_request_tool_role_default_still_requires_parent_scope(tmp_path):
    assert "capability_request" in ROLE_BASE_TOOLS
    assert "process_session" in ROLE_BASE_TOOLS
    manager = SubAgentManager(tmp_path / "subs")
    deliverables = tmp_path / "deliverables"
    parent = manager.create_run(
        goal="parent",
        thought="split",
        plan=["delegate"],
        allowed_tools=[
            "schedule_child_subagents",
            "dispatch_subagents",
            "inspect_agent_tree",
            "capability_request",
        ],
        extra_write_roots=[str(deliverables)],
    )

    result = manager.hierarchy.schedule_child_runs(
        params=HierarchyScheduleRequest(
            parent_run_id=parent.id,
            child_specs=[
                HierarchyChildSpec(
                    goal=f"写入 {deliverables}/leaf/solution.py，并在缺 shell 时申请 controlled_exec。",
                    agent_name="leaf-capability",
                    role="worker",
                )
            ],
            apply=True,
        )
    )

    leaf = manager.load(result.created_run_ids[0])
    assert "capability_request" in leaf.allowed_tools


def test_capability_request_tool_is_not_added_when_parent_lacks_it(tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    parent = manager.create_run(
        goal="parent",
        thought="split",
        plan=["delegate"],
        allowed_tools=[
            "schedule_child_subagents",
            "dispatch_subagents",
            "inspect_agent_tree",
        ],
    )

    result = manager.hierarchy.schedule_child_runs(
        params=HierarchyScheduleRequest(
            parent_run_id=parent.id,
            child_specs=[
                HierarchyChildSpec(
                    goal="只能使用父级已有能力。",
                    agent_name="leaf-no-capability-request",
                    role="worker",
                )
            ],
            apply=True,
        )
    )

    leaf = manager.load(result.created_run_ids[0])
    assert "capability_request" not in leaf.allowed_tools


def test_root_execution_context_hides_capability_request_tool(tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    root = manager.create_run(
        goal="root 负责调度",
        thought="root 没有上级",
        plan=["派工"],
        role="coordinator",
        allowed_tools=["schedule_child_subagents", "dispatch_subagents", "capability_request"],
    )
    child = manager.create_run(
        goal="child 需要可申请能力",
        thought="child 有父级",
        plan=["执行"],
        parent_id=root.id,
        root_id=root.id,
        depth=1,
        role="worker",
        allowed_tools=["read_file", "write_file", "capability_request"],
    )

    root_context = manager.runner_context.build_execution_context(root.id)
    child_context = manager.runner_context.build_execution_context(child.id)

    assert "capability_request" not in root_context.allowed_tools
    assert "capability_request" in child_context.allowed_tools


def test_top_level_worker_context_keeps_capability_request(tmp_path):
    manager = SubAgentManager(tmp_path / "subs")
    worker = manager.create_run(
        goal="主代理直接派的小傻妞要查网页",
        thought="缺能力就向主代理申请",
        plan=["执行"],
        role="worker",
        allowed_tools=["read_file", "write_file", "capability_request"],
    )

    context = manager.runner_context.build_execution_context(worker.id)

    assert "capability_request" in context.allowed_tools


def _request_through_operation_ledger(tmp_path, agent, arguments):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call

    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    execution = execute_canonical_test_call(
        tmp_path, tools={"capability_request": CapabilityRequestTool(agent)}, tool_name="capability_request",
        arguments=arguments, operation_store=store, operation_store_required=True, operation_id="op-h4",
    )
    return execution.result, store.get_tool_operation(owner_id="test-owner", run_id="test-run", operation_id="op-h4")


def test_input_refusal_settles_operation_failed_not_unknown(bind_test_subagent_run, tmp_path):
    """C1 真实形态（2026-10-01）：只写 problem/needed_capability 的申请在写账前被拒，操作账必须是 failed，不是结果未知。"""
    agent, manager, task = _agent_with_current_run(bind_test_subagent_run, tmp_path)
    result, record = _request_through_operation_ledger(tmp_path, agent, {
        "problem": "需要读取更多原文。", "needed_capability": "read_more", "capability_type": "tool",
        "expected_output": "能继续改编", "tried": ["read_file"], "evidence": ["缺少权限"],
    })

    assert result.ok is False and result.error_code == "TOOL_PARAMETER_REQUIRED"
    assert result.effect_outcome == "not_started"
    assert record.status == "failed" and not record.unknown_reason
    assert manager.load(task.id).capability_requests == []


def test_nested_capability_submission_resumes_waiting_direct_parent_without_grant(bind_test_subagent_run, tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.agent.subagents.direct_parent_lifecycle import (
        mark_parent_waiting_for_direct_children,
        parent_wait_blocks_dispatch,
    )

    agent, manager, child = _agent_with_current_run(bind_test_subagent_run, tmp_path)
    parent = manager.load(child.parent_id)
    parent.status = 'PENDING'
    manager.save(parent)
    child.status = 'RUNNING'
    manager.save(child)
    mark_parent_waiting_for_direct_children(manager, parent.id, [child.id])
    started = []
    monkeypatch.setattr(capability_auto_sweep, 'auto_start_orphan_run',
        lambda host, run_id: started.append(run_id) or {'started': 1})
    outcome = CapabilityRequestTool(agent).execute({'problem': 'missing external capability',
        'needed_capability': 'future_test_tool', 'capability_type': 'tool',
        'requested_tools': ['future_test_tool']})
    assert outcome.ok
    assert started == [parent.id]
    assert not parent_wait_blocks_dispatch(manager.load(parent.id))
    assert manager.load(child.id).capability_requests[0].status == 'OPEN'
    assert manager.load(child.id).capability_grants == []


def test_duplicate_nested_request_already_seen_does_not_restart_parent(bind_test_subagent_run, tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.dispatch import capability_auto_sweep
    from agent_py_agent.agent.subagents.direct_parent_lifecycle import (
        direct_child_capability_facts,
        mark_parent_waiting_for_direct_children,
    )

    agent, manager, child = _agent_with_current_run(bind_test_subagent_run, tmp_path)
    parent = manager.load(child.parent_id)
    parent.status = 'PENDING'
    manager.save(parent)
    child.status = 'RUNNING'
    manager.save(child)
    mark_parent_waiting_for_direct_children(manager, parent.id, [child.id])
    started = []
    monkeypatch.setattr(capability_auto_sweep, 'auto_start_orphan_run',
        lambda host, run_id: started.append(run_id) or {'started': 1})
    args = {'problem': 'same missing external capability', 'needed_capability': 'future_test_tool',
        'capability_type': 'tool', 'requested_tools': ['future_test_tool']}
    first = CapabilityRequestTool(agent).execute(args)
    seen = manager.load(child.id)
    mark_parent_waiting_for_direct_children(manager, parent.id, [child.id],
        observed_children={child.id: {'status': 'RUNNING', **direct_child_capability_facts(seen)}})
    second = CapabilityRequestTool(agent).execute(args)
    assert first.ok and second.ok
    assert json.loads(first.output)['request_id'] == json.loads(second.output)['request_id']
    assert started == [parent.id]
    assert len(manager.load(child.id).capability_requests) == 1
