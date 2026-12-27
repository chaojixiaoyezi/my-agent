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
        conn.execute("INSERT INTO metadata(key,value) SELECT id,'finished' FROM records WHERE source_type='other'")
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
        for sql, parameters, index in (
            ("SELECT value FROM metadata WHERE key=?", ("daily_index_progress",), "sqlite_autoindex_metadata"),
            ("SELECT id,source_id,title,metadata_json,content_hash FROM records "
             "WHERE source_type=? AND source_id>? ORDER BY source_id LIMIT ?", (DAILY_EVENT_SOURCE_TYPE, "", 512),
             "idx_records_source "),
            ("SELECT id,source_id,title,metadata_json,content_hash FROM records "
             "WHERE source_type=? AND source_id IN (SELECT value FROM json_each(?)) LIMIT ?",
             (DAILY_EVENT_SOURCE_TYPE, '["source"]', 512), "idx_records_source "),
        ):
            plan = list(conn.execute("EXPLAIN QUERY PLAN " + sql, parameters))
            assert any("SEARCH" in row[3] and index in row[3] for row in plan)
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
        # 整天删除再原样放回，先前已核实的字节也不能证明投影还在。
        original = daily / (days[2] + ".jsonl")
        saved = original.rename(home / "saved")
        assert DailyEventIndex(store, daily).maintain()["deleted"] == 1
        saved.rename(original)
        assert DailyEventIndex(store, daily).maintain()["backfilled"] == 1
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


# LLM: 切换那一笔提交以后才收走原件，文件夹随之变样，当时存的证明马上过期；重启后第一个来的通常只是读，
#   以前证明就一直没处存，几万个别的文件留在旁边的文件夹每次重启都重列一遍（12-26 真实主账号每次 3.9 万项）。
# 函数用途: 重启后先只读、再由别的写入碰到同一个库：那一笔把证明带上，再重启就不用列了；没提交成的那一笔不算数。
def test_a_plain_look_leaves_its_proof_with_the_next_write(tmp_path, monkeypatch):
    from unittest.mock import patch

    from agent_py_agent.agent.user_space import kept_files

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    home = tmp_path / "owners" / sweep._OWNERS[1]
    path = home / "memory_archive/runtime_facts/active/task.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"source": 1}')
    for index in range(50):
        (path.parent / f"{index}.md").touch()

    # 函数用途: 换一个新进程来读：读到什么、列了几次那个文件夹、有没有为它抢写权。
    def read_after_a_restart():
        kept_files.close_connections(home)
        with (patch.object(kept_files, "_begin_write", wraps=kept_files._begin_write) as begin,
              patch.object(kept_files, "_legacy_names", wraps=kept_files._legacy_names) as listed):
            body = kept_files.read(path)
        return body, begin.call_count, sum(call.args[0] == path.parent for call in listed.call_args_list)

    with kept_files.writable_process_scope():
        try:
            assert kept_files.read(path) == b'{"source": 1}' and not path.exists()
            assert read_after_a_restart() == (b'{"source": 1}', 0, 1)
            with pytest.raises(RuntimeError, match="撤回"), kept_files.transaction(home, scope="user"):
                raise RuntimeError("撤回")
            assert read_after_a_restart() == (b'{"source": 1}', 0, 1)
            with kept_files.transaction(home, scope="user"):
                pass
            assert read_after_a_restart() == (b'{"source": 1}', 0, 0)
        finally:
            kept_files.close_connections(home)
    assert not kept_files._PROOFS_WAITING


# 函数用途: 同一冻结身份留在当前、移入历史或遇到损坏的无关历史时，退出类别和占用条件不变。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_frozen_evidence(tmp_path, monkeypatch, capsys, owner):
    from types import SimpleNamespace
    from unittest.mock import patch

    from agent_py_agent.agent.subagents import cancellation
    from agent_py_agent.agent.subagents.services.persistence.service import (
        SubAgentPersistenceService,
    )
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
    from agent_py_agent.agent.user_space.owner_resolver import (
        owner_identity_from_owner_id,
        resolve_owner_home_location,
    )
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
                conn.execute("INSERT INTO kept_families(family,enabled,changes) "
                             "SELECT task_run_id,0,1 FROM task_runs WHERE status='completed'")
                conn.execute("INSERT INTO kept_families(family,enabled,changes) VALUES('other',1,'broken')")
                assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()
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


# 函数用途: 在另一个进程用 1208 的正式追加入口原子替换整天，旧进程不更新投影或续点。
def _append_older(daily, day):
    from agent_py_agent.tests._old_release_trees import child, release_1208

    return child(release_1208(), """
from agent_py_agent.agent.memory_store.daily import DailyMemoryEvent, DailyMemoryStore
event = DailyMemoryStore(Path(sys.argv[1])).append(DailyMemoryEvent(
    event_type="todo", summary="新事项", request_id="external", actor="user", origin="user_explicit",
    created_at=sys.argv[2] + "T01:00:00+00:00"))
print(json.dumps(event.event_id))
""", daily, day)


# 函数用途: 每片换对象，统计整轮两条游标实际解析的行和单条变更的文件调用。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_day_and_next_event(tmp_path, monkeypatch, capsys, owner):
    import os
    from datetime import date

    from agent_py_agent.agent.memory_store.daily import DailyMemoryStore, merge_daily_events
    from agent_py_agent.agent.memory_store.daily_index import daily_event_record

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    day = date.today().isoformat()
    parse = DailyMemoryEvent.from_record
    original = os.read
    counts = []
    for count in (500, 5000):
        home = tmp_path / str(count) / "owners" / owner
        store = _local_history(home, 10 * count)
        daily = home / "memory/daily"
        daily.mkdir(parents=True)
        path = daily / (day + ".jsonl")
        events, _ = merge_daily_events([], [
            DailyMemoryEvent(event_type="todo", summary=f"历史 {i}", request_id=str(i), actor="user",
                             created_at=day + "T00:00:00+00:00") for i in range(count)])
        path.write_text("".join(json.dumps(event.to_record(), ensure_ascii=False, sort_keys=True) + "\n"
                                for event in events))
        store.upsert_records([daily_event_record(store, event) for event in events])
        reads = 0
        lengths = []

        # 函数用途: 只计日记本身的实际读取字节，库和目录的调用另由审计钩子计量。
        def read_bytes(fd, amount):
            data = original(fd, amount)
            if data and os.fstat(fd).st_ino == inode:
                lengths.append(len(data))
            return data

        # 函数用途: 数实际校验行数，避免只统计入口而漏掉清理或续页的重读。
        def read(payload):
            nonlocal reads
            reads += 1
            return parse(payload)

        # 函数用途: 两路各按生产页界推进，坏续点或不收尾都不能视为通过。
        def finish():
            nonlocal reads
            reads = 0
            lengths.clear()
            for _ in range(count // 64 + 25):
                report = DailyEventIndex(store, daily).maintain(max_rows=512)
                assert not report["unreadable"]
                if report["backfill_complete"] and report["prune_complete"]:
                    return reads
            pytest.fail("日记长页未结束")

        inode = path.stat().st_ino
        monkeypatch.setattr(os, "read", read_bytes)
        monkeypatch.setattr(DailyMemoryEvent, "from_record", staticmethod(read))
        full = finish()
        initial = sum(lengths), path.stat().st_size
        added = _append_older(daily, day)
        inode = path.stat().st_ino
        with sweep._measure(monkeypatch, home) as (cost, _):
            one = finish()
        assert store.record_page(DAILY_EVENT_SOURCE_TYPE, source_ids=[f"{day}:{added}"])
        counts.append((full, one, cost["total"]))
        external = sum(lengths)
        with sweep._measure(monkeypatch, home) as (idle, _):
            assert finish() == 0
        counts[-1] += (idle["total"],)
        # 正式写入器还会同步发布投影，不能让本地变更计数又触发一次全日解析。
        event = DailyMemoryStore(daily).append(DailyMemoryEvent(
            event_type="todo", summary="已发布", request_id="curator", actor="user",
            created_at=day + "T02:00:00+00:00"))
        assert DailyEventIndex(store, daily).index([event])["indexed"] == 1
        store = LocalStore(store.db_path)
        inode = path.stat().st_ino
        with sweep._measure(monkeypatch, home) as (published, _):
            direct = finish()
        counts[-1] += (direct, published["total"], initial, external, sum(lengths))
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == count + 2
    _show(capsys, "全日解析/新增解析/新增与空闲调用/已发布解析和调用/初读与大小/外部与发布字节", owner, counts)
    assert [row[0] for row in counts] == [500, 5000]
    assert all(1 <= row[1] <= 2 for row in counts)
    assert counts[1][2] <= counts[0][2] + 5 and counts[1][3] <= counts[0][3] + 4
    assert all(row[4] <= 2 for row in counts) and counts[1][5] <= counts[0][5] + 5
    assert all(row[6][0] == row[6][1] and row[8] > 0 for row in counts)
    assert counts[1][8] <= counts[0][8] + 16


# 函数用途: 投影提交后续点中断，重开后原文继续增长，旧页不能重做或吞掉追加。末行损坏不删投影。
@pytest.mark.parametrize("owner", sweep._OWNERS)
def test_interrupted_growing_day(tmp_path, monkeypatch, capsys, owner):
    from unittest.mock import patch

    from agent_py_agent.agent.memory_store.daily import DailyMemoryStore, merge_daily_events

    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + 10)
    costs = []
    for count in (5000, 50000):
        home = tmp_path / str(count) / "owners" / owner
        store = _local_history(home, count)
        daily = home / "memory/daily"
        daily.mkdir(parents=True)
        path = daily / "2026-12-08.jsonl"
        events, _ = merge_daily_events([], [
            DailyMemoryEvent(event_type="todo", actor="user", summary="待核对", request_id=str(i),
                             created_at="2026-12-08T00:00:00+00:00") for i in range(1025)])
        path.write_text("".join(json.dumps(event.to_record(), ensure_ascii=False, sort_keys=True) + "\n"
                                for event in events))
        with (patch.object(store, "save_daily_index_progress", side_effect=OSError("提交中断")),
              pytest.raises(OSError, match="提交中断")):
            DailyEventIndex(store, daily).maintain()
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == 512
        store = LocalStore(store.db_path)
        assert DailyEventIndex(store, daily).maintain()["backfilled"] == 0
        new = DailyMemoryStore(daily).append(DailyMemoryEvent(
            event_type="todo", actor="user", summary="续页中新增", request_id="next",
            created_at="2026-12-08T00:01:00+00:00"))
        with (patch.object(DailyMemoryEvent, "from_record", wraps=DailyMemoryEvent.from_record) as parsed,
              sweep._measure(monkeypatch, home) as (calls, _)):
            for _ in range(12):
                report = DailyEventIndex(store, daily).maintain(max_rows=512)
                if report["prune_complete"] and report["backfill_complete"] and not report["backfilled"]:
                    break
            else:
                pytest.fail("重启后的长日没有核对到末页")
        costs.append((calls["total"], parsed.call_count))
        assert store.count_records(source_type=DAILY_EVENT_SOURCE_TYPE) == 1026
        assert store.stats()["event_count"] == 1026
        assert store.record_page(DAILY_EVENT_SOURCE_TYPE, source_ids=["2026-12-08:" + new.event_id])
        staged = home / "staged"
        staged.write_bytes(path.read_bytes() + b"{\n")
        staged.replace(path)
        damaged = DailyEventIndex(store, daily).maintain()
        assert damaged["unreadable"] and not damaged["deleted"] and not damaged["backfill_complete"]
        with store._connection() as conn:
            assert not conn.execute("SELECT 1 FROM metadata WHERE key>='daily_index_page:' "
                                    "AND key<'daily_index_page;' LIMIT 1").fetchone()
    _show(capsys, "中断恢复后续页文件调用/原文解析", owner, costs)
    assert all(calls > 0 and rows == 1 for calls, rows in costs)
    assert costs[1][0] <= costs[0][0] + 4
