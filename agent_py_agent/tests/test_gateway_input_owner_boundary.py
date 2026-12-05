"""重放保留首次受理的宿主 owner；HTTP客户端字段不成为宿主身份。"""
from dataclasses import asdict

from agent_py_agent.agent.conversation.control_commands import ConversationControlCommand
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    _append_control_guidance,
    active_turn_guidance_dedupe_key,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    _replay_request_payload,
    read_gateway_input_receipt,
)
from agent_py_agent.agent.gateway_parts.request_owner_binding import (
    REQUEST_OWNER_KEY,
    frozen_request_owner,
)
from agent_py_agent.agent.user_space import admin_channel_identity as identities
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_http_prepare_boundary import (
    _body,
    _submit,
)
from agent_py_agent.tests.test_gateway_http_prepare_boundary import server as server


def test_http_discards_client_top_level_host_owner_and_other_route_identity(server):
    body = _body()
    body[REQUEST_OWNER_KEY] = asdict(OwnerIdentity.local_main())
    body.update(owner_id="local/main", route={"worker": "C"}, user_id="other-client",
                gateway_admin_binding_version="client-owned")
    (status, _), request_id = _submit(
        server, body, user_id="fixture-user", channel="feishu", authenticated=True
    )
    assert status == 202
    prepared = read_gateway_input_receipt(server.paths, request_id).prepared_request
    assert frozen_request_owner(prepared) == OwnerIdentity.provider_user("feishu", "fixture-user")
    assert prepared["metadata"]["user_id"] == "fixture-user"
    assert "route" not in prepared
    assert prepared["owner_id"] != "local/main"


def test_http_metadata_host_owner_claim_is_only_a_conflict_assertion_not_authority(server):
    body = _body()
    body["metadata"][REQUEST_OWNER_KEY] = asdict(OwnerIdentity.local_main())
    (status, payload), request_id = _submit(server, body, user_id="fixture-user", channel="feishu")
    # H17C-02：断言与认证解析不一致是确定的输入拒绝（409），不是会让渠道无限重试、堵住会话队头的 503。
    assert status == 409 and payload["error_code"] == "GATEWAY_REQUEST_OWNER_CHANGED"
    assert payload["effect_outcome"] == "not_started" and payload["error"]["retryable"] is False
    assert read_gateway_input_receipt(server.paths, request_id) is None
    assert not list(server.paths.inbox.glob("*.json"))


def test_steer_replay_preserves_original_owner_after_binding_changes(tmp_path):
    original_owner = OwnerIdentity.local_main()
    identities.bind_admin_channel_identity(tmp_path, "feishu", "fixture-user", now=1.0)
    old_version = identities.read_admin_channel_identity_snapshot(tmp_path).version
    store = ConversationStore(tmp_path / "guidance")
    thread = store.threads.get_or_create({"canonical_user_id": "fixture-user"})
    scope = GatewayControlScope(user_id="fixture-user", channel="feishu", conversation_id="fixture-room",
        metadata={"message_id": "guidance-owner"}, resolved_owner=original_owner)
    _append_control_guidance(store, "request", "old-turn", ConversationControlCommand("steer", "合成补充"),
        scope, thread.thread_id, "old-turn")
    receipt = store.guidance.receipt(active_turn_guidance_dedupe_key(scope))
    identities.remove_admin_channel_identity(tmp_path, "feishu", "fixture-user")
    current_version = identities.read_admin_channel_identity_snapshot(tmp_path).version
    assert current_version != old_version
    payload = _replay_request_payload(receipt, "first-steer-replay", "first-steer-digest")
    assert frozen_request_owner(payload) == original_owner
    assert payload["metadata"][REQUEST_OWNER_KEY] == asdict(original_owner)
