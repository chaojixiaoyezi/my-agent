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


@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/ou_fixture"))
def test_request_history_reads_an_old_space_snapshot_without_changing_it(owner):
    from agent_py_agent.agent.gateway_parts.request_space import (
        REQUEST_SPACE_KEY,
        read_legacy_request_space,
    )

    snapshot = {"owner_id": owner, "actor_id": "fixture-user", "thread_id": "fixture-thread",
                "space_id": "fixture-space", "revision": 3, "source": "thread"}
    route = {"space_id": "fixture-space", "target_agent_id": "fixture-agent", "mode": "delegated"}
    request = {REQUEST_SPACE_KEY: snapshot, "host_im_dispatch.v1": route}
    read = read_legacy_request_space(request, owner_id=owner, thread_id="fixture-thread", actor_id="fixture-user")
    assert read == snapshot and read is not snapshot
    assert request["host_im_dispatch.v1"] == route
    with pytest.raises(ValueError):
        read_legacy_request_space(request, owner_id="other", thread_id="fixture-thread", actor_id="fixture-user")
