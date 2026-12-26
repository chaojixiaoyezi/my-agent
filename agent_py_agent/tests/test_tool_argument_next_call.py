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
