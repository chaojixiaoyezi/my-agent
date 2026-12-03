"""飞书密码卡以真实签名、回执身份和 SQLite 验证凭据状态。"""
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from agent.adapter.feishu_password_card_control import (
    bind_password_card,
    prepare_password_card,
    resolve_password_card,
)
from agent.adapter.feishu_ws import _card_action_key
from agent.session_lock import service as service_module
from agent.session_lock.feishu_cards import PASSWORD_MODE_ACTIONS, build_password_card
from agent.session_lock.service import UNLOCK_MAX_FAILURES_COUNT, UnlockService
from agent.session_lock.store import SessionLockStore

_USER = "ou_user"
_PASSWORD = "Synthetic123"
_NEW_PASSWORD = "Synthetic234"
_RECEIPT = {"message_id": "om_original", "chat_id": "oc_private"}


@pytest.fixture
def adapter(tmp_path):
    store = SessionLockStore(tmp_path / "session_lock" / "private_chat_locks.db")
    return SimpleNamespace(my_agent_home=tmp_path, _unlock=UnlockService(store))


def _card(adapter, mode, username_field="none"):
    reference, payload = prepare_password_card(adapter, _USER, mode, username_field=username_field)
    bind_password_card(adapter, payload, _RECEIPT)
    return {
        **_RECEIPT,
        "operator_open_id": _USER,
        "value": {"session_lock_action": PASSWORD_MODE_ACTIONS[mode], "user_id": _USER, "reference": reference},
    }, payload


def _submit(adapter, card, *, require_username=False, require_username_if_unbound=False, **form):
    norm = {**card, "form_value": form}
    return resolve_password_card(
        adapter, norm, norm["value"], require_username=require_username,
        require_username_if_unbound=require_username_if_unbound,
    )


def _card_status(store):
    with store._connect() as conn:
        return conn.execute("SELECT card_status FROM private_chat_locks WHERE user_id=?", (_USER,)).fetchone()[0]


@pytest.mark.parametrize(
    ("mode", "username_field", "inputs", "required"),
    [
        ("set", None, ["login_username", "pwd"], True),
        ("set", "required", ["login_username", "pwd"], True),
        ("set", "none", ["pwd"], None),
        ("unlock", "required", ["login_username", "pwd"], True),
        ("unlock", "optional", ["login_username", "pwd"], False),
        ("unlock", "none", ["pwd"], None),
        ("set_username", "none", ["login_username"], True),
        ("change_username", "none", ["login_username", "old_pwd"], True),
        ("change", None, ["login_username", "old_pwd", "new_pwd"], False),
        ("change", "optional", ["login_username", "old_pwd", "new_pwd"], False),
    ],
)
def test_card_field_contract(mode, username_field, inputs, required):
    card = build_password_card(mode=mode, user_id=_USER, username_field=username_field, login_username="alice")
    form = next(el for el in card["elements"] if el["tag"] == "form")
    actual = [el for el in form["elements"] if el["tag"] == "input"]
    assert [el["name"] for el in actual] == inputs
    for field in actual:
        if field["name"] == "login_username":
            assert field["input_type"] == "text" and field["required"] is required
            assert "存为小写" in card["elements"][0]["content"]
        else:
            assert field["input_type"] == "password"
    if mode in {"change", "change_username"}:
        assert "当前登录账号名：`alice`" in card["elements"][0]["content"]


@pytest.mark.parametrize(("username", "hint"), [
    ("-invalid", "2–32"), ("ADMIN", "保留词"), (" TAKEN ", "已被占用"),
])
def test_failed_first_set_leaves_card_and_credentials_intact(adapter, username, hint):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password("ou_other", _PASSWORD, login_username="taken")[0]
    card, payload = _card(adapter, "set", "required")
    original = store.credential_snapshot(_USER)
    result = _submit(adapter, card, pwd=_PASSWORD, login_username=username)
    assert not result.ok and result.pending and not result.resume_pending
    assert hint in result.message and _PASSWORD not in result.message and username not in result.message
    assert store.credential_snapshot(_USER) == original
    assert store.last_activity(_USER) is None
    assert _card_status(store) == "pending"

    assert _submit(adapter, card, pwd="weak", login_username="alice").pending
    assert store.user_id_for_login_username("alice") is None

    result = _submit(adapter, card, pwd=_PASSWORD, login_username=" Alice ")
    assert result.ok and result.resume_pending and not result.pending
    assert "已绑定登录账号名：`alice`" in result.message and _PASSWORD not in result.message
    assert store.user_id_for_login_username("ALICE") == _USER
    assert store.has_password(_USER) and store.last_activity(_USER)
    assert _card_status(store) == "completed"

    # 原送达回执重复到达也不能使终态变回待输入。
    bind_password_card(adapter, payload, _RECEIPT)
    assert _card_status(store) == "completed"
    assert not _submit(adapter, card, pwd=_NEW_PASSWORD, login_username="bob").ok


def test_signed_requirements_and_live_policy_reject_injected_or_omitted_form(adapter):
    store = adapter._unlock.store
    card, _ = _card(adapter, "set", "required")
    missing = _submit(adapter, card, pwd=_PASSWORD)
    assert missing.pending and missing.error_code == "LOGIN_USERNAME_REQUIRED"
    assert not store.has_password(_USER)

    stale, _ = _card(adapter, "set", "none")
    result = _submit(adapter, stale, require_username=True, pwd=_PASSWORD)
    assert result.pending and result.error_code == "FEISHU_PASSWORD_CARD_USERNAME_FIELD_STALE"
    assert "重新发送一条私聊消息" in result.message
    assert _submit(adapter, stale, pwd=_PASSWORD, login_username="injected").pending
    assert not store.has_password(_USER)
    assert _submit(adapter, stale, pwd=_PASSWORD).ok
    assert store.login_username(_USER) is None


def test_locked_unlock_combines_alias_and_password_without_half_unlock(adapter):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD)[0]
    store.record_activity(_USER, now=1)
    card, _ = _card(adapter, "unlock", "optional")
    assert _submit(adapter, card, require_username=True, pwd=_PASSWORD).pending
    assert _submit(adapter, card, pwd=_PASSWORD, login_username="root").pending
    assert _submit(adapter, card, pwd="bad", login_username="alice").pending
    assert svc.status(_USER).locked and store.last_activity(_USER) == 1
    assert store.login_username(_USER) is None
    assert _submit(adapter, card, pwd=_PASSWORD, login_username="Alice").resume_pending
    assert not svc.status(_USER).locked and store.login_username(_USER) == "alice"


def test_passwordless_card_requires_original_private_context_and_current_activity(adapter):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD)[0]
    card, _ = _card(adapter, "set_username")
    assert _card_action_key(card) == ""
    for wrong in (
        {**card, "operator_open_id": "ou_other"},
        {**card, "message_id": "om_forwarded"},
        {**card, "chat_id": "oc_other"},
        {**card, "value": {**card["value"], "session_lock_action": "pwd_change_username"}},
    ):
        with pytest.raises(ValueError):
            _submit(adapter, wrong, login_username="alice")
    store.record_activity(_USER, now=1)
    result = _submit(adapter, card, login_username="alice")
    assert result.pending and "闲置锁定" in result.message
    assert store.last_activity(_USER) == 1 and store.login_username(_USER) is None

    assert svc.unlock(_USER, _PASSWORD)
    assert _submit(adapter, card, login_username="alice").resume_pending
    assert store.login_username(_USER) == "alice"


def test_passwordless_card_cannot_overwrite_or_rebind_after_credential_reset(adapter):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD)[0]
    card, _ = _card(adapter, "set_username")
    store.write_credentials(_USER, login_username="adminbound", require_existing=True)
    assert _submit(adapter, card, login_username="alice").pending
    assert store.login_username(_USER) == "adminbound"
    store.write_credentials(_USER, clear_username=True, require_existing=True)
    assert _submit(adapter, card, login_username="alice").pending
    assert store.login_username(_USER) is None


def test_rename_requires_password_uses_shared_throttle_and_change_can_update_both(adapter):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD, login_username="alice")[0]
    card, _ = _card(adapter, "change_username")
    assert _card_action_key(card) == ""
    for _ in range(UNLOCK_MAX_FAILURES_COUNT - 1):
        assert not svc.unlock(_USER, "wrong")
    assert _submit(adapter, card, old_pwd="wrong", login_username="bob").pending
    assert svc.lockout_remaining(_USER) > 0
    assert not svc.unlock(_USER, _PASSWORD)
    assert _submit(adapter, card, old_pwd=_PASSWORD, login_username="bob").pending
    assert store.login_username(_USER) == "alice"

    original_now = svc._monotonic()
    wait = svc.lockout_remaining(_USER)
    svc._monotonic = lambda: original_now + wait + 1
    assert _submit(adapter, card, old_pwd=_PASSWORD, login_username="bob").ok
    assert svc.lockout_remaining(_USER) == 0

    change, _ = _card(adapter, "change", "optional")
    before = store.credential_snapshot(_USER)
    before_activity = store.last_activity(_USER)
    assert _submit(adapter, change, old_pwd=_PASSWORD, new_pwd=_NEW_PASSWORD, login_username="root").pending
    assert store.credential_snapshot(_USER) == before and store.last_activity(_USER) == before_activity
    result = _submit(adapter, change, old_pwd=_PASSWORD, new_pwd=_NEW_PASSWORD, login_username="carol")
    assert result.ok and _NEW_PASSWORD not in result.message and _PASSWORD not in result.message
    assert store.login_username(_USER) == "carol" and svc.unlock(_USER, _NEW_PASSWORD)
    assert not svc.unlock(_USER, _PASSWORD)


def test_password_verification_cannot_refresh_activity_after_concurrent_credential_edit(adapter, monkeypatch):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD, login_username="alice")[0]
    store.record_activity(_USER, now=1)
    original_verify = service_module.verify_password
    started = Event()
    changed = Event()

    def verify_after_edit(password, stored):
        started.set()
        assert changed.wait(5)
        return original_verify(password, stored)

    monkeypatch.setattr(service_module, "verify_password", verify_after_edit)
    before = store.credential_snapshot(_USER)
    result = []
    worker = Thread(target=lambda: result.append(svc.unlock(_USER, _PASSWORD, expected=before)))
    worker.start()
    try:
        assert started.wait(5)
        store.write_credentials(_USER, login_username="moved", require_existing=True)
    finally:
        changed.set()
        worker.join(5)
    assert result == [False]
    assert store.last_activity(_USER) == 1
    assert store.login_username(_USER) == "moved"



def test_fresh_process_shares_monotonic_lockout_with_card(adapter):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD, login_username="alice")[0]
    card, _ = _card(adapter, "change_username")
    child = subprocess.run(
        [sys.executable, "-c", """
import sys
from agent_py_agent.agent.session_lock.service import UNLOCK_MAX_FAILURES_COUNT, UnlockService
from agent_py_agent.agent.session_lock.store import SessionLockStore
service = UnlockService(SessionLockStore(sys.argv[1]))
for _ in range(UNLOCK_MAX_FAILURES_COUNT):
    assert not service.unlock(sys.argv[2], "wrong")
assert service.lockout_remaining(sys.argv[2]) > 0
""", store._path, _USER],
        cwd=Path(__file__).parents[2], capture_output=True, text=True, timeout=30,
    )
    assert child.returncode == 0, child.stderr
    assert svc.lockout_remaining(_USER) > 0
    assert _submit(adapter, card, old_pwd=_PASSWORD, login_username="bob").pending
    assert store.login_username(_USER) == "alice"



def test_live_unlock_requirement_uses_same_snapshot_as_password_write(adapter, monkeypatch):
    svc = adapter._unlock
    store = svc.store
    assert svc.set_password(_USER, _PASSWORD, login_username="alice")[0]
    store.record_activity(_USER, now=1)
    card, _ = _card(adapter, "unlock")
    unlock = svc.unlock_with_login_username

    def unlock_after_admin_clear(user_id, password, login_username, *, expected=None):
        store.write_credentials(user_id, clear_username=True, require_existing=True)
        return unlock(user_id, password, login_username, expected=expected)

    monkeypatch.setattr(svc, "unlock_with_login_username", unlock_after_admin_clear)
    assert _submit(adapter, card, pwd=_PASSWORD, require_username_if_unbound=True).pending
    assert store.last_activity(_USER) == 1
    stale = _submit(adapter, card, pwd=_PASSWORD, require_username_if_unbound=True)
    assert stale.pending and stale.error_code == "FEISHU_PASSWORD_CARD_USERNAME_FIELD_STALE"
