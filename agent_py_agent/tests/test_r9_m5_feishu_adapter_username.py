"""通过飞书入站和原卡回调验证账号名准入与暂存消息续送。"""

from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.agent.adapter import feishu
from agent_py_agent.agent.adapter.feishu_agent_panel import _check_session_lock
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import lookup_provider_identity
from agent_py_agent.tests.test_feishu_first_contact_lock import durable_ingress, event, pending_ids

ACTOR = "ou_new_user"
PASSWORD = "Abcd1234"


@pytest.fixture
def private_chat(tmp_path, monkeypatch):
    config = AgentConfig()
    adapter = feishu.FeishuAdapter({"my_agent_home": str(tmp_path)}, live_config=config)
    manager, ingress = durable_ingress(adapter, tmp_path, config=config)
    adapter.on_message(manager.route_message)
    cards, messages = [], []
    adapter._get_tenant_access_token = lambda: "synthetic-token"
    monkeypatch.setattr(feishu, "_send_feishu_rendered", lambda _uid, text, _token: messages.append(text) or True)

    def send(_adapter, recipient, card, **_kwargs):
        assert recipient == ACTOR
        receipt = {"message_id": f"om_card_{len(cards)}", "chat_id": "oc_test_private"}
        cards.append((card, receipt))
        return receipt

    monkeypatch.setattr(feishu, "_send_feishu_control_card", send)
    return adapter, config, cards, messages, ingress


def assert_prepared(ingress, message_id, *, owner_id=f"providers/feishu/users/{ACTOR}"):
    assert pending_ids(ingress) == []
    rows = ingress.due(time.time())
    assert [(row.provider_message_id, row.state, row.owner_id) for row in rows] == [
        (message_id, "prepared", owner_id)
    ]


def send_message(adapter, message_id, content, *, chat_type="p2p", display_name=None, observed_at=None):
    payload = event(message_id, chat_type=chat_type)
    payload["event"]["message"]["content"] = json.dumps({"text": content})
    if display_name is not None:
        payload["event"]["sender"]["display_name"] = display_name
    if observed_at is not None:
        payload["event"]["message"]["create_time"] = str(observed_at)
    return adapter._handle_feishu_event(payload)


def fields(card):
    form = next(element for element in card[0]["elements"] if element["tag"] == "form")
    return {element["name"]: element for element in form["elements"] if element["tag"] == "input"}


def submit(adapter, card, *, operator_display_name=None, operator_name_observed_at=None, **form_value):
    form = next(element for element in card[0]["elements"] if element["tag"] == "form")
    button = next(element for element in form["elements"] if element.get("action_type") == "form_submit")
    return adapter._handle_card_action({"operator_open_id": ACTOR, "value": button["value"],
                                       "operator_display_name": operator_display_name,
                                       "operator_name_observed_at": operator_name_observed_at,
                                       "form_value": form_value, **card[1]})


@pytest.mark.parametrize("locked", [False, True])
def test_required_old_customer_waits_for_one_card_and_resumes_original(private_chat, locked):
    adapter, _, cards, messages, ingress = private_chat
    store = adapter._unlock.store
    assert adapter._unlock.set_password(ACTOR, PASSWORD)[0]
    password_hash = store.password_hash(ACTOR)
    if locked:
        store.record_activity(ACTOR, now=1)

    assert send_message(adapter, "help", "/help account").status == "accepted"
    assert send_message(adapter, "view", "/account").status == "accepted"
    assert "/account set" in messages[0] and "尚未绑定" in messages[1]
    assert not cards and ingress.records() == []
    assert send_message(adapter, "original", "继续上一轮").status == "accepted"
    assert ingress.due(time.time()) == [] and pending_ids(ingress) == ["original"]
    assert len(cards) == 1
    expected = ["login_username", "pwd"] if locked else ["login_username"]
    assert list(fields(cards[0])) == expected
    assert fields(cards[0])["login_username"]["required"] is True

    form_value = {"pwd": PASSWORD} if locked else {}
    bad = submit(adapter, cards[0], login_username="ADMIN", **form_value)
    assert bad["toast"]["type"] == "error" and "card" not in bad
    assert ingress.due(time.time()) == [] and store.login_username(ACTOR) is None
    ok = submit(adapter, cards[0], login_username=" Old.User ", **form_value)
    assert ok["toast"]["type"] == "success" and "old.user" in str(ok["card"])
    assert PASSWORD not in str(ok) and store.password_hash(ACTOR) == password_hash
    assert_prepared(ingress, "original")
    assert submit(adapter, cards[0], login_username="second-name", **form_value)["toast"]["type"] == "error"
    assert store.login_username(ACTOR) == "old.user" and len(cards) == 1

    store.record_activity(ACTOR, now=1)
    assert send_message(adapter, "next-locked", "下一轮").status == "accepted"
    assert list(fields(cards[-1])) == ["pwd"]


@pytest.mark.parametrize("policy", ["on_unlock", "optional"])
def test_policy_allows_active_old_user_and_controls_unlock_field(private_chat, policy):
    adapter, config, cards, _, ingress = private_chat
    store = adapter._unlock.store
    assert adapter._unlock.set_password(ACTOR, PASSWORD)[0]
    config.feishu_login_username_policy = policy
    assert send_message(adapter, "active", "正常聊天").status == "accepted"
    assert_prepared(ingress, "active")
    assert cards == []
    store.record_activity(ACTOR, now=1)
    assert send_message(adapter, "locked", "已锁定的消息").status == "accepted"
    assert pending_ids(ingress) == ["locked"]
    assert fields(cards[0])["login_username"]["required"] == (policy == "on_unlock")
    assert list(fields(cards[0])) == ["login_username", "pwd"]


def test_account_rename_authenticates_current_password_and_change_card_displays_alias(private_chat):
    adapter, _, cards, messages, ingress = private_chat
    assert adapter._unlock.set_password(ACTOR, PASSWORD, login_username="first-name")[0]
    assert send_message(adapter, "view", "/account").status == "accepted"
    assert "first-name" in messages[-1] and not cards and ingress.records() == []
    assert send_message(adapter, "misuse", "/account set DoNotEchoThis12").status == "accepted"
    assert "DoNotEchoThis12" not in messages[-1] and not cards and ingress.records() == []
    assert send_message(adapter, "rename", "/account set").status == "accepted"
    assert list(fields(cards[-1])) == ["login_username", "old_pwd"]
    assert submit(adapter, cards[-1], old_pwd="wrong", login_username="second-name")["toast"]["type"] == "error"
    assert adapter._unlock.store.login_username(ACTOR) == "first-name"
    assert submit(adapter, cards[-1], old_pwd=PASSWORD, login_username="second-name")["toast"]["type"] == "success"
    assert send_message(adapter, "password", "/account password").status == "accepted"
    assert "second-name" in str(cards[-1][0])
    assert fields(cards[-1])["login_username"]["required"] is False
    assert all(fields(cards[-1])[name]["input_type"] == "password" for name in ("old_pwd", "new_pwd"))
    changed = submit(adapter, cards[-1], old_pwd=PASSWORD, new_pwd="ChangedPassword34", login_username="new-name")
    assert changed["toast"]["type"] == "success" and "ChangedPassword34" not in str(changed)
    assert adapter._unlock.store.login_username(ACTOR) == "new-name"
    assert adapter._unlock.unlock(ACTOR, "ChangedPassword34")


def test_panel_and_first_contact_admin_exemption_keep_password_only(private_chat, tmp_path):
    adapter, _, cards, _, ingress = private_chat
    bind_admin_channel_identity(tmp_path, "feishu", ACTOR)
    assert send_message(adapter, "admin-first", "管理员首条消息").status == "accepted"
    assert list(fields(cards[-1])) == ["pwd"]
    assert submit(adapter, cards[-1], pwd=PASSWORD)["toast"]["type"] == "success"
    assert_prepared(ingress, "admin-first", owner_id="local/main")
    assert adapter._unlock.store.login_username(ACTOR) is None
    assert _check_session_lock(adapter, ACTOR) is None
    adapter._unlock.store.record_activity(ACTOR, now=time.time() - 4 * 60 * 60)
    assert _check_session_lock(adapter, ACTOR)["toast"]["type"] == "warning"
    assert list(fields(cards[-1])) == ["pwd"]


def test_provider_names_join_alias_and_open_id_without_trusting_form(private_chat, tmp_path):
    adapter, _, cards, _, ingress = private_chat
    home = home_paths(tmp_path)
    store = adapter._unlock.store
    assert send_message(adapter, "first", "开始使用", display_name="  张三 ", observed_at=100).status == "accepted"
    assert lookup_provider_identity(home, provider="feishu", provider_subject_id=ACTOR).display_name == "张三"
    outcome = submit(adapter, cards[0], pwd=PASSWORD, login_username="zhangsan", display_name="伪造名字")
    assert outcome["toast"]["type"] == "success"
    assert_prepared(ingress, "first")
    first = lookup_provider_identity(home, provider="feishu", provider_subject_id=ACTOR)
    assert (first.owner_id, first.provider_subject_id, first.display_name) == (ACTOR, ACTOR, "张三")
    assert store.user_id_for_login_username("ZHANGSAN") == ACTOR

    assert send_message(adapter, "rename", "/account set").status == "accepted"
    outcome = submit(adapter, cards[-1], old_pwd=PASSWORD, login_username="zhangsan",
                     operator_display_name="张三新名", operator_name_observed_at=200)
    assert outcome["toast"]["type"] == "success"
    assert lookup_provider_identity(home, provider="feishu", provider_subject_id=ACTOR).display_name == "张三新名"
    assert not list((tmp_path / "local_users").glob("*.json"))
