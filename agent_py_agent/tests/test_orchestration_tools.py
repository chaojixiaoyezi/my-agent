"""orchestration_tools.py 单元测试。

测试编排工具注册、权限控制、执行边界等功能。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.agent.capability import CapabilityRouter
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call


def _register_authority_chain(agent: object, run_id: str, *, task_id: str = "") -> str:
    """seq 253 闭合：MANAGED authority 门要求 run 登记真实权威链（生产同一
    登记入口 record_run_creation），返回 current attempt_id。"""

    repo = getattr(getattr(agent, "subagents", None), "runtime_db", None)
    if repo is None:
        return "test-attempt"
    record = repo.record_run_creation(
        owner_id="owner-a",
        goal=f"orchestration gate {run_id}",
        conversation_task_id=task_id or f"task-{run_id}",
        thread_id=f"thread-{run_id}",
        run_id=run_id,
        role="assistant",
    )
    return str(record["attempt_id"])


def test_create_subagents_model_spec_uses_template_index_not_full_prompt():
    from agent_py_agent.agent.agent_core.orchestration.tool_specs import (
        build_create_subagents_model_spec,
    )

    spec = build_create_subagents_model_spec()
    item_schema = spec.input_schema["properties"]["items"]["items"]
    # 7101c9fa2 起角色模板索引只挂在 items[].role，顶层不再有同名重复字段。
    role_detail = item_schema["properties"]["role"]["description"]

    assert "模板位置" not in role_detail
    assert "worker" in role_detail
    assert "可用角色模板索引" in role_detail
    assert "role" not in spec.input_schema["properties"]
    assert "你是执行子代理" not in role_detail
    assert "count" not in spec.parameter_descriptions
    # 模型必须看到两种字段的实际作用；说明不改变原有数组参数协议。
    allowed = item_schema["properties"]["allowed_tools"]
    permitted = item_schema["properties"]["delegation_constraints"]["properties"]["permitted_tools"]
    assert allowed["type"] == permitted["type"] == "array"
    assert allowed["items"] == permitted["items"] == {"type": "string"}
    assert "补齐默认" in allowed["description"]
    assert "覆盖 allowed_tools" in permitted["description"]
    assert "审批不能绕过" in permitted["description"]
    assert "count" not in spec.input_schema["properties"]
    assert "count" not in item_schema["properties"]
    assert spec.input_schema["required"] == ["items"]
    assert all('"items"' in example and '"goal"' in example for example in spec.examples)
    assert "职责短标题" in item_schema["properties"]["description"]["description"]
    assert item_schema["required"] == ["goal"]
    assert list(item_schema["properties"])[:3] == ["goal", "persistent_goal", "covers"]
    assert "承接未完成项时在 covers 复制原 id" in spec.description
    assert "承接时勿漏" in item_schema["properties"]["covers"]["description"]
    assert item_schema["properties"]["description"]["maxLength"] == 240
    assert item_schema["properties"]["output_files"]["type"] == "array"
    assert "工作区内交付路径" in item_schema["properties"]["output_files"]["description"]
    assert "可共享任务根目录" in item_schema["properties"]["output_files"]["description"]
    assert "自己负责的工作勿转交" in spec.description
    assert "勿重复下级工作" in spec.description
    assert "遵守用户指定的分工" in spec.description
    assert "同批立即并发，文字顺序无效" in spec.description
    assert "生命周期事件自动通知父级，无需轮询" in spec.description
    assert "相互依赖或可能写同一文件或模块时分批" in spec.description
    assert "写清共同目录、独占范围、交付物与验收" in spec.description
    assert "互不重叠的文件或模块范围" in item_schema["properties"]["goal"]["description"]
    assert "output_files 不授予权限、不锁定写集" in spec.description
    assert "items 每项必填 goal" in spec.description
    assert "没有查询或推进工具" not in spec.description
    assert "不能扩到兄弟目录" not in spec.description
    assert "沿用原工作区授权" in spec.description
    assert "work/child_outputs" not in item_schema["properties"]["output_files"]["description"]


def test_create_subagents_inherits_current_task_workspace(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration.create_policy import create_run_params
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo", my_agent_home=str(tmp_path / "home"), subagent_workspace="subs"
        ),
        tmp_path,
    )
    task_root = (
        tmp_path / "home" / "owners" / "local" / "main" / "tasks" / "2026-06-01" / "big-task"
    )
    agent._current_run_task_workspace = str(task_root)

    params = create_run_params(
        agent,
        {"role": "worker", "description": "调研项目 A"},
        "阅读项目 A 并写报告",
        ["read_file"],
    )
    task = agent.subagents.create_run(params=params)

    assert task.description == "调研项目 A"
    assert task.attributes["run_workspace"]["task_root"] == str(task_root)
    assert task.task_workspace_dir == str(task_root)
    assert task.agent_run_workspace_dir == str(task_root / "work" / "agents" / task.id)


# LLM: 开关改为实时门控，不改变子代理工具的执行授权上界或恢复已删的旧工具。
# 函数用途: 验证关闭子代理时快照和模型目录均不开放编排工具。
def test_subagent_tools_are_unavailable_when_subagents_disabled(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", enable_subagents=False), tmp_path)

    hidden = {
        "create_subagents",
        "dispatch_subagents",
        "inspect_agent_tree",
        "list_agents",
        "schedule_child_subagents",
        "cancel_subagents",
        "wait",
        "send_guidance",
    }
    snapshot = agent.tools.runtime_snapshot()
    assert hidden.isdisjoint(snapshot.available_tool_names)
    for name in ("create_subagents", "list_agents", "cancel_subagents", "send_guidance"):
        assert (name, "TOOL_UNAVAILABLE", "disabled by enable_subagents") in snapshot.unavailable_tools
    assert hidden.isdisjoint({spec.name for spec in agent.tools.specs(include_orchestration=True)})
    refusal = CreateSubagentsTool(agent).execute({"items": [{"goal": "独立核对"}]})
    assert not refusal.ok and refusal.error_code == "TOOL_UNAVAILABLE"
    assert refusal.effect_outcome == "not_started"
    assert "必须由子代理独立完成" in refusal.output


def test_model_surface_has_no_manual_subagent_dispatch_tools(tmp_path):
    """创建会自动开跑；模型只保留创建、消息和打断入口。"""
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path,
    )

    names = set(agent.tools.tools)
    assert {
        "create_subagents",
        "list_agents",
        "send_guidance",
        "cancel_subagents",
        "resolve_capability_requests",
    } <= names
    assert "inspect_agent_tree" not in names
    assert "dispatch_subagents" not in names
    assert "schedule_child_subagents" not in names


def test_list_agents_is_read_only_current_tree_projection(tmp_path):
    """只读状态工具复用 canonical tree，并返回已创建的 owner 内子代理。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import ListAgentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.services.base import CreateRunParams

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")),
        tmp_path,
    )
    child = agent.subagents.create_run(
        params=CreateRunParams(
            goal="核对子代理只读状态",
            thought="",
            plan=[],
            role="researcher",
        )
    )

    result = ListAgentsTool(agent).execute({})
    payload = json.loads(result.output)

    assert result.ok is True
    assert payload["effect"] == "read_only"
    assert payload["policy"]["does_not_dispatch"] is True
    assert child.id in {item["run_id"] for item in payload["nodes"]}


def test_descendant_create_uses_same_public_tool_and_hierarchy_service(bind_test_subagent_run):
    """孙代理继续调用 create_subagents，不需要知道内部 schedule 名称。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    agent = SimpleNamespace(
        config=SimpleNamespace(enable_subagents=True),
    )
    bind_test_subagent_run(agent, 'parent-child')
    with patch(
        "agent_py_agent.agent.agent_core.orchestration_tools.execute_child_creation",
        return_value=ToolHandlerOutcome("create_subagents", True, "ok"),
    ) as nested:
        result = CreateSubagentsTool(agent).execute(
            {
                "batch_summary": "继续拆分",
                "items": [{"goal": "写模块 A"}, {"goal": "写模块 B"}],
            }
        )

    assert result.tool == "create_subagents"
    assert result.ok is True
    nested.assert_called_once()
    call_params = nested.call_args.args[1]
    assert [item["goal"] for item in call_params["children"]] == ["写模块 A", "写模块 B"]
    assert nested.call_args.kwargs["tool_name"] == "create_subagents"


def test_descendant_batch_does_not_require_redundant_top_level_goal(bind_test_subagent_run):
    """递归批量派工与根一致：items 自带目标时无需再复制一份总 goal。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.tooling.models import ToolHandlerOutcome

    agent = SimpleNamespace(
        config=SimpleNamespace(enable_subagents=True),
    )
    bind_test_subagent_run(agent, 'parent-child')
    with patch(
        "agent_py_agent.agent.agent_core.orchestration_tools.execute_child_creation",
        return_value=ToolHandlerOutcome("create_subagents", True, "ok"),
    ) as nested:
        result = CreateSubagentsTool(agent).execute(
            {"items": [{"goal": "写模块 A"}, {"goal": "写模块 B"}]}
        )

    assert result.ok is True
    assert [item["goal"] for item in nested.call_args.args[1]["children"]] == [
        "写模块 A",
        "写模块 B",
    ]


def test_descendant_create_enforces_same_per_call_limit(bind_test_subagent_run, tmp_path):
    """递归创建不能用旧的不限量路径绕过每次最多 child 数。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            subagent_hierarchy_max_children_per_tool_call=2,
        ),
        tmp_path,
    )
    parent = agent.subagents.create_run(goal="父任务", thought="拆分", plan=["执行"])
    bind_test_subagent_run(agent, parent.id)

    result = CreateSubagentsTool(agent).execute(
        {
            "batch_summary": "并行处理三个目标",
            "items": [
                {"goal": "目标一"},
                {"goal": "目标二"},
                {"goal": "目标三"},
            ],
        }
    )

    assert result.ok is False
    assert "单次最多创建 2 个" in result.output
    assert agent.subagents.load(parent.id).child_ids == []


def test_descendant_batch_respects_shared_owner_capacity_atomically(bind_test_subagent_run, tmp_path):
    """孙代理派工与根代理共用 owner/会话槽位，超限时不能落盘部分批次。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            max_subagents=8,
            subagent_hierarchy_max_children_per_tool_call=0,
        ),
        tmp_path,
    )
    agent.owner_policy = replace(agent.owner_policy, max_subagents=2, max_active_agents=3)
    parent = agent.subagents.create_run(goal="父任务", thought="拆分", plan=["执行"])
    bind_test_subagent_run(agent, parent.id)

    result = CreateSubagentsTool(agent).execute(
        {
            "items": [
                {"goal": "目标一"},
                {"goal": "目标二"},
                {"goal": "目标三"},
                {"goal": "目标四"},
            ]
        }
    )
    payload = json.loads(result.output)

    assert result.ok is False
    assert result.error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    assert result.effect_outcome == "not_started"
    assert payload["requested"] == 4
    assert payload["available"] == 1
    assert payload["limits"]["owner_active"] == 1
    assert payload["limits"]["owner_cap"] == 2
    assert payload["limits"]["active_agent_cap"] == 3
    assert agent.subagents.load(parent.id).child_ids == []
    assert [task.id for task in agent.subagents.list_runs()] == [parent.id]


def test_descendant_create_normalizes_relative_outputs_to_explicit_cwd(tmp_path):
    """递归派工使用同 owner 的显式 cwd，不从 run 归档推导业务路径。"""
    from agent_py_agent.agent.agent_core.hierarchy_tools import _hierarchy_child_spec
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.subagents.context_bundle import build_context_bundle
    from agent_py_agent.agent.subagents.services.hierarchy.scheduler import (
        HierarchyScheduleRequest,
    )

    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            my_agent_owner_provider="tui",
            my_agent_owner_kind="user",
            my_agent_owner_id="nested-user",
            subagent_workspace="subs",
        ),
        tmp_path,
    )
    task_root = (
        tmp_path
        / "home"
        / "owners"
        / "providers"
        / "tui"
        / "users"
        / "nested-user"
        / "tasks"
        / "2026-08-31"
        / "nested-task"
    )
    owner_root = (
        tmp_path
        / "home"
        / "owners"
        / "providers"
        / "tui"
        / "users"
        / "nested-user"
    )
    agent.subagents.workspace_root = owner_root
    agent.subagents.workspace_roots = [owner_root]
    parent = agent.subagents.create_run(
        goal="协调孙代理写调研资料",
        thought="只负责派工与汇总",
        plan=["派工", "等待", "汇总"],
        role="coordinator",
        allowed_tools=["create_subagents", "read_file", "write_file"],
        extra_write_roots=[str(task_root)],
    )
    parent.task_workspace_dir = str(task_root)
    agent.subagents.save(parent)
    previous = set_current_subagent_context(
        agent,
        run_id=parent.id,
        task_attributes={
            "conversation_execution_cwd": str(task_root),
            "run_workspace": {
                "task_root": str(task_root),
                "work_dir": str(task_root / "work"),
                "output_dir": str(task_root / "output"),
            }
        },
    )
    try:
        spec = _hierarchy_child_spec(
            agent,
            {
                "goal": "写三份调研资料",
                "role": "researcher",
                "output_files": [
                    "restart-grandchild/GRANDCHILD_RESEARCH.md",
                    "restart-grandchild/SOURCES.md",
                    "restart-grandchild/PORTING_CHECKLIST.md",
                ],
            },
            tool_name="create_subagents",
        )
    finally:
        restore_current_subagent_context(agent, previous)

    expected = [
        str((task_root / "restart-grandchild" / name).resolve(strict=False))
        for name in ("GRANDCHILD_RESEARCH.md", "SOURCES.md", "PORTING_CHECKLIST.md")
    ]
    assert spec.attributes["output_refs"] == expected
    # R239(2026-09-11): 父代理已显式声明工作目录(conversation_execution_cwd=task_root)时，
    # 它就是本轮唯一产品写范围，后代不再继承 owner home——否则会出现"同时拿到上级 home
    # 与目标目录"的双写根，实测会把产物写回老家。授权来自显式声明，不靠隐式包含。
    assert spec.extra_write_roots == [str(task_root.resolve(strict=False))]
    assert all(Path(ref).is_relative_to(task_root) for ref in spec.attributes["output_refs"])
    assert not any("/output/restart-grandchild/" in ref for ref in expected)

    scheduled = agent.subagents.hierarchy.schedule_child_runs(
        params=HierarchyScheduleRequest(
            parent_run_id=parent.id,
            child_specs=[spec],
            apply=True,
        )
    )
    child = agent.subagents.load(scheduled.created_run_ids[0])
    bundle = build_context_bundle(child)

    assert child.task_workspace_dir == str(task_root)
    assert bundle.output_contract["required_file_refs"] == expected
    assert bundle.task_packet["file_contract"]["required_file_refs"] == expected


class TestTaskProgressTool:
    """测试通用任务进度账本。"""

    def test_updates_and_reads_current_agent_progress(self, tmp_path):
        """模型可以用一个工具记录长期任务小块进度，后续读取不会丢。"""
        from agent_py_agent.agent.agent_core.task_progress_tool import TaskProgressTool
        from agent_py_agent.agent.core import SimpleAgent
        from agent_py_agent.agent.settings import AgentConfig

        agent = SimpleAgent(
            AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path
        )
        agent._main_agent_run_id = "run-main"
        tool = TaskProgressTool(agent)

        update = tool.execute(
            {
                "action": "update",
                "summary": "已读完项目 A，准备读项目 B。",
                "next_action": "继续阅读项目 B 的核心模块。",
                "items": [
                    {
                        "id": "project-a",
                        "title": "阅读项目 A",
                        "status": "done",
                        "evidence": ["A/README.md"],
                    },
                    {"id": "project-b", "title": "阅读项目 B", "status": "in_progress"},
                ],
            }
        )
        read = tool.execute({"action": "read"})
        payload = json.loads(read.output)

        assert update.ok is True
        assert read.ok is True
        assert payload["run_id"] == "run-main"
        assert payload["summary"] == "已读完项目 A，准备读项目 B。"
        assert payload["next_action"] == "继续阅读项目 B 的核心模块。"
        assert payload["counts"]["done"] == 1
        assert payload["counts"]["in_progress"] == 1
        assert payload["items"][0]["evidence"] == ["A/README.md"]


def test_task_identity_keeps_main_resume_and_child_ledgers_separate():
    from agent_py_agent.agent.agent_core.runtime.task_identity import (
        durable_task_id,
        progress_ledger_id,
    )

    agent = SimpleNamespace(
        _main_agent_run_id="main-fallback", _current_request_id="request-fallback"
    )
    resumed = SimpleNamespace(
        run_id="request-after-resume",
        task_id="request-after-resume",
        context_scope="conversation",
        source="gateway",
        task_attributes={"conversation_task_id": "task-original"},
    )
    child = SimpleNamespace(
        run_id="child-run",
        task_id="child-task",
        context_scope="task_local",
        source="subagent_run",
        task_attributes={"conversation_task_id": "task-original"},
    )

    assert durable_task_id(resumed) == "task-original"
    assert progress_ledger_id(agent, resumed) == "task-original"
    assert durable_task_id(child) == "child-task"
    assert progress_ledger_id(agent, child, scoped_id="child-scoped") == "child-scoped"


def test_orchestration_controls_keep_durable_parent_across_gateway_followups():
    from agent_py_agent.agent.agent_core.orchestration.create_policy import (
        current_orchestration_requester_run_id,
    )

    agent = SimpleNamespace(
        _current_run_params=SimpleNamespace(
            run_id="gateway-request-new",
            task_id="gateway-request-new",
            task_attributes={"conversation_task_id": "gateway-request-original"},
        )
    )

    assert current_orchestration_requester_run_id(agent) == "gateway-request-original"


class TestTaskProgressRegistryTool:
    """测试 task_progress 经过真实工具注册表时的行为。"""

    def test_registry_gate_allows_task_progress_updates(self, tmp_path):
        """task_progress 的工具声明必须完整，否则真实工具入口会在执行前拦掉。"""
        from agent_py_agent.agent.core import SimpleAgent
        from agent_py_agent.agent.settings import AgentConfig

        agent = SimpleAgent(
            AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path
        )
        agent._main_agent_run_id = "run-main"
        attempt_id = _register_authority_chain(agent, "run-main")

        result = execute_registry_test_call(
            agent.tools,
            "task_progress",
            {
                "action": "update",
                "summary": "已完成第一块。",
                "items": [{"id": "block-1", "title": "第一块", "status": "done"}],
            },
            run_id="run-main",
            call_id="task-progress-valid",
            attempt_id=attempt_id,
        )

        assert result.ok is True
        owner_home = Path(agent.home_paths.owner_home_dir)
        assert (
            owner_home / "memory_archive" / "task_progress" / "run-main" / "progress.json"
        ).exists()

    def test_registry_rejects_tool_name_wrapped_payload(self, tmp_path):
        """同名 wrapper 不是当前工具协议，不能被静默忽略或拆包执行。"""
        from agent_py_agent.agent.core import SimpleAgent
        from agent_py_agent.agent.settings import AgentConfig

        agent = SimpleAgent(
            AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path
        )
        agent._main_agent_run_id = "run-main"

        result = execute_registry_test_call(
            agent.tools,
            "task_progress",
            {
                "task_progress": {
                    "action": "update",
                    "summary": "已读目录。",
                    "items": [{"id": "list", "status": "done"}],
                },
            },
            run_id="run-main",
            call_id="task-progress-wrapper-invalid",
        )

        assert result.ok is False
        assert result.error_code == "TOOL_INVALID_ARGUMENTS"
        assert result.failure_stage == "validation"
        assert result.handler_executed is False
        assert result.effect_outcome == "not_started"
        assert result.metadata["action_decision"]["evidence"]["issues"] == [
            {
                "path": "$.task_progress",
                "keyword": "additionalProperties",
                "expected": False,
                "actual_type": "object",
                "details": {"allowed_fields": ["action", "run_id", "summary", "next_action", "items", "coverage"]},
            }
        ]

    def test_registry_scope_drives_task_progress_run_id(self, tmp_path):
        """真实工具循环注入的 run_scope 应决定进度账本归属，不能落到 main。"""
        from agent_py_agent.agent.core import SimpleAgent
        from agent_py_agent.agent.settings import AgentConfig

        agent = SimpleAgent(
            AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path
        )
        result = execute_registry_test_call(
            agent.tools,
            "task_progress",
            {
                "action": "update",
                "summary": "读完第一批项目。",
                "items": [{"id": "batch-1", "title": "第一批", "status": "done"}],
            },
            run_id="run-scoped",
            call_id="call-1",
            attempt_id=_register_authority_chain(agent, "run-scoped", task_id="task-scoped"),
            write_boundary={"task_id": "task-scoped"},
        )

        assert result.ok is True
        owner_home = Path(agent.home_paths.owner_home_dir)
        assert (
            owner_home / "memory_archive" / "task_progress" / "run-scoped" / "progress.json"
        ).exists()
        assert not (
            owner_home / "memory_archive" / "task_progress" / "main" / "progress.json"
        ).exists()

    def test_task_progress_soft_feedback_names_missing_evidence_items(self, tmp_path):
        """模型一写完成/结果但没证据时，工具应立即给可操作软提醒，不等最终验收。"""
        from agent_py_agent.agent.core import SimpleAgent
        from agent_py_agent.agent.settings import AgentConfig

        agent = SimpleAgent(
            AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), tmp_path
        )
        agent._main_agent_run_id = "run-main"

        result = execute_registry_test_call(
            agent.tools,
            "task_progress",
            {
                "action": "update",
                "items": [
                    {"id": "project-a", "title": "项目 A", "status": "done", "notes": "完成"}
                ],
            },
            run_id="run-main",
            call_id="task-progress-soft-feedback",
            attempt_id=_register_authority_chain(agent, "run-main"),
        )
        payload = json.loads(result.output)

        assert result.ok is True
        assert payload["soft_feedback"]["blocking"] is False
        assert payload["soft_feedback"]["missing_evidence_item_ids"] == ["project-a"]
        assert "补证据" in payload["soft_feedback"]["message"]
