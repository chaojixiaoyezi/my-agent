"""日记维护、旧件接管、冻结会话和名单、唤醒快查的双渠道回归。"""
from __future__ import annotations

import json
import time
from collections import Counter

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.memory_store.daily import DailyMemoryEvent
from agent_py_agent.agent.memory_store.daily_index import DAILY_EVENT_SOURCE_TYPE, DailyEventIndex
from agent_py_agent.tests import test_hist_sweep as sweep
from agent_py_agent.tests.support.slice_clock import module_clock

KEPT_VIEW = False


# 函数用途: 按两种历史量打印同一步的原始计数，成功也保留结果。
def _show(capsys, name, owner, counts):
    with capsys.disabled():
        print(name, owner, counts, flush=True)


# 函数用途: 把无关的已结索引留在同一本地库，不给日记核对空库捷径。
def _local_history(home, count):
    store = LocalStore(home / "local_store/local.db")
    with store._connection() as conn:
        conn.execute("INSERT INTO records(id,source_type,source_id,title,content_path,content_hash,created_at,updated_at) "
                     "WITH RECURSIVE past(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM past WHERE i<?) "
                     "SELECT 'past-'||i,'other',i,'归档','','',1,1 FROM past", (count,))
        conn.commit()
    return store


# 函数用途: 临时坏日和持续坏日都不妨碍后一天，恢复原文不动目录，重建对象后按日补齐。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_deferred_days(tmp_path, monkeypatch, capsys, owner):
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    counts = []
    parse = DailyMemoryEvent.from_record
    for count in (5000, 50000):
        home = tmp_path / str(count) / "owners" / owner
        daily = home / "memory/daily"
        daily.mkdir(parents=True)
        store = _local_history(home, count)
        days = ("2026-12-05", "2026-12-06", "2026-12-07")
        for day in days:
            event = DailyMemoryEvent(event_type="todo", summary=day, actor="user", event_id=day,
                                     sequence=1, created_at=day + "T00:00:00+00:00")
            (daily / (day + ".jsonl")).write_text(json.dumps(event.to_record()) + "\n")
        blocked = set(days[:2])
        calls = Counter()

        # 函数用途: 只在原文校验时模拟读错，目录、投影和原件均不变。
        def read(payload):
            day = payload["event_id"]
            calls[day] += 1
            if day in blocked:
                raise OSError("临时不可读")
            return parse(payload)

        monkeypatch.setattr(DailyMemoryEvent, "from_record", staticmethod(read))
        first = DailyEventIndex(store, daily).maintain()
        assert first["backfilled"] == 1 and first["unreadable"] >= 2
        blocked.remove(days[0])
        second = DailyEventIndex(LocalStore(store.db_path), daily).maintain()
        calls.clear()
        with sweep._measure(monkeypatch, home) as (cost, _):
            idle = DailyEventIndex(store, daily).maintain()
        counts.append((cost["total"], second["backfilled"], dict(calls), idle["backfill_complete"]))
        blocked.clear()
        last = DailyEventIndex(store, daily).maintain()
        assert last["prune_complete"] and last["backfill_complete"]
        counts[-1] += (store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE), first["backfill_complete"],
                       second["backfill_complete"])
    _show(capsys, "未读日", owner, counts)
    assert all(row[1:] == (1, {days[1]: 1}, False, 3, False, False) for row in counts)
    assert counts[1][0] <= counts[0][0] + 4


# 函数用途: 已迁入库后重启，普通读取不能为缺失的空目录证明取写权，写事务下仍可留证。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_legacy_read_without_write(tmp_path, monkeypatch, capsys, owner):
    from unittest.mock import patch

    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.tests import test_hist_quiet as quiet

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in (5000, 50000):
        home = tmp_path / str(count) / "owners" / owner
        quiet._history(home, count)
        path = home / "memory_archive/runtime_facts/active/task.json"
        path.parent.mkdir(parents=True)
        try:
            kept_files.write(path, b'{"source": 1}')
            kept_files.close_connections(home)
            (path.parent / "retired.tmp").touch()
            with (patch.object(kept_files, "_begin_write", wraps=kept_files._begin_write) as begin,
                  patch.object(kept_files, "_legacy_names", wraps=kept_files._legacy_names) as listed):
                assert kept_files.read(path) == b'{"source": 1}'
                before = begin.call_count, listed.call_count
            kept_files.close_connections(home)
            with kept_files.transaction(home, scope="user") as conn:
                assert kept_files.read(path) == b'{"source": 1}'
                kept_files.write(path, b'{"source": 2}')
                assert conn.execute("SELECT 1 FROM kept_legacy_empty WHERE family=?",
                                    ("user_runtime_fact_task",)).fetchone()
            kept_files.close_connections(home)
            with (patch.object(kept_files, "_begin_write", wraps=kept_files._begin_write) as begin,
                  patch.object(kept_files, "_legacy_names", wraps=kept_files._legacy_names) as listed):
                assert kept_files.read(path) == b'{"source": 2}'
                costs.append((*before, begin.call_count, listed.call_count))
        finally:
            kept_files.close_connections(home)
    _show(capsys, "缺证及有证的写事务/叶目录枚举", owner, costs)
    assert costs == [(0, 1, 0, 0)] * 2


# 函数用途: 同一冻结身份留在当前、移入历史或遇到损坏的无关历史时，退出类别和占用条件不变。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_frozen_evidence(tmp_path, monkeypatch, capsys, owner):
    from types import SimpleNamespace
    from unittest.mock import patch

    from agent_py_agent.agent.subagents import cancellation
    from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService
    from agent_py_agent.tests import test_hist_quiet as quiet

    costs = []
    for count in (5000, 50000):
        home = tmp_path / str(count) / "owners" / owner
        quiet._history(home, count)
        run = "frozen"
        manager = SimpleNamespace(workspace=home / "workspace/subagents")
        locator = manager.workspace / run / "task.json"
        canonical = home / "runs/task/work/agents" / run / "canonical_state.json"
        locator.parent.mkdir(parents=True)
        canonical.parent.mkdir(parents=True)
        locator.write_text(json.dumps(dict(schema_version="subagent-state-locator.v1", run_id=run,
                                          task_workspace_dir=str(home / "runs/task"),
                                          agent_run_workspace_dir=str(canonical.parent))))
        observed = dict(schema_version="runner_session_pool.v1", run_id=run, attempt_id="attempt",
                        session_id="first", started_at=10, status="failed", ended_at=20,
                        exit_evidence="worker_identity_gone")
        other = dict(observed, session_id="other", status="completed", exit_evidence="")
        receipt = dict(schema="runner-stop.v1", run_id=run, attempt_id="attempt", runner_session_ids=["first", "other"])

        # 函数用途: 每次重新读真实定位文件和规范正文，避免沿用上一轮的进程缓存。
        def check(current, history, sid):
            attrs = dict(runner_session=current, runner_session_history=history, cancel_subagents={"stop_receipt": receipt})
            canonical.write_text(json.dumps(dict(id=run, goal="任务", thought="", plan=[], status="CANCELLED",
                                                 attributes=attrs)))
            manager.persistence = SubAgentPersistenceService(manager, read_only=True)
            return cancellation.checkpoint_stopped_runner(manager, run, "attempt", sid, now=30)

        with sweep._measure(monkeypatch, home) as (cost, _):
            proofs = (check(observed, [], "first"), check(other, [observed], "first"),
                      check(observed, "坏历史", "first"), check(other, "坏历史", "other"),
                      check(other, [observed], ""))
        costs.append((cost["total"], proofs))
        assert check(observed, [other], "other") == "original"
        assert check(observed, "坏历史", "") == "unknown"
        assert check(observed, [dict(other, status="running")], "") == "unknown"
        assert check(other, [dict(observed, attempt_id="wrong")], "first") == "unknown"
        with patch.object(cancellation, "runner_attempt_occupies_slot", return_value=True):
            assert check(other, [observed], "first") == "unknown"
    _show(capsys, "冻结取证", owner, costs)
    assert all(proofs == ("observed", "observed", "observed", "original", "observed") for _, proofs in costs)
    assert costs[1][0] <= costs[0][0] + 4


# 函数用途: 名单探针只看任务类自己的启用与计数，异类坏值不阻断，本类坏值必须报明。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_list_probe_one_family(tmp_path, monkeypatch, capsys, owner):
    import sqlite3
    import threading
    from contextlib import closing
    from unittest.mock import patch

    from agent_py_agent.agent.conversation import ConversationStore
    from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id, resolve_owner_home_location
    from agent_py_agent.agent.user_space.runtime_paths import runtime_paths_for_agent
    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests import test_hist_quiet as quiet

    results = []
    for count in (5000, 50000):
        root = tmp_path / str(count)
        identity = owner_identity_from_owner_id(owner)
        location = resolve_owner_home_location(root, identity)
        home = location.owner_home_dir
        path = quiet._history(home, count)
        context, _, _ = quiet.context_for(root)
        store = ConversationStore(runtime_paths_for_agent(None, home, location)["conversation_workspace"])
        context.agent.home_paths.owner_id = owner
        if owner == "local/main":
            context.agent.conversation_store = store
        store.session_tasks.create(SessionTaskDraft("source", "target", "first"))
        family = kept_files.resolve_kept_dir_ref(store.storage.session_tasks_dir).family.name
        paths = gateway_paths_from_root(root / "gateway")
        views = loops._GatewayViewMaintenance(context, paths)
        stop = threading.Event()
        try:
            assert any(views._visit(identity, stop) for _ in range(8))
            kept_files.close_connections(home)
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("INSERT INTO kept_families(family,enabled,changes) VALUES('other',1,'broken')")
                plan = list(conn.execute("EXPLAIN QUERY PLAN SELECT enabled,changes FROM kept_families WHERE family=?",
                                         (family,)))
                assert any("SEARCH kept_families" in row[3] for row in plan)
            restarted = loops._GatewayViewMaintenance(context, paths)
            with (patch.object(loops, "_print_gateway_loop_error") as errors,
                  sweep._measure(monkeypatch, home) as (cost, _)):
                settled = any(restarted._visit(identity, stop) for _ in range(3))
            results.append((cost["total"], settled, errors.call_count))
            with closing(sqlite3.connect(path)) as conn, conn:
                conn.execute("DELETE FROM kept_families WHERE family='other'")
                conn.execute("UPDATE kept_families SET changes='damaged' WHERE family=?", (family,))
            with pytest.raises(ValueError, match="damaged"):
                views._finished_view(store, home)
        finally:
            kept_files.close_connections(home)
    _show(capsys, "名单文件调用/完成/错误", owner, results)
    assert all(settled and not errors for _, settled, errors in results)
    assert results[1][0] <= results[0][0] + 4


# 函数用途: 模拟 Windows 写时间滞后，让另一进程写入更早的期限，原有布防必须提前。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_windows_earlier_due(tmp_path, monkeypatch, capsys, owner):
    import os
    import subprocess
    import sys
    from unittest.mock import patch

    from agent_py_agent.cli import gateway_loops as loops
    from agent_py_agent.tests import test_hist_quiet as quiet

    results = []
    for count in (5000, 50000):
        root = tmp_path / str(count)
        context, _, _ = quiet.context_for(root, owner_agent_pool_max_agents=1)
        home = root / "owners" / owner
        path = quiet._history(home, count)
        hints = loops._OwnerWakeHints(context)
        late = time.time() + 600
        earlier = late - 300

        # 函数用途: 从独立进程写入正式队列，不发送本进程通知。
        def publish(name, due):
            subprocess.run([sys.executable, "-I", "-c", """
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1])) as conn, conn:
    conn.execute("INSERT INTO wake_queue(wake_id,root_task_id,next_due_at,created_at,updated_at) VALUES(?,?,?,1,1)",
                 (sys.argv[2], sys.argv[2], float(sys.argv[3])))
""", str(path), name, str(due)], check=True)

        try:
            publish("late", late)
            version = hints._runtime_source_version(path)
            with (patch.object(loops, "os", wraps=os, name="windows") as platform,
                  patch.object(hints, "_runtime_source_version", return_value=version),
                  patch.object(loops, "_runtime_version_settled", return_value=True)):
                platform.name = "nt"
                key = quiet._look(hints, path)
                assert hints.index.row(key)["next_wake_at"] == late
                publish("early", earlier)
                with sweep._measure(monkeypatch, home) as (cost, _):
                    quiet._look(hints, path)
                results.append((cost["total"], cost["sqlite3.connect"], hints.index.row(key)["next_wake_at"] == earlier))
        finally:
            hints.close()
    _show(capsys, "Windows 文件调用/连接/提前", owner, results)
    assert all(early for _, _, early in results)
    assert results[1][0] <= results[0][0] + 4
