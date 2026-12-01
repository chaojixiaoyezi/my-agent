"""在真实 Gateway HTTP 与权限文件上验证受管身份解析以及 CAS。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from urllib.parse import urlencode

from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import remember_provider_display_names
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_gateway_admin_network_egress import _CANARY, _ROUTE
from agent_py_agent.tests.test_gateway_admin_network_egress import gateway as gateway

_IDENTITY_FIELDS = {"owner_id", "open_id", "login_username", "display_name"}
_OPEN_ID = "ou_net_first"
_NAME = "网络策略 用户"
_DB_SECRET = "fixture-lock-hash-never-return"


def _get(gateway, selector, **kwargs):
    return gateway.request(f"{_ROUTE}/get?" + urlencode({"owner_id": selector}), **kwargs)


def _new_feishu(root, open_id, name):
    owner = ensure_owner_home(root, OwnerIdentity.provider_user("feishu", open_id))
    remember_provider_display_names(home_paths(root), provider="feishu", names={open_id: name})
    return owner


def _assert_identity(policy, expected):
    assert {key: policy[key] for key in _IDENTITY_FIELDS} == expected
    assert not {"password", "password_hash", "home", "permissions_json", "path"} & policy.keys()
    assert _DB_SECRET not in json.dumps(policy)


def test_m5_network_four_selectors_share_file_and_audit(gateway):
    root = gateway.root
    owner = _new_feishu(root, _OPEN_ID, _NAME)
    store = SessionLockStore(root / "session_lock" / "private_chat_locks.db")
    store.write_credentials(_OPEN_ID, login_username="net.fixture", password_hash=_DB_SECRET)
    before_neighbor = gateway.other.permissions_json.read_bytes()
    doc = json.loads(owner.permissions_json.read_text())
    doc["fixture_private_key"] = _CANARY
    owner.permissions_json.write_text(json.dumps(doc), encoding="utf-8")
    identity = {"owner_id": owner.owner_id, "open_id": _OPEN_ID, "login_username": "net.fixture", "display_name": _NAME}
    candidates = ("NeT.FiXtUrE", _NAME, _OPEN_ID, owner.owner_id)
    for selector in candidates:
        status, body = _get(gateway, selector)
        assert status == 200
        _assert_identity(body["policy"], identity)
        assert body["policy"]["permissions_sha256"] == hashlib.sha256(owner.permissions_json.read_bytes()).hexdigest()

    status, body = gateway.request(_ROUTE)
    assert status == 200
    _assert_identity(next(row for row in body["entries"] if row["owner_id"] == owner.owner_id), identity)

    digest = hashlib.sha256(owner.permissions_json.read_bytes()).hexdigest()
    for sequence, selector in enumerate(candidates, start=1):
        # 可变标识写入须绑定读取回执的规范 owner_id，防止账号名/显示名改指他人后误写。
        update = {"owner_id": selector, "expected_sha256": digest, "enabled": bool(sequence % 2),
                  "egress": {"mode": "allowlist", "allow": [f"node{sequence}.example"]},
                  "expected_owner_id": owner.owner_id}
        status, body = gateway.request(f"{_ROUTE}/update", update)
        assert status == 200 and body["changed"] and body["effect_outcome"] == "committed"
        policy = body["policy"]
        _assert_identity(policy, identity)
        content = owner.permissions_json.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        assert policy["permissions_sha256"] == digest
        doc = json.loads(content)
        assert doc["network"] == {"enabled": update["enabled"], "egress": update["egress"]}
        assert doc["fixture_private_key"] == _CANARY
        status, error = gateway.request(f"{_ROUTE}/update", {**update, "owner_id": owner.owner_id})
        assert status == 409 and error["error_code"] == "OWNER_PERMISSIONS_CONFLICT"
        assert error["permissions_sha256"] == digest and error["effect_outcome"] == "not_started"
        assert owner.permissions_json.read_bytes() == content
    assert gateway.other.permissions_json.read_bytes() == before_neighbor

    duplicate = _new_feishu(root, "ou_net_duplicate", _NAME)
    store.write_credentials(duplicate.identity.owner_id, login_username="net.other", password_hash=_DB_SECRET)
    local_store = LocalUserStore(root)
    LocalUserLifecycle(local_store).create(
        "fixture-net-local", display_name=_NAME, idempotency_key="create-fixture-net-local",
    )
    local_id = "local/fixture-net-local"
    local = local_store.owner_home("fixture-net-local").permissions_json
    targeted_policies = (owner.permissions_json, duplicate.permissions_json, local)
    before = [path.read_bytes() if path.exists() else None for path in targeted_policies]
    status, local_view = _get(gateway, "FIXTURE-NET-LOCAL")
    assert status == 200
    assert local_view["policy"]["owner_id"] == local_id
    assert local_view["policy"]["user_id"] == "fixture-net-local"
    assert local_view["policy"]["display_name"] == _NAME
    request = {"owner_id": _NAME, "expected_sha256": digest, "enabled": True, "egress": None}
    denied, body = gateway.request(f"{_ROUTE}/update", request, headers={})
    assert denied == 403 and "candidates" not in body
    for status, error in (_get(gateway, _NAME), gateway.request(f"{_ROUTE}/update", request)):
        assert status == 409 and error["error_code"] == "OWNER_IDENTITY_AMBIGUOUS"
        assert error["effect_outcome"] == "not_started"
        assert {row["owner_id"] for row in error["candidates"]} == {owner.owner_id, duplicate.owner_id, local_id}
        assert all(row.keys() == _IDENTITY_FIELDS for row in error["candidates"])
        assert "login_username" in error["next_action"] and "owner_id" in error["next_action"]
        assert _DB_SECRET not in json.dumps(error)
    assert [path.read_bytes() if path.exists() else None for path in targeted_policies] == before
    for selector in ("NeT.FiXtUrE", _OPEN_ID):
        status, body = _get(gateway, selector)
        assert status == 200
        _assert_identity(body["policy"], identity)
        status, body = gateway.request(f"{_ROUTE}/update", {**update, "owner_id": selector, "expected_sha256": digest})
        assert status == 200 and body["changed"] is False
        _assert_identity(body["policy"], identity)

    status, audit = gateway.request(f"{_ROUTE}/audit?" + urlencode({"owner_id": "NeT.FiXtUrE"}))
    assert status == 200 and len(audit["entries"]) == 4
    assert {entry["owner_id"] for entry in audit["entries"]} == {owner.owner_id}
    assert {entry["actor_owner_id"] for entry in audit["entries"]} == {"local/main"}


def test_m5_network_old_db_is_read_only_in_list_and_get(gateway):
    owner = _new_feishu(gateway.root, _OPEN_ID, _NAME)
    path = gateway.root / "session_lock" / "private_chat_locks.db"
    path.parent.mkdir()
    with sqlite3.connect(path) as conn:
        conn.execute("""CREATE TABLE private_chat_locks (
            user_id TEXT PRIMARY KEY, password_hash TEXT, last_activity_at REAL, updated_at REAL,
            card_nonce TEXT NOT NULL DEFAULT '', card_status TEXT NOT NULL DEFAULT '')""")
        conn.execute("INSERT INTO private_chat_locks(user_id,password_hash) VALUES (?, ?)", (_OPEN_ID, _DB_SECRET))
    before = path.read_bytes()
    identity = {"owner_id": owner.owner_id, "open_id": _OPEN_ID, "login_username": None, "display_name": _NAME}
    status, view = _get(gateway, _OPEN_ID)
    assert status == 200
    _assert_identity(view["policy"], identity)
    status, view = gateway.request(_ROUTE)
    assert status == 200
    _assert_identity(next(row for row in view["entries"] if row["owner_id"] == owner.owner_id), identity)
    assert path.read_bytes() == before


def test_m5_network_canonical_owner_still_works_with_damaged_identity_index(gateway):
    owner = _new_feishu(gateway.root, _OPEN_ID, _NAME)
    index = gateway.root / "identity" / "provider_identity" / "feishu.jsonl"
    index.write_text(_DB_SECRET, encoding="utf-8")

    status, blocked = _get(gateway, _NAME)
    assert status == 503 and blocked["error_code"] == "OWNER_IDENTITY_STORE_UNAVAILABLE"
    assert blocked["effect_outcome"] == "not_started"
    assert _DB_SECRET not in json.dumps(blocked)
    status, response = _get(gateway, owner.owner_id)
    assert status == 200
    policy = response["policy"]
    assert policy["owner_id"] == owner.owner_id and policy["display_name"] is None
    assert policy["identity_load_errors"][0]["code"] == "OWNER_IDENTITY_STORE_UNAVAILABLE"
    assert _DB_SECRET not in json.dumps(policy)

    request = {"owner_id": owner.owner_id, "expected_sha256": policy["permissions_sha256"],
               "enabled": False, "egress": None}
    status, updated = gateway.request(f"{_ROUTE}/update", request)
    assert status == 200 and updated["changed"] is True
    assert updated["policy"]["owner_id"] == owner.owner_id
    assert updated["policy"]["network"]["enabled"] is False
    assert index.read_text() == _DB_SECRET


def test_m5_network_list_batches_feishu_usernames_for_the_page(gateway, monkeypatch):
    root = gateway.root
    owners = [_new_feishu(root, f"ou_net_batch{index}", f"批量用户 {index}") for index in range(2)]
    store = SessionLockStore(root / "session_lock" / "private_chat_locks.db")
    store.write_credentials(owners[0].identity.owner_id, login_username="batch.first", password_hash=_DB_SECRET)
    original = SessionLockStore.login_usernames
    observed = []

    def capture_batch(self, user_ids):
        observed.append(tuple(user_ids))
        return original(self, user_ids)

    def deny_single_lookup(self, user_id):
        raise AssertionError("当前页的账号已读取，不能逐位再打开密码库")

    monkeypatch.setattr(SessionLockStore, "login_usernames", capture_batch)
    monkeypatch.setattr(SessionLockStore, "login_username", deny_single_lookup)
    status, response = gateway.request(_ROUTE + "?limit=10")
    assert status == 200
    views = {row["owner_id"]: row for row in response["entries"]}
    assert views[owners[0].owner_id]["login_username"] == "batch.first"
    assert views[owners[1].owner_id]["login_username"] is None
    assert observed == [tuple(owner.identity.owner_id for owner in owners)]


def test_m5_network_bare_main_matches_display_name_without_targeting_admin(gateway):
    owner = _new_feishu(gateway.root, _OPEN_ID, "main")
    admin_before = gateway.main.permissions_json.read_bytes()
    status, response = _get(gateway, "main")
    assert status == 200 and response["policy"]["owner_id"] == owner.owner_id
    # 可变标识写入须绑定读取回执的规范 owner_id，防止账号名/显示名改指他人后误写。
    request = {"owner_id": "main", "expected_sha256": response["policy"]["permissions_sha256"],
               "enabled": False, "egress": None, "expected_owner_id": response["policy"]["owner_id"]}
    status, updated = gateway.request(f"{_ROUTE}/update", request)
    assert status == 200 and updated["policy"]["owner_id"] == owner.owner_id
    assert gateway.main.permissions_json.read_bytes() == admin_before

    duplicate = _new_feishu(gateway.root, "ou_net_main_duplicate", "main")
    status, rejected = gateway.request(f"{_ROUTE}/update", request)
    assert status == 409 and rejected["error_code"] == "OWNER_IDENTITY_AMBIGUOUS"
    assert rejected["effect_outcome"] == "not_started"
    assert {row["owner_id"] for row in rejected["candidates"]} == {owner.owner_id, duplicate.owner_id}
    assert gateway.main.permissions_json.read_bytes() == admin_before
