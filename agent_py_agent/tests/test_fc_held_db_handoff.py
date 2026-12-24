"""验证真实 SQLite 初次登记、退役和热门连接交错时的租期。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, current_thread

import pytest

from agent_py_agent.agent.io import readonly_sqlite as reader
from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 代次门"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


@pytest.fixture(params=["local/main", "feishu/scoped"])
def database(tmp_path, request):
    path = tmp_path / request.param / "projection.sqlite3"
    path.parent.mkdir(mode=0o700, parents=True)
    with guard.runtime_db_generation_guard(path), closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=7")
    return path


def test_register_between_retirement_live_and_opening_observations(database, monkeypatch):
    observed, registered = Event(), Event()
    held_lock, native = guard._HELD_LOCK, sqlite3.connect
    retirements = []
    owner = current_thread()

    class AfterSnapshot:
        def __enter__(self):
            return held_lock.__enter__()

        def __exit__(self, *args):
            held_lock.__exit__(*args)
            # 退役线程刚在登记表里看到空，先让开库线程登记并退出 opening 状态。
            if current_thread() is not owner and not observed.is_set():
                observed.set()
                assert registered.wait(10)

    def opening(path, **options):
        retirements.append(pool.submit(guard.retire_parked_runtime_connections, database))
        assert observed.wait(10)
        return native(path, **options)

    with sqlite_connection_scope(True), ThreadPoolExecutor(1) as pool:
        monkeypatch.setattr(guard, "_HELD_LOCK", AfterSnapshot())
        monkeypatch.setattr(sqlite3, "connect", opening)
        with reader.readonly_sqlite_connection(database) as lease:
            conn = lease._target
            assert id(conn) in guard._records()[0]
            assert database not in guard._OPENING_READERS
            registered.set()
            assert retirements[0].result() == 0
            assert lease.execute("PRAGMA user_version").fetchone() == (7,)
        assert physical_sqlite_close_confirmed(conn)
        assert database not in guard._PARKED_EPOCHS


def test_long_request_rechecks_external_intent_after_each_wait(database):
    from agent_py_agent.agent.io.sqlite_scope import (
        release_idle_scope_connections,
        sqlite_request_scope,
    )

    with sqlite_request_scope():
        with reader.readonly_sqlite_connection(database) as active:
            conn = active._target
            database.with_name(database.name + ".recovery-intent.json").touch(mode=0o600)
            assert active.execute("PRAGMA user_version").fetchone() == (7,)
        release_idle_scope_connections()  # 等模型、等工具之前都要走这里
        with pytest.raises(reader.ProjectionReadUnavailableError) as failure:
            with reader.readonly_sqlite_connection(database):
                pytest.fail("长请求等完回来的下一次借用漏查外进程意图")
        assert failure.value.reason == "recovery_pending"
        assert physical_sqlite_close_confirmed(conn)


def test_short_reads_never_evict_or_allocate_lane_slots(database):
    from agent_py_agent.agent.io import sqlite_scope as scopes

    with scopes.sqlite_lane_read_scope():
        with reader.readonly_sqlite_connection(database) as hot:
            conn = hot._target
        for i in range(scopes._SQLITE_SCOPE_MAX_CONNECTIONS_COUNT):
            path = database.with_name(f"short-{i}.sqlite3")
            with closing(sqlite3.connect(path)) as db:
                db.execute("PRAGMA user_version=1")
            with reader.readonly_sqlite_connection(path, stable_wal_snapshot=True) as short:
                assert short.execute("PRAGMA user_version").fetchone() == (1,)
        assert len(scopes.current_projection_scope().reads) == 1
        with reader.readonly_sqlite_connection(database) as again:
            assert again._target is conn


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_held_reader_validates_sidefiles_each_tick(database, suffix, monkeypatch):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_lane_read_scope

    checked = []
    original = reader._regular_file_stat
    side = database.with_name(database.name + suffix)

    def check(path, *, require_owner=False, transient_unlinked=False):
        if path == side:
            checked.append(path)
        return original(path, require_owner=require_owner, transient_unlinked=transient_unlinked)

    monkeypatch.setattr(reader, "_regular_file_stat", check)
    with sqlite_lane_read_scope():
        with guard.sqlite_wakeup():
            for _ in range(2):
                with reader.readonly_sqlite_connection(database) as db:
                    assert db.execute("PRAGMA user_version").fetchone() == (7,)
        assert checked == [side]
        target = database.with_name("protected")
        target.write_bytes(b"untouched")
        os.link(target, side)
        with guard.sqlite_wakeup(), pytest.raises(reader.ProjectionReadUnavailableError, match="single-link regular"):
            with reader.readonly_sqlite_connection(database):
                pytest.fail("车道下一拍必须拒绝侧车链接")
        assert checked == [side, side]
        assert target.read_bytes() == b"untouched"


def test_long_request_direct_open_after_external_intent(database):
    from agent_py_agent.agent.io.sqlite_scope import sqlite_request_scope

    with sqlite_request_scope():
        assert not guard.runtime_db_recovery_pending(database)
        database.with_name(database.name + ".recovery-intent.json").touch(mode=0o600)
        with pytest.raises(guard.RuntimeDatabaseDeferred, match="recovery_pending"):
            with guard.runtime_db_generation_guard(database):
                pytest.fail("新物理打开不能沿用上次读到的无意图")


def test_long_request_write_pool_after_external_intent(database):
    from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
        private_projection_connection,
    )
    from agent_py_agent.agent.io.sqlite_scope import (
        release_idle_scope_connections,
        sqlite_request_scope,
    )

    with sqlite_request_scope():
        with private_projection_connection(database) as writer:
            assert writer.execute("PRAGMA user_version").fetchone() == (7,)
        database.with_name(database.name + ".recovery-intent.json").write_text("{}")
        release_idle_scope_connections()  # 等模型、等工具之前都要走这里
        with pytest.raises(guard.RuntimeDatabaseRecoveryRequired, match="connection_generation_conflict"):
            with private_projection_connection(database):
                pytest.fail("写池借用时必须重查外进程的意图")


def test_per_database_epoch_cleanup_does_not_scan_other_owners(database, monkeypatch):
    scans = []

    class Registry(dict):
        def values(self):
            scans.append(len(self))
            return super().values()

    monkeypatch.setattr(guard, "_HELD_CONNECTIONS", Registry(guard._HELD_CONNECTIONS))
    with sqlite_connection_scope(True):
        with reader.readonly_sqlite_connection(database) as db:
            assert db.execute("PRAGMA user_version").fetchone() == (7,)
    assert database not in guard._PARKED_EPOCHS
    assert database not in guard._HELD_PATH_COUNTS
    assert len(scans) == 0
