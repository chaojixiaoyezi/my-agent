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


@pytest.mark.parametrize("name", ("space", "team"))
@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_gateway_returns_a_clear_retirement_reply(name, channel):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        execute_gateway_conversation_control,
    )
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    identity = (OwnerIdentity.local_main() if channel == "chat"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    scope = GatewayControlScope("ou_fixture", channel, "fixture-chat", resolved_owner=identity)
    command = parse_conversation_control(f"/{name} status")
    result = execute_gateway_conversation_control(SimpleNamespace(), None, command, scope)

    assert not result.ok and result.error_code == "COMMAND_REMOVED"
    assert f"/{name} 已移除" in result.message
    assert result.details["side_effect_state"] == "not_started"


@pytest.mark.parametrize("name", ("space", "team"))
def test_cli_retired_command_prints_removed_instead_of_argparse_error(name, tmp_path, capsys):
    from agent_py_agent.cli.parser import main

    config = tmp_path / "config.yaml"
    config.write_text("model_backend: echo\n", encoding="utf-8")
    assert main(["--config", str(config), name, "list", "--all"]) == 2
    captured = capsys.readouterr()
    assert f"my-agent {name} 已移除" in captured.err
    assert "invalid choice" not in captured.err and "usage:" not in captured.err


@pytest.mark.parametrize("recovery", (False, True), ids=("queued", "resumed_turn"))
@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/ou_fixture"))
def test_request_with_retired_space_reports_not_started_unless_it_had_started(owner, recovery):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import request_execution
    from agent_py_agent.agent.gateway_parts.request_binding import _ACTIVE_TURN_RECOVERY_SCHEMA
    from agent_py_agent.agent.gateway_parts.request_space import (
        REQUEST_SPACE_KEY,
        RetiredRequestSpaceError,
    )

    request = {"id": "req-space", "prompt": "继续", REQUEST_SPACE_KEY: {
        "owner_id": owner, "actor_id": "fixture-user", "thread_id": "fixture-thread",
        "space_id": "fixture-space", "revision": 3, "source": "thread"}}
    if recovery:
        request["active_turn_recovery"] = {"schema_version": _ACTIVE_TURN_RECOVERY_SCHEMA, "request_id": "req-space"}
    context = SimpleNamespace(request=request, request_id="req-space")
    with pytest.raises(RetiredRequestSpaceError) as refused:
        request_execution._run_gateway_ask_with_model(context)
    response = {}
    agent = SimpleNamespace(config=SimpleNamespace())
    request_execution._apply_gateway_request_failure(agent, {"request": request, "request_id": "req-space"},
                                                     response, refused.value)
    assert response["error_code"] == "REQUEST_SPACE_RETIRED"
    if recovery:
        assert response["effect_outcome"] == "unknown" and "原效果未确认" in response["user_error"]
    else:
        assert response["effect_outcome"] == "not_started"
        assert "没有执行" in response["user_error"] and "重新发送" in response["user_error"]
