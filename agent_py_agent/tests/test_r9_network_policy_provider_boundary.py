"""验证工具出站设置与飞书入站及宿主模型运输各有自己的权限边界。"""
from __future__ import annotations

import json

from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.network_egress_admin import update_owner_network
from agent_py_agent.agent.user_space.owner_policy import read_owner_network_permissions
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import (
    _OWNER_A_MODEL,
    _REPLY,
    _agent,
    _provider,
    _serve_gateway,
)


def test_owner_command_network_policy_keeps_feishu_and_model_transport(tmp_path):
    with _provider(tmp_path) as (base, upstream):
        agent = _agent(tmp_path, base)
        root = agent.home_paths.root
        owner_id = ensure_owner_home(root, OwnerIdentity.provider_user("feishu", "wire-a")).owner_id
        upstream.allow_followup.set()
        upstream.fixture_ready()
        with _serve_gateway(agent, tmp_path) as gateway:
            manager = ChannelManager(gateway_port=gateway.port, delivery_state_dir=tmp_path / "deliveries")
            manager._reply_poll_client.credentials = GatewayClientCredentials(root)
            adapter = FeishuAdapter({"feishu_session_lock_enabled": False, "my_agent_home": str(root)})
            receipts = []

            def submit(message):
                submission = manager._submit_gateway_ask(message)
                receipts.append(submission)
                return submission.ok and bool(submission.request_id)

            adapter.on_message(submit)
            for index, enabled in enumerate((True, False)):
                current, _ = read_owner_network_permissions(root, owner_id)
                update_owner_network(root, {
                    "owner_id": owner_id,
                    "expected_sha256": current.digest,
                    "enabled": enabled,
                    "egress": {"mode": "allowlist", "allow": ["10.9.0.0/16:9200"]} if enabled else None,
                }, actor_owner_id="local/main")
                prompt = f"network-policy-fixture-{index}"
                inbound = {
                    "sender": {"sender_id": {"open_id": "wire-a"}, "sender_type": "user"},
                    "message": {"message_id": f"r9-message-{index}", "chat_id": "r9-private-chat",
                                "chat_type": "p2p", "message_type": "text",
                                "content": json.dumps({"text": prompt})},
                }
                assert adapter._handle_feishu_event({"event": inbound}).status == "accepted"
                submission = receipts[-1]
                assert submission.status == "queued" and submission.request_id
                terminal = gateway.wait_result("wire-a", submission.request_id, seconds=20)
                assert terminal["status"] == "done" and _REPLY in terminal["response"]
                assert any(payload["model"] == _OWNER_A_MODEL and prompt in json.dumps(payload["messages"])
                           for _, payload in upstream.prompts)
            assert len({r.request_id for r in receipts}) == 2
