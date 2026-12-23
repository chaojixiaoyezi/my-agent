"""同线程一次唤醒只查一次恢复意图，物理连接可以跨拍保留。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope, sqlite_lane_read_scope
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 读连接复用"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


@pytest.fixture(params=["local/main", "feishu/scoped"])
def database(tmp_path, request):
    path = tmp_path / request.param / "projection.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True)
    with guard.runtime_db_generation_guard(path), closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=1")
    return path


def _read(path):
    with readonly_sqlite_connection(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)


def test_request_samples_once_per_path_and_thread(database, monkeypatch):
    seen = []
    intent = database.name + ".recovery-intent.json"

    def observe(original):
        def call(path, *, dir_fd=None, follow_symlinks=True):
            if not isinstance(path, int) and Path(path).name == intent:
                seen.append(path)
            if original is old_lstat:
                return original(path, dir_fd=dir_fd)
            return original(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        return call

    old_lstat = os.lstat
    monkeypatch.setattr(os, "lstat", observe(old_lstat))
    monkeypatch.setattr(os, "stat", observe(os.stat))
    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        _read(database)
        with sqlite_connection_scope(True):
            _read(database)
        assert not guard.runtime_db_recovery_pending(database)
        assert len(seen) == 1
        assert not pool.submit(guard.runtime_db_recovery_pending, database).result()
        assert len(seen) == 2
    with sqlite_connection_scope(True):
        _read(database)
    assert len(seen) == 3


def test_idle_reader_yields_on_next_dispatch_work(database):
    from agent_py_agent.agent.gateway_parts.request_worker import _DispatchWork
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed

    def first_tick():
        with readonly_sqlite_connection(database) as ro:
            assert ro.execute("PRAGMA user_version").fetchone() == (1,)
        # 其他进程直接发表意图，不通过本进程的写端通知。
        database.with_name(database.name + ".recovery-intent.json").touch(mode=0o600)
        _read(database)
        return ro._target

    with sqlite_lane_read_scope():
        conn = _DispatchWork(first_tick).run()
        assert not physical_sqlite_close_confirmed(conn)
        with pytest.raises(ProjectionReadUnavailableError) as caught:
            _DispatchWork(lambda: _read(database)).run()
        assert caught.value.reason == "recovery_pending"
        assert physical_sqlite_close_confirmed(conn)
