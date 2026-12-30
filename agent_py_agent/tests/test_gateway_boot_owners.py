"""接管时允许跨用户并行，同一用户的后半轮不能在前半轮的只读快照上回填 WAL。"""
from __future__ import annotations

import os
import sqlite3
import threading
from collections import Counter, deque
from concurrent.futures import wait
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import older_data_pass as migration
from agent_py_agent.agent.io.readonly_sqlite import readonly_sqlite_connection
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files


@pytest.mark.parametrize("first,n", [("local", 45000), ("feishu", 450000)])
def test_later_work_cannot_invalidate_the_same_owners_cold_read(tmp_path, monkeypatch, first, n):
    owners = tmp_path / "owners"
    main, scoped = owners / "local/main", owners / "providers/feishu/users/ou_test"
    gateway = tmp_path / "gateway"
    for home in (main, scoped, gateway):
        home.mkdir(mode=0o700, parents=True)
    reader, neighbor = (main, scoped) if first == "local" else (scoped, main)
    database = reader / "runtime.db"
    RuntimeRepository(database)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("""WITH RECURSIVE t(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM t WHERE i<?)
            INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
            SELECT printf('e%d',i),'agent_run.completed',printf('a%d',i),printf('r%d',i),i FROM t""", (n,))
    assert not database.with_suffix(".db-wal").exists()
    opened, other_done = threading.Event(), threading.Event()
    completed, reports = [], []

    def first_part(home):
        if home == reader:
            with readonly_sqlite_connection(database, stable_wal_snapshot=True) as db:
                assert db.execute("SELECT max(seq) FROM runtime_events").fetchone()[0] == n
                opened.set()
                assert other_done.wait(5)
            completed.append("read")
        else:
            assert opened.wait(5)
        return iter(())

    def second_part(home):
        if home == reader:
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE runtime_events SET created_at=? WHERE seq=1", (n,))
            completed.append("write")
        else:
            other_done.set()
        return iter(())

    kept_files.declare_writable_process()
    older = migration.OlderDataPass(gateway, owners, main, reports.append)
    monkeypatch.setattr(os, "process_cpu_count", lambda: 8)
    monkeypatch.setattr(older, "_people", lambda stop: [reader, neighbor])
    monkeypatch.setattr(migration, "_needed_to_answer", first_part)
    monkeypatch.setattr(migration, "_the_rest", second_part)
    try:
        older.before_opening(lambda note: None)
        print(first, n, completed, reports[-1])
        assert reports[-1].endswith("left_for_later=0")
        assert completed == ["read", "write"]
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT created_at FROM runtime_events WHERE seq=1").fetchone()[0] == n
    finally:
        kept_files.close_connections(gateway)


@pytest.mark.parametrize("first,n", [("local", 1000), ("feishu", 10000)])
def test_stuck_worker_finishes_at_handover_without_losing_any_stage(tmp_path, monkeypatch, first, n):
    owners, gateway = tmp_path / "owners", tmp_path / "gateway"
    gateway.mkdir()
    main = owners / "local/main"
    people = [owners / f"providers/feishu/users/ou_{i}" for i in range(n - 1)]
    people.insert(0 if first == "local" else 1, main)
    blocked, release = threading.Event(), threading.Event()
    counts, copied, progress = Counter(), [], []
    clock = SimpleNamespace(now=0., workers=[])
    clock.monotonic = lambda: clock.now

    def stage(name):
        def work(home):
            counts[home, name] += 1
            yield
            if home == people[0] and name == "first":
                blocked.set()
                assert release.wait(20)
        return work

    def advance(futures, timeout):
        assert blocked.wait(5)
        if timeout == migration._LAST_PIECE_SECONDS:
            clock.workers = futures
            clock.now += timeout
        elif clock.now < 130:
            clock.now += timeout
        else:
            clock.now = migration._BEFORE_OPENING_SECONDS
        return wait(futures, timeout=0)

    class Queue(deque):
        def copy(self):
            if not clock.workers:
                copied.append(len(self))
            return super().copy()

    class Snapshot(set):
        def copy(self):
            # 最后一份集合快照恰好在首人交回前半轮之后，旧实现已复制完两条排队队列。
            if clock.workers:
                release.set()
                assert not wait(clock.workers, timeout=5).not_done
            return super().copy()

    monkeypatch.setattr(migration, "deque", Queue)
    monkeypatch.setattr(migration, "set", Snapshot, raising=False)
    monkeypatch.setattr(migration, "time", clock)
    monkeypatch.setattr(migration, "wait", advance)
    monkeypatch.setattr(migration, "_PEOPLE_AT_ONCE_COUNT", 1)
    monkeypatch.setattr(migration, "_needed_to_answer", stage("first"))
    monkeypatch.setattr(migration, "_the_rest", stage("rest"))
    monkeypatch.setattr(migration.OlderDataPass, "_people", lambda self, stop: people)
    monkeypatch.setattr(migration.OlderDataPass, "_old_locks", staticmethod(stage("locks")))
    kept_files.declare_writable_process()
    try:
        transfer = migration.OlderDataPass(gateway, owners, main, print)
        transfer.before_opening(progress.append)
        remaining = len(transfer._left)
        transfer.run(threading.Event())
        kept_files.close_connections(gateway)
        again = migration.OlderDataPass(gateway, owners, main, print)
        assert again._is_done(migration._EVERYBODY_DONE) and again._is_done(migration._LOCKS_DONE)
        again.before_opening(progress.append)
        again.run(threading.Event())
        print("用户", n, "轮次", len(progress), "进度复制条数", sum(copied), "交接", remaining, "总执行", counts.total())
        assert (counts[people[0], "rest"], remaining, counts.total()) == (1, 2 * n - 1, 3 * n)
        assert all(counts[p, name] == 1 for p in people for name in ("first", "rest", "locks"))
        assert len(progress) == 260 and sum(copied) == 0
    finally:
        release.set()
        kept_files.close_connections(gateway)
