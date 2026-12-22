"""主库出生FD只能在未发表名字下关闭；跨进程锁证明覆盖三个真实入口。"""
import ctypes
import errno
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.io.sqlite_scope import ensure_private_sqlite_birth
from agent_py_agent.agent.local_storage.schema import _private_sqlite_files
from agent_py_agent.agent.owner_snapshot_cache import OwnerSnapshotIndex
from agent_py_agent.agent.scheduler.history_index import SchedulerHistoryIndex


def _invoke(kind, path):
    if kind == 'local':
        _private_sqlite_files(path, create=True)
    elif kind == 'scheduler':
        index = SchedulerHistoryIndex.__new__(SchedulerHistoryIndex)
        index.path, index.source = path, path.with_suffix('.jsonl')
        index._install()
    else:
        with OwnerSnapshotIndex.open(path):
            pass


def _probe(path):
    script = '''import sqlite3,sys
c=sqlite3.connect(sys.argv[1],timeout=0)
try:
 c.execute('BEGIN EXCLUSIVE')
 print('acquired')
 c.rollback()
except sqlite3.OperationalError:
 print('blocked')
finally:c.close()
'''
    return subprocess.check_output([sys.executable, '-c', script, str(path)], text=True).strip()


@pytest.mark.parametrize('kind', ['local', 'scheduler', 'snapshot'])
def test_real_creation_closes_only_unpublished_inode_and_existing_lock_survives(tmp_path, monkeypatch, kind):
    path = tmp_path / 'main.sqlite3'
    original_close = os.close
    closed_births = []

    def close(descriptor):
        inode = os.fstat(descriptor)
        births = [p for p in tmp_path.glob('.main.sqlite3.birth-*')
                  if p.stat().st_ino == inode.st_ino and p.stat().st_dev == inode.st_dev]
        if births:
            assert not path.exists(), 'a raw DB fd must close before canonical publication'
            closed_births.append(inode.st_ino)
        return original_close(descriptor)

    monkeypatch.setattr(os, 'close', close)
    _invoke(kind, path)
    assert len(closed_births) == 1
    assert not list(tmp_path.glob('.main.sqlite3.birth-*'))

    # DELETE journal的主库record lock由另一SQLite连接持有；裸close缺陷会让子进程夺锁。
    keeper = sqlite3.connect(path, timeout=0)
    keeper.execute('PRAGMA journal_mode=DELETE')
    keeper.execute('CREATE TABLE IF NOT EXISTS keeper(value INTEGER)')
    keeper.commit()
    keeper.execute('BEGIN EXCLUSIVE')
    native_connect = sqlite3.connect

    def immediate(*args, **kwargs):
        kwargs['timeout'] = 0
        return native_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, 'connect', immediate)
    try:
        assert _probe(path) == 'blocked'
        try:
            _invoke(kind, path)
        except sqlite3.OperationalError as exc:
            assert 'locked' in str(exc).lower()
        assert keeper.in_transaction
        assert _probe(path) == 'blocked'
        assert len(closed_births) == 1
    finally:
        keeper.rollback()
        keeper.close()


def test_denied_publication_does_not_fallback_to_published_raw_descriptor(tmp_path, monkeypatch):
    path = tmp_path / 'main.sqlite3'

    def denied(*args, **kwargs):
        raise PermissionError('synthetic publication denied')

    monkeypatch.setattr(nofollow_fs, 'publish_exclusive', denied)
    with pytest.raises(PermissionError, match='SQLITE_BIRTH_PUBLICATION_DENIED.*not_started'):
        _private_sqlite_files(path, create=True)
    assert not path.exists()
    assert not list(tmp_path.glob('.main.sqlite3.birth-*'))


def test_racing_publication_preserves_winning_inode(tmp_path, monkeypatch):
    path = tmp_path / 'main.sqlite3'
    publish = nofollow_fs.publish_exclusive

    def winner(source, target, **kwargs):
        Path(target).write_bytes(b'winning canonical bytes')
        return publish(source, target, **kwargs)

    monkeypatch.setattr(nofollow_fs, 'publish_exclusive', winner)
    assert ensure_private_sqlite_birth(path) is False
    assert path.read_bytes() == b'winning canonical bytes'
    assert os.listdir(tmp_path) == ['main.sqlite3']


@pytest.mark.skipif(nofollow_fs._exclusive_rename() is None, reason='平台没有无覆盖改名')
def test_published_name_never_shows_a_second_link(tmp_path, monkeypatch):
    # 并发的打开者按单链接核对；硬链接发表会让它们撞见临时的双链接。
    monkeypatch.setattr(os, 'link', lambda *args, **kwargs: pytest.fail('published through a second link'))
    assert ensure_private_sqlite_birth(tmp_path / 'main.sqlite3') is True
    assert os.listdir(tmp_path) == ['main.sqlite3']


@pytest.mark.parametrize('taken', [False, True])
def test_filesystem_without_exclusive_rename_still_never_overwrites(tmp_path, monkeypatch, taken):
    path = tmp_path / 'main.sqlite3'

    def unsupported(*_args):
        ctypes.set_errno(errno.EINVAL)
        return -1

    publish = nofollow_fs.publish_exclusive

    def racing(source, target, **kwargs):
        if taken:
            path.write_bytes(b'winning canonical bytes')
        return publish(source, target, **kwargs)

    monkeypatch.setattr(nofollow_fs, '_exclusive_rename', lambda: (unsupported, 0, 0))
    monkeypatch.setattr(nofollow_fs, 'publish_exclusive', racing)
    assert ensure_private_sqlite_birth(path) is not taken
    assert path.read_bytes() == (b'winning canonical bytes' if taken else b'')
    assert os.listdir(tmp_path) == ['main.sqlite3'] and path.lstat().st_nlink == 1


@pytest.mark.skipif(os.open not in os.supports_dir_fd or os.link not in os.supports_dir_fd,
                    reason='platform has no descriptor-relative directory publication API')
def test_birth_publication_keeps_supplied_parent_descriptor_anchor(tmp_path):
    parent = tmp_path / 'parent'
    parent.mkdir()
    descriptor = os.open(parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    moved = tmp_path / 'moved'
    try:
        parent.rename(moved)
        parent.mkdir()
        assert ensure_private_sqlite_birth(parent / 'main.sqlite3', parent_fd=descriptor)
        assert (moved / 'main.sqlite3').is_file()
        assert not (parent / 'main.sqlite3').exists()
        assert not list(moved.glob('.main.sqlite3.birth-*'))
        assert ensure_private_sqlite_birth(parent / 'main.sqlite3', parent_fd=descriptor) is False
    finally:
        os.close(descriptor)
