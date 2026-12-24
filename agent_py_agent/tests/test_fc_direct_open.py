"""一次直接打开（锁、小文件）和一次问清真路径：省下的只是逐级重复打开，放行和拒绝的标准必须和逐级核对完全一样。"""
from __future__ import annotations

import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent import path_access_policy
from agent_py_agent.agent.common import json_io, nofollow_fs
from agent_py_agent.agent.path_access_policy import real_path

KEPT_VIEW = False
linux_only = pytest.mark.skipif(not path_access_policy._HAS_PROC_SELF_FD, reason="the kernel names open files only on Linux")


@pytest.fixture()
def root(tmp_path):
    """系统报出的路径没有链接，测试自己的根也不能带链接。"""
    return tmp_path.resolve()


@pytest.fixture()
def openings(monkeypatch):
    seen = []
    original = os.open

    def opening(path, *args, **kwargs):
        if not os.fspath(path).startswith("/proc/self/fd/"):  # 已经开着的描述符换个方式再拿一次，不碰文件系统
            seen.append(os.fspath(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", opening)
    return seen


def _walk(monkeypatch):
    monkeypatch.setattr(nofollow_fs, "_open_regular_directly", lambda *_args: None)


def _plain(home):
    (home / "a" / "b").mkdir(parents=True)
    (home / "a" / "b" / "leaf").write_bytes(b"body")


def _missing_leaf(home):
    (home / "a" / "b").mkdir(parents=True)


def _missing_folder(home):
    (home / "a").mkdir()


def _linked_leaf(home):
    (home / "a" / "b").mkdir(parents=True)
    (home / "elsewhere").write_bytes(b"other")
    (home / "a" / "b" / "leaf").symlink_to(home / "elsewhere")


def _broken_link(home):
    (home / "a" / "b").mkdir(parents=True)
    (home / "a" / "b" / "leaf").symlink_to(home / "nowhere")


def _linked_folder(home):
    (home / "other" / "b").mkdir(parents=True)
    (home / "other" / "b" / "leaf").write_bytes(b"other")
    (home / "a").symlink_to(home / "other", target_is_directory=True)


def _linked_folder_without_leaf(home):
    (home / "other" / "b").mkdir(parents=True)
    (home / "a").symlink_to(home / "other", target_is_directory=True)


def _second_name(home):
    _plain(home)
    os.link(home / "a" / "b" / "leaf", home / "second")


def _folder(home):
    (home / "a" / "b" / "leaf").mkdir(parents=True)


def _pipe(home):
    (home / "a" / "b").mkdir(parents=True)
    os.mkfifo(home / "a" / "b" / "leaf")


SHAPES = [_plain, _missing_leaf, _missing_folder, _linked_leaf, _broken_link, _linked_folder,
          _linked_folder_without_leaf, _second_name, _folder, _pipe]


def _outcome(call):
    try:
        return call()
    except OSError as error:
        return type(error)


@pytest.mark.parametrize("shape", SHAPES)
def test_a_direct_read_answers_exactly_like_the_walk(root, monkeypatch, shape):
    shape(root)
    read = lambda: nofollow_fs.read_bytes_beneath(root, ("a", "b", "leaf"))  # noqa: E731
    direct = _outcome(read)
    _walk(monkeypatch)
    assert direct == _outcome(read)
    assert direct == b"body" if shape is _plain else direct != b"other"


@pytest.mark.parametrize("shape", SHAPES)
def test_a_direct_lock_opens_exactly_what_the_walk_opens(root, monkeypatch, shape):
    shape(root)
    folder = root / "a" / "b"
    if os.path.lexists(folder / "leaf"):
        (folder / "leaf").rename(folder / "leaf.lock")

    def lock():
        descriptor = nofollow_fs.open_private_lock_beneath_tightened(root, ("a", "b", "leaf.lock"))
        try:
            return os.fstat(descriptor).st_ino
        finally:
            os.close(descriptor)

    direct = _outcome(lock)
    _walk(monkeypatch)
    assert direct == _outcome(lock)
    assert isinstance(direct, int) == (shape in (_plain, _missing_leaf, _missing_folder))


@linux_only
def test_an_ordinary_small_file_and_an_existing_lock_cost_one_opening(root, openings):
    _plain(root)
    assert nofollow_fs.read_bytes_beneath(root, ("a", "b", "leaf")) == b"body"
    assert openings == [str(root / "a" / "b" / "leaf")]
    lock = root / "a" / "b" / "x.lock"
    os.close(nofollow_fs.open_private_lock_beneath_tightened(root, ("a", "b", "x.lock")))
    lock.chmod(0o644)
    openings.clear()
    os.close(nofollow_fs.open_private_lock_beneath_tightened(root, ("a", "b", "x.lock")))
    assert openings == [str(lock)] and lock.stat().st_mode & 0o777 == 0o600


@linux_only
@pytest.mark.parametrize("moment", ["before", "after"])
def test_a_file_replaced_around_the_opening_is_read_whole_and_new(root, monkeypatch, moment):
    _plain(root)
    leaf = root / "a" / "b" / "leaf"
    original, done = os.open, []

    def opening(path, *args, **kwargs):
        mine = os.fspath(path) == str(leaf) and not done
        if mine:
            done.append(True)
            if moment == "before":
                nofollow_fs.write_bytes_atomic_beneath(root, ("a", "b", "leaf"), b"newer")
        descriptor = original(path, *args, **kwargs)
        if mine and moment == "after":
            nofollow_fs.write_bytes_atomic_beneath(root, ("a", "b", "leaf"), b"newer")
        return descriptor

    monkeypatch.setattr(os, "open", opening)
    assert nofollow_fs.read_bytes_beneath(root, ("a", "b", "leaf")) == b"newer"


def test_a_file_that_grew_after_the_look_is_still_read_to_its_end(root, monkeypatch):
    _plain(root)
    leaf = root / "a" / "b" / "leaf"
    original, done = os.read, []

    def reading(descriptor, size):
        if not done:
            done.append(True)
            with leaf.open("ab") as handle:
                handle.write(b"-and-more" * 2000)
        return original(descriptor, size)

    monkeypatch.setattr(os, "read", reading)
    assert nofollow_fs.read_bytes_beneath(root, ("a", "b", "leaf")) == b"body" + b"-and-more" * 2000


@linux_only
def test_an_open_file_knows_when_its_name_is_gone(root):
    name = root / "x.lock"
    descriptor = os.open(name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        assert path_access_policy.descriptor_is_at(descriptor, name)
        name.rename(root / "moved.lock")
        assert not path_access_policy.descriptor_is_at(descriptor, name)
        (root / "moved.lock").rename(name)
        assert path_access_policy.descriptor_is_at(descriptor, name)
        name.unlink()
        name.write_bytes(b"")
        assert not path_access_policy.descriptor_is_at(descriptor, name)
        assert not json_io._descriptor_matches_lock_path(descriptor, name)
    finally:
        os.close(descriptor)


@pytest.mark.parametrize("name", [
    "plain", "plain/file", "link", "link/file", "leaflink", "broken", "plain/missing", "missing/missing",
    "plain/../plain/file", "link/missing", ".", "plain/file/below",
])
@pytest.mark.parametrize("strict", [False, True])
def test_the_real_path_is_the_one_resolve_gives(root, monkeypatch, name, strict):
    (root / "plain").mkdir()
    (root / "plain" / "file").write_bytes(b"x")
    (root / "link").symlink_to(root / "plain", target_is_directory=True)
    (root / "leaflink").symlink_to(root / "plain" / "file")
    (root / "broken").symlink_to(root / "nowhere")
    monkeypatch.chdir(root)
    for path in (root / name, Path(name)):
        assert _outcome(lambda: real_path(path, strict=strict)) == _outcome(lambda: path.resolve(strict=strict))


@linux_only
def test_asking_for_the_real_path_does_not_drop_a_lock_of_the_same_file(root):
    """POSIX 记录锁在同进程关闭该文件的任何普通句柄时就没了；只开名字的句柄不会。活着的数据库靠这条。"""
    database = root / "live.db"
    database.write_bytes(b"x" * 16)
    probe = ("import fcntl,sys\nf=open(sys.argv[1],'r+b')\n"
             "try:\n fcntl.lockf(f, fcntl.LOCK_EX|fcntl.LOCK_NB)\nexcept OSError:\n sys.exit(7)\n")
    with database.open("r+b") as held:
        fcntl.lockf(held, fcntl.LOCK_EX)
        assert real_path(database) == database
        assert subprocess.run([sys.executable, "-c", probe, str(database)], check=False).returncode == 7
