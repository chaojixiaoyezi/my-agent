# LLM: 证明文件夹一次打开就够、且每次都是新打开的；改回逐级打开（次数）、共用句柄（锁、列目录）或漏掉链接检查时，对应的用例必须变红。
# 模块用途: 防止文件夹打开又变回每级好几次调用，也防止为了省次数而共用句柄或放过链接。
"""A managed folder is opened with one call, never through a link, and never shared with anybody else."""
import os
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.nofollow_fs import (
    NoFollowPathError,
    open_directory_beneath,
)

fcntl = pytest.importorskip("fcntl")
pytestmark = pytest.mark.skipif(not nofollow_fs._supports_dir_fd(), reason="no dir_fd on this platform")
DEEP = ("a", "b", "c", "d", "inner")


@pytest.fixture
def folder(tmp_path):
    root = Path(os.path.realpath(tmp_path)) / "home"
    root.joinpath(*DEEP).mkdir(parents=True)
    for number in range(300):
        root.joinpath(*DEEP, f"entry-{number:03d}.json").write_text("{}")
    return root


def _opened(monkeypatch, call):
    """How many folders are opened and looked at for one call."""
    seen = []
    for name in ("open", "stat", "lstat"):
        real = getattr(os, name)
        monkeypatch.setattr(os, name, lambda *a, _real=real, _name=name, **k: (seen.append(_name), _real(*a, **k))[1])
    try:
        result = call()
    finally:
        monkeypatch.undo()
    return result, seen


def test_a_deep_folder_costs_one_open(folder, monkeypatch):
    handle, seen = _opened(monkeypatch, lambda: open_directory_beneath(folder, DEEP))
    try:
        assert seen == ["open"]
        assert os.fstat(handle).st_ino == os.stat(folder.joinpath(*DEEP)).st_ino
    finally:
        os.close(handle)


def test_only_the_missing_level_is_walked(folder, monkeypatch):
    def missing():
        with pytest.raises(FileNotFoundError):
            open_directory_beneath(folder, (*DEEP, "not-there"))

    _none, seen = _opened(monkeypatch, missing)
    assert len(seen) <= 3
    handle, seen = _opened(monkeypatch, lambda: open_directory_beneath(folder, (*DEEP, "new", "newer"), create=True))
    os.close(handle)
    assert folder.joinpath(*DEEP, "new", "newer").is_dir() and len(seen) <= 7
    assert folder.joinpath(*DEEP, "new").stat().st_mode & 0o777 == 0o700


@pytest.mark.parametrize("level", range(len(DEEP)))
def test_a_link_on_any_level_is_refused(folder, tmp_path, level):
    link = folder.joinpath(*DEEP[: level + 1])
    moved = Path(os.path.realpath(tmp_path)) / "moved"
    link.rename(moved)
    link.symlink_to(moved, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        open_directory_beneath(folder, DEEP)


def test_a_root_below_a_link_still_opens(folder, tmp_path):
    """The home itself may be reached through a link (a data disk): only the levels below the root are ours."""
    above = Path(os.path.realpath(tmp_path)) / "above"
    above.symlink_to(folder.parent, target_is_directory=True)
    handle = open_directory_beneath(above / "home", DEEP)
    try:
        assert os.fstat(handle).st_ino == os.stat(folder.joinpath(*DEEP)).st_ino
    finally:
        os.close(handle)
    folder.joinpath("a", "b").rename(folder / "away")
    folder.joinpath("a", "b").symlink_to(folder / "away", target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        open_directory_beneath(above / "home", DEEP)


def test_no_handle_stays_behind(folder):
    def count():
        return len(os.listdir("/dev/fd"))

    before = count()
    for _visit in range(20):
        os.close(open_directory_beneath(folder, DEEP))
    assert count() == before


def test_a_lock_on_a_folder_ends_when_its_handle_is_closed(folder):
    for visit in range(5):
        handle = open_directory_beneath(folder, DEEP)
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(handle)
        other = os.open(folder.joinpath(*DEEP), os.O_RDONLY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pytest.fail(f"visit {visit}: the lock outlived its handle")
        finally:
            os.close(other)


def test_two_holders_of_one_folder_exclude_each_other(folder):
    first, second = open_directory_beneath(folder, DEEP), open_directory_beneath(folder, DEEP)
    try:
        fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(first)
        os.close(second)


def test_listings_at_the_same_time_all_see_everything(folder):
    first, second = open_directory_beneath(folder, DEEP), open_directory_beneath(folder, DEEP)
    try:
        with os.scandir(first) as begun:
            names = {next(begun).name}
            assert len(os.listdir(second)) == 300
            names.update(entry.name for entry in begun)
        assert len(names) == 300
    finally:
        os.close(first)
        os.close(second)
    seen, barrier = [], threading.Barrier(4)

    def listing():
        barrier.wait()
        for _round in range(50):
            handle = open_directory_beneath(folder, DEEP)
            try:
                seen.append(len(os.listdir(handle)))
            finally:
                os.close(handle)

    threads = [threading.Thread(target=listing) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert set(seen) == {300}
