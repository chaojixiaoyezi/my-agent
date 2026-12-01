"""网络策略写入按可变标识（账号名/显示名）定位时，须绑定读取时的规范 owner，改绑后不得改写另一个 owner。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.gateway_parts.network_egress_admin import (
    NetworkEgressAdminError,
    get_owner_network,
    update_owner_network,
)
from agent_py_agent.agent.session_lock.store import SessionLockStore
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.identity_store import remember_provider_display_names
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

_ALIAS = "alice.one"


# 函数用途: 建两个飞书 owner，A 持有登录账号名 alice.one 和显示名；两者都还没有权限文件（摘要同为 absent）。
def _two_owners(tmp_path):
    paths = ensure_my_agent_home(tmp_path / "home")
    first = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_first"))
    second = ensure_owner_home(paths.root, OwnerIdentity.provider_user("feishu", "ou_second"))
    assert remember_provider_display_names(paths, provider="feishu",
                                           names={"ou_first": "张三", "ou_second": "李四"}) == 2
    store = SessionLockStore(paths.root / "session_lock" / "private_chat_locks.db")
    store.write_credentials("ou_first", login_username=_ALIAS, password_hash="first-private-hash")
    store.write_credentials("ou_second", login_username="bob.two", password_hash="second-private-hash")
    return paths.root, first, second, store


# 函数用途: 读取两个 owner 权限文件的原始字节（不存在记为 None），证明拒绝路径零写入。
def _permission_bytes(*owners):
    return tuple(owner.permissions_json.read_bytes() if owner.permissions_json.exists() else None for owner in owners)


def _update(root, target, digest, **extra):
    return update_owner_network(root, {"owner_id": target, "expected_sha256": digest, "enabled": False,
                                       "egress": None, **extra}, actor_owner_id="local/main")


def test_alias_reassigned_after_read_never_writes_the_new_holder(tmp_path):
    root, first, second, store = _two_owners(tmp_path)
    read = get_owner_network(root, _ALIAS)
    assert read["owner_id"] == first.owner_id
    digest = read["permissions_sha256"] or "absent"
    assert digest == (get_owner_network(root, second.owner_id)["permissions_sha256"] or "absent")
    # 读取之后账号名改绑：A 改名，B 接手同一个账号名；两者摘要都还是 absent。
    store.write_credentials("ou_first", login_username="alice.renamed", require_existing=True)
    store.write_credentials("ou_second", login_username=_ALIAS, require_existing=True)
    before = _permission_bytes(first, second)
    with pytest.raises(NetworkEgressAdminError) as conflict:
        _update(root, _ALIAS, digest, expected_owner_id=read["owner_id"])
    assert (conflict.value.status, conflict.value.code, conflict.value.effect) == (
        409, "OWNER_PERMISSIONS_CONFLICT", "not_started")
    with pytest.raises(NetworkEgressAdminError) as unbound:
        _update(root, _ALIAS, digest)
    assert (unbound.value.status, unbound.value.field) == (422, "expected_owner_id")
    assert _permission_bytes(first, second) == before


@pytest.mark.parametrize("selector", [_ALIAS, "张三"])
def test_mutable_selector_bound_to_read_owner_updates_that_owner(tmp_path, selector):
    root, first, second, _store = _two_owners(tmp_path)
    read = get_owner_network(root, selector)
    before = _permission_bytes(second)
    report = _update(root, selector, read["permissions_sha256"] or "absent", expected_owner_id=read["owner_id"])
    assert report["changed"] and report["policy"]["owner_id"] == first.owner_id
    assert report["policy"]["network"]["enabled"] is False
    assert _permission_bytes(second) == before


@pytest.mark.parametrize("selector", ["providers/feishu/users/ou_first", "open_id:ou_first"])
def test_fixed_selectors_keep_the_original_request_shape(tmp_path, selector):
    root, first, _second, _store = _two_owners(tmp_path)
    read = get_owner_network(root, selector)
    report = _update(root, selector, read["permissions_sha256"] or "absent")
    assert report["changed"] and report["policy"]["owner_id"] == first.owner_id


def test_fixed_selector_with_mismatched_expected_owner_is_rejected(tmp_path):
    root, first, second, _store = _two_owners(tmp_path)
    before = _permission_bytes(first, second)
    with pytest.raises(NetworkEgressAdminError) as conflict:
        _update(root, first.owner_id, "absent", expected_owner_id=second.owner_id)
    assert (conflict.value.status, conflict.value.code) == (409, "OWNER_PERMISSIONS_CONFLICT")
    # 非规范形式（列表、null、账号名、open_id:）是请求形状错误：字段 422，不能误报成目标已改指的 409。
    for malformed_value in (["not", "a", "string"], None, "", _ALIAS, "open_id:ou_first", "local/BAD ID"):
        with pytest.raises(NetworkEgressAdminError) as malformed:
            _update(root, first.owner_id, "absent", expected_owner_id=malformed_value)
        assert (malformed.value.status, malformed.value.field) == (422, "expected_owner_id"), malformed_value
    assert _permission_bytes(first, second) == before
    # 固定标识同时带一致的规范 owner_id 时照常写入。
    digest = get_owner_network(root, first.owner_id)["permissions_sha256"] or "absent"
    report = _update(root, "open_id:ou_first", digest, expected_owner_id="providers/feishu/users/ou_first")
    assert report["policy"]["owner_id"] == first.owner_id
    before = _permission_bytes(first, second)
    with pytest.raises(NetworkEgressAdminError) as extra:
        _update(root, first.owner_id, "absent", unexpected=True)
    assert (extra.value.status, extra.value.field) == (422, "body")
    assert _permission_bytes(first, second) == before
