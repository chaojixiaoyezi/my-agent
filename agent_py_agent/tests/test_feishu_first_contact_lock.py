"""首次私聊未设置密码时，连续消息不能越过原飞书入站门；设置后沿原队列恢复。"""
from __future__ import annotations

import json
import time
from types import SimpleNamespace

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.settings.config import AgentConfig


# LLM: 普通人类样本显式声明官方sender_type=user；缺失/机器人不能由fixture暗补成人，正文不授予角色或解除锁。
# 函数用途: 构造一个普通用户的新私聊消息，让实际入口完成归一化和锁门判定。
def event(message_id: str, *, user_id: str = "ou_new_user", chat_type: str = "p2p"):
    return {"event": {"sender": {"sender_id": {"open_id": user_id}, "sender_type": "user"}, "message": {
        "message_id": message_id, "chat_type": chat_type, "chat_id": "oc_test_private",
        "message_type": "text", "content": json.dumps({"text": "请计算 12 加 13"})}}}


def durable_ingress(adapter, root, *, config=None):
    manager = ChannelManager(delivery_state_dir=root / "delivery")
    manager._inbound_media_agent = SimpleNamespace(config=config if config is not None else AgentConfig(), home_paths=SimpleNamespace(root=root))
    manager.register_adapter(adapter)
    return manager, manager._delivery_worker.store


def pending_ids(store):
    return [
        row.provider_message_id
        for row in store.pending_auth("feishu", "ou_new_user", limit=20)
    ]


def capture_password_cards(monkeypatch):
    cards = []

    def send(_adapter, recipient, card, **_kwargs):
        assert recipient == "ou_new_user"
        receipt = {"message_id": f"om_setup_{len(cards)}", "chat_id": "oc_test_private"}
        cards.append((card, receipt))
        return receipt

    monkeypatch.setattr(feishu, "_send_feishu_control_card", send)
    return cards


def test_repeated_messages_without_setting_password_never_dispatch(tmp_path, monkeypatch):
    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path)})
    _, store = durable_ingress(adapter, tmp_path)
    delivered = []
    adapter.on_message(delivered.append)
    cards = capture_password_cards(monkeypatch)
    for index in range(5):
        assert adapter._handle_feishu_event(event(f"new-{index}")).status == "accepted"
    assert not adapter._unlock.store.has_password("ou_new_user")
    assert delivered == [] and store.due(time.time()) == []
    assert len(cards) == 1
    assert pending_ids(store) == [f"new-{index}" for index in range(5)]
    assert all(not row.owner_id for row in store.records())


def submit(adapter, card, *, password="Abcd1234", operator="ou_new_user"):
    form = next(element for element in card[0]["elements"] if element["tag"] == "form")
    button = next(element for element in form["elements"] if element.get("action_type") == "form_submit")
    return adapter._handle_card_action({
        "value": button["value"],
        "form_value": {"pwd": password, "login_username": "new-user"},
        "operator_open_id": operator,
        **card[1],
    })


def test_invalid_setup_and_foreign_operator_never_dispatch(tmp_path, monkeypatch):
    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path)})
    _, store = durable_ingress(adapter, tmp_path)
    delivered = []
    adapter.on_message(delivered.append)
    cards = capture_password_cards(monkeypatch)
    assert adapter._handle_feishu_event(event("new-input")).status == "accepted"
    for response in [
        submit(adapter, cards[0], password="bad"),
        submit(adapter, cards[0], operator="ou_someone_else"),
    ]:
        assert response["toast"]["type"] == "error"
    assert not adapter._unlock.store.has_password("ou_new_user")
    assert delivered == [] and store.due(time.time()) == []
    assert pending_ids(store) == ["new-input"]


def test_successful_setup_resumes_original_messages_once(tmp_path, monkeypatch):
    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path)})
    manager, store = durable_ingress(adapter, tmp_path)
    dispatched = []

    def route(message):
        dispatched.append(message.message_id)
        return manager.route_message(message)

    adapter.on_message(route)
    cards = capture_password_cards(monkeypatch)
    expected = ["setup-0", "setup-1", "setup-2"]
    for message_id in expected:
        assert adapter._handle_feishu_event(event(message_id)).status == "accepted"
    assert dispatched == [] and store.due(time.time()) == []
    assert pending_ids(store) == expected
    original = store.records()

    assert submit(adapter, cards[0])["toast"]["type"] == "success"
    assert dispatched == [] and pending_ids(store) == []
    assert [(row.ingress_id, row.provider_message_id, row.state, row.owner_id) for row in store.records()] == [
        (row.ingress_id, row.provider_message_id, "prepared", "providers/feishu/users/ou_new_user") for row in original
    ]
    assert {row.provider_message_id for row in store.due(time.time())} == set(expected)
    assert dispatched == []

    assert submit(adapter, cards[0])["toast"]["type"] == "error"
    assert adapter._handle_feishu_event(event("setup-0")).status == "accepted"
    assert dispatched == ["setup-0"]
    assert [row.provider_message_id for row in store.records()] == expected
    assert store.quarantine_records() == []


def test_card_failure_and_unavailable_lock_never_dispatch(tmp_path, monkeypatch):
    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path)})
    _, store = durable_ingress(adapter, tmp_path)
    delivered = []
    adapter.on_message(delivered.append)
    monkeypatch.setattr(feishu, "_send_feishu_control_card", lambda *_args, **_kwargs: {})
    failure = adapter._handle_feishu_event(event("send-failed"))
    assert (failure.status, failure.reason_code, failure.effect_outcome) == (
        "retryable", "FEISHU_UNLOCK_CARD_SEND_FAILED", "committed",
    )
    assert pending_ids(store) == ["send-failed"]

    def fail_status(*_args, **_kwargs):
        raise RuntimeError("private-test-error")

    monkeypatch.setattr(adapter._unlock, "status", fail_status)
    assert adapter._handle_feishu_event(event("state-failed")).status == "retryable"
    monkeypatch.setattr(adapter, "_init_session_lock", lambda _config: None)
    adapter._unlock = None
    assert adapter._handle_feishu_event(event("service-failed")).status == "retryable"
    assert delivered == [] and store.due(time.time()) == []
    assert pending_ids(store) == ["send-failed"]


def test_explicit_disable_still_works_without_password(tmp_path):
    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path), "feishu_session_lock_enabled": False})
    delivered = []
    adapter.on_message(delivered.append)
    adapter._handle_feishu_event(event("disabled"))
    assert [msg.message_id for msg in delivered] == ["disabled"]


def test_alerts_send_while_unenrolled_or_locked_without_unlocking(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter.protocol import OutgoingMessage

    for phase in ["unset", "locked"]:
        adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path / phase)})
        if phase == "locked":
            adapter._unlock.set_password("ou_new_user", "Abcd1234")
            adapter._unlock.store.record_activity("ou_new_user", now=time.time() - 4*60*60)
        before = adapter._unlock.status("ou_new_user")
        last = adapter._unlock.store.last_activity("ou_new_user")
        sent = []
        adapter._get_tenant_access_token = lambda: "test-token"
        monkeypatch.setattr(feishu, "_send_feishu_rendered", lambda *args: sent.append(args[0]) or True)
        assert adapter.send_message("ou_new_user", OutgoingMessage(channel="feishu", user_id="ou_new_user", content="合成测试告警"))
        assert sent == ["ou_new_user"]
        after = adapter._unlock.status("ou_new_user")
        assert (after.locked, after.requires_password_setup) == (before.locked, before.requires_password_setup)
        assert adapter._unlock.store.last_activity("ou_new_user") == last


def test_card_style_cannot_turn_failed_setup_into_authentication(tmp_path, monkeypatch):
    from agent_py_agent.agent.session_lock import feishu_cards

    adapter = FeishuAdapter(config={"my_agent_home": str(tmp_path)})
    _, store = durable_ingress(adapter, tmp_path)
    delivered = []
    adapter.on_message(delivered.append)
    cards = capture_password_cards(monkeypatch)
    assert adapter._handle_feishu_event(event("not-authorized")).status == "accepted"
    monkeypatch.setattr(feishu_cards, "build_password_resolved_card", lambda **_: {"header": {"template": "green"}})
    response = submit(adapter, cards[0], password="bad")
    assert response["toast"]["type"] == "error"
    assert delivered == [] and store.due(time.time()) == []
    assert pending_ids(store) == ["not-authorized"]
    assert not adapter._unlock.store.has_password("ou_new_user")
