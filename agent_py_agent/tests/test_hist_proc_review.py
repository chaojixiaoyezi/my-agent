"""复核进程清理、接管和历史观察中的切片边界。"""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.conversation import background_process_view as view
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.agent.tooling import process_session_store as sessions
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_threading import _refresh_background_watch
from agent_py_agent.tests.support.slice_clock import slice_clock
from agent_py_agent.tests.test_background_tick_cheap_checks import _age_path, _running
from agent_py_agent.tests.test_hist_commands import _publish, _scheduler
from agent_py_agent.tests.test_hist_proc import _bounded, _measure


# 函数用途: 两条渠道各有本人的运行中命令及历史，真实存储先发布活动索引。
def _home(tmp_path, kind, count):
    identity = (OwnerIdentity.local_main() if kind == "local"
                else OwnerIdentity.provider_user("feishu", "ou_proc_review"))
    owner = resolve_owner_home(tmp_path / str(count), identity)
    home = owner.home_dir
    home.mkdir(parents=True)
    scheduler = _scheduler(SimpleNamespace(owner_id=owner.owner_id, owner_home_dir=home))
    store = scheduler.store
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
        completion_target={}, output_file="",
    ))
    done = dict(live, status="exited", finished_at=time.time() - 90000, exit_code=0, revision=1)
    return scheduler.runtime.agent, authority, home, thread, done


# 函数用途: 生成单链接的真实终态文件，可信窗口与产品保持一致。
def _history(root, count, record):
    for index in range(count):
        path = root / f"bg-history-{index:05}.json"
        path.write_text(json.dumps(dict(record, session_id=path.stem)), encoding="utf-8")
        _age_path(path)
    _age_path(root)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 中间一条只忙一次，下一片重核这条和余项。前台目录锁超时也要交给后台。
def test_deferred_prune_resumes(tmp_path, kind, monkeypatch):
    clock = slice_clock(monkeypatch, process_events)
    cost = defaultdict(list)
    for count in (200, 2000):
        agent, authority, _, _, done = _home(tmp_path, kind, count)
        agent.config = SimpleNamespace(background_process_notifications=False)
        _history(authority.root / "finished", count, done)
        for sid in ("bg-first", "bg-middle", "bg-tail"):
            authority.write(dict(done, session_id=sid, revision=0))
        observed = []
        original = sessions._read_completion_candidate

        # 函数用途: 在真实事务内第一项完成后，第二项首次访问遇到短暂竞争。
        def conflict(root, sid):
            observed.append(sid)
            if sid == "bg-middle" and observed.count(sid) == 1:
                raise BlockingIOError("busy")
            return original(root, sid)

        with patch.object(sessions, "_read_completion_candidate", conflict), _measure(cost, "8 后台续片"):
            process_events.reconcile_process_completions(agent, deadline=float("inf"))
            progress = agent._process_completion_sweep
            assert progress is not None and not progress.prune.complete
            assert progress.prune.after[-1] == "bg-first"
            assert not authority.record_path("bg-first").exists()
            process_events.reconcile_process_completions(agent, deadline=float("inf"))
        assert observed == ["bg-first", "bg-middle", "bg-middle", "bg-tail"]
        assert agent._process_completion_sweep is None and authority._prune_published()
        assert not authority.record_path("bg-tail").exists() and not authority.record_path("bg-middle").exists()
        clock.now += 300
        _publish(authority.root, dict(done, session_id="bg-later", revision=0))
        with patch.object(authority, "transaction", side_effect=TimeoutError("busy")):
            process_events._prune_consumed_process_records(agent.conversation_store, authority)
        restart = _scheduler(agent.home_paths).runtime.agent
        restart.config = agent.config
        with _measure(cost, "8 前台交接"):
            process_events.reconcile_process_completions(restart, deadline=float("inf"))
        assert not authority.record_path("bg-later").exists()
        assert authority.record_path("bg-live").exists()
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 原地换正文不改父目录，历史页与单条详情必须同步看见本次修改和损坏。
def test_in_place_history_change(tmp_path, kind):
    cost = defaultdict(list)
    for count in (200, 2000):
        _, authority, home, thread, done = _home(tmp_path, kind, count)
        archive = authority.root / "finished"
        _history(archive, count, dict(done, command="before"))
        first = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert first["active_count"] == 1 and len(first["items"]) == 128
        sid = first["items"][1]["session_id"]
        path = archive / (sid + ".json")
        before = view._directory_stat_key(archive)
        path.write_text(json.dumps(dict(done, command="after", session_id=sid)), encoding="utf-8")
        assert view._directory_stat_key(archive) == before
        with _measure(cost, "6 原地改写"):
            report = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert next(r["command"] for r in report["items"] if r["session_id"] == sid) == "after"
        assert view.inspect_background_process(home, sid, thread_id=thread)["command"] == "after"
        path.write_text("{", encoding="utf-8")
        with _measure(cost, "6 坏叶"):
            broken = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert all(r["session_id"] != sid for r in broken["items"])
        assert broken["active_count"] == 1
        path.write_text(json.dumps(dict(done, command="repaired", session_id=sid)), encoding="utf-8")
        restored = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert any(r["session_id"] == sid and r["command"] == "repaired" for r in restored["items"])
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 让本线程历史位于其他会话的多页之后，跨过原 4096 上限后仍能看见运行项并续读。
def test_large_mixed_history(tmp_path, kind):
    cost = defaultdict(list)
    for count in (5000, 500):
        agent, authority, home, thread, done = _home(tmp_path, kind, count)
        archive = authority.root / "finished"
        other = dict(done, access_scope=dict(done["access_scope"], conversation_id="other"),
                     execution_scope=dict(done["execution_scope"], thread_id="other"))
        _history(archive, count, other)
        names = [p for p in archive.iterdir() if p.suffix == ".json"]
        target = names[-1]
        target.write_text(json.dumps(dict(done, session_id=target.stem)), encoding="utf-8")
        _age_path(target)
        _age_path(archive)
        nav = TuiAgentNavigationState(TuiRuntime("commands"))
        _refresh_background_watch(agent, nav, thread_id=thread)
        assert nav.move_selection(1) and nav.enter_selected()
        with _measure(cost, "2 开页"):
            _refresh_background_watch(agent, nav, thread_id=thread)
        assert nav.snapshot().background_process_count == 1 and nav._background_rows[0]["session_id"] == "bg-live"
        assert any("历史" in line for line in view.background_watch_text(nav._background_rows, "bg:bg-live"))
        calls = defaultdict(list)
        for step in range(count // 64 + 6):
            with _measure(calls, "片"):
                # 活动项多占一个位置后，历史仍须继续推进，随后恢复页宽也不能丢失已找到的编号。
                result = view.list_background_processes(home, thread_id=thread, watch_limit=128 if step == 0 else 127)
            assert result["projection_ok"] and result["active_count"] == 1
            assert result["items"][0]["session_id"] == "bg-live"
            if result["history_complete"]:
                break
        assert result["history_complete"] and step < count // 64 + 5
        assert {row["session_id"] for row in result["items"]} == {"bg-live", target.stem}
        cost["2 最大单片"].append(max(calls["片"]))
        with _measure(cost, "2 续看"):
            again = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert again["history_complete"] and len(again["items"]) == 2
        foreign = dict(done, session_id=target.stem, access_scope=dict(done["access_scope"], owner_id="other"))
        target.write_text(json.dumps(foreign), encoding="utf-8")
        refused = view.list_background_processes(home, thread_id=thread, watch_limit=128)
        assert not refused["projection_ok"] and refused["errors"][0]["error_code"] == "OWNER_MISMATCH"
        assert all(row["session_id"] != target.stem for row in refused["items"])
    for counts in cost.values():
        counts.reverse()
    _bounded(cost)


@pytest.mark.parametrize("kind", ["local", "feishu"])
# 函数用途: 每片之间都有外部原子换名，首项会换成保留件，早排的新名字、删除和末项也必须被处理。
def test_takeover_while_directory_keeps_changing(tmp_path, kind):
    cost = defaultdict(list)
    for count in (200, 2000):
        _, authority, _, _, done = _home(tmp_path, kind, count)
        root = authority.root
        kept = dict(done, retain_until_consumed=True)
        _history(root, count, kept)
        changed = authority.record_path("bg-000")
        changed.write_text(json.dumps(dict(done, session_id=changed.stem)))
        _age_path(changed)
        last = authority.record_path("bg-zz-expired")
        last.write_text(json.dumps(dict(done, session_id=last.stem)))
        added = authority.record_path("bg-001")
        deleted = authority.record_path("bg-history-00001")
        _age_path(root)
        calls = defaultdict(list)
        examined = []
        original = sessions._listed_metadata

        # 函数用途: 分别数各片核验和正文访问，不能只统计已经省掉的正文。
        def metadata(folder, name, fd):
            examined.append(name)
            return original(folder, name, fd)

        for step in range(3 * (count // 64 + 2)):
            if step:
                source = root / "pending"
                source.write_text(json.dumps(dict(kept, session_id=changed.stem, command=str(step))))
                source.replace(changed)
                if step == 1:
                    added.write_text(json.dumps(dict(done, session_id=added.stem)))
                    deleted.unlink()
            resumed = sessions.ProcessSessionStore(root)
            before = len(examined)
            with _measure(calls, "片"), patch.object(sessions, "_listed_metadata", metadata):
                state, visited, _ = resumed.maintain_list_projection(max_entries=64, deadline=float("inf"))
            calls["核验"].append(len(examined) - before)
            assert visited <= 64
            if state == "complete":
                break
            assert state == "pending"
        print("3 接管", kind, count, step + 1, len(examined), examined.count("bg-history-00000.json"))
        assert state == "complete" and resumed.list_projection_current()
        assert examined.count("bg-history-00000.json") <= 2
        assert len(examined) <= 2 * count + step * 3 + 10
        cost["3 最大单片正文"].append(max(calls["片"]))
        cost["3 最大单片核验"].append(max(calls["核验"]))
        with sessions._read_process_list_db(root) as db:
            assert not db.execute("SELECT 1 FROM sessions WHERE session_id=?", (deleted.stem,)).fetchone()
            assert db.execute("SELECT digest FROM sessions WHERE session_id=?", (changed.stem,)).fetchone()[0] == (
                sessions._record_digest(sessions.read_process_record(root, changed.stem)))
        with _measure(cost, "3 接管后清理"):
            assert set(resumed.prune_finished(due=sessions.ProcessPruneSweep())) == {added.stem, last.stem}
        assert changed.is_file() and authority.record_path("bg-live").is_file()
    _bounded(cost)
