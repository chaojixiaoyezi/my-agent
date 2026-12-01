"""账号登记目录条目（账号锁、登录名别名锁）超过一万后，无类型目标与显示名仍须完整解析，不能永久 503。"""
from __future__ import annotations

import os

import pytest

from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.identity_store import remember_provider_display_names
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.managed_owner_identity import (
    ManagedOwnerIdentityError,
    resolve_managed_owner_target,
)

_RESERVATIONS = 10_050


# 函数用途: 建两个本地账号和一个飞书 owner，再按真实别名预留留下的锁文件形状铺满登记目录。
def _crowded_registry(root):
    store = LocalUserStore(root)
    lifecycle = LocalUserLifecycle(store)
    lifecycle.create("alice", display_name="Alice Local", password="Example123", idempotency_key="c5_scale_create_alice")
    lifecycle.create("bob", display_name="共享名", password="Example123", idempotency_key="c5_scale_create_bob")
    (root / "owners/providers/feishu/users/ou_scale").mkdir(parents=True)
    assert remember_provider_display_names(home_paths(root), provider="feishu", names={"ou_scale": "Feishu Scale"}) == 1
    directory = root / "local_users"
    before = set(os.listdir(directory))
    # 登录名别名预留与本地账号创建共用同一把按文件名的跨进程锁；锁文件留在登记目录里。
    with store.locked(("local_users", "first-alias.json")):
        pass
    (lock_name,) = set(os.listdir(directory)) - before
    suffix = lock_name.removeprefix("first-alias.json")
    for index in range(_RESERVATIONS):
        os.close(os.open(directory / f"alias-{index:05d}.json{suffix}", os.O_CREAT | os.O_WRONLY, 0o600))
    assert len(os.listdir(directory)) > _RESERVATIONS
    return store, lifecycle


@pytest.mark.parametrize(("selector", "owner_id"), [
    ("Alice Local", "local/alice"),
    ("display_name:Alice Local", "local/alice"),
    ("alice", "local/alice"),
    ("ou_scale", "providers/feishu/users/ou_scale"),
    ("Feishu Scale", "providers/feishu/users/ou_scale"),
])
def test_untyped_and_display_targets_resolve_in_a_crowded_registry(tmp_path, selector, owner_id):
    _crowded_registry(tmp_path)
    assert resolve_managed_owner_target(tmp_path, selector) == owner_id


def test_crowded_registry_still_reports_every_display_name_candidate(tmp_path):
    _store, lifecycle = _crowded_registry(tmp_path)
    lifecycle.create("carol", display_name="共享名", password="Example123", idempotency_key="c5_scale_create_carol")
    with pytest.raises(ManagedOwnerIdentityError) as ambiguous:
        resolve_managed_owner_target(tmp_path, "共享名")
    assert ambiguous.value.code == "OWNER_IDENTITY_AMBIGUOUS"
    assert sorted(item["owner_id"] for item in ambiguous.value.details["candidates"]) == ["local/bob", "local/carol"]
