"""模型步骤返回的键：宿主按定义算出必须返回的键并转告执行步骤的模型；对不上时报错说清缺哪个键、实际返回了什么、怎么改。

deepseek E2E 里存上的工作流约 1/4 第一次运行失败，主因是模型步骤临场起的键名和下游 inputs_map 引用、io_contract.outputs
声明对不上（同一工作流一次返回 message 成功、一次返回 reminder 失败），报错只有 'text' 或 "step X succeeded with
WORKFLOW_FAILED"。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import self_map_bootstrap as bootstrap
from agent_py_agent.agent.tooling.workflows_tool import _summarize_failed_workflow_run
from agent_py_agent.agent.workflows.engine import WorkflowEngine, analysis_required_output_keys
from agent_py_agent.agent.workflows.models import AnalysisContext
from agent_py_agent.tests._tool_runtime_harness import execute_approved_registry_test_call

_IDENTITIES = [("local", "main", "main"), ("feishu", "user", "ou_keys")]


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


# 上游没返回下游要的键：说清哪一步的哪个 inputs_map、引用了谁的什么键、对方实际返回了哪些键、怎么改；错误码不变。
def test_missing_upstream_key_says_which_reference_and_what_upstream_returned(tmp_path):
    def analyze(spec, context, resolved):
        return {"conclusion": "没有错误"} if spec["step_id"] == "judge" else {"summary": "汇总"}

    flow = _flow([
        {"step_id": "judge", "mode": "llm_prompt"},
        {"step_id": "summarize", "mode": "llm_prompt", "inputs_map": {"judgment": {"step_id": "judge", "key": "text"}}},
    ])
    run = WorkflowEngine(tmp_path, analysis_handler=analyze).run_workflow(flow)
    assert run.status == "failed" and run.failed_step_id == "summarize"
    step = next(item for item in run.steps if item.step_id == "summarize")
    assert step.error_code == "STEP_EXECUTION_ERROR"
    for text in ("inputs_map.judgment", '步骤 judge 输出里的 "text"', "只输出了: conclusion", "description 里写明要返回 \"text\""):
        assert text in step.error_message, step.error_message
    summary, info, _ = _summarize_failed_workflow_run(run.to_dict())
    assert "只输出了: conclusion" in info["step_error_summary"]


# 各步都成功但声明输出缺键：回执说清缺哪个声明输出、最后一步实际返回了哪些键、怎么修定义、怎么只补这一次。
def test_output_contract_failure_names_missing_and_returned_keys(tmp_path):
    flow = _flow([{"step_id": "judge", "mode": "llm_prompt"}], outputs=["message"])
    run = WorkflowEngine(tmp_path, analysis_handler=lambda spec, context, resolved: {"reminder": "无新退款"}).run_workflow(flow)
    assert run.status == "failed"
    assert run.breakpoint["output_contract_validation"]["missing_keys"] == ["message"]
    summary, info, next_action = _summarize_failed_workflow_run(run.to_dict())
    assert info["step_error_code"] == "WORKFLOW_OUTPUT_CONTRACT_VIOLATION"
    for text in ("io_contract.outputs 声明的 message", "返回的键是: reminder", "description 里写明要返回这些键"):
        assert text in info["step_error_summary"], info["step_error_summary"]
    assert "from_step_id='judge'" in next_action and "先用 save 修定义" in next_action
    assert "succeeded with WORKFLOW_FAILED" not in summary


# 生产分析器把必须返回的键写进指令和材料；没有要求时材料和指令与原来一致。
def test_analysis_handler_tells_the_model_which_keys_to_return(monkeypatch):
    sent = []
    monkeypatch.setattr(bootstrap, "generate_auxiliary_model_response",
                        lambda request: sent.append(request) or SimpleNamespace(text='{"conclusion": "ok"}'))
    agent = SimpleNamespace(backend=SimpleNamespace(generate=lambda prompt: None))
    handler = bootstrap._workflow_analysis_handler(agent, run_params={"run_id": "run-keys", "task_id": "task-keys"})
    assert handler({"step_id": "judge", "config": {}}, AnalysisContext(required_output_keys=("conclusion",)), []) == {"conclusion": "ok"}
    material = json.loads(sent[0].prompt)
    assert material["required_output_keys"] == ["conclusion"]
    assert "required_output_keys" in material["instruction"]
    handler({"step_id": "judge", "config": {}}, AnalysisContext(), [])
    material = json.loads(sent[1].prompt)
    assert "required_output_keys" not in material and "required_output_keys" not in material["instruction"]


# 本机 main 与飞书 owner 走同一条路：工具保存一个"命令 + 模型判断"的工作流并运行，模型按材料里要求的键返回，运行成功。
@pytest.mark.parametrize("identity", _IDENTITIES)
def test_saved_workflow_run_asks_the_model_for_declared_outputs(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    sent = []

    def generate(request):
        sent.append(json.loads(request.prompt))
        return SimpleNamespace(text=json.dumps(dict.fromkeys(sent[-1].get("required_output_keys", ()), "无新订单")))

    monkeypatch.setattr(bootstrap, "generate_auxiliary_model_response", generate)
    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    provider, kind, owner = identity
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                   enable_tools=True, my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                   my_agent_owner_id=owner), tmp_path / "ws")
    job = agent.tools.tools["workflows"].owner_home / "workspace" / "job"
    job.mkdir(parents=True)
    (job / "check.py").write_text('print("{\\"new\\": []}")\n', encoding="utf-8")
    definition = {"descriptor": {"name": "新订单检查", "access_targets": [], "data_sources": [], "credential_refs": [],
                                 "io_contract": {"outputs": ["conclusion"]}},
                  "steps": [{"step_id": "check", "name": "运行检查", "mode": "tool_call",
                             "tool_spec": {"tool_name": "run_command", "arguments": {"command": "python3 check.py",
                                                                                      "working_dir": str(job)}}},
                            {"step_id": "judge", "name": "判断", "mode": "llm_prompt", "description": "判断有没有新订单",
                             "inputs_map": {"result": {"step_id": "check", "key": "stdout"}}}]}
    for call_id, arguments in (("save", {"action": "save", "workflow_id": "order_check", "description": "查新订单并判断",
                                         "definition": definition}),
                               ("run", {"action": "run", "workflow_id": "order_check"})):
        result = execute_approved_registry_test_call(agent.tools, "workflows", arguments, run_id="keys-run",
                                                     call_id=call_id, register_with=agent)
        assert result.ok, result.output
    assert json.loads(result.output)["status"] == "succeeded"
    assert sent and sent[-1]["required_output_keys"] == ["conclusion"]
