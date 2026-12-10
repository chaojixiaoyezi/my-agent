"""foreach 部分失败不再静默：continue 策略下步骤带 WORKFLOW_BATCH_PARTIAL_FAILURE 与失败项明细、运行报 failed，
直接绑定的监控把这一轮记为失败并按显式策略通知（TUI 与飞书来源各一遍）；工具 schema 与引擎接受同一组字段。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.workflows import batching
from agent_py_agent.agent.workflows.batching import ForeachInvalid
from agent_py_agent.tests.test_plan_w8_schedule_target import asset_case

# 两台主机的检查脚本失败（退出码非 0），其余成功：复现"两台宕机 12 分钟，工作流却 succeeded"。
HOST_SCRIPT = ('import json,sys\nx=json.load(sys.stdin)\nhosts=[r["host"] for r in x["hosts"]]\n'
               'down=[h for h in hosts if h.startswith("down")]\n'
               'if down:\n    sys.stderr.write("unreachable: %s\\n" % ",".join(down)); sys.exit(2)\n'
               'print(json.dumps({"up": hosts}))')


def test_tool_schema_accepts_every_engine_foreach_field():
    foreach = _find_foreach(WorkflowsTool.model_spec.input_schema)
    assert foreach is not None
    assert set(foreach["properties"]) == set(batching.foreach_input_schema()["properties"])
    assert foreach["properties"]["on_item_error"]["enum"] == list(batching.FOREACH_ERROR_POLICIES)
    assert "collect_errors" in foreach["properties"]["on_batch_error"]["enum"]
    assert "WORKFLOW_BATCH_PARTIAL_FAILURE" in foreach["properties"]["on_batch_error"]["description"]
    for policy in batching.FOREACH_ERROR_POLICIES:
        batching.validate_foreach({"from": "inputs.rows", "on_item_error": policy, "item_id_key": "host"})


def _find_foreach(node):
    if isinstance(node, dict):
        if "foreach" in node.get("properties", {}) and isinstance(node["properties"]["foreach"], dict):
            found = node["properties"]["foreach"]
            return found if "properties" in found else None
        for value in node.values():
            if (hit := _find_foreach(value)) is not None:
                return hit
    elif isinstance(node, list):
        for value in node:
            if (hit := _find_foreach(value)) is not None:
                return hit
    return None


@pytest.mark.parametrize(("config", "fragment"), [
    ({"from": "inputs.rows", "on_batch_error": "skip"}, "on_batch_error 只能是 fail_fast、continue、collect_errors"),
    ({"from": "inputs.rows", "on_item_error": "ignore"}, "on_item_error 只能是"),
    ({"from": "inputs.rows", "mode": "reduce"}, "mode 只能是 map、aggregate"),
    ({"from": "inputs.rows", "retry": 1}, "foreach 不支持字段 retry"),
    ("inputs.rows", "foreach 必须是 JSON 对象"),
])
def test_foreach_rejections_name_field_value_and_example(config, fragment):
    with pytest.raises(ForeachInvalid) as failure:
        batching.validate_foreach(config)
    assert fragment in str(failure.value) and '"from": "inputs.hosts"' in str(failure.value)


@pytest.mark.parametrize("origin_channel", ["local", "feishu"])
def test_monitor_round_with_partial_foreach_failure_is_failed_and_notifies(tmp_path, origin_channel):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.workflow_store import WorkflowDefinition, WorkflowStepSpec

    case = asset_case(tmp_path, "workflow", origin_channel=origin_channel,
                      delivery={"mode": "origin", "reply_policy": "explicit"}, script_code=HOST_SCRIPT)
    case.workflows.save_workflow(WorkflowDefinition(
        AssetDescriptor(id="scheduled_workflow", kind="workflow", name="合成工作流"),
        steps=(WorkflowStepSpec(step_id="one", name="巡检", mode="deterministic_script", script_id="scheduled_script",
                                foreach={"from": "inputs.hosts", "batch_size": 1, "on_batch_error": "continue",
                                         "as": "hosts", "item_id_key": "host"}),)))
    current = case.agent.scheduler_repository.get_job(case.job["job_id"])
    hosts = [{"host": name} for name in ("web1", "down-db", "web2", "down-cache")]
    rebound = case.tool.execute({"action": "update", "job_id": current["job_id"], "expected_version": current["version"],
        "execution_target": {"kind": "workflow", "asset_id": "scheduled_workflow", "input_ref": {"inputs": {"hosts": hosts}}},
        "description": "合成：逐台巡检主机"})
    assert rebound.ok, rebound.output
    case.agent.delivery_service.status = "sent"
    case.agent.scheduler_service.enqueue_ready_runs(now=1000)
    # 本轮成败在第一片就定；失败步骤随后的修复/告知唤醒走原 LLM 路径，不属于本断言范围。
    case.scheduler.tick(now=1001)
    row = case.agent.scheduler_repository.history()[0][0]
    assert row["status"] == "failed", row
    response = str(row["response"])
    assert "WORKFLOW_BATCH_PARTIAL_FAILURE" in response and "down-db" in response and "down-cache" in response
    # MN P-1：失败轮次不再贴原始工具回执；这一轮由监控的首次失败提醒告知（人话，列出失败项），恰好一条。
    attempts = [item for item in case.agent.delivery_service.attempts if item[1].content.startswith("监控「")]
    assert row["delivery_status"] == "suppressed" and len(attempts) == 1, row
    assert "down-db" in attempts[0][1].content and '{"' not in attempts[0][1].content
