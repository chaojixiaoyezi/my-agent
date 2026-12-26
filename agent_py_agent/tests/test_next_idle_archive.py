"""运行库待补归档按既有页限查询，保留未结算行和半途让步后的尾部。"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.io.sqlite_connection import TrackedSQLiteConnection
from agent_py_agent.agent.runtime_db import runtime_archive as archive
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

KEPT_VIEW = False


@pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/idle"))
@pytest.mark.parametrize("count", (45_000, 450_000))
def test_pending_archive_read_page(tmp_path, relative, count, monkeypatch, capsys):
    home = tmp_path / "owners" / relative
    home.mkdir(parents=True)
    database = home / "runtime.db"
    RuntimeRepository(database)
    entries = archive.default_config_int("retention_scan_slice_entries")
    pending = list(range(count - entries + 1, count + 1))
    unresolved = json.dumps({"result": {"effect_outcome": "unknown"}})
    with closing(sqlite3.connect(database)) as db:
        for offset in range(0, count, 5000):
            db.execute("""WITH RECURSIVE old(n) AS (VALUES(?) UNION ALL SELECT n+1 FROM old WHERE n<?)
                INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,
                    tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,updated_at)
                SELECT 'op-'||n,'run-'||n,'try-'||n,1,1,'shell',
                    CASE WHEN n<? THEN 'SUCCEEDED' WHEN n%2 THEN 'EXECUTING' ELSE 'FAILED' END,
                    CASE WHEN n>=? AND n%2 THEN 0 ELSE 2 END,CASE WHEN n>=? THEN ? ELSE '{}' END,1,2
                FROM old""", (offset + 1, min(count, offset + 5000), pending[0], pending[0], pending[0], unresolved))
            db.commit()
    state = dict(source_generation=archive.runtime_archive_generation(home), source_highwater=count,
                 snapshot_end=count, domain_state={"pending_rowids": pending})

    def step(limit=entries, give_way=lambda: False):
        return archive.prepare_runtime_archive_slice(home, state=state, max_rows=limit, max_bytes=10 << 20,
                                                     deadline=time.monotonic() + 60, should_yield=give_way)

    queries, real = [], TrackedSQLiteConnection.execute

    def observe(conn, sql, parameters=()):
        if "FROM tool_operations t " in sql:
            queries.append((sql, parameters))
        return real(conn, sql, parameters)

    with monkeypatch.context() as patch:
        patch.setattr(TrackedSQLiteConnection, "execute", observe)
        waiting = step()
    with capsys.disabled():
        print("archive", relative, count, "pending", entries, "queries", len(queries), flush=True)
    assert not waiting["complete"] and waiting["rows"] == 0 and waiting["domain_state"] == state["domain_state"]
    with closing(sqlite3.connect(database)) as db, db:
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + queries[0][0], queries[0][1])]
        assert any("SEARCH t USING INTEGER PRIMARY KEY" in text for text in plan), plan
        assert not any("USE TEMP B-TREE FOR ORDER BY" in text for text in plan), plan
        db.execute("DELETE FROM tool_operations WHERE rowid=?", (pending[0],))
        db.execute("UPDATE tool_operations SET status='SUCCEEDED',settled_at=4,outcome_json='{}' WHERE rowid=?",
                   (pending[1],))
        db.execute("UPDATE tool_operations SET outcome_json='{}' WHERE rowid=?", (pending[-1],))
    checks = iter(range(entries))
    interrupted = step(give_way=lambda: next(checks) >= entries // 2)
    assert interrupted["yielded"] and interrupted["rows"] == 1
    assert interrupted["domain_state"]["pending_rowids"] == pending[2:]
    first = step(limit=1)
    assert first["rows"] == 1 and first["domain_state"]["pending_rowids"] == pending[2:]
    assert first["copy_start"]["domain_state"]["pending_rowids"] == pending
    state["domain_state"] = first["domain_state"]
    last = step()
    assert last["rows"] == 1 and last["domain_state"]["pending_rowids"] == pending[2:-1]
    assert last["source_highwater"] == count and not last["complete"]
    assert len(queries) == 1
