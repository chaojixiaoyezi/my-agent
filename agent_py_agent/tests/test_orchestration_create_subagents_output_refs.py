"""Focused tests for create_subagents output-root binding."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.tests.support.ci_host_context_fixtures import local_mock_agent


# 这些用例拿 MagicMock 当 agent；建子代理时会按 agent.home_paths.owner_home_dir 写任务进度，MagicMock 当路径用时是
# 相对路径 "MagicMock/..."。每条测试先切到自己的临时目录，免得写进仓库根（conftest 的仓库树防线会让这种测试报错）。
@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _mock_workspace_agent(tmp_path: Path):
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    mock_agent = local_mock_agent()
    mock_agent.config.enable_subagents = True
    mock_agent.config.max_subagents = 10
    mock_agent.subagents = SubAgentManager(tmp_path / ".my-agent" / "subagents", workspace_root=tmp_path)
    return mock_agent


def test_items_mode_payload_rebinds_stale_self_output_run_id(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    stale_id = "subagent-0000000000-stale"
    mock_agent = _mock_workspace_agent(tmp_path)

    result = CreateSubagentsTool(mock_agent).execute({
        "batch_summary": "收集项目数据",
        "items": [{
            "goal": "收集项目数据。",
            "output_files": [f"data/subagents/{stale_id}/data_collection.md"],
            "agent_name": "小傻妞-数据收集",
            "role": "worker",
        }],
    })
    payload = json.loads(result.output)
    run_id = payload["created_run_ids"][0]
    loaded = mock_agent.subagents.load(run_id)

    assert result.ok is True
    assert payload["parent_execution_scope"] == {
        "schema": "coordinator_execution_scope.v2",
        "mode": "collaborative_delegation",
        "allowed_work": [
            "coordinate_children",
            "read_declared_results",
            "integrate_existing_artifacts",
            "run_allowed_tests",
            "report_results",
            "user_authorized_nonoverlapping_work",
        ],
        "delegated_work": "avoid_duplicate_active_work_respect_user_scope",
        "gap_action": "authorized_local_work_or_scoped_child",
        "authority": "model_execution_guidance_only",
    }
    assert stale_id not in payload["tasks"][0]["attributes"]["output_files"][0]
    assert payload["tasks"][0]["attributes"]["output_files"][0].endswith("data_collection.md")
    assert loaded.attributes["output_ref_rebindings"][0]["to"].endswith("/data_collection.md")


def test_structured_output_worker_defaults_to_workspace_root():
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    mock_agent = local_mock_agent()
    mock_agent.config.enable_subagents = True
    mock_agent.config.max_subagents = 10
    mock_agent.subagents.workspace_root = Path("/tmp/project")
    mock_agent.subagents.workspace_roots = [Path("/tmp/project")]
    mock_agent.subagents.workspace = Path("/tmp/project/.my-agent/subagents")
    mock_task = MagicMock()
    mock_task.id = "writer_001"
    mock_task.goal = ""
    mock_task.status = "PLANNING"
    mock_task.verification_status = "UNVERIFIED"
    mock_task.task_dir = "/tmp/writer_001"
    mock_agent.subagents.create_run.return_value = mock_task

    result = CreateSubagentsTool(mock_agent).execute({"items": [{
        "goal": "生成一个完整文件。",
        "role": "writer",
        "output_files": ["index.html"],
    }]})
    params = mock_agent.subagents.create_run.call_args.kwargs["params"]

    assert result.ok is True
    assert params.extra_write_roots == [str(Path("/tmp/project").resolve(strict=False))]


def test_ordinary_child_inherits_workspace_without_output_files():
    """普通 child 不需重复声明 output_files 才能写父工作区。"""
    from agent_py_agent.agent.agent_core.orchestration.create_constraints import (
        resolved_extra_write_roots,
    )

    agent = MagicMock()
    agent._current_run_params = None
    agent.subagents.workspace_root = Path("/tmp/project")
    agent.subagents.workspace_roots = [Path("/tmp/project")]

    roots = resolved_extra_write_roots(agent, {"goal": "实现页面"}, "实现页面")

    assert roots == [str(Path("/tmp/project").resolve(strict=False))]


def test_descendant_inherits_only_direct_parent_product_roots():
    """孙代理从直接父级继承窄写区，不回退到 owner 大根。"""
    from agent_py_agent.agent.agent_core.orchestration.create_constraints import (
        resolved_extra_write_roots,
    )

    parent_dir = Path("/tmp/task-parent")
    parent = SimpleNamespace(
        id="subagent-parent",
        task_dir=str(parent_dir),
        agent_run_workspace_dir=str(parent_dir / "run"),
        task_workspace_dir=str(parent_dir.parent),
        allowed_write_roots=[str(parent_dir), "/tmp/project/narrow"],
    )
    agent = MagicMock()
    agent._current_run_params = SimpleNamespace(run_id=parent.id)
    agent.subagents.load.side_effect = lambda run_id: parent if run_id == parent.id else None
    agent.subagents.workspace_root = Path("/tmp/project")
    agent.subagents.workspace_roots = [Path("/tmp/project")]

    roots = resolved_extra_write_roots(agent, {"goal": "继续实现"}, "继续实现")

    assert roots == [str(Path("/tmp/project/narrow").resolve(strict=False))]


def test_descendant_workspace_inheritance_prefers_runner_identity():
    """并发 runner 的线程身份优先，不能被外层 Gateway 请求身份带偏。"""
    from agent_py_agent.agent.agent_core.orchestration.create_constraints import (
        resolved_extra_write_roots,
    )
    from agent_py_agent.agent.runtime_context import (
        restore_current_subagent_context,
        set_current_subagent_context,
    )

    parent_dir = Path("/tmp/task-parent")
    parent = SimpleNamespace(
        id="subagent-parent",
        task_dir=str(parent_dir),
        agent_run_workspace_dir=str(parent_dir / "run"),
        task_workspace_dir=str(parent_dir.parent),
        allowed_write_roots=["/tmp/project/narrow"],
    )
    agent = MagicMock()
    agent._current_run_params = SimpleNamespace(run_id="gateway-root-request")
    agent.subagents.load.side_effect = (
        lambda run_id: parent if run_id == parent.id else (_ for _ in ()).throw(FileNotFoundError(run_id))
    )
    agent.subagents.workspace_root = Path("/tmp/project")
    agent.subagents.workspace_roots = [Path("/tmp/project")]
    previous = set_current_subagent_context(agent, run_id=parent.id)
    try:
        roots = resolved_extra_write_roots(agent, {"goal": "继续实现"}, "继续实现")
    finally:
        restore_current_subagent_context(agent, previous)

    assert roots == [str(Path("/tmp/project/narrow").resolve(strict=False))]


def test_exact_scope_child_does_not_inherit_parent_workspace():
    """Audit/exact worker 仍保持精确空写根。"""
    from agent_py_agent.agent.agent_core.orchestration.create_constraints import (
        resolved_extra_write_roots,
    )

    agent = MagicMock()
    agent._current_run_params = None
    agent.subagents.workspace_root = Path("/tmp/project")
    agent.subagents.workspace_roots = [Path("/tmp/project")]

    roots = resolved_extra_write_roots(
        agent,
        {"goal": "只读来源", "_exact_allowed_tools": True, "extra_write_roots": []},
        "只读来源",
    )

    assert roots == []


def test_repair_file_task_with_output_ref_defaults_to_workspace_root():
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    mock_agent = local_mock_agent()
    mock_agent.config.enable_subagents = True
    mock_agent.config.max_subagents = 10
    mock_agent.subagents.workspace_root = Path("/tmp/project")
    mock_agent.subagents.workspace_roots = [Path("/tmp/project")]
    mock_agent.subagents.workspace = Path("/tmp/project/.my-agent/subagents")
    mock_task = MagicMock()
    mock_task.id = "repair_001"
    mock_task.goal = ""
    mock_task.status = "PLANNING"
    mock_task.verification_status = "UNVERIFIED"
    mock_task.task_dir = "/tmp/repair_001"
    mock_agent.subagents.create_run.return_value = mock_task

    result = CreateSubagentsTool(mock_agent).execute({"items": [{
        "goal": "修复页面内链接问题。",
        "role": "repair",
        "output_files": ["index1.html"],
    }]})
    params = mock_agent.subagents.create_run.call_args.kwargs["params"]

    assert result.ok is True
    assert params.extra_write_roots == [str(Path("/tmp/project").resolve(strict=False))]


def test_repair_task_keeps_host_workspace_without_target_derived_authority(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    target = tmp_path / "lab_outputs" / "site-demo" / "index.html"
    report = tmp_path / ".my-agent" / "subagents" / "child-a" / "reports" / "test_execution.json"

    result = CreateSubagentsTool(agent).execute({"items": [{
        "goal": "修复示例站 index.html 的结构验证问题，并满足 required_dom_ids。",
        "agent_name": "小傻妞-验收修复",
        "role": "worker",
        "required_read_paths": [str(report), str(target)],
        "context_packs": [
            {
                "kind": "repair_contract",
                "summary": "根据验收报告修复目标文件",
                "contract": {
                    "schema": "subagent_repair_contract.v1",
                    "failed_run_ids": ["child-a"],
                    "required_read_paths": [str(report), str(target)],
                    "target_artifact_refs": [str(target)],
                },
            }
        ],
        "repair_contract": {
            "schema": "subagent_repair_contract.v1",
            "failed_run_ids": ["child-a"],
            "required_read_paths": [str(report), str(target)],
            "target_artifact_refs": [str(target)],
        },
    }]})
    payload = json.loads(result.output)
    task = agent.subagents.load(payload["created_run_ids"][0])

    assert result.ok is True
    assert task.allowed_write_roots == [
        str(task.task_dir),
        str(tmp_path.resolve(strict=False)),
    ]


def test_goal_absolute_target_file_normalizes_write_root_to_parent(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    target = tmp_path / "lab_outputs" / "site-demo" / "index.html"

    result = CreateSubagentsTool(agent).execute({"items": [{
        "goal": "修复示例站验收失败问题。",
        "agent_name": "小傻妞-修复示例站",
        "role": "worker",
        "extra_write_roots": [str(target)],
    }]})
    payload = json.loads(result.output)
    task = agent.subagents.load(payload["created_run_ids"][0])

    assert result.ok is True
    assert task.allowed_write_roots == [
        str(task.task_dir),
        str(target.parent.resolve(strict=False)),
        str(tmp_path.resolve(strict=False)),
    ]


def test_repair_contract_fields_are_persisted_to_child_context(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    test_ref = str(tmp_path / "reports" / "test_execution.json")
    agent = _mock_workspace_agent(tmp_path)

    result = CreateSubagentsTool(agent).execute({"items": [{
        "goal": "修复失败报告中的 xlsx 生成问题。",
        "agent_name": "小傻妞-验收修复",
        "role": "worker",
        "required_read_paths": [test_ref],
        "context_packs": [{"kind": "repair_contract", "summary": "同一个 run 内修复、执行、验证"}],
    }]})
    payload = json.loads(result.output)
    task = agent.subagents.load(payload["created_run_ids"][0])

    assert result.ok is True
    assert task.context_manifest.required_read_paths == [test_ref]
    assert task.context_packs[0]["kind"] == "repair_contract"


def test_repair_contract_idempotency_does_not_merge_different_scope(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute(_repair_create_params("child-a", "a.xlsx")).output)
    second = json.loads(tool.execute(_repair_create_params("child-b", "b.xlsx")).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert first["created_run_ids"] != second["created_run_ids"]


def test_repair_contract_idempotency_reuses_same_scope_with_reworded_goal(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute(_repair_create_params("child-a", "a.xlsx", goal="修复 xlsx 生成脚本")).output)
    second = json.loads(tool.execute(_repair_create_params("child-a", "a.xlsx", goal="继续修复并执行 xlsx 生成")).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"] == []
    assert second["reused_run_ids"] == first["created_run_ids"]
    assert second["pending_start_run_ids"] == [], second["auto_start"]
    assert second["auto_start"]["run_ids"] == first["created_run_ids"]


def test_generic_worker_without_idempotency_contract_does_not_reuse_by_goal_text(tmp_path):
    """LLM: Repeating identical goal prose is not a machine fact for create_subagents reuse."""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)

    first = json.loads(tool.execute({"items": [{"goal": "写一个家具品牌首页", "role": "worker"}]}).output)
    second = json.loads(tool.execute({"items": [{"goal": "写一个家具品牌首页", "role": "worker"}]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert first["created_run_ids"] != second["created_run_ids"]


def test_generic_worker_reuses_structured_idempotency_contract_despite_reworded_goal(tmp_path):
    """LLM: Reuse requires an explicit idempotency contract, not the natural-language goal."""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    contract = {
        "schema": "subagent_idempotency_contract.v1",
        "kind": "implementation_slice",
        "idempotency_key": "home-page-worker",
        "scope_refs": ["deliverables/home/index.html"],
    }

    first = json.loads(tool.execute({"items": [{
        "goal": "写一个家具品牌首页",
        "role": "worker",
        "context_packs": [{"kind": "idempotency_contract", "contract": contract}],
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": "继续完成高端家具首页",
        "role": "worker",
        "context_packs": [{"kind": "idempotency_contract", "contract": contract}],
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"] == []
    assert second["reused_run_ids"] == first["created_run_ids"]


def test_structured_idempotency_does_not_reuse_completed_alias(tmp_path):
    """COMPLETED is a historical raw value, not a current reusable terminal state."""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    contract = {
        "schema": "subagent_idempotency_contract.v1",
        "kind": "implementation_slice",
        "idempotency_key": "home-page-worker",
        "scope_refs": ["deliverables/home/index.html"],
    }

    first = json.loads(tool.execute({"items": [{
        "goal": "写一个家具品牌首页",
        "role": "worker",
        "context_packs": [{"kind": "idempotency_contract", "contract": contract}],
    }]}).output)
    child = agent.subagents.load(first["created_run_ids"][0])
    child.status = "COMPLETED"
    agent.subagents.save(child)
    second = json.loads(tool.execute({"items": [{
        "goal": "继续完成高端家具首页",
        "role": "worker",
        "context_packs": [{"kind": "idempotency_contract", "contract": contract}],
    }]}).output)

    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert second["created_run_ids"] != first["created_run_ids"]


def test_generic_worker_shared_io_remains_metadata_not_identity(tmp_path):
    """同一 input/output 不能代替派工身份；新请求保留自己的引用和任务。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)

    first = json.loads(tool.execute({"items": [{
        "goal": "整理第一批项目。",
        "role": "worker",
        "input_refs": [str(tmp_path / "inputs" / "batch4")],
        "output_files": [str(tmp_path / "outputs" / "batch4.md")],
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": "继续处理那一批资料并写报告。",
        "role": "worker",
        "input_refs": [str(tmp_path / "inputs" / "batch4")],
        "output_files": [str(tmp_path / "outputs" / "batch4.md")],
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"] != first["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert second["child_result_index"][0]["expected_outputs"] == [str(tmp_path / "outputs" / "batch4.md")]
    assert "work_scope_key" not in second["tasks"][0]["attributes"]


def test_items_without_output_files_keep_business_output_contract_empty(tmp_path):
    """模型没填 output_files 时，不得凭空生成业务交付文件。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    agent._current_run_task_workspace = str(tmp_path / "tasks" / "2026-06-06" / "all-agent-架构分析")
    tool = CreateSubagentsTool(agent)

    payload = json.loads(tool.execute({
        "batch_summary": "并行分析两个项目",
        "items": [
            {
                "goal": "分析 ECC-main 并写报告。",
                "role": "worker",
                "agent_name": "ECC analyzer",
            },
            {
                "goal": "分析 sample-f-main 并写报告。",
                "role": "worker",
                "agent_name": "sample-f analyzer",
            },
        ],
    }).output)

    assert "output_files" not in payload["tasks"][0]["attributes"]
    assert "output_files" not in payload["tasks"][1]["attributes"]
    assert "system_default_output_ref" not in payload["tasks"][0]["attributes"]
    assert "system_default_output_ref" not in payload["tasks"][1]["attributes"]
    assert payload["child_result_index"][0]["expected_outputs"] == []
    assert payload["child_result_index"][0]["read_order"] == []
    assert payload["child_output_read_order"][0]["expected_outputs"] == []
    assert payload["child_output_read_order"][0]["read_order"] == payload["child_result_index"][0]["read_order"]
    assert payload["next_action"]["action"] == "continue_independent_work"
    assert payload["next_action"]["immediate_control_tools"] == [
        "send_guidance",
        "cancel_subagents",
    ]
    assert "自己的独立工作" in payload["next_action"]["reason"]
    assert "随后结束本回合" not in payload["next_action"]["reason"]
    assert "status_tool_call" not in payload
    assert "wait_tool_call" not in payload
    assert "subagent_workspace" not in payload
    assert "agent_work_dir" not in payload["tasks"][0]


def test_background_turn_without_declared_outputs_keeps_output_contract_empty(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    task_root = tmp_path / "tasks" / "2026-07-19" / "background-continuation"
    agent._current_run_task_workspace = ""
    # 沿local_mock_agent的无通道typed本地域，仅保留原后台工作区载体，不伪造会话或claim来源。
    agent._current_run_params = RunParams(
        task_attributes={
            "run_workspace": {
                "task_root": str(task_root),
                "work_dir": str(task_root / "work"),
                "output_dir": str(task_root / "output"),
            }
        }
    )

    payload = json.loads(
        CreateSubagentsTool(agent).execute(
            {
                "batch_summary": "后台续接时并行分析两部分",
                "items": [
                    {"goal": "分析第一部分", "agent_name": "first"},
                    {"goal": "分析第二部分", "agent_name": "second"},
                ],
            }
        ).output
    )

    assert all("output_files" not in item["attributes"] for item in payload["tasks"])
    assert all("system_default_output_ref" not in item["attributes"] for item in payload["tasks"])
    assert all(row["expected_outputs"] == [] for row in payload["child_result_index"])


def test_system_default_output_templates_rebind_to_unique_run_directories(tmp_path):
    from agent_py_agent.agent.subagents.services.base import rebind_task_output_refs_to_run

    template = str(tmp_path / "task" / "work" / "child_outputs" / "01-worker.md")
    first = SimpleNamespace(
        id="subagent-first",
        attributes={
            "output_files": [template],
            "system_default_output_ref": True,
        },
    )
    second = SimpleNamespace(
        id="subagent-second",
        attributes={
            "output_files": [template],
            "system_default_output_ref": True,
        },
    )

    rebind_task_output_refs_to_run(first)
    rebind_task_output_refs_to_run(second)

    first_ref = first.attributes["output_files"][0]
    second_ref = second.attributes["output_files"][0]
    assert first_ref != second_ref
    assert first_ref.endswith("/child_outputs/subagent-first/01-worker.md")
    assert second_ref.endswith("/child_outputs/subagent-second/01-worker.md")


def test_legacy_system_default_output_stays_out_of_child_result_index(tmp_path):
    """旧任务的内部默认报告槽不能再显示成父级应验收的产物。"""
    from agent_py_agent.agent.agent_core.orchestration.child_result_index import (
        child_result_index,
    )

    internal_report = tmp_path / "task" / "work" / "child_outputs" / "legacy.md"
    task = SimpleNamespace(
        id="subagent-legacy",
        parent_id="root",
        root_id="root",
        agent_name="worker",
        role="worker",
        status="DONE",
        attributes={
            "output_files": [str(internal_report)],
            "system_default_output_ref": True,
        },
        artifact_registry=[],
        output_json="",
        task_workspace_dir=str(tmp_path / "task"),
    )

    row = child_result_index(object(), [task])[0]

    assert row["expected_outputs"] == []
    assert row["primary_artifact_refs"] == []
    assert row["read_order"] == []


def test_output_prefixed_file_resolves_against_real_host_workspace(tmp_path):
    """output/foo.md 是普通 cwd 相对路径，不受运行记录的任务目录影响。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    task_root = tmp_path / "tasks" / "2026-06-09" / "path-normalization"
    agent._current_run_task_workspace = str(task_root)
    tool = CreateSubagentsTool(agent)

    payload = json.loads(tool.execute({"items": [{
        "goal": "写一份摘要。",
        "role": "worker",
        "output_files": ["output/report.md"],
    }]}).output)

    output_ref = payload["tasks"][0]["attributes"]["output_files"][0]
    assert output_ref == str((tmp_path / "output" / "report.md").resolve(strict=False))
    assert "/output/output/" not in output_ref


def test_explicit_owner_home_output_is_preserved_without_rebasing(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    owner_home = tmp_path / "owners" / "user-a"
    task_root = owner_home / "tasks" / "2026-07-15" / "science-plan"
    agent = _mock_workspace_agent(tmp_path)
    agent.home_paths = SimpleNamespace(owner_home_dir=owner_home, owner_id="users/user-a")
    agent._current_run_task_workspace = str(task_root)
    invented = owner_home / "02_mentors_volunteers.md"

    payload = json.loads(
        CreateSubagentsTool(agent).execute(
            {"items": [{
                "goal": f"完成导师计划并保存到 {invented}",
                "role": "worker",
                "output_files": [str(invented)],
            }]}
        ).output
    )

    child = agent.subagents.load(payload["created_run_ids"][0])
    expected = str(invented.resolve(strict=False))
    assert child.attributes["output_files"] == [expected]
    # 家目录内显式落点有效；整理规则只提示模型，不篡改它的目标和正文。
    assert str(invented) in child.goal
    assert str(task_root / "output" / invented.name) not in child.attributes["output_files"]


def test_same_output_without_structured_inputs_stays_two_distinct_runs(tmp_path):
    """不同任务不因同一输出被误合并，output_files 也不代表独占文件写权。"""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)

    first = json.loads(tool.execute({"items": [{
        "goal": "分析项目 A 并追加到总报告。",
        "role": "worker",
        "output_files": [str(tmp_path / "outputs" / "summary.md")],
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": "分析项目 B 并追加到总报告。",
        "role": "worker",
        "output_files": [str(tmp_path / "outputs" / "summary.md")],
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["created_run_ids"] != first["created_run_ids"]


def test_repair_goal_without_contract_does_not_guess_same_target(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    artifact = tmp_path / "index2.html"
    first = json.loads(tool.execute({"items": [{
        "goal": f"修复 {artifact} 的 HTML 闭合标签，并验证页面完整。",
        "agent_name": "小傻妞-修复",
        "role": "worker",
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": f"收尾修复文件：{artifact}，确保 </body></html> 是最后内容。",
        "agent_name": "小傻妞-收尾修复",
        "role": "worker",
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []


def test_repair_goal_without_contract_keeps_different_targets_separate(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _mock_workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": f"修复 {tmp_path / 'index1.html'} 的锚点链接。",
        "agent_name": "小傻妞-修复",
        "role": "worker",
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": f"修复 {tmp_path / 'index2.html'} 的 HTML 闭合标签。",
        "agent_name": "小傻妞-修复",
        "role": "worker",
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert first["created_run_ids"] != second["created_run_ids"]


def test_nested_create_repair_contract_fields_are_persisted_to_child_context(bind_test_subagent_run, tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    root = agent.subagents.create_run(goal="root", thought="root", plan=["root"])
    parent = agent.subagents.create_run(goal="parent", thought="parent", plan=["parent"], parent_id=root.id, root_id=root.id)
    bind_test_subagent_run(agent, parent.id)
    result = CreateSubagentsTool(agent).execute(_repair_create_params("child-a", "a.xlsx"))
    payload = json.loads(result.output)
    task = agent.subagents.load(payload["created_run_ids"][0])

    assert result.ok is True
    assert task.context_manifest.required_read_paths == ["reports/child-a/test_execution.json"]
    assert task.context_packs[0]["kind"] == "repair_contract"


def test_nested_create_repair_contract_reuses_same_scope_with_reworded_goal(bind_test_subagent_run, tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    root = agent.subagents.create_run(goal="root", thought="root", plan=["root"])
    parent = agent.subagents.create_run(goal="parent", thought="parent", plan=["parent"], parent_id=root.id, root_id=root.id)
    bind_test_subagent_run(agent, parent.id)
    tool = CreateSubagentsTool(agent)

    first = json.loads(tool.execute(_repair_create_params("child-a", "a.xlsx")).output)
    second = json.loads(tool.execute(
        _repair_create_params("child-a", "a.xlsx", goal="继续修复并执行 xlsx 生成")
    ).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"] == []
    assert second["reused_run_ids"] == first["created_run_ids"]
    assert second["pending_start_run_ids"] == [], second["auto_start"]


def test_nested_create_without_idempotency_contract_does_not_reuse_by_goal_text(bind_test_subagent_run, tmp_path):
    """LLM: Recursive create_subagents cannot use matching goal prose as a reuse key."""
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(AgentConfig(model_backend="echo", subagent_workspace="subs"), tmp_path)
    root = agent.subagents.create_run(goal="root", thought="root", plan=["root"])
    parent = agent.subagents.create_run(goal="parent", thought="parent", plan=["parent"], parent_id=root.id, root_id=root.id)
    bind_test_subagent_run(agent, parent.id)
    tool = CreateSubagentsTool(agent)

    first = json.loads(tool.execute({"items": [{
        "goal": "写一个家具品牌首页",
        "role": "worker",
        "agent_name": "小小傻妞-worker",
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": "写一个家具品牌首页",
        "role": "worker",
        "agent_name": "小小傻妞-worker",
    }]}).output)

    assert first["created_run_ids"]
    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []


def _repair_create_params(run_id: str, artifact: str, *, goal: str = "修复最终收口失败") -> dict[str, object]:
    contract = {
        "schema": "subagent_repair_contract.v1",
        "kind": "final_closeout",
        "failed_run_ids": [run_id],
        "required_read_paths": [f"reports/{run_id}/test_execution.json"],
        "target_artifact_refs": [artifact],
        "same_run_required_actions": [
            "read_failure_refs",
            "repair_named_scope",
            "execute_generated_scripts_or_commands_if_needed",
            "verify_target_artifacts",
            "report_artifact_and_test_refs",
        ],
    }
    return {"items": [{
        "goal": goal,
        "agent_name": "小傻妞-验收修复",
        "role": "worker",
        "required_read_paths": list(contract["required_read_paths"]),
        "context_packs": [{"kind": "repair_contract", "summary": "同一个 run 内修复、执行、验证", "contract": contract}],
        "repair_contract": contract,
    }]}
