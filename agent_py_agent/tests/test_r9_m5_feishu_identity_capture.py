"""用户姓名只取原飞书身份，保存在同一个 provider 索引。"""
import json
from types import SimpleNamespace

from agent_py_agent.agent.adapter import feishu_profile
from agent_py_agent.agent.adapter.feishu_ws import (
    FeishuWsClient,
    _dispatch_actor_display_name,
    _install_ws_actor_name_capture,
    lark_event_to_webhook_payload,
)
from agent_py_agent.agent.adapter.protocol import FeishuEventDisposition
from agent_py_agent.agent.owner_scoped_pool import _maybe_seed_feishu_call_name
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import (
    ProviderIdentityRecord,
    lookup_provider_identity,
    remember_feishu_display_name,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.support.home_records import seed_provider_identity

_UID = "ou_example"


def _event(sender):
    message = SimpleNamespace(
        message_id="om_original", message_type="text", chat_id="oc_private", chat_type="p2p",
        content='{"text":"正文", "display_name":"正文冒充"}',
        display_name="消息冒充",
    )
    return SimpleNamespace(event=SimpleNamespace(message=message, sender=sender))


def test_ws_message_uses_sender_identity_only():
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id=_UID), sender_type="user", name="  张 三  ")
    payload = lark_event_to_webhook_payload(_event(sender))
    assert payload["event"]["sender"]["sender_id"] == {"open_id": _UID}
    assert payload["event"]["sender"]["display_name"] == "张 三"

    sender.name = {"other_field": "其他资料"}
    assert "display_name" not in lark_event_to_webhook_payload(_event(sender))["event"]["sender"]
    sender.name = "应用"
    sender.sender_type = "app"
    assert "display_name" not in lark_event_to_webhook_payload(_event(sender))["event"]["sender"]


def test_ws_card_uses_sdk_operator_identity_only():
    observed = []
    client = FeishuWsClient(
        app_id="synthetic-app", app_secret="synthetic-secret", on_payload=lambda payload: None,
    )
    client.on_card_action = observed.append
    action = SimpleNamespace(
        value={"session_lock_action": "pwd_set_username", "user_id": _UID, "display_name": "按钮冒充"},
        form_value={"display_name": "表单冒充", "login_username": "alice"},
    )
    operator = SimpleNamespace(open_id=_UID, display_name="  张 三  ")
    event = SimpleNamespace(operator=operator, action=action)

    client._handle_card_action(SimpleNamespace(event=event))
    assert observed[-1]["operator_open_id"] == _UID
    assert observed[-1]["operator_display_name"] == "张 三"

    operator.display_name = "invalid\x00control"
    client._handle_card_action(SimpleNamespace(event=event))
    assert "operator_display_name" not in observed[-1]


def test_display_name_update_preserves_existing_identity_and_ignores_corrupt_index(tmp_path):
    home = home_paths(tmp_path)
    original = ProviderIdentityRecord(
        provider="feishu", provider_subject_id=_UID, owner_kind="user", owner_id=_UID,
        canonical_user_id="canonical_example", display_name="旧名字",
    )
    index = seed_provider_identity(home, original)
    assert remember_feishu_display_name(home, open_id=_UID, display_name="  新名字  ")
    actual = lookup_provider_identity(home, provider="feishu", provider_subject_id=_UID)
    assert actual.owner_id == original.owner_id
    assert actual.canonical_user_id == original.canonical_user_id
    assert actual.display_name == "新名字"

    before = index.read_bytes()
    assert not remember_feishu_display_name(home, open_id=_UID, display_name="新名字")
    assert not remember_feishu_display_name(home, open_id=_UID, display_name="A" * 257)
    assert not remember_feishu_display_name(home, open_id="oc_group", display_name="群名称")
    assert index.read_bytes() == before

    index.write_bytes(b"corrupt-index\xff")
    assert not remember_feishu_display_name(home, open_id=_UID, display_name="新名字")
    assert index.read_bytes() == b"corrupt-index\xff"


def test_existing_profile_fetch_remembers_real_name_without_new_fetch(tmp_path, monkeypatch):
    owner = OwnerIdentity.provider_user("feishu", _UID)
    home = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, owner))
    home.owner_user_md.parent.mkdir(parents=True)
    home.owner_user_md.write_text("- 称呼:  \n", encoding="utf-8")
    requests = []
    seeded = []
    monkeypatch.setattr(
        feishu_profile, "fetch_feishu_display_name",
        lambda app_id, secret, open_id: requests.append(open_id) or "飞书档案姓名",
    )
    monkeypatch.setattr(feishu_profile, "seed_call_name", lambda path, name, **kwargs: seeded.append(name))
    _maybe_seed_feishu_call_name(SimpleNamespace(), owner, SimpleNamespace(home_paths=home))

    assert requests == [_UID]
    assert seeded == ["飞书档案姓名"]
    actual = lookup_provider_identity(home, provider="feishu", provider_subject_id=_UID)
    assert actual.display_name == "飞书档案姓名"
    assert actual.owner_id == _UID



def test_actual_sdk_dispatch_retains_only_matching_raw_actor_name():
    import lark_oapi

    messages = []
    clicks = []

    def on_message(payload):
        messages.append(payload)
        return FeishuEventDisposition("accepted")

    def on_card(norm):
        clicks.append(norm)
        assert _dispatch_actor_display_name("card.action.trigger", "ou_other", None) is None
        assert _dispatch_actor_display_name("im.message.receive_v1", _UID, None) is None
        return {"toast": {"type": "success", "content": "已处理"}}

    client = FeishuWsClient(app_id="synthetic-app", app_secret="synthetic-secret", on_payload=on_message)
    client.on_card_action = on_card
    handler = (
        lark_oapi.EventDispatcherHandler.builder("", "")
        .register_p2_im_message_receive_v1(client._handle_event)
        .register_p2_card_action_trigger(client._handle_card_action)
        .build()
    )
    _install_ws_actor_name_capture(handler)

    def dispatch(event_type, event):
        payload = {"schema": "2.0", "header": {"event_type": event_type}, "event": event}
        return handler._do_without_validation(json.dumps(payload, ensure_ascii=False).encode())

    content = _event(None).event.message.content
    message = {
        "message_id": "om_sdk", "message_type": "text", "chat_id": "oc_private", "chat_type": "p2p",
        "content": content,
    }
    sender = {"sender_id": {"open_id": _UID}, "sender_type": "user", "display_name": "SDK 张三"}
    assert dispatch("im.message.receive_v1", {"message": message, "sender": sender}) is None
    assert messages[-1]["event"]["sender"]["display_name"] == "SDK 张三"
    assert messages[-1]["event"]["message"]["content"] == content
    assert _dispatch_actor_display_name("im.message.receive_v1", _UID, None) is None

    action = {
        "value": {"session_lock_action": "pwd_set_username", "user_id": _UID, "display_name": "按钮冒充"},
        "form_value": {"display_name": "表单冒充"},
    }
    result = dispatch("card.action.trigger", {"action": action, "operator": {"open_id": _UID, "name": "SDK 李四"}})
    assert result.toast.type == "success" and clicks[-1]["operator_display_name"] == "SDK 李四"

    dispatch("card.action.trigger", {"action": action, "operator": {"open_id": _UID}})
    assert "operator_display_name" not in clicks[-1]
