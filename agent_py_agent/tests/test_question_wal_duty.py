"""按提交、工位释放和维护的先后顺序，核对最后一笔提交留下的日志。"""
import sqlite3
import threading
from contextlib import closing, contextmanager, nullcontext
from functools import partial
from pathlib import Path

import pytest

from agent_py_agent.agent.io import history_maintenance, sqlite_pool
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


@pytest.fixture
def copies(monkeypatch):
    jobs = []
    pool = history_maintenance.HISTORY_REPAIR_WORKERS
    submit = pool.submit

    def track(fn, *args, **kwargs):
        job = submit(fn, *args, **kwargs)
        jobs.append(job)
        return job

    monkeypatch.setattr(pool, "submit", track)
    yield jobs
    for job in jobs:
        job.result()


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("scope", ("gateway", "user", "search", "readonly"))
def test_only_maintenance_resumes_a_log_after_reads(tmp_path, count, scope, copies):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.local_storage.schema import _checkpoint_search
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import one_read_snapshot

    if scope == "gateway":
        path = kept_files.db_path_for_root(tmp_path, "gateway")
        borrow = partial(kept_files._borrow_gateway_connection, path)
        maintain = kept_files._checkpoint_gateway
    elif scope == "search":
        path = tmp_path / "local.db"
        store = LocalStore(path, _operations_elsewhere=True)
        borrow, maintain = store._connection, _checkpoint_search
    else:
        path = tmp_path / "runtime.db"
        store = RuntimeRepository(path)
        borrow = RuntimeRepository(path, read_only=True)._runtime_connection if scope == "readonly" else store._runtime_connection
        maintain = store._checkpoint_runtime

    seed = _gateway(tmp_path, count) if scope == "gateway" else nullcontext()
    with seed, closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA wal_autocheckpoint=0")
        if scope != "gateway":
            writer.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
            writer.execute(
                "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                "INSERT INTO history SELECT i,zeroblob(?) FROM h", (count, 36000000 // count),
            )
        with borrow() as db, one_read_snapshot(db):
            assert db.execute("SELECT count(*) FROM history").fetchone()[0] == count
            writer.execute("UPDATE history SET body=x'' WHERE id=1")
            # 给网关留一条空闲连接，确保第一轮确实被读快照拦住。
            with borrow() as short:
                assert short.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] == 0
            sqlite_pool.request_wal_checkpoint(path, maintain)
            copies[0].result()
            assert sqlite_pool.wal_checkpoint_due(path)
            for _ in range(2):
                with borrow() as short:
                    assert short.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] == 0
                copies[-1].result()
            assert db.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] > 0
            assert len(copies) == 1
        assert len(copies) == 1
        sqlite_pool.schedule_idle_retirement(max_entries=1, max_ms=75)
        copies[1].result()
        assert len(copies) == 2 and Path(f"{path}-wal").stat().st_size == 0
        assert writer.execute("SELECT count(*) FROM history").fetchone() == (count,)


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
def test_maintenance_does_not_duplicate_an_inflight_checkpoint(tmp_path, count, copies):
    entered, release = threading.Event(), threading.Event()
    attempts = []

    def copy(path):
        attempts.append(path)
        entered.set()
        release.wait()
        return kept_files._checkpoint_gateway(path)

    with _gateway(tmp_path, count) as (path, writer), closing(sqlite3.connect(path)) as reader:
        reader.execute("BEGIN")
        assert reader.execute("SELECT count(*) FROM history").fetchone() == (count,)
        writer.execute("UPDATE history SET body=x'' WHERE id=1")
        sqlite_pool.request_wal_checkpoint(path, copy)
        try:
            entered.wait()
            sqlite_pool.schedule_idle_retirement(max_entries=1, max_ms=75)
        finally:
            release.set()
        for job in copies:
            job.result()
        assert attempts == [path]
        assert sqlite_pool.wal_checkpoint_due(path)
        reader.rollback()
        # 没有读者归还通知。下一笔达到阈值的同库提交重新交给后台。
        writer.execute("UPDATE history SET body=x'' WHERE id=2")
        sqlite_pool.request_wal_checkpoint(path, copy)
        copies[1].result()
        assert attempts == [path, path]
        assert not sqlite_pool.wal_checkpoint_due(path)
