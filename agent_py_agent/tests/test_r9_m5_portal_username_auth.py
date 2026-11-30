"""飞书外部门户走原 Gateway 与原 SQLite 凭据，校验别名和会话撤销。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.session_lock import service as unlock_service
from agent_py_agent.agent.session_lock.passwords import hash_password
from agent_py_agent.agent.session_lock.service import UNLOCK_MAX_FAILURES_COUNT
from agent_py_agent.agent.user_space import user_auth
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests.test_local_user_auth_and_password_api import (
    NEW_PASSWORD,
    PASSWORD,
    feishu_user,
)
from agent_py_agent.tests.test_plugin_host_gateway_composition import production_call
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_host as production_host,
)
from agent_py_agent.tests.test_plugin_host_v2_grants import http_request


def login(root, identifier, password=PASSWORD):
    return user_auth.authenticate_user(root, account_source="feishu", user_id=identifier, password=password)


def test_feishu_alias_login_uses_original_owner_and_credential_revisions(tmp_path):
    home, store, _ = feishu_user(tmp_path)
    marker = home.workspace_dir / "original.txt"
    stable_id = "providers/feishu/users/ou_first"
    legacy = login(tmp_path, stable_id)
    assert legacy.login_username is None

    store.write_credentials("ou_first", login_username="Alice.One")
    original = login(tmp_path, "  ALICE.ONE  ")
    assert login(tmp_path, "ou_first").revision == original.revision
    assert original.public_view() == {
        **legacy.public_view(),
        "session_token": original.session_token,
        "open_id": "ou_first",
        "login_username": "alice.one",
        "revision": original.revision,
        "issued_at": original.issued_at,
        "expires_at": original.expires_at,
    }
    assert original.owner_id == stable_id and original.display_name == "同名"
    store.record_activity("ou_first")
    assert user_auth.verify_user_session(tmp_path, original.session_token) == original

    store.write_credentials("ou_first", login_username="alice.two")
    renamed = login(tmp_path, "alice.two")
    store.write_credentials("ou_first", clear_username=True)
    cleared = login(tmp_path, stable_id)
    store.write_credentials("ou_first", login_username="alice.one")
    rebound = login(tmp_path, "alice.one")
    store.write_credentials("ou_first", password_hash=hash_password(NEW_PASSWORD))
    fresh = login(tmp_path, "alice.one", NEW_PASSWORD)
    assert len({s.revision for s in (legacy, original, renamed, cleared, rebound, fresh)}) == 6
    for old in (legacy, original, renamed, cleared, rebound):
        with pytest.raises(HostAPIError, match="SESSION_REVOKED"):
            user_auth.verify_user_session(tmp_path, old.session_token)
    assert user_auth.verify_user_session(tmp_path, fresh.session_token) == fresh
    assert marker.read_text() == "ou_first"
    assert not (tmp_path / "local_users/alice.one.json").exists()


def test_display_name_refresh_does_not_revoke_named_user_session(tmp_path):
    _, store, row = feishu_user(tmp_path)
    feishu_user(tmp_path, "ou_other")
    index = tmp_path / "identity/provider_identity/feishu.jsonl"
    store.write_credentials("ou_first", login_username="alice")
    session = login(tmp_path, "alice")

    with index.open("a") as output:
        output.write(json.dumps({**row, "display_name": "新显示名", "updated_at": "2026-11-30T00:00:00Z"}) + "\n")
    actual = user_auth.verify_user_session(tmp_path, session.session_token)
    assert actual.revision == session.revision and actual.display_name == "新显示名"
    with index.open("a") as output:
        output.write(json.dumps({**row, "owner_id": "ou_other"}) + "\n")
    with pytest.raises(HostAPIError, match="SESSION_REVOKED"):
        user_auth.verify_user_session(tmp_path, session.session_token)


def test_identity_projection_preserves_legacy_revision_and_detects_ledger_replacement(tmp_path):
    _, store, row = feishu_user(tmp_path, tenant="app-a")
    row["metadata"] = {"names": ["旧姓名", {"source": "display"}]}
    index = tmp_path / "identity/provider_identity/feishu.jsonl"
    canonical = (json.dumps(row) + "\n").encode()
    index.write_bytes(canonical)
    # 沿原版本口径独立计算，确认共享投影未改变已签发的修订值。
    password_fingerprint = hashlib.sha256(store.password_hash("ou_first").encode()).hexdigest()
    binding = json.dumps([row, 0, password_fingerprint], sort_keys=True, separators=(",", ":"))
    legacy_revision = int.from_bytes(hashlib.sha256(binding.encode()).digest()[:8], "big") & (2**63 - 1)
    session = user_auth.authenticate_user(tmp_path, account_source="feishu", user_id="ou_first",
                                         password=PASSWORD, tenant_or_app_key="app-a")
    assert session.revision == (legacy_revision or 1)

    replacement = index.with_suffix(".replacing")
    replacement.write_bytes(canonical + b'{"provider_subject_id":\n')
    replacement.replace(index)
    with pytest.raises(HostAPIError, match="STORE_UNAVAILABLE") as corrupt:
        user_auth.verify_user_session(tmp_path, session.session_token)
    assert corrupt.value.status == 503 and "第 2 行" in corrupt.value.message

    replacement.write_bytes(canonical)
    replacement.replace(index)
    assert user_auth.verify_user_session(tmp_path, session.session_token) == session


def test_feishu_alias_denials_retain_specific_protected_account_states(tmp_path):
    _, store, _ = feishu_user(tmp_path)
    feishu_user(tmp_path, "ou_disabled", status="disabled")
    store.write_credentials("ou_first", login_username="alice")
    store.write_credentials("ou_disabled", login_username="bob")
    failures = []
    for identifier, password in (("unknown", PASSWORD), ("未绑定", PASSWORD), ("alice", NEW_PASSWORD),
                                 ("bob", NEW_PASSWORD)):
        with pytest.raises(HostAPIError) as denied:
            login(tmp_path, identifier, password)
        failures.append((denied.value.status, denied.value.code, denied.value.message))
    assert len(set(failures)) == 1
    assert failures[0][:2] == (401, "INVALID_CREDENTIALS")
    assert "登录账号名 + 飞书解锁密码" in failures[0][2] and "/account" in failures[0][2]
    activity = store.last_activity("ou_disabled")
    with pytest.raises(HostAPIError, match="USER_DISABLED"):
        login(tmp_path, "BOB")
    assert store.last_activity("ou_disabled") == activity
    store.set_password_hash("ou_disabled", "")
    for identifier in ("bob", "ou_disabled"):
        with pytest.raises(HostAPIError, match="INVALID_CREDENTIALS"):
            login(tmp_path, identifier)
    bind_admin_channel_identity(tmp_path, "feishu", "ou_first")
    with pytest.raises(HostAPIError, match="ADMIN_OWNER_FORBIDDEN") as denied:
        login(tmp_path, "ALICE")
    assert denied.value.status == 403


def test_alias_moved_after_lookup_never_unlocks_previous_owner(tmp_path, monkeypatch):
    _, store, _ = feishu_user(tmp_path)
    feishu_user(tmp_path, "ou_other")
    store.write_credentials("ou_first", login_username="alice")
    before = store.last_activity("ou_first")
    lookup = user_auth._feishu_login_subject

    def move_alias(root, value):
        resolved = lookup(root, value)
        store.write_credentials("ou_first", clear_username=True)
        store.write_credentials("ou_other", login_username="alice")
        return resolved

    with monkeypatch.context() as patch:
        patch.setattr(user_auth, "_feishu_login_subject", move_alias)
        with pytest.raises(HostAPIError, match="INVALID_CREDENTIALS"):
            login(tmp_path, "alice")
    assert store.last_activity("ou_first") == before
    assert login(tmp_path, "alice").open_id == "ou_other"


def test_alias_rebound_during_password_check_fails_before_activity(tmp_path, monkeypatch):
    _, store, _ = feishu_user(tmp_path)
    store.write_credentials("ou_first", login_username="alice")
    before = store.last_activity("ou_first")
    original_verify = unlock_service.verify_password

    def verify_and_rebind(password, password_hash):
        verified = original_verify(password, password_hash)
        store.write_credentials("ou_first", clear_username=True)
        store.write_credentials("ou_first", login_username="alice")
        return verified

    monkeypatch.setattr(unlock_service, "verify_password", verify_and_rebind)
    with pytest.raises(HostAPIError, match="INVALID_CREDENTIALS"):
        login(tmp_path, "alice")
    assert store.last_activity("ou_first") == before
    assert not (tmp_path / "local_users/.auth_session_secret").exists()


def test_exact_open_id_keeps_precedence_over_normalized_alias(tmp_path):
    _, store, _ = feishu_user(tmp_path, "ou_other")
    store.write_credentials("ou_other", login_username="ou_first", password_hash=hash_password(NEW_PASSWORD))
    feishu_user(tmp_path)
    assert login(tmp_path, "ou_first").open_id == "ou_first"
    assert login(tmp_path, "providers/feishu/users/ou_first").open_id == "ou_first"
    for alias in ("ou_first", "OU_FIRST"):
        session = user_auth.authenticate_user(tmp_path, account_source="feishu", login_username=alias,
                                             password=NEW_PASSWORD)
        assert session.open_id == "ou_other"


def test_legacy_session_checks_are_read_only_before_login_migrates(tmp_path):
    _, store, _ = feishu_user(tmp_path)
    issued = login(tmp_path, "ou_first")
    db = tmp_path / "session_lock/private_chat_locks.db"
    stored_hash = store.password_hash("ou_first")
    db.unlink()
    with closing(sqlite3.connect(db)) as connection, connection:
        connection.execute(
            "CREATE TABLE private_chat_locks (user_id TEXT PRIMARY KEY, password_hash TEXT, "
            "last_activity_at REAL NOT NULL, updated_at REAL NOT NULL)"
        )
        connection.execute("INSERT INTO private_chat_locks VALUES (?, ?, 100.0, 100.0)", ("ou_first", stored_hash))

    assert user_auth.verify_user_session(tmp_path, issued.session_token) == issued
    with closing(sqlite3.connect(db)) as connection:
        assert {row[1] for row in connection.execute("PRAGMA table_info(private_chat_locks)")} == {
            "user_id", "password_hash", "last_activity_at", "updated_at",
        }
    actual = login(tmp_path, "ou_first")
    assert actual.revision == issued.revision and actual.login_username is None
    assert store.password_hash("ou_first") == stored_hash
    assert store.last_activity("ou_first") > 100.0


def test_real_gateway_feishu_alias_and_shared_adapter_throttle(production_host):
    server, token, owner, _ = production_host
    root = owner.root
    _, store, _ = feishu_user(root)
    store.write_credentials("ou_first", login_username="alice")

    def request(identifier, password):
        return http_request(server, token, {
            "schema": "plugin_host_call.v2",
            "action": "users.auth.login",
            "payload": {"account_source": "feishu", "user_id": identifier, "password": password},
        })

    payload = {"account_source": "feishu", "user_id": "ALICE", "password": PASSWORD}
    data = production_call(production_host, "users.auth.login", payload)
    assert data["open_id"] == "ou_first"
    assert data["owner_id"] == "providers/feishu/users/ou_first"
    assert data["login_username"] == "alice" and data["display_name"] == "同名"
    verify = {"session_token": data["session_token"]}
    assert production_call(production_host, "users.auth.verify", verify) == data
    store.write_credentials("ou_first", login_username="alice.new")
    status, revoked = http_request(server, token, {
        "schema": "plugin_host_call.v2",
        "action": "users.auth.verify",
        "payload": verify,
    })
    assert status == 401 and revoked["error"]["code"] == "SESSION_REVOKED"
    missing, retired = request("unknown", PASSWORD), request("alice", PASSWORD)
    bad_password = request("alice.new", NEW_PASSWORD)
    assert missing[0] == retired[0] == bad_password[0] == 401
    assert missing[1]["error"] == retired[1]["error"] == bad_password[1]["error"]
    assert "/account" in missing[1]["error"]["message"]

    # 网页已记一次失败。另进程使用与飞书卡相同的原 UnlockService 补足剩余失败。
    subprocess.run([
        sys.executable, "-c",
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.session_lock.service import UnlockService\n"
        "from agent_py_agent.agent.session_lock.store import SessionLockStore\n"
        "service = UnlockService(SessionLockStore.open_existing(Path(sys.argv[1]), read_only=False))\n"
        "for _ in range(int(sys.argv[2])):\n"
        "    assert not service.unlock('ou_first', 'BadSyntheticPassword55!')\n"
        "assert service.lockout_remaining('ou_first') > 0\n",
        str(root), str(UNLOCK_MAX_FAILURES_COUNT - 1),
    ], check=True, timeout=15)
    status, locked = request("ou_first", PASSWORD)
    assert status == 403 and locked["error"]["code"] == "ACCOUNT_LOCKED"


def test_real_gateway_explicit_alias_and_protected_account_denials(production_host):
    server, token, owner, _ = production_host
    _, store, _ = feishu_user(owner.root, "ou_other", status="disabled")
    store.write_credentials("ou_other", login_username="ou_first")
    feishu_user(owner.root)
    before = store.last_activity("ou_other")

    def request(**fields):
        return http_request(server, token, {
            "schema": "plugin_host_call.v2",
            "action": "users.auth.login",
            "payload": {"password": PASSWORD, **fields},
        })

    for uid in ("ou_first", "providers/feishu/users/ou_first"):
        status, result = request(account_source="feishu", user_id=uid)
        assert status == 200 and result["data"]["open_id"] == "ou_first"
    for alias in ("ou_first", "OU_FIRST"):
        status, result = request(account_source="feishu", login_username=alias)
        assert status == 403 and result["error"]["code"] == "USER_DISABLED"
    missing = request(account_source="feishu", login_username="unknown", password=NEW_PASSWORD)
    bad_password = request(account_source="feishu", login_username="ou_first", password=NEW_PASSWORD)
    assert missing[0] == bad_password[0] == 401
    assert missing[1]["error"] == bad_password[1]["error"]
    assert store.last_activity("ou_other") == before
    for arguments in (
        {"account_source": "feishu", "login_username": "ou_first", "user_id": "ou_first"},
        {"account_source": "local", "login_username": "ou_first"},
        {"login_username": "ou_first"},
        {"account_source": "feishu"},
        {"account_source": "feishu", "login_username": None},
        {"account_source": "feishu", "login_username": "ou_first", "owner_id": "local/main"},
    ):
        status, result = request(**arguments)
        assert status == 400 and result["error"]["code"] == "INVALID_SCHEMA"
