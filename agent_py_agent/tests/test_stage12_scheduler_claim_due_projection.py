"""普通领取与共享到期索引的实际 SQLite 并发交错。"""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService


@pytest.fixture(params=[("local", "main"), ("feishu", "ou-scoped")], ids=["tui", "feishu"])
def owner(tmp_path, request):
    provider, owner_id = request.param
    home = tmp_path / provider / owner_id
    store = ConversationStore(home / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": owner_id, "channel": provider, "now": 800})
    index = SchedulerDueIndex(tmp_path / "shared" / "scheduler-due.sqlite3")
    repository = SchedulerRepository(
        home / "data" / "scheduler", owner_provider=provider, owner_kind="user", owner_id=owner_id, due_index=index,
    )
    service = SchedulerService(repository, conversation_store=store)
    create_job(repository, thread.thread_id, "first", due=1000)
    service.enqueue_ready_runs(now=1000)
    wake, = store.wakes.pending()
    return store, thread, repository, service, wake


def create_job(repository, thread_id, name, *, due):
    return repository.create_job(SchedulerJobCreateRequest(
        name=name, prompt="隔离周期任务", thread_id=thread_id, source_task_id="",
        source_request_id=name, now=800, misfire_grace_seconds=300,
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": due, "timezone": "UTC"},
    ))[0]


def test_conservative_projection_allows_claim_and_other_dispatch_during_shared_writer(owner, monkeypatch, caplog):
    _, thread, repository, service, wake = owner
    index = repository.due_index
    second = create_job(repository, thread.thread_id, "second", due=1600)
    queued, = repository.reserve_due_runs(now=1600)
    assert queued["job_id"] == second["job_id"]
    assert index.next_due_at(repository.due_owner) == 1000
    projection_started = threading.Event()
    allow_projection = threading.Event()
    original = index.publish_later_due

    def later(*args, **kwargs):
        projection_started.set()
        assert allow_projection.wait(5)
        kwargs["deadline"] = time.monotonic() + 0.25
        return original(*args, **kwargs)

    monkeypatch.setattr(index, "publish_later_due", later)
    with ThreadPoolExecutor(max_workers=1) as pool, closing(sqlite3.connect(index.path, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        consumer = pool.submit(service.claim_wake, wake, lease_seconds=30, now=1001)
        try:
            assert projection_started.wait(5)
            with scheduler_tick_deadline(time.monotonic() + 1):
                admitted = repository.admit_run_dispatch(queued["run_id"], now=1600, expected_queued=queued)
            assert admitted.run["dispatch_reserved"]
            assert index.next_due_at(repository.due_owner) == 1000
            allow_projection.set()
            claim = consumer.result(3).claim
            assert claim.run["status"] == "claimed" and claim.run["claim_epoch"] == 1
            assert claim.run["wake_signal_id"] == wake.wake_signal_id
            assert index.next_due_at(repository.due_owner) == 1000
        finally:
            allow_projection.set()
            writer.rollback()
    [reported] = [row for row in caplog.records if "SCHEDULER_CLAIM_LATER_DUE_DEFERRED" in row.message]
    assert reported.levelname == "WARNING"
    assert "sqlite_errorcode=5" in reported.message
    assert "effect_outcome=claimed prior_projection=covered" in reported.message


@pytest.mark.parametrize("prerequisite", ["missing", "later", "earlier_claim"])
def test_claim_requires_earlier_projection_and_retains_exact_wake_if_sqlite_is_busy(owner, prerequisite):
    store, _, repository, service, wake = owner
    index = repository.due_index
    now, lease = (990, 2) if prerequisite == "earlier_claim" else (1001, 30)
    before = repository.store_path.read_bytes()
    with closing(sqlite3.connect(index.path, timeout=0, isolation_level=None)) as writer:
        if prerequisite == "missing":
            writer.execute("DELETE FROM scheduler_due_owners")
        elif prerequisite == "later":
            writer.execute("UPDATE scheduler_due_owners SET next_due_at=3000")
        writer.execute("BEGIN IMMEDIATE")
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                attempted = pool.submit(service.claim_wake, wake, lease_seconds=lease, now=now)
                try:
                    result = attempted.result(3)
                finally:
                    writer.rollback()
            assert result.status == "busy" and result.reason_code == "SCHEDULER_STORE_BUSY" and result.claim is None
            assert repository.store_path.read_bytes() == before
            assert store.wakes.pending_one(wake.wake_signal_id).root_task_id == wake.root_task_id
            assert repository.get_active_run(wake.root_task_id)["status"] == "queued"
        finally:
            writer.rollback()

    result = service.claim_wake(wake, lease_seconds=lease, now=now)
    assert result.status == "claimed" and result.claim.run["claim_epoch"] == 1
    assert index.next_due_at(repository.due_owner) == now + lease


def test_late_projection_cannot_overwrite_concurrent_earlier_job(owner, monkeypatch):
    _, thread, repository, service, wake = owner
    index = repository.due_index
    another_owner = {"provider": "feishu", "kind": "group", "id": "other-owner"}
    index.publish_due(another_owner, 1100, now=800)
    projection_started = threading.Event()
    allow_projection = threading.Event()
    later_results = []
    original = index.publish_later_due

    def later(*args, **kwargs):
        projection_started.set()
        assert allow_projection.wait(5)
        kwargs["deadline"] = time.monotonic() + 1
        result = original(*args, **kwargs)
        later_results.append(result)
        return result

    monkeypatch.setattr(index, "publish_later_due", later)
    with ThreadPoolExecutor(max_workers=1) as pool:
        consumer = pool.submit(service.claim_wake, wake, lease_seconds=30, now=1001)
        try:
            assert projection_started.wait(5)
            assert repository.get_active_run(wake.root_task_id)["status"] == "claimed"
            job = create_job(repository, thread.thread_id, "earlier", due=900)
            reserved, = repository.reserve_due_runs(now=900)
            assert reserved["job_id"] == job["job_id"]
            assert index.next_due_at(repository.due_owner) == 900
        finally:
            allow_projection.set()
        assert consumer.result(3).claim.run["claim_epoch"] == 1
    assert later_results == [False]
    assert index.next_due_at(repository.due_owner) == 900
    assert index.next_due_at(another_owner) == 1100
