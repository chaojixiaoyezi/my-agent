"""按领取、交付和任务目录逐项核对，历史增至十倍不多扫。"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.assets import asset_usage
from agent_py_agent.agent.assets import usage_store as usage
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    killed_turns,
)
from agent_py_agent.agent.conversation.background_delivery import cached_owner_delivery
from agent_py_agent.agent.conversation.models import ThreadTaskLink
from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store.curator_inputs import _audit_input
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.home_indexes import task_ref_projection
from agent_py_agent.tests import test_hist_usage as history
from agent_py_agent.tests import test_killed_background_turn as killed
from agent_py_agent.tests import test_scheduled_round_after_sudden_death as lives
from agent_py_agent.tests.test_hist_memory import _file_calls, _publish
from agent_py_agent.tests.test_hist_question import _finished_runs


# 函数用途: 让两种属主都走实际会话存储、领取和调度入口，模型和外送留在本机。
def _session(root, channel):
    config = AgentConfig(my_agent_home=str(root), enable_plugins=False, orphan_supervision_interval_seconds=0,
                         my_agent_owner_provider="local" if channel == "tui" else "feishu",
                         my_agent_owner_kind="main" if channel == "tui" else "user",
                         my_agent_owner_id="main" if channel == "tui" else "ou_summary")
    agent = SimpleAgent(config, root)
    agent.backend = lives._Model("汇总完成")
    channels = lives._RetryDelivery()
    channels.status = "sent"
    store = agent.conversation_store
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({
        "runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    return SimpleNamespace(agent=agent, store=store, scheduler=scheduler, channels=channels, model=agent.backend)


# 函数用途: 在原生历史或合批答复落盘后退出，留下真实的在途账和租约。
def _interrupt(root, channel, scope, count, moment):
    case = _session(Path(root), channel)
    with case.agent.subagents.runtime_db.transaction() as conn:
        _finished_runs(conn, int(count))
        conn.execute("UPDATE tasks SET owner_id=?", (case.agent.home_paths.owner_id,))
    store = case.store
    thread = store.threads.get_or_create({
        "canonical_user_id": "user", "channel": channel, "channel_conversation_id": "chat", "channel_user_id": "user"})
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "汇总", "channel": channel,
                           "metadata": {"conversation_request_id": "summary"}})
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "summary", "goal": "汇总", "status": "active",
                      "cancellation_scope": scope})
    metadata = {"conversation_request_id": "summary"}
    if moment != "native_kept":
        metadata["status"] = "DONE"
    for i in range(2 if "status" in metadata else 1):
        store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "summary", "reason": killed.FINISHED,
                                  "source_agent_id": f"child-{i}", "metadata": metadata})
    killed._die_after(case, *killed._CLOSING[moment])
    case.scheduler.tick(now=time.time() + 5)


# 函数用途: 从包含历史终态、坏元数据和一条待处理汇总的持久状态重启。
def _restart(root, channel, scope, count, moment="native_kept"):
    code = "import sys; from agent_py_agent.tests.test_hist_fix1 import _interrupt; _interrupt(*sys.argv[1:])"
    ended = subprocess.run([sys.executable, "-B", "-c", code, str(root), channel, scope, str(count), moment],
                           capture_output=True, text=True, timeout=55)
    assert ended.returncode == 9, ended.stdout + ended.stderr
    case = _session(root, channel)
    link = case.store.tasks.load("summary")
    assert link.status == "completed" and link.cancellation_scope == scope
    return case, link.thread_id


# 函数用途: 会话租约空缺时仍从独立任务自己的租约找回汇总，重启复核只答一次。
@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_detached_summary(tmp_path, channel):
    costs, states = [], []
    for count in (5000, 50000):
        case, thread = _restart(tmp_path / str(count), channel, "detached", count)
        store = case.store
        assert not store.claims.load(thread)
        claim = store.claims.load(thread, claim_scope_id=detached_task_claim_scope_id(thread, "summary"))
        assert claim["task_id"] == "summary" and claim["status"] == "running"
        with _file_calls() as calls:
            killed_turns.resume_killed_background_turns(case.agent)
        costs.append(len(calls))
        states.append(store.tasks.load("summary").status)
        if states[-1] == "active":
            killed_turns.resume_killed_background_turns(case.agent)
            killed._later(case)
            assert len(case.model.seen) == 1 and not store.wakes.pending()
            assert store.tasks.load("summary").status == "completed"
        case.agent.tools.close_mcp_clients()
    print(channel, "独立汇总", costs, states)
    assert states == ["active", "active"]
    assert costs[1] <= costs[0] + 4


# 函数用途: 同任务另一条唤醒的冻结回执和已写消息都不能代替本次领取的交付证明。
@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_separate_summary(tmp_path, channel):
    costs, states = [], []
    for count in (5000, 50000):
        case, thread = _restart(tmp_path / str(count), channel, "foreground", count)
        store = case.store
        signal, = store.wakes.pending()
        other = store.wakes.raise_signal({"thread_id": thread, "root_task_id": "summary", "reason": killed.FINISHED})
        assert other.wake_signal_id != signal.wake_signal_id
        store.wakes.cache_delivery(other.wake_signal_id, {
            "schema_version": "wake-owner-delivery.v2", "task_id": "summary", "reason": other.reason,
            "content": "另一份汇总", "external_sent": True, "credential_redaction_verified": True})
        store.messages.append_once({
            "thread_id": thread, "role": "assistant", "content": "另一份汇总", "channel": channel,
            "metadata": {"task_id": "summary", "assistant_part_id": "final"},
        }, dedupe_key=f"owner_delivery:background-wake:{other.wake_signal_id}")
        with _file_calls() as calls:
            killed_turns.resume_killed_background_turns(case.agent)
        costs.append(len(calls))
        states.append(store.tasks.load("summary").status)
        if states[-1] == "active":
            killed._later(case)
            replies = [m.content for m in store.messages.recent(thread) if m.metadata.get("assistant_part_id") == "final"]
            assert replies == ["另一份汇总", "汇总完成"]
            assert len(case.model.seen) == 1 and not store.wakes.pending()
        case.agent.tools.close_mcp_clients()
    print(channel, "不同领取", costs, states)
    assert states == ["active", "active"]
    assert costs[1] <= costs[0] + 4


# 函数用途: 同次领取的两个成功信封只写首条交付键，重启时不为另一条重新汇总。
@pytest.mark.parametrize("channel, moment", [("tui", "answer_in_the_conversation"), ("feishu", "answer_kept")])
def test_shared_summary(tmp_path, channel, moment):
    costs = []
    for count in (5000, 50000):
        case, thread = _restart(tmp_path / str(count), channel, "foreground", count, moment)
        store = case.store
        signals = store.wakes.pending()
        flights = [json.loads(store.storage.wake_attempt_path(s.wake_signal_id).read_bytes())["in_flight"]
                   for s in signals]
        assert len(flights) == 2 and flights[0]["claim_id"] == flights[1]["claim_id"]
        if moment == "answer_kept":
            assert sum(cached_owner_delivery(s) is not None for s in signals) == 1
        with _file_calls() as calls:
            killed_turns.resume_killed_background_turns(case.agent)
        costs.append(len(calls))
        assert store.tasks.load("summary").status == "completed"
        killed._later(case)
        assert not case.model.seen and not store.wakes.pending()
        assert [m.content for m in store.messages.recent(thread) if m.metadata.get("assistant_part_id") == "final"] == [
            "汇总完成"]
        case.agent.tools.close_mcp_clients()
    print(channel, "同次领取", costs)
    assert costs[1] <= costs[0] + 4


# 函数用途: 在已有定位投影里写入冷任务，核对查单个任务用到的组合主键。
def _locations(owner, count, entries):
    with task_ref_projection(owner) as (scope, db):
        db.execute("""
            WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i<?)
            INSERT INTO task_refs SELECT ?, 'old-'||i, 'tasks/2024-01-01/old-'||i, 'legacy' FROM ids
        """, (count, scope.owner_id))
        db.executemany("INSERT INTO task_refs VALUES(?,?,?,'legacy')",
                       [(scope.owner_id, task, str(folder)) for task, folder in entries.items()])
        plan = db.execute("EXPLAIN QUERY PLAN SELECT path,origin FROM task_refs WHERE owner_id=? AND task_id=? "
                          "ORDER BY origin DESC LIMIT 2",
                          (scope.owner_id, next(iter(entries)))).fetchone()[3]
        assert "SEARCH" in plan and "owner_id=? AND task_id=?" in plan
        return scope.owner_id


# 函数用途: 旧工作区的人类目录名和复用的新目录都不能从本轮日期推算。
def _tool_record(owner, folder, task, owner_id, now):
    index = folder / "work/blobs/tool_outputs/index.jsonl"
    index.parent.mkdir(parents=True)
    state = folder / "work/state.json"
    state.write_text(json.dumps({"task_id": task, "owner_id": owner_id, "status": "DONE"}))
    row = {"kind": "tool_output", "task_id": task, "run_id": f"run-{task}", "call_id": task,
           "tool": "run_command", "parameters": {"command": "pwd"}, "created_at": now - 1,
           "path": str(owner / "artifact")}
    index.write_text("{bad\n" + json.dumps(row) + "\n")
    return state


# 函数用途: 旧名、新名、坏绑定和缺绑定在同一拍各自判定，外部修好后原行仍可结算。
@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_task_folders(tmp_path, channel):
    costs, outcomes = [], []
    now = time.time()
    for count in (5000, 50000):
        case = _session(tmp_path / str(count), channel)
        root = case.agent.home_paths.owner_home_dir
        old, reused, damaged, missing = tasks = [f"srun_{n:032x}" for n in range(1, 5)]
        legacy = root / "tasks/2024-01-01/巡检"
        current = root / "runs/2025-02-02/another-key"
        broken = root / "tasks/2024-01-01/坏归属"
        owner_id = _locations(root, count, {old: legacy, damaged: broken})
        _tool_record(root, legacy, old, owner_id, now)
        _tool_record(root, current, reused, owner_id, now)
        state = _tool_record(root, broken, damaged, "other-owner", now)
        links = case.store.storage.tasks_dir
        links.mkdir(parents=True, exist_ok=True)
        link = ThreadTaskLink(thread_id="thread", task_id=reused, goal="巡检", status="completed", task_path=str(current))
        (links / f"{reused}.json").write_text(json.dumps(link.to_dict()))
        events = tuple(_audit_input(dict(event_type="tool_call", tool_call_id=task, task_id=task,
                                         run_id=f"run-{task}", created_at=datetime.fromtimestamp(now).isoformat()))
                       for task in tasks)
        with usage.usage_connection(root) as db:
            for task in tasks:
                facts = usage.round_facts({"job_id": "watch", "run_id": task, "status": "done",
                                           "started_at": now - 2, "ended_at": now})
                usage._insert_pending(db, facts, now=now)
        with _file_calls() as calls:
            result = usage.run_owner_usage_maintenance(case.agent.home_paths, now=now)
        with _file_calls() as reads:
            refs, errors = case.agent.memory_curator.tool_reference_source.read(events, limit_per_run=10)
        costs.append((len(calls), len(reads)))
        assert [(error["task_id"], error["error_code"]) for error in errors] == [
            (task, "TOOL_INDEX_LOCATION_INCOMPLETE") for task in (damaged, missing)]
        assert not any(event in ("os.scandir", "os.listdir") for event, _ in calls + reads)
        report = asset_usage.monitor_usage(root, "watch", now=now)
        outcomes.append((result["calls"], sorted(key[1] for key in refs), report["coverage"]["rounds_pending"],
                         report["coverage"]["rounds_without_calls"]))
        _publish(state, json.dumps({"task_id": damaged, "owner_id": owner_id}))
        later = usage.run_owner_usage_maintenance(case.agent.home_paths, now=now + 1)
        outcomes[-1] += (later["calls"],)
        restored = root / "tasks/2024-01-01/补登"
        _tool_record(root, restored, missing, owner_id, now)
        _publish(case.agent.home_paths.global_index_active_tasks_jsonl, json.dumps({
            "task_id": missing, "owner_id": owner_id, "task_path": str(restored)}) + "\n")
        early = usage.run_owner_usage_maintenance(case.agent.home_paths, now=now + 899)
        assert early["partial"] and early["calls"] == 0
        settled = usage.run_owner_usage_maintenance(case.agent.home_paths, now=now + 900)
        outcomes[-1] += (settled["calls"], settled["partial"])
        case.agent.tools.close_mcp_clients()
    print(channel, "任务目录（使用账、策展）", costs, outcomes)
    assert outcomes == [(2, [old, reused], 2, 0, 1, 1, False)] * 2
    assert all(b <= a + 4 for a, b in zip(*costs, strict=True))


# 函数用途: 一条不可转换的本地日期只标坏该轮，原值原位保留，同批和下批都能照常结算。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_bad_round_dates(tmp_path, provider):
    costs, results = [], []
    now = time.time()
    for count in (5000, 50000):
        home = history._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        history._seed_usage(home, count, now)
        first, second, good = [history._pending(root, i, now, "pwd")["run_id"] for i in range(50001, 50004)]
        with usage.usage_connection(root) as db:
            db.execute("UPDATE usage_rounds SET started_at=? WHERE run_id=?", ("bad", first))
            db.execute("UPDATE usage_rounds SET ended_at=? WHERE run_id=?", (1e30, second))
        with _file_calls() as calls:
            result = usage.run_owner_usage_maintenance_isolated(home, now=now)
        costs.append(len(calls))
        with usage.usage_connection(root) as db:
            rows = db.execute("SELECT run_id,coverage,tool_calls FROM usage_rounds WHERE run_id IN (?,?,?) "
                              "ORDER BY run_id", (first, second, good)).fetchall()
            assert db.execute("SELECT started_at FROM usage_rounds WHERE run_id=?", (first,)).fetchone()[0] == "bad"
            assert db.execute("SELECT ended_at FROM usage_rounds WHERE run_id=?", (second,)).fetchone()[0] == 1e30
            assert not db.execute("SELECT 1 FROM usage_invocations WHERE run_id IN (?,?)", (first, second)).fetchone()
            if result["executed"]:
                for task, field in ((first, "started_at"), (second, "ended_at")):
                    error = usage._state(db, "lookup_retry:" + task, {})
                    assert error["reason"] == f"invalid_{field}" and error["error_type"]
        results.append((result["executed"], list(map(tuple, rows))))
        if result["executed"]:
            assert result["calls"] == 1 and not result["partial"]
            assert {error.split(":")[0] for error in result["unreadable"]} == {"invalid_started_at", "invalid_ended_at"}
            assert usage.run_owner_usage_maintenance(home, now=now + 1)["rounds"] == 0
    print(provider, "坏日期隔离", costs, results)
    assert results == [(True, [(first, "error", 0), (second, "error", 0), (good, "complete", 1)])] * 2
    assert costs[1] <= costs[0] + 4


# 函数用途: 另一进程同长度原地写或换名发布，并保留原修改时间。
def _edit_scripts(paths):
    subprocess.run([sys.executable, "-I", "-c", """
import os, sys
from pathlib import Path
for number, name in enumerate(sys.argv[1:]):
    path = Path(name)
    original = path.stat()
    dest = path.with_suffix('.staging') if number == 1 else path
    dest.write_bytes(path.read_bytes().replace(b'print', b'float'))
    os.utime(dest, ns=(original.st_atime_ns, original.st_mtime_ns))
    if dest != path:
        dest.replace(path)
""", *map(str, paths)], check=True)


# 函数用途: 同一拍三批分别读取登记脚本、普通脚本和未变化的副本，验证正反两种归属都换代。
@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_changed_scripts(tmp_path, provider):
    results, costs = [], []
    now = time.time()
    for count in (5000, 50000):
        home = history._home(tmp_path / str(count), provider)
        root = home.owner_home_dir
        history._seed_usage(home, count, now)
        scripts = history._assets(root, "script", count // 25)
        registered = scripts / "item00001/main.py"
        unchanged = scripts / "item00002/main.py"
        duplicate = scripts / "item00003/main.py"
        plain, copy = root / "plain.py", root / "copy.py"
        plain.write_bytes(registered.read_bytes())
        copy.write_bytes(registered.read_bytes())
        duplicate.write_bytes(copy.read_bytes())
        for path in (registered, plain, unchanged, copy, duplicate):
            os.utime(path, (now - 600, now - 600))
        paths = (registered, plain, unchanged, copy)
        command = " && ".join(f"python3 {path}" for path in paths)
        ids = {history._pending(root, i, now, command)["run_id"] for i in range(50001, 50004)}
        original = usage.extract_rounds
        reads, order = [], []

        # 函数用途: 只在前一批事务提交后改写，逐批统计实际打开的脚本正文。
        def extract(owner_home, rounds, *, now, allow_full_scan, pending_only, scripts):
            order.extend(item["run_id"] for item in rounds)
            with _file_calls() as calls:
                result = original(owner_home, rounds, now=now, allow_full_scan=allow_full_scan,
                                  pending_only=pending_only, scripts=scripts)
            reads.append(sum(event == "open" and Path(name).suffix == ".py" for event, name in calls))
            if len(reads) == 1:
                _edit_scripts((registered, plain))
            return result

        with patch.object(usage, "extract_rounds", extract):
            outcome = usage.run_owner_usage_maintenance(home, now=now, max_rounds=1)
        assert outcome["rounds"] == 3
        assert len(order) == 3 and set(order) == ids
        with usage.usage_connection(root) as db:
            batches = [[tuple(row) for row in db.execute(
                "SELECT content_sha256,asset_id FROM usage_invocations WHERE run_id=? ORDER BY seq", (run,))]
                       for run in order]
        expected = [(hashlib.sha256(path.read_bytes()).hexdigest(), asset) for path, asset in
                    zip(paths, ("item00001", "item00001", "item00002", "item00003"), strict=True)]
        assert [row[1] for row in batches[0]] == ["item00001", "item00001", "item00002", "item00001"]
        results.append([batch == expected for batch in batches[1:]])
        costs.append(reads)
    print(provider, "三批脚本正文", costs, results)
    assert results == [[True, True]] * 2
    assert costs[0] == costs[1] and costs[0][1:] == [2, 0]
