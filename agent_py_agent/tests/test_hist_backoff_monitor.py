"""失败监控等待退避结束时可以空拍，同一账本中较早到点的监控仍须派发。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from unittest.mock import patch

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRunFinish,
    _terminal_misfire_run,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.support.slice_clock import module_clock
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock
from agent_py_agent.tests.test_asset_usage_store import _owners, _repository
from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls


# 函数用途: 从一次实际领取失败得到退避和过期的下次计划，旧轮以正式终态格式落盘。
def _failed_monitor(home, thread_id, count, first):
    repo = _repository(home)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="失败监控", prompt="巡检", thread_id=thread_id, now=first - 1,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": first, "timezone": "UTC"},
        policy={"failure_backoff_seconds": 900, "misfire": "coalesce"}, misfire_grace_seconds=600,
        notice_policy={"notify_on_failure": False, "notify_on_recovery": False}))
    with repo.history_path.open("a", encoding="utf-8") as out:
        out.write('{"broken":\n')
        for index in range(count - 1, 0, -1):
            due = first - index * 600
            row = _terminal_misfire_run(job, scheduled_for=due, now=due + 1)
            out.write(json.dumps(row) + "\n")
    run, = repo.reserve_due_runs(now=first)
    claim = repo.claim_run(run["run_id"], lease_seconds=60, now=first)
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=first)
    repo.finish_run(run["run_id"], claim["claim_id"], SchedulerRunFinish(status="failed", now=first + 1))
    return repo.get_job(job["job_id"])


# 函数用途: 让另一进程用真实写端增加更早的到期项，当前服务收不到进程内变更提示。
def _add_peer(home, thread_id, due):
    script = """
import sys
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
root, provider, kind, owner, thread, due = sys.argv[1:]
repo = SchedulerRepository(root, owner_provider=provider, owner_kind=kind, owner_id=owner, default_timezone="UTC")
job, _ = repo.create_job(SchedulerJobCreateRequest(
    name="独立监控", prompt="巡检", thread_id=thread, now=int(due) - 2,
    schedule={"kind": "every", "every_seconds": 600, "anchor_at": int(due), "timezone": "UTC"}))
print(job["job_id"])
"""
    return subprocess.run([sys.executable, "-B", "-c", script, str(home.owner_scheduler_dir), home.owner_provider,
                           home.owner_kind, home.owner_id, thread_id, str(due)],
                          check=True, stdout=subprocess.PIPE, text=True).stdout.strip()


# 函数用途: 走实际派发分片，历史索引由调度车道自己推进。
def _tick(service, now):
    return service.prepare_tick_slice(now=now, deadline=float("inf"), limit=16, direct_history=True)


# 函数用途: 同时核对规划判空与实际空拍，不能重开账本、枚举历史或打开数据库。
def _idle(service, now):
    with _count_owner_fs_calls(service.repository.root.parent) as calls, patch.object(os, "stat", wraps=os.stat) as stat:
        idle = service.tick_slice_idle(now=now)
        assert not _tick(service, now)
    # 两次判空各允许打开调度目录一次做防链接检查，不允许打开文件。
    assert idle and len(calls) <= 2, (idle, len(calls), stat.call_count, calls[:3])
    assert all(call == f"open:{service.repository.root}" for call in calls)
    assert stat.call_count <= 8


# 函数用途: 到期必须只唤醒指定监控，领走并完成这一轮，避免用“没有空拍”代替实际执行。
def _run_due(service, job_id, now):
    assert not service.tick_slice_idle(now=now)
    wake_id, = _tick(service, now)
    wakes = service.conversation_store.wakes
    signal, = wakes.pending()
    assert signal.wake_signal_id == wake_id and signal.metadata["scheduler_job_id"] == job_id
    result = service.claim_wake(signal, now=now)
    assert result.status == "claimed"
    claim = result.claim
    service.repository.mark_run_running(claim.run_id, claim.claim_id, now=now)
    assert service.finish(claim, status="done", now=now)
    wakes.mark_handled(wake_id, now=now)
    assert not _tick(service, now) and not wakes.pending()


@pytest.mark.usefixtures("product_clock")
@pytest.mark.parametrize("kind", ["local", "feishu"])
@pytest.mark.parametrize("count", [200, 2000])
# 函数用途: 重启和异进程写入都撤销旧证明，两次到点前最后一秒保持空拍，到点各执行一次。
def test_idle_until_the_first_effective_due_time(tmp_path, monkeypatch, kind, count):
    home = _owners(tmp_path)[kind]
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.get_or_create({
        "channel": "tui" if kind == "local" else "feishu", "channel_conversation_id": "chat",
        "channel_user_id": home.owner_id, "canonical_user_id": home.owner_id, "owner_id": home.owner_id,
        "owner_home": str(home.owner_home_dir),
    })
    now = int(time.time())
    job = _failed_monitor(home, thread.thread_id, count, now - 890)
    until = job["backoff_until"]
    assert job["next_run_at"] < now < until == now + 11
    module_clock(monkeypatch, cache_freshness, time=lambda: time.time() + cache_freshness.CACHE_TRUST_AGE_SECONDS + 1)
    service = SchedulerService(_repository(home), conversation_store=store, monitor_jitter_window_seconds=0)
    assert not _tick(service, now)
    _idle(service, now + 1)
    peer = _add_peer(home, thread.thread_id, now + 5)
    assert not service.tick_slice_idle(now=now + 3)
    assert not _tick(service, now + 3)
    _idle(service, now + 4)
    _run_due(service, peer, now + 5)
    restarted = SchedulerService(_repository(home), conversation_store=store, monitor_jitter_window_seconds=0)
    assert not _tick(restarted, now + 6)
    _idle(restarted, until - 1)
    _run_due(restarted, job["job_id"], until)
    assert restarted.repository.get_job(job["job_id"])["backoff_until"] == 0
