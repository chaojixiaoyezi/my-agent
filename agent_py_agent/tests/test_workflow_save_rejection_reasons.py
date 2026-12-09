"""工作流保存被拒时，原因要说清哪个字段、收到的是什么形状、该怎么写；宿主不替模型补值或改写。

用例取自 MiniMax E2E 里真实被拒的写法（空字符串当空数组、带引号的版本号、输出写成对象、猜候选评估值、
说明放进 definition、正式保存后再 publish），本机 main 与飞书 owner 各跑一遍，只用临时 owner 根。
"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input
from agent_py_agent.tests._tool_runtime_harness import execute_registry_test_call

_IDENTITIES = [("local", "main", "main"), ("feishu", "user", "ou_reject")]
_STEPS = [{"step_id": "judge", "name": "判断", "mode": "llm_skill_analysis"}]


def _agent(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    provider, kind, owner = identity
    return SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), enable_plugins=False,
                                   enable_tools=True, my_agent_owner_provider=provider, my_agent_owner_kind=kind,
                                   my_agent_owner_id=owner), tmp_path / "ws")


def _descriptor(**changes):
    value = {"name": "巡检", "access_targets": [], "data_sources": [], "credential_refs": [], "io_contract": {}}
    value.update(changes)
    return {key: item for key, item in value.items() if item is not None}


# 空字符串和漏填在进处理器之前就被参数校验拦下：说清"收到的是空字符串"、没有内容该写 []，且不回显原值。
@pytest.mark.parametrize("identity", _IDENTITIES)
def test_blank_and_missing_descriptor_fields_say_what_to_write(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    arguments = {"action": "save", "workflow_id": "wf_blank", "definition": {
        "descriptor": _descriptor(credential_refs="  ", data_sources=None, io_contract={"inputs": "", "outputs": []}),
        "steps": _STEPS}}
    result = execute_registry_test_call(agent.tools, "workflows", arguments, run_id="reject-run", call_id="blank")
    assert not result.ok and result.error_code == "TOOL_PARAMETER_REQUIRED"
    assert "$.definition.descriptor.data_sources: 必填缺失，期望 array；没有内容也要显式写 []" in result.output
    for path in ("$.definition.descriptor.credential_refs", "$.definition.descriptor.io_contract.inputs"):
        assert f"{path}: 期望 array, 实际 string；收到的是空字符串，没有内容就写 []（JSON 值本身，不加引号）" in result.output
    issues = {issue["path"]: issue for issue in result.metadata["action_decision"]["evidence"]["issues"]}
    assert issues["$.definition.descriptor.credential_refs"]["details"]["actual_empty"] == "string"
    assert '"  "' not in json.dumps(issues, ensure_ascii=False)
    # E2E 里的另外几种形状：整段定义写成解析不了的字符串、数组外包一层对象、该是对象的项写成字符串、空对象当空数组。
    text = json.dumps({"descriptor": _descriptor(), "steps": _STEPS}) + "}"
    shaped = execute_registry_test_call(agent.tools, "workflows", {"action": "save", "workflow_id": "wf_text",
                                                                   "definition": text}, run_id="reject-run", call_id="text")
    assert ("$.definition: 期望 object, 实际 string；收到的是写成字符串的 JSON，要直接传 JSON 值本身，不要整体加引号，"
            "而且这段 JSON 解析不了") in shaped.output and text not in shaped.output
    wrapped = execute_registry_test_call(agent.tools, "workflows", {"action": "save", "workflow_id": "wf_wrapped", "definition": {
        "descriptor": _descriptor(access_targets={"access_target": {"endpoint": "inbox"}}, credential_refs=["my-cred"],
                                  data_sources={}), "steps": _STEPS}}, run_id="reject-run", call_id="wrapped")
    assert "$.definition.descriptor.access_targets: 期望 array, 实际 object；要写成 JSON 数组 [...]，不要再用对象包一层" in wrapped.output
    assert "$.definition.descriptor.credential_refs[0]: 期望 object, 实际 string；对象里至少要有 credential_ref" in wrapped.output
    assert "$.definition.descriptor.data_sources: 期望 array, 实际 object；收到的是空对象 {}，没有内容就写 []" in wrapped.output
    assert "my-cred" not in wrapped.output and "inbox" not in wrapped.output
    # 只在 descriptor.id 里写了 ID、漏了顶层 workflow_id：说明这是最外层参数。
    nested = execute_registry_test_call(agent.tools, "workflows", {"action": "save", "definition": {
        "descriptor": _descriptor(id="wf_nested"), "steps": _STEPS}}, run_id="reject-run", call_id="nested")
    assert "$.workflow_id: 必填缺失；这是调用最外层的参数，不能只写在嵌套对象里" in nested.output
    assert agent.tools.tools["workflows"]._store().list_workflows() == []


# 进了处理器的语义校验同样要说清字段、收到的形状和正确写法；每种都不产生写入。
@pytest.mark.parametrize("identity", _IDENTITIES)
def test_handler_rejections_name_the_field_and_the_fix(tmp_path, monkeypatch, identity):
    from agent_py_agent.agent.agent_core.host_turn_scope import host_turn_scope

    agent = _agent(tmp_path, monkeypatch, identity)
    tool = agent.tools.tools["workflows"]
    candidate = {"candidate_id": "refunds", "decision": "accepted", "evaluated_at": "2026-12-08T00:00:00Z", "reason": "收件箱"}
    cases = {
        "wf_version": ({"metadata": {"workflow_output_contract_version": "2"}},
                       "收到的是带引号的字符串，要写成不带引号的数字 2 或 1"),
        "wf_outputs": ({"io_contract": {"outputs": [{"output": "stdout"}]}},
                       'io_contract.outputs 须为输出字段名组成的数组，例如 ["stdout", "return_code"]，没有就写 []；'
                       "数组里有不是字符串的项（每项直接写字段名，不要写成对象）"),
        "wf_decision": ({"data_sources": [{"source_id": "inbox", "system": "local_workspace", "query_scope": {"inbox": "x"},
                                           "evaluated_candidates": [candidate]}]},
                        "descriptor.data_sources[].evaluated_candidates[].decision 只能是 active、ignored 或 pending"),
    }
    params = RunParams(run_id="reject-run", request_id="reject-request", attempt_id="reject-attempt",
                       allowed_tools=["workflows"], save=False)
    with host_turn_scope(agent, "", params, reason="workflow_test", tool_rounds=1) as turn:
        results = {workflow_id: tool.execute({"action": "save", "workflow_id": workflow_id, "description": "说明",
                                              "definition": {"descriptor": _descriptor(**change), "steps": _STEPS}})
                   for workflow_id, (change, _) in cases.items()}
        misplaced = tool.execute({"action": "save", "workflow_id": "wf_misplaced", "definition": {
            "descriptor": _descriptor(), "steps": _STEPS, "description": "说明"}})
        inner = tool.execute({"action": "save", "workflow_id": "wf_inner", "definition": {
            "descriptor": _descriptor(description="说明"), "steps": _STEPS}})
        unknown = tool.execute({"action": "save", "workflow_id": "wf_unknown", "description": "说明", "definition": {
            "descriptor": _descriptor(), "steps": _STEPS, "summary_text": "x"}})
        publish = tool.execute({"action": "publish", "workflow_id": "wf_version", "description": "发布"})
        turn.runtime_status = "ok"
    for workflow_id, (_, expected) in cases.items():
        assert not results[workflow_id].ok and expected in json.loads(results[workflow_id].output)["error"]
    assert "definition.description 不是工作流定义的字段。工作流说明用这次调用顶层的 description 参数传" in (
        json.loads(misplaced.output)["error"])
    assert "definition.descriptor.description 不是工作流定义的字段" in json.loads(inner.output)["error"]
    # 定义层的未知字段报 definition.<字段>，不再误报成 descriptor.<字段>。
    assert json.loads(unknown.output)["error"].startswith(
        "ASSET_DESCRIPTOR_INVALID: definition.summary_text 期望 declared field，实际 unknown field")
    data = json.loads(publish.output)
    assert data["error_code"] == "ASSET_DRAFT_NOT_FOUND" and data["workflow_id"] == "wf_version"
    assert "不带 draft=true 的 save 是正式保存，保存成功就已生效，不需要再 publish" in data["error"]
    assert tool._store().list_workflows() == []


# 只有空数组/空对象本身合规时才提示"写 []/{}"；有下限、必填子字段或分支的字段不给会再次被拒的建议。
def test_empty_value_hint_only_when_the_schema_accepts_it(monkeypatch):
    schema = {"type": "object", "properties": {
        "free": {"type": "array"}, "some": {"type": "array", "minItems": 1},
        "loose": {"type": "object"}, "strict": {"type": "object", "required": ["a"]}}}
    issues = {issue.path: issue.details for issue in
              validate_tool_input({"free": "", "some": "", "loose": " ", "strict": ""}, schema).issues}
    assert issues["$.free"] == {"expected_type": "array", "empty_value": "[]", "actual_empty": "string"}
    assert issues["$.some"] == {"expected_type": "array", "actual_empty": "string"}
    assert issues["$.loose"] == {"expected_type": "object", "empty_value": "{}", "actual_empty": "string"}
    assert issues["$.strict"] == {"expected_type": "object", "required_fields": ["a"], "actual_empty": "string"}
    assert "actual_empty" not in validate_tool_input({"free": "x"}, schema).issues[0].details
    # 超过解析上限的字符串不解析，也不说它"解析不了"。
    from agent_py_agent.agent.contracts import tool_input_schema

    monkeypatch.setattr(tool_input_schema, "_MAX_CONTAINER_COERCION_CHARS", 8)
    long_text = validate_tool_input({"loose": '{"a": "long enough"}'}, schema).issues[0]
    assert long_text.details["actual_json_text"] == "unchecked"
    # 枚举不合法时列出可选值（schema 声明的常量），不再只回"enum 校验失败"。
    from agent_py_agent.agent.tooling.executor import _render_validation_issues

    enum_schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": ["active", "ignored", "pending"]}}}
    rendered = _render_validation_issues([issue.to_dict() for issue in
                                          validate_tool_input({"decision": "accepted"}, enum_schema).issues])
    assert rendered == '$.decision: 只能是 "active"、"ignored"、"pending" 之一'
