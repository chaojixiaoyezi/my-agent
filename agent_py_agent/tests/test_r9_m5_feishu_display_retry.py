"""忙锁下保全原始飞书事件，保持一次消息投递和姓名新旧顺序。"""

from __future__ import annotations

import http.client
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.feishu_crypto import FeishuSignParts, compute_signature
from agent_py_agent.agent.adapter.feishu_ws import FeishuWsClient, _install_ws_actor_name_capture
from agent_py_agent.agent.adapter.protocol import FeishuRetryableEventError
from agent_py_agent.agent.capability import persona_pending
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.user_space import identity_store
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.managed_owner_identity import resolve_managed_owner_target
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_feishu_first_contact_lock import event


def _sdk_event(subject, name, message_id, millis):
    packet = event(message_id, user_id=subject)["event"]
    return SimpleNamespace(event=SimpleNamespace(
        sender=SimpleNamespace(sender_type="user", sender_id=SimpleNamespace(open_id=subject), display_name=name),
        message=SimpleNamespace(**dict(packet["message"], create_time=str(millis))),
    ))


def test_concurrent_display_names_and_retried_message_each_survive_once(tmp_path, monkeypatch):
    adapter = FeishuAdapter({"my_agent_home": str(tmp_path), "feishu_session_lock_enabled": False})
    delivered = []
    adapter.on_message(lambda msg: delivered.append(msg.message_id))
    client = FeishuWsClient(app_id="synthetic-app", app_secret="synthetic-secret", on_payload=adapter._handle_feishu_event)
    original_append = identity_store.append_private_jsonl_records_unlocked
    entered, release = Event(), Event()
    first, second = "ou_retry_one", "ou_retry_two"
    first_owner = ensure_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", first))
    second_owner = ensure_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", second))

    def hold_first(path, rows):
        if rows[0]["provider_subject_id"] == first:
            entered.set()
            assert release.wait(6)
        return original_append(path, rows)

    monkeypatch.setattr(identity_store, "append_private_jsonl_records_unlocked", hold_first)
    first_event = _sdk_event(first, "并发甲", "original-one", 100)
    second_event = _sdk_event(second, "并发乙", "original-two", 101)
    with ThreadPoolExecutor(max_workers=1) as worker:
        first_result = worker.submit(client._handle_event, first_event)
        try:
            assert entered.wait(6)
            with pytest.raises(FeishuRetryableEventError, match="FEISHU_IDENTITY_NAME_WRITE_BUSY"):
                client._handle_event(second_event)
            assert delivered == []
        finally:
            release.set()
        first_result.result(timeout=6)

    client._handle_event(second_event)
    client._handle_event(first_event)
    client._handle_event(second_event)
    assert delivered == ["original-one", "original-two"]
    assert resolve_managed_owner_target(tmp_path, "并发甲") == first_owner.owner_id
    assert resolve_managed_owner_target(tmp_path, "并发乙") == second_owner.owner_id

    # 一个旧事件在持锁时被退回。更新的事件先落盘，随后旧事件只投递正文。
    ledger = home_paths(tmp_path).provider_identity_dir / "feishu.jsonl"
    older = _sdk_event(second, "过期姓名", "retry-later", 102)
    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(str).result(timeout=6)
        with locked_json_path(ledger):
            with pytest.raises(FeishuRetryableEventError, match="FEISHU_IDENTITY_NAME_WRITE_BUSY"):
                worker.submit(client._handle_event, older).result(timeout=6)
    client._handle_event(_sdk_event(second, "更新后的姓名", "newer", 103))
    before = ledger.read_bytes()
    client._handle_event(older)
    client._handle_event(older)
    assert delivered == ["original-one", "original-two", "newer", "retry-later"]
    assert ledger.read_bytes() == before
    assert resolve_managed_owner_target(tmp_path, "更新后的姓名") == second_owner.owner_id


def test_exact_signed_webhook_is_retryable_only_before_dispatch(tmp_path):
    encrypt_key = "synthetic-webhook-signature-only"
    adapter = FeishuAdapter({"my_agent_home": str(tmp_path), "feishu_session_lock_enabled": False,
                             "feishu_connection_mode": "webhook", "feishu_encrypt_key": encrypt_key}, callback_port=0)
    actor = "ou_signed_retry"
    received = []
    adapter.on_message(lambda msg: received.append(msg.message_id))
    incoming = event("signed-name-retry", user_id=actor)
    incoming["event"]["sender"]["display_name"] = "签名重投"
    incoming["event"]["message"]["create_time"] = "301"
    body = json.dumps(incoming).encode()
    timestamp, nonce = str(int(time.time())), "isolated-replay"
    signature = compute_signature(FeishuSignParts(timestamp, nonce, encrypt_key, body))
    headers = {"X-Lark-Request-Timestamp": timestamp, "X-Lark-Request-Nonce": nonce,
               "X-Lark-Signature": signature, "Content-Type": "application/json"}
    ledger = home_paths(tmp_path).provider_identity_dir / "feishu.jsonl"

    def post():
        conn = http.client.HTTPConnection("127.0.0.1", adapter._server.server_address[1], timeout=6)
        try:
            conn.request("POST", "/feishu/callback", body, headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    adapter.start()
    try:
        with locked_json_path(ledger):
            status, rejected = post()
            assert status == 503 and rejected["reason_code"] == "FEISHU_IDENTITY_NAME_WRITE_BUSY"
            assert received == [] and not ledger.exists()
        assert post()[0] == 200
        assert post()[0] == 403
        assert received == ["signed-name-retry"]
        assert resolve_managed_owner_target(tmp_path, "签名重投") == f"providers/feishu/users/{actor}"
    finally:
        adapter.stop()


def test_legacy_persona_card_can_be_retried_after_name_write_contention(tmp_path, monkeypatch):
    import lark_oapi

    actor = "ou_persona_retry"
    adapter = FeishuAdapter({"my_agent_home": str(tmp_path), "feishu_session_lock_enabled": False})
    monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: None)
    client = FeishuWsClient(app_id="synthetic-app", app_secret="synthetic-secret", on_payload=adapter._handle_feishu_event)
    responses = []

    def dispatch_card(norm):
        response = adapter._handle_card_action(norm)
        responses.append(response)
        return response

    client.on_card_action = dispatch_card
    dispatcher = lark_oapi.EventDispatcherHandler.builder("", "").register_p2_card_action_trigger(
        client._handle_card_action,
    ).build()
    _install_ws_actor_name_capture(dispatcher)
    token = persona_pending.add(tmp_path, ("feishu", "user", actor), "soul", "合成人设")
    path = home_paths(tmp_path).provider_identity_dir / "feishu.jsonl"

    def click(event_id):
        payload = {
            "schema": "2.0",
            "header": {"event_type": "card.action.trigger", "event_id": event_id, "create_time": "401"},
            "event": {
                "operator": {"open_id": actor, "display_name": "原卡点击者"},
                "action": {"value": {"token": token, "choice": "decline"}},
                "context": {"open_message_id": "om_persona_card", "open_chat_id": "oc_persona_card"},
            },
        }
        return dispatcher._do_without_validation(json.dumps(payload, ensure_ascii=False).encode())

    with ThreadPoolExecutor(max_workers=1) as worker:
        worker.submit(str).result(timeout=6)
        with locked_json_path(path):
            assert worker.submit(click, "first").result(timeout=6).toast.type == "warning"
            assert persona_pending.load(tmp_path, token) is not None
    click("second")
    assert persona_pending.load(tmp_path, token) is None
    click("third")
    assert len(responses) == 2
    assert responses[0]["effect_outcome"] == "not_started"
    assert resolve_managed_owner_target(tmp_path, "原卡点击者") == f"providers/feishu/users/{actor}"
