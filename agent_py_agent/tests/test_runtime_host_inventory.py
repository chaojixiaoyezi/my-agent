"""部署清单只用模拟的同 UID 列表和已发布的归属，不枚举测试机。"""
from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import runtime_process_discovery as fence
from agent_py_agent.agent.common.runtime_launch_paths import Evidence


@pytest.fixture
def layout(tmp_path):
    target = tmp_path / "runtime-new"
    target.mkdir()
    stamp = target / "my-agent-release.json"
    stamp.write_text("{}")
    os.utime(stamp, ns=(1_000_000_000, 1_000_000_000))
    return fence.RuntimeLayout(target, tmp_path, known=(tmp_path / "runtime-old",))


def _old():
    return Evidence("old_runtime", Path("runtime-old"), "exec_path")


def _target():
    return Evidence("target", Path("runtime-new"), "exec_path")


def _unrelated():
    return Evidence("unrelated")


def _stat(proc, pid, ticks=150):
    entry = proc / str(pid)
    entry.mkdir(exist_ok=True)
    (entry / "stat").write_text(f"{pid} (multi ) name) S " + "0 " * 18 + f"{ticks} 0\n")
    return entry


@pytest.fixture
def linux(tmp_path, monkeypatch):
    proc = tmp_path / "synthetic-proc"
    proc.mkdir()
    _stat(proc, 11)
    _stat(proc, 12)
    (proc / "net").mkdir()
    (proc / "self").symlink_to("11")
    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(fence, "time", SimpleNamespace(
        time_ns=lambda: 0, clock_gettime_ns=lambda _: 0, CLOCK_BOOTTIME=1))
    # 只替换本模块的进程目录和宿主身份。产品的列举、过滤、读 stat、二次核验都照常走。
    monkeypatch.setattr(fence, "os", SimpleNamespace(
        getpid=lambda: 11, geteuid=os.geteuid, scandir=lambda _: os.scandir(proc), sysconf=lambda _: 100))
    monkeypatch.setattr(fence._BirthInventory, "_proc", proc)
    return proc


def test_linux_list_independent_of_published_keys(linux, layout, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    sentinel = "synthetic-private-value"
    for pid in (11, 12):
        for name in ("environ", "cmdline", "maps"):
            (linux / str(pid) / name).write_text(sentinel)
    _stat(linux, 13)
    _stat(linux, 14)
    (linux / "15").mkdir()  # 模拟不同 UID，没有 stat 可供读取。
    opened = []
    original_open = Path.open

    def record(path, *args, **kwargs):
        if path.parent.parent == linux:
            opened.append((path.parent.name, path.name))
        return original_open(path, *args, **kwargs)

    def owner(entry, **options):
        assert options == {"follow_symlinks": False}
        info = entry.stat(**options)
        if entry.name == "15":
            return SimpleNamespace(st_uid=info.st_uid + 1, st_mode=info.st_mode)
        return info

    monkeypatch.setattr(Path, "open", record)

    @contextmanager
    def scan(root):
        assert root == linux
        with os.scandir(root) as rows:
            yield (SimpleNamespace(name=row.name, stat=partial(owner, row)) for row in rows)

    monkeypatch.setattr(fence.os, "scandir", scan)
    images = {11: fence.PublishedImage(150, _target()), 12: fence.PublishedImage(150, _old()),
              13: fence.PublishedImage(150, _unrelated()), 14: fence.PublishedImage(150, Evidence())}

    def launch(pid, birth):
        assert (pid, birth) == (14, 1_500_000_000)
        return (layout.target / "bin/python",)

    def check():
        return fence.discover_runtime_processes(layout, published_images=images, launch_paths=launch)

    result = fence.wait_for_storage_fence(check, timeout=0)
    assert result.status == "old_runtime_alive"
    assert [(item.pid, item.reason) for item in result.old] == [(12, "exec_path")]
    assert {item.pid: item.reason for item in result.targets} == {11: "exec_path", 14: "inventory"}
    assert sorted(opened) == [(str(pid), "stat") for pid in range(11, 15) for _ in range(2)]
    assert sentinel not in repr(result) + caplog.text
    assert str(linux.parent) not in repr(result) + caplog.text
    # 12 依然在目录中，不能因为见证少一条就绕过旧版本。
    del images[12]
    assert check().status == "inventory_gap"
    for path in (linux / "12").iterdir():
        path.unlink()
    (linux / "12").rmdir()
    assert fence.wait_for_storage_fence(check, previous=result, clock=lambda: result.retry_at).status == "ready"


@pytest.mark.parametrize("case,status", [
    ("unattributed", "unattributed"), ("stale", "identity_changed"), ("changed", "identity_changed"),
    ("pre_stamp", "old_runtime_alive"), ("partial", "inventory_gap"), ("missing", "visibility_unknown"),
    ("empty", "inventory_gap"), ("not_directory", "inventory_gap"), ("invalid_birth", "inventory_gap"),
    ("invalid_pid", "inventory_gap"), ("invalid_scope", "inventory_gap"), ("no_self", "inventory_gap"),
    ("missing_witness", "inventory_gap"),
])
def test_linux_uncertainty_blocks(linux, layout, case, status):
    images = {11: fence.PublishedImage(150, _unrelated()), 12: fence.PublishedImage(150, Evidence())}
    pids = None

    def launch(pid, start):
        assert (pid, start) == (12, 1_500_000_000)
        if case == "changed":
            _stat(linux, pid, ticks=151)
            return (layout.target / "bin/python",)
        if case == "missing_witness":
            raise KeyError("missing")
        return None

    if case == "stale":
        images[12] = fence.PublishedImage(151, _target())
    elif case == "pre_stamp":
        images[12] = fence.PublishedImage(150, _target())
        os.utime(layout.target / "my-agent-release.json", ns=(2_000_000_000, 2_000_000_000))
    elif case == "partial":
        del images[12]
    elif case == "missing":
        (linux / "12/stat").unlink()
    elif case == "empty":
        pids = set()
    elif case == "not_directory":
        (linux / "13").write_text("synthetic")
    elif case == "invalid_birth":
        (linux / "12/stat").write_text("12 ()")
    elif case == "invalid_pid":
        (linux / "001").mkdir()
    elif case == "invalid_scope":
        pids = {True}
    elif case == "no_self":
        (linux / "11/stat").unlink()
        (linux / "11").rmdir()
        images[12] = fence.PublishedImage(150, _target())
    result = fence.discover_runtime_processes(layout, published_images=images, pids=pids, launch_paths=launch)
    assert result.status == status
    if case == "changed":
        assert not result.targets
    if case == "pre_stamp":
        assert result.old[0].reason == "started_before_release"
    if case == "unattributed":
        assert result.unattributed == ((12, 1_500_000_000),)


@pytest.mark.parametrize("invalid", [
    Evidence("foreign_python"), Evidence("target", Path("runtime-other"), "exec_path"),
    Evidence("unrelated", Path("/synthetic-private-value")),
    Evidence("old_runtime", Path("/synthetic-private-value"), "exec_path"),
    Evidence("old_runtime", Path("runtime-old"), "argv_path"), Evidence("bad"), None,
])
def test_published_ambiguity_neither_echoes_nor_allows(linux, layout, invalid, caplog):
    images = {11: fence.PublishedImage(150, _unrelated()), 12: fence.PublishedImage(150, invalid)}
    result = fence.discover_runtime_processes(layout, published_images=images)
    assert result.status == "inventory_gap"
    assert not result.targets and not result.old
    assert "synthetic-private-value" not in repr(result) + repr(images) + caplog.text


@pytest.mark.parametrize("case,status", [
    ("old", "old_runtime_alive"), ("scope", "ready"), ("short", "visibility_unknown"),
    ("duplicate", "inventory_gap"), ("gone", "visibility_unknown"), ("different_uid", "visibility_unknown"),
    ("reused", "identity_changed"), ("unknown", "inventory_gap"), ("empty", "inventory_gap"),
])
def test_darwin_uid_listing_and_recheck(monkeypatch, layout, case, status):
    monkeypatch.setattr(fence, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(fence, "os", SimpleNamespace(getpid=lambda: 11, geteuid=lambda: 73))
    lists, reads = [], []

    def members(kind, uid):
        lists.append((kind, uid))
        rows = {"empty": [], "duplicate": [11, 11], "unknown": [11, 99]}.get(case, [11, 12])
        return rows, case != "short"

    def info(pid):
        reads.append(pid)
        if case == "gone" and pid == 12:
            return None, 3
        uid = 72 if case == "different_uid" and pid == 12 else 73
        micros = 1 if case == "reused" and reads.count(pid) == 2 else 0
        return SimpleNamespace(prefix=[0, 0, 0, pid, 0, uid], start_sec=2, start_usec=micros), 0

    monkeypatch.setattr(fence, "_darwin_members", members)
    monkeypatch.setattr(fence, "_darwin_info", info)
    images = {11: fence.PublishedImage("2:000000", _target()), 12: fence.PublishedImage("2:000000", _old())}
    result = fence.discover_runtime_processes(
        layout, published_images=images, pids={11} if case == "scope" else None)
    assert result.status == status
    assert lists == ([] if case == "scope" else [(4, 73)])
    if case == "scope":
        assert reads == [11, 11] and len(result.targets) == 1
    elif case == "old":
        assert reads == [11, 11, 12, 12]
        assert result.old[0].runtime_path == Path("runtime-old")
    elif case in {"short", "empty"}:
        assert not reads


def test_no_publication_or_conflicting_scope_is_not_authority(layout, monkeypatch):
    def unexpected(*args):
        pytest.fail("no inventory should be consulted")

    monkeypatch.setattr(fence, "_darwin_members", unexpected)
    assert fence.discover_runtime_processes(layout, pids={11}).status == "inventory_gap"
    assert fence.discover_runtime_processes(layout, published_images={}).status == "inventory_gap"
    result = fence.discover_runtime_processes(
        layout, inventory_factory=unexpected, published_images={11: fence.PublishedImage(12, _target())})
    assert result.status == "inventory_gap"
    source = SimpleNamespace(pids=lambda: [11], start_ns=unexpected)
    result = fence.discover_runtime_processes(layout, inventory_factory=lambda: source, pids={12})
    assert result.status == "inventory_gap"
