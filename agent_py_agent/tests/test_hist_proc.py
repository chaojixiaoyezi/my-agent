"""同一条后台命令混在一倍、十倍已结束记录里，各入口只为候选付出文件调用。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core.tool_loop import completion
from agent_py_agent.agent.conversation import background_process_view as view
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.agent.gateway_parts.control_service import _session_background_roots
from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_registry import ProcessRegistry, capture_process_birth_token
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_threading import _refresh_background_watch
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_background_tick_cheap_checks import _age_path, _running
from agent_py_agent.tests.test_hist_commands import _scheduler, _sweep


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
        _, authority, live, agent, params, _ = _fixture(tmp_path, kind, count)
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
        for index in range(count):
            record = dict(live, session_id=f"bg-archived-{index}", status="exited", completion_target={},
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
    _bounded(cost)
