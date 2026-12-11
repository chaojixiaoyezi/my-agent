"""监控拒绝要让 agent 一次改对：版本冲突返回当前版本与重试方法；脚本缺输出键时说明缺哪些键、实际产出哪些键。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import WorkflowDefinition, WorkflowStepSpec
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case

CHANNELS = ["local", "feishu"]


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
    # 12-11：监控不用传版本号，冲突时让模型去掉 expected_version 原样重试。
    assert "去掉 expected_version" in result.next_action
    retried = case.tool.execute({"action": "update", "job_id": case.job["job_id"], "name": "改名后的监控"})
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
    target, _ = resolve_execution_target(case.agent, {"kind": "workflow", "asset_id": "scheduled_workflow", "input_ref": {"inputs": {}}})
    case.agent.scheduler_repository.update_job(
        current["job_id"], patch={"execution_target": target}, expected_version=current["version"]
    )
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    case.scheduler.tick(now=1001)
    row = case.agent.scheduler_repository.history()[0][0]
    assert row["status"] == "failed", row
    text = str(row["response"])
    assert "SCRIPT_MISSING_OUTPUT_KEYS" in text and "alert、message" in text and "count、note" in text, text[:800]
    assert "改法" in text
