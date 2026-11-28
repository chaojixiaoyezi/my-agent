"""LLM: create_subagents must be idempotent only for explicit machine contracts.

函数/模块用途: 覆盖真实 E2E 中 root 重复创建同一批小傻妞的问题；只有 idempotency_contract 才能复用已有 run。
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.agent_core.orchestration.background.dispatch_pool import (
    managed_background_dispatch_pool,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.tests.support.ci_host_context_fixtures import local_mock_agent


# 这些用例拿 MagicMock 当 agent；建子代理时会按 agent.home_paths.owner_home_dir 写任务进度，MagicMock 当路径用时是
# 相对路径 "MagicMock/..."。每条测试先切到自己的临时目录，免得写进仓库根（conftest 的仓库树防线会让这种测试报错）。
@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@contextmanager
def _running_dispatch(agent):
    """真实工人已发表 running；仅在原模拟执行体内等待，退出时验证工人归还。"""
    entered, release = Event(), Event()
    agent.config.model_backend = "echo"

    def run_until_released(*args, **kwargs):
        entered.set()
        assert release.wait(30)

    agent.dispatch_subagents.side_effect = run_until_released
    try:
        yield entered
    finally:
        release.set()
        assert managed_background_dispatch_pool().wait_idle(timeout=10)
        agent.dispatch_subagents.side_effect = None


@pytest.fixture
def active_dispatch(tmp_path):
    agent = _workspace_agent(tmp_path)
    with _running_dispatch(agent) as running:
        yield agent, running


def _patch_auto_start_receipt(monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration.background import dispatch

    def _accept_without_worker(agent, run_ids, *, expected_attempt_ids=None, root_id=""):
        accepted = list(run_ids)
        return {"status": "started", "run_ids": accepted, "started_run_ids": accepted}

    monkeypatch.setattr(dispatch, "_start_background_dispatch", _accept_without_worker)


def _workspace_agent(tmp_path: Path):
    from agent_py_agent.agent.subagents.manager import SubAgentManager

    agent = local_mock_agent()
    agent.config.enable_subagents = True
    agent.config.max_subagents = 10
    agent.subagents = SubAgentManager(tmp_path / ".my-agent" / "subagents", workspace_root=tmp_path)
    return agent


def test_items_mode_reuses_existing_contract_children_and_returns_dispatch_contract(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    _patch_auto_start_receipt(monkeypatch)
    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_star_data.md")}).output
    )
    first_run_ids = set(first["created_run_ids"])
    assert len(first_run_ids) == 3
    assert {task.id: task.status for task in agent.subagents.list_runs()} == dict.fromkeys(
        first_run_ids, "PLANNING"
    )
    second = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_data.md")}).output
    )

    assert second["created_run_ids"] == []
    assert set(second["reused_run_ids"]) == first_run_ids
    assert second["pending_start_run_ids"] == [], second["auto_start"]
    assert set(second["auto_start"]["run_ids"]) == first_run_ids
    assert second["next_action"]["action"] == "continue_independent_work"
    assert len(agent.subagents.list_runs()) == 3


def test_reused_done_children_are_excluded_from_dispatch_contract(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    _patch_auto_start_receipt(monkeypatch)
    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_star_data.md")}).output
    )
    done_id, running_id, planning_id = first["created_run_ids"]
    done = agent.subagents.load(done_id)
    done.status = "DONE"
    done.verification_status = "VERIFIED"
    agent.subagents.save(done)
    running = agent.subagents.load(running_id)
    running.status = "RUNNING"
    agent.subagents.save(running)
    assert {
        run_id: agent.subagents.load(run_id).status for run_id in first["created_run_ids"]
    } == {done_id: "DONE", running_id: "RUNNING", planning_id: "PLANNING"}
    second = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_data.md")}).output
    )

    first_run_ids = set(first["created_run_ids"])
    assert set(second["reused_run_ids"]) == first_run_ids
    assert second["pending_start_run_ids"] == [], second["auto_start"]
    auto_start_run_ids = set(second["auto_start"]["run_ids"])
    assert auto_start_run_ids == {planning_id}
    assert done.id not in auto_start_run_ids
    assert running_id not in auto_start_run_ids
    assert second["next_action"]["action"] == "continue_independent_work"


def test_reused_running_child_survives_same_mtime_cache_invalidation(tmp_path, monkeypatch):
    import os
    import time

    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    _patch_auto_start_receipt(monkeypatch)
    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_star_data.md")}).output
    )

    running_id = first["created_run_ids"][1]
    task_path = agent.subagents.workspace / running_id / "task.json"
    created_stat = task_path.stat()
    stale_mtime_ns = time.time_ns() - 10_000_000_000
    os.utime(task_path, ns=(created_stat.st_atime_ns, stale_mtime_ns))
    agent.subagents.list_runs()  # 先在保护窗口外缓存旧 PLANNING 状态。
    cached_stat = task_path.stat()

    running = agent.subagents.load(running_id)
    running.status = "RUNNING"
    agent.subagents.save(running)
    saved_stat = task_path.stat()
    os.utime(task_path, ns=(saved_stat.st_atime_ns, cached_stat.st_mtime_ns))

    assert task_path.stat().st_mtime_ns == cached_stat.st_mtime_ns
    assert task_path.stat().st_ino != cached_stat.st_ino
    assert time.time() - task_path.stat().st_mtime_ns / 1e9 > (
        agent.subagents.persistence._RUN_CACHE_COARSE_MTIME_GUARD_SECONDS
    )
    assert agent.subagents.load(running_id).status == "RUNNING"

    second = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_data.md")}).output
    )

    assert agent.subagents.load(running_id).status == "RUNNING"
    assert running_id not in second["auto_start"]["run_ids"]


def test_generic_single_worker_reuses_explicit_idempotency_contract(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    params = {"items": [{
        "goal": "在 artifacts/index.html 写一个现代家具品牌首页。",
        "role": "worker",
        "extra_write_roots": [str(tmp_path / "artifacts")],
        "context_packs": [_idempotency_pack("site-output", "artifacts/index.html")],
    }]}
    first = json.loads(CreateSubagentsTool(agent).execute(params).output)
    second = json.loads(CreateSubagentsTool(agent).execute(params).output)

    assert second["created_run_ids"] == []
    assert second["reused_run_ids"] == first["created_run_ids"]
    assert second["pending_start_run_ids"] == [], second["auto_start"]
    assert second["auto_start"]["run_ids"] == first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 1


def test_generic_workers_sharing_input_and_output_are_independent(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "写一个现代家具品牌首页。",
        "role": "worker",
        "input_refs": ["brief.md"],
        "output_files": ["artifacts/index.html"],
        "extra_write_roots": [str(tmp_path / "artifacts")],
    }]}).output)
    second = json.loads(tool.execute({"items": [{
        "goal": "把首页做得更高级，仍然输出同一个文件。",
        "role": "worker",
        "input_refs": ["brief.md"],
        "output_files": ["artifacts/index.html"],
        "extra_write_roots": [str(tmp_path / "artifacts")],
    }]}).output)

    assert second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert second["created_run_ids"] != first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 2


def test_five_dispatch_items_keep_their_own_identity_despite_shared_io(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    items = [
        {"goal": "开发核心", "output_files": ["abc/index.html"]},
        *[
            {"goal": goal, "input_refs": ["abc/index.html"], "output_files": ["abc/index.html"]}
            for goal in ("开发植物", "开发僵尸", "开发界面")
        ],
        {"goal": "开发关卡", "input_refs": ["abc/index.html"], "output_files": ["abc/levels.js"]},
    ]
    result = CreateSubagentsTool(agent).execute({"batch_summary": "并行开发游戏", "items": items})
    payload = json.loads(result.output)

    assert result.ok, result.output
    assert payload["created"] == 5
    assert len(set(payload["created_run_ids"])) == 5
    assert payload["reused_run_ids"] == []
    tasks = [agent.subagents.load(run_id) for run_id in payload["created_run_ids"]]
    assert [task.goal for task in tasks] == [item["goal"] for item in items]
    for task in tasks:
        assert "work_scope_key" not in task.attributes
        assert not any(pack.get("kind") == "idempotency_contract" for pack in task.context_packs)


def test_identical_ordinary_dispatches_are_not_an_explicit_retry(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    params = {"items": [{"goal": "独立检查实现", "input_refs": ["src/core.py"], "output_files": ["review.md"]}]}
    first = json.loads(CreateSubagentsTool(agent).execute(params).output)
    second = json.loads(CreateSubagentsTool(agent).execute(params).output)

    assert first["created_run_ids"] != second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert len(agent.subagents.list_runs()) == 2


@pytest.mark.parametrize("managed", [False, True])
def test_dispatch_operation_replay_preserves_ids_but_new_call_creates_children(tmp_path, managed):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.tests._tool_runtime_harness import execute_canonical_test_call

    agent = _workspace_agent(tmp_path)
    attempt_id = "test-attempt"
    if managed:
        repo = RuntimeRepository(tmp_path / "runtime.db")
        record = repo.record_run_creation(
            owner_id="test-owner", goal="派工验证", run_id="test-run",
            conversation_task_id="test-run", thread_id="test-thread", role="assistant",
        )
        attempt_id = record["attempt_id"]
        store = ManagedOperationStore(repo)
    else:
        store = LocalStore(tmp_path / "local.db", enable_fts=False)
    params = {
        "batch_summary": "并行检查实现",
        "items": [
            {"goal": goal, "input_refs": ["src/core.py"], "output_files": ["review.md"]}
            for goal in ("检查正常行为", "检查错误行为")
        ],
    }
    def invoke(call_id):
        execution = execute_canonical_test_call(
            tmp_path, tools={"create_subagents": CreateSubagentsTool(agent)},
            tool_name="create_subagents", arguments=params, call_id=call_id,
            attempt_id=attempt_id, operation_id=f"dispatch:{call_id}",
            idempotency_key=f"dispatch:{call_id}", operation_store=store,
            operation_store_required=True,
        )
        assert execution.result.ok, execution.result.output
        return execution.result

    with _running_dispatch(agent) as running:
        first = invoke("dispatch-1")
        assert running.wait(10)
        replay = invoke("dispatch-1")
        assert agent.dispatch_subagents.call_count == 1
    following = invoke("dispatch-2")
    assert managed_background_dispatch_pool().wait_idle(timeout=10)
    first_ids = json.loads(first.output)["created_run_ids"]
    assert len(first_ids) == 2
    assert json.loads(replay.output)["created_run_ids"] == first_ids
    assert replay.operation.replayed and not replay.handler_executed
    following_ids = json.loads(following.output)["created_run_ids"]
    assert not set(following_ids) & set(first_ids)
    batches = [call.kwargs["params"].include_run_ids for call in agent.dispatch_subagents.call_args_list]
    assert batches == [first_ids, following_ids]
    assert len(agent.subagents.list_runs()) == 4


def test_generic_default_name_does_not_reuse_different_goal(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{"goal": "写 index1.html", "role": "worker"}]}).output)
    second = json.loads(tool.execute({"items": [{"goal": "写 index2.html", "role": "worker"}]}).output)

    assert first["created_run_ids"] != second["created_run_ids"]
    assert second["created_run_ids"] == second["created_run_ids"]
    assert second["reused_run_ids"] == []
    assert len(agent.subagents.list_runs()) == 2


def test_unfinished_sibling_with_same_declared_output_does_not_claim_file_ownership(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "实现参数展开器。",
        "role": "worker",
        "output_files": ["artifacts/params.py"],
    }]}).output)
    second_result = tool.execute({"items": [{
        "goal": "重新实现同一个参数展开器。",
        "role": "coding",
        "output_files": ["artifacts/params.py"],
    }]})
    second = json.loads(second_result.output)

    assert second_result.ok is True
    assert second["created_run_ids"]
    assert second["created_run_ids"] != first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 2


def test_overlapping_items_are_created_as_sample_a_style_shared_workspace_workers(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    result = CreateSubagentsTool(agent).execute({
        "batch_summary": "并行实现两个模块。",
        "items": [
            {"goal": "实现第一版。", "output_files": ["artifacts/shared.py"]},
            {"goal": "实现第二版。", "output_files": ["artifacts/shared.py"]},
        ],
    })
    payload = json.loads(result.output)

    assert result.ok is True
    assert len(payload["created_run_ids"]) == 2
    assert len(agent.subagents.list_runs()) == 2


def test_existing_and_batch_output_overlap_remains_coordination_metadata(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "实现已有模块。",
        "output_files": ["artifacts/existing.py"],
    }]}).output)

    result = tool.execute({
        "batch_summary": "并行实现三个独立模块。",
        "items": [
            {"goal": "重写已有模块。", "output_files": ["artifacts/existing.py"]},
            {"goal": "实现新模块 A。", "output_files": ["artifacts/shared.py"]},
            {"goal": "实现新模块 B。", "output_files": ["artifacts/shared.py"]},
        ],
    })
    payload = json.loads(result.output)

    assert result.ok is True
    assert first["created_run_ids"]
    assert len(payload["created_run_ids"]) == 3
    assert len(agent.subagents.list_runs()) == 4


def test_explicit_replacement_may_take_over_same_declared_output(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "实现第一版。",
        "role": "worker",
        "output_files": ["artifacts/replacement.py"],
    }]}).output)
    second_result = tool.execute({"items": [{
        "goal": "接管失败的第一版并修好。",
        "role": "worker",
        "output_files": ["artifacts/replacement.py"],
        "replacement_for_run_ids": first["created_run_ids"],
    }]})
    second = json.loads(second_result.output)

    assert second_result.ok is True
    assert second["created_run_ids"]
    assert second["created_run_ids"] != first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 2


def test_background_main_may_add_independent_work_to_active_lineage(active_dispatch):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent, running = active_dispatch
    agent._current_run_params = _run_params("request-1", source="foreground")
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "审计 sample_a。",
        "output_files": ["output/sample_a.md"],
    }]}).output)
    assert running.wait(10)

    agent._current_run_params = _run_params("bg-main-1", source="background_main_agent")
    result = tool.execute({"items": [{
        "goal": "同时审计 sample_b。",
        "output_files": ["output/sample_b.md"],
    }]})
    payload = json.loads(result.output)

    assert result.ok is True
    assert payload["created_run_ids"]
    assert payload["created_run_ids"] != first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 2


def test_background_main_still_reuses_explicit_idempotency_contract(active_dispatch):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent, running = active_dispatch
    agent._current_run_params = _run_params("request-1", source="foreground")
    tool = CreateSubagentsTool(agent)
    params = {"items": [{
        "goal": "审计 sample_a。",
        "output_files": ["output/sample_a.md"],
        "context_packs": [_idempotency_pack("sample_a-audit", "output/sample_a.md")],
    }]}
    initial = tool.execute(params)
    assert initial.ok, initial.output
    first = json.loads(initial.output)
    assert running.wait(10)
    agent._current_run_params = _run_params("bg-main-1", source="background_main_agent")
    resumed = tool.execute(params)
    assert resumed.ok, resumed.output
    second = json.loads(resumed.output)

    assert second["created_run_ids"] == []
    assert second["reused_run_ids"] == first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 1


def test_foreground_user_turn_may_add_independent_work_to_active_lineage(active_dispatch):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent, running = active_dispatch
    agent._current_run_params = _run_params("request-1", source="foreground")
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "审计 sample_a。",
        "output_files": ["output/sample_a.md"],
    }]}).output)
    assert running.wait(10)
    second = tool.execute({"items": [{
        "goal": "同时审计 sample_b。",
        "output_files": ["output/sample_b.md"],
    }]})

    assert second.ok is True
    assert json.loads(second.output)["created_run_ids"] != first["created_run_ids"]
    assert len(agent.subagents.list_runs()) == 2


def test_background_main_may_create_after_lineage_ends_or_with_explicit_replacement(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    agent.config.model_backend = "echo"
    agent._current_run_params = _run_params("request-1", source="foreground")
    tool = CreateSubagentsTool(agent)
    first = json.loads(tool.execute({"items": [{
        "goal": "审计 sample_a。",
        "output_files": ["output/sample_a.md"],
    }]}).output)
    assert managed_background_dispatch_pool().wait_idle(timeout=10)
    run = agent.subagents.load(first["created_run_ids"][0])
    run.status = "DONE"
    run.verification_status = "VERIFIED"
    agent.subagents.save(run)

    agent._current_run_params = _run_params("bg-main-1", source="background_main_agent")
    with _running_dispatch(agent) as running:
        after_done = tool.execute({"items": [{
            "goal": "审计 sample_b。",
            "output_files": ["output/sample_b.md"],
        }]})
        assert after_done.ok, after_done.output
        assert running.wait(10)

        replacement = tool.execute({"items": [{
            "goal": "明确接管仍在执行的 sample_b 审计。",
            "output_files": ["output/sample_b-replacement.md"],
            "replacement_for_run_ids": json.loads(after_done.output)["created_run_ids"],
        }]})
        assert replacement.ok, replacement.output
    assert len(agent.subagents.list_runs()) == 3


def test_all_reused_done_children_return_non_dispatch_next_action(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool

    agent = _workspace_agent(tmp_path)
    tool = CreateSubagentsTool(agent)
    first = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_star_data.md")}).output
    )
    for run_id in first["created_run_ids"]:
        task = agent.subagents.load(run_id)
        task.status = "DONE"
        task.verification_status = "VERIFIED"
        agent.subagents.save(task)

    second = json.loads(
        tool.execute({"batch_summary": "并行生成周度项目报告", "items": _pipeline_items("weekly_data.md")}).output
    )

    assert second["pending_start_run_ids"] == [], second["auto_start"]
    assert second["next_action"]["action"] == "report_creation_state"
    assert second["next_action"]["reason"].startswith("create_subagents 没有可启动")


def _pipeline_items(output_name: str) -> list[dict[str, object]]:
    return [
        {
            "agent_name": "小傻妞-数据收集",
            "goal": f"收集 代码平台 star 数据，写到 data/subagents/subagent_data_collection/{output_name}",
            "role": "worker",
            "context_packs": [_idempotency_pack("task18-data-collection", "data_collection")],
        },
        {
            "agent_name": "小傻妞-内容编写",
            "goal": "基于数据收集结果写中文说明，输出 project_explanations.md",
            "role": "worker",
            "context_packs": [_idempotency_pack("task18-explanations", "project_explanations")],
        },
        {
            "agent_name": "小傻妞-生成报告",
            "goal": "整合前两步生成 xlsx 和 final_report.md",
            "role": "worker",
            "context_packs": [_idempotency_pack("task18-final-report", "final_report")],
        },
    ]


def _idempotency_pack(key: str, *scope_refs: str) -> dict[str, object]:
    return {
        "kind": "idempotency_contract",
        "contract": {
            "schema": "subagent_idempotency_contract.v1",
            "kind": "test",
            "idempotency_key": key,
            "scope_refs": list(scope_refs),
        },
    }


# LLM: 普通本地参数测试明确使用原typed非会话域，无IM actor或Conversation线程；不伪造委派权限。
# 函数用途: 保留原本地创建幂等参数，只显式声明真实RunParams域。
def _run_params(run_id: str, *, source: str) -> RunParams:
    return RunParams(
        run_id=run_id,
        request_id=run_id,
        task_id=run_id,
        source=source,
        task_attributes={"conversation_task_id": "root-task-1"},
    )
