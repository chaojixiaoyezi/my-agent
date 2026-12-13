"""一轮定时执行的终态没写回调度账本（运行时侧已终态、账本仍 waiting）时，owner 不能停摆，这一轮也不能永远挂着。

生产 12-12（旧版）：一条 waiting 的结清每拍都在写入前耗尽 75 ms 分片（stage=waiting SCHEDULER_TICK_BUDGET_EXHAUSTED），
owner 全部监控停了 12 小时 45 分钟，挂在同一 owner 定时任务里的看门狗一起饿死。c5 已有"同阶段连续两拍耗尽就让行"，
其它到期轮次能派发；但这一条和同页排在它后面的 waiting 永远结不清，看门狗对已终态任务也不动。这里用合成 owner 复现：
结清前读后续事实超出一个分片（假单调钟前进 0.1 秒）。修复后：这一条按自己的重试时刻退避并记异常日志，同页其它运行照常
结清；看门狗在维护工位按已提交事实收口；无终态事实且过期的如实按超时结束并提醒本人一次；领取后一直没开工的先重派一次，
再逾期就如实跳过。TUI local/main 与飞书用户 owner 走同一调度路径；提醒投递路径不同的用例两种 owner 都测。
"""
import time

import pytest

from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.active_run_closeout import SchedulerFollowUpPolicy
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import (
    OWNERS,
    _case,
    _job_runs,
    _notices,
)

FEISHU = "feishu-user"
# 修复引入的修复期限与异常日志码；用字面量，未修复的代码上本文件照常收集，按缺陷本身失败。
REPAIR_AFTER = 1800
DEFERRED = "SCHEDULER_SETTLEMENT_DEFERRED"


def _add_job(agent, template, name, anchor):
    job, _created = agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name=name, prompt=f"执行 {name}", thread_id=template["thread_id"],
        source_thread_id=template.get("source_thread_id") or template["thread_id"], creator=template.get("creator"),
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": anchor, "timezone": "UTC"},
        misfire_grace_seconds=600, skill_refs=[], source_request_id=name, now=anchor - 100))
    return agent.scheduler_repository.get_job(job["job_id"])


# 函数用途: 按生产形状预留、唤醒并领取各 job 的一轮，返回各自的领取。
def _claimed(agent, repo, jobs, due):
    service = agent.scheduler_service
    service.enqueue_ready_runs(now=due)
    runs = [run for job in jobs for run in _job_runs(repo, job["job_id"])]
    ready = max(float(run["dispatch_after"]) for run in runs)
    service.enqueue_ready_runs(now=ready)
    claims = []
    for run in runs:
        signal = next(row for row in agent.conversation_store.wakes.pending() if row.root_task_id == run["run_id"])
        for _ in range(5):
            # 同后台一样，到期索引一时繁忙（busy）时沿同一唤醒重领。
            result = service.claim_wake(signal, now=ready)
            if result.status != "busy":
                break
        assert result.status == "claimed", result
        claims.append(result.claim)
    return claims


# 函数用途: 开工后有后续工作停在 waiting。
def _park(agent, repo, claim):
    repo.mark_run_running(claim.run_id, claim.claim_id)
    agent.scheduler_service.park_waiting(claim)
    run = repo.get_active_run(claim.run_id)
    assert run["status"] == "waiting"
    return run


# 函数用途: 运行时侧已终态（任务完成），调度账本仍是 waiting：终态回写丢失。
def _lose_writeback(agent, run):
    assert agent.conversation_store.tasks.update_status(
        {"task_id": run["run_id"], "status": "done", "expected_status": "active", "now": time.time()})


def _terminal(repo, run):
    rows, errors = repo.history(job_id=run["job_id"])
    assert not errors
    (row,) = [row for row in rows if row["run_id"] == run["run_id"]]
    return row


class _Owner:
    """假单调钟驱动调度拍；被拖慢的结清读把钟推过一个 75 ms 分片。每拍等看门狗工位做完。"""

    def __init__(self, agent, monkeypatch):
        self.agent, self.clock, self.slow, self.slow_reads = agent, 1000.0, set(), []
        monkeypatch.setattr(dispatch.time, "monotonic", lambda: self.clock)
        policy = agent.scheduler_service.follow_up

        def facts(query):
            if query.task_id in self.slow:
                self.slow_reads.append(query.task_id)
                self.clock += 0.1
            return policy.facts(query)

        monkeypatch.setattr(agent.scheduler_service, "follow_up", SchedulerFollowUpPolicy(facts, policy.grace_seconds))

    def tick(self, now, *, steps):
        service = self.agent.scheduler_service
        for _ in range(steps):
            self.clock += 3
            service.prepare_tick_slice(now=now, deadline=self.clock + 30, limit=16, notify=lambda: None)
            future = getattr(service.round_supervision, "future", None)
            if future is not None:
                future.result(timeout=60)


# LLM: 复现 + 修复：结清超片的一条只按自己的重试时刻重试（不再每轮占两拍、不挡同页），异常写日志；其它到期轮次照常派发。
def test_overrunning_settlement_backs_off_alone_and_never_blocks_the_owner(tmp_path, monkeypatch, caplog):
    agent, repo, job = _case(tmp_path, FEISHU)
    job = repo.get_job(job["job_id"])
    anchor = float(job["next_run_at"])
    neighbour = _add_job(agent, job, "同页等待监控", anchor)
    others = [_add_job(agent, job, f"其它到期监控{index}", anchor + 300) for index in range(3)]
    claims = _claimed(agent, repo, [job, neighbour], anchor + 1)
    stuck, healthy = sorted((_park(agent, repo, claim) for claim in claims), key=lambda run: run["run_id"])
    _lose_writeback(agent, stuck)
    _lose_writeback(agent, healthy)
    owner = _Owner(agent, monkeypatch)
    owner.slow.add(stuck["run_id"])

    owner.tick(anchor + 360, steps=12)

    for other in others:
        (run,) = _job_runs(repo, other["job_id"])
        assert run["wake_signal_id"], run
    assert repo.get_active_run(healthy["run_id"]) is None
    assert _terminal(repo, healthy)["status"] == "done"
    assert repo.get_active_run(stuck["run_id"])["status"] == "waiting"
    # 36 秒内只按自己的重试时刻（30 秒、再 60 秒）各试一次，每次最多占一个分片。
    assert 1 <= len(owner.slow_reads) <= 2, owner.slow_reads
    assert DEFERRED in caplog.text


# LLM: 修复：拍内每次结清都超片时，看门狗在维护工位（不受分片限制）下一次复核就按已提交的任务终态如实结清。
def test_watchdog_settles_the_stuck_round_from_committed_facts(tmp_path, monkeypatch):
    agent, repo, job = _case(tmp_path, FEISHU)
    (claim,) = _claimed(agent, repo, [repo.get_job(job["job_id"])], float(job["next_run_at"]) + 1)
    stuck = _park(agent, repo, claim)
    _lose_writeback(agent, stuck)
    owner = _Owner(agent, monkeypatch)
    owner.slow.add(stuck["run_id"])
    started = float(stuck["started_at"])

    owner.tick(started + 60, steps=8)
    assert repo.get_active_run(stuck["run_id"])["status"] == "waiting"

    owner.tick(started + stuck["watchdog"]["budget_seconds"] + 1, steps=4)
    assert repo.get_active_run(stuck["run_id"]) is None
    row = _terminal(repo, stuck)
    assert row["status"] == "done" and not row.get("error_code"), row


# LLM: 修复：没有任何终态事实（任务记录损坏）、过了期限 30 分钟、也没有执行者 → 如实按超时结束，
#   经原监控提醒路径告诉本人一次（飞书走渠道、TUI 写回来源会话），不给命令，之后不再重复。
@pytest.mark.parametrize("owner_kind", OWNERS)
def test_overdue_round_without_terminal_facts_times_out_and_tells_the_owner_once(tmp_path, owner_kind, monkeypatch):
    agent, repo, job = _case(tmp_path, owner_kind)
    (claim,) = _claimed(agent, repo, [repo.get_job(job["job_id"])], float(job["next_run_at"]) + 1)
    run = _park(agent, repo, claim)
    agent.conversation_store.storage.task_path(run["run_id"]).write_text("not-json", encoding="utf-8")
    owner = _Owner(agent, monkeypatch)
    deadline = float(run["started_at"]) + run["watchdog"]["budget_seconds"]

    owner.tick(deadline + 60, steps=4)
    assert repo.get_active_run(run["run_id"])["status"] == "waiting"

    owner.tick(deadline + REPAIR_AFTER + 60, steps=6)
    assert repo.get_active_run(run["run_id"]) is None
    row = _terminal(repo, run)
    assert row["status"] == "failed" and row["error_code"] == "SCHEDULED_TASK_TIMEOUT", row
    notices = _notices(agent, job)
    assert len(notices) == 1, notices
    assert "超时" in notices[0] and "/schedule" not in notices[0] and "my-agent" not in notices[0]

    owner.tick(deadline + REPAIR_AFTER + 600, steps=6)
    assert len(_notices(agent, job)) == 1


# LLM: 修复：领取后一直没开工（RuntimeDB 侧 created）的轮次过开工期限 30 分钟先交回重派一次；重派后仍没开工就按排队过期如实跳过。
def test_claimed_round_that_never_starts_is_redispatched_once_then_skipped(tmp_path, monkeypatch):
    agent, repo, job = _case(tmp_path, FEISHU)
    (claim,) = _claimed(agent, repo, [repo.get_job(job["job_id"])], float(job["next_run_at"]) + 1)
    run = repo.get_active_run(claim.run_id)
    assert run["status"] == "claimed" and not run.get("started_at")
    owner = _Owner(agent, monkeypatch)
    claimed_at = float(run["claimed_at"])

    owner.tick(claimed_at + REPAIR_AFTER - 60, steps=4)
    assert repo.get_active_run(claim.run_id)["claim_id"] == claim.claim_id

    owner.tick(claimed_at + REPAIR_AFTER + 60, steps=4)
    released = repo.get_active_run(claim.run_id)
    assert released["status"] == "queued" and released["start_redispatched_at"], released
    wake = agent.conversation_store.wakes.pending_one(released["wake_signal_id"])
    again = agent.scheduler_service.claim_wake(wake, now=claimed_at + REPAIR_AFTER + 61).claim
    assert again is not None and again.claim_id != claim.claim_id

    reclaimed_at = float(repo.get_active_run(claim.run_id)["claimed_at"])
    owner.tick(reclaimed_at + REPAIR_AFTER + 60, steps=4)
    assert repo.get_active_run(claim.run_id) is None
    row = _terminal(repo, run)
    assert row["status"] == "skipped" and row["error_code"] == "SCHEDULER_QUEUE_EXPIRED", row
    assert agent.conversation_store.tasks.load(claim.run_id).status == "cancelled"


# LLM: 看门狗不是定时任务：owner 每个定时任务的这一轮都卡住（回写丢失且每次结清超片 / 任务记录损坏 / 领取后没开工）时，
#   它照样逐条修复，owner 随后按原周期派发下一轮。
def test_watchdog_repairs_while_every_task_of_the_owner_is_blocked(tmp_path, monkeypatch):
    agent, repo, job = _case(tmp_path, FEISHU)
    job = repo.get_job(job["job_id"])
    anchor = float(job["next_run_at"])
    jobs = [job, _add_job(agent, job, "记录损坏监控", anchor), _add_job(agent, job, "领取未开工监控", anchor)]
    finished_claim, unreadable_claim, unstarted_claim = _claimed(agent, repo, jobs, anchor + 1)
    finished = _park(agent, repo, finished_claim)
    unreadable = _park(agent, repo, unreadable_claim)
    _lose_writeback(agent, finished)
    agent.conversation_store.storage.task_path(unreadable["run_id"]).write_text("not-json", encoding="utf-8")
    owner = _Owner(agent, monkeypatch)
    owner.slow.add(finished["run_id"])
    late = anchor + 6 * 3600

    owner.tick(late, steps=8)

    assert _terminal(repo, finished)["status"] == "done"
    assert _terminal(repo, unreadable)["error_code"] == "SCHEDULED_TASK_TIMEOUT"
    redispatched = repo.get_active_run(unstarted_claim.run_id)
    assert redispatched["status"] == "queued" and redispatched["start_redispatched_at"]
    # 下一轮按原周期到期后照常预留并派发。
    owner.tick(max(float(repo.get_job(row["job_id"])["next_run_at"]) for row in jobs[:2]) + 60, steps=8)
    for settled in jobs[:2]:
        (next_round,) = _job_runs(repo, settled["job_id"])
        assert next_round["run_id"] not in (finished["run_id"], unreadable["run_id"])
        assert next_round["wake_signal_id"], next_round
