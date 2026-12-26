"""另一条连接留下整本日志时，问答只写自己的页。"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import closing, contextmanager

import pytest

from agent_py_agent.agent.io import history_maintenance, sqlite_pool
from agent_py_agent.agent.io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("scope", ("user", "gateway", "search"))
def test_foreground_commit_never_backfills_another_writers_pages(tmp_path, scope, count, monkeypatch):
    if scope == "search":
        path = tmp_path / "local.db"
        store = LocalStore(path, _operations_elsewhere=True)
    else:
        path = kept_files.db_path_for_root(tmp_path, scope)

    @contextmanager
    def writer():
        if scope == "search":
            with store._connection() as db:
                yield db
                db.commit()
        else:
            with kept_files.transaction(tmp_path, scope=scope) as db:
                yield db

    if scope == "user":
        repo = RuntimeRepository(path)
    with writer() as db:
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY, body BLOB)")
    foreground = threading.get_ident()
    started_or_done, release = threading.Event(), threading.Event()
    original = sqlite_pool.checkpoint_wal
    submit = history_maintenance.HISTORY_REPAIR_WORKERS.submit
    jobs = []
    workers = []

    def track_submit(fn, *args, **kwargs):
        job = submit(fn, *args, **kwargs)
        if args and args[-1] == path:
            jobs.append(job)
            # 工位在复制前就退出也要唤醒测试，由实际进入复制的线程数判定失败。
            job.add_done_callback(lambda _: started_or_done.set())
        return job

    def checkpoint(db):
        workers.append(threading.get_ident())
        assert threading.get_ident() != foreground
        started_or_done.set()
        release.wait()
        return original(db)

    monkeypatch.setattr(history_maintenance.HISTORY_REPAIR_WORKERS, "submit", track_submit)
    monkeypatch.setattr(sqlite_pool, "checkpoint_wal", checkpoint)
    try:
        with closing(sqlite3.connect(path)) as seed:
            seed.execute("PRAGMA wal_autocheckpoint=0")
            seed.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            before = path.stat().st_size
            seed.execute(
                "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
                "INSERT INTO history SELECT i,zeroblob(1800) FROM h", (count,),
            )
            seed.commit()
            wal = path.with_name(path.name + "-wal")
            size = wal.stat().st_size
            page = seed.execute("PRAGMA page_size").fetchone()[0]
            assert size > 1000 * page
            try:
                with writer() as db:
                    update = "UPDATE history SET body=zeroblob(1500) WHERE id=1"
                    if scope == "user":
                        # 结清运行和任务时会先释放内层保存点。真正的落盘与回填通知都属于外层。
                        with repo._runtime_connection() as joined:
                            joined.execute(update)
                            joined.commit()
                        assert db.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] == 1500
                        assert seed.execute("SELECT length(body) FROM history WHERE id=1").fetchone()[0] == 1800
                        assert not jobs and not workers
                    else:
                        db.execute(update)
                assert path.stat().st_size == before
                assert 0 < wal.stat().st_size - size <= 2 * (page + 24)
                assert seed.execute("SELECT length(body) FROM history WHERE id=1").fetchone() == (1500,)
                if size >= SQLITE_JOURNAL_SIZE_LIMIT_BYTES:
                    assert jobs
                    started_or_done.wait()
                    assert len(workers) == 1 and workers[0] != foreground
                    with writer() as db:
                        db.execute("UPDATE history SET body=zeroblob(1600) WHERE id=2")
                    assert path.stat().st_size == before
            finally:
                release.set()
                # 第一笔工位退出前还可能派发第二笔提交的通知，等实际派发的每个任务归还。
                for job in jobs:
                    job.result()
            if size >= SQLITE_JOURNAL_SIZE_LIMIT_BYTES:
                assert len(workers) == 1
                assert wal.stat().st_size <= SQLITE_JOURNAL_SIZE_LIMIT_BYTES
                assert path.stat().st_size > before
                assert seed.execute("SELECT length(body) FROM history WHERE id=2").fetchone() == (1600,)
            else:
                assert not jobs and not workers
            assert seed.execute("SELECT count(*) FROM history").fetchone() == (count,)
    finally:
        if scope != "search":
            kept_files.close_connections(tmp_path, scope=scope)
