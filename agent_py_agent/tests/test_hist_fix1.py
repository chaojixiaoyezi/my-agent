"""按领取、交付和任务目录逐项核对，历史增至十倍不多扫。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime, BackgroundMainAgentScheduler, killed_turns
from agent_py_agent.agent.conversation.background_delivery import cached_owner_delivery
from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests import test_killed_background_turn as killed
from agent_py_agent.tests import test_scheduled_round_after_sudden_death as lives
from agent_py_agent.tests.test_hist_memory import _file_calls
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
