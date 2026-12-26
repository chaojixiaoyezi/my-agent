"""旧会话很多时，发现一页只读一次调度库，未改变的事实不重写。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing, contextmanager
from types import SimpleNamespace

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context, _homes

KEPT_VIEW = False


# 函数用途: 已完成来源恢复的网关，过往到期行留在同一张索引里。
@contextmanager
def _gateway(root, count):
    context = _context(root)
    context.paths = SimpleNamespace(root=root / "gateway")
    hints = loops._OwnerWakeHints(context)
    try:
        homes = list(_homes(root, 16))
        owners = [("feishu", "user", home.name) for home in homes]
        scheduled = time.time() + 86400
        with closing(sqlite3.connect(hints.due_index.path)) as db, db:
            db.executemany(
                "INSERT INTO scheduler_due_owners(provider,owner_kind,owner_id,next_due_at,updated_at) VALUES(?,?,?,?,?)",
                (("feishu", "user", f"past-{i}", scheduled, scheduled) for i in range(count)),
            )
            db.execute("INSERT INTO scheduler_due_owners(provider,owner_kind,owner_id,next_due_at,updated_at) "
                       "VALUES(?,?,?,?,?)", (*owners[-1], scheduled, scheduled))
        hints.due_index.settle_source_owner({"provider": "local", "kind": "main", "id": "main"}, {"jobs": {}})
        hints.due_index.mark_source_discovery_complete()
        yield hints, owners, scheduled
    finally:
        hints.close()


# 函数用途: 只计调度索引的实际只读打开，核对生产查询没有逐行扫历史或另行排序。
def test_one_verified_source_snapshot_per_page(tmp_path, monkeypatch):
    results = []
    for count in (5_000, 50_000):
        with _gateway(tmp_path / str(count), count) as (hints, owners, scheduled), monkeypatch.context() as patch:
            queries, opened = [], []
            original = hints.due_index._read_connection

            # 函数用途: 在原只读租期内记录成功执行的 SELECT。
            @contextmanager
            def read(*, deadline=None):
                with original(deadline=deadline) as db:
                    opened.append(db)
                    db.set_trace_callback(queries.append)
                    try:
                        yield db
                    finally:
                        db.set_trace_callback(None)

            patch.setattr(hints.due_index, "_read_connection", read)
            patch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 60_000)
            page = hints.discovery.page(hints.home.owners_dir, limit=16, after_cursor=None)
            assert page.scanned == len(owners) and not hints.discovery._sweep_failed
            assert hints._armed[owners[-1], "scheduler_due"] == scheduled
            results.append(len(opened))
            with original() as db:
                plans = {row[3] for sql in queries if sql.startswith("SELECT") and "scheduler_due" in sql
                         for row in db.execute("EXPLAIN QUERY PLAN " + sql)}
            assert any("SEARCH scheduler_due_owners" in plan for plan in plans)
            assert all("SCAN scheduler_due_" not in plan and "TEMP B-TREE" not in plan for plan in plans)
    print("due-opens", results, sorted(plans))
    assert results == [1, 1]
