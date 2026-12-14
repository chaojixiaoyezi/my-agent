"""186：到期索引只读核实撞上写者换代时，首轮领取照常进行、到期提示短停重读，不再等 30 秒租约兜底。"""

import threading
import time
from types import SimpleNamespace

import pytest
from test_scheduler_service import _create, _setup

from agent_py_agent.agent.common.keyed_heap import KeyedHeap
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex, SchedulerDueIndexError


def _failing_read(reason, retryable, operation="query", effect_outcome="started"):
    def read(*_args, **_kwargs):
        cause = ProjectionReadUnavailableError(
            f"PROJECTION_READ_UNAVAILABLE: {reason}: synthetic", reason=reason, retryable=retryable,
            effect_outcome=effect_outcome, database="due.sqlite3", operation=operation,
        )
        raise SchedulerDueIndexError("scheduler due projection read failed") from cause

    return read


def _queued_with_wake(tmp_path):
    store, thread, repository = _setup(tmp_path)
    due = repository.due_index = SchedulerDueIndex(tmp_path / "due.sqlite3")
    _create(repository, thread.thread_id, name="first round")
    run, = repository.reserve_due_runs(now=1000)
    repository.attach_wake_signal(run["run_id"], "wake-first-round")
    return repository, due, run


@pytest.mark.parametrize(("reason", "operation", "effect_outcome"), [
    ("projection_generation_changed", "query", "started"),
    ("projection_generation_changed", "open", "not_started"),
    ("sqlite_read_busy", "query", "started"),
    ("projection_read_deadline", "query", "started"),
    ("projection_read_deadline", "open", "not_started"),
])
def test_changed_projection_read_still_claims_and_publishes(tmp_path, monkeypatch, reason, operation, effect_outcome):
    repository, due, run = _queued_with_wake(tmp_path)
    monkeypatch.setattr(due, "owner_due_projection", _failing_read(reason, True, operation, effect_outcome))

    claimed = repository.claim_run(run["run_id"], lease_seconds=30, now=1001, wake_signal_id="wake-first-round")

    assert claimed is not None and claimed["status"] == "claimed" and claimed["claim_epoch"] == 1
    assert repository.get_active_run(run["run_id"])["claim_id"] == claimed["claim_id"]
    # 覆盖未知即按未覆盖：本次账本写已把领取到期发布到索引。
    published = SchedulerDueIndex.owner_due_projection(due, repository.due_owner, deadline=time.monotonic() + 1)
    assert published is not None and published[0] == claimed["claim_expires_at"] == 1031


def test_unrecoverable_projection_read_keeps_the_queued_run(tmp_path, monkeypatch):
    repository, due, run = _queued_with_wake(tmp_path)
    monkeypatch.setattr(due, "owner_due_projection", _failing_read("projection_file_missing", False))

    with pytest.raises(SchedulerDueIndexError):
        repository.claim_run(run["run_id"], lease_seconds=30, now=1001, wake_signal_id="wake-first-round")

    current = repository.get_active_run(run["run_id"])
    assert current["status"] == "queued" and not current.get("claim_id")


def _hints(next_due_at, scheduled):
    from agent_py_agent.cli import gateway_loops as loops

    owner = ("feishu", "user", "ou_synthetic_first_round")
    hints = object.__new__(loops._OwnerWakeHints)
    hints.__dict__.update(
        due_index=SimpleNamespace(next_due_at=next_due_at), _notice_lock=threading.RLock(), _closed=False,
        _closed_event=threading.Event(), _due_work_lock=threading.Lock(), _due_notice_inflight=(owner, 1),
        _armed={}, timer=SimpleNamespace(schedule=lambda key, at: scheduled.append((key, at))),
        index=SimpleNamespace(note_deadline=lambda *_args, **_kwargs: None), _warm_due=KeyedHeap(),
        _warm_latest=KeyedHeap(), _warm_at=None, _due_work_limit=8, _hint_failures=0,
    )
    return hints, owner


def test_due_notice_rereads_a_changed_projection_instead_of_waiting_for_the_lease():
    due = time.time() + 90
    reads, scheduled = [], []

    def next_due_at(owner, *, deadline=None):
        reads.append(owner)
        if len(reads) == 1:
            raise ProjectionReadUnavailableError(
                "PROJECTION_READ_UNAVAILABLE: projection_generation_changed: synthetic",
                reason="projection_generation_changed", retryable=True, effect_outcome="started", operation="query",
            )
        return due

    hints, owner = _hints(next_due_at, scheduled)
    hints._refresh_due_notice(owner, 1, 1.0)

    assert len(reads) == 2 and hints._hint_failures == 0
    assert hints._armed[(owner, "scheduler_due")] == due and ((owner, "scheduler_due"), due) in scheduled


def test_due_notice_does_not_reread_an_unrecoverable_projection():
    reads, scheduled = [], []

    def next_due_at(owner, *, deadline=None):
        reads.append(owner)
        raise ProjectionReadUnavailableError("PROJECTION_READ_UNAVAILABLE: synthetic", reason="projection_file_missing")

    hints, owner = _hints(next_due_at, scheduled)
    hints._refresh_due_notice(owner, 1, 1.0)

    assert len(reads) == 1 and hints._hint_failures == 1 and not scheduled and not hints._armed
