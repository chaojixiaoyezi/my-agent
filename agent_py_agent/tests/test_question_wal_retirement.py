"""回填占住存储维护时，另一用户的过期连接仍能按原通道清退。"""
import threading

import pytest

from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_question_wal_duty import _gateway


@pytest.mark.parametrize("count", (4500, 45000))
def test_retirement_is_independent_of_serial_copy(tmp_path, count, monkeypatch):
    registry = sqlite_pool._Registry()
    registry.next_retirement = float("inf")
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    idle = tmp_path / "idle.db"
    idle.touch()
    identity = idle.stat()
    retired = threading.Event()
    with sqlite_pool.checkout_budgeted_writer(
        idle, (identity.st_dev, identity.st_ino),
        open_connection=lambda: sqlite_pool.open_budgeted_sqlite(idle, check_same_thread=False),
        prepare_close=lambda conn: retired.set(),
    ) as db:
        db.execute("CREATE TABLE history(id INTEGER PRIMARY KEY)")
        db.execute(
            "WITH RECURSIVE h(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM h WHERE i<?) "
            "INSERT INTO history SELECT i FROM h", (count,),
        )
        db.commit()
    [entry] = registry.entries[idle]
    entry.idle_since = sqlite_pool._now() - sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS - 1
    started, release, finished = (threading.Event() for _ in range(3))
    workers = []

    def copy(path):
        workers.append((path, threading.current_thread().name))
        if path == a:
            started.set()
            assert release.wait(10)
        result = kept_files._checkpoint_gateway(path)
        if path == b:
            finished.set()
        return result

    with _gateway(tmp_path / "local", count) as (a, _), _gateway(tmp_path / "feishu", count) as (b, _):
        try:
            sqlite_pool.request_wal_checkpoint(a, copy)
            assert started.wait(5)
            sqlite_pool.request_wal_checkpoint(b, copy)
            assert sqlite_pool.schedule_idle_retirement(max_entries=16, max_ms=500)
            assert retired.wait(5)
            assert registry.retirement_future.result(timeout=5) == 1
            assert sqlite_pool.physical_sqlite_close_confirmed(entry.conn)
            assert len(workers) == 1
        finally:
            release.set()
            assert finished.wait(5)
        assert [path for path, _ in workers] == [a, b]
        assert all(name.startswith("history-repair") for _, name in workers)
        assert not sqlite_pool.wal_checkpoint_due(a) and not sqlite_pool.wal_checkpoint_due(b)


@pytest.mark.parametrize("count", (4500, 45000))
@pytest.mark.parametrize("copy_first", (True, False))
def test_only_free_history_workers_take_jobs(tmp_path, count, copy_first, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_context as history

    registry = sqlite_pool._Registry()
    monkeypatch.setattr(sqlite_pool, "_REGISTRY", registry)
    queue = history._HistoryRepairQueue()
    monkeypatch.setattr(history, "_HISTORY_REPAIR_QUEUE", queue)
    started, release, finished = (threading.Event() for _ in range(3))
    seen, snapshots = [], []
    wait = history.wait_futures

    def copy(db_path):
        started.set()
        assert release.wait(10)
        try:
            return kept_files._checkpoint_gateway(db_path)
        finally:
            finished.set()

    def repair(store, thread_id):
        seen.append(thread_id)
        assert release.wait(10)
        return dict(legacy_complete=True, repairs_remaining=False, index_ready=True, repair_error=False)

    def observe(futures):
        if not copy_first:
            sqlite_pool.request_wal_checkpoint(path, copy)
        with history._HISTORY_REPAIR_LOCK:
            snapshots.append((len(futures), len(history._HISTORY_REPAIR_RUNNING), list(queue),
                              registry.checkpoint_active, list(registry.checkpoints)))
        assert not history.gateway_history_repairs_due()
        assert history.gateway_history_repair_due_seconds() is None
        release.set()
        return wait(futures)

    monkeypatch.setattr(history, "_catch_up_history_index", repair)
    monkeypatch.setattr(history, "wait_futures", observe)
    with _gateway(tmp_path / "local", count) as (path, writer):
        keys = [(str(path), str(row[0])) for row in writer.execute("SELECT id FROM history ORDER BY id LIMIT 4")]
        for key in keys:
            queue[key] = (path, 0, 0.0, "")
        try:
            if copy_first:
                sqlite_pool.request_wal_checkpoint(path, copy)
                assert started.wait(5)
            taken = history.maintain_gateway_history_repairs()
        finally:
            release.set()
            assert finished.wait(10)
        if copy_first:
            assert snapshots == [(3, 3, keys[3:], path, [])]
            assert taken == 3 and queue[keys[-1]] == (path, 0, 0.0, "")
            assert history.gateway_history_repairs_due()
            assert history.maintain_gateway_history_repairs() == 1
        else:
            assert snapshots == [(4, 4, [], None, [path])]
            assert taken == 4
        assert sorted(seen) == [key[1] for key in keys]
        assert not queue and not history._HISTORY_REPAIR_RUNNING
        assert not sqlite_pool.wal_checkpoint_due(path)
