"""准备失败与大历史同现时，不能留下只有宿主、没有唤醒和执行者的领取。"""
from __future__ import annotations

import json
import time

import pytest

from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.tests.test_scheduler_online_due import _register
from agent_py_agent.tests.test_scheduler_online_due import interval as interval
from agent_py_agent.tests.test_scheduler_overdue_progress import _advance, _history
from agent_py_agent.tests.test_scheduler_prepare_progress import due_job as due_job


@pytest.mark.parametrize("pending", [False, True], ids=["covered", "rebuilding"])
def test_failed_preparation_leaves_no_orphan_claim(interval, pending, monkeypatch):
    service, target = interval
    repo = service.repository
    repo.quota_enforcer = OwnerQuotaEnforcer(repo.root.parent.parent, max_bytes=0)
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    _history(repo, target, pending)
    if pending:
        monkeypatch.setattr(repo, "_advance_history_index_slice", lambda **kw: {"complete": False})
    service.conversation_store.storage.thread_path(target["thread_id"]).unlink()
    remove = _register(repo, 3043, monkeypatch)
    commit = repo._write_store_unlocked

    def yield_after_claim(store, *args, **kwargs):
        result = commit(store, *args, **kwargs)
        if any(run["status"] == "claimed" for run in store["runs"].values()):
            clock[0] += 2
        return result

    monkeypatch.setattr(repo, "_write_store_unlocked", yield_after_claim)
    try:
        for now in (3043, 3163):
            _advance(service, now)
            assert not repo._store_snapshot()["runs"]
            assert not service.conversation_store.wakes.pending()
            assert repo.get_job(target["job_id"])["next_run_at"] == now + 117
        with repo.history_path.open("rb") as stream:
            last = [row for line in stream if (row := json.loads(line))["ended_at"] >= 3000]
        assert [(r["status"], r["error_code"], r["started_at"]) for r in last] == [
            ("skipped", "SCHEDULER_MISFIRE_GRACE_EXPIRED", 0),
            ("failed", "SCHEDULER_THREAD_UNAVAILABLE", 0),
            ("failed", "SCHEDULER_THREAD_UNAVAILABLE", 0),
        ]
    finally:
        remove()


def test_old_expiry_can_progress_with_repair_paused(interval, monkeypatch):
    service, target = interval
    repo = service.repository
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)
    target = repo.update_job(target["job_id"], expected_version=target["version"], now=960,
                             patch={"policy": {"queue_timeout_seconds": 10}})
    old, = repo.reserve_due_runs(now=1000)
    _history(repo, target, True)
    repo._history_index.backfill(max_rows=1)
    monkeypatch.setattr(repo, "_advance_history_index_slice", lambda **kw: {"complete": False})
    remove = _register(repo, 3043, monkeypatch)
    try:
        _advance(service, 3043, count=32)
        assert not repo._history_index.checkpoint().complete
        assert repo.get_active_run(old["run_id"]) is None
        fresh, = repo.queued_runs(now=3043)
        assert fresh["scheduled_for"] == 3040 and fresh["wake_signal_id"]
        with repo.history_path.open("rb") as stream:
            last = [row for line in stream if (row := json.loads(line))["ended_at"] >= 3000]
        assert [r["error_code"] for r in last] == ["SCHEDULER_QUEUE_EXPIRED"]
    finally:
        remove()
