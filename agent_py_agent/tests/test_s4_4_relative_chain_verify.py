"""S4-4 / V2-W7：目录链改为相对验证。

锁定：
- SQLite 投影读的父链 verify() 每级只做一次单分量 no-follow 观测（相对已持有的上一级 FD），整读的内核路径分量随深度线性增长；
- 文件 snapshot 读（read_bytes_snapshot_beneath 等）整条祖先链只从根走一次，每读的 open/系统调用随深度线性增长；
- 读期间祖先被 rename 或换成 symlink 仍被检出（不能退化为只 fstat 已持有的 FD，C16）；
- 平台不支持 os.stat(dir_fd=...) 时 verify 退回绝对路径 lstat；_supports_dir_fd 为假时 snapshot 读仍走原 portable/拒绝分支。
"""
from __future__ import annotations

import collections
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs as fs
from agent_py_agent.agent.io import readonly_sqlite as ro
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)

pytestmark = pytest.mark.skipif(os.name == "nt" or not fs._supports_dir_fd(), reason="POSIX dir_fd semantics only")


# 函数用途: 返回 len(parts) == depth 的私有目录，不足时逐级补 dN。
def _nested(base: Path, depth: int) -> Path:
    parent, index = base, 0
    while len(parent.parts) < depth:
        parent, index = parent / f"d{index}", index + 1
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return parent


# 函数用途: 建一个带代次侧车的 WAL 投影库（与网关读形状一致）。
def _projection(parent: Path) -> Path:
    path = parent / "projection.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE proof(value INTEGER)")
        db.execute("INSERT INTO proof VALUES (17)")
        db.commit()
    os.chmod(path, 0o600)
    path.with_name(path.name + ".generation.lock").touch(mode=0o600)
    return path


def _read(path):
    with readonly_sqlite_connection(path, blocking=False) as db:
        return db.execute("SELECT value FROM proof").fetchone()


# 类用途: 计数 os.open/stat/lstat/fstat/close 及其路径参数隐含的内核分量查找；按调用栈归属到 readonly_sqlite 的 verify()。
class _Syscalls:
    NAMES = ("open", "stat", "lstat", "fstat", "close")

    def __init__(self, monkeypatch):
        self.counts = collections.Counter()
        self.enabled = False
        wrappers = {}
        for name in self.NAMES:
            original = getattr(os, name)

            def wrapper(*args, _name=name, _original=original, **kwargs):
                if self.enabled:
                    self._record(_name, args, kwargs)
                return _original(*args, **kwargs)

            wrappers[original] = wrapper
            monkeypatch.setattr(os, name, wrapper)
        for group in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            current = getattr(os, group)
            monkeypatch.setattr(os, group, set(current) | {wrappers[f] for f in current if f in wrappers})
        trust = ro._ensure_trusted_ancestor

        def counted_trust(*args, **kwargs):
            if self.enabled and sys._getframe(1).f_code.co_name == "verify":
                self.counts["verify_levels"] += 1
            return trust(*args, **kwargs)

        monkeypatch.setattr(ro, "_ensure_trusted_ancestor", counted_trust)

    def _record(self, name, args, kwargs):
        self.counts[name] += 1
        self.counts["syscalls"] += 1
        components = 0
        if name != "fstat" and args and not isinstance(args[0], int):
            text = os.fsdecode(os.fspath(args[0]))
            names = [part for part in text.split("/") if part]
            relative = kwargs.get("dir_fd") is not None and not text.startswith("/")
            components = max(1, len(names)) if relative else 1 + len(names)
        self.counts["components"] += components
        frame = sys._getframe(2)
        for _ in range(5):  # 3.12 的 Path.lstat 经 Path.stat 再到 os.stat，比 3.14 多两层
            if frame is None:
                break
            if frame.f_code.co_name == "verify" and frame.f_code.co_filename.endswith("readonly_sqlite.py"):
                self.counts["verify_syscalls"] += 1
                self.counts["verify_components"] += components
                break
            frame = frame.f_back

    def measure(self, action):
        self.counts.clear()
        self.enabled = True
        try:
            action()
        finally:
            self.enabled = False
        return dict(self.counts)


def test_projection_verify_is_one_single_component_lookup_per_level(tmp_path, monkeypatch):
    parent = _nested(tmp_path, max(10, len(tmp_path.parts) + 3))
    path = _projection(parent)
    depth = len(parent.parts)
    assert _read(path) == (17,)
    counter = _Syscalls(monkeypatch)
    counts = counter.measure(lambda: _read(path))
    verifies, remainder = divmod(counts["verify_levels"], depth)
    # POSIX 只在打开前完整核验一次，打开后和读后核对主库身份。
    assert remainder == 0 and verifies == 1, counts
    # 旧实现：每级绝对路径 lstat + fstat（再加一次末级 fstat），内核每次从根重走 → O(深度²)。
    assert counts["verify_syscalls"] == verifies * depth, counts
    assert counts["verify_components"] == verifies * depth, counts


def test_projection_read_path_walk_grows_linearly_with_depth(tmp_path, monkeypatch):
    shallow_parent = _nested(tmp_path / "a", max(8, len(tmp_path.parts) + 2))
    deep_parent = _nested(tmp_path / "b", len(shallow_parent.parts) + 6)
    shallow, deep = _projection(shallow_parent), _projection(deep_parent)
    assert _read(shallow) == _read(deep) == (17,)
    counter = _Syscalls(monkeypatch)
    low = counter.measure(lambda: _read(shallow))
    high = counter.measure(lambda: _read(deep))
    added = len(deep_parent.parts) - len(shallow_parent.parts)
    # 线性：每加一级目录，整读多出的系统调用与内核分量查找都有常数上界（旧实现分量增量随深度增长，d=8 时约 70/级）。
    assert high["syscalls"] - low["syscalls"] <= 8 * added, (low, high)
    assert high["components"] - low["components"] <= 36 * added, (low, high)


def _snapshot_tree(root: Path, k: int):
    parts = tuple(f"s{i}" for i in range(k - 1)) + ("leaf.json",)
    root.joinpath(*parts[:-1]).mkdir(parents=True, mode=0o700)
    root.joinpath(*parts).write_bytes(b"{}")
    return parts


def test_snapshot_read_opens_ancestor_chain_linearly(tmp_path, monkeypatch):
    shallow, deep = _snapshot_tree(tmp_path / "a", 6), _snapshot_tree(tmp_path / "b", 12)
    counter = _Syscalls(monkeypatch)

    def read(root, parts):
        snapshot = fs.read_bytes_snapshot_beneath(root, parts, max_bytes=64, require_dir_fd=True)
        assert snapshot is not None and snapshot.content == b"{}"

    low = counter.measure(lambda: read(tmp_path / "a", shallow))
    high = counter.measure(lambda: read(tmp_path / "b", deep))
    # 旧实现每个 prefix 各从根重走：opens = 1.5k(k+1)+1（k=6 时 64、k=12 时 235）。
    assert low["open"] <= 3 * len(shallow) + 2 and high["open"] <= 3 * len(deep) + 2, (low, high)
    assert high["syscalls"] - low["syscalls"] <= 16 * (len(deep) - len(shallow)), (low, high)


def _swap_for_symlink(directory: Path) -> None:
    real = directory.with_name(directory.name + "-real")
    directory.rename(real)
    directory.symlink_to(real.name, target_is_directory=True)


@pytest.mark.parametrize(("change", "reason"), [
    ("rename_away", "projection_file_missing"),
    ("rename_and_recreate", "projection_path_unverified"),
    ("symlink_swap", "projection_path_unverified"),
])
def test_ancestor_changed_during_projection_read_is_detected(tmp_path, monkeypatch, change, reason):
    parent = _nested(tmp_path, max(10, len(tmp_path.parts) + 4))
    path = _projection(parent)
    ancestor = parent.parent.parent
    with pytest.raises(ProjectionReadUnavailableError) as caught:
        with readonly_sqlite_connection(path, blocking=False) as db:
            assert db.execute("SELECT value FROM proof").fetchone() == (17,)
            if change == "symlink_swap":
                _swap_for_symlink(ancestor)
            else:
                ancestor.rename(ancestor.with_name(ancestor.name + "-moved"))
                if change == "rename_and_recreate":
                    ancestor.mkdir(mode=0o700)
    assert caught.value.reason == reason


@pytest.mark.parametrize("change", ["rename_away", "symlink_swap"])
def test_ancestor_changed_during_snapshot_read_is_detected(tmp_path, monkeypatch, change):
    parts = _snapshot_tree(tmp_path, 6)
    ancestor = tmp_path.joinpath(*parts[:2])
    original = fs._read_snapshot_leaf

    def leaf(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == "symlink_swap":
            _swap_for_symlink(ancestor)
        else:
            ancestor.rename(ancestor.with_name(ancestor.name + "-moved"))
        return result

    monkeypatch.setattr(fs, "_read_snapshot_leaf", leaf)
    expected = fs.NoFollowPathError if change == "symlink_swap" else FileNotFoundError
    with pytest.raises(expected):
        fs.read_bytes_snapshot_beneath(tmp_path, parts, max_bytes=64, require_dir_fd=True)


def test_projection_verify_falls_back_to_absolute_lstat_without_stat_dir_fd(tmp_path, monkeypatch):
    parent = _nested(tmp_path, max(10, len(tmp_path.parts) + 4))
    path = _projection(parent)
    original = os.stat

    def stat_without_dir_fd(*args, **kwargs):
        if kwargs.get("dir_fd") is not None and sys._getframe(1).f_code.co_name == "_chain_level_stat":
            raise NotImplementedError("dir_fd unavailable on this platform")
        return original(*args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_without_dir_fd)
    monkeypatch.setattr(ro, "_STAT_BY_DIR_FD", False)
    assert _read(path) == (17,)
    with pytest.raises(ProjectionReadUnavailableError) as caught:
        with readonly_sqlite_connection(path, blocking=False) as db:
            assert db.execute("SELECT value FROM proof").fetchone() == (17,)
            _swap_for_symlink(parent.parent)
    assert caught.value.reason == "projection_path_unverified"


def test_snapshot_reads_keep_portable_contract_when_dir_fd_is_simulated_unavailable(tmp_path, monkeypatch):
    parts = _snapshot_tree(tmp_path, 6)
    original = fs._supports_dir_fd
    for module in list(sys.modules.values()):
        if getattr(module, "_supports_dir_fd", None) is original:
            monkeypatch.setattr(module, "_supports_dir_fd", lambda: False)
    portable = fs.inspect_file_snapshot_beneath(tmp_path, parts)
    assert portable is not None and portable.stat.st_size == 2
    assert fs.read_bytes_snapshot_beneath(tmp_path, parts, max_bytes=64).content == b"{}"
    with pytest.raises(fs.NoFollowPathError, match="strict no-follow"):
        fs.read_bytes_snapshot_beneath(tmp_path, parts, max_bytes=64, require_dir_fd=True)
    with pytest.raises(fs.NoFollowPathError, match="strict no-follow"):
        fs.read_bytes_beneath(tmp_path, parts, snapshot_retries=1)
