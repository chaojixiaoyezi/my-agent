"""工作流保存：填之前说明里讲清怎么填，被拒时说清哪个字段、收到的是什么形状、该怎么写；宿主不替模型补值或改写。

用例取自 MiniMax 与 deepseek E2E 里真实被拒的写法和猜错的 schema 路径（空字符串当空数组、带引号的版本号、输出写成对象、
猜候选评估值、说明放进 definition、正式保存后再 publish、步骤里写 prompt/io_contract/command、definition 根上写
inputs/name、schema_version 写成数字、新建漏写 description），本机 main 与飞书 owner 各跑一遍，只用临时 owner 根。
"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input
from agent_py_agent.tests._tool_runtime_harness import (
    execute_approved_registry_test_call,
    execute_registry_test_call,
)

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
    # 定义层的未知字段报 definition.<字段>，不再误报成 descriptor.<字段>，并列出这一层能写什么。
    assert json.loads(unknown.output)["error"].startswith(
        "ASSET_DESCRIPTOR_INVALID: definition.summary_text 不是这一层能写的字段；这一层能写: descriptor, steps, "
        "body_markdown")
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


def _workflows_spec(agent):
    return next(spec for spec in agent.tools.specs(include_orchestration=True) if spec.name == "workflows")


def _with_dir(value, directory):
    """把说明里的占位目录 <目录> 换成真实目录，其余原样。"""
    return json.loads(json.dumps(value, ensure_ascii=False).replace("<目录>", str(directory)))


# 压缩展示只给工具说明和顶层字段类型：保存要填的东西都写在说明里；说明里的完整例子和 examples 里的保存例子照抄就能存上。
@pytest.mark.parametrize("identity", _IDENTITIES)
def test_save_guide_is_in_the_description_and_its_examples_save_as_written(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)
    spec = _workflows_spec(agent)
    for text in ("保存工作流怎么填", "descriptor 必须写 name、access_targets、data_sources、credential_refs、io_contract",
                 "只跑本机命令、读本机文件时这三项都写 []", 'access_targets 每项 {"target_id","type","endpoint"}',
                 "不要写 schema_version、id、kind、description", "步骤里没有 prompt、command、inputs、outputs、io_contract 字段",
                 'mode="llm_prompt"，要它做什么写在该步骤的 description', '"step_id":"$inputs","key":"day"',
                 "下游 inputs_map 要取的键、io_contract.outputs 声明的键，都在它的 description 里写明"):
        assert text in spec.description
    job = agent.tools.tools["workflows"].owner_home / "workspace" / "job"
    job.mkdir(parents=True)
    guide_example = _with_dir(json.loads(spec.description.split("完整例子：", 1)[1]), job)
    listed_example = _with_dir(json.loads(next(item for item in spec.hints.examples if '"action":"save"' in item)), job)
    for call_id, arguments in (("guide", guide_example), ("listed", listed_example)):
        result = execute_approved_registry_test_call(agent.tools, "workflows", arguments, run_id="guide-run",
                                                     call_id=call_id, register_with=agent)
        assert result.ok, result.output
    store = agent.tools.tools["workflows"]._store()
    assert [step.step_id for step in store.get_workflow("order_check").steps] == ["run", "judge"]
    assert [step.step_id for step in store.get_workflow("daily_check").steps] == ["run"]
    # 照抄例子存下的工作流也要跑得起来：步骤叫 run 时步骤文件是 steps/run.json，不能被当成运行记录（E2E 里曾因此
    # AttributeError 变成结果未知、永远跑不了）。
    (job / "check.py").write_text('print("{\\"new\\": []}")\n', encoding="utf-8")
    result = execute_approved_registry_test_call(agent.tools, "workflows", {"action": "run", "workflow_id": "daily_check"},
                                                 run_id="guide-run", call_id="run-listed", register_with=agent)
    assert result.ok, result.output
    run = json.loads(result.output)
    assert run["status"] == "succeeded"
    assert [(step["step_id"], step["status"]) for step in run["steps"]] == [("run", "succeeded")]


# 写错位置时说清该写到哪：步骤根上的提示词/输入输出/命令由参数校验拦下，definition 根上的输入输出和描述符字段、
# 写错的 schema_version、新建漏写 description 由处理器拦下；都不写入，也不回显原值。
@pytest.mark.parametrize("identity", _IDENTITIES)
def test_wrong_places_say_where_it_belongs(tmp_path, monkeypatch, identity):
    agent = _agent(tmp_path, monkeypatch, identity)

    def save(workflow_id, *, steps=_STEPS, description="说明", descriptor=None, **extra):
        arguments = {"action": "save", "workflow_id": workflow_id,
                     "definition": {"descriptor": descriptor or _descriptor(), "steps": steps, **extra}}
        if description is not None:
            arguments["description"] = description
        return execute_approved_registry_test_call(agent.tools, "workflows", arguments, run_id="where-run",
                                                   call_id=workflow_id, register_with=agent)

    judge = {"step_id": "judge", "name": "判断", "mode": "llm_prompt"}
    prompt = save("wf_prompt", steps=[{**judge, "prompt": "提示词原文"}])
    assert not prompt.ok and "$.definition.steps[0].prompt: 未声明字段(该工具不接受额外参数)；当前层允许字段: " in prompt.output
    assert "；模型步骤要做的事写在这个步骤的 description 里" in prompt.output and "提示词原文" not in prompt.output
    step_io = save("wf_step_io", steps=[{**judge, "io_contract": {"outputs": ["summary"]}}])
    assert "$.definition.steps[0].io_contract: 未声明字段" in step_io.output
    assert "工作流的输入输出写在 definition.descriptor.io_contract（inputs、outputs 都是字段名数组），步骤里不写" in step_io.output
    command = save("wf_command", steps=[{"step_id": "run", "name": "跑", "mode": "tool_call", "command": "ls -la"}])
    assert "跑命令用 mode=tool_call，命令、目录和正常退出码写进 tool_spec" in command.output and "ls -la" not in command.output
    inputs = save("wf_def_inputs", inputs=["day"])
    assert ("definition.inputs 不是这一层能写的字段；这一层能写: descriptor, steps, body_markdown, enabled, edges, "
            "schedule_ids, datasource_ids；工作流的输入输出写在 definition.descriptor.io_contract 里") in inputs.output
    name = save("wf_def_name", name="巡检")
    assert "definition.name 不是这一层能写的字段" in name.output and "这个字段属于 definition.descriptor，写到 descriptor 里" in name.output
    version = save("wf_schema_version", descriptor=_descriptor(schema_version="v9-custom"))
    assert json.loads(version.output)["error"].startswith(
        'descriptor.schema_version 只能是 "asset_descriptor.v1"（资产协议标识，不是内容版本号），也可以不写；收到的是字符串；')
    assert "v9-custom" not in version.output
    created = save("wf_new", description=None)
    assert not created.ok and "ASSET_DESCRIPTION_STALE" in created.output
    assert "新建时必须给出 description：在这次调用最外层的 description 参数（和 definition 同级）里写给人看的完整逻辑描述" in created.output
    assert "这次修改动了逻辑" not in created.output
    assert agent.tools.tools["workflows"]._store().list_workflows() == []
    # 改已有工作流的逻辑而不给描述，原文不变。
    from agent_py_agent.agent.assets.asset_description import (
        AssetDescriptionError,
        require_description_for_logic_change,
    )

    with pytest.raises(AssetDescriptionError, match="这次修改动了逻辑，请同时在 description 里给出修改后的完整描述"):
        require_description_for_logic_change(True, " ")


# tool_search 读 schema 时指针猜错：说清能走到哪一层、这一层实际有哪些键；不回显不存在的那一段。
def test_schema_pointer_miss_names_the_level_that_exists(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import schema_detail

    agent = _agent(tmp_path, monkeypatch, _IDENTITIES[0])
    snapshot = agent.tools.runtime_snapshot(allowed_tools=["tool_search", "workflows"], run_id="pointer-run")

    def error(pointer):
        result = schema_detail.read_schema_detail(snapshot, {"name": "workflows", "pointer": pointer}, page_bytes=1400)
        assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS" and result.effect_outcome == "not_started"
        return json.loads(result.output)

    step = error("/properties/definition/properties/steps/items/properties/prompt")
    assert step["error"].startswith('schema_request.pointer 只能走到 "/properties/definition/properties/steps/items/properties"，'
                                    "下一段在公开 schema 里不存在；这一层的键: ")
    assert all(name in step["error"] for name in ("step_id", "mode", "description", "inputs_map", "tool_spec"))
    assert "prompt" not in step["error"] and "这里没有的字段就是工具不接受的字段" in step["next_action"]
    definition = error("/properties/definition/properties/inputs")["error"]
    assert '只能走到 "/properties/definition/properties"' in definition and "descriptor, steps" in definition
    assert "这一层是取值，没有下级" in error("/properties/action/type/x")["error"]
    assert error("/nowhere")["error"].startswith("schema_request.pointer 只能走到 根，")
    # 字段指路表只供宿主校验报错：规范 schema 里有，发给 provider 的副本和分页读到的 schema 里都没有。
    from agent_py_agent.agent.backends.tool_schema import tool_model_spec_to_input_schema

    spec = _workflows_spec(agent)
    assert "x-misplaced-field-hints" in json.dumps(spec.input_schema)
    assert "x-misplaced-field-hints" not in json.dumps(tool_model_spec_to_input_schema(spec))
    step_node = error("/properties/definition/properties/steps/items/nope")["error"]
    assert "这一层的键: " in step_node and "properties" in step_node and "x-misplaced-field-hints" not in step_node


# 字段指路表只能挂在封闭对象上、只列未声明的字段名；校验器把指路文字带进结构化详情，渲染时接在允许字段后面。
def test_misplaced_field_hints_only_on_closed_objects_and_undeclared_names():
    from agent_py_agent.agent.contracts.tool_input_schema import MISPLACED_FIELD_HINTS_KEY
    from agent_py_agent.agent.tooling.executor import _render_validation_issues
    from agent_py_agent.agent.tooling.input_schema import canonicalize_tool_input_schema

    closed = {"type": "object", "properties": {"a": {"type": "string"}}, "additionalProperties": False}
    hinted = {**closed, MISPLACED_FIELD_HINTS_KEY: {"b": "写到 a"}}
    assert canonicalize_tool_input_schema(hinted)[MISPLACED_FIELD_HINTS_KEY] == {"b": "写到 a"}
    for bad in ({**closed, MISPLACED_FIELD_HINTS_KEY: {"a": "写到 a"}}, {**hinted, "additionalProperties": True},
                {**closed, MISPLACED_FIELD_HINTS_KEY: {"b": " "}}, {**closed, MISPLACED_FIELD_HINTS_KEY: {}}):
        with pytest.raises(ValueError, match=MISPLACED_FIELD_HINTS_KEY):
            canonicalize_tool_input_schema(bad)
    issue = validate_tool_input({"b": 1}, hinted).issues[0]
    assert issue.details == {"allowed_fields": ["a"], "moved_hint": "写到 a"}
    assert _render_validation_issues([issue.to_dict()]) == "$.b: 未声明字段(该工具不接受额外参数)；当前层允许字段: a；写到 a"
