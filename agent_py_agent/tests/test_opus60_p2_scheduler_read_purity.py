"""60-TUI 2.3 回归：调度只读快照/投影/列表绝不恢复资产批量；崩溃遗留批量报 asset_batch_pending，由调度拍（写口）恢复。

现场：_store_snapshot(readonly=True) 经 _asset_read_scope 见到 .asset-batch.json 就取 asset_root_lock（LOCK_EX + 恢复），
读路径变成写路径，还给资产根写者饥饿再添一路读者。
"""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import assets
from agent_py_agent.agent.assets import workspace_assets
from agent_py_agent.agent.scheduler import dispatch
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerStateError,
)


def _repo(home):
    return SchedulerRepository(home / "data" / "scheduler", owner_provider="local", owner_kind="user",
                               owner_id="local/alice")


def _crash_batch(home):
    # 最小合法的未提交 v1 批量：进程在发表前中断留下的恢复记录。
    (home / ".asset-batch.json").write_text(json.dumps({"schema_version": "asset_batch.v1", "entries": []}),
                                            encoding="utf-8")


@pytest.fixture
def seeded(tmp_path):
    home = tmp_path / "alice"
    home.mkdir()
    repo = _repo(home)
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="周期任务", prompt="合成任务", thread_id="thread_a",
        schedule={"kind": "every", "every_seconds": 3600, "anchor_at": 0}))
    return home, repo, job


@pytest.fixture
def writes(monkeypatch):
    calls = []
    real_lock, real_recover = assets.asset_root_lock, workspace_assets._recover_batch

    def spy_lock(home, **kwargs):
        calls.append(("asset_root_lock", threading.get_ident()))
        return real_lock(home, **kwargs)

    def spy_recover(root):
        calls.append(("recover", threading.get_ident()))
        return real_recover(root)

    monkeypatch.setattr(assets, "asset_root_lock", spy_lock)
    monkeypatch.setattr(workspace_assets, "_recover_batch", spy_recover)
    return calls


def test_read_snapshots_report_pending_batch_without_recovering(seeded, writes):
    home, repo, job = seeded
    _crash_batch(home)
    marker = (home / ".asset-batch.lock").stat().st_mtime_ns
    reads = {
        "list_jobs": repo.list_jobs,
        "get_job": lambda: repo.get_job(job["job_id"]),
        "waiting_runs": repo.waiting_runs,
        "queued_runs": lambda: repo.queued_runs(now=time.time()),
        "readonly_snapshot": lambda: repo._store_snapshot(readonly=True),
    }
    for name, read in reads.items():
        with pytest.raises(SchedulerStateError) as caught:
            read()
        assert caught.value.error_code == "SCHEDULER_ASSET_RECOVERY_REQUIRED", name
        assert "asset_batch_pending" in str(caught.value), name
    assert writes == [], "只读路径取了资产根写锁或执行了批量恢复"
    assert (home / ".asset-batch.json").exists(), "读路径不得恢复崩溃遗留批量"
    assert (home / ".asset-batch.lock").stat().st_mtime_ns == marker, "读路径不得推进资产代次"


def test_scheduler_tick_recovers_pending_batch_then_reads_succeed(seeded, writes):
    home, repo, job = seeded
    _crash_batch(home)
    service = SimpleNamespace(cancellation_handler=None, repository=repo, monitor_jitter_window_seconds=0)
    assert dispatch.enqueue_ready_runs(service, now=float(job["next_run_at"]) - 30) == []
    assert not (home / ".asset-batch.json").exists(), "调度拍（写口）应在本拍首个读取前恢复"
    assert [kind for kind, _ in writes][:2] == ["asset_root_lock", "recover"]
    assert [row["job_id"] for row in repo.list_jobs()[0]] == [job["job_id"]]


def test_reserve_due_runs_leaves_pending_batch_for_tick(seeded, writes):
    home, repo, job = seeded
    _crash_batch(home)
    assert repo.reserve_due_runs(now=float(job["next_run_at"]) - 30) == []
    assert (home / ".asset-batch.json").exists()
    assert writes == []


def test_reader_waits_for_in_flight_batch_writer_instead_of_recovering(seeded, writes):
    home, repo, _job = seeded
    entered, release, done = threading.Event(), threading.Event(), threading.Event()
    result = {}

    def writer():
        with assets.asset_root_lock(home):
            (home / ".asset-batch.json").write_text("{}", encoding="utf-8")
            entered.set()
            release.wait(10)
            (home / ".asset-batch.json").unlink()

    def reader():
        try:
            result["rows"] = repo.waiting_runs()
        except BaseException as exc:  # noqa: BLE001 断言里统一报告
            result["error"] = exc
        finally:
            done.set()

    writer_thread = threading.Thread(target=writer)
    writer_thread.start()
    assert entered.wait(5)
    reader_ident = []
    reader_thread = threading.Thread(target=lambda: (reader_ident.append(threading.get_ident()), reader()))
    reader_thread.start()
    assert not done.wait(0.3), "在途写者提交前读者不能读到半提交账本"
    release.set()
    writer_thread.join(10)
    reader_thread.join(10)
    assert "error" not in result, result.get("error")
    assert result["rows"] == ([], [])
    assert all(ident != reader_ident[0] for _kind, ident in writes), "读者线程不得取写锁或恢复批量"
