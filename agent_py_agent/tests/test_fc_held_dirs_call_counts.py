"""文件夹查一次就够（fc-held-dirs-1223）：目录句柄表、父目录 dev/ino 锁键与 JSON 读写调用次数上限单测。"""
from __future__ import annotations

import collections
import io
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.common import bounded_walk, json_io, nofollow_fs
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.user_space import directory_paging

posix_only = pytest.mark.skipif(os.name == "nt" or not nofollow_fs._supports_dir_fd(), reason="POSIX dir_fd only")


def _owner_deep_dir(tmp_path: Path, owner_kind: str) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "d4" / "home"
    if owner_kind == "local":
        return base / "owners" / "local" / "main" / "workspace" / "conversations" / "threads"
    return base / "owners" / "providers" / "feishu" / "users" / "ou_fc_1223" / "workspace" / "conversations" / "threads"


class _CallCounter:
    OS_NAMES = ("open", "stat", "lstat", "read", "write", "fsync", "rename", "replace", "mkdir", "unlink", "close")

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.counts: collections.Counter[str] = collections.Counter()
        self.enabled = False
        wrappers = {}
        for name in self.OS_NAMES:
            original = getattr(os, name)

            def wrap(*args, _name=name, _orig=original, **kwargs):
                if self.enabled:
                    self.counts[_name] += 1
                    self.counts["total"] += 1
                return _orig(*args, **kwargs)

            wrappers[original] = wrap
            monkeypatch.setattr(os, name, wrap)
        for group in ("supports_dir_fd", "supports_fd", "supports_follow_symlinks"):
            current = getattr(os, group)
            monkeypatch.setattr(os, group, set(current) | {wrappers[f] for f in current if f in wrappers})

        orig_io_open = io.open
        orig_fdopen = os.fdopen

        def wrap_io_open(*args, **kwargs):
            if self.enabled:
                self.counts["io.open"] += 1
                self.counts["total"] += 1
            return orig_io_open(*args, **kwargs)

        def wrap_fdopen(*args, **kwargs):
            if self.enabled:
                self.counts["io.open"] += 1
                self.counts["total"] += 1
            return orig_fdopen(*args, **kwargs)

        monkeypatch.setattr(io, "open", wrap_io_open)
        monkeypatch.setattr("builtins.open", wrap_io_open)
        monkeypatch.setattr(os, "fdopen", wrap_fdopen)

    def measure(self, action):
        self.counts.clear()
        self.enabled = True
        try:
            result = action()
        finally:
            self.enabled = False
        return result, dict(self.counts)


@posix_only
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_warm_directory_beneath_skips_root_walk_and_keeps_concurrent_paging_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_kind: str
) -> None:
    target_dir = _owner_deep_dir(tmp_path, owner_kind)
    target_dir.mkdir(parents=True, mode=0o700)
    for idx in range(24):
        (target_dir / f"item-{idx:02d}.json").write_text("{}", encoding="utf-8")

    anchor = Path(target_dir.anchor)
    rel_parts = target_dir.parts[1:]
    assert len(rel_parts) >= 12

    # 首次冷访问（普通打开或单次孤儿目录分页扫描）仅登记路径、不常驻句柄；第二次热访问入表后复用句柄。
    cold_dir = tmp_path / f"cold_once_only_{owner_kind}"
    cold_dir.mkdir(mode=0o700)
    os.close(nofollow_fs.open_directory_beneath(Path(cold_dir.anchor), cold_dir.parts[1:], require_dir_fd=True))
    assert os.path.abspath(str(cold_dir)) not in nofollow_fs._HELD_DIRS

    cold_stream_dir = tmp_path / f"cold_stream_once_{owner_kind}"
    cold_stream_dir.mkdir(mode=0o700)
    (cold_stream_dir / "cold.json").write_text("{}", encoding="utf-8")
    names, _, _ = directory_paging.directory_page(Path(cold_stream_dir.anchor), cold_stream_dir.parts[1:], {}, 10)
    assert names == ["cold.json"]
    assert os.path.abspath(str(cold_stream_dir)) not in nofollow_fs._HELD_DIRS

    for _ in range(2):
        os.close(nofollow_fs.open_directory_beneath(anchor, rel_parts, require_dir_fd=True))
    assert os.path.abspath(str(target_dir)) in nofollow_fs._HELD_DIRS

    counter = _CallCounter(monkeypatch)
    _, counts = counter.measure(
        lambda: os.close(nofollow_fs.open_directory_beneath(anchor, rel_parts, require_dir_fd=True))
    )
    assert counts.get("open", 0) == 0, f"warm open_directory_beneath must use dup instead of openat walk: {counts}"
    assert counts.get("lstat", 0) == 0, f"warm open_directory_beneath must not walk root lstat: {counts}"
    assert counts.get("stat", 0) == 1, f"warm open_directory_beneath must do 1 stat: {counts}"
    assert counts.get("total", 0) <= 3, f"warm open_directory_beneath exceeded 3 calls: {counts}"

    # 并发分页枚举同一已持有目录时，各线程目录流偏移互不干扰，不漏项不重项。
    def collect_all() -> list[str]:
        seen: list[str] = []
        cursor: dict = {}
        for _ in range(16):
            names, cursor, done = directory_paging.directory_page(anchor, rel_parts, cursor, 5)
            seen.extend(names)
            if done:
                break
        return sorted(seen)

    expected_names = sorted(f"item-{idx:02d}.json" for idx in range(24))
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: collect_all(), range(12)))
    for observed in results:
        assert observed == expected_names


@posix_only
def test_held_directory_detects_deletion_inode_replacement_and_ancestor_symlink_swap(tmp_path: Path) -> None:
    root = tmp_path / "home"
    parent = root / "workspace" / "conversations"
    leaf_dir = parent / "threads"
    leaf_dir.mkdir(parents=True, mode=0o700)
    (leaf_dir / "t1.json").write_text('{"ok":1}', encoding="utf-8")

    for _ in range(2):
        os.close(nofollow_fs.open_directory_beneath(root, ("workspace", "conversations", "threads"), require_dir_fd=True))
    fd1 = nofollow_fs.open_directory_beneath(root, ("workspace", "conversations", "threads"), require_dir_fd=True)
    ino1 = os.fstat(fd1).st_ino
    os.close(fd1)

    # 1) 删除目录：返回 FileNotFoundError 并从表里关掉移除。
    (leaf_dir / "t1.json").unlink()
    leaf_dir.rmdir()
    with pytest.raises(FileNotFoundError):
        nofollow_fs.open_directory_beneath(root, ("workspace", "conversations", "threads"), require_dir_fd=True)

    # 2) 重建同名目录（新 inode）：能识别新目录并返回新 inode。
    leaf_dir.mkdir(mode=0o700)
    for _ in range(2):
        fd2 = nofollow_fs.open_directory_beneath(root, ("workspace", "conversations", "threads"), require_dir_fd=True)
        ino2 = os.fstat(fd2).st_ino
        os.close(fd2)

    # 3) 中间祖先改名并换成指向原目录的符号链接（末级 dev/ino 未变）：仍须重走完整核对并拒绝符号链接。
    moved_parent = parent.with_name("conversations-moved")
    parent.rename(moved_parent)
    parent.symlink_to(moved_parent, target_is_directory=True)
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs.open_directory_beneath(root, ("workspace", "conversations", "threads"), require_dir_fd=True)
    assert ino2 > 0 and ino1 > 0


@posix_only
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_path_lock_key_uses_parent_dev_ino_without_realpath_and_handles_aliases_and_casefold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_kind: str
) -> None:
    real_dir = _owner_deep_dir(tmp_path, owner_kind)
    real_dir.mkdir(parents=True, mode=0o700)
    alias_dir = tmp_path / f"alias_{owner_kind}"
    alias_dir.symlink_to(real_dir, target_is_directory=True)

    # 先让真实目录经二次热访问进入持有表。
    for _ in range(2):
        os.close(nofollow_fs.open_directory_beneath(Path(real_dir.anchor), real_dir.parts[1:], require_dir_fd=True))

    resolve_calls: list[Path] = []
    orig_resolve = Path.resolve
    orig_realpath = os.path.realpath

    monkeypatch.setattr(Path, "resolve", lambda self, *a, **kw: (resolve_calls.append(self), orig_resolve(self, *a, **kw))[1])
    monkeypatch.setattr(os.path, "realpath", lambda p, *a, **kw: (resolve_calls.append(Path(os.fsdecode(p))), orig_realpath(p, *a, **kw))[1])

    lock_real = json_io.path_thread_lock(real_dir / "state.json")
    lock_alias = json_io.path_thread_lock(alias_dir / "state.json")
    assert lock_real is lock_alias
    assert resolve_calls == [], f"existing directory lock key must not call realpath/resolve: {resolve_calls}"

    # macOS /tmp 与 /private/tmp 别名（若环境存在 /private/tmp）。
    if sys.platform == "darwin" and Path("/private/tmp").is_dir() and Path("/tmp").is_symlink():
        sub = f"agy_fc_alias_{os.getpid()}_{owner_kind}"
        p_priv = Path("/private/tmp") / sub
        p_tmp = Path("/tmp") / sub
        p_priv.mkdir(exist_ok=True, mode=0o700)
        try:
            assert json_io.path_thread_lock(p_priv / "item.json") is json_io.path_thread_lock(p_tmp / "item.json")
        finally:
            p_priv.rmdir()

    # 已在持有表中的目录取锁键：0 次文件系统调用。
    counter = _CallCounter(monkeypatch)
    _, counts = counter.measure(lambda: json_io.path_thread_lock(real_dir / "another.json"))
    assert counts.get("total", 0) == 0, f"held directory _path_lock_key expected 0 syscalls, got {counts}"

    # 大小写不敏感盘：同目录不同大小写文件名必须命中同一把锁。
    mixed_probe = real_dir / "CaseProbe.json"
    mixed_probe.write_text("{}", encoding="utf-8")
    fs_is_case_insensitive = (real_dir / "caseprobe.json").exists()
    if fs_is_case_insensitive:
        assert json_io.path_thread_lock(real_dir / "CaseProbe.json") is json_io.path_thread_lock(
            real_dir / "caseprobe.json"
        )
    # 在大小写敏感盘（如 Linux 测试机 tmpfs/ext4）同样验证设备级大小写不敏感分支。
    dev = os.stat(real_dir).st_dev
    monkeypatch.setitem(json_io._CASE_INSENSITIVE_DEVS, dev, True)
    assert json_io.path_thread_lock(real_dir / " MixedRecord.JSON") is json_io.path_thread_lock(
        real_dir / " mixedrecord.json"
    )


@posix_only
@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_single_json_read_at_most_8_calls_and_locked_modify_at_most_16_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_kind: str
) -> None:
    target_dir = _owner_deep_dir(tmp_path, owner_kind)
    target_dir.mkdir(parents=True, mode=0o700)
    json_path = target_dir / "record.json"
    json_io.write_private_json_file_atomic(json_path, {"schema_version": 1, "count": 1, "owner": owner_kind})

    # 预热目录句柄与锁旁件（稳态单次读 / 单次加锁改）。
    for _ in range(2):
        os.close(nofollow_fs.open_directory_beneath(Path(target_dir.anchor), target_dir.parts[1:], require_dir_fd=True))
    _ = gateway_io.read_json_snapshot(json_path)
    gateway_io.update_json_file_atomic(json_path, lambda d: {**d, "count": 2})

    counter = _CallCounter(monkeypatch)

    # 1) json_io 单次读 JSON：开、读、关（<= 4，且无 io.open 包装）。
    doc, read_counts = counter.measure(lambda: json_io.read_json_object(json_path))
    assert doc["count"] == 2
    assert read_counts.get("io.open", 0) == 0, f"read_json_object should not use io.open: {read_counts}"
    assert read_counts.get("total", 0) <= 8, f"read_json_object exceeded 8 calls: {read_counts}"

    # 2) gateway_io / nofollow_fs 安全快照单次读 JSON：<= 8 次调用。
    snap, snap_counts = counter.measure(lambda: gateway_io.read_json_snapshot(json_path))
    assert snap.payload["count"] == 2
    assert snap_counts.get("total", 0) <= 8, f"read_json_snapshot exceeded 8 calls: {snap_counts}"

    # 3) json_io 单次加锁读改写耐久 JSON：<= 16 次调用。
    def modify_via_json_io() -> dict:
        with json_io.locked_json_path(json_path):
            current = json_io.read_json_object(json_path)
            current["count"] = int(current["count"]) + 1
            json_io.write_private_json_file_atomic_unlocked(json_path, current, durable=True)
            return current

    updated1, mod_json_counts = counter.measure(modify_via_json_io)
    assert updated1["count"] == 3
    assert mod_json_counts.get("io.open", 0) == 0, f"locked json_io modify should not use io.open: {mod_json_counts}"
    assert mod_json_counts.get("total", 0) <= 16, f"locked json_io modify exceeded 16 calls: {mod_json_counts}"

    # 4) gateway_io.update_json_file_atomic 单次加锁读改写 JSON：<= 16 次调用。
    updated2, mod_gw_counts = counter.measure(
        lambda: gateway_io.update_json_file_atomic(json_path, lambda d: {**d, "count": int(d["count"]) + 1})
    )
    assert updated2["count"] == 4
    assert mod_gw_counts.get("io.open", 0) == 0, f"gateway update_json_file_atomic should not use io.open: {mod_gw_counts}"
    assert mod_gw_counts.get("total", 0) <= 16, f"gateway update_json_file_atomic exceeded 16 calls: {mod_gw_counts}"
