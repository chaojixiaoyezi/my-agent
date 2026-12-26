"""同一条后台命令混在一倍、十倍已结束记录里，各入口只为候选付出文件调用。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.tool_loop import completion
from agent_py_agent.agent.conversation import background_process_view as view
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.agent.gateway_parts.control_service import _session_background_roots
from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_registry import (
    ProcessRegistry,
    capture_process_birth_token,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_threading import _refresh_background_watch
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_background_tick_cheap_checks import _age_path, _running
from agent_py_agent.tests.test_hist_commands import _publish, _scheduler, _sweep


# 函数用途: 分别数原记录的属性核验和正文读取，含只读视图与后台单条读口。
@contextmanager
def _measure(cost, place):
    with ExitStack() as stack:
        probes = [
            stack.enter_context(patch.object(module, name, wraps=getattr(module, name)))
            for module, name in (
                (sessions, "_listed_metadata"), (sessions, "read_process_record"),
                (sessions, "read_bytes_beneath"), (view, "_file_stat_key"), (view, "_read_session_payload"),
            )
        ]
        yield
        cost[place].append(sum(probe.call_count for probe in probes))


# 函数用途: 输出两组实测值，任何入口随终态件数增长都单列出来。
def _bounded(cost):
    for place, counts in cost.items():
        print(place, counts)
    assert not {place: counts for place, counts in cost.items() if counts[1] > counts[0] + 2}


# 函数用途: 用现有的后台维护入口完成首次投影接管，避免把一次性建设计入稳态。
def _project(store):
    for _ in range(64):
        state, _, _ = store.maintain_list_projection(max_entries=128, deadline=float("inf"))
        if state == "complete":
            return
        assert state == "pending"
    pytest.fail("后台进程列表投影没有收敛")


# 函数用途: 真实 owner、会话、任务和本机进程，旧件仍在根内且明确禁止淘汰。
def _fixture(tmp_path, kind, count):
    identity = (OwnerIdentity.local_main() if kind == "local"
                else OwnerIdentity.provider_user("feishu", "ou_commands"))
    owner = resolve_owner_home(tmp_path / str(count), identity)
    home = owner.home_dir
    home.mkdir(parents=True)
    scheduler = _scheduler(SimpleNamespace(owner_id=owner.owner_id, owner_home_dir=home))
    store = scheduler.store
    assert process_events._completion_prune_due(store)
    thread = store.threads.get_or_create({
        "channel": "tui" if kind == "local" else "feishu", "channel_conversation_id": "chat",
        "channel_user_id": "person", "canonical_user_id": "person", "owner_id": owner.owner_id,
        "owner_home": str(home),
    }).thread_id
    authority = sessions.ProcessSessionStore(sessions.process_session_store_root(home, home))
    live = authority.write(_running(
        "bg-live", pid=os.getpid(), pid_birth_token=capture_process_birth_token(os.getpid()),
        access_scope={"owner_home": str(home), "owner_id": owner.owner_id, "conversation_id": thread},
        execution_scope={"owner_home": str(home), "thread_id": thread, "root_task_id": "task",
                         "run_id": "run", "attempt_id": "attempt"},
        completion_target={"store_root": str(store.storage.root), "thread_id": thread,
                           "task_id": "task", "run_id": "run"}, output_file=str(authority.root / "bg-live.log"),
    ))
    finished = dict(live, status="exited", finished_at=time.time(), exit_code=0,
                    completion_notice_id="explicit_stop", stop_requested=True, retain_until_consumed=True)
    for index in range(count):
        record = dict(finished, session_id=f"bg-old-{index}")
        path = authority.record_path(record["session_id"])
        path.write_text(json.dumps(record), encoding="utf-8")
        _age_path(path)
    _age_path(authority.root)
    agent = scheduler.runtime.agent
    agent.process_registry = ProcessRegistry()
    params = SimpleNamespace(context_scope="conversation", task_id="task", run_id="later",
                             root_user_prompt="查看进展", user_prompt="", executed_tools=[], active_turn_user_inputs=[],
                             task_attributes={"conversation_thread_id": thread, "conversation_task_id": "task"})
    _project(authority)
    return scheduler, authority, live, agent, params, thread


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 先发表不含终态正文的投影，检查阶段答复不会为计数重读整个列表。
def test_active_task(tmp_path, kind):
    cost = defaultdict(list)
    for count in (200, 2000):
        _, authority, live, agent, params, thread = _fixture(tmp_path, kind, count)
        with _measure(cost, "218.8 cold"):
            assert completion._active_wake_backed_process_count(agent, params) == 1
        assert authority.list_records(active_only=True) == ([live], [])
        with _measure(cost, "213.6 warm"):
            assert completion._active_wake_backed_process_count(agent, params) == 1
        summaries, errors = agent.process_registry.list_report(store_root=authority.root)
        assert len(summaries) == count + 1 and not errors
        authority.record_path("bg-live").write_text("{", encoding="utf-8")
        sessions._PROCESS_RECORDS_PROJECTION_CACHE.pop(str(authority.root), None)
        with _measure(cost, "213.6 incomplete"):
            facts = completion._interim_reply_facts(agent, params, tool_rounds=1)
        assert facts["active_background_process_count_is_minimum"] is True
        assert facts["active_background_process_count"] == 0 and "completion_wake" not in facts
        with _measure(cost, "214.9 incomplete"):
            partial = view.list_background_processes(agent.home_paths.owner_home_dir, thread_id=thread, active_only=True)
        assert not partial["projection_ok"] and partial["active_count_is_minimum"] and partial["active_count"] == 0
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 安全点、真实附接与周期清理都不应为未到期的终态开文件。
def test_due_selection(tmp_path, monkeypatch, kind):
    clock = slice_clock(monkeypatch, process_events)
    cost = defaultdict(list)
    for count in (200, 2000):
        scheduler, authority, live, agent, _, _ = _fixture(tmp_path, kind, count)
        _sweep(scheduler, count)
        assert authority.list_pending_completion_records_report().records == [live]
        clock.now += 300
        with _measure(cost, "213.2 question"):
            assert process_events.reconcile_process_completions(agent) == 0
        clock.now += 300
        with _measure(cost, "214.5 foreground"):
            process_events._prune_consumed_process_records(scheduler.store, authority)
        clock.now += 300
        with _measure(cost, "214.5 sweep"):
            _sweep(scheduler, count)
        with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                              stdin=subprocess.PIPE) as child:
            saved = authority.write(dict(live, session_id="bg-attached", revision=0, pid=child.pid,
                                         pid_birth_token=capture_process_birth_token(child.pid)))
            with _measure(cost, "218.9 attach"):
                attached = agent.process_registry.attach(saved, child, authority.root)
            assert attached.pid == child.pid
        agent.process_registry.clear()
        assert authority.record_path("bg-old-0").exists() and not scheduler.store.wakes.pending()
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 观察页开关都走真实导航。两处目录分别含同等历史，未改动时只复核活动和选中项。
def test_scoped_observers(tmp_path, kind):
    cost = defaultdict(list)
    for count in (200, 2000):
        _, authority, live, agent, _, thread = _fixture(tmp_path, kind, count)
        home = agent.home_paths.owner_home_dir
        archive = authority.root / "finished"
        other = "other-thread"
        for index in range(count):
            record = dict(live, session_id=f"bg-archived-{index}", status="exited", completion_target={},
                          access_scope=dict(live["access_scope"], conversation_id=other),
                          execution_scope=dict(live["execution_scope"], thread_id=other),
                          finished_at=time.time(), exit_code=0)
            path = archive / (record["session_id"] + ".json")
            path.write_text(json.dumps(record), encoding="utf-8")
            _age_path(path)
        _age_path(archive)
        view._clear_background_process_view_cache()
        scope = SimpleNamespace(channel="tui" if kind == "local" else "feishu", user_id="person", conversation_id="chat")
        with _measure(cost, "214.9 compact"):
            report = view.list_background_processes(home, thread_id=thread, active_only=True)
        assert report["projection_ok"] and [row["session_id"] for row in report["items"]] == ["bg-live"]
        with _measure(cost, "214.9 control"):
            roots = _session_background_roots(agent, scope, include_current=True)
        assert [row["thread_id"] for row in roots if row["kind"] == "process"] == [thread]
        nav = TuiAgentNavigationState(TuiRuntime("commands"))
        with _measure(cost, "221.1 closed"):
            _refresh_background_watch(agent, nav, thread_id=thread)
        assert nav.snapshot().background_process_count == 1
        assert nav.move_selection(1) and nav.enter_selected()
        with _measure(cost, "221.1 page"):
            _refresh_background_watch(agent, nav, thread_id=thread)
        assert len(nav._background_rows) == 128 and nav._background_rows[0]["session_id"] == "bg-live"
        with _measure(cost, "221.1 unchanged"):
            _refresh_background_watch(agent, nav, thread_id=thread)
        assert len(nav._background_rows) == 128
        with _measure(cost, "221.1 archive"):
            first = view.list_background_processes(home, thread_id=other, watch_limit=128)
        assert first["active_count"] == 0 and len(first["items"]) == 128
        with _measure(cost, "221.1 archive unchanged"):
            assert view.list_background_processes(home, thread_id=other, watch_limit=128) == first
        with _measure(cost, "221.1 archive unrelated"):
            no_matches = view.list_background_processes(home, thread_id="unrelated", watch_limit=128)
        assert no_matches["projection_ok"] and no_matches["items"] == []
        assert cost["221.1 archive unrelated"][-1] <= 128 * 3
        incoming = archive / "bg-zzz-arrived.json"
        incoming.write_text(json.dumps(dict(record, session_id=incoming.stem)), encoding="utf-8")
        _age_path(incoming)
        _age_path(archive)
        with _measure(cost, "221.1 archive changed"):
            changed = view.list_background_processes(home, thread_id=other, watch_limit=128)
        assert len(changed["items"]) == 128 and changed["items"][0]["session_id"] == incoming.stem
        old = dict(live, session_id="bg-old-owner-fields", revision=0,
                   access_scope=dict(live["access_scope"], owner_id=""))
        authority.write(old)
        with _measure(cost, "214.9 old fields"):
            active = view.list_background_processes(home, thread_id=thread, active_only=True)
        assert active["projection_ok"] and {r["session_id"] for r in active["items"]} == {"bg-live", old["session_id"]}
        authority.write(dict(old, session_id="bg-empty-home", access_scope=dict(old["access_scope"], owner_home=""),
                             execution_scope=dict(old["execution_scope"], owner_home="")))
        with _measure(cost, "214.9 refused home"):
            refused = view.list_background_processes(home, thread_id=thread, active_only=True)
        assert not refused["projection_ok"] and refused["errors"][0]["error_code"] == "OWNER_MISMATCH"
        assert refused["active_count"] == 2 and refused["active_count_is_minimum"]
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 另一个写者发布自然退出，重启后回执不重复，原地增长的日志在搬家前后都能读到。
def test_external_exit_and_handled_notice(tmp_path, monkeypatch, kind):
    clock = slice_clock(monkeypatch, process_events)
    cost = defaultdict(list)
    for count in (200, 2000):
        scheduler, authority, live, agent, params, thread = _fixture(tmp_path, kind, count)
        home = agent.home_paths.owner_home_dir
        log = Path(live["output_file"])
        log.write_text("第一行\n", encoding="utf-8")
        _project(authority)
        assert view.list_background_processes(home, thread_id=thread, active_only=True)["active_count"] == 1
        _publish(authority.root, dict(live, status="exited", exit_code=0, finished_at=time.time()))
        with _measure(cost, "external exit"):
            report = view.list_background_processes(home, thread_id=thread, active_only=True)
            assert report["items"][0]["wake_pending"] and not report["items"][0]["alive"]
            assert completion._active_wake_backed_process_count(agent, params) == 0
        assert process_events.reconcile_process_completions(agent) == 1
        assert process_events.reconcile_process_completions(agent) == 0
        restart = _scheduler(agent.home_paths)
        _sweep(restart, count)
        signal, = restart.store.wakes.pending(limit=0)
        assert signal.metadata["process_completion"]["session_id"] == "bg-live"
        assert authority.load("bg-live").record["completion_notice_id"] == signal.wake_signal_id
        clock.now += 300
        with _measure(cost, "pending notice"):
            process_events._prune_consumed_process_records(restart.store, authority)
        assert authority.record_path("bg-live").is_file()
        assert view.inspect_background_process(home, "bg-live", thread_id=thread)["log_tail"] == ["第一行"]
        with log.open("a", encoding="utf-8") as stream:
            stream.write("最后一行\n")
        scheduler.store.wakes.mark_handled(signal.wake_signal_id)
        clock.now += 300
        with _measure(cost, "handled notice"):
            process_events._prune_consumed_process_records(restart.store, authority)
        assert not authority.record_path("bg-live").exists()
        assert (authority.root / "finished" / "bg-live.json").exists()
        assert view.inspect_background_process(home, "bg-live", thread_id=thread)["log_tail"] == ["第一行", "最后一行"]
        assert not restart.store.wakes.pending(limit=0)
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 接管期间发生目录外写与重启，坏件之后的过期项仍能删除，已核实的健康件不重新开文件。
def test_resume_changed_directory(tmp_path, kind):
    cost = defaultdict(list)
    for count in (200, 2000):
        _, authority, live, _, _, _ = _fixture(tmp_path, kind, count)
        broken = authority.record_path("bg-000-broken")
        broken.write_text("{", encoding="utf-8")
        expired = authority.record_path("bg-zz-expired")
        record = dict(live, session_id=expired.stem, status="exited", exit_code=0,
                      finished_at=time.time() - 90000, completion_target={}, output_file="")
        expired.write_text(json.dumps(record), encoding="utf-8")
        _age_path(authority.root)
        with _measure(cost, "changed foreground"):
            assert not authority.prune_finished(due=sessions.ProcessPruneSweep())
        assert cost["changed foreground"][-1] == 0
        reads, removed = [], []
        for step in range(64):
            store = sessions.ProcessSessionStore(authority.root)
            due = sessions.ProcessPruneSweep()
            with sessions.process_completion_deadline(float("inf")), patch.object(
                sessions, "read_bytes_beneath", wraps=sessions.read_bytes_beneath,
            ) as probe:
                removed.extend(store.prune_finished(due=due))
                reads.append(probe.call_count)
            if step == 0:
                late = dict(record, session_id="bg-000-added")
                authority.record_path(late["session_id"]).write_text(json.dumps(late), encoding="utf-8")
                _age_path(authority.root)
            if due.complete:
                break
        assert due.complete and sorted(removed) == ["bg-000-added", "bg-zz-expired"]
        assert broken.read_text() == "{" and authority.record_path("bg-live").is_file()
        cost["largest takeover slice"].append(max(reads))
        assert sum(reads) <= count + 20, reads
        with _measure(cost, "restart after takeover"):
            assert not sessions.ProcessSessionStore(authority.root).prune_finished(due=sessions.ProcessPruneSweep())
        assert cost["restart after takeover"][-1] == 0
    _bounded(cost)


@pytest.mark.skipif(os.name != "posix", reason="用 SIGKILL 中断本测试启动的写者")
@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 写者在两次索引提交之间退出，前台将失配代次交给另一个会话库对象在后台接续。
def test_killed_writer_hands_off_to_background(tmp_path, monkeypatch, kind):
    clock = slice_clock(monkeypatch, process_events)
    cost = defaultdict(list)
    code = """
import json, os, signal, sys
from agent_py_agent.agent.tooling import process_session_store as sessions

# 函数用途: 第一笔索引已经换代，第二笔尚未写入，只有本测试的子进程自行退出。
def interrupted(root, prior, changes):
    os.kill(os.getpid(), signal.SIGKILL)

sessions._publish_prune_changes = interrupted
sessions.ProcessSessionStore(sys.argv[1]).write(json.load(sys.stdin))
"""
    for count in (200, 2000):
        _, authority, live, agent, _, _ = _fixture(tmp_path, kind, count)
        expired = dict(live, session_id="bg-expired", revision=0, status="exited", finished_at=time.time() - 90000,
                       exit_code=0, completion_target={}, output_file="")
        child = subprocess.run([sys.executable, "-B", "-c", code, str(authority.root)],
                               input=json.dumps(expired), text=True, check=False)
        assert child.returncode == -signal.SIGKILL
        assert authority.list_projection_current() and not authority._prune_published()
        assert authority.record_path("bg-expired").is_file()
        clock.now += 300
        agent.config = SimpleNamespace(background_process_notifications=False)
        with _measure(cost, "killed foreground"):
            assert process_events.reconcile_process_completions(agent) == 0
        assert cost["killed foreground"][-1] == 0
        restart = _scheduler(agent.home_paths).runtime.agent
        restart.config = agent.config
        calls = defaultdict(list)
        for _ in range(64):
            with _measure(calls, "slice"):
                assert process_events.reconcile_process_completions(restart, deadline=float("inf")) == 0
            if restart._process_completion_sweep is None:
                break
        assert restart._process_completion_sweep is None
        cost["killed largest slice"].append(max(calls["slice"]))
        assert not authority.record_path("bg-expired").exists()
        assert authority._prune_published() and authority.load("bg-live").record == live
        clock.now += 300
        with _measure(cost, "killed restart"):
            assert process_events.reconcile_process_completions(restart, deadline=float("inf")) == 0
        assert cost["killed restart"][-1] == 0
    _bounded(cost)


# 函数用途: 在无统计信息的五万行真表上记录裁剪查询计划与虚拟机指令数，覆盖同刻结束的大组。
def test_due_query_plans(tmp_path):
    cost = defaultdict(list)
    for count in (5000, 50000):
        root = tmp_path / str(count)
        root.mkdir()
        scope = sessions.ProcessAccessScope("local", "thread", str(root))
        key = sessions.process_list_scope_key(asdict(scope))
        authority = sessions.ProcessSessionStore(root)
        with closing(sessions.open_budgeted_sqlite(sessions._new_list_build(root), timeout=0)) as db, db:
            db.execute("INSERT INTO publication VALUES('test',?)", (sessions._process_list_stamp(root),))
            db.execute("INSERT INTO completion_coverage VALUES('test')")
            db.executemany("INSERT INTO sessions VALUES(?,?,1,0,'digest')",
                           ((f"bg-{i:06}", key) for i in range(count)))
            db.executemany("INSERT INTO prune_candidates VALUES(?,?,90000,'digest','','')",
                           ((f"bg-{i:06}", "archive" if i % 2 else "activation") for i in range(count)))
            db.commit()

            # 函数用途: 让各个读口共用带指令计数的真实 SQLite 连接，保留原查询和事务。
            @contextmanager
            def monitored(path):
                assert path == root
                with db:
                    yield db

            queries, steps = [], []
            db.set_trace_callback(queries.append)
            db.set_progress_handler(lambda: steps.append(1), 1)
            rows, complete = sessions._prune_page(db, sessions.ProcessPruneSweep(), 128, 86400, 90001, None)
            with patch.object(sessions, "_read_process_list_db", monitored):
                assert authority._indexed_active_task("task", float("inf")) == ([], [])
                assert sessions.process_observation_ids(root, (scope,), 128, section="active") == ()
                assert len(sessions.process_observation_ids(root, (scope,), 128, section="finished")) == 128
            db.set_progress_handler(None, 0)
            db.set_trace_callback(None)
            assert not complete and len(rows) == sessions.DEFAULT_RETENTION_SCAN_SLICE_ENTRIES + 128
            plans = [row[3] for query in queries if query.startswith("SELECT")
                     for row in db.execute("EXPLAIN QUERY PLAN " + query)]
            print(count, plans, len(steps))
            assert not any("TEMP B-TREE" in plan or "SCAN sessions" in plan for plan in plans)
            assert any("completion_tasks_by_task" in plan for plan in plans)
            assert sum("sessions_page" in plan for plan in plans) == 2
            cost["combined VM"].append(len(steps))
    _bounded(cost)
