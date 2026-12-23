"""同一用户的本地索引跨请求借还，真实 SQLite 物理打开与提交计数。"""

import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.io import sqlite_scope
from agent_py_agent.agent.io.sqlite_pool import physical_sqlite_close_confirmed
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.runtime_db import recovery_guard as guard
from agent_py_agent.tests.support.sqlite_cache import isolated_sqlite_cache as isolated_sqlite_cache

pytestmark = [pytest.mark.skipif(os.name != "posix", reason="POSIX 停放栈"),
              pytest.mark.usefixtures("isolated_sqlite_cache")]


@pytest.fixture(params=["local/main", "feishu/scoped"])
def local(tmp_path, request):
    return LocalStore(tmp_path / request.param / "local_store" / "local.db", _operations_elsewhere=True)


@pytest.fixture
def openings(local, monkeypatch):
    native = sqlite3.connect
    opened = []

    def connect(path, **options):
        conn = native(path, **options)
        if path == local.db_path:
            opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    return opened


def test_local_pages_follow_owner_across_workers_and_release_to_exclusive(local, openings):
    from agent_py_agent.agent.local_storage.events import _LOCAL_CONNECTION_TIMEOUT

    def read_again():
        token = _LOCAL_CONNECTION_TIMEOUT.set(0.0)
        try:
            with sqlite_scope.sqlite_request_scope(), local._connection() as db:
                assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 0
                assert db.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
                return db._target
        finally:
            _LOCAL_CONNECTION_TIMEOUT.reset(token)

    with sqlite_scope.sqlite_request_scope():
        local.upsert_record(source_type="fact", source_id="1", title="跨请求", content="已提交")
        sqlite_scope.release_idle_scope_connections()
        with local._connection() as db:
            assert not db.in_transaction
    with ThreadPoolExecutor(1) as worker:
        borrowed = worker.submit(read_again).result()
    with sqlite_scope.sqlite_request_scope(), local._connection() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] > 0
    assert openings == [borrowed]
    assert not physical_sqlite_close_confirmed(borrowed)
    with guard.runtime_db_generation_guard(local.db_path, exclusive=True, create_intent=False):
        assert physical_sqlite_close_confirmed(borrowed)


def test_local_record_and_audit_share_one_commit(local):
    statements = []
    with sqlite_scope.sqlite_request_scope():
        with local._connection() as db:
            db.set_trace_callback(statements.append)
        record = local.log_record(source_type="fact", source_id="1", title="账本", content="正文")
        with local._connection() as db:
            db.set_trace_callback(None)
            assert db.execute("SELECT count(*) FROM events WHERE record_id=?", (record.id,)).fetchone()[0] == 2
            assert not db.in_transaction
    assert statements.count("COMMIT") == 1


def test_most_recent_return_is_the_next_local_borrow(local, openings):
    with sqlite_scope.sqlite_request_scope():
        with local._connection() as outer, local._connection() as inner:
            last = outer._target
            assert inner._target is not last
    assert len(openings) == 2
    assert all(not physical_sqlite_close_confirmed(conn) for conn in openings)
    with sqlite_scope.sqlite_request_scope(), local._connection() as again:
        assert again._target is last
    assert len(openings) == 2
