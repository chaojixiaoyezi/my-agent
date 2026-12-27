"""Tests for fs-cut3: verified no-follow directory open and direct parent_fd private lock open."""

from __future__ import annotations

import os
import select
import socket
import stat
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError, open_private_regular
from agent_py_agent.agent.gateway_parts import io as gateway_io


def _owner_dir(tmp_path: Path, kind: str) -> Path:
    base = tmp_path / "d1" / "d2" / "d3" / "d4" / "home"
    if kind == "local":
        return base / "owners" / "local" / "main" / "locks"
    return base / "owners" / "providers" / "feishu" / "users" / "ou_synth_cut3" / "locks"


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_same_answers_private_lock_and_existing_lock_handle(tmp_path: Path, owner_kind: str) -> None:
    locks_dir = _owner_dir(tmp_path, owner_kind)
    # Missing nested directories are created 0700 and lock leaf is created 0600.
    lock_a = locks_dir / "nested" / "alpha.json.lock"
    fd_a = json_io._open_private_lock_descriptor(lock_a)
    try:
        info_a = os.fstat(fd_a)
        assert stat.S_ISREG(info_a.st_mode)
        assert (stat.S_IMODE(info_a.st_mode) & 0o077) == 0
        assert (stat.S_IMODE(lock_a.parent.stat().st_mode) & 0o077) == 0
    finally:
        os.close(fd_a)

    # Pre-existing wide-mode 0644 lock is tightened to 0600 without changing inode.
    lock_b = locks_dir / "nested" / "bravo.json.lock"
    lock_b.write_bytes(b"")
    lock_b.chmod(0o644)
    ino_before = lock_b.stat().st_ino
    fd_b = gateway_io._open_private_lock_descriptor(lock_b)
    try:
        info_b = os.fstat(fd_b)
        assert info_b.st_ino == ino_before
        assert stat.S_IMODE(info_b.st_mode) == 0o600
    finally:
        os.close(fd_b)

    with gateway_io._open_existing_lock_handle(lock_b) as handle:
        assert os.fstat(handle.fileno()).st_ino == ino_before

    # Existing symlink parent anchor: private lock follows valid anchor once, refuses broken anchor;
    # _open_existing_lock_handle strictly refuses any symlink in ancestor chain.
    real_target = tmp_path / "real_anchor_dir"
    real_target.mkdir(mode=0o700)
    sym_parent = tmp_path / "sym_anchor_dir"
    sym_parent.symlink_to(real_target)
    fd_sym = json_io._open_private_lock_descriptor(sym_parent / "anchored.lock")
    os.close(fd_sym)
    assert (real_target / "anchored.lock").exists()

    with pytest.raises(NoFollowPathError):
        gateway_io._open_existing_lock_handle(sym_parent / "anchored.lock")

    broken_parent = tmp_path / "broken_anchor_dir"
    broken_parent.symlink_to(tmp_path / "missing_target_dir")
    with pytest.raises(NoFollowPathError):
        json_io._open_private_lock_descriptor(broken_parent / "broken.lock")


def test_no_stale_answers_directory_replaced_by_symlink_or_new_inode(tmp_path: Path) -> None:
    locks_dir = _owner_dir(tmp_path, "feishu")
    locks_dir.mkdir(parents=True, mode=0o700)
    lock_path = locks_dir / "item.lock"

    fd1 = gateway_io._open_private_lock_descriptor(lock_path)
    ino1 = os.fstat(fd1).st_ino
    os.close(fd1)

    with gateway_io._open_existing_lock_handle(lock_path) as h1:
        assert os.fstat(h1.fileno()).st_ino == ino1

    # Directory renamed and a new directory created in its place (new inode).
    archived_dir = locks_dir.with_name("locks_archived")
    locks_dir.rename(archived_dir)
    locks_dir.mkdir(mode=0o700)
    fd2 = gateway_io._open_private_lock_descriptor(lock_path)
    ino2 = os.fstat(fd2).st_ino
    os.close(fd2)
    assert ino2 != ino1

    # Intermediate ancestor replaced by a symlink -> _open_existing_lock_handle refuses immediately.
    real_v2 = locks_dir.with_name("locks_v2")
    locks_dir.rename(real_v2)
    locks_dir.symlink_to(archived_dir)
    with pytest.raises(NoFollowPathError):
        gateway_io._open_existing_lock_handle(lock_path)


def test_no_stale_answers_lock_file_second_hard_link(tmp_path: Path) -> None:
    locks_dir = _owner_dir(tmp_path, "local")
    locks_dir.mkdir(parents=True, mode=0o700)
    lock_path = locks_dir / "hard.lock"

    fd = json_io._open_private_lock_descriptor(lock_path)
    os.close(fd)
    lock_path.chmod(0o644)

    second_link = locks_dir / "hard_second.lock"
    os.link(lock_path, second_link)
    assert lock_path.stat().st_nlink == 2

    with pytest.raises(NoFollowPathError):
        json_io._open_private_lock_descriptor(lock_path)
    with pytest.raises(NoFollowPathError):
        gateway_io._open_private_lock_descriptor(lock_path)
    with pytest.raises(OSError):
        gateway_io._open_existing_lock_handle(lock_path)
    # Multi-linked file must not have been fchmod-tightened before refusal.
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o644


def test_no_stale_answers_lock_file_replaced_by_non_regular_files(tmp_path: Path) -> None:
    locks_dir = _owner_dir(tmp_path, "feishu")
    locks_dir.mkdir(parents=True, mode=0o700)
    lock_path = locks_dir / "shape.lock"

    # 1) Warm regular file open.
    fd = json_io._open_private_lock_descriptor(lock_path)
    os.close(fd)
    lock_path.unlink()

    # 2) Replaced by symlink.
    other_file = locks_dir / "other.txt"
    other_file.write_text("x", encoding="utf-8")
    lock_path.symlink_to(other_file)
    with pytest.raises(NoFollowPathError):
        json_io._open_private_lock_descriptor(lock_path)
    with pytest.raises(NoFollowPathError):
        gateway_io._open_private_lock_descriptor(lock_path)
    lock_path.unlink()

    # 3) Replaced by directory.
    lock_path.mkdir()
    with pytest.raises(NoFollowPathError):
        json_io._open_private_lock_descriptor(lock_path)
    with pytest.raises(NoFollowPathError):
        gateway_io._open_private_lock_descriptor(lock_path)
    lock_path.rmdir()

    # 4) Replaced by FIFO.
    os.mkfifo(lock_path)
    with pytest.raises(NoFollowPathError):
        json_io._open_private_lock_descriptor(lock_path)
    with pytest.raises(NoFollowPathError):
        gateway_io._open_private_lock_descriptor(lock_path)
    lock_path.unlink()

    # 5) Replaced by AF_UNIX socket (short path under TMPDIR for macOS 104-byte sun_path limit).
    short_root = os.environ.get("TMPDIR") or str(tmp_path)
    with tempfile.TemporaryDirectory(dir=short_root, prefix="sk3_") as short_dir:
        sock_lock = Path(short_dir) / "u.lock"
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(str(sock_lock))
            with pytest.raises(NoFollowPathError):
                json_io._open_private_lock_descriptor(sock_lock)
            with pytest.raises(NoFollowPathError):
                gateway_io._open_private_lock_descriptor(sock_lock)
        finally:
            sock.close()


def test_regression_guard_lock_open_syscalls(tmp_path: Path, monkeypatch) -> None:
    locks_dir = _owner_dir(tmp_path, "feishu")
    locks_dir.mkdir(parents=True, mode=0o700)
    lock_path = locks_dir / "hot.lock"
    assert len(lock_path.parent.parts) >= 12

    fd = json_io._open_private_lock_descriptor(lock_path)
    os.close(fd)

    orig_open = os.open
    orig_lstat = os.lstat
    orig_stat = os.stat
    counts = {"open": 0, "lstat": 0, "stat": 0}

    def spy_open(path, flags, mode=0o777, *, dir_fd=None):
        counts["open"] += 1
        return orig_open(path, flags, mode, dir_fd=dir_fd)

    def spy_lstat(path, *args, dir_fd=None, **kwargs):
        counts["lstat"] += 1
        return orig_lstat(path, *args, dir_fd=dir_fd, **kwargs)

    def spy_stat(path, *args, dir_fd=None, follow_symlinks=True, **kwargs):
        if not isinstance(path, int):
            counts["stat"] += 1
        return orig_stat(path, *args, dir_fd=dir_fd, follow_symlinks=follow_symlinks, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "lstat", spy_lstat)
    monkeypatch.setattr(os, "stat", spy_stat)

    # 1) _open_existing_lock_handle: cut3 uses 2 os.open (dir + leaf), 0 lstat, and 1 fstatat before leaf open.
    counts["open"] = counts["lstat"] = counts["stat"] = 0
    with gateway_io._open_existing_lock_handle(lock_path):
        pass
    assert counts["open"] == 2 and counts["lstat"] == 0 and counts["stat"] <= 1, (
        f"expected 2 open, 0 lstat, <=1 fstatat for _open_existing_lock_handle, got {counts}"
    )

    # 2) json_io._open_private_lock_descriptor: 先取名字再从它打开（或先看目录里的叶子再打开），不超过两次打开、一次查看。
    counts["open"] = counts["lstat"] = counts["stat"] = 0
    fd2 = json_io._open_private_lock_descriptor(lock_path)
    os.close(fd2)
    assert counts["open"] <= 2 and counts["lstat"] + counts["stat"] <= 1, (
        f"expected at most 2 open and 1 look for _open_private_lock_descriptor, got {counts}"
    )


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_p2_1_fifo_lock_leaf_refused_without_opening(tmp_path: Path, monkeypatch, owner_kind: str) -> None:
    locks_dir = _owner_dir(tmp_path, owner_kind)
    locks_dir.mkdir(parents=True, mode=0o700)
    fifo_lock = locks_dir / "fifo_guard.lock"
    os.mkfifo(fifo_lock)

    reader_fd = os.open(fifo_lock, os.O_RDONLY | os.O_NONBLOCK)
    try:
        assert select.select([reader_fd], [], [], 0) == ([], [], [])

        orig_open = os.open
        leaf_opens = [0]

        def spy_open(path, flags, mode=0o777, *, dir_fd=None):
            name = os.fsdecode(path) if not isinstance(path, int) else ""
            # 只取名字（O_PATH）不碰管道内容，下面的 select 证明读的一头没有被惊动。
            if Path(name).name == fifo_lock.name and not flags & getattr(os, "O_PATH", 0):
                leaf_opens[0] += 1
            return orig_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(os, "open", spy_open)

        with pytest.raises(NoFollowPathError):
            json_io._open_private_lock_descriptor(fifo_lock)
        assert leaf_opens[0] == 0, f"FIFO leaf must never be opened by json_io lock open, got {leaf_opens[0]}"
        assert select.select([reader_fd], [], [], 0) == ([], [], []), "FIFO reader was woken/EOF by json_io lock open"

        with pytest.raises(NoFollowPathError):
            gateway_io._open_private_lock_descriptor(fifo_lock)
        assert leaf_opens[0] == 0, f"FIFO leaf must never be opened by gateway lock open, got {leaf_opens[0]}"
        assert select.select([reader_fd], [], [], 0) == ([], [], []), "FIFO reader was woken/EOF by gateway lock open"

        with pytest.raises(OSError):
            gateway_io._open_existing_lock_handle(fifo_lock)
        assert leaf_opens[0] == 0, f"FIFO leaf must never be opened by existing lock handle, got {leaf_opens[0]}"
        assert select.select([reader_fd], [], [], 0) == ([], [], []), "FIFO reader was woken/EOF by existing lock handle"
    finally:
        os.close(reader_fd)


def test_p3_1_single_realpath_and_lock_helpers(monkeypatch) -> None:
    from agent_py_agent.agent import path_access_policy
    from agent_py_agent.agent.capability import agents_source_files, agents_source_read_lock
    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.agent.io import readonly_sqlite, verified_read_cache
    from agent_py_agent.agent.runtime_db import recovery_guard

    canonical = path_access_policy.directory_real_path
    assert nofollow_fs.directory_real_path is canonical
    assert path_access_policy._directory_real_path is canonical
    assert verified_read_cache._directory_real_path is canonical
    assert readonly_sqlite._directory_real_path is canonical
    assert agents_source_files._directory_real_path is canonical
    assert agents_source_read_lock._directory_real_path is canonical
    assert not hasattr(recovery_guard, "_open_generation_lock_fast")

    # Simulate Linux /proc/self/fd fallback: no per-call os.path.isdir and " (deleted)" is rejected.
    isdir_calls = [0]
    orig_isdir = os.path.isdir

    def counting_isdir(target):
        isdir_calls[0] += 1
        return orig_isdir(target)

    monkeypatch.setattr(path_access_policy, "_F_GETPATH", None)
    monkeypatch.setattr(path_access_policy, "_HAS_PROC_SELF_FD", True)
    monkeypatch.setattr(os.path, "isdir", counting_isdir)
    monkeypatch.setattr(os, "readlink", lambda _p: "/tmp/gone (deleted)")
    assert canonical(99) is None
    monkeypatch.setattr(os, "readlink", lambda _p: "/private/tmp/live_dir")
    assert canonical(99) == b"/private/tmp/live_dir"
    assert isdir_calls[0] == 0


@pytest.mark.parametrize("owner_kind", ["local", "feishu"])
def test_writers_that_create_the_same_file_at_once_all_get_it(tmp_path: Path, owner_kind: str) -> None:
    """macOS 上几个写者同时按目录句柄新建同一个名字，慢的那几个曾被误报“找不到”。"""
    folder, gate = _owner_dir(tmp_path, owner_kind), threading.Barrier(4)
    folder.mkdir(parents=True, mode=0o700)

    def write(writer: int) -> None:
        for n in range(200):
            gate.wait(5)
            descriptor = open_private_regular(folder / f"{n}.log", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            os.write(descriptor, b"%d" % writer)
            os.close(descriptor)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(write, range(4)))
    assert {"".join(sorted((folder / f"{n}.log").read_text())) for n in range(200)} == {"0123"}
