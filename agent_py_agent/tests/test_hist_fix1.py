"""按领取、交付和任务目录逐项核对，历史增至十倍不多扫。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentRuntime, BackgroundMainAgentScheduler, killed_turns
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


# 函数用途: 让原进程在已记原生历史、未冻结用户答复时退出，留下真实的在途账和租约。
def _interrupt(root, channel, scope, count):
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
    store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "summary", "reason": killed.FINISHED,
                              "metadata": {"conversation_request_id": "summary"}})
    killed._die_after(case, *killed._CLOSING["native_kept"])
    case.scheduler.tick()


# 函数用途: 从包含历史终态、坏元数据和一条待处理汇总的持久状态重启。
def _restart(root, channel, scope, count):
    code = "import sys; from agent_py_agent.tests.test_hist_fix1 import _interrupt; _interrupt(*sys.argv[1:])"
    ended = subprocess.run([sys.executable, "-B", "-c", code, str(root), channel, scope, str(count)],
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
