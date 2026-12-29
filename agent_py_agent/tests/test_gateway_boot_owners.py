"""接管时允许跨用户并行，同一用户的后半轮不能在前半轮的只读快照上回填 WAL。"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import closing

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
