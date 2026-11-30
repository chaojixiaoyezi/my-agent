"""用原 SQLite 和身份文件验证管理目标解析及公开投影。"""

import json
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.user_space import managed_owner_identity as managed
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import remember_provider_display_names
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_owner_identity import (
    ManagedOwnerIdentityError,
    ManagedOwnerIdentitySnapshot,
    managed_owner_identity_view,
    resolve_managed_owner_target,
)
from agent_py_agent.agent.user_space.provider_identity_projection import (
    read_provider_identity_projection,
)

_FEISHU = "providers/feishu/users/ou_test"
_INDEX = "identity/provider_identity/feishu.jsonl"
_DB = "session_lock/private_chat_locks.db"


def _feishu(root, uid="ou_test", username="alice.one", display="张三"):
    (root / "owners/providers/feishu/users" / uid).mkdir(parents=True)
    assert remember_provider_display_names(home_paths(root), provider="feishu", names={uid: display}) == 1
    store = SessionLockStore(root / _DB)
    store.write_credentials(uid, login_username=username, password_hash="private-hash")
    return store


def _local(root, *, name="其他"):
    store = LocalUserStore(root)
    service = LocalUserLifecycle(store)
    service.create("localname", display_name=name, password="Example123", idempotency_key="identity_test_local_create")
    return store


def test_identity_views_and_all_selector_forms_use_canonical_owner(tmp_path):
    _feishu(tmp_path)
    _local(tmp_path)
    for key in (_FEISHU, "ou_test", "AlIce.OnE", "张三"):
        assert resolve_managed_owner_target(tmp_path, key) == _FEISHU
    for key in ("local/localname", "local/users/localname", "LoCalName", "其他"):
        assert resolve_managed_owner_target(tmp_path, key) == "local/localname"
    assert resolve_managed_owner_target(tmp_path, "local/main") == "local/main"
    assert managed_owner_identity_view(tmp_path, "local/main") == {}
    assert managed_owner_identity_view(tmp_path, _FEISHU) == {
        "open_id": "ou_test", "login_username": "alice.one", "display_name": "张三",
    }
    assert managed_owner_identity_view(tmp_path, "local/localname") == {
        "user_id": "localname", "display_name": "其他",
    }


def test_duplicate_display_name_fails_before_effect_with_public_candidates(tmp_path):
    _feishu(tmp_path)
    _local(tmp_path, name="张三")
    _feishu(tmp_path, uid="ou_other", username="bob", display="张三")
    with pytest.raises(ManagedOwnerIdentityError) as caught:
        resolve_managed_owner_target(tmp_path, "张三")
    error = caught.value
    assert (error.code, error.status, error.outcome) == ("OWNER_IDENTITY_AMBIGUOUS", 409, "not_started")
    assert error.to_payload()["details"] == error.details
    assert error.details["effect_outcome"] == "not_started"
    assert "owner_id" in error.details["next_action"]
    assert error.details["candidates"] == [
        {"owner_id": "local/localname", "open_id": None, "login_username": "localname", "display_name": "张三"},
        {"owner_id": "providers/feishu/users/ou_other", "open_id": "ou_other", "login_username": "bob",
         "display_name": "张三"},
        {"owner_id": _FEISHU, "open_id": "ou_test", "login_username": "alice.one", "display_name": "张三"},
    ]
    assert resolve_managed_owner_target(tmp_path, "Bob") == "providers/feishu/users/ou_other"
    assert resolve_managed_owner_target(tmp_path, "ou_test") == _FEISHU


def test_old_db_projection_keeps_nullable_username_and_does_not_migrate(tmp_path):
    index = tmp_path / _DB
    index.parent.mkdir()
    with closing(sqlite3.connect(index)) as conn, conn:
        conn.execute("CREATE TABLE private_chat_locks (user_id TEXT PRIMARY KEY, password_hash TEXT)")
        conn.execute("INSERT INTO private_chat_locks VALUES ('ou_test', 'private-hash')")
    remember_provider_display_names(home_paths(tmp_path), provider="feishu", names={"ou_test": "张三"})
    before = index.read_bytes()
    assert SessionLockStore.open_existing(tmp_path).login_usernames(["ou_test", "missing"]) == {
        "ou_test": None, "missing": None,
    }
    assert resolve_managed_owner_target(tmp_path, "张三") == _FEISHU
    assert managed_owner_identity_view(tmp_path, _FEISHU) == {
        "open_id": "ou_test", "login_username": None, "display_name": "张三",
    }
    assert index.read_bytes() == before


def test_snapshot_reuses_feishu_index_and_latest_display_name(tmp_path):
    _feishu(tmp_path)
    _feishu(tmp_path, uid="ou_other", username="bob", display="王五")
    remember_provider_display_names(home_paths(tmp_path), provider="feishu", names={"ou_test": "春天"})
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_NOT_FOUND"):
        resolve_managed_owner_target(tmp_path, "张三")
    assert resolve_managed_owner_target(tmp_path, "春天") == _FEISHU
    snapshot = ManagedOwnerIdentitySnapshot(tmp_path)
    assert managed_owner_identity_view(tmp_path, _FEISHU, snapshot=snapshot)["display_name"] == "春天"
    (tmp_path / _INDEX).unlink()
    assert managed_owner_identity_view(tmp_path, "providers/feishu/users/ou_other", snapshot=snapshot)["display_name"] == "王五"


@pytest.mark.parametrize("broken_source", ["feishu_index", "feishu_symlink", "local_registry", "sqlite"])
def test_missing_catalog_coverage_fails_closed_and_explicit_id_stays_valid(tmp_path, broken_source):
    _feishu(tmp_path)
    _local(tmp_path, name="张三")
    if broken_source == "feishu_index":
        with (tmp_path / _INDEX).open("a") as handle:
            handle.write(json.dumps({"display_name": "隐藏同名"}) + "\n")
    elif broken_source == "feishu_symlink":
        ledger = tmp_path / _INDEX
        renamed = ledger.rename(tmp_path / "noncanonical-identity-ledger.jsonl")
        ledger.symlink_to(renamed)
    elif broken_source == "local_registry":
        (tmp_path / "local_users/localname.json").write_text("{", encoding="utf-8")
    else:
        path = tmp_path / _DB
        path.write_bytes(b"invalid db")
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_STORE_UNAVAILABLE") as caught:
        resolve_managed_owner_target(tmp_path, "张三" if broken_source != "sqlite" else "ALICE.ONE")
    assert caught.value.details["effect_outcome"] == "not_started"
    assert str(tmp_path) not in repr(caught.value.to_payload())
    assert resolve_managed_owner_target(tmp_path, _FEISHU) == _FEISHU
    assert resolve_managed_owner_target(tmp_path, "open_id:ou_test") == _FEISHU
    projected = managed_owner_identity_view(tmp_path, _FEISHU)
    if broken_source != "local_registry":
        assert projected["identity_load_errors"][0]["code"] == caught.value.code


def test_historical_cross_source_login_collision_fails_closed(tmp_path):
    _feishu(tmp_path)
    _local(tmp_path)
    with closing(sqlite3.connect(tmp_path / _DB)) as conn, conn:
        conn.execute("UPDATE private_chat_locks SET login_username = 'localname' WHERE user_id = 'ou_test'")
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_AMBIGUOUS") as caught:
        resolve_managed_owner_target(tmp_path, "LOCALNAME")
    assert [candidate["owner_id"] for candidate in caught.value.details["candidates"]] == ["local/localname", _FEISHU]


@pytest.mark.parametrize("open_id", ["ou_test", "ou_Test"])
def test_historical_open_id_and_username_collision_requires_typed_target(tmp_path, open_id):
    owner_id = "providers/feishu/users/" + open_id
    _feishu(tmp_path, uid=open_id)
    _feishu(tmp_path, uid="ou_other", username="bob", display="王五")
    with closing(sqlite3.connect(tmp_path / _DB)) as conn, conn:
        conn.execute("UPDATE private_chat_locks SET login_username = 'ou_test' WHERE user_id = 'ou_other'")
    for selector in (open_id, "OU_TEST"):
        with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_AMBIGUOUS") as caught:
            resolve_managed_owner_target(tmp_path, selector)
        assert {candidate["owner_id"] for candidate in caught.value.details["candidates"]} == {
            "providers/feishu/users/ou_other", owner_id,
        }
    assert resolve_managed_owner_target(tmp_path, owner_id) == owner_id
    assert resolve_managed_owner_target(tmp_path, "open_id:" + open_id) == owner_id
    assert resolve_managed_owner_target(tmp_path, "login_username:OU_TEST") == "providers/feishu/users/ou_other"


def test_display_name_and_alias_collision_requires_typed_target(tmp_path):
    _feishu(tmp_path, username="localname", display="Distinct")
    local = LocalUserLifecycle(LocalUserStore(tmp_path))
    local.create("third", display_name="localname", idempotency_key="identity_third_create")
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_AMBIGUOUS"):
        resolve_managed_owner_target(tmp_path, "localname")
    assert resolve_managed_owner_target(tmp_path, "display_name:localname") == "local/third"
    assert resolve_managed_owner_target(tmp_path, "login_username:localname") == _FEISHU


def test_list_prefetch_uses_one_readonly_connection_and_preserves_missing(tmp_path, monkeypatch):
    _feishu(tmp_path)
    _feishu(tmp_path, uid="ou_other", username="bob", display="王五")
    connections = []
    statements = []
    connect = SessionLockStore._connect

    def record_connection(self):
        conn = connect(self)
        conn.set_trace_callback(statements.append)
        connections.append(self._read_only)
        return conn

    monkeypatch.setattr(SessionLockStore, "_connect", record_connection)
    owners = [_FEISHU, "providers/feishu/users/ou_other", "providers/feishu/users/ou_missing", "local/main"]
    snapshot = ManagedOwnerIdentitySnapshot(tmp_path)
    snapshot.prefetch(iter(owners))
    assert [managed_owner_identity_view(tmp_path, owner_id, snapshot=snapshot).get("login_username")
            for owner_id in owners] == ["alice.one", "bob", None, None]
    snapshot.prefetch(owners)
    assert connections == [True]
    assert not any("password_hash" in sql or "SELECT *" in sql for sql in statements)
    with pytest.raises(ValueError, match="200"):
        SessionLockStore.open_existing(tmp_path).login_usernames(["ou_test"] * 201)
    assert connections == [True]


def test_missing_feishu_index_parent_and_lock_are_valid_absence(tmp_path):
    (tmp_path / "owners" / _FEISHU).mkdir(parents=True)
    assert resolve_managed_owner_target(tmp_path, "ou_test") == _FEISHU
    assert managed_owner_identity_view(tmp_path, _FEISHU) == {
        "open_id": "ou_test", "login_username": None, "display_name": None,
    }


def test_main_display_name_targets_ordinary_user(tmp_path):
    _local(tmp_path, name="main")
    assert resolve_managed_owner_target(tmp_path, "main") == "local/localname"
    assert resolve_managed_owner_target(tmp_path, "local/main") == "local/main"
    _feishu(tmp_path, display="main")
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_AMBIGUOUS") as caught:
        resolve_managed_owner_target(tmp_path, "main")
    assert {candidate["owner_id"] for candidate in caught.value.details["candidates"]} == {
        "local/localname", _FEISHU,
    }


def test_large_identity_ledger_supports_point_page_and_indexed_selector(tmp_path, monkeypatch):
    _feishu(tmp_path, uid="ou_Test")
    _feishu(tmp_path, uid="ou_other", username="bob", display="王五")
    with closing(sqlite3.connect(tmp_path / _DB)) as conn, conn:
        conn.execute("UPDATE private_chat_locks SET login_username = 'ou_test' WHERE user_id = 'ou_other'")
    names = {f"ou_historical_projection_owner_{index:05}": f"Historical identity verification number {index}"
             for index in range(5_000)}
    assert remember_provider_display_names(home_paths(tmp_path), provider="feishu", names=names) == len(names)
    path = tmp_path / _INDEX
    assert path.stat().st_size > 2 * 1024 * 1024

    def full_iteration(*args, **kwargs):
        pytest.fail("管理员点读和分页不得遍历飞书账本投影")

    projection = read_provider_identity_projection(tmp_path, "feishu")
    assert not projection.errors
    monkeypatch.setattr(type(projection), "latest_rows", full_iteration)
    loads = []

    def load(root, provider):
        loads.append((root, provider))
        return read_provider_identity_projection(root, provider)

    monkeypatch.setattr(managed, "read_provider_identity_projection", load)
    owner_id = "providers/feishu/users/ou_Test"
    other_id = "providers/feishu/users/ou_other"
    snapshot = ManagedOwnerIdentitySnapshot(tmp_path)
    snapshot.prefetch([owner_id, other_id])
    point = managed_owner_identity_view(tmp_path, owner_id, snapshot=snapshot)
    assert point == {"open_id": "ou_Test", "login_username": "alice.one", "display_name": "张三"}
    assert managed_owner_identity_view(tmp_path, other_id, snapshot=snapshot)["display_name"] == "王五"
    assert loads == [(tmp_path, "feishu")]
    assert resolve_managed_owner_target(tmp_path, "display_name:张三") == owner_id
    with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_AMBIGUOUS") as caught:
        resolve_managed_owner_target(tmp_path, "OU_TEST")
    assert {item["owner_id"] for item in caught.value.details["candidates"]} == {owner_id, other_id}


def test_conflicting_provider_tenant_rows_fail_closed_and_redact_binding(tmp_path):
    _feishu(tmp_path)
    with (tmp_path / _INDEX).open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps({
            "schema_version": "provider-identity.v1",
            "provider": "feishu", "provider_subject_id": "ou_test",
            "owner_kind": "user", "owner_id": "ou_test",
            "tenant_or_app_key": "private-tenant-key",
            "display_name": "张三", "owner_home": str(tmp_path / "private-binding"),
        }) + "\n")
    for target in ("display_name:张三", "login_username:alice.one"):
        with pytest.raises(ManagedOwnerIdentityError, match="OWNER_IDENTITY_STORE_UNAVAILABLE") as denied:
            resolve_managed_owner_target(tmp_path, target)
        assert denied.value.details["cause"] == "tenant_identity_ambiguous"
        assert denied.value.details["effect_outcome"] == "not_started"
    assert resolve_managed_owner_target(tmp_path, _FEISHU) == _FEISHU
    view = managed_owner_identity_view(tmp_path, _FEISHU)
    assert view["display_name"] is None
    assert view["login_username"] == "alice.one"
    assert "private-" not in repr(view) and str(tmp_path) not in repr(view)
