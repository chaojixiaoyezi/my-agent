"""仅在各自临时目录结算停止后的补充输入；不启动服务或调用模型。"""
from dataclasses import asdict

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    frozen_request_owner,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


@pytest.mark.parametrize("channel,owner", [
    pytest.param("tui", OwnerIdentity.local_main(), id="tui"),
    pytest.param("feishu", OwnerIdentity.provider_user("feishu", "ou_fixture"), id="feishu"),
    pytest.param("local", OwnerIdentity.local_user("fixture"), id="registered"),
])
@pytest.mark.parametrize("consumed", [False, True], ids=["pending", "consumed"])
def test_stop_settles_own_ordinary_input_once(tmp_path, channel, owner, consumed):
    home = resolve_owner_home(tmp_path, owner)
    store = ConversationStore(home.home_dir / "conversations")
    paths = gateway_paths_from_root(tmp_path / "gateway")
    turn, thread, key = "fixture-turn", "fixture-thread", "fixture-guidance"
    request_id, identity = http_input_identity(user_id=owner.owner_id, channel=channel,
                                              conversation_id="fixture-chat", message_id="fixture-message")
    prepared = {
        "id": request_id, "request_id": request_id, "kind": "ask", "goal": "补充示例",
        "user_id": owner.owner_id, "owner_id": home.owner_id, REQUEST_OWNER_KEY: asdict(owner),
        "conversation": {"channel": channel, "channel_conversation_id": identity["conversation_id"],
                         "channel_user_id": owner.owner_id, "canonical_user_id": owner.owner_id, "thread_id": thread},
        "metadata": {**identity, "client_input_digest": "fixture-digest"},
    }
    with delivery.gateway_input_transition(paths, request_id):
        receipt, created = delivery.load_or_prepare_gateway_input_locked(
            paths, request_id=request_id, client_input_digest="fixture-digest", client_message_id=identity["message_id"],
            guidance_dedupe_key=key, prepared_request=prepared)
        assert created and receipt.state == "pending"
        entry = store.guidance.append_once({
            "message": prepared["goal"], "sender": owner.owner_id, "target_type": "request",
            "target_id": turn, "priority": "high", "delivery": "current_request",
            "metadata": {"expected_turn_id": turn, "gateway_input_request_id": request_id,
                         "channel_message_id": identity["message_id"]},
        }, dedupe_key=key)
        delivery.bind_gateway_input_active_locked(paths, receipt, target_turn_id=turn, guidance_dedupe_key=key)

    if consumed:
        assert store.guidance.claim_for_turn(entry, expected_turn_id=turn, attempt_id="fixture-attempt")
        submitted = store.guidance.submissions.mark_submitted(
            turn, [entry], attempt_id="fixture-attempt", provider_call_id="fixture-call")
        assert submitted == (entry.guidance_id,)
        assert store.guidance.acknowledgements.consume_submitted(
            turn, [entry], provider_call_id="fixture-call") == submitted

    for _ in range(2):
        summary = delivery.settle_gateway_inputs_for_turn(paths, target_turn_id=turn, conversation_store=store)
        assert not summary["errors"] and not summary["terminal_unknown"]
        settled = delivery.read_gateway_input_receipt(paths, request_id)
        assert settled.state == ("consumed" if consumed else "queued")
        assert settled.target_turn_id == turn and frozen_request_owner(settled.prepared_request) == owner
        pending = list(paths.inbox.glob("*.json"))
        if consumed:
            assert not pending
        else:
            assert pending == [paths.inbox / f"{request_id}.json"]
            queued = read_json_file(pending[0])
            assert queued["id"] == request_id and queued["conversation"]["thread_id"] == thread
            assert frozen_request_owner(queued) == owner and queued["goal"] == prepared["goal"]
