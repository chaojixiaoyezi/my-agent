"""调度只读热缓存的并发、资产批量隔离和故障分类回归。"""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import pytest

from agent_py_agent.agent.assets import AssetLockBusy, workspace_assets
from agent_py_agent.agent.runtime_errors import RecoverableRuntimeError, runtime_error_report
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerStateError,
)


def _create_job(repo, name):
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name=name, prompt="合成任务", thread_id="thread_a",
        schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 0},
    ))
    return job["job_id"]


@pytest.fixture
def warm_store(tmp_path):
    root = tmp_path / "data" / "scheduler"
    repo = SchedulerRepository(root, owner_provider="local", owner_kind="user", owner_id="local/alice")
    job_id = _create_job(repo, "已有任务")
    # 越过粗时间戳保护窗口，无需等待真实时间推进。
    stamp = time.time_ns() - 5_000_000_000
    os.utime(repo.store_path, ns=(stamp, stamp))
    warm = repo._store_snapshot(readonly=True, include_clock=False)
    assert job_id in warm["jobs"]
    return repo, job_id, warm


@pytest.fixture
def gate_entries(monkeypatch):
    entries = []
    original = workspace_assets.asset_root_read_gate

    @contextmanager
    def counted(root):
        entries.append(root)
        with original(root):
            yield

    monkeypatch.setattr(workspace_assets, "asset_root_read_gate", counted)
    return entries


def test_32_warm_readers_share_frozen_snapshot_without_asset_gate(warm_store, gate_entries):
    repo, job_id, warm = warm_store
    ready = Barrier(32, timeout=10)

    def read():
        ready.wait()
        return repo._store_snapshot(readonly=True, include_clock=False)

    with ThreadPoolExecutor(max_workers=32) as pool:
        snapshots = list(pool.map(lambda _: read(), range(32)))

    assert gate_entries == []
    assert all(snapshot is warm for snapshot in snapshots)
    with pytest.raises(TypeError):
        warm["jobs"][job_id]["name"] = "拒绝共享修改"


def test_writer_commit_after_cache_hit_forces_locked_read_of_new_snapshot(
    warm_store, gate_entries, monkeypatch,
):
    repo, job_id, warm = warm_store
    writer = SchedulerRepository(repo.root, owner_provider="local", owner_kind="user", owner_id="local/alice")
    original = repo._store_payload_cache_hit
    published = []

    def cache_hit(stamp, *, readonly=False):
        value = original(stamp, readonly=readonly)
        if not gate_entries and not published and value is warm:
            published.append(_create_job(writer, "新提交任务"))
        return value

    monkeypatch.setattr(repo, "_store_payload_cache_hit", cache_hit)
    current = repo._store_snapshot(readonly=True, include_clock=False)

    assert len(published) == 1
    assert set(warm["jobs"]) == {job_id}
    assert set(current["jobs"]) == {job_id, published[0]}
    assert len(gate_entries) == 1


@pytest.mark.parametrize("appears_after_cache_hit", [False, True])
def test_visible_foreign_batch_uses_locked_pending_path(
    tmp_path, warm_store, gate_entries, monkeypatch, appears_after_cache_hit,
):
    repo, _, warm = warm_store
    marker = tmp_path / ".asset-batch.json"

    def publish_marker():
        marker.write_text('{"schema_version":"asset_batch.v1","entries":[]}', encoding="utf-8")

    if appears_after_cache_hit:
        original = repo._store_payload_cache_hit

        def cache_hit(stamp, *, readonly=False):
            value = original(stamp, readonly=readonly)
            if value is warm:
                publish_marker()
            return value

        monkeypatch.setattr(repo, "_store_payload_cache_hit", cache_hit)
    else:
        publish_marker()

    with pytest.raises(SchedulerStateError) as caught:
        repo._store_snapshot(readonly=True, include_clock=False)

    assert caught.value.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED"
    assert caught.value.details["effect_outcome"] == "not_started"
    assert len(gate_entries) == 1
    assert marker.is_file()


def test_warm_readonly_snapshot_still_applies_claim_clock(warm_store, gate_entries, monkeypatch):
    repo, _, warm = warm_store
    calls = []
    original = repo._claim_clock.apply_renewals

    def apply_renewals(store):
        calls.append(store)
        return original(store)

    monkeypatch.setattr(repo._claim_clock, "apply_renewals", apply_renewals)

    assert repo._store_snapshot(readonly=True) == warm
    assert len(calls) == 1 and calls[0] is warm
    assert gate_entries == []


def test_warm_mutable_and_cold_readonly_snapshots_keep_asset_gate(warm_store, gate_entries):
    repo, job_id, _ = warm_store
    mutable = repo._store_snapshot(include_clock=False)
    mutable["jobs"][job_id]["name"] = "调用方副本"

    cold = SchedulerRepository(repo.root, owner_provider="local", owner_kind="user", owner_id="local/alice")
    assert cold._store_snapshot(readonly=True, include_clock=False)["jobs"][job_id]["name"] == "已有任务"
    assert len(gate_entries) == 2


def test_asset_read_gate_busy_is_recoverable_and_reports_no_side_effect(warm_store, monkeypatch):
    repo, _, _ = warm_store

    def busy(_root):
        raise AssetLockBusy("资产根读者排队超时")

    monkeypatch.setattr(workspace_assets, "asset_root_read_gate", busy)
    # 可变快照始终经真实根读锁路径，确定性注入该路径的忙异常。
    with pytest.raises(SchedulerStateError) as caught:
        repo._store_snapshot()

    error = caught.value
    assert error.error_code == "SCHEDULER_STORE_BUSY"
    assert error.details == {
        "lock_kind": "asset_batch_read_gate",
        "error_type": "AssetLockBusy",
        "effect_outcome": "not_started",
        "next_action": "等待当前资产写入结束后重试读取",
    }
    report = runtime_error_report(error)
    assert report["category"] == "recoverable_runtime"
    assert report["recoverable"] is True
    assert isinstance(error, RecoverableRuntimeError)


def test_scheduler_tick_retries_asset_read_contention_without_replaying_or_losing_job(warm_store, monkeypatch, caplog):
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation.runtime import _BackgroundSchedulerTickMixin

    repo, job_id, _ = warm_store
    attempts, completed = [], []

    def enqueue(*, now, limit):
        attempts.append(now)
        repo.recover_interrupted_executions(now=now)
        completed.append(now)

    def locked(_root):
        raise AssetLockBusy("资产读锁到期")

    tick = _BackgroundSchedulerTickMixin()
    tick.scheduler_service = SimpleNamespace(reconcile_waiting_runs=lambda **_: None, enqueue_ready_runs=enqueue)
    with monkeypatch.context() as contention:
        contention.setattr(workspace_assets, "asset_root_read_gate", locked)
        tick._enqueue_scheduler_runs(now=100)
        tick._enqueue_scheduler_runs(now=100.5)
    wait = tick._scheduler_storage_wait.snapshot()
    assert attempts == [100] and completed == []
    assert wait["reason_code"] == "SCHEDULER_STORE_BUSY" and wait["error_type"] == "SchedulerStoreBusyError"
    warnings = [record for record in caplog.records if "SCHEDULER_ENQUEUE_BACKOFF" in record.getMessage()]
    assert len(warnings) == 1 and warnings[0].exc_info is None and "Traceback" not in caplog.text
    tick._enqueue_scheduler_runs(now=wait["next_check_at"])
    assert completed == [wait["next_check_at"]]
    assert job_id in repo._store_snapshot()["jobs"]
    assert tick._scheduler_storage_wait.snapshot()["status"] == "ready"
