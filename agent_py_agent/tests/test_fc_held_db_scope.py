"""按物理连接、文件观测和代次门的实际结果验证只读租期。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.io import readonly_sqlite as reader
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 只读复用"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


def _create(path, version):
    with guard.runtime_db_generation_guard(path), closing(sqlite3.connect(path)) as db:
        db.execute(f"PRAGMA user_version={version}")


@pytest.fixture(params=["local/main", "feishu/scoped"])
def database(tmp_path, request):
    path = tmp_path / request.param / "data" / "projection.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True)
    _create(path, 1)
    return path


def _read(path):
    with reader.readonly_sqlite_connection(path) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def test_one_chain_verification_and_two_main_stats_per_reuse(database, monkeypatch):
    observed, levels = [], []
    original_stat, original_level, connect = os.stat, reader._chain_level_stat, sqlite3.connect

    def observe(path, *, dir_fd=None, follow_symlinks=True):
        observed.append((path, follow_symlinks))
        return original_stat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)

    def level(directory, parent_fd):
        levels.append(directory)
        return original_level(directory, parent_fd)

    opening = Mock(wraps=connect)
    monkeypatch.setattr(reader, "_chain_level_stat", level)
    monkeypatch.setattr(sqlite3, "connect", opening)
    with sqlite_connection_scope(True):
        assert _read(database) == 1
        assert len(levels) == len(database.parent.parts)
        monkeypatch.setattr(os, "stat", observe)
        assert _read(database) == 1
        assert opening.call_count == 1
        assert [item for item in observed if item[0] == database] == [(database, False)] * 2
        assert len(observed) <= 3
        assert len(levels) == len(database.parent.parts)


def test_replace_and_link_back_to_moved_directory(database):
    replacement = database.with_suffix(".new")
    _create(replacement, 2)
    with sqlite_connection_scope(True):
        assert _read(database) == 1
        os.replace(replacement, database)
        assert _read(database) == 2
        parent = database.parent.parent
        moved = parent.rename(parent.with_name("moved"))
        parent.symlink_to(moved, target_is_directory=True)
        with pytest.raises(reader.ProjectionReadUnavailableError):
            _read(database)


@pytest.mark.parametrize("intent,consume", [(True, False), (False, True), (False, False)])
def test_exclusive_retires_idle_reader_in_other_thread(database, intent, consume):
    idle, resume = Event(), Event()

    def worker():
        with sqlite_connection_scope(True):
            assert _read(database) == 1
            idle.set()
            assert resume.wait(10)
            return _read(database)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(worker)
        try:
            assert idle.wait(10)
            if consume:
                guard.request_runtime_db_recovery(database)
            with guard.runtime_db_generation_guard(database, exclusive=True, create_intent=intent,
                                                  consume_intent=consume):
                with closing(sqlite3.connect(database)) as db:
                    db.execute("PRAGMA user_version=2")
        finally:
            resume.set()
        assert future.result() == 2


def test_external_intent_releases_reader_before_scope_exit(database):
    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        assert _read(database) == 1
        pool.submit(guard.request_runtime_db_recovery, database).result()
        with pytest.raises(reader.ProjectionReadUnavailableError) as caught:
            _read(database)
        assert caught.value.reason == "recovery_pending"
        assert database not in guard._records()[1]


@pytest.mark.parametrize("owner_step", [False, True])
def test_worker_reuses_then_releases(database, monkeypatch, owner_step):
    from agent_py_agent.agent.gateway_parts.owner_steps import OwnerSteps
    from agent_py_agent.agent.gateway_parts.request_worker import _DispatchWork
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed

    original = sqlite3.connect
    opened = []

    def track(db_path, **options):
        connection = original(db_path, **options)
        opened.append(connection)
        return connection

    def work():
        return _read(database), _read(database)

    monkeypatch.setattr(sqlite3, "connect", track)
    if owner_step:
        with closing(OwnerSteps()) as steps:
            assert steps.run(database, work) == (1, 1)
            thread = steps._line.thread
        thread.join(10)
        assert not thread.is_alive()
    else:
        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(_DispatchWork(work).run).result() == (1, 1)
    assert len(opened) == 1
    assert physical_sqlite_close_confirmed(opened[0])


def test_managed_projection_can_reuse_from_birth(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    path = tmp_path / "projection_state" / "recovery_pending.sqlite3"
    with private_projection_connection(path) as db:
        db.execute("PRAGMA user_version=1")
    opening = Mock(wraps=sqlite3.connect)
    monkeypatch.setattr(sqlite3, "connect", opening)
    with sqlite_lane_read_scope():
        for _ in range(2):
            with private_projection_connection(path, read_only=True) as db:
                assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert opening.call_count == 1


def test_recovery_at_admission_releases_all_idle_read_modes(database):
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed

    with sqlite_connection_scope(True):
        with reader.readonly_sqlite_connection(database) as first:
            assert first.execute("PRAGMA user_version").fetchone() == (1,)
        with reader.readonly_sqlite_connection(database, require_private_directory=False) as second:
            assert second.execute("PRAGMA user_version").fetchone() == (1,)
        guard.request_runtime_db_recovery(database)
        guard.retire_local_idle_runtime_connections(database)
        assert physical_sqlite_close_confirmed(first._target)
        assert physical_sqlite_close_confirmed(second._target)


def test_active_reader_keeps_fence_until_return(database):
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
    from agent_py_agent.agent.io.sqlite_probe import sqlite_connections_locked_out

    def try_generation():
        with guard.runtime_db_generation_guard(database, exclusive=True, create_intent=False):
            with sqlite_connections_locked_out(database):
                return True

    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        with reader.readonly_sqlite_connection(database) as active:
            with pytest.raises(guard.RuntimeDatabaseDeferred, match="generation_busy"):
                pool.submit(try_generation).result()
            assert active.execute("PRAGMA user_version").fetchone() == (1,)
        assert physical_sqlite_close_confirmed(active._target)
        assert pool.submit(try_generation).result()


def test_lanes_share_only_idle_connections(database, monkeypatch):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    opening = Mock(wraps=sqlite3.connect)
    monkeypatch.setattr(sqlite3, "connect", opening)

    def other_lane():
        with sqlite_lane_read_scope():
            return _read(database)

    with sqlite_lane_read_scope(), ThreadPoolExecutor(1) as pool:
        assert _read(database) == 1
        assert pool.submit(other_lane).result() == 1
        assert _read(database) == 1
        assert opening.call_count == 1
        with reader.readonly_sqlite_connection(database) as active:
            assert pool.submit(other_lane).result() == 1
            assert opening.call_count == 2
            assert active.execute("PRAGMA user_version").fetchone() == (1,)


def test_scheduler_owner_root_uses_bounded_resolution(tmp_path, monkeypatch):
    from pathlib import Path

    from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane

    root = tmp_path / "data" / "scheduler"
    root.mkdir(parents=True)
    with sqlite_owner_lane(root):
        pass
    original = Path.resolve
    calls = []

    def count(path, strict=False):
        calls.append(path)
        return original(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", count)
    with sqlite_owner_lane(root):
        pass
    assert calls == []


def test_explicit_short_read_inside_lane_does_not_take_its_connection(database):
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    with sqlite_lane_read_scope():
        with reader.readonly_sqlite_connection(database) as first:
            assert first.execute("PRAGMA user_version").fetchone() == (1,)
        with sqlite_connection_scope(False), reader.readonly_sqlite_connection(database) as short:
            assert short is not first._target
        assert physical_sqlite_close_confirmed(short)
        with reader.readonly_sqlite_connection(database) as again:
            assert again._target is first._target
    assert physical_sqlite_close_confirmed(first._target)


def test_exclusive_during_native_open_prevents_parking(database, monkeypatch):
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed

    native = sqlite3.connect

    def try_exclusive():
        with guard.runtime_db_generation_guard(database, exclusive=True, create_intent=False):
            pytest.fail("读者已持有共享门，不能换库")

    def opening(path, **options):
        with pytest.raises(guard.RuntimeDatabaseDeferred, match="generation_busy"):
            pool.submit(try_exclusive).result()
        return native(path, **options)

    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(sqlite3, "connect", opening)
        with reader.readonly_sqlite_connection(database) as active:
            assert active.execute("PRAGMA user_version").fetchone() == (1,)
        assert physical_sqlite_close_confirmed(active._target)
