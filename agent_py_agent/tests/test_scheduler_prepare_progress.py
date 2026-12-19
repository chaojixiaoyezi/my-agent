"""真实账本量级下，跨拍冻结、派发与并发换代共用原 owner 事务。"""
from __future__ import annotations

import json
import os
import time

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler import execution, repository
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_MS


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "synthetic")],
                ids=["local", "feishu"])
def due_job(tmp_path, request):
    base = ensure_my_agent_home(tmp_path)
    home = home_paths_with_owner(base, ensure_owner_home(base.root, request.param))
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.get_or_create({
        "channel": home.owner_provider, "channel_conversation_id": "room", "channel_user_id": "synthetic",
        "canonical_user_id": "synthetic", "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir),
        "now": 900,
    })
    repo = repository.SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind,
        owner_id=home.owner_id, conversation_store=store,
    )

    def create(name, due):
        return repo.create_job(repository.SchedulerJobCreateRequest(
            name=name, prompt="合成监控内容" * 68, thread_id=thread.thread_id, now=900,
            schedule={"kind": "every", "every_seconds": 3600, "anchor_at": due, "timezone": "UTC"},
        ))[0]

    target = create("到期", 1000)
    future = create("未到期", 9000)
    paused = create("暂停", 9000)
    repo.pause_job(paused["job_id"], expected_version=paused["version"], now=920)
    deleted = create("删除", 9000)
    repo.delete_job(deleted["job_id"], expected_version=deleted["version"], now=920)
    with repo._mutation_scope() as (ledger, admission):
        jobs = ledger["jobs"]
        for template, count in ((deleted, 367), (paused, 91), (future, 8)):
            for _ in range(count):
                key = f"job_{len(jobs):032x}"
                jobs[key] = {**jobs[template["job_id"]], "job_id": key, "alias": f"job{len(jobs) + 1}"}
        repo._write_store_unlocked(ledger, admission)
    assert repo.store_path.stat().st_size > 1_000_000
    service = SchedulerService(repo, conversation_store=store)
    try:
        yield service, target
    finally:
        service.monitor_pool.shutdown()


@pytest.fixture
def scheduled(due_job):
    service, target = due_job
    run, = service.repository.reserve_due_runs(now=1000)
    assert run["job_id"] == target["job_id"]
    return service, run


def _tick(service):
    return service.prepare_tick_slice(now=1000, deadline=time.monotonic() + 10, limit=16)


def test_due_to_attach_yields_after_each_expensive_step(due_job, tmp_path, monkeypatch):
    service, target = due_job
    repo = service.repository
    repo.due_index = SchedulerDueIndex(tmp_path / "global_index" / "scheduler_due.sqlite3")
    clock = [time.monotonic()]
    steps = []

    def charge(name):
        steps.append(name)
        clock[0] += STORAGE_LANE_SLICE_MS / 1000 + 0.001

    def charged(obj, key, name):
        original = getattr(obj, key)

        def call(*args, **kwargs):
            result = original(*args, **kwargs)
            if obj is not repository or args[0] == repo.store_path:
                charge(name)
            return result

        monkeypatch.setattr(obj, key, call)

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repository, "cache_entry_trustworthy", lambda stamp: False)
    charged(repository, "_read_store_bytes", "read")
    charged(repository, "write_text_file_atomic_unlocked", "write")
    charged(repo, "_dispatch_history_proof", "history")
    charged(execution, "_origin_bindings", "origin")
    for _ in range(12):
        previous = len(steps)
        ids = _tick(service)
        assert len(steps) - previous <= 1, steps
        if ids:
            break
    assert ids, steps
    assert steps.count("history") == steps.count("origin") == 1
    assert steps.count("write") == 4
    signal, = service.conversation_store.wakes.pending()
    assert ids == [signal.wake_signal_id]
    run = repo.get_active_run(signal.root_task_id)
    assert run["job_id"] == target["job_id"] and run["execution_context"]
    assert run["wake_signal_id"] == signal.wake_signal_id


def test_history_lookup_can_yield_before_admission(scheduled, monkeypatch):
    service, run = scheduled
    repo = service.repository
    clock = [time.monotonic()]
    lookup = repo._dispatch_history_proof
    checks = []

    def slow_history(*args):
        proof = lookup(*args)
        checks.append(args[0])
        clock[0] += STORAGE_LANE_SLICE_MS / 1000 + 0.001
        return proof

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repo, "_dispatch_history_proof", slow_history)
    assert not _tick(service)
    assert not repo.get_active_run(run["run_id"]).get("dispatch_reserved")
    assert _tick(service)
    assert checks == [run["run_id"]]


def test_slow_prepare_makes_progress_once_per_stage(scheduled, monkeypatch):
    service, run = scheduled
    repo = service.repository
    clock = [time.monotonic()]
    step = STORAGE_LANE_SLICE_MS / 1000 + 0.001
    writes, origins = [], []
    publish = repository.write_text_file_atomic_unlocked
    bindings = execution._origin_bindings

    def slow_write(path, content):
        publish(path, content)
        if path == repo.store_path:
            writes.append(len(content))
            clock[0] += step

    def slow_source(*args, **kwargs):
        result = bindings(*args, **kwargs)
        origins.append(run["run_id"])
        clock[0] += step
        return result

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(repository, "write_text_file_atomic_unlocked", slow_write)
    monkeypatch.setattr(execution, "_origin_bindings", slow_source)
    assert _tick(service) == []
    assert repo.get_active_run(run["run_id"])["dispatch_reserved"]
    assert _tick(service) == []
    assert not service.conversation_store.wakes.pending()
    assert _tick(service) == []
    assert repo.get_active_run(run["run_id"]).get("execution_context")
    signal, = service.conversation_store.wakes.pending()
    assert _tick(service) == [signal.wake_signal_id]
    assert repo.get_active_run(run["run_id"])["wake_signal_id"] == signal.wake_signal_id
    assert origins == [run["run_id"]] and len(writes) == 3
    assert signal.root_task_id == run["run_id"]
    assert service.conversation_store.wakes.pending() == [signal]


def test_job_change_during_slow_preparation_prevents_wake(scheduled, monkeypatch):
    service, run = scheduled
    repo = service.repository
    clock = [time.monotonic()]
    bindings = execution._origin_bindings

    def slow_source(*args, **kwargs):
        result = bindings(*args, **kwargs)
        clock[0] += STORAGE_LANE_SLICE_MS / 1000 + 0.001
        return result

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(execution, "_origin_bindings", slow_source)
    assert not _tick(service)
    job = repo.get_job(run["job_id"])
    repo.update_job(job["job_id"], expected_version=job["version"], patch={"name": "已变更"}, now=1001)
    assert not _tick(service)
    assert not service.conversation_store.wakes.pending()
    assert not repo.get_active_run(run["run_id"]).get("execution_context")
    assert repo.get_job(job["job_id"])["name"] == "已变更"


@pytest.mark.parametrize("replace", [False, True])
def test_fresh_publish_does_not_hide_same_size_external_edit(scheduled, replace):
    service, run = scheduled
    repo = service.repository
    with repository.scheduler_tick_deadline(time.monotonic() + 10):
        admitted = repo.admit_run_dispatch(run["run_id"], now=1000, expected_queued=run)
        path = repo.store_path
        stamp = path.stat()
        original = path.read_bytes()
        data = original.replace("到期".encode(), "改名".encode(), 1)
        assert data != original and len(data) == len(original)
        edit = path.with_suffix(".new") if replace else path
        edit.write_bytes(data)
        os.utime(edit, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if replace:
            edit.replace(path)
        stale = repo._bounded_store_source
        with pytest.raises(repository.SchedulerStoreBusyError) as changed:
            with repo._mutation_scope(source=stale):
                pytest.fail("旧代次不应取得提交权")
        assert changed.value.error_code == "SCHEDULER_STORE_CHANGED"
        assert json.loads(path.read_bytes()) == json.loads(data)
        assert admitted.run["dispatch_reserved"]
