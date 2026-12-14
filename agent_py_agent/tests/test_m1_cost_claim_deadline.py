"""普通领取只在读投影的开库预算耗尽时保留原唤醒；不能掩盖其他错误。"""

import sqlite3
import time

import pytest

from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndexError
from agent_py_agent.tests.test_stage12_scheduler_claim_due_projection import owner as owner


def test_expired_projection_open_retries_original_wake_once(owner, monkeypatch):
    store, _, repo, service, wake = owner
    index = repo.due_index
    read = index._read_connection
    before = repo.store_path.read_bytes()
    pending = repo.get_active_run(wake.root_task_id)
    assert pending["status"] == "queued"

    def expired(*, deadline):
        assert deadline is not None
        # 真实读入口处理已经用完的期限，不延长预算或伪造异常链。
        return read(deadline=time.monotonic() - 1)

    with monkeypatch.context() as m:
        m.setattr(index, "_read_connection", expired)
        result = service.claim_wake(wake, lease_seconds=30, now=1001)
    assert result.status == "busy" and result.reason_code == "SCHEDULER_STORE_BUSY" and result.claim is None
    assert repo.store_path.read_bytes() == before
    assert repo.get_active_run(wake.root_task_id) == pending
    assert store.wakes.pending_one(wake.wake_signal_id).root_task_id == wake.root_task_id

    result = service.claim_wake(wake, lease_seconds=30, now=1002)
    assert result.status == "claimed" and result.claim.run["claim_epoch"] == pending["claim_epoch"] + 1
    assert result.claim.run["wake_signal_id"] == wake.wake_signal_id
    assert service.claim_wake(wake, lease_seconds=30, now=1003).claim is None
    assert repo.get_active_run(wake.root_task_id)["claim_id"] == result.claim.claim_id


@pytest.mark.parametrize("changes", [
    {"reason": "unverified_read", "retryable": False, "sqlite_errorcode": sqlite3.SQLITE_CORRUPT},
    {"reason": "projection_generation_changed"},
    {"retryable": False},
    {"effect_outcome": "started", "operation": "query"},
    {"effect_outcome": "unknown"},
    {"operation": "query"},
])
def test_unverified_projection_is_not_a_clean_read_timeout(owner, monkeypatch, changes):
    _, _, repo, service, wake = owner
    before = repo.store_path.read_bytes()
    details = {"reason": "projection_read_deadline", "retryable": True, "effect_outcome": "not_started",
               "operation": "open"}
    failure = ProjectionReadUnavailableError("synthetic projection error", **(details | changes))

    def fail(*, deadline):
        raise failure

    monkeypatch.setattr(repo.due_index, "_read_connection", fail)
    with pytest.raises(SchedulerDueIndexError) as error:
        service.claim_wake(wake, lease_seconds=30, now=1001)
    assert error.value.__cause__ is failure
    assert repo.store_path.read_bytes() == before


def test_expired_read_reported_by_write_path_cannot_be_relabelled(owner, monkeypatch):
    _, _, repo, service, wake = owner
    failure = ProjectionReadUnavailableError("synthetic nested read", reason="projection_read_deadline",
                                             retryable=True, effect_outcome="not_started", operation="open")

    def fail(*args, **kwargs):
        raise SchedulerDueIndexError("write state unknown") from failure

    monkeypatch.setattr(repo, "_write_store_unlocked", fail)
    with pytest.raises(SchedulerDueIndexError) as error:
        service.claim_wake(wake, lease_seconds=30, now=1001)
    assert error.value.__cause__ is failure
