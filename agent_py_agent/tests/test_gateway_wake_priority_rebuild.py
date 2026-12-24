"""隔离目录中的唤醒提示：规范路径复核与活动库换代。"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.owner_activity_index import (
    OwnerActivityIndex,
    next_hint_revision,
    owner_key,
)


def _due(index, key, at):
    index.note_facts(key, False, False, revision=next_hint_revision())
    index.note_deadline(key, "runtime_wake", at, revision=next_hint_revision())


def test_priority_and_disk_require_directory_components(tmp_path, monkeypatch):
    owners = tmp_path / "owners"
    homes = {
        ("local", "user", "shared"): owners / "local/shared",
        ("feishu", "user", "shared"): owners / "providers/feishu/users/shared",
        ("feishu", "group", "shared"): owners / "providers/feishu/groups/shared",
    }
    index = OwnerActivityIndex(tmp_path / "activity.sqlite3")
    for key, home in homes.items():
        home.mkdir(parents=True)
        _due(index, key, 1)
    (owners / "local/main").mkdir()
    _due(index, ("local", "main", "main"), 1)
    visited = []
    binding = discovery.bind_owner_activity_index(owners, index, sweep_seconds=60, freshness_seconds=30)
    binding.next_sweep_at = float("inf")
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda home: visited.append(home) or "hard")
    try:
        normal = binding.page(owners, limit=8, after_cursor=None)
        assert {owner_key(owner) for owner in normal.hard_owners} == set(homes)
        assert set(visited) == set(homes.values())
        assert {row.home_dir for row in discovery.discover_owner_home_page(owners).targets} == set(homes.values())

        # 目录保持原样，仅替换两项的元数据响应。第三个同名身份仍须独立可用。
        refused = {owners / "local": stat.S_IFREG, owners / "providers/feishu/users": stat.S_IFLNK}
        original = os.lstat

        def metadata(path, **options):
            return SimpleNamespace(st_mode=refused[Path(path)]) if Path(path) in refused else original(path, **options)

        visited.clear()
        monkeypatch.setattr(os, "lstat", metadata)
        remaining = ("feishu", "group", "shared")
        page = binding.page(owners, limit=8, after_cursor=None)
        assert [owner_key(owner) for owner in page.hard_owners] == [remaining]
        assert visited == [homes[remaining]]
        assert [row.home_dir for row in discovery.discover_owner_home_page(owners).targets] == [homes[remaining]]
    finally:
        binding.close()


@pytest.mark.parametrize("limit", [1, 4], ids=["row-cursor", "buffered-tail"])
def test_priority_restarts_from_rebuilt_file_and_advances_on_same_file(tmp_path, monkeypatch, limit):
    owners = tmp_path / "owners"
    index = OwnerActivityIndex(tmp_path / "owner_activity.sqlite3")
    rebuilt = OwnerActivityIndex(tmp_path / "rebuilt.sqlite3")
    for destination, names in ((index, ("old1", "old2")), (rebuilt, ("new1", "new2", "new3"))):
        for name in names:
            (owners / "providers/feishu/users" / name).mkdir(parents=True)
            _due(destination, ("feishu", "user", name), 20 if name == "new3" else 10)
    binding = discovery.bind_owner_activity_index(
        owners, index, sweep_seconds=60, freshness_seconds=30, shared_sweep=True,
    )
    binding.next_sweep_at = float("inf")
    visited = []
    clock = SimpleNamespace(time=lambda: 10, monotonic=lambda: float(len(visited)))
    monkeypatch.setattr(discovery, "time", clock)
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda home: visited.append(home.name) or "hard")
    try:
        page = binding.page(owners, limit=limit, after_cursor=None)
        assert visited == ["old1"] and page.next_cursor
        # 两库都已关闭；整库重建后沿用原发现器。同库 note_facts 不得导致反复回到首行。
        rebuilt.path.replace(index.path)
        clock.time = lambda: 20
        for name in ("new1", "new2", "new3"):
            page = binding.page(owners, limit=limit, after_cursor=page.next_cursor)
            assert [owner.owner_id for owner in page.hard_owners] == [name]
        assert visited == ["old1", "new1", "new2", "new3"] and page.next_cursor is None
    finally:
        binding.close()
