"""默认 TUI 风格的旧端投影、用户注入边界与 outbox 重放。"""
import json

import pytest

from agent_py_agent.agent.conversation.chat_style import CHAT_RESPONSE_STYLE_INJECT as STYLE
from agent_py_agent.agent.gateway_parts.http_handlers import _http_idempotent_request_identity
from agent_py_agent.agent.gateway_parts.input_target_observation import active_text_options_match
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.gateway_parts.request_context import GatewayConversationContext
from agent_py_agent.agent.gateway_parts.request_prompt import gateway_injections
from agent_py_agent.cli.chat_parts.tui_input_delivery import TuiActiveInputOutboxEntry


def _digest(options_payload):
    return _http_idempotent_request_identity(
        {**options_payload, "conversation_id": "c", "metadata": {"message_id": "m"}},
        goal="follow up", user_id="owner", channel="cli",
    )


@pytest.mark.parametrize("explicit", [(), ("user rule",), (STYLE,), (STYLE, "user rule")])
def test_style_projection_preserves_order_and_duplicate_user_text(explicit):
    options = GatewayAskExecutionOptions(inject=explicit, cli_chat_style=True)
    wire = options.to_payload()
    assert wire["inject"] == [*explicit, STYLE]
    assert GatewayAskExecutionOptions.from_payload(wire) == options
    assert gateway_injections(wire, GatewayConversationContext()) == [*explicit, STYLE]
    assert active_text_options_match({"kind": "ask", **wire}) is (not explicit)


def test_unmarked_outbox_replays_literal_style_with_original_digest():
    wire = GatewayAskExecutionOptions(inject=(STYLE,)).to_payload()
    assert "cli_chat_style" not in wire["client_capabilities"]
    row = {"message_id": "m", "expected_turn_id": "turn", "text": "follow up", "execution_options": wire}
    restored = TuiActiveInputOutboxEntry.from_dict(json.loads(json.dumps(row)))
    replay = restored.to_dict()["execution_options"]
    assert replay == wire and _digest(replay) == _digest(wire)
    assert not active_text_options_match({"kind": "ask", **replay})
    assert _digest(replay) != _digest(GatewayAskExecutionOptions(cli_chat_style=True).to_payload())


@pytest.mark.parametrize(("marker", "raw"), [(True, []), (True, ["user rule"]), ("true", [STYLE]), (1, [])])
def test_mismatched_or_nonboolean_marker_stays_unsteerable_after_normalization(marker, raw):
    wire = {"inject": raw, "client_capabilities": {"cli_chat_style": marker}}
    for _ in range(2):
        options = GatewayAskExecutionOptions.from_payload(wire)
        assert not options.cli_chat_style_projection_valid
        assert options.inject == tuple(raw)
        wire = options.to_payload()
        assert gateway_injections(wire, GatewayConversationContext()) == raw
        assert not active_text_options_match({"kind": "ask", **wire})
