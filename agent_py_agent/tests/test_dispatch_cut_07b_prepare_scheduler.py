"""Tests for dispatch-cut 07b: SchedulerTickProgress idle proof skips unchanged owner phases."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.runtime_db.recovery_guard import request_runtime_db_recovery
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.tests.support.slice_clock import product_clock as product_clock

# 一拍跑完整轮才谈得上“空转证据”。prepare_tick_slice 每拍最多 75 毫秒，按逻辑钟算，盘慢时几次落盘用不完它。
pytestmark = pytest.mark.usefixtures("product_clock")


def _make_owner_scheduler(owner_dir: Path, *, provider: str, kind: str, owner_id: str, jobs: dict):
    conv_dir = owner_dir / "conversations"
    sched_dir = owner_dir / "data" / "scheduler"
    conv_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    sched_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    conv_store = ConversationStore(conv_dir)
    repo = SchedulerRepository(
        sched_dir,
        owner_provider=provider,
        owner_kind=kind,
        owner_id=owner_id,
        conversation_store=conv_store,
    )
    (sched_dir / "store.json").write_text(
        json.dumps(
            {
                "schema_version": "scheduler_store.v1",
                "owner": dict(repo.owner),
                "jobs": jobs,
                "runs": {},
                "updated_at": time.time() - 60.0,
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    svc = SchedulerService(repository=repo, conversation_store=conv_store)
    return repo, svc


def _paused_job(repo, job_id: str, *, next_run_at: float, status: str = "paused") -> dict:
    now = time.time()
    return {
        "job_id": job_id,
        "name": f"syn-{job_id}",
        "alias": job_id,
        "status": status,
        "version": 1,
        "thread_id": f"th-{job_id}",
        "schedule": {"kind": "interval", "every_seconds": 3600},
        "next_run_at": next_run_at,
        "created_at": now - 60.0,
        "updated_at": now - 60.0,
        "owner": dict(repo.owner),
        "task": {"prompt": "synthetic"},
    }


@pytest.mark.parametrize(
    ("dir_name", "provider", "kind", "owner_id"),
    [
        ("local_main", "local", "main", "main"),
        ("feishu_owner", "feishu", "user", "feishu-user-syn-01"),
    ],
)
def test_scheduler_tick_equivalence_writes_renames_deletions_time_and_recovery_intent(
    tmp_path, monkeypatch, dir_name, provider, kind, owner_id,
):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    now = time.time()
    owner_dir = tmp_path / dir_name
    repo, svc = _make_owner_scheduler(owner_dir, provider=provider, kind=kind, owner_id=owner_id, jobs={})
    # Seed one active job due 30s in the future.
    job = _paused_job(repo, "job-future", next_run_at=now + 30.0, status="active")
    (repo.store_path).write_text(
        json.dumps(
            {"schema_version": "scheduler_store.v1", "owner": dict(repo.owner), "jobs": {"job-future": job}, "runs": {}, "updated_at": now - 60.0}
        ),
        encoding="utf-8",
    )

    notify_calls = [0]

    def notify():
        notify_calls[0] += 1

    # Pass 1 (full pass) & Pass 2 (idle fast path): notify still called, 0 wakes yet.
    assert svc.prepare_tick_slice(now=now, deadline=time.monotonic() + 5.0, limit=16, notify=notify) == []
    assert svc.prepare_tick_slice(now=now + 5.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify) == []
    assert notify_calls[0] == 2

    # (1) Time advances past next_run_at -> must invalidate idle proof and run full pass (reserve & dispatch)!
    store_reads = [0]
    real_source = repo._tick_store_source

    def spy_source(*args, **kwargs):
        store_reads[0] += 1
        return real_source(*args, **kwargs)

    monkeypatch.setattr(repo, "_tick_store_source", spy_source)
    svc.prepare_tick_slice(now=now + 35.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)
    assert store_reads[0] >= 1  # full pass ran at due time

    # Reset to clean paused job for write / rename / deletion / recovery-intent invalidation checks.
    paused = _paused_job(repo, "job-paused", next_run_at=now + 3600.0, status="paused")
    repo.store_path.write_text(
        json.dumps(
            {"schema_version": "scheduler_store.v1", "owner": dict(repo.owner), "jobs": {"job-paused": paused}, "runs": {}, "updated_at": now - 60.0}
        ),
        encoding="utf-8",
    )
    svc.prepare_tick_slice(now=now + 40.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)

    # (2) Write/replace store.json via atomic rename -> must invalidate idle proof.
    staged = repo.store_path.with_suffix(".tmp")
    staged.write_text(
        json.dumps(
            {"schema_version": "scheduler_store.v1", "owner": dict(repo.owner), "jobs": {}, "runs": {}, "updated_at": now}
        ),
        encoding="utf-8",
    )
    os.replace(staged, repo.store_path)
    store_reads[0] = 0
    svc.prepare_tick_slice(now=now + 41.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)
    assert store_reads[0] >= 1

    # (3) Deletion of store.json -> must invalidate idle proof (generation becomes None != cached gen).
    repo.store_path.unlink()
    store_reads[0] = 0
    svc.prepare_tick_slice(now=now + 42.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)
    assert store_reads[0] >= 1

    # (4) Pending recovery intent on claim_clock.sqlite3 -> must invalidate idle proof and run full pass.
    repo.store_path.write_text(
        json.dumps(
            {"schema_version": "scheduler_store.v1", "owner": dict(repo.owner), "jobs": {"job-paused": paused}, "runs": {}, "updated_at": now - 60.0}
        ),
        encoding="utf-8",
    )
    svc.prepare_tick_slice(now=now + 43.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)
    request_runtime_db_recovery(repo._claim_clock.path, reason="synthetic_test_intent")
    store_reads[0] = 0
    svc.prepare_tick_slice(now=now + 44.0, deadline=time.monotonic() + 5.0, limit=16, notify=notify)
    assert store_reads[0] >= 1


def test_scheduler_tick_regression_guard_steady_zero_store_reads(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    now = time.time()
    repo, svc = _make_owner_scheduler(
        tmp_path / "feishu_steady", provider="feishu", kind="user", owner_id="feishu-user-syn-02", jobs={},
    )
    paused = _paused_job(repo, "job-idle", next_run_at=now + 3600.0, status="paused")
    repo.store_path.write_text(
        json.dumps(
            {"schema_version": "scheduler_store.v1", "owner": dict(repo.owner), "jobs": {"job-idle": paused}, "runs": {}, "updated_at": now - 60.0}
        ),
        encoding="utf-8",
    )

    # Warm pass 1 (builds idle proof).
    svc.prepare_tick_slice(now=now, deadline=time.monotonic() + 5.0, limit=16, notify=lambda: None)

    # Pass 2 on unchanged idle owner must skip _tick_store_source (0 reads!).
    store_reads = [0]
    real_source = repo._tick_store_source

    def spy_source(*args, **kwargs):
        store_reads[0] += 1
        return real_source(*args, **kwargs)

    monkeypatch.setattr(repo, "_tick_store_source", spy_source)
    svc.prepare_tick_slice(now=now + 1.0, deadline=time.monotonic() + 5.0, limit=16, notify=lambda: None)
    assert store_reads[0] == 0, f"expected 0 _tick_store_source reads on steady idle owner, got {store_reads[0]}"


def test_idle_notify_failure_keeps_phase_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    repo, svc = _make_owner_scheduler(tmp_path, provider="local", kind="main", owner_id="main", jobs={})
    now = time.time()
    svc.prepare_tick_slice(now=now, deadline=time.monotonic() + 5, limit=16, notify=lambda: None)
    assert svc._tick_progress._idle_proof is not None
    calls = []

    def notify():
        calls.append(1)
        raise OSError("synthetic notification unavailable")

    assert svc.prepare_tick_slice(now=now + 1, deadline=time.monotonic() + 5, limit=16, notify=notify) == []
    assert calls == [1]
    assert "notify" in svc._tick_progress._phase_waits
    assert repo._bounded_store_source is None


def test_idle_missing_known_history_still_runs_notify(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    repo, svc = _make_owner_scheduler(tmp_path, provider="feishu", kind="user", owner_id="synthetic", jobs={})
    repo.history_path.touch(mode=0o600)
    now = time.time()
    svc.prepare_tick_slice(now=now, deadline=time.monotonic() + 5, limit=16, notify=lambda: None)
    assert svc._tick_progress._idle_proof is not None
    repo.history_path.unlink()
    calls = []
    svc.prepare_tick_slice(now=now + 1, deadline=time.monotonic() + 5, limit=16, notify=lambda: calls.append(1))
    assert calls == [1]
    assert svc._tick_progress.history_pending
    assert svc._tick_progress._idle_proof is None


def test_idle_history_cleanup_continues_after_complete_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_freshness, "cache_entry_trustworthy", lambda _ns: True)
    repo, svc = _make_owner_scheduler(tmp_path, provider="local", kind="main", owner_id="main", jobs={})
    repo.history_path.touch(mode=0o600)
    repo.history_path.write_text('{"run_id": "schedrun-1", "job_id": "job-1", "status": "succeeded"}\n')  # 空文件没有可清的
    calls = []

    def maintain(**kwargs):
        calls.append(1)
        return {"complete": True, "cleanup_pending": len(calls) == 1}

    monkeypatch.setattr(repo._history_index, "maintain", maintain)
    now = time.time()
    for offset in (0, 1):
        svc.prepare_tick_slice(now=now + offset, deadline=time.monotonic() + 5, limit=16, notify=lambda: None)
    assert len(calls) == 2
    assert svc._tick_progress._idle_proof is not None
