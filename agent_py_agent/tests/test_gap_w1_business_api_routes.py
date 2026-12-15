"""W1 只保留受支持的模型检查往返；已下线的业务动作不能重新注册。"""
from __future__ import annotations

import json

from agent_py_agent.agent.gateway_parts.http_routes import match_gateway_http_route
from agent_py_agent.agent.plugin_host.action_specs import action_specs
from agent_py_agent.tests import test_gap_w1_wire_roundtrip as roundtrip

wire = roundtrip.wire


def test_w1_model_check_calls_the_private_model_once(wire):
    status, _, raw = roundtrip.request(wire, "/api/llm/test", {})
    assert status == 200
    result = json.loads(raw)
    assert result["ok"] is True
    assert result["model"] == "private-alice"
    assert "error" not in result
    assert len(wire[2]) == 1
    assert wire[2][0]["model"] == "private-alice"


def test_retired_w1_business_actions_are_not_registered():
    assert match_gateway_http_route("POST", "/client/business") is None
    registered = action_specs()
    assert registered
    for name in ("llm.gateway.test", "llm_records.list"):
        assert name not in registered
        assert f"business.{name}" not in registered
