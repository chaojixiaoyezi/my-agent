"""Gateway 原生 /status 回执在 TUI 控制账本中只完成一次。"""

import json
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.cli.chat_parts.tui_actions import _ensure_control_operation_reconciler
from agent_py_agent.cli.chat_parts.tui_control_delivery import TuiControlOperationEntry
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.tests.test_conveyor_m21_turn_stop import gateway as gateway


@pytest.mark.parametrize("available", [True, False])
def test_gateway_status_roundtrip_shows_reply_and_retires_tui_outbox(gateway, monkeypatch, available):
    agent, paths, server = gateway
    session_id = "stage12-status-outbox"
    agent.conversation_store.threads.get_or_create({
        "channel": "chat", "channel_conversation_id": session_id,
        "channel_user_id": "local-agent", "canonical_user_id": "local-agent",
        "owner_id": agent.home_paths.owner_id, "owner_home": str(agent.home_paths.owner_home_dir),
    })
    config = SimpleNamespace(gateway_port=server.server.server_address[1])
    client = GatewayChatClientAgent(None, config, agent.root, [agent.root], agent.home_paths)
    runtime = TuiRuntime(session_id)
    stop = Event()
    stop.set()  # 手动推进真实对账器一次，确定性检查本次 POST 的持久状态。
    params = SimpleNamespace(agent=client, tui_runtime=runtime, paths=paths, current_session_id=session_id,
                             use_gateway=True, stop_event=stop)
    reconciler = _ensure_control_operation_reconciler(params)
    entry = TuiControlOperationEntry(message_id="control-status-once", command_text="/status", command_kind="status")
    receipts = []
    send = client.post_gateway_json

    def observe(path, payload, *, timeout):
        result = send(path, payload, timeout=timeout)
        receipts.append((*result, path, payload["metadata"]["message_id"]))
        return result

    monkeypatch.setattr(client, "post_gateway_json", observe)
    if not available:
        monkeypatch.setattr(agent, "config", None)
    reconciler.enqueue(entry)
    reconciler._reconcile_one(entry)

    [(code, result, path, message_id)] = receipts
    assert (code, path, message_id) == (200, "/control", entry.message_id)
    assert "control_state" not in result and "operation_id" not in result
    assert result["ok"] is available, result
    if available:
        assert result["delivery_status"] == "accepted"
        assert "用户身份：管理员" in result["message"]
    else:
        assert result["error_code"] == "CONVERSATION_STATUS_HOST_UNAVAILABLE"
    blocks = runtime.store.snapshot().stable_blocks
    assert [block.text for block in blocks if block.kind == "system_message"] == [result["message"]]
    assert json.loads(reconciler.path.read_text(encoding="utf-8"))["entries"] == {}
