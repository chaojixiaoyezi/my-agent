"""大历史投影停止回填时，预约、开工和提交只依赖本轮生成后的规范历史。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.scheduler import repository
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage
from agent_py_agent.tests.test_scheduler_online_due import _register
from agent_py_agent.tests.test_scheduler_online_due import interval as interval
from agent_py_agent.tests.test_scheduler_overdue_progress import _advance, _history
from agent_py_agent.tests.test_scheduler_prepare_progress import due_job as due_job


@pytest.fixture
def rebuilding(interval, monkeypatch):
    service, target = interval
    repo = service.repository
    clock = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: clock)
    _history(repo, target, True)
    repo._history_index.backfill(max_rows=1)
    assert not repo._history_index.checkpoint().complete

    def pending(*, deadline=None):
        return {"complete": False}

    monkeypatch.setattr(repo, "_advance_history_index_slice", pending)
    remove = _register(repo, 3043, monkeypatch)
    try:
        yield service, target
    finally:
        remove()


@pytest.mark.parametrize("prior", ["none", "other_lane"])
def test_new_due_runs_start_and_finish_during_rebuild(rebuilding, monkeypatch, prior):
    service, target = rebuilding
    repo = service.repository
    if prior == "other_lane":
        peer, _ = repo.create_job(repository.SchedulerJobCreateRequest(
            name="旧预约", thread_id=target["thread_id"], prompt="旧会话合成任务",
            schedule={"kind": "every", "anchor_at": 980, "every_seconds": 600, "timezone": "UTC"}, now=920))
        previous, = repo.reserve_due_runs(now=980)
        assert previous["job_id"] == peer["job_id"]
    scan = repository._history_membership_fallback
    scans = []

    def observe(path, keys, **kwargs):
        scans.append((path.stat().st_size - kwargs.get("start", 0), kwargs.get("max_bytes")))
        return scan(path, keys, **kwargs)

    monkeypatch.setattr(repository, "_history_membership_fallback", observe)
    # 网关 3043 才开，1000 起到点的几轮没人跑：合成一轮补上，之后照原来的钟点走。
    for slot, due in ((3040, 1000), (3160, 3160), (3280, 3280)):
        _advance(service, slot + 3)
        ready = [w for w in service.conversation_store.wakes.pending()
                 if w.metadata.get("scheduler_job_id") == target["job_id"]]
        assert len(ready) == 1
        wake, = ready
        claimed = service.claim_wake(wake, now=slot + 4)
        assert claimed.status == "claimed", claimed.reason_code
        claim = claimed.claim
        assert claim.run["scheduled_for"] == due
        repo.mark_run_running(claim.run_id, claim.claim_id, now=slot + 5)
        repo.finish_run(claim.run_id, claim.claim_id, repository.SchedulerRunFinish(status="done", now=slot + 6))
        service.conversation_store.wakes.mark_handled(wake.wake_signal_id, now=slot + 7)
        assert not repo._history_index.checkpoint().complete
    assert repo.get_job(target["job_id"])["run_count"] == 3
    assert all(size <= repository._TICK_HISTORY_TAIL_MAX_BYTES and limit for size, limit in scans)


@pytest.mark.parametrize("change", ["receipt", "replacement", "truncated", "large_append"])
def test_fresh_reservation_does_not_authorize_replay(rebuilding, change):
    service, target = rebuilding
    repo = service.repository
    deadline = time.monotonic() + 1
    with repository.scheduler_tick_deadline(deadline):
        after = None
        for _ in range(12):
            page = SchedulerTickPage(deadline, 16, after)
            result = repo.reserve_due_runs(now=3043, page=page)
            if result:
                break
            after = page.after
        queued, = result
    key = queued["run_id"]
    receipt = repository._terminal_run_payload(queued, repository.SchedulerRunFinish(
        status="done", delivery_status="sent", now=3044), now=3044)
    if change == "receipt":
        append_private_jsonl_records_unlocked(repo.history_path, [receipt])
    elif change == "replacement":
        path = repo.history_path.with_suffix(".new")
        path.write_bytes(repo.history_path.read_bytes())
        path.replace(repo.history_path)
    elif change == "truncated":
        repo.history_path.write_bytes(b"")
    else:
        _history(repo, target, True)
    _advance(service, 3045)
    assert not service.conversation_store.wakes.pending()
    active = repo.get_active_run(key)
    if change == "receipt":
        assert active is None
    else:
        assert active == queued
