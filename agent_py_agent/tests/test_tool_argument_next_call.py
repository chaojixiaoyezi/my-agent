"""拒绝后从同一授权快照查询精确参数，不回显调用值，也不代为重试。"""
import json

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scoped_tool_schema_detail import _invoke


@pytest.mark.parametrize("owner", [
    pytest.param({}, id="local-main"),
    pytest.param({"my_agent_owner_provider": "feishu", "my_agent_owner_kind": "user",
                  "my_agent_owner_id": "test-tool-caller"}, id="feishu-user"),
])
def test_invalid_calls_offer_authorized_schema_lookup(tmp_path, owner):
    agent = SimpleAgent(AgentConfig(model_backend="echo", execution_mode="local_unmanaged",
                                    my_agent_home=str(tmp_path / "home"), **owner), tmp_path / "ws")
    try:
        snapshot = agent.tools.runtime_snapshot(run_id="recover")
        cases = {
            "read_file": {}, "write_file": {"path": "demo", "mode": "bad-value"},
            "run_command": {"command": ["bad-value"]}, "create_subagents": {},
            "tool_search": {"names": "bad-value"}, "list_files": {"limit": "bad-value"},
            "skill_search": {"action": "bad-value"}, "apply_patch": {"patch": {}},
            "edit_file": {"path": "demo"}, "cancel_subagents": {"run_ids": {}},
        }
        for name, arguments in cases.items():
            refused = _invoke(agent, snapshot, name, arguments, call_id=name)
            assert not refused.handler_executed and refused.effect_outcome == "not_started", (name, refused.output)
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
            denied = _invoke(agent, limited, "read_file", {})
            assert not denied.ok and "schema_request" not in denied.render_for_prompt()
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
            refused = _invoke(agent, snapshot, "read_file", {})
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
            result = _invoke(agent, snapshot, "read_file", {})
            hint = result.metadata["next_action"]
            params, _ = json.JSONDecoder().raw_decode(hint.split("tool_search(", 1)[1])
            page = _invoke(agent, snapshot, "tool_search", params, call_id="page")
            assert page.ok and len(page.output.encode()) <= 1024
        after = _invoke(agent, snapshot, "read_file", {}, call_id="outside")
        assert "schema_request" not in after.render_for_prompt()
    finally:
        agent.tools.close_mcp_clients()
