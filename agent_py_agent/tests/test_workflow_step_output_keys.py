"""模型步骤返回的键：宿主按定义算出必须返回的键并转告执行步骤的模型；对不上时报错说清缺哪个键、实际返回了什么、怎么改。

deepseek E2E 里存上的工作流约 1/4 第一次运行失败，主因是模型步骤临场起的键名和下游 inputs_map 引用、io_contract.outputs
声明对不上（同一工作流一次返回 message 成功、一次返回 reminder 失败），报错只有 'text' 或 "step X succeeded with
WORKFLOW_FAILED"。
"""
from __future__ import annotations

from agent_py_agent.agent.workflows.engine import WorkflowEngine, analysis_required_output_keys


def _flow(steps, outputs=()):
    descriptor = {"id": "keys-flow", "kind": "workflow", "name": "keys-flow", "owner_id": "alice",
                  "io_contract": {"outputs": list(outputs)}, "metadata": {"workflow_output_contract_version": 2}}
    return {"descriptor": descriptor, "steps": [{"name": step["step_id"], "description": "按材料判断", **step} for step in steps]}


# 下游 inputs_map（含 fallback）和 condition 引用本步骤的键都要返回；声明输出只交给最后一个模型步骤，前面已产出的不再要。
def test_required_keys_are_downstream_references_and_declared_outputs_left_for_the_last_model_step():
    definition = _flow([
        {"step_id": "read", "mode": "tool_call"},
        {"step_id": "judge", "mode": "llm_prompt", "inputs_map": {"log": {"step_id": "read", "key": "stdout"}}},
        {"step_id": "gate", "mode": "condition",
         "condition": {"op": "eq", "ref": {"step_id": "judge", "key": "has_error"}, "value": True}},
        {"step_id": "summarize", "mode": "llm_prompt",
         "inputs_map": {"verdict": {"step_id": "judge", "key": "verdict", "fallback": {"step_id": "judge", "key": "text"}}}},
    ], outputs=["summary", "return_code"])
    steps = {step["step_id"]: step for step in definition["steps"]}
    prior = {"read": {"return_code": 0, "stdout": "ok", "stderr": ""}}
    assert analysis_required_output_keys(definition, steps["judge"], prior) == ("has_error", "verdict", "text")
    prior["judge"] = {"verdict": "ok", "has_error": False}
    assert analysis_required_output_keys(definition, steps["summarize"], prior) == ("summary",)
    assert analysis_required_output_keys(_flow([{"step_id": "only", "mode": "llm_prompt"}]), {"step_id": "only"}, {}) == ()


# 引擎把必须返回的键交给分析器；分析器照着返回时，下游引用和声明输出都对得上，运行成功。
def test_engine_hands_required_keys_to_the_analyzer_and_the_run_meets_its_contract(tmp_path):
    seen = {}

    def analyze(spec, context, resolved):
        seen[spec["step_id"]] = context.required_output_keys
        return {**{key: f"{spec['step_id']}:{key}" for key in context.required_output_keys}, "note": "自定的键也保留"}

    flow = _flow([
        {"step_id": "judge", "mode": "llm_prompt"},
        {"step_id": "summarize", "mode": "llm_prompt", "inputs_map": {"verdict": {"step_id": "judge", "key": "verdict"}}},
    ], outputs=["summary"])
    run = WorkflowEngine(tmp_path, analysis_handler=analyze).run_workflow(flow)
    assert run.status == "succeeded", run.breakpoint
    assert seen == {"judge": ("verdict",), "summarize": ("summary",)}
    assert run.final_output["summary"] == "summarize:summary"
