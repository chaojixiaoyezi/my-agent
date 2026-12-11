"""监控/工作流拒绝要让 agent 一次改对：说清字段、收到了什么、期望形状和例子；版本冲突返回当前版本与重试方法；
脚本缺输出键时说明缺哪些键、实际产出哪些键、怎么改。TUI（local 来源）与飞书来源会话各跑一遍。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import WorkflowDefinition, WorkflowStepSpec
from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case

CHANNELS = ["local", "feishu"]


def _text(result):
    return json.dumps(result.result_envelope, ensure_ascii=False) + str(result.output)


def _update(case, **changes):
    current = case.agent.scheduler_repository.get_job(case.job["job_id"])
    return case.tool.execute({"action": "update", "job_id": current["job_id"], "expected_version": current["version"],
                              "description": "合成：修改监控", **changes})


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_llm_rule_without_prompt_explains_rule_prompt_and_use_llm(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel)
    result = _update(case, rules=[{"id": "every3", "name": "每3分钟", "use_llm": True,
                                   "schedule": {"kind": "every", "every_seconds": 180}}])
    assert not result.ok
    text = _text(result)
    assert "rules[].prompt" in text and "顶层 prompt 不会下发" in text and "every_seconds" in text
    direct = _update(case, rules=[{"id": "run", "name": "直跑", "use_llm": True, "schedule": {"kind": "every", "every_seconds": 180},
                                   "tool": {"name": "workflows", "arguments": {"action": "run", "workflow_id": "scheduled_workflow"}}}])
    assert not direct.ok and "use_llm=false" in _text(direct)


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_rule_schedule_missing_anchor_says_missing_and_shape(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel)
    result = _update(case, rules=[{"id": "run", "name": "直跑", "use_llm": False,
        "execution_target": {"kind": "workflow", "asset_id": "scheduled_workflow", "input_ref": {"inputs": {"value": 7}}},
        "schedule": {"kind": "every", "every_seconds": 180}}])
    assert not result.ok
    text = _text(result)
    assert "缺少 anchor_at" in text and "不加引号" in text and "Unix 秒" in text


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_copied_execution_definition_ref_says_host_generated(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel)
    result = _update(case, execution_target={"kind": "workflow", "asset_id": "scheduled_workflow",
        "execution_definition_ref": {"kind": "workflow", "definition_sha256": "a" * 64}, "input_ref": {"inputs": {}}})
    assert not result.ok
    text = _text(result)
    assert "不要自己填写" in text and "去掉该字段" in text and "pinned_version" not in text


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_uses_items_with_wrong_keys_say_how_to_write_them(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel)
    result = _update(case, uses=[{"type": "workflow", "workflow_id": "scheduled_workflow", "version": "1.0.0"}])
    assert not result.ok
    text = _text(result)
    assert "type 改写成 kind" in text and "不带版本" in text and '"kind": "workflow"' in text.replace('\\"', '"')
    from agent_py_agent.agent.contracts.tool_input_schema import MISPLACED_FIELD_HINTS_KEY
    from agent_py_agent.agent.scheduler.tool import build_schedule_tool_model_spec

    hints = build_schedule_tool_model_spec().input_schema["properties"]["uses"]["items"][MISPLACED_FIELD_HINTS_KEY]
    assert "kind" in hints["type"] and '"id"' in hints["workflow_id"] and "不带版本" in hints["version"]


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_version_conflict_returns_current_version_and_retry_steps(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel)
    stale = case.agent.scheduler_repository.get_job(case.job["job_id"])["version"]
    # 一轮运行推进版本（排程/上轮结果），定义本身没变。
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    current = case.agent.scheduler_repository.get_job(case.job["job_id"])["version"]
    assert current > stale
    result = case.tool.execute({"action": "update", "job_id": case.job["job_id"], "expected_version": stale,
                                "name": "改名后的监控"})
    assert not result.ok and result.error_code == "SCHEDULER_CONFLICT"
    assert result.result_envelope["current_version"] == current
    assert f"expected_version 改成 {current}" in result.next_action
    retried = case.tool.execute({"action": "update", "job_id": case.job["job_id"], "expected_version": current,
                                 "name": "改名后的监控"})
    assert retried.ok, retried.output


@pytest.mark.parametrize("origin_channel", CHANNELS)
def test_missing_output_keys_name_missing_and_produced_keys(tmp_path, origin_channel):
    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel,
                      script_code='import json\nprint(json.dumps({"count": 2, "note": "ok"}))')
    case.scripts.save_script(AssetDescriptor(id="scheduled_script", kind="script", name="合成脚本",
                                             io_contract={"outputs": ["count", "alert", "message"]}),
                             'import json\nprint(json.dumps({"count": 2, "note": "ok"}))')
    case.workflows.save_workflow(WorkflowDefinition(AssetDescriptor(id="scheduled_workflow", kind="workflow", name="合成工作流"),
        steps=(WorkflowStepSpec(step_id="one", name="统计", mode="deterministic_script", script_id="scheduled_script"),)))
    current = case.agent.scheduler_repository.get_job(case.job["job_id"])
    rebound = case.tool.execute({"action": "update", "job_id": current["job_id"], "expected_version": current["version"],
        "execution_target": {"kind": "workflow", "asset_id": "scheduled_workflow", "input_ref": {"inputs": {}}},
        "description": "合成：统计"})
    assert rebound.ok, rebound.output
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    row = case.agent.scheduler_repository.history()[0][0]
    assert row["status"] == "failed", row
    text = str(row["response"])
    assert "SCRIPT_MISSING_OUTPUT_KEYS" in text and "alert、message" in text and "count、note" in text, text[:800]
    assert "改法" in text
