"""退回旧版后重建待办，长历史只在首次接管时核对。"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _pending_foreground_recovery_attempts
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback
from agent_py_agent.cli.kept_export import count_person
from agent_py_agent.tests.test_hist_question import _runtime_db, _sql_work


# 函数用途: 旧写者只认识事件表。已送达的不再提示，原来未送达的和旧版新写的都必须保留。
@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/alice"])
def test_pending_rebuilt_after_legacy_writer(tmp_path, owner):
    costs, registered, leftovers = [], [], []
    for count in (5_000, 50_000):
        home = tmp_path / str(count) / "owners" / owner
        path = home / "runtime.db"
        with _runtime_db(path) as (_, conn):
            conn.execute("""
                WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?)
                INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at)
                SELECT 'end-'||i,'agent_run.completed','a-'||i,'run-'||i,i FROM ids
            """, (count,))
            conn.executemany("""
                INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at)
                VALUES(?,'attempt_recovered',?,'active',?,1)
            """, [(key, key, '{"operator":"foreground-user-turn"}') for key in ("already", "keep")]
                 + [("broken", "broken", "{")])
        registered.append(any(count_person(home)))
        gateway = tmp_path / str(count) / "gateway"
        gateway.mkdir(mode=0o700)
        args = rollback.build_parser().parse_args(["--owner-home", str(home), "--gateway-root", str(gateway), "--apply"])
        with kept_files.writable_process_scope(True):
            for _ in range(2):
                assert rollback._prepare_rollback(args, None)["state"] == "ready"
                assert count_person(home) == (0, 0)
        with closing(sqlite3.connect(path)) as db:
            leftovers.append(db.execute("""
                SELECT name FROM sqlite_schema WHERE name='pending_foreground_recoveries'
                OR name GLOB 'sync_foreground_recovery_*' ORDER BY name
            """).fetchall())
        subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as db, db:
    db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,created_at) "
               "VALUES('delivered','foreground_recovery_notice_delivered','already','active',2)")
    db.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,payload_json,created_at) "
               "VALUES('new','attempt_recovered','new','active',json_object('operator','foreground-user-turn'),3)")
""", str(path)], check=True)

        repo = RuntimeRepository(path)
        with repo._runtime_connection() as conn:
            view = SimpleNamespace(_runtime_connection=lambda: nullcontext(conn))
            with _sql_work(conn) as work:
                pending = _pending_foreground_recovery_attempts(
                    view, {"agent_run_id": "active"}, SimpleNamespace(task_attributes={}),
                )
            assert pending == ("keep", "new")
            costs.append(work[0])
    print("pending after rollback", owner, costs, registered, leftovers)
    assert costs[1] <= costs[0]
    assert registered == [True, True]
    assert leftovers == [[], []]


# 函数用途: 旧页只剩八户时目录刚过可信窗口。新一轮枚举必须分片走完，不能提前签收或误报读错。
def test_refresh_at_last_owner_page(tmp_path, monkeypatch):
    import time

    from agent_py_agent.agent import owner_wake_discovery as discovery
    from agent_py_agent.agent.common import cache_freshness
    from agent_py_agent.agent.user_space import owner_directory_index
    from agent_py_agent.tests.support.slice_clock import module_clock
    from agent_py_agent.tests.test_idle_discovery_revisions import _fixture
    from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

    costs, coverage, published = [], [], []
    for count in (200, 2_000):
        with _fixture(tmp_path / str(count), count) as (homes, hints, _), monkeypatch.context() as patch:
            owners = hints.home.owners_dir
            history = "".join('{"run_id":"past-%d","job_id":"closed","status":"succeeded","finished_at":2}\n'
                              % i for i in range(count))
            for home in (homes[0], homes[-1]):
                (home / "data/scheduler/history.jsonl").write_text(history)
            now = homes[-1].parent.stat().st_mtime
            module_clock(patch, cache_freshness, owner_directory_index, time=lambda: now, monotonic=lambda: now)

            # 函数用途: 沿用调用者持有的身份游标，计入旧排序页耗尽后的空续页。
            def page():
                return discovery.discover_owner_home_page(owners, limit=8, after_cursor=cursor)

            cursor, seen = None, []
            for _ in range(count):
                if len(seen) == count - 8:
                    now = time.time() + 2 * cache_freshness.CACHE_TRUST_AGE_SECONDS
                    result, calls = _file_operations(patch, page)
                    costs.append(sum(calls.values()))
                    coverage.append((result.next_cursor is not None, result.incomplete))
                else:
                    result = page()
                seen.extend(row.home_dir for row in result.targets)
                cursor = result.next_cursor
                if cursor is None:
                    break
            assert cursor is None and seen == homes[1:]
            # 新进程加在末尾的身份即便没入旧排序页，也必须在此次换代中找到。
            added = homes[-1].parent / "z-new"
            subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.mkdir(sys.argv[1])", str(added)], check=True)
            cursor = ("feishu", "user", homes[-1].name)
            changed = []
            for _ in range(count):
                result = page()
                changed.extend(row.home_dir for row in result.targets)
                cursor = result.next_cursor
                if cursor is None:
                    break
            published.append((cursor is None, changed == [added]))
    print("owner refresh", costs, coverage, published)
    assert costs[1] <= costs[0] + 4
    assert coverage == [(True, False), (True, False)]
    assert published == [(True, True), (True, True)]
