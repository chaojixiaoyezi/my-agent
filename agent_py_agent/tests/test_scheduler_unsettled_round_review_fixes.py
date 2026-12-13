"""看门狗修复复核（gm-review-r5-sched）：修复只凭已提交事实，不能把已结束的一轮改坏、不能撤掉存活执行者、不能把一轮挂过一天上限。

- 任务记录损坏时血缘按坏纪元选出空集，活着的子代理不能被当成"没有执行者"；记录缺失或损坏、仍有执行者的一轮到一天上限才结清，
  且不停止仍在跑的工作。
- RuntimeDB 一次读锁忙只推迟到下次复核，不能把已 done 的一轮记成超时。
- 任务已终态但最终回执或执行者未完的一轮，过修复期限后仍等回执，到一天上限才按原映射结清（done 仍是 done）。
- 只有续租、没有开工证据的领取交回一次；保留会话执行权或执行者不明的领取。再次逾期就地按未开工失败结清。
- owner 级配额不可读整页让出；超时结清保留已记的投递回执。
TUI local/main 与飞书用户 owner 走同一调度与看门狗路径（原文件已两种 owner 都测提醒投递），这里用飞书用户 owner。
"""
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.scheduler import dispatch, watchdog
from agent_py_agent.agent.scheduler.active_run_closeout import repair_unsettled_round
from agent_py_agent.agent.scheduler.schedule import compute_next_run
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaUnavailable
from agent_py_agent.tests.test_scheduler_cancelled_subagent_cleanup_convergence import _child
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import _case, _notices
from agent_py_agent.tests.test_scheduler_unsettled_round_self_heal import (
    FEISHU,
    REPAIR_AFTER,
    _claimed,
    _one_start_notice,
    _reclaim,
    _start_timed_out,
    _terminal,
)
from agent_py_agent.tests.test_scheduler_waiting_deadlock import _claim_waiting_task

# 一轮最多占一天（watchdog.HARD_CAP_SECONDS）；用字面量，未修复的代码上本文件照常收集。
DAY = 86400


def _claim(tmp_path):
    agent, repo, job = _case(tmp_path, FEISHU)
    (claim,) = _claimed(agent, repo, [repo.get_job(job["job_id"])], float(job["next_run_at"]) + 1)
    return agent, repo, claim


# 函数用途: 开工后停在 waiting（可带第一片的回复与投递回执）。
def _waiting(tmp_path, **park):
    agent, repo, claim = _claim(tmp_path)
    repo.mark_run_running(claim.run_id, claim.claim_id)
    agent.scheduler_service.park_waiting(claim, **park)
    run = repo.get_active_run(claim.run_id)
    assert run["status"] == "waiting"
    return agent, repo, run


def _overdue(run):
    return float(run["started_at"]) + run["watchdog"]["budget_seconds"] + REPAIR_AFTER + 60


def _past_cap(run):
    return float(run["started_at"]) + DAY + 60


def _repair(agent, repo, run, now):
    return repair_unsettled_round(agent, repo.get_active_run(run["run_id"], include_clock=False), now=now)


def _break_task_record(agent, run, how):
    path = agent.conversation_store.storage.task_path(run["run_id"])
    if how == "corrupt":
        path.write_text("not-json", encoding="utf-8")
    else:
        path.unlink()


# P0-1：记录损坏时子代理血缘为空、记录缺失时仍有子代理 → 修复期限后不能按"没有执行者"超时；到一天上限按超时结清，子代理原样。
@pytest.mark.parametrize("how", ["corrupt", "missing"])
def test_live_child_holds_the_round_until_the_cap_and_is_left_running(tmp_path, how):
    agent, repo, run = _waiting(tmp_path)
    child = _child(agent, run)
    _break_task_record(agent, run, how)

    assert not _repair(agent, repo, run, _overdue(run))
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"

    assert _repair(agent, repo, run, _past_cap(run))
    row = _terminal(repo, run)
    assert row["status"] == "failed" and row["error_code"] == "SCHEDULED_TASK_TIMEOUT", row
    assert "一天" in row["error_message"], row
    assert agent.subagents.load(child.id).status == child.status


# P0-2：任务记录缺失、RuntimeDB 已关闭为 done；第一次读 RuntimeDB 锁忙只推迟，下次复核如实按 done 结清。
def test_transient_runtime_db_error_defers_and_done_stays_done(tmp_path, monkeypatch):
    agent, repo, run = _waiting(tmp_path)
    _break_task_record(agent, run, "missing")
    reads = []

    def task_runs_for_task(task_id):
        reads.append(task_id)
        if len(reads) == 1:
            raise sqlite3.OperationalError("database is locked")
        return [{"task_run_id": "tr-synthetic", "closed_at": time.time(), "status": "done"}]

    monkeypatch.setattr(agent.subagents.runtime_db, "task_runs_for_task", task_runs_for_task)
    supervision = agent.scheduler_service.round_supervision

    supervision._work([("run", run["run_id"])], _overdue(run))
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"

    supervision._work([("run", run["run_id"])], _overdue(run) + 300)
    row = _terminal(repo, run)
    assert row["status"] == "done" and not row.get("error_code"), row


# P1-1：任务已完成但最终一片的唤醒还没确认（回执未写回）→ 过修复期限也不结清；回执写回、唤醒确认后按最终回执结清。
def test_overdue_repair_waits_for_the_final_delivery(tmp_path):
    agent, repo, run = _waiting(tmp_path, response="第一片")
    store = agent.conversation_store
    wake = store.wakes.raise_signal({"thread_id": run["thread_id"], "root_task_id": run["run_id"],
                                     "reason": "subagent_runner_finished", "urgency": "normal", "now": time.time()})
    store.tasks.update_status({"task_id": run["run_id"], "status": "completed", "expected_status": "active",
                               "now": time.time()})

    assert not _repair(agent, repo, run, _overdue(run))
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"

    report = SimpleNamespace(wake_handled=True, task_id=run["run_id"], thread_id=run["thread_id"], response="最终结果",
                             delivery_status="sent", delivery_reason="", commit_kind="", message_id="",
                             route_ownership="")
    assert repo.record_waiting_delivery(report, now=time.time())
    store.wakes.mark_handled(wake.wake_signal_id, now=time.time())
    assert _repair(agent, repo, run, _overdue(run) + 300)
    row = _terminal(repo, run)
    assert (row["status"], row["response"], row["delivery_status"]) == ("done", "最终结果", "sent"), row


# P1-1 上限：最终回执一直没确认也只挂到一天上限，之后按已提交的任务终态结清（done 仍是 done）。
def test_pending_final_delivery_is_settled_as_done_at_the_cap(tmp_path):
    agent, repo, run = _waiting(tmp_path, response="第一片")
    store = agent.conversation_store
    store.wakes.raise_signal({"thread_id": run["thread_id"], "root_task_id": run["run_id"],
                              "reason": "subagent_runner_finished", "urgency": "normal", "now": time.time()})
    store.tasks.update_status({"task_id": run["run_id"], "status": "completed", "expected_status": "active",
                               "now": time.time()})

    assert _repair(agent, repo, run, _past_cap(run))
    row = _terminal(repo, run)
    assert row["status"] == "done" and row["response"] == "第一片", row


# 统一未开工规则：仅有续租不等于开工，修复期限前保留，届时只交回一次，重领换 epoch。
def test_renewing_unstarted_claim_is_redispatched_at_repair_deadline(tmp_path):
    agent, repo, claim = _claim(tmp_path)
    run = repo.get_active_run(claim.run_id)
    start = float(run["claimed_at"])
    due = start + REPAIR_AFTER
    assert repo.heartbeat_run(claim.run_id, claim.claim_id, lease_seconds=4 * REPAIR_AFTER, now=start + 1)
    assert not _repair(agent, repo, run, due - 1)
    assert repo.get_active_run(claim.run_id)["claim_id"] == claim.claim_id
    assert _repair(agent, repo, run, due)
    assert repo.get_active_run(claim.run_id)["start_redispatched_at"] == due
    _reclaim(agent, repo, run, due + 1)


# 会话执行权仍在、或执行者核不清，两种情况都不能重派。
@pytest.mark.parametrize("live", ["thread_claim", "unverifiable"])
def test_unstarted_claim_with_a_live_executor_is_not_revoked(tmp_path, monkeypatch, live):
    agent, repo, claim = _claim(tmp_path)
    run = repo.get_active_run(claim.run_id)
    now = float(run["claimed_at"]) + REPAIR_AFTER + 60
    if live == "thread_claim":
        _claim_waiting_task(monkeypatch, agent.scheduler_service, run)
    else:
        from agent_py_agent.agent.scheduler import repository

        monkeypatch.setattr(repository, "_runner_liveness", lambda row: "unverifiable")

    assert not _repair(agent, repo, run, now)
    current = repo.get_active_run(claim.run_id)
    assert (current["status"], current["claim_id"]) == ("claimed", claim.claim_id), current
    # 不收回的领取隔一个观察窗（300 秒）才再复核，维护工位不每拍重访它。
    assert watchdog.check_at(current, repo.get_job(current["job_id"]), compute_next_run) >= now + 300


# 统一未开工规则：第二次逾期在原领取上按开工超时结清，中间不回队列，同时到来的领取拿不到这一轮。
def test_second_overdue_start_timeout_never_requeues_the_round(tmp_path, monkeypatch):
    agent, repo, claim = _claim(tmp_path)
    service = agent.scheduler_service
    first = repo.get_active_run(claim.run_id)
    assert _repair(agent, repo, first, float(first["claimed_at"]) + REPAIR_AFTER + 60)
    wake = agent.conversation_store.wakes.pending_one(repo.get_active_run(claim.run_id)["wake_signal_id"])
    assert service.claim_wake(wake, now=float(first["claimed_at"]) + REPAIR_AFTER + 61).status == "claimed"
    second = repo.get_active_run(claim.run_id)
    now = float(second["claimed_at"]) + REPAIR_AFTER + 60
    racing = []
    release = repo.release_unstarted_claim

    def release_then_race(expected, **kwargs):
        released = release(expected, **kwargs)
        racing.append(service.claim_wake(wake, now=now))
        return released

    monkeypatch.setattr(repo, "release_unstarted_claim", release_then_race)
    assert _repair(agent, repo, second, now)
    assert racing and racing[0].status != "claimed", racing
    job = repo.get_job(second["job_id"])
    _start_timed_out(agent, repo, job, second)
    _one_start_notice(_notices(agent, job))


# P2-1a：owner 配额不可读是 owner 级错误：整页让给原阶段退避，不给每条运行各记一次退避。
def test_owner_quota_unavailable_yields_the_waiting_phase():
    calls = []

    def reconcile(run_id, **_options):
        calls.append(run_id)
        raise OwnerQuotaUnavailable("owner quota unreadable", reason_code="usage_unavailable")

    def waiting_page(page, *, include):
        assert include({"status": "claimed", "claim_id": "claim", "wake_signal_id": "wake", "claim_expires_at": 1})
        return ["srun_a", "srun_b"]

    service = SimpleNamespace(repository=SimpleNamespace(waiting_run_id_page=waiting_page),
                              reconcile_waiting_run=reconcile)
    retries = {}
    with pytest.raises(OwnerQuotaUnavailable):
        dispatch._reconcile_waiting_page(service, SimpleNamespace(deadline=time.monotonic() + 5), retries=retries,
                                         now=time.time())
    assert calls == ["srun_a"] and retries == {}


# P2-1b：按超时结清时保留这一轮已记的回复与投递回执。
def test_timeout_keeps_the_recorded_delivery_receipt(tmp_path):
    agent, repo, run = _waiting(tmp_path, response="第一片", delivery_status="sent", transcript_delivered=True)
    _break_task_record(agent, run, "missing")

    assert _repair(agent, repo, run, _overdue(run))
    row = _terminal(repo, run)
    assert row["error_code"] == "SCHEDULED_TASK_TIMEOUT", row
    assert (row["response"], row["delivery_status"], row.get("transcript_delivered")) == ("第一片", "sent", True), row
