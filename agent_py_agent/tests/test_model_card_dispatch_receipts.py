"""飞书模型签卡、投递失败与重放的持久回执。"""
import json
import re

import pytest

from agent_py_agent.agent.gateway_parts import model_control_cards as cards


def test_readonly_signing_missing_key_does_not_create_owner_files(tmp_path):
    from agent_py_agent.agent.user_space.interaction_refs import sign_interaction_reference

    home = tmp_path / "not-created"
    with pytest.raises(ValueError):
        sign_interaction_reference(home, {"kind": "model_configuration"}, create_key=False)
    assert not home.exists()


@pytest.mark.parametrize("error_code", [None, "CHANNEL_CONTROL_PROVIDER_REJECTED", "CHANNEL_CONTROL_AUTH_UNAVAILABLE"])
def test_dispatch_preserves_provider_receipt_and_never_resends(
    tmp_path, monkeypatch, error_code
):
    from agent_py_agent.agent.gateway_parts.private_interaction_service import (
        resolve_private_interaction,
    )
    from agent_py_agent.agent.session_lock.service import UnlockService
    from agent_py_agent.agent.session_lock.store import SessionLockStore
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_config
    from agent_py_agent.tests.test_credential_callback_replay import _card

    monkeypatch.setenv("MY_AGENT_HOME", str(tmp_path / "home"))
    agent, _credential_path, credential, _credential_body = _card(tmp_path, "user")
    UnlockService(
        SessionLockStore(agent.home_paths.root / "session_lock/private_chat_locks.db")
    ).set_password(credential["actor_id"], "Synthetic-Private-Password-123")
    owner = owner_identity_from_config(agent.config)
    host = cards.model_control_host(agent, owner)
    thread = credential["scope"]["thread_id"]
    listing = execute_model_profile_operation(host, "list", {}, thread_id=thread)
    delivered = []
    adapter = agent.channel_registry.adapter_for("feishu")

    def sent(_target, card, *, idempotency_key):
        delivered.append(card)
        return {"message_id": "om_model", "chat_id": "oc_model"}

    monkeypatch.setattr(adapter, "send_control_card", sent)
    cards.send_model_control_card(
        agent,
        host,
        owner,
        actor_id=credential["actor_id"],
        thread_id=thread,
        target=credential["actor_id"],
        listing=listing,
    )
    reference = re.search(r'"reference": "([^"]+)"', json.dumps(delivered[0])).group(1)

    attempts = []

    def failure(*_args, **_kwargs):
        attempts.append(True)
        if error_code:
            return {"error_code": error_code, "provider_code": 99991663}
        raise RuntimeError("synthetic_transport_error")

    monkeypatch.setattr(adapter, "send_control_card", failure)
    body = {
        "reference": reference,
        "decision": "add",
        "message_id": "om_model",
        "chat_id": "oc_model",
        "fields": {"profile_id": ""},
    }
    result = resolve_private_interaction(
        agent, body, channel="feishu", actor_id=credential["actor_id"]
    )
    assert result["ok"] is False
    assert result["effect_outcome"] == ("not_started" if error_code else "unknown")
    assert result["error_code"] == (
        error_code or "CHANNEL_CONTROL_IO_FAILED"
    )
    if error_code:
        assert result["provider_code"] == 99991663

    from agent_py_agent.agent.user_space.interaction_refs import verify_interaction_reference
    payload = verify_interaction_reference(agent.home_paths.root, reference, channel="feishu", actor_id=credential["actor_id"])
    path = cards._record_path(host.home_paths.owner_home_dir, payload["control_id"])
    before = path.read_bytes()
    assert json.loads(before)["status"] == "dispatch_failed"
    resolve_private_interaction(agent, body, channel="feishu", actor_id=credential["actor_id"])
    assert attempts == [True] and path.read_bytes() == before


@pytest.mark.parametrize("group", [False, True])
def test_delivered_private_form_keeps_its_signed_parent_and_replays_once(tmp_path, monkeypatch, group):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.model_profile_service import execute_model_text_control
    from agent_py_agent.agent.user_space.interaction_refs import verify_interaction_reference
    from agent_py_agent.tests.test_im_model_cards import callback, setup, submit

    base, owner, scope, host, thread = setup(tmp_path, monkeypatch, group=group)
    assert execute_model_text_control(base, parse_conversation_control("/model"), scope).ok
    body = callback(base)
    parent = verify_interaction_reference(base.home_paths.root, body["reference"], channel="feishu", actor_id=scope.user_id)
    assert submit(base, body)["ok"]
    child_body = callback(base)
    child = verify_interaction_reference(base.home_paths.root, child_body["reference"], channel="feishu", actor_id=scope.user_id)
    assert child["parent_control_id"] == parent["control_id"]
    assert child["thread_id"] == parent["thread_id"] == thread.thread_id
    assert child["owner"] == parent["owner"] and child["owner"]["owner_id"] == owner.owner_id
    saved = json.loads(cards._record_path(host.home_paths.owner_home_dir, child["control_id"]).read_text())
    assert saved["status"] == "active" and saved["chat_id"] == child_body["chat_id"]
    assert submit(base, body)["ok"] and len(base.delivery_service.sent) == 2


def test_cancel_during_form_delivery_wins_and_late_child_cannot_save(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
    from agent_py_agent.agent.gateway_parts.model_profile_service import execute_model_text_control
    from agent_py_agent.agent.settings.model_profiles import model_profiles_path
    from agent_py_agent.tests.test_im_model_cards import callback, setup, submit
    from agent_py_agent.tests.test_model_profiles import add

    base, _, scope, host, _ = setup(tmp_path, monkeypatch)
    add(host)
    catalog = model_profiles_path(host.home_paths)
    before = catalog.read_bytes()
    assert execute_model_text_control(base, parse_conversation_control("/model"), scope).ok
    body = callback(base)
    send = base.delivery_service.deliver_control_card

    def cancel_then_deliver(*args, **kwargs):
        assert submit(base, {**body, "decision": "cancel"})["decision"] == "cancelled"
        return send(*args, **kwargs)

    monkeypatch.setattr(base.delivery_service, "deliver_control_card", cancel_then_deliver)
    assert submit(base, body)["decision"] == "cancelled"
    save = callback(base, decision="save", fields={
        "model_backend": "openai_compatible", "api_base": "https://model.example.invalid/v1",
        "model_name": "late", "model_context_window_tokens": "8192", "api_key": "synthetic",
    })
    assert submit(base, save)["error_code"] == "IM_INTERACTION_ALREADY_HANDLED"
    assert catalog.read_bytes() == before
