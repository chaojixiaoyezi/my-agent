"""一轮定时执行停在 waiting、取消后执行进程/工具退出一直无法确认时，作业不被冻结（TUI local/main 与飞书用户 owner 同测）。

生产告警（2026-12-09，job51）：这一轮从 13:41 起停在 waiting，下一轮时间冻在 14:18，唯一出口是管理员终端命令。
这里按真实记录形状复现：到期轮次 waiting → 子代理 runner 硬死、工具退出无法自证（RUNNER_WORKER_EXIT_UNCONFIRMED）→
取消当前轮 → 调度按退避重试停止。修复后：退避到上限时调度自行结清（结果未确认、不重做、提醒一次、/schedule settle 可裁决），
下一轮照常派发；管理员在对话里可用 runtime_governance settle_stale_attempts 走与宿主结清同一路径。
"""
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import OrderedDict
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.schedule_control import settle_monitor_occurrence
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.control import cancel_scheduled_task
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents import cancellation
from agent_py_agent.agent.tooling.process_registry import capture_process_birth_token
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.tests._scheduler_delivery import RecordingDelivery as _Delivery
from agent_py_agent.tests.test_schedule_control import _job
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import (
    _child,
    _child_failures,
    _dead_pid,
    _legacy_cancelled,
)
from agent_py_agent.tests.test_scheduler_claim_projection_receipts import claim_projected_wake
from agent_py_agent.tests.test_scheduler_control_lifecycle import local_case

OWNERS = ("tui-local-main", "feishu-user")
# 修复引入的收口码；用字面量，未修复的代码上本文件照常收集，按缺陷本身失败。
CANCEL_UNCONFIRMED = "SCHEDULER_CANCEL_CLEANUP_UNCONFIRMED"


@pytest.fixture(autouse=True)
def _fresh_stop_log_state(monkeypatch):
    monkeypatch.setattr(cancellation, "_stop_failure_signatures", OrderedDict())
    monkeypatch.setattr(cancellation, "_stop_failure_escalations", OrderedDict(), raising=False)


def _case(tmp_path, owner):
    if owner == "tui-local-main":
        agent, _source, _private, job, _actor, _scope = local_case(tmp_path)
        agent.delivery_service = _Delivery("not_applicable")
    else:
        agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"),
                                        my_agent_owner_provider="feishu", my_agent_owner_kind="user",
                                        my_agent_owner_id="ou_st_user", enable_plugins=False), tmp_path)
        job = _job(agent, "ou_st_user", "飞书私聊监控")
        agent.delivery_service = _Delivery("sent")
        assert (agent.home_paths.owner_provider, agent.home_paths.owner_kind) == ("feishu", "user")
    return agent, agent.scheduler_repository, job


# 函数用途: 这个任务的每一轮在哪个会话里跑。终端里布置的登记在聊天里，跑在它自己的会话里；飞书里布置的本来就登记在自己的会话里。
def _lane(agent, job):
    from agent_py_agent.agent.scheduler.execution_policy import own_round_thread

    chat = agent.conversation_store.threads.require(job["source_thread_id"])
    if job["thread_id"] != chat.thread_id:
        return job["thread_id"]
    row = chat.channel_bindings[0]
    return own_round_thread(agent, chat, job["job_id"], binding={
        "channel": row.channel, "conversation_id": row.channel_conversation_id, "actor_id": row.channel_user_id})[0]


def _job_runs(repo, job_id):
    rows, _errors = repo._valid_runs(repo._store_snapshot())
    return [row for row in rows if row["job_id"] == job_id]


# 函数用途: 按生产形状走一轮到期执行：预留 → 唤醒 → 领取 → running → 有后续工作停在 waiting。
def _waiting_due_round(agent, repo, job):
    due = float(job["next_run_at"]) + 1
    agent.scheduler_service.enqueue_ready_runs(now=due)
    (run,) = _job_runs(repo, job["job_id"])
    ready = max(due, float(run["dispatch_after"]))
    agent.scheduler_service.enqueue_ready_runs(now=ready)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    claim = claim_projected_wake(agent.scheduler_service, signal, now=ready)
    repo.mark_run_running(run["run_id"], claim.claim_id)
    agent.scheduler_service.park_waiting(claim)
    run = repo.get_active_run(run["run_id"])
    assert run["status"] == "waiting" and run["trigger"] == "due"
    return run


# 函数用途: 子代理 runner 硬死（会话停在 running、无 session 身份）后取消当前轮：停止只能记为未确认。
def _stuck_round(tmp_path, owner, *, alive=False, runner_pid=None, before_cancel=None):
    agent, repo, job = _case(tmp_path, owner)
    run = _waiting_due_round(agent, repo, job)
    child = _child(agent, run)
    if alive or runner_pid is not None:
        pid = os.getpid() if runner_pid is None else runner_pid
        _legacy_cancelled(agent, child, pid=pid, birth=capture_process_birth_token(pid), session_status="running",
                          fresh_session_id=False)
    else:
        _legacy_cancelled(agent, child, pid=_dead_pid(), session_status="running", fresh_session_id=False)
    if before_cancel is not None:
        before_cancel(agent, run["run_id"])
    current = repo.get_job(job["job_id"])
    repo.cancel_job_runs(job["job_id"], expected_version=current["version"])
    facts = cancel_scheduled_task(agent, repo, repo.get_active_run(run["run_id"]))
    assert facts["status"] == "cancel_requested" and _child_failures(facts), facts
    stuck = repo.get_active_run(run["run_id"])
    assert stuck["status"] == "waiting" and stuck["cancel_requested_at"] and stuck["cancel_cleanup_confirmed"] is False
    return agent, repo, repo.get_job(job["job_id"]), stuck, child


def _ticker(agent, monkeypatch, *, clock=None):
    from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler

    if clock is None:
        clock = [1000.0]
    monkeypatch.setattr(dispatch.time, "monotonic", lambda: clock[0])
    agent.scheduler_service.cancel_retry_config_provider = lambda: SimpleNamespace(
        orphan_supervision_interval_seconds=1, scheduler_cancel_retry_max_seconds=2)
    store = agent.conversation_store
    scheduler = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})

    def tick(*, now, steps):
        for _ in range(steps):
            clock[0] += 3
            agent.scheduler_service.prepare_tick_slice(now=now, deadline=clock[0] + 30, limit=16, notify=lambda: None)
            for signal in store.wakes.pending():
                if signal.metadata.get("scheduler_attention_delivery") is True:
                    # 提醒在聊天里，这一轮在它自己的会话里，一次要看两个。
                    assert signal.thread_id in scheduler.ready_thread_ids(now=now, limit=2, deadline=clock[0] + 30)
                    assert scheduler.tick_thread(signal.thread_id, now=now) == []

    return tick


def _notices(agent, job):
    if agent.home_paths.owner_kind == "user":
        return [text for text in agent.delivery_service.sent if text.startswith("监控「")]
    rows = agent.conversation_store.messages.recent(job["thread_id"], limit=200)
    return [row.content for row in rows if (getattr(row, "metadata", None) or {}).get("monitor_attention_notice")]


# LLM: 复现生产冻结：没有系统结清出口时，这一轮永远停在 waiting，job 的 next_run_at 冻住，到期也派不出下一轮。
@pytest.mark.parametrize("owner", OWNERS)
def test_stuck_waiting_round_freezes_the_job_without_a_settlement_exit(tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    agent.scheduler_service.cancel_settlement_handler = None
    tick = _ticker(agent, monkeypatch)
    frozen = float(job["next_run_at"])
    tick(now=frozen + 5, steps=10)
    assert repo.get_active_run(stuck["run_id"])["status"] == "waiting"
    assert float(repo.get_job(job["job_id"])["next_run_at"]) == frozen
    assert [row["run_id"] for row in _job_runs(repo, job["job_id"])] == [stuck["run_id"]]


# LLM: 修复：退避到上限时调度自行结清——终态 unknown（结果未确认）、不重做、只提醒一次并给 /schedule settle 选项；
#   未确认宿主事实留在结清回执里，子代理事实原样保留；下一轮按原周期派发，且是新一轮而不是重做。
@pytest.mark.parametrize("owner", OWNERS)
def test_stuck_round_self_settles_as_uncertain_notifies_once_and_the_next_round_dispatches(
        tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, child = _stuck_round(tmp_path, owner)
    tick = _ticker(agent, monkeypatch)
    frozen = float(job["next_run_at"])
    tick(now=frozen - 30, steps=8)

    assert repo.get_active_run(stuck["run_id"]) is None
    history, errors = repo.history(job_id=job["job_id"])
    rows = [row for row in history if row["run_id"] == stuck["run_id"]]
    assert not errors and len(rows) == 1, history
    terminal = rows[0]
    assert terminal["status"] == "unknown" and terminal["error_code"] == CANCEL_UNCONFIRMED, terminal
    receipt = terminal["cancel_cleanup_settlement"]
    assert receipt["schema"] == "scheduler-cancel-self-heal.v1" and receipt["settled_by"] == "system"
    assert receipt["admin_authorized"] is False and receipt["unknown_runner_run_ids"] == [child.id]
    assert receipt["runner_exit_counts"] == {"unknown": 1}
    assert agent.subagents.load(child.id).status == "CANCELLED"
    assert "orphan_stop_pending" in agent.subagents.load(child.id).attributes  # 后台清理事实原样保留

    current = repo.get_job(job["job_id"])
    open_items = [item for item in current["attention"]["uncertain"] if item["decision"] is None]
    assert [item["scheduler_run_id"] for item in open_items] == [stuck["run_id"]]
    notices = _notices(agent, job)
    assert len(notices) == 1, notices
    assert "无法确认" in notices[0] and "不会自动重做" in notices[0] and '重做一次' in notices[0] and '/schedule' not in notices[0]
    assert "my-agent" not in notices[0] and "终端" not in notices[0]

    tick(now=frozen + 5, steps=8)
    later = _job_runs(repo, job["job_id"])
    assert len(later) == 1 and later[0]["run_id"] != stuck["run_id"], later
    assert later[0]["trigger"] == "due" and float(later[0]["scheduled_for"]) == frozen
    assert float(repo.get_job(job["job_id"])["next_run_at"]) > frozen
    assert any(row.root_task_id == later[0]["run_id"] for row in agent.conversation_store.wakes.pending())
    history, _errors = repo.history(job_id=job["job_id"])
    assert [row["run_id"] for row in history].count(stuck["run_id"]) == 1  # 从未重做
    assert len(_notices(agent, job)) == 1

    channel = "tui" if owner == "tui-local-main" else "feishu"
    decided = settle_monitor_occurrence(agent, repo, repo.get_job(job["job_id"]), "not_done", None, channel=channel)
    assert decided["ok"] is True and decided["decision"] == "confirm_not_done", decided
    assert all(item["decision"] for item in repo.get_job(job["job_id"])["attention"]["uncertain"])


# LLM: 重叠安全：旧 runner 可证明仍存活时，本次到上限的重试只扣留一次（原停止路径再发一次停止），下一次到上限的重试仍存活
#   也结清（存活 PID 记进回执供后台继续清理），提醒仍只一条，作业不因一轮无限冻结。
@pytest.mark.parametrize("owner", OWNERS)
def test_provably_alive_runner_is_held_once_then_settled_with_quarantine_facts(tmp_path, owner, monkeypatch, caplog):
    agent, repo, job, stuck, child = _stuck_round(tmp_path, owner, alive=True)
    tick = _ticker(agent, monkeypatch)
    frozen = float(job["next_run_at"])
    calls = []
    original = agent.scheduler_service.cancel_settlement_handler

    def spy(run, **facts):
        result = original(run, **facts)
        calls.append((facts["held"], result.get("held", False), result.get("settled", False), result["reason_code"]))
        return result

    agent.scheduler_service.cancel_settlement_handler = spy
    with caplog.at_level("WARNING", logger=dispatch.__name__):
        tick(now=frozen - 30, steps=10)
    assert calls[0] == (False, True, False, "CHILD_RUNNER_STILL_ALIVE"), calls
    assert calls[1][0] is True and calls[1][2] is True, calls
    assert any("SCHEDULER_CANCEL_SELF_HEAL_HELD" in row.getMessage() for row in caplog.records)
    history, _errors = repo.history(job_id=job["job_id"])
    terminal = next(row for row in history if row["run_id"] == stuck["run_id"])
    receipt = terminal["cancel_cleanup_settlement"]
    assert terminal["status"] == "unknown" and receipt["held_reason_code"] == "CHILD_RUNNER_STILL_ALIVE"
    assert receipt["alive_pids"] == [os.getpid()] and receipt["child_run_id"] == child.id
    assert len(_notices(agent, job)) == 1
    tick(now=frozen + 5, steps=8)
    assert [row["trigger"] for row in _job_runs(repo, job["job_id"])] == ["due"]


@pytest.mark.parametrize("owner", OWNERS)
def test_held_round_keeps_retrying_cleanup_after_schedule_advances(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        stale_scheduler_cancellations,
    )

    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as runner:
        try:
            agent, repo, job, stuck, child = _stuck_round(tmp_path, owner, runner_pid=runner.pid)
            run_id = stuck["run_id"]
            tick = _ticker(agent, monkeypatch)
            frozen = float(job["next_run_at"])
            tick(now=frozen - 30, steps=10)
            assert repo.get_active_run(run_id) is None and runner.poll() is None

            retries = []
            original = agent.scheduler_service.cancellation_handler

            def observe_retry(run):
                result = original(run)
                if run["run_id"] == run_id:
                    retries.append(result)
                return result

            agent.scheduler_service.cancellation_handler = observe_retry
            tick(now=frozen + 5, steps=8)
            assert [row["trigger"] for row in _job_runs(repo, job["job_id"])] == ["due"]
            quarantine = stale_scheduler_cancellations(agent, older_than_seconds=0, apply=False)
            assert retries and _child_failures(retries[-1])
            assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == [run_id]
            assert [(row["run_id"], row["reason_code"], row["alive_pids"]) for row in quarantine] == [
                (run_id, "CHILD_RUNNER_STILL_ALIVE", [runner.pid])]
        finally:
            runner.stdin.close()
            runner.wait(timeout=10)

    def complete_session(task):
        task.attributes["runner_session"].update(status="completed", ended_at=time.time())

    agent.subagents.mutate(child.id, complete_session)
    tick(now=frozen + 5, steps=8)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []
    assert "orphan_stop_pending" not in agent.subagents.load(child.id).attributes
    history, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(row["run_id"], row["status"]) for row in history] == [(run_id, "unknown")]
    assert len(_notices(agent, job)) == 1


@pytest.mark.parametrize("owner", OWNERS)
def test_slow_self_settlement_notice_is_recorded_once(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.background_delivery import flush_attention
    from agent_py_agent.agent.scheduler.repository import (
        _SCHEDULER_TICK_DEADLINE,
        _check_scheduler_write_budget,
    )

    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    clock = [1000.0]
    tick = _ticker(agent, monkeypatch, clock=clock)
    original = agent.delivery_service.deliver
    original_publish = agent.conversation_store.wakes.raise_signal
    deadlines = []
    publication_attempts = []

    def try_publish(request, **options):
        if request.get("metadata", {}).get("scheduler_attention_delivery") is True:
            publication_attempts.append(request["root_task_id"])
            if len(publication_attempts) == 1:
                clock[0] += 0.12
                _check_scheduler_write_budget(_SCHEDULER_TICK_DEADLINE.get())
        return original_publish(request, **options)

    def slow_delivery(context, envelope):
        deadlines.append(_SCHEDULER_TICK_DEADLINE.get())
        clock[0] += 0.12
        return original(context, envelope)

    monkeypatch.setattr(agent.conversation_store.wakes, "raise_signal", try_publish)
    monkeypatch.setattr(agent.delivery_service, "deliver", slow_delivery)
    tick(now=float(job["next_run_at"]) - 30, steps=8)

    assert repo.get_active_run(stuck["run_id"]) is None
    assert len(_notices(agent, job)) == 1
    assert repo.get_job(job["job_id"])["attention"]["notices"] == []
    assert deadlines == [None]
    assert publication_attempts == [job["job_id"]] * 2
    flush_attention(agent, job["job_id"])
    assert len(agent.delivery_service.sent) == 1


@pytest.mark.parametrize("owner", OWNERS)
def test_settlement_notice_retries_after_transient_delivery_failure(tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    agent.conversation_store.wakes.mark_handled(stuck["wake_signal_id"])
    clock = [1000.0]
    tick = _ticker(agent, monkeypatch, clock=clock)
    keys = []

    if owner == "feishu-user":
        deliver = agent.delivery_service.deliver

        def fail_once(context, envelope):
            keys.append(context.idempotency_key)
            if len(keys) == 1:
                return SimpleNamespace(delivery_status="unavailable")
            return deliver(context, envelope)

        monkeypatch.setattr(agent.delivery_service, "deliver", fail_once)
    else:
        append_once = agent.conversation_store.messages.append_once

        def fail_once(request, *, dedupe_key):
            keys.append(dedupe_key)
            if len(keys) == 1:
                raise OSError("synthetic transient transcript failure")
            return append_once(request, dedupe_key=dedupe_key)

        monkeypatch.setattr(agent.conversation_store.messages, "append_once", fail_once)

    before_due = float(job["next_run_at"]) - 120
    tick(now=before_due, steps=8)
    assert repo.get_active_run(stuck["run_id"]) is None
    (pending,) = repo.get_job(job["job_id"])["attention"]["notices"]
    assert (pending["status"], pending["attempts"]) == ("pending", 1)
    assert _notices(agent, job) == []

    clock[0] += 60
    tick(now=before_due + 60, steps=8)
    assert len(_notices(agent, job)) == 1
    assert repo.get_job(job["job_id"])["attention"]["notices"] == []
    clock[0] += 60
    tick(now=before_due + 90, steps=8)
    assert keys == [f"monitor-attention:{job['job_id']}:{pending['notice_id']}"] * 2
    assert len(_notices(agent, job)) == 1 and _job_runs(repo, job["job_id"]) == []


@pytest.mark.parametrize("owner", OWNERS)
def test_restart_recovers_settlement_committed_before_wake_publication(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.owner_wake_discovery import _has_due_scheduler_fact
    from agent_py_agent.agent.scheduler.recovery import prepare_repository

    agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner)
    clock = [1000.0]
    tick = _ticker(agent, monkeypatch, clock=clock)
    before_due = float(job["next_run_at"]) - 120
    store = agent.conversation_store
    service = agent.scheduler_service
    for _ in range(12):
        clock[0] += 3
        service.prepare_tick_slice(now=before_due, deadline=clock[0] + 30, limit=16, notify=lambda: None)
        if repo.get_active_run(stuck["run_id"]) is None:
            break

    assert repo.effect_run(stuck["run_id"])["status"] == "unknown"
    assert not any(signal.metadata.get("scheduler_attention_delivery") for signal in store.wakes.pending())
    current = repo.get_job(job["job_id"])
    (pending,) = current["attention"]["notices"]
    assert (pending["status"], pending["attempts"]) == ("pending", 0)
    repo.pause_job(job["job_id"], expected_version=current["version"])

    assert _has_due_scheduler_fact(agent.home_paths.owner_home_dir)
    service._tick_progress = prepare_repository(repo, store, now=before_due)
    tick(now=before_due + 60, steps=8)
    assert len(_notices(agent, job)) == 1
    assert repo.get_job(job["job_id"])["attention"]["notices"] == []
    clock[0] += 60
    tick(now=before_due + 120, steps=8)
    assert len(_notices(agent, job)) == 1
    assert not any(signal.metadata.get("scheduler_attention_delivery") for signal in store.wakes.pending())
    assert not _has_due_scheduler_fact(agent.home_paths.owner_home_dir)
    history, errors = repo.history(job_id=job["job_id"])
    assert not errors and [(row["run_id"], row["status"]) for row in history] == [(stuck["run_id"], "unknown")]


@pytest.mark.parametrize("owner", OWNERS)
def test_replaying_settlement_after_notice_writeback_error_delivers_once(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.adapter import feishu
    from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
    from agent_py_agent.agent.delivery import DeliveryService, build_default_channel_registry
    from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError

    agent, repo, job, _stuck, _child_task = _stuck_round(tmp_path, owner)
    sent = []
    if owner == "feishu-user":
        adapter = feishu.FeishuAdapter({"feishu_session_lock_enabled": False})
        monkeypatch.setattr(adapter, "_get_tenant_access_token", lambda: "synthetic-only")

        def send(_method, _path, body, _token):
            sent.append(body["uuid"])
            return {"code": 0, "data": {"message_id": "om_notice"}}

        monkeypatch.setattr(feishu, "_feishu_msg_api_with_retry", send)
        registry = build_default_channel_registry(agent.config)
        registry.register_adapter("feishu", adapter, capabilities=registry.capabilities_for("feishu"))
        agent.delivery_service = DeliveryService(registry)

    clock = [1000.0]
    _ticker(agent, monkeypatch, clock=clock)
    before_due = float(job["next_run_at"]) - 120
    service, store = agent.scheduler_service, agent.conversation_store
    for _ in range(8):
        clock[0] += 3
        service.prepare_tick_slice(now=before_due, deadline=clock[0] + 30, limit=16, notify=lambda: None)
        wakes = [signal for signal in store.wakes.pending() if signal.metadata.get("scheduler_attention_delivery")]
        if wakes:
            break
    (wake,) = wakes
    worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})

    def fail_writeback(*_args):
        raise SchedulerStoreBusyError("synthetic notice writeback contention")

    with monkeypatch.context() as blocked:
        blocked.setattr(repo, "update_job_attention", fail_writeback)
        assert worker.tick_thread(wake.thread_id, now=before_due) == []

    delivered = list(sent) if owner == "feishu-user" else _notices(agent, job)
    assert len(delivered) == 1 and store.wakes.pending_one(wake.wake_signal_id) is not None
    assert repo.get_job(job["job_id"])["attention"]["notices"][0]["status"] == "pending"
    assert worker.tick_thread(wake.thread_id, now=before_due + 60) == []
    assert repo.get_job(job["job_id"])["attention"]["notices"] == []
    assert store.wakes.pending_one(wake.wake_signal_id) is None
    assert (sent if owner == "feishu-user" else _notices(agent, job)) == delivered


@pytest.mark.parametrize("owner", OWNERS)
def test_archived_held_round_cleans_up_after_runner_exits_without_closing_session(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        stale_scheduler_cancellations,
    )

    with subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as runner:
        try:
            agent, repo, job, stuck, child = _stuck_round(tmp_path, owner, runner_pid=runner.pid)
            run_id = stuck["run_id"]
            tick = _ticker(agent, monkeypatch)
            frozen = float(job["next_run_at"])
            tick(now=frozen - 30, steps=10)
            assert repo.get_active_run(run_id) is None and runner.poll() is None
            assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == [run_id]
            terminal = repo.effect_run(run_id)
            assert terminal["cancel_cleanup_settlement"]["held_reason_code"] == "CHILD_RUNNER_STILL_ALIVE"
        finally:
            runner.stdin.close()
            runner.wait(timeout=10)

    assert agent.subagents.load(child.id).attributes["runner_session"]["status"] == "running"
    (item,) = stale_scheduler_cancellations(agent, older_than_seconds=0, apply=False)
    assert item["eligible"] and item["reason_code"] == "CANCEL_CLEANUP_SETTLEABLE", item
    tick(now=frozen + 5, steps=10)
    assert repo.get_job(job["job_id"])["cancel_pending_run_ids"] == []
    assert repo.effect_run(run_id) == terminal
    assert len(_notices(agent, job)) == 1
    (later,) = _job_runs(repo, job["job_id"])
    assert later["run_id"] != run_id and later["trigger"] == "due"


@pytest.mark.parametrize("owner", OWNERS)
def test_runtime_backed_unknown_parent_reconciles_its_blocked_child(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        inspect_parent_terminal,
        reconcile_capability_page,
    )
    from agent_py_agent.agent.scheduler import repository
    from agent_py_agent.tests.test_fw41_w2_capability_and_idle_approvals import _make_blocked_run

    agent, repo, job = _case(tmp_path, owner)
    run = repo.reserve_manual_run(job["job_id"])
    now = run["dispatch_after"]
    agent.scheduler_service.enqueue_ready_runs(now=now)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    claim = agent.scheduler_service.claim_wake(signal, lease_seconds=1, now=now).claim
    repo.mark_run_running(claim.run_id, claim.claim_id, now=now)

    runtime = agent.subagents.runtime_db
    main = runtime.record_run_creation(owner_id=agent.home_paths.owner_id, conversation_task_id=claim.run_id,
                                       thread_id=claim.run["thread_id"], run_id=claim.run_id, role="main")
    orphan, request_id = _make_blocked_run(agent, parent_id=claim.run_id, root_id=claim.run_id, depth=1)
    child = runtime.agent_run_for_run_id(orphan.id)
    assert (child["task_run_id"], child["parent_agent_run_id"], child["status"]) == (
        main["task_run_id"], main["agent_run_id"], "created")

    monkeypatch.setattr(repository, "_process_state", lambda _pid: "dead")
    assert repo.recover_interrupted_executions(now=now + 2) == [claim.run_id]
    assert repo.effect_run(claim.run_id)["status"] == "unknown"
    proof = inspect_parent_terminal(agent, claim.run_id)
    assert not proof["eligible"] and proof["reason_code"] == "ROOT_ACTIVE", proof
    runtime.settle_agent_run(agent_run_id=main["agent_run_id"], attempt_id=main["attempt_id"], status="cancelled")
    proof = inspect_parent_terminal(agent, claim.run_id)
    assert not proof["eligible"] and proof["reason_code"] == "DURABLE_TASK_ACTIVE", proof

    agent.conversation_store.tasks.update_status({"task_id": claim.run_id, "status": "cancelled"})
    proof = inspect_parent_terminal(agent, claim.run_id)
    assert proof["eligible"] and proof["proof_source"] == "runtime_db+scheduler.effect_run", proof
    result = reconcile_capability_page(agent, run_ids=(orphan.id,), limit=1, apply=True)
    assert result["items"][0]["repaired"], result
    request = agent.subagents.load(orphan.id).capability_requests[0]
    assert (request.id, request.status) == (request_id, "CLOSED")


def _publish_legacy_attention(store, thread_id, run_id):
    return store.wakes.raise_signal({
        "thread_id": thread_id, "root_task_id": run_id, "reason": "scheduled_job_due", "urgency": "normal",
        "dedupe_key": f"scheduler-attention:{run_id}", "metadata": {"scheduler_attention_delivery": True},
    })


@pytest.mark.parametrize("owner", OWNERS)
def test_attention_wake_repository_error_defers_without_aborting_siblings(tmp_path, owner, monkeypatch, caplog):
    from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler
    from agent_py_agent.agent.scheduler.repository import SchedulerStoreBusyError

    agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    signal = _publish_legacy_attention(store, job["thread_id"], "srun_busy")
    sibling = _publish_legacy_attention(store, job["thread_id"], "srun_sibling")
    current = time.time()
    calls = []

    def read(run_id, *, require_readable=False):
        assert require_readable
        calls.append(run_id)
        if run_id == signal.root_task_id:
            raise SchedulerStoreBusyError("synthetic store contention")
        return {"thread_id": sibling.thread_id, "status": "done"}

    monkeypatch.setattr(repo, "effect_run", read)
    scheduler = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    assert scheduler.tick_thread(signal.thread_id, now=current) == []
    assert [row.wake_signal_id for row in store.wakes.pending()] == [signal.wake_signal_id]
    retry_at = scheduler._wake_retry_after[signal.wake_signal_id]
    assert retry_at > current
    assert scheduler.tick_thread(signal.thread_id, now=current) == []
    assert calls.count(signal.root_task_id) == 1
    assert scheduler.tick_thread(signal.thread_id, now=retry_at) == []
    assert calls.count(signal.root_task_id) == 2
    diagnostics = [record for record in caplog.records if signal.wake_signal_id in record.getMessage()]
    assert len(diagnostics) == 1


@pytest.mark.parametrize("owner", OWNERS)
def test_attention_wake_retires_when_its_run_is_missing(tmp_path, owner):
    from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler

    agent, repo, job = _case(tmp_path, owner)
    store = agent.conversation_store
    signal = _publish_legacy_attention(store, job["thread_id"], "srun_missing")
    assert repo.effect_run(signal.root_task_id) is None
    scheduler = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    assert scheduler.tick_thread(signal.thread_id, now=time.time()) == []
    assert store.wakes.pending() == []
    assert signal.wake_signal_id not in scheduler._wake_retry_after
    assert _notices(agent, job) == []


@pytest.mark.parametrize("owner", OWNERS)
def test_self_settled_unknown_parent_reconciles_orphaned_capability_request(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import (
        inspect_parent_terminal,
        reconcile_capability_page,
    )
    from agent_py_agent.tests.test_fw41_w2_capability_and_idle_approvals import _make_blocked_run

    # 子代理必须在原轮仍活动时创建。仅模拟该子代理已撤权后的取消投影写失败，保留待对账的旧申请。
    pending, missed = [], []
    close = cancellation._close_projection

    def admit(agent, run_id):
        pending.append(_make_blocked_run(agent, parent_id=run_id, root_id=run_id, depth=1))

    def write_projection(agent, request, authority, **kwargs):
        if pending and request.task.id == pending[0][0].id:
            missed.append(request.task.id)
            raise OSError("synthetic cancellation projection write failure")
        return close(agent, request, authority, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(cancellation, "_close_projection", write_projection)
        agent, repo, job, stuck, _child_task = _stuck_round(tmp_path, owner, before_cancel=admit)
        run_id = stuck["run_id"]
        tick = _ticker(agent, patch)
        tick(now=float(job["next_run_at"]) - 30, steps=8)
    assert repo.get_active_run(run_id) is None and repo.effect_run(run_id)["status"] == "unknown"
    ((orphan, request_id),) = pending
    assert missed and agent.subagents.load(orphan.id).capability_requests[0].status == "OPEN"

    proof = inspect_parent_terminal(agent, run_id)
    assert proof["eligible"] and proof["proof_source"] == "scheduler.effect_run", proof
    result = reconcile_capability_page(agent, run_ids=(orphan.id,), limit=1, apply=True)
    assert result["items"][0]["repaired"], result
    request = agent.subagents.load(orphan.id).capability_requests[0]
    assert (request.id, request.status) == (request_id, "CLOSED")


@pytest.mark.parametrize("owner", OWNERS)
def test_dead_runner_history_proves_parent_terminal_once_task_is_closed(tmp_path, owner, monkeypatch):
    from agent_py_agent.agent.conversation.runtime_reconciliation import inspect_parent_terminal
    from agent_py_agent.agent.scheduler import repository

    agent, repo, job = _case(tmp_path, owner)
    run = repo.reserve_manual_run(job["job_id"])
    now = run["dispatch_after"]
    agent.scheduler_service.enqueue_ready_runs(now=now)
    signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
    claim = agent.scheduler_service.claim_wake(signal, lease_seconds=1, now=now).claim
    assert claim is not None
    repo.mark_run_running(claim.run_id, claim.claim_id, now=now)
    # 执行账在这一轮开工之后换成了新的，证明不了它没做过事：结果只能算未知。会话和任务也在这个库里，只清掉执行账。
    with closing(sqlite3.connect(agent.subagents.runtime_db.db_path)) as conn, conn:
        for table in ("agent_attempts", "agent_runs", "task_runs"):
            conn.execute(f"DELETE FROM {table}")
        conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('records_since',?)", (str(now + 1),))
    monkeypatch.setattr(repository, "_process_state", lambda _pid: "dead")
    assert repo.recover_interrupted_executions(now=now + 2) == [claim.run_id]
    terminal = repo.effect_run(claim.run_id)
    assert (terminal["status"], terminal["error_code"]) == ("unknown", "SCHEDULER_RUNNER_DIED")

    active = inspect_parent_terminal(agent, claim.run_id)
    agent.conversation_store.tasks.update_status({"task_id": claim.run_id, "status": "cancelled"})
    proof = inspect_parent_terminal(agent, claim.run_id)
    assert proof["eligible"] and proof["proof_source"] == "scheduler.effect_run", proof
    assert not active["eligible"] and active["reason_code"] == "DURABLE_TASK_ACTIVE", active


# 函数用途: 按原参数重建一个替换计划（生产里管理员绕开卡住轮次的做法），返回新 job。
def _recreate(agent, repo, owner, job):
    from agent_py_agent.agent.scheduler.tool import ScheduleTool

    before = {row["job_id"] for row in repo.list_jobs()[0]}
    if owner == "tui-local-main":
        agent._current_run_params = RunParams(request_id="local-recreate", task_attributes={
            "conversation_thread_id": job.get("source_thread_id") or job["thread_id"]})
        result = ScheduleTool(agent).execute({"action": "create", "description": "合成监控说明", "name": "本机监控",
                                              "prompt": "合成", "schedule_kind": "every", "every_seconds": 600})
        assert result.ok, result.output
    else:
        _job(agent, "ou_st_user", "飞书私聊监控")
    (created,) = [row for row in repo.list_jobs()[0] if row["job_id"] not in before]
    return created


# LLM: 生产后续（job51）：管理员删掉旧计划、按原参数重建；旧轮次仍停在 waiting，计划已删、进程已不在，聊天里没有出口。
#   同一上限内由调度结清：终态 unknown、不重做；已删监控没有可提醒、可裁决的对象，所以不发任何提醒，事实只留在终态历史与
#   结清回执（隔离清单）；替换它的新计划不被唤醒、不被改动。
@pytest.mark.parametrize("owner", OWNERS)
def test_deleted_and_replaced_job_round_self_settles_silently_without_touching_the_replacement(
        tmp_path, owner, monkeypatch):
    agent, repo, job, stuck, child = _stuck_round(tmp_path, owner)
    current = repo.get_job(job["job_id"])
    repo.delete_job(job["job_id"], expected_version=current["version"])
    facts = cancel_scheduled_task(agent, repo, repo.get_active_run(stuck["run_id"]))
    assert facts["status"] == "cancel_requested" and _child_failures(facts), facts
    replacement = _recreate(agent, repo, owner, job)
    assert replacement["job_id"] != job["job_id"]
    wakes_before = sorted(row.wake_signal_id for row in agent.conversation_store.wakes.pending())
    tick = _ticker(agent, monkeypatch)
    tick(now=float(replacement["next_run_at"]) - 30, steps=8)

    assert repo.get_active_run(stuck["run_id"]) is None
    assert all(row["run_id"] != stuck["run_id"] for row in repo.pending_cancellation_runs())
    history, errors = repo.history(job_id=job["job_id"])
    rows = [row for row in history if row["run_id"] == stuck["run_id"]]
    assert not errors and len(rows) == 1, history
    terminal = rows[0]
    assert terminal["status"] == "unknown" and terminal["error_code"] == CANCEL_UNCONFIRMED, terminal
    receipt = terminal["cancel_cleanup_settlement"]
    assert receipt["schema"] == "scheduler-cancel-self-heal.v1" and receipt["unknown_runner_run_ids"] == [child.id]
    tomb = repo.get_job(job["job_id"], include_deleted=True)
    assert tomb["status"] == "deleted" and tomb["cancel_pending_run_ids"] == []
    assert not (tomb.get("attention") or {}).get("notices") and not (tomb.get("attention") or {}).get("uncertain")
    assert _notices(agent, job) == [] and agent.delivery_service.sent == []
    assert repo.get_job(replacement["job_id"]) == replacement
    assert _job_runs(repo, replacement["job_id"]) == []
    assert sorted(row.wake_signal_id for row in agent.conversation_store.wakes.pending()) == wakes_before
    assert [row["run_id"] for row in repo.history(job_id=replacement["job_id"])[0]] == []


def _governance(agent, arguments):
    return agent.tools.tools["runtime_governance"].execute(arguments)


def _admin_chat_run_params(agent, entry):
    actor = None
    if entry in {"bound_admin_feishu", "unbound_feishu"}:
        owner = agent.home_paths.owner_id
        thread = agent.conversation_store.threads.get_or_create({
            "owner_id": owner, "owner_home": str(agent.home_paths.owner_home_dir), "canonical_user_id": owner,
            "channel": "feishu", "channel_user_id": "administrator", "channel_conversation_id": "private-chat"})
        if entry == "bound_admin_feishu":
            assert bind_admin_channel_identity(agent.home_paths.root, "feishu", "administrator")
        actor = HostChannelActor(owner, thread.thread_id, "entry-request", "feishu", "private-chat", "administrator")
    return RunParams(host_foreground_interactive=entry != "not_foreground", host_channel_actor=actor)


# LLM: 管理员对话出口：settle_stale_attempts 与宿主 runtime-stale-attempts --settle 走同一 settle_runtime_stale_attempts，
#   只对本机管理员前台（本机 TUI 或当前绑定的管理员飞书私聊）且 admin_authorized=true 生效；其余一律拒绝且不改任何记录。
@pytest.mark.parametrize("entry,admits", [
    ("tui", True), ("bound_admin_feishu", True), ("unbound_feishu", False), ("not_foreground", False),
    ("missing_admin_authorized", False), ("other_owner", False),
])
def test_admin_chat_settle_action_is_gated_and_reuses_the_host_settlement(tmp_path, monkeypatch, entry, admits):
    from agent_py_agent.agent.conversation import runtime_reconciliation
    from agent_py_agent.agent.user_space.approval_mode import execute_approval_mode_operation

    agent, repo, _job_row, stuck, _child_task = _stuck_round(tmp_path, "tui-local-main")
    execute_approval_mode_operation(agent.home_paths, "set", "full-access")
    agent._current_run_params = _admin_chat_run_params(agent, entry)
    seen = []
    real = runtime_reconciliation.settle_runtime_stale_attempts

    def spy(target, *, days):
        seen.append((target, days))
        return real(target, days=days)

    monkeypatch.setattr(runtime_reconciliation, "settle_runtime_stale_attempts", spy)
    arguments = {"action": "settle_stale_attempts", "older_than_days": 0}
    if entry != "missing_admin_authorized":
        arguments["admin_authorized"] = True
    if entry == "other_owner":
        arguments["owner_id"] = "providers/feishu/users/ou_other"
    outcome = _governance(agent, arguments)
    if not admits:
        assert not outcome.ok and seen == [], (outcome.error_code, outcome.output)
        assert repo.get_active_run(stuck["run_id"])["status"] == "waiting"
        return
    assert outcome.ok, (outcome.error_code, outcome.output)
    assert seen == [(agent, 0)]
    report = json.loads(outcome.output)
    item = next(row for row in report["scheduler_cancellations"] if row["run_id"] == stuck["run_id"])
    assert item["settled"] is True and item["settlement"]["admin_authorized"] is True, item
    assert repo.get_active_run(stuck["run_id"]) is None


@pytest.mark.parametrize("entry", ("tui", "bound_admin_feishu"))
@pytest.mark.parametrize(("field", "value"), [("run_ids", ["unrelated-run"]), ("limit", 1), ("cursor", ""),
                                             ("wake_signal_ids", ["unrelated-wake"])])
def test_admin_stale_settlement_refuses_unsupported_filters(tmp_path, entry, field, value):
    agent, repo, _job_row, stuck, _child_task = _stuck_round(tmp_path, "tui-local-main")
    agent._current_run_params = _admin_chat_run_params(agent, entry)

    outcome = _governance(agent, {"action": "settle_stale_attempts", "admin_authorized": True,
                                  "older_than_days": 0, field: value})

    assert not outcome.ok and outcome.error_code == "TOOL_INVALID_ARGUMENTS", outcome.output
    assert outcome.effect_outcome == "not_started" and field in json.loads(outcome.output)["error"]
    assert repo.get_active_run(stuck["run_id"]) == stuck


@pytest.mark.parametrize("entry", ("tui", "bound_admin_feishu"))
@pytest.mark.parametrize("action", ("settle_stale_attempts", "reconcile_apply"))
def test_admin_stale_settlement_reports_sqlite_error_after_committed_changes(tmp_path, entry, action, monkeypatch):
    agent, repo, _job_row, stuck, _child_task = _stuck_round(tmp_path, "tui-local-main")
    agent._current_run_params = _admin_chat_run_params(agent, entry)
    runtime = agent.subagents.runtime_db

    def fail_remaining_read():
        assert repo.get_active_run(stuck["run_id"]) is None
        with closing(sqlite3.connect(runtime.db_path)) as writer, closing(sqlite3.connect(runtime.db_path, timeout=0)) as blocked:
            writer.execute("BEGIN IMMEDIATE")
            blocked.execute("BEGIN IMMEDIATE")

    monkeypatch.setattr(runtime, "unidentified_stale_attempts", fail_remaining_read)
    outcome = _governance(agent, {"action": action, "admin_authorized": True, "older_than_days": 0})

    assert not outcome.ok and outcome.error_code == "TOOL_PERSISTENCE_FAILED", outcome.output
    assert outcome.effect_outcome == "unknown"
    report = json.loads(outcome.output)
    assert report["error_type"] == "OperationalError" and "database is locked" in report["error"]
    assert report["error_details"]["sqlite_errorname"] == "SQLITE_BUSY"
    assert "reconcile_preview" in report["next_action"]


# LLM: 普通飞书用户的 owner 拿不到这个动作：没有管理员身份时，工具在任何读写之前拒绝。
def test_ordinary_feishu_user_cannot_reach_the_admin_settle_action(tmp_path):
    agent, repo, _job_row, stuck, _child_task = _stuck_round(tmp_path, "feishu-user")
    agent._current_run_params = RunParams(host_foreground_interactive=True)
    handler = agent.tools.tools.get("runtime_governance")
    if handler is not None:
        outcome = handler.execute({"action": "settle_stale_attempts", "admin_authorized": True, "older_than_days": 0})
        assert not outcome.ok and outcome.error_code == "ADMIN_CONTROL_DENIED", (outcome.error_code, outcome.output)
    assert repo.get_active_run(stuck["run_id"])["status"] == "waiting"


# LLM: 模型/用户可见的指引不得让 IM 或 TUI 用户去终端执行 my-agent 命令：停止告警的下一步、治理工具说明与沙箱提示。
def test_guidance_for_stuck_rounds_never_tells_anyone_to_run_a_cli():
    from agent_py_agent.agent.tooling.runtime_governance_tool import RuntimeGovernanceTool
    from agent_py_agent.cli.host_state_guard import _tool_hint

    assert "my-agent " not in cancellation._ADMIN_SETTLE_NEXT_ACTION
    assert "settle_stale_attempts" in cancellation._ADMIN_SETTLE_NEXT_ACTION
    spec = RuntimeGovernanceTool.model_spec
    text = json.dumps({"description": spec.description, "schema": spec.input_schema,
                       "use_cases": spec.hints.use_cases, "examples": spec.hints.examples}, ensure_ascii=False)
    assert "settle_stale_attempts" in text and "my-agent " not in text and "runtime-stale-attempts" not in text
    assert _tool_hint(["runtime-stale-attempts", "--settle"]) == (
        'runtime_governance {"action":"settle_stale_attempts","admin_authorized":true}')
    # 网关重启冲突/取消回执的下一步指向 gateway_status 工具，不让人去终端跑 my-agent gateway status。
    import ast
    import inspect

    from agent_py_agent.agent.gateway_parts import restart_service

    texts = [node.value for node in ast.walk(ast.parse(inspect.getsource(restart_service)))
             if isinstance(node, ast.Constant) and isinstance(node.value, str) and "next_step" in node.value
             or isinstance(node, ast.Constant) and isinstance(node.value, str) and "在位请求进度" in node.value]
    assert texts and all("my-agent " not in text for text in texts) and any("gateway_status" in text for text in texts)


# LLM: 结清是 dangerous 写动作：沿工具原审批（always + dangerous），已核验的前台全权限主代理之外都要逐次批准。
def test_admin_settle_action_resolves_dangerous_and_requires_approval():
    from agent_py_agent.agent.tooling.runtime_governance_tool import WRITES, RuntimeGovernanceTool

    policy = RuntimeGovernanceTool.runtime_policy
    mapped = dict(dict(policy.effect_resolver.by_parameter).get("action", ()))
    assert "settle_stale_attempts" in WRITES
    assert mapped.get("settle_stale_attempts", policy.effect_resolver.default_effect) == "dangerous"
    assert "dangerous" in policy.approval_policy.always_effects
