"""已完成控制的规范回执到达原通道一次，未确认交付保留。"""
from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import MagicMock

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayControlReceiptResult,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    GatewayReplyReceiptCallbacks,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.manager import (
    ChannelManager,
    GatewayAskSubmission,
    _control_submission_needs_watcher,
    _validate_control_receipt_submission,
)
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_adapter_manager import ProviderIdempotentDummyAdapter

pytestmark = pytest.mark.usefixtures("gateway_client_credential")


def completed_case(tmp_path, text, *, enabled=True):
    workspace = tmp_path / "workspace"
    (workspace / "config").mkdir(parents=True)
    (workspace / "config" / "capability_config.yaml").write_text(
        f"im_model_cards_enabled: false\nim_task_delegation_enabled: {str(enabled).lower()}\n",
        encoding="utf-8",
    )
    agent = SimpleAgent(AgentConfig(
        model_backend="echo", enable_subagents=True,
        gateway_per_user_owner_scoping=True,
        my_agent_owner_provider="feishu", my_agent_owner_kind="group",
        my_agent_owner_id="oc_group",
    ), workspace)
    scope = GatewayControlScope(
        user_id="ou_actor", channel="feishu", conversation_id="oc_group",
        metadata={"message_id": "om_control", "channel_chat_type": "group",
                  "channel_chat_id": "oc_group"},
    )
    command = parse_conversation_control(text, reject_unknown_slash=True)
    assert command is not None and command.valid
    paths = gateway_paths(agent)
    receipt = ops.execute_gateway_control_operation(agent, paths, command, scope, command_text=text)
    actual = ops.read_gateway_control_operation(paths, receipt.operation_id, read_only=True)
    assert actual.operation_id == receipt.operation_id
    assert actual.state == receipt.state == "completed" and actual.result
    assert actual.result["kind"] == receipt.result["kind"]
    assert actual.result["ok"] is receipt.result["ok"]
    return actual


def delivery_case(tmp_path, monkeypatch, receipt):
    manager = ChannelManager(delivery_state_dir=tmp_path / "delivery")
    attempts, messages = [], {}
    adapter = ProviderIdempotentDummyAdapter(messages, attempts)
    adapter.adapter_name = "feishu"
    manager.register_adapter(adapter)
    current = [receipt]
    seen = []

    def open_request(request, *, timeout):
        assert timeout == 5
        assert request.full_url.endswith("/control-status/" + receipt.operation_id)
        assert request.get_header("X-user-id") == receipt.user_id
        assert request.get_header("X-channel") == receipt.channel
        seen.append(request.full_url)
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps(
            ops.gateway_control_operation_status_payload(current[0])
        ).encode()
        return response

    monkeypatch.setattr("agent_py_agent.agent.adapter.manager.open_authenticated_request", open_request)
    pending = PendingGatewayReply(
        request_id=receipt.expected_turn_id, operation_id=receipt.operation_id,
        receipt_id=receipt.operation_id, control_kind=receipt.command_kind,
        channel=receipt.channel, user_id=receipt.user_id,
        message_id=receipt.client_message_id, conversation_id=receipt.conversation_id,
        channel_chat_type=receipt.channel_chat_type, channel_chat_id=receipt.channel_chat_id,
        watch_kind="control_receipt", progress_handle="control-placeholder",
    )
    manager._reply_delivery.enqueue(pending)
    return manager._reply_delivery, pending, current, attempts, messages, seen


@pytest.mark.parametrize("text,expected_ok,enabled", [
    ("/route true", True, True), ("/route status", True, True),
    ("/delegate enable", False, False), ("/help", True, True),
    ("/status", True, True), ("/schedule", True, True),
    ("/schedule missing-id", False, True), ("/model", True, True),
    ("/model missing-profile", False, True), ("/group show", True, True),
    ("/group invalid", False, True), ("/stop", False, True),
])
def test_real_completed_control_reaches_provider_once(tmp_path, monkeypatch, text, expected_ok, enabled):
    receipt = completed_case(tmp_path, text, enabled=enabled)
    assert receipt.result["ok"] is expected_ok
    assert "delivery_status" not in receipt.result
    payload = ops.gateway_control_operation_status_payload(receipt)
    assert payload["delivery_status"] == "accepted"
    assert payload["ok"] is expected_ok
    assert payload["operation_id"] == receipt.operation_id
    assert payload["receipt_id"] == receipt.operation_id
    worker, pending, _current, attempts, messages, seen = delivery_case(tmp_path, monkeypatch, receipt)
    assert worker.run_once() == 1
    assert seen and worker.store.pending() == []
    terminal = worker.store.terminal_receipt(receipt.operation_id)
    assert terminal["disposition"] == "sent"
    assert len(attempts) == len(messages) == 1
    # 原通道会脱敏当前群身份；完整相等检查必须使用该已有公开投影。
    from agent_py_agent.agent.conversation.channels import (
        DeliveryContext,
        redact_delivery_context_identifiers,
    )
    expected = redact_delivery_context_identifiers(receipt.result["message"], DeliveryContext(
        channel=receipt.channel, target=receipt.user_id, conversation_id=receipt.conversation_id,
    ))
    assert next(iter(messages.values()))[1] == expected
    worker.enqueue(pending)
    assert worker.run_once() == 0 and len(attempts) == 1


@pytest.mark.parametrize("value", ["", None, "invalid", "unknown", "accepted", "rejected"])
def test_explicit_delivery_value_is_never_normalized(tmp_path, value):
    original = completed_case(tmp_path, "/help")
    receipt = replace(original, result={**original.result, "delivery_status": value})
    assert ops.gateway_control_operation_status_payload(receipt)["delivery_status"] == value
    assert receipt.result["delivery_status"] == value


@pytest.mark.parametrize("kind,state,result", [
    ("steer", "completed", {"kind": "steer", "ok": True, "message": "合成回执", "request_id": ""}),
    ("help", "completed", {}), ("help", "terminal_unknown", {}),
    ("help", "prepared", {}), ("help", "claimed", {}), ("help", "executing", {}),
])
def test_unsettled_or_missing_result_does_not_gain_acceptance(tmp_path, kind, state, result):
    original = completed_case(tmp_path, "/help")
    payload = ops.gateway_control_operation_status_payload(replace(
        original, command_kind=kind, state=state, result=result,
    ))
    assert payload.get("delivery_status") != "accepted"


@pytest.mark.parametrize("value,disposition", [("", "quarantined"), (None, "quarantined"),
    ("invalid", "quarantined"), ("unknown", "unknown")])
def test_explicit_unsafe_result_never_crosses_provider(tmp_path, monkeypatch, value, disposition):
    receipt = completed_case(tmp_path, "/help")
    receipt = replace(receipt, result={**receipt.result, "delivery_status": value})
    worker, _pending, _current, attempts, _messages, _seen = delivery_case(tmp_path, monkeypatch, receipt)
    assert worker.run_once() == 0 and attempts == []
    terminal = worker.store.terminal_receipt(receipt.operation_id)
    assert terminal["disposition"] == disposition and worker.store.pending() == []


@pytest.mark.parametrize("field,value", [("operation_id", "other-operation"),
    ("receipt_id", "other-receipt"), ("request_id", "other-target"), ("kind", "stop")])
def test_projection_identity_conflict_is_not_authorized(tmp_path, monkeypatch, field, value):
    receipt = completed_case(tmp_path, "/help")
    if field == "request_id":
        receipt = replace(receipt, expected_turn_id="original-target",
                          result={**receipt.result, "request_id": "original-target"})
    payload = ops.gateway_control_operation_status_payload(receipt)
    worker, _pending, _current, attempts, _messages, _seen = delivery_case(tmp_path, monkeypatch, receipt)
    monkeypatch.setattr(ops, "gateway_control_operation_status_payload", lambda _: {**payload, field: value})
    assert worker.run_once() == 0 and attempts == []
    assert worker.store.terminal_receipt(receipt.operation_id)["disposition"] == "quarantined"


@pytest.mark.parametrize("state", ["prepared", "claimed", "executing", "completed", "terminal_unknown"])
def test_all_canonical_control_states_have_matching_adapter_schema(state):
    result = GatewayControlReceiptResult(control_state=state)
    assert result.control_state == state
    submission = GatewayAskSubmission(request_id="", operation_id="op-original", receipt_id="op-original",
                                      control_state=state)
    _validate_control_receipt_submission(submission)
    assert _control_submission_needs_watcher(submission) is (state != "completed")


def test_claimed_never_sends_even_with_inconsistent_terminal_delivery_value():
    store, sent = GatewayReplyDeliveryStore(None), []
    worker = GatewayReplyDeliveryWorker(store, poll_response=lambda _: pytest.fail("wrong result route"),
        deliver_response=lambda record, text: sent.append((record, text)) is None,
        receipt_callbacks=GatewayReplyReceiptCallbacks(poll_control=lambda _: GatewayControlReceiptResult(
            control_state="claimed", delivery_status="accepted", message="合成矛盾状态")))
    pending = PendingGatewayReply(request_id="", operation_id="op-original", receipt_id="op-original",
        control_kind="help", channel="feishu", user_id="ou_actor", message_id="om_control",
        conversation_id="oc_group", watch_kind="control_receipt")
    worker.enqueue(pending)
    assert worker.run_once() == 0 and sent == []
    assert store.terminal_receipt(pending.operation_id) is None and len(store.pending()) == 1


@pytest.mark.parametrize("kind,recover", [("stop", False), ("stop", True), ("steer", False)])
def test_failed_control_reads_expire_only_unconfirmed_stops(tmp_path, monkeypatch, kind, recover):
    import time
    from io import BytesIO
    from urllib.error import HTTPError

    from agent_py_agent.agent.gateway_parts.stop_convergence import (
        STOP_CONVERGENCE_DEADLINE_SECONDS,
    )

    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    delivered = []
    manager = ChannelManager(gateway_port=18123, delivery_state_dir=tmp_path / "delivery")
    worker = manager._reply_delivery
    worker._deliver_response = lambda row, text: delivered.append((row.stable_id, text)) or True
    pending = PendingGatewayReply(
        request_id="turn", operation_id="operation", receipt_id="operation", control_kind=kind,
        channel="feishu", user_id="actor", message_id="incoming", conversation_id="conversation",
        watch_kind="control_receipt", created_at=now[0],
    )
    worker.enqueue(pending)

    def poll(request, *, timeout):
        assert request.full_url.endswith("/control-status/operation")
        if recover and now[0] >= pending.created_at + STOP_CONVERGENCE_DEADLINE_SECONDS:
            response = MagicMock()
            response.__enter__.return_value = response
            response.read.return_value = json.dumps({
                "operation_id": "operation", "receipt_id": "operation", "kind": "stop", "request_id": "turn",
                "control_state": "completed", "delivery_status": "rejected", "message": "目标已经结束。",
            }).encode()
            return response
        raise HTTPError(request.full_url, 503, "busy", {}, BytesIO(b'{"error_code":"CONTROL_OPERATION_RECEIPT_CORRUPT"}'))

    monkeypatch.setattr("agent_py_agent.agent.adapter.manager.open_authenticated_request", poll)
    now[0] += STOP_CONVERGENCE_DEADLINE_SECONDS - 1
    assert worker.run_once() == 0 and not delivered and worker.store.pending()
    now[0] += 1
    if kind == "steer":
        assert worker.run_once() == 0 and not delivered and worker.store.pending()
        return
    assert worker.run_once() == 1 and worker.run_once() == 0
    assert not worker.store.pending()
    (identity, text), = delivered
    assert identity == pending.stable_id
    if recover:
        assert text == "目标已经结束。"
    else:
        assert "停止回执在期限内无法读取" in text and "再决定是否重新停止" in text
