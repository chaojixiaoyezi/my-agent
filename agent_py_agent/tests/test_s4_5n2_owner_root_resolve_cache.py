"""S4-5n2：owner 根解析与会话库去重复用规范路径解析结果——结果与 resolve() 相同，重复调用不再逐级 lstat。"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.io import verified_read_cache
from agent_py_agent.agent.user_space import owner_resolver
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)

_FS_NAMES = ("stat", "lstat", "fstat", "open")


@pytest.fixture(autouse=True)
def _clean_cache():
    verified_read_cache.clear_verified_read_cache()
    yield
    verified_read_cache.clear_verified_read_cache()


# LLM: 计数替身只在上下文内生效；替身登记进 supports_* 以保持 dir_fd / follow_symlinks 能力判断，退出时一并还原。
# 函数用途: 统计一段代码里的 os.stat/lstat/fstat/open 与 os.path.realpath 调用次数。
@contextmanager
def _count_fs():
    counts = dict.fromkeys((*_FS_NAMES, "realpath"), 0)
    added = []
    with pytest.MonkeyPatch.context() as monkeypatch:
        def wrap(module, attr, label):
            real = getattr(module, attr)

            def stand_in(*args, **kwargs):
                counts[label] += 1
                return real(*args, **kwargs)

            for capability in (os.supports_dir_fd, os.supports_fd, os.supports_follow_symlinks):
                if real in capability:
                    capability.add(stand_in)
                    added.append((capability, stand_in))
            monkeypatch.setattr(module, attr, stand_in)

        for name in _FS_NAMES:
            wrap(os, name, name)
        wrap(os.path, "realpath", "realpath")
        try:
            yield counts
        finally:
            for capability, stand_in in added:
                capability.discard(stand_in)


def _deep_root(tmp_path: Path) -> Path:
    root = tmp_path.joinpath(*(f"level{index}" for index in range(12)), "home")
    root.mkdir(parents=True)
    return root


def test_owner_home_location_matches_resolve_and_repeats_without_realpath(tmp_path):
    root = _deep_root(tmp_path)
    alias = tmp_path / "alias"
    os.symlink(root, alias)
    identity = OwnerIdentity.local_user("alice")
    expected = Path(alias).expanduser().resolve()
    first = resolve_owner_home_location(alias, identity)
    assert first.root == expected and first.owner_home_dir == owner_resolver._owner_home_dir(expected, identity)
    with _count_fs() as counts:
        again = resolve_owner_home_location(alias, identity)
    assert again == first
    assert counts["realpath"] == 0 and sum(counts[name] for name in _FS_NAMES) <= 4


def test_owner_home_location_follows_a_retargeted_root_link(tmp_path):
    first_root, second_root = _deep_root(tmp_path / "a"), _deep_root(tmp_path / "b")
    alias = tmp_path / "alias"
    os.symlink(first_root, alias)
    assert resolve_owner_home_location(alias).root == first_root.resolve()
    alias.unlink()
    os.symlink(second_root, alias)
    assert resolve_owner_home_location(alias).root == second_root.resolve()


def test_owner_home_location_for_a_missing_root_is_plain_resolve(tmp_path):
    missing = tmp_path / "not-yet" / "home"
    assert resolve_owner_home_location(missing).root == missing.resolve()
    missing.mkdir(parents=True)
    assert resolve_owner_home_location(missing).root == missing.resolve()


def test_store_roots_are_deduplicated_by_canonical_path_without_realpath_on_repeat(tmp_path):
    owner_home = _deep_root(tmp_path)
    workspace = owner_home / "workspace" / "runtime" / "workspaces" / "main-1" / "conversations"
    workspace.mkdir(parents=True)
    (owner_home / "data").mkdir()
    os.symlink(workspace, owner_home / "data" / "conversations")
    (owner_home / "conversations").mkdir()
    roots = owner_wake_discovery.existing_conversation_store_roots(owner_home)
    assert sorted(str(root.resolve()) for root in roots) == sorted({str(workspace.resolve()),
                                                                     str((owner_home / "conversations").resolve())})
    with _count_fs() as counts:
        assert owner_wake_discovery.existing_conversation_store_roots(owner_home) == roots
    assert counts["realpath"] == 0
