"""同线程一次唤醒只查一次恢复意图，物理连接可以跨拍保留。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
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
        opening = len(seen)  # 真的打开一次库：开之前看，拿到代次锁以后再看
        assert opening
        _read(database)
        assert not guard.runtime_db_recovery_pending(database)
        assert len(seen) == opening
        assert not pool.submit(guard.runtime_db_recovery_pending, database).result()
        assert len(seen) == opening + 1
    with sqlite_connection_scope(True):
        _read(database)
    assert opening + 1 < len(seen) <= 2 * opening + 1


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


@pytest.fixture
def opens(monkeypatch):
    native = sqlite3.connect
    opened = []

    def track(path, **options):
        connection = native(path, **options)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", track)
    return opened


def test_request_transactions_return_to_scope(database, opens):
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    repo = RuntimeRepository(database.parent / "runtime.db")
    opens.clear()
    with sqlite_connection_scope(True):
        with repo.transaction() as db:
            db.execute("CREATE TABLE lease_proof (id INTEGER PRIMARY KEY)")
        with pytest.raises(ValueError):
            with repo.transaction() as db:
                db.execute("INSERT INTO lease_proof VALUES (1)")
                raise ValueError("撤销本次写入")
        with repo.transaction() as db:
            assert db.execute("SELECT count(*) FROM lease_proof").fetchone()[0] == 0
        assert len(opens) == 1
        # 同一线程的内层事务并进外层，不另开连接。
        with repo.transaction() as outer, repo.transaction() as inner:
            assert outer.execute("SELECT 1").fetchone() == inner.execute("SELECT 1").fetchone()
            assert len(opens) == 1


def test_activity_index_reuses_writes_and_refreshes_reads(database, opens):
    from agent_py_agent.agent.owner_activity_index import OwnerActivityIndex

    index = OwnerActivityIndex(database.parent / "activity.sqlite3")
    opens.clear()
    owner = ("test", "owner", "example")
    with sqlite_connection_scope(True):
        index.note_activity(owner, 3.0)
        index.note_activity(owner, 4.0)
        assert len(opens) <= 1
        assert index.row(owner)["last_activity_at"] == 4.0
        index.note_activity(owner, 6.0)
        assert index.row(owner)["last_activity_at"] == 6.0
        assert len(opens) <= 2


def test_inbox_writer_resets_timeout_and_changes(database, opens):
    from agent_py_agent.agent.gateway_parts import inbox_fairness
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(database.parent)
    with inbox_fairness._connect(paths, create=True):
        pass
    opens.clear()
    with sqlite_connection_scope(True):
        with inbox_fairness._connect(paths, wait=2) as db:
            db.execute("INSERT INTO inbox_usage VALUES ('test',1,1)")
        with inbox_fairness._connect(paths, wait=1) as db:
            assert db.execute("PRAGMA busy_timeout").fetchone()[0] <= 1000
            assert db.execute("SELECT units FROM inbox_usage WHERE scope='test'").fetchone() == (1,)
        assert len(opens) <= 1


def test_segment_index_independent_commits_share_connection(database, opens):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.runtime_file_retention import _segment_index
    from agent_py_agent.agent.user_space import kept_files

    paths = gateway_paths_from_root(database.parent)
    with _segment_index(paths, write=True):
        pass
    opens.clear()
    try:
        with sqlite_connection_scope(True):
            for _ in range(2):
                with _segment_index(paths, write=True) as db, db:
                    assert db.execute("SELECT 1 FROM gw_seg_scan WHERE id=1").fetchone() == (1,)
            assert len(opens) <= 1
    finally:
        kept_files.close_connections(paths.root)


def test_history_ledger_independent_writes_reuse_in_request(database, opens):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger

    ledger = GatewayHistoryLedger(SimpleNamespace(storage=SimpleNamespace(root=database.parent)))
    from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed

    with sqlite_connection_scope(True):
        for durable, timeout in ((False, 2.0), (True, 1.0)):
            with ledger.connection(durable=durable, sqlite_timeout=timeout) as db:
                assert db.execute("PRAGMA synchronous").fetchone()[0] == (2 if durable else 1)
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == int(timeout * 1000)
        assert len(opens) == 1
    assert physical_sqlite_close_confirmed(opens[0])


def test_projection_writer_verifies_parent_once_then_rejects_link(database, monkeypatch):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.io import readonly_sqlite as reader

    path = database.parent / "state" / "events.sqlite3"
    with private_projection_connection(path) as db:
        db.execute("PRAGMA user_version=7")
    observations = []
    original = reader._chain_level_stat

    def observe(directory, parent):
        observations.append(directory)
        return original(directory, parent)

    with sqlite_connection_scope(True):
        with private_projection_connection(path) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (7,)
        monkeypatch.setattr(reader, "_chain_level_stat", observe)
        with private_projection_connection(path) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert not observations
        moved = database.parent.rename(database.parent.with_name("moved"))
        database.parent.symlink_to(moved, target_is_directory=True)
        with pytest.raises((OSError, ValueError)):
            with private_projection_connection(path):
                pytest.fail("写连接不能沿链接回到原目录")


def test_new_writer_after_retirement_checks_ancestor_permissions(database):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer

    path = database.parent / "state" / "events.sqlite3"
    with sqlite_connection_scope(True):
        with private_projection_connection(path) as db:
            db.execute("PRAGMA user_version=7")
        discard_budgeted_writer(path)
        database.parent.chmod(0o707)
        try:
            with pytest.raises(PermissionError):
                with private_projection_connection(path):
                    pytest.fail("重新打开前必须重查祖先权限")
        finally:
            database.parent.chmod(0o700)


def test_activity_leases_keep_durability_separate(database, opens):
    from agent_py_agent.agent.owner_activity_index import (
        _ORPHAN_JOURNAL_TIMEOUT_SECONDS,
        OwnerActivityIndex,
        _orphan_writer,
    )

    index = OwnerActivityIndex(database.parent / "activity.sqlite3")
    with index._write() as db:
        original = db.execute("PRAGMA synchronous").fetchone()[0]
    opens.clear()
    with sqlite_connection_scope(True):
        with _orphan_writer(index.path, install=False) as db:
            assert db.execute("PRAGMA synchronous").fetchone()[0] == 1
        for timeout in (_ORPHAN_JOURNAL_TIMEOUT_SECONDS, 1.0, 2.0):
            with index._write(timeout) as db:
                assert db.execute("PRAGMA synchronous").fetchone()[0] == original
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == int(timeout * 1000)
        assert len(opens) <= 2
