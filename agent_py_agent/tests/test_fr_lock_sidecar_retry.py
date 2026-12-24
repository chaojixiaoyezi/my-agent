"""A lock sidecar retired by maintenance while a writer opens it heals by reopening; data files still refuse."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io, nofollow_fs

pytestmark = pytest.mark.skipif(not nofollow_fs._supports_dir_fd(), reason="the race window exists only with dir_fd")


# 把 nofollow_fs 内的 os 换成同名代理：只在指定的 open 前后插入一次“另一进程”的动作，其余调用原样转给 os。
class _RacingOs:
    def __init__(self, *, before=None, after=None):
        self.before, self.after, self.opens = before, after, []

    def __getattr__(self, name):
        return getattr(os, name)

    def open(self, path, flags, mode=0o777, *, dir_fd=None):
        self.opens.append((str(path), flags))
        if self.before is not None:
            self.before(str(path), flags, dir_fd)
        descriptor = os.open(path, flags, mode, dir_fd=dir_fd)
        if self.after is not None:
            self.after(str(path), flags, dir_fd)
        return descriptor


def _once(name, *, create, action):
    done = []

    def hook(path, flags, dir_fd):
        if done or os.path.basename(path) != name or bool(flags & os.O_CREAT) != create:
            return
        done.append(True)
        action(path, dir_fd)
    return hook


def _unlink(path, dir_fd):
    os.unlink(path, dir_fd=dir_fd)


def _replace_with_new_lock(path, dir_fd):
    os.unlink(path, dir_fd=dir_fd)
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd))


def _create_lock(path, dir_fd):
    os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd))


def _held_lock_matches(data: Path) -> None:
    descriptor = json_io._acquire_verified_lock_descriptor(data)
    try:
        assert json_io._descriptor_matches_lock_path(descriptor, data.with_name(data.name + ".lock"))
    finally:
        json_io._funlock_descriptor(descriptor)
        os.close(descriptor)


@pytest.fixture
def data(tmp_path):
    path = tmp_path / "owner" / "turn.json"
    path.parent.mkdir()
    json_io.write_private_json_file_atomic(path, {"turn": 1})
    return path


@pytest.mark.parametrize("action", [_unlink, _replace_with_new_lock], ids=["retired", "retired_and_recreated"])
def test_existing_lock_retired_between_open_and_check_heals(monkeypatch, data, action):
    # 维护在写者 open 之后、核身份之前退休这把空锁（或退休后另一写者已新建）：写者重开并持有路径上的当前锁。
    lock = data.name + ".lock"
    assert (data.parent / lock).exists()
    racing = _RacingOs(after=_once(lock, create=False, action=action))
    monkeypatch.setattr(nofollow_fs, "os", racing)
    _held_lock_matches(data)
    json_io.write_private_json_file_atomic(data, {"turn": 2})
    monkeypatch.undo()
    assert json_io.read_json_object(data) == {"turn": 2}
    assert stat.S_ISREG((data.parent / lock).lstat().st_mode)


def test_new_lock_retired_before_check_is_created_again(monkeypatch, data):
    # 锁已被退休，写者刚排他新建的锁又在核身份前被脱链：重开时再建一把，写入照常完成。
    lock = data.parent / (data.name + ".lock")
    lock.unlink()
    racing = _RacingOs(after=_once(lock.name, create=True, action=_unlink))
    monkeypatch.setattr(nofollow_fs, "os", racing)
    json_io.write_private_json_file_atomic(data, {"turn": 3})
    monkeypatch.undo()
    assert json_io.read_json_object(data) == {"turn": 3} and lock.exists()


def test_lock_created_by_another_writer_then_retired_heals(monkeypatch, data):
    # 并发写者抢先建锁（本方排他创建得 EEXIST），随后该锁在本方复开前被退休：原先抛 FileNotFoundError。
    lock = data.parent / (data.name + ".lock")
    lock.unlink()
    events = []

    def before(path, flags, dir_fd):
        if os.path.basename(path) != lock.name:
            return
        if flags & os.O_CREAT and not events:
            events.append("other_writer_created")
            _create_lock(path, dir_fd)
        elif not flags & os.O_CREAT and events == ["other_writer_created"]:
            events.append("maintenance_retired")
            _unlink(path, dir_fd)

    monkeypatch.setattr(nofollow_fs, "os", _RacingOs(before=before))
    _held_lock_matches(data)
    monkeypatch.undo()
    assert events == ["other_writer_created", "maintenance_retired"] and lock.exists()


def test_retry_is_bounded(monkeypatch, data):
    # 每次打开都被脱链：只重开有限次，最后照旧报错，不会无限循环。
    lock = data.name + ".lock"

    def always(path, flags, dir_fd):
        if os.path.basename(path) == lock:
            os.unlink(path, dir_fd=dir_fd)

    racing = _RacingOs(after=always)
    monkeypatch.setattr(nofollow_fs, "os", racing)
    with pytest.raises(OSError):
        nofollow_fs.open_private_lock_at_path_tightened(data.with_name(lock))
    monkeypatch.undo()
    attempts = [flags for path, flags in racing.opens if os.path.basename(path) == lock]
    # 先按完整路径直接打开一次；之后每轮至多两次 open（复用失败 + 排他新建），共 5 轮。
    assert 2 < len(attempts) <= 11


def test_symlinked_lock_is_still_refused(data, tmp_path):
    # 锁名是符号链接属于篡改证据：不重试，原样拒绝。
    lock = data.parent / (data.name + ".lock")
    lock.unlink()
    target = tmp_path / "elsewhere"
    target.write_text("")
    lock.symlink_to(target)
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs.open_private_lock_at_path_tightened(lock)
    assert lock.is_symlink() and target.read_text() == ""


def test_hard_linked_lock_is_still_refused(data, tmp_path):
    lock = data.parent / (data.name + ".lock")
    os.link(lock, tmp_path / "extra-link")
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs.open_private_lock_at_path_tightened(lock)


def test_data_file_opened_with_the_lock_primitive_keeps_its_refusal(monkeypatch, tmp_path):
    # 有调用点借锁原语私有创建/打开数据文件（如 memory_archive/tokens.py 的 SQLite 库）：名字不是 *.lock，不重试。
    database = tmp_path / "owner" / "tokens.sqlite3"
    database.parent.mkdir()
    database.write_bytes(b"")
    racing = _RacingOs(after=_once(database.name, create=False, action=_unlink))
    monkeypatch.setattr(nofollow_fs, "os", racing)
    with pytest.raises(nofollow_fs.NoFollowPathError):
        nofollow_fs.open_private_lock_beneath_tightened(database.parent, (database.name,))
    monkeypatch.undo()
    assert [path for path, _ in racing.opens].count(database.name) == 1 and not database.exists()


def test_data_file_retired_during_open_is_still_refused(monkeypatch, data):
    # 数据文件不走锁旁件重试：打开期间被脱链照旧拒绝，调用方按原合同处理。
    racing = _RacingOs(after=_once(data.name, create=False, action=_unlink))
    monkeypatch.setattr(nofollow_fs, "os", racing)
    with pytest.raises(nofollow_fs.NoFollowPathError) as caught:
        nofollow_fs.open_readonly_file_beneath(data.parent, (data.name,))
    monkeypatch.undo()
    assert caught.value.unlinked_during_open
    assert [path for path, _ in racing.opens].count(data.name) == 1
