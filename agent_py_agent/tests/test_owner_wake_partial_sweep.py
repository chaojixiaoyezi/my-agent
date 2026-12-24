"""独立目录布局和部分可读的发现页；只模拟普通目录的 I/O 失败。"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.owner_activity_index import (
    OwnerActivityIndex,
    next_hint_revision,
    owner_key,
)
from agent_py_agent.agent.user_space import owner_directory_index


def test_alternate_roots_keep_distinct_bounded_snapshots(tmp_path):
    capacity = discovery._SNAPSHOT_MAX_ENTRY_COUNT
    for n in range(capacity + 2):
        owners = tmp_path / f"partition-{n}"
        home = owners / "providers/feishu/users/sample"
        home.mkdir(parents=True)
        page = discovery.discover_owner_home_page(owners)
        assert [row.home_dir for row in page.targets] == [home]
        assert len(discovery._OWNER_HOME_SNAPSHOTS) <= capacity


@pytest.mark.parametrize("key,relative", [
    (("local", "user", "member"), "local/member"),
    (("feishu", "user", "member"), "providers/feishu/users/member"),
    (("feishu", "group", "group1"), "providers/feishu/groups/group1"),
])
def test_priority_uses_the_supplied_root_without_a_sweep(tmp_path, monkeypatch, key, relative):
    owners = tmp_path / "partition"
    home = owners / relative
    home.mkdir(parents=True)
    (owners / "local/main").mkdir(parents=True)
    index = OwnerActivityIndex(tmp_path / "activity.sqlite3")
    for due in (key, ("local", "main", "main")):
        index.note_deadline(due, "runtime_wake", 1, revision=next_hint_revision())
    visited, forgotten = [], []
    binding = discovery.bind_owner_activity_index(
        owners, index, sweep_seconds=30, freshness_seconds=10, forget_owner=forgotten.append,
    )
    binding.next_sweep_at = float("inf")
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda path: visited.append(path) or "hard")
    try:
        page = binding.page(owners, limit=4, after_cursor=None)
        assert not forgotten and index.row(key)["next_wake_at"] == 1
        assert visited == [home] and [owner_key(owner) for owner in page.owners] == [key]
        assert [row.home_dir for row in discovery.discover_owner_home_page(owners).targets] == [home]
    finally:
        binding.close()


@pytest.mark.parametrize("operation,relative", [
    ("lstat", "providers/local"),
    ("lstat", "providers/local/groups"),
    ("scandir", "providers/local/groups"),
    ("lstat", "providers/local/groups/later"),
    ("lstat", "local"),
    ("lstat", "providers"),
    ("page", "."),
])
def test_partial_page_probes_due_and_readable_siblings_then_recovers(tmp_path, monkeypatch, operation, relative):
    owners = tmp_path / "owners"
    due = owners / "providers/feishu/users/z-due"
    ordinary = owners / "local/ordinary"
    later = owners / "providers/local/groups/later"
    readable = owners / "providers/feishu/users/a-readable"
    for home in (due, ordinary, later, readable):
        home.mkdir(parents=True)
    index = OwnerActivityIndex(tmp_path / "activity.sqlite3")
    key = ("feishu", "user", "z-due")
    index.note_deadline(key, "runtime_wake", 1, revision=next_hint_revision())
    complete, visited, errors = [], [], []
    binding = discovery.bind_owner_activity_index(
        owners, index, sweep_seconds=30, freshness_seconds=10,
        shared_sweep=True, on_sweep_complete=complete.append,
    )
    now = 100
    clock = SimpleNamespace(monotonic=lambda: now, time=time.time)
    monkeypatch.setattr(discovery, "time", clock)
    monkeypatch.setattr(owner_directory_index, "time", clock)
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda path: visited.append(path) or "hard")
    host, name = {"lstat": (os, "lstat"), "scandir": (os, "scandir"),
                  "page": (discovery, "discover_owner_home_page")}[operation]
    original = getattr(host, name)

    def intermittent(path, *args, **kwargs):
        if os.fspath(path) == str(owners / relative) and now < 130:
            errors.append(now)
            raise PermissionError("synthetic read failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(host, name, intermittent)
    try:
        binding.page(owners, limit=8, after_cursor=None)
        expected = {due, ordinary, later, readable}
        if operation == "page":
            expected = {due}
        elif relative == "providers":
            expected = {ordinary}
        else:
            expected.remove(ordinary if relative == "local" else later)
        assert set(visited) == expected
        if due in expected:
            assert visited[0] == due
        assert errors and complete == [False] and binding.next_sweep_at == 130
        assert index.row(key)["next_wake_at"] == 1
        now = 129
        binding.page(owners, limit=8, after_cursor=None)
        assert complete == [False] and set(errors) == {100}
        now = 130
        visited.clear()
        binding.page(owners, limit=8, after_cursor=None)
        assert set(visited) == {due, ordinary, later, readable}
        assert complete == [False, True]
    finally:
        binding.close()


def test_incomplete_enumeration_survives_a_stream_continuation(tmp_path, monkeypatch):
    owners = tmp_path / "owners"
    bucket = owners / "providers/feishu/users"
    denied = owners / "providers/feishu/groups"
    denied.mkdir(parents=True)
    for n in range(129):
        (bucket / f"member{n}").mkdir(parents=True)
    scan = os.scandir

    def read(path):
        if path == denied:
            raise PermissionError("synthetic bucket unavailable")
        return scan(path)

    monkeypatch.setattr(os, "scandir", read)
    first = discovery.discover_owner_home_page(owners)
    assert not first.targets and first.next_cursor
    second = discovery.discover_owner_home_page(owners, after_cursor=first.next_cursor)
    assert len(second.targets) == 64 and second.next_cursor and second.incomplete
    final = discovery.discover_owner_home_page(owners, after_cursor=second.next_cursor, limit=65)
    assert len(final.targets) == 65 and final.next_cursor is None and final.incomplete
