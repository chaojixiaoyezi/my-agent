"""使用真实锁库和配置写入口验证飞书账号名补设策略。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.gateway_parts.admin_control_service import execute_admin_channel_control
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.settings_control_service import run_settings_control
from agent_py_agent.agent.session_lock.service import UnlockService
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool
from agent_py_agent.agent.user_space.admin_channel_identity import (
    AdminIdentityStoreError,
    admin_channel_identities_path,
    bind_admin_channel_identity,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.session_admission import (
    admission_from_config,
    check_session_admission,
    username_setup_exempt,
)

_POLICY = "feishu_login_username_policy"
_ACTOR = "ou_m5"
_PASSWORD_HASH = "synthetic-fixture-hash"


@pytest.fixture
def legacy_store(tmp_path):
    db = tmp_path / "session_lock" / "private_chat_locks.db"
    db.parent.mkdir()
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute("""CREATE TABLE private_chat_locks(
            user_id TEXT PRIMARY KEY, password_hash TEXT, last_activity_at REAL, updated_at REAL
        )""")
        now = time.time()
        connection.executemany("INSERT INTO private_chat_locks VALUES (?, ?, ?, ?)", [
            (_ACTOR, _PASSWORD_HASH, now, now),
            ("ou_m5_locked", _PASSWORD_HASH, now - 120, now - 120),
        ])
    return SessionLockStore(db, read_only=True)


@pytest.mark.parametrize(("policy", "active_needs_alias", "locked_needs_alias"), [
    ("required", True, True),
    ("on_unlock", False, True),
    ("optional", False, False),
])
def test_policy_uses_unmigrated_sqlite_without_rewriting_passwords(
    tmp_path, legacy_store, policy, active_needs_alias, locked_needs_alias,
):
    assert legacy_store.login_username(_ACTOR) is None
    config = AgentConfig(my_agent_home=str(tmp_path), feishu_personal_idle_lock_seconds=60,
                         feishu_login_username_policy=policy)
    active = admission_from_config(config, _ACTOR)
    assert active.allowed is not active_needs_alias
    assert not active.locked and not active.requires_password_setup
    assert active.requires_username_setup is active_needs_alias

    locked = admission_from_config(config, "ou_m5_locked")
    assert not locked.allowed and locked.locked and not locked.requires_password_setup
    assert locked.requires_username_setup is locked_needs_alias

    new_user = admission_from_config(config, "ou_m5_new")
    assert not new_user.allowed and new_user.requires_password_setup and not new_user.requires_username_setup
    with closing(sqlite3.connect(tmp_path / "session_lock" / "private_chat_locks.db")) as connection:
        assert "login_username" not in {row[1] for row in connection.execute("PRAGMA table_info(private_chat_locks)")}
    assert legacy_store.has_password(_ACTOR)



def test_bound_alias_keeps_original_idle_lock(tmp_path):
    store = SessionLockStore(tmp_path / "session_lock" / "private_chat_locks.db")
    store.set_password_hash(_ACTOR, _PASSWORD_HASH, now=time.time() - 120)
    store.write_credentials(_ACTOR, login_username="m5-alias", require_existing=True)
    service = UnlockService(store, idle_limit_seconds=60)
    locked = check_session_admission(service, _ACTOR, root=tmp_path)
    assert not locked.allowed and locked.locked and not locked.requires_username_setup
    store.record_activity(_ACTOR)
    assert check_session_admission(service, _ACTOR, root=tmp_path).allowed


def test_admin_exemption_is_live_and_logout_reenables_policy(tmp_path, legacy_store):
    service = UnlockService(legacy_store)
    bind_admin_channel_identity(tmp_path, "feishu", _ACTOR)
    bind_admin_channel_identity(tmp_path, "qq", "ou_m5_other")
    assert username_setup_exempt(tmp_path, _ACTOR)
    assert not username_setup_exempt(tmp_path, "ou_m5_other")
    assert check_session_admission(service, _ACTOR, root=tmp_path).allowed

    agent = SimpleNamespace(config=AgentConfig(admin_channel_identity_enabled=True),
                            home_paths=home_paths(tmp_path))
    scope = GatewayControlScope(_ACTOR, "feishu", "oc_m5", {"channel_chat_type": "p2p"})
    command = parse_conversation_control("/admin logout")
    assert command is not None
    result = execute_admin_channel_control(agent, None, command, scope)
    assert result.ok, result
    assert not username_setup_exempt(tmp_path, _ACTOR)
    admission = check_session_admission(service, _ACTOR, root=tmp_path)
    assert not admission.allowed and admission.requires_username_setup


def test_unreadable_admin_binding_fails_closed(tmp_path, legacy_store):
    path = admin_channel_identities_path(tmp_path)
    path.parent.mkdir()
    path.write_text("{malformed", encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(AdminIdentityStoreError):
        username_setup_exempt(tmp_path, _ACTOR)
    service = UnlockService(legacy_store)
    admission = check_session_admission(service, _ACTOR, root=tmp_path)
    assert not admission.allowed
    assert admission.reason_code == "FEISHU_ADMIN_IDENTITY_STORE_UNAVAILABLE"
    assert not admission.requires_username_setup
    assert check_session_admission(service, _ACTOR, is_group=True, root=tmp_path).allowed
    assert check_session_admission(service, _ACTOR, enabled=False, root=tmp_path).allowed


def test_settings_and_user_config_persist_valid_enum_and_refresh_existing_admission(tmp_path, legacy_store):
    path = tmp_path / "agent.yaml"
    path.write_text(f'my_agent_home: "{tmp_path}"\nfeishu_personal_idle_lock_seconds: 60\n', encoding="utf-8")
    config = load_config(path)
    spec = parameter_registry()[_POLICY]
    assert (spec.default, spec.effect, spec.range) == ("required", "immediate", "required|on_unlock|optional")
    assert spec.tier == "advanced" and spec.writable and spec.user_editable
    assert not admission_from_config(config, _ACTOR).allowed

    command = parse_conversation_control(f"/settings set {_POLICY} ON_UNLOCK")
    assert command is not None
    assert "on_unlock" in run_settings_control(config, command)
    assert admission_from_config(config, _ACTOR).allowed
    assert admission_from_config(config, "ou_m5_locked").requires_username_setup

    paths = replace(home_paths(tmp_path), owner_provider="local", owner_kind="main", owner_id="main")
    tool = UserConfigTool(SimpleNamespace(config=config, home_paths=paths))
    view = tool.execute({"action": "view", "key": _POLICY})
    assert view.ok and json.loads(view.output)["parameter"]["running_value"] == "on_unlock"
    changed = tool.execute({"action": "set", "key": _POLICY, "value": "optional"})
    assert changed.ok, changed.output
    locked = admission_from_config(config, "ou_m5_locked")
    assert locked.locked and not locked.requires_username_setup

    before = path.read_bytes()
    invalid = tool.execute({"action": "set", "key": _POLICY, "value": "invalid_policy"})
    assert not invalid.ok and "required/on_unlock/optional" in invalid.output
    assert path.read_bytes() == before
    path.write_bytes(before.replace(b'"optional"', b'"invalid_policy"'))
    invalid_config = load_config(path)
    assert invalid_config.feishu_login_username_policy == "required"
    assert any(_POLICY in warning and "invalid_policy" in warning for warning in invalid_config.config_warnings)
