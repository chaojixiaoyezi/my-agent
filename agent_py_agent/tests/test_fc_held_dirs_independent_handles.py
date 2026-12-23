# LLM: 证明句柄表里留着的文件夹句柄与交给调用方的不是同一次打开；改回 os.dup 时这三条必须变红。
# 模块用途: 防止文件夹上的锁在关闭后仍挂着，以及同一文件夹的两次列举互相吃掉对方的条目。
"""Folder handles given out never share a lock or a reading position with the kept one."""
import os
import threading
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.nofollow_fs import (
    close_held_directories,
    open_directory_beneath,
)

fcntl = pytest.importorskip("fcntl")
pytestmark = pytest.mark.skipif(not nofollow_fs._can_hold_directories(), reason="no dir_fd on this platform")


@pytest.fixture
def folder(tmp_path):
    root = Path(os.path.realpath(tmp_path)) / "home"
    (root / "inner").mkdir(parents=True)
    for number in range(300):
        (root / "inner" / f"entry-{number:03d}.json").write_text("{}")
    yield root
    close_held_directories(root)


def _keep(root):
    """The table keeps a folder from its second visit on."""
    for _visit in range(3):
        os.close(open_directory_beneath(root, ("inner",)))
    assert str(root / "inner") in nofollow_fs._HELD_DIRS


def test_a_lock_on_a_folder_ends_when_its_handle_is_closed(folder):
    """Every visit: the first two put the folder into the table, the later ones come out of it."""
    for visit in range(5):
        handle = open_directory_beneath(folder, ("inner",))
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(handle)
        other = os.open(folder / "inner", os.O_RDONLY)
        try:
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError when the lock is still held
        except BlockingIOError:
            pytest.fail(f"visit {visit}: the lock outlived its handle")
        finally:
            os.close(other)


def test_two_holders_of_one_folder_exclude_each_other(folder):
    _keep(folder)
    first, second = open_directory_beneath(folder, ("inner",)), open_directory_beneath(folder, ("inner",))
    try:
        fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(first)
        os.close(second)


def test_two_listings_at_once_both_see_everything(folder):
    _keep(folder)
    first, second = open_directory_beneath(folder, ("inner",)), open_directory_beneath(folder, ("inner",))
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
            handle = open_directory_beneath(folder, ("inner",))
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
