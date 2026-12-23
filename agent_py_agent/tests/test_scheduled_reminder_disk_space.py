"""磁盘空间错误只用 OSError 模拟，不外发；保留原到期信号、首次内容和不确定边界。"""
import errno
import time
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.assets import description_backfill_pass
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.monitor_attention import apply_attention
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_scheduler_quota_settle import _NoticeDelivery
from agent_py_agent.tests.test_scheduler_runtime import _Backend


@pytest.mark.parametrize("kind", ["at", "every"])
@pytest.mark.parametrize("stage", ["bind", "start"])
def test_due_disk_full_before_running_uses_the_original_wake(tmp_path, monkeypatch, kind, stage):
    now = [1_800_000_000.]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(description_backfill_pass, "backfill_settings", lambda _agent: (False, 0))
    agent = SimpleAgent(AgentConfig(enable_tools=False, memory_path="memory.jsonl", orphan_supervision_interval_seconds=0),
                        tmp_path)
    agent.backend = _Backend()
    delivery = _NoticeDelivery()
    agent.delivery_service = delivery
    store = agent.conversation_store
    th = store.threads.get_or_create({"canonical_user_id": "fixture", "channel": "feishu",
        "channel_conversation_id": "fixture-chat", "channel_user_id": "fixture-user", "now": now[0] - 60})
    spec = {"kind": kind, "timezone": "UTC"}
    if kind == "at":
        spec["at"] = datetime.fromtimestamp(now[0], timezone.utc).isoformat()
    else:
        spec.update(every_seconds=600, anchor_at=now[0])
    repo = agent.scheduler_repository
    repo.create_job(SchedulerJobCreateRequest(name="提醒甲", prompt="给我这次的提醒", thread_id=th.thread_id,
        source_task_id="", schedule=spec, misfire_grace_seconds=60, skill_refs=[],
        source_request_id="fixture-reminder", now=now[0] - 60))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=delivery)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store, "scheduler_service": agent.scheduler_service})
    start_attempts = []

    def first_write(run_id):
        start_attempts.append(run_id)
        if len(start_attempts) == 1:
            raise OSError(errno.ENOSPC, "synthetic start write")

    if stage == "start":
        original = repo.mark_run_running

        def write_start(run_id, claim_id, *, now):
            first_write(run_id)
            return original(run_id, claim_id, now=now)

        monkeypatch.setattr(repo, "mark_run_running", write_start)
    else:
        service = agent.scheduler_service
        original = service._prepare_task_link

        def write_binding(claim, *, now):
            first_write(claim.run_id)
            return original(claim, now=now)

        monkeypatch.setattr(service, "_prepare_task_link", write_binding)
    scheduler.tick(now=now[0])
    rows, errors = repo.history(limit=10)
    assert not errors and not agent.backend.prompts
    if kind == "at":
        assert rows == [] and len(store.wakes.pending(limit=0)) == 1 and not delivery.contents
    else:
        assert [(row["status"], row["error_code"]) for row in rows] == [("failed", "SCHEDULER_DISK_FULL")]
    for _ in range(2):
        now[0] += 40
        scheduler.tick(now=now[0])
    rows, errors = repo.history(limit=10)
    assert not errors and len(rows) == 1 and len(delivery.contents) == 1
    if kind == "at":
        assert rows[0]["status"] == "done" and len(agent.backend.prompts) == 1
        assert start_attempts == [rows[0]["run_id"], rows[0]["run_id"]]
        assert delivery.contents[0] == "已按计划完成。"
    else:
        assert not agent.backend.prompts and "后续轮次照常" in delivery.contents[0]
        assert "磁盘空间不足" in delivery.contents[0] and "释放" in delivery.contents[0]
        assert "UNKNOWN_ERROR" not in delivery.contents[0] and "Errno" not in delivery.contents[0]
        now[0] += 520  # 埋点之后累计正好一个原定的 600 秒周期；后续一轮实际运行，不只是文案。
        scheduler.tick(now=now[0])
        rows, errors = repo.history(limit=10)
        assert not errors and sorted(row["status"] for row in rows) == ["done", "failed"]
        assert len(agent.backend.prompts) == 1 and delivery.contents.count("已按计划完成。") == 1


@pytest.mark.parametrize("started_at", [0., 100.], ids=["notice_before_mark_running", "working"])
def test_started_delivery_is_not_reexecuted_and_one_shot_copy_is_actionable(started_at):
    from types import SimpleNamespace

    from agent_py_agent.agent.scheduler.service import SchedulerRunClaim, SchedulerService

    job = {"job_id": "job_disk", "status": "active", "name": "提醒乙", "version": 1, "schedule": {"kind": "at"}}
    claim = SchedulerRunClaim("srun_disk", "c1", {"job_id": job["job_id"], "started_at": 0})
    current = {"claim_id": "c1", "started_at": started_at, "pending_effects": {"delivery:fixture": "pending"}}
    finish = []

    def close(_claim, *, status, error_code, error_message, failure_kind, now):
        row = dict(run_id=claim.run_id, trigger="due", status=status, error_code=error_code,
                   error_message=error_message, failure_kind=failure_kind, started_at=current["started_at"])
        finish.append(row)
        return row

    repo = SimpleNamespace(get_job=lambda job_id, *, include_deleted: job,
                           get_active_run=lambda run_id, *, include_clock: current)
    service = SimpleNamespace(repository=repo, finish=close)
    row = SchedulerService.settle_disk_full(service, claim, now=101)
    assert len(finish) == 1 and (row["status"], row["error_code"]) == ("unknown", "SCHEDULER_RUN_OUTCOME_UNKNOWN")
    notice, = apply_attention(job, row, now=101.)["attention"]["notices"]
    assert notice["event"] == "uncertain" and "磁盘空间不足" in notice["text"]
    assert "不会自动重做" in notice["text"] and "释放" in notice["text"] and "后续轮次" not in notice["text"]

    failed = {**row, "status": "failed", "error_code": "SCHEDULER_DISK_FULL"}
    notice, = apply_attention(job, failed, now=101.)["attention"]["notices"]
    assert "后续轮次" not in notice["text"] and "磁盘空间不足" in notice["text"] and "释放" in notice["text"]
    assert "UNKNOWN_ERROR" not in notice["text"] and "Errno" not in notice["text"]
