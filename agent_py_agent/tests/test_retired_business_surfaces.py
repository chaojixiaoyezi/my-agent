import pytest

from agent_py_agent.agent.command_catalog import COMMAND_INDEX
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control


@pytest.mark.parametrize("name", ("space", "team"))
def test_retired_slash_is_consumed_without_exposing_a_command(name):
    parsed = parse_conversation_control(f"/{name.upper()} call {{}}")
    assert parsed is not None
    assert parsed.kind == name
    assert parsed.operation == "removed"
    assert name not in COMMAND_INDEX
