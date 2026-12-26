"""按归还、工位释放和维护的先后顺序，核对最后一笔提交留下的日志。"""
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files


@contextmanager
def _gateway(root, count):
    path = kept_files.db_path_for_root(root, "gateway")
    with kept_files.transaction(root, scope="gateway") as db:
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
    try:
        with closing(sqlite3.connect(path, isolation_level=None)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            writer.execute(
                "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 36000000 // count),
            )
            assert sqlite_pool.wal_checkpoint_due(path)
            yield path, writer
            assert writer.execute("SELECT count(*) FROM history").fetchone()[0] == count
    finally:
        kept_files.close_connections(root, scope="gateway")


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("blocker", ("borrowed", "reader", "external"))
def test_last_write_survives_until_release_or_maintenance(tmp_path, blocker, count):
    attempted, done = threading.Event(), threading.Event()
    attempts = []

    def copy(path):
        result = kept_files._checkpoint_gateway(path)
        attempts.append(Path(f"{path}-wal").stat().st_size)
        (attempted if len(attempts) == 1 else done).set()
        return result

    with _gateway(tmp_path, count) as (path, writer):
        borrow = nullcontext(writer) if blocker == "external" else kept_files._borrow_gateway_connection(path)
        with borrow as reader:
            if blocker != "borrowed":
                # 另借一条归还。后台可以做 PASSIVE，但不能截断前一条的快照。
                with kept_files._borrow_gateway_connection(path):
                    pass
                reader.execute("BEGIN")
                assert reader.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] > 0
                with closing(sqlite3.connect(path, isolation_level=None)) as other:
                    other.execute("PRAGMA wal_autocheckpoint=0")
                    other.execute("UPDATE history SET body=x'' WHERE id=1")
            sqlite_pool.request_wal_checkpoint(path, copy)
            assert attempted.wait(5)
            assert sqlite_pool.wal_checkpoint_due(path)
            if blocker != "borrowed":
                assert reader.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] > 0
                if blocker != "external":
                    reader.execute("COMMIT")
        if blocker == "external":
            writer.execute("COMMIT")
            sqlite_pool.schedule_idle_retirement(max_entries=1, max_ms=75)
        assert done.wait(5), attempts
        assert attempts == [attempts[0], 0]
        assert writer.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] == (
            36000000 // count if blocker == "borrowed" else 0
        )


@pytest.mark.parametrize("count", (4500, 45000))
def test_free_worker_picks_next_database_and_late_commit(tmp_path, count, monkeypatch):
    copied, release, second, late = (threading.Event() for _ in range(4))
    order = []

    def copy(path):
        result = kept_files._checkpoint_gateway(path)
        order.append(path)
        if len(order) == 1:
            copied.set()
            assert release.wait(10)
        else:
            (second if path == b else late).set()
        return result

    with _gateway(tmp_path / "a", count) as (a, writer), _gateway(tmp_path / "b", count) as (b, _):
        try:
            with monkeypatch.context() as scope:
                limits = sqlite_pool.sqlite_capacity_limits()
                scope.setattr(sqlite_pool, "sqlite_capacity_limits", lambda: dict(limits, per_process=1))
                sqlite_pool.request_wal_checkpoint(a, copy)
                assert copied.wait(5)
                sqlite_pool.request_wal_checkpoint(b, copy)
                writer.execute("UPDATE history SET body=zeroblob(?)", (36000000 // count + 1,))
                assert sqlite_pool.wal_checkpoint_due(a)
                sqlite_pool.request_wal_checkpoint(a, copy)
        finally:
            release.set()
        assert second.wait(5), order
        assert late.wait(5), order
        assert order == [a, b, a]
        assert not sqlite_pool.wal_checkpoint_due(a) and not sqlite_pool.wal_checkpoint_due(b)


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("scope", ("user", "search", "readonly"))
def test_releasing_read_lease_wakes_only_its_database(tmp_path, count, scope):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.local_storage.schema import _checkpoint_search
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import one_read_snapshot

    if scope == "search":
        path = tmp_path / "local.db"
        store = LocalStore(path, _operations_elsewhere=True)
        borrow = store._connection
        maintain = _checkpoint_search
    else:
        path = tmp_path / "runtime.db"
        store = RuntimeRepository(path)
        borrow = RuntimeRepository(path, read_only=True)._runtime_connection if scope == "readonly" else store._runtime_connection
        maintain = store._checkpoint_runtime

    attempted, finished = threading.Event(), threading.Event()
    sizes = []

    def copy(db_path):
        result = maintain(db_path)
        sizes.append(Path(f"{db_path}-wal").stat().st_size)
        (attempted if len(sizes) == 1 else finished).set()
        return result

    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        with borrow() as db, one_read_snapshot(db):
            assert db.execute("SELECT count(*) FROM history").fetchone()[0] == 0
            writer.execute(
                "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 36000000 // count),
            )
            sqlite_pool.request_wal_checkpoint(path, copy)
            assert attempted.wait(5)
            assert db.execute("SELECT count(*) FROM history").fetchone()[0] == 0
        assert finished.wait(5), sizes
        assert len(sizes) == 2 and sizes[0] > 0 and sizes[1] == 0
        assert writer.execute("SELECT count(*) FROM history").fetchone()[0] == count
