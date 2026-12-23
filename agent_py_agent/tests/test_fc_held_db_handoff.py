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
