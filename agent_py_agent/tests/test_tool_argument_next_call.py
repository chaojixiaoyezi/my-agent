"""字段已可纠正时不排页，仍需查证时只建议读取同一授权快照。"""
import json

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling import schema_detail
from agent_py_agent.agent.tooling.action_policy import ActionPolicy, ActionPolicyRequest
from agent_py_agent.tests._tool_runtime_harness import canonical_test_call
from agent_py_agent.tests.test_scoped_tool_schema_detail import UnfamiliarTool, _invoke

OWNERS = [
    pytest.param({}, id="local-main"),
    pytest.param({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                  "my_agent_owner_id": "test-tool-caller"}, id="feishu-user"),
]


@pytest.mark.parametrize("owner", OWNERS)
def test_only_unresolved_errors_offer_authorized_schema_lookup(tmp_path, owner):
    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), **owner), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="recover")
        cases = [
            ("read_file", {}, "$.path: 必填缺失，期望 string"),
            ("write_file", {"path": "demo", "mode": "bad-value"}, '$.mode: 只能是 "overwrite"、"append"'),
            ("run_command", {"command": ["bad-value"]}, "$.command: 期望 string"),
            ("create_subagents", {}, "$.items: 必填缺失，期望 array"),
            ("tool_search", {"names": "bad-value"}, "$.names: 期望 array"),
            ("list_files", {"limit": "bad-value"}, "$.limit: 期望 integer"),
            ("skill_search", {"action": "bad-value"}, '$.action: 只能是 "search"、"get"'),
            ("apply_patch", {"patch": {}}, "$.patch: 期望 string"),
            ("edit_file", {"path": "demo"}, "$.new_string: 必填缺失，期望 string"),
            ("cancel_subagents", {"run_ids": {}}, "$.run_ids: 期望 array"),
        ]
        for name, arguments, correction in cases:
            refused = _invoke(agent, snapshot, name, arguments, call_id=name)
            assert not refused.handler_executed and refused.effect_outcome == "not_started", (name, refused.output)
            assert correction in refused.output and "bad-value" not in refused.render_for_prompt()
            assert "tool_search(" not in refused.render_for_prompt()
            assert "tool_search(" not in refused.metadata.get("next_action", "")

            mixed = {**arguments, "unknown_field": "bad-value"}
            refused = _invoke(agent, snapshot, name, mixed, call_id=f"mixed-{name}")
            assert not refused.handler_executed and refused.effect_outcome == "not_started"
            assert "bad-value" not in refused.render_for_prompt()
            hint = refused.metadata.get("next_action", "")
            assert "tool_search(" in hint, (name, refused.output, hint)
            params, _ = json.JSONDecoder().raw_decode(hint.split("tool_search(", 1)[1])
            assert params == {"schema_request": {"name": name, "pointer": ""}}
            detail = _invoke(agent, snapshot, "tool_search", params, call_id=f"schema-{name}")
            assert detail.ok, detail.output
            assert json.loads(detail.output)["tool_schema_detail"]["name"] == name

        for allowed in (["read_file"], ["read_file", "tool_search:catalog"]):
            limited = agent.tools.runtime_snapshot(run_id="limited", allowed_tools=allowed)
            denied = _invoke(agent, limited, "read_file", {"unknown_field": "bad-value"})
            assert not denied.ok and "schema_request" not in denied.render_for_prompt()
    finally:
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("owner", OWNERS)
def test_field_corrections_skip_schema_source_and_render(tmp_path, monkeypatch, owner):
    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), **owner), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="count")
        source, render = schema_detail._source_for, schema_detail._render_page
        sources = pages = 0

        def counted_source(snapshot, name):
            nonlocal sources
            sources += 1
            return source(snapshot, name)

        def counted_page(source, node, name, pointer, offset, page_bytes):
            nonlocal pages
            pages += 1
            return render(source, node, name, pointer, offset, page_bytes)

        monkeypatch.setattr(schema_detail, "_source_for", counted_source)
        monkeypatch.setattr(schema_detail, "_render_page", counted_page)
        policy = ActionPolicy()
        request = ActionPolicyRequest(canonical_test_call(snapshot, "read_file", {}), snapshot, tmp_path)
        search = snapshot.runtime("tool_search").handler
        counts = []
        for size in (1000, 10000):
            sources = pages = 0
            for _ in range(size):
                refusal = policy.decide(request)
                assert refusal.reason_codes == ("TOOL_PARAMETER_REQUIRED",)
                assert refusal.evidence["issues"][0]["path"] == "$.path"
            counts.append((sources, pages))
            sources = pages = 0
            for _ in range(size):
                result = search._execute_snapshot({"query": " "}, snapshot)
                assert not result.ok and "query 必须是非空字符串" in result.output
            counts.append((sources, pages))
        assert counts == [(0, 0)] * 4, counts

        for i, (args, correction) in enumerate([
            ({"schema_request": {}}, "$.schema_request.name: 必填缺失，期望 string"),
            ({"pointer": ""}, "请移至 $.schema_request.pointer，类型 string"),
            ({"limit": 0}, "数值必须 >= 1"),
            ({"names": [""]}, "字符串至少 1 个字符"),
            ({"query": " "}, "query 必须是非空字符串"),
            ({"names": [" "]}, "非空工具名列表"),
        ]):
            error = _invoke(agent, snapshot, "tool_search", args, call_id=f"field-{i}")
            assert error.effect_outcome == "not_started" and correction in error.output
            assert "tool_search(" not in error.render_for_prompt() and not error.metadata.get("next_action")
        assert (sources, pages) == (0, 0)
        unresolved = _invoke(agent, snapshot, "tool_search", {}, call_id="choose")
        assert "schema_request" in unresolved.metadata["next_action"] and (sources, pages) == (1, 1)
    finally:
        agent.tools.close_mcp_clients()


def test_unshown_constraints_still_offer_a_readable_page(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home")), tmp_path / "ws")
    try:
        required = {f"field{i}": {"type": "string"} for i in range(5)}
        tool = UnfamiliarTool({"type": "object", "required": list(required), "additionalProperties": False,
            "properties": {**required, "mode": {"type": "integer", "enum": list(range(13))},
                           "unit": {"type": "string", "enum": ["甲" * 64]},
                           "size": {"type": "integer", "minimum": 2 ** 256}}})
        agent.tools.register(tool)
        name = tool.model_spec.name
        snapshot = agent.tools.runtime_snapshot(run_id="incomplete", allowed_tools=[name, "tool_search"])
        complete = dict.fromkeys(required, "ok")
        for i, args in enumerate([{}, {**complete, "mode": 99}, {**complete, "unit": "?"}, {**complete, "size": 0}]):
            refused = _invoke(agent, snapshot, name, args, call_id=f"incomplete-{i}")
            assert not refused.handler_executed and "schema_request" in refused.metadata.get("next_action", "")
        shown = _invoke(agent, snapshot, name, {"field4": "ok"}, call_id="shown")
        assert "$.field3" in shown.output and "schema_request" not in shown.render_for_prompt()
        assert tool.executions == 0
    finally:
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("scoped", [False, True])
def test_small_preview_keeps_only_the_field_error(tmp_path, scoped):
    from contextlib import nullcontext

    from agent_py_agent.agent.backends.native_schema_presentation import NativeSchemaPresentation
    from agent_py_agent.agent.tooling.schema_detail import schema_presentation_scope

    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"),
                                    tool_output_preview_chars=4000 if scoped else 800), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="small")
        scope = schema_presentation_scope(snapshot, NativeSchemaPresentation(page_bytes=0)) if scoped else nullcontext()
        with scope:
            refused = _invoke(agent, snapshot, "read_file", {"unknown_field": "bad-value"})
            page = _invoke(agent, snapshot, "tool_search", {"schema_request": {"name": "read_file", "pointer": ""}},
                           call_id="page")
        assert not page.ok and "预算不足" in page.output
        assert not refused.ok and not refused.handler_executed and "path" in refused.render_for_prompt()
        assert "schema_request" not in refused.render_for_prompt()
        assert "tool_search(" not in refused.metadata.get("next_action", "")
    finally:
        agent.tools.close_mcp_clients()


def test_discovery_correction_uses_the_same_small_preview(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), tool_output_externalize_min_chars=1024),
                        tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="externalize")
        result = _invoke(agent, snapshot, "tool_search", {})
        assert not result.ok and "query" in result.output
        assert "schema_request" not in result.render_for_prompt()
        assert not result.metadata.get("next_action")
    finally:
        agent.tools.close_mcp_clients()


def test_frozen_readable_page_takes_precedence_over_smaller_live_budget(tmp_path):
    from agent_py_agent.agent.backends.native_schema_presentation import NativeSchemaPresentation
    from agent_py_agent.agent.tooling.schema_detail import schema_presentation_scope

    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), tool_output_preview_chars=800), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="frozen")
        with schema_presentation_scope(snapshot, NativeSchemaPresentation(page_bytes=1024)):
            arguments = {"unknown_field": "bad-value"}
            result = _invoke(agent, snapshot, "read_file", arguments)
            hint = result.metadata["next_action"]
            params, _ = json.JSONDecoder().raw_decode(hint.split("tool_search(", 1)[1])
            page = _invoke(agent, snapshot, "tool_search", params, call_id="page")
            assert page.ok and len(page.output.encode()) <= 1024
        after = _invoke(agent, snapshot, "read_file", arguments, call_id="outside")
        assert "schema_request" not in after.render_for_prompt()
    finally:
        agent.tools.close_mcp_clients()
