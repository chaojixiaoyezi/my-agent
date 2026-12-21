"""60-TUI 2.1 回归：子代理根列表/引导/逐轮清扫只读已提交索引，绝不新等创建锁；未结行按 pending 报告；索引用 WAL。

现场：组提示栈每次经 prepare_run_index 在 .create-subagents.guard.lock 下同步点修 pending，创建高峰时整批模型调用排在创建锁后面。
"""

from __future__ import annotations

import threading
import time

import pytest

from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    SubagentRunIndexUnavailable,
)


def _task(workspace, run_id: str, root: str) -> SubAgentTask:
    return SubAgentTask(
        id=run_id, goal="work", thought="", plan=[], status="RUNNING", root_id=root, parent_id=root,
        task_workspace_dir=str(workspace), agent_run_workspace_dir=str(workspace / "agents" / run_id),
    )


def _published_pending_run(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.subagents.manager import SubAgentManager
    from agent_py_agent.agent.subagents.services.base import CreateRunParams
    from agent_py_agent.agent.subagents.services.persistence import service

    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    params = CreateRunParams(goal="同一工作", thought="", plan=[], attributes={"work_scope_key": "one-work"})
    published = []

    @contextmanager
    def publish_canonical_only(initial):
        directory = initial.publication.task_dir
        (initial.pending / "run").rename(directory)
        service._sync_parent_directory(directory)
        published.append(initial.publication.task.id)
        yield

    def fail_after_canonical_publish(*_args, **_kwargs):
        raise OSError("locator interrupted after canonical publication")

    with monkeypatch.context() as failure:
        failure.setattr(service.InitialRunFiles, "publish", publish_canonical_only)
        failure.setattr(service, "_finish_initial_publication", fail_after_canonical_publish)
        with pytest.raises(OSError, match="locator interrupted"):
            manager.create_run(params=params)
    run_id, = published
    assert not (manager.workspace / run_id / "task.json").exists()
    assert manager.persistence.run_index.readiness()["pending"]
    return manager, run_id


def _hold_creation_guard(manager):
    held, release = threading.Event(), threading.Event()

    def holder():
        with manager.creation_guard():
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    return release, thread


def _join_maintenance(manager):
    worker = manager.persistence._run_index_maintenance_thread
    if worker is not None:
        worker.join(10)
        assert not worker.is_alive()


def test_request_ids_with_pending_splits_committed_pending_and_unknown_scope(tmp_path):
    index = SubagentRunIndex(tmp_path)
    tasks = {run_id: _task(tmp_path, run_id, root) for run_id, root in (
        ("run-a1", "root-a"), ("run-a2", "root-a"), ("run-b1", "root-b"), ("legacy-b", "root-b"),
    )}
    for task in tasks.values():
        index.upsert(task)
    index.mark_pending("run-a2", task=tasks["run-a2"])
    index.mark_pending("run-b1", task=tasks["run-b1"])
    index.mark_pending("brand-new")
    index.mark_pending("legacy-b")  # 旧成员在其它根，但待提交写入的归属未获证明。
    committed, pending = index.request_ids_with_pending(("root-a",), "", None)
    assert committed == ["run-a1"] and pending == ["brand-new", "legacy-b", "run-a2"]
    with index.connect() as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
    with pytest.raises(SubagentRunIndexUnavailable, match="coverage is partial"):
        index.request_ids_with_pending(("root-a",), "", None)


def test_root_listing_reports_pending_without_waiting_for_creation_guard(tmp_path, monkeypatch):
    manager, run_id = _published_pending_run(tmp_path, monkeypatch)
    foreground_read_done = threading.Event()
    first_page_done = threading.Event()
    resume_maintenance = threading.Event()
    original = manager.persistence._maintain_run_index_page
    first_errors = []

    def observe_first_page():
        if first_page_done.is_set():
            return original()
        # 前台需要读取 pending。两个 SQLite 冷读者竞争 WAL 恢复属于另一条并发路径。
        assert foreground_read_done.wait(10)
        try:
            page = original()
            first_errors.extend(page["errors"])
        finally:
            first_page_done.set()
        # 保留实际锁冲突，等持锁线程退出后再让原维护循环消耗下一次重试。
        assert resume_maintenance.wait(10)
        return page

    monkeypatch.setattr(manager.persistence, "_maintain_run_index_page", observe_first_page)
    release, holder = _hold_creation_guard(manager)
    try:
        started = time.monotonic()
        report = manager.list_runs_for_root_report(run_id)
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, f"根列表在创建锁后面等了 {elapsed:.2f}s"
        pending = [error for error in report.load_errors if error.get("pending")]
        if [error["run_ids"] for error in pending] != [[run_id]]:
            pytest.fail(f"根列表未准确报告待处理运行 {run_id}，完整报告 {report!r}", pytrace=False)
        assert pending[0]["error_type"] == "SubagentRunIndexUnavailable"
        assert manager.persistence.run_index.readiness()["pending"], "读路径不在锁外点修"
        foreground_read_done.set()
        assert first_page_done.wait(5), manager.persistence._run_index_maintenance_report
        assert first_errors == [{"run_id": run_id, "error_type": "SubagentCreationGuardBusy"}], (
            first_errors, manager.persistence._run_index_maintenance_report,
        )
    finally:
        try:
            release.set()
            holder.join(5)
            assert not holder.is_alive()
        finally:
            foreground_read_done.set()
            resume_maintenance.set()
            _join_maintenance(manager)
    assert not manager.persistence.run_index.readiness()["pending"], "单飞后台维护在锁空出后完成点修"
    assert not [error for error in manager.list_runs_for_root_report(run_id).load_errors if error.get("pending")]


def test_closeout_holding_creation_guard_still_recovers_pending_inline(tmp_path, monkeypatch):
    manager, run_id = _published_pending_run(tmp_path, monkeypatch)
    with manager.creation_guard():
        report = manager.list_runs_for_root_report(run_id)
    assert not [error for error in report.load_errors if error.get("pending")]
    assert not manager.persistence.run_index.readiness()["pending"]
    _join_maintenance(manager)


def test_tolerant_current_runs_never_wait_on_creation_guard(tmp_path, monkeypatch):
    manager, _run_id = _published_pending_run(tmp_path, monkeypatch)
    release, holder = _hold_creation_guard(manager)
    try:
        started = time.monotonic()
        manager.persistence.list_current_runs_report(tolerate_pending=True)
        assert time.monotonic() - started < 0.5
    finally:
        release.set()
        holder.join(5)
    _join_maintenance(manager)


def test_run_index_uses_wal(tmp_path):
    index = SubagentRunIndex(tmp_path)
    with index.connect() as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    reader = SubagentRunIndex(tmp_path, read_only=True)
    assert reader.readiness() == {"complete": True, "pending": False}


def test_readonly_committed_uses_busy_timeout_when_waiting_and_respects_nonblocking(tmp_path):
    from agent_py_agent.agent.io import sqlite_pool

    index = SubagentRunIndex(tmp_path)
    sqlite_pool.invalidate(index.path)
    with index.committed() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)

    # Cold open inside nonblocking_sqlite_checkout() must fail fast (busy_timeout=0),
    # then restore 5000ms before returning the entry to the shared idle pool.
    sqlite_pool.invalidate(index.path)
    with sqlite_pool.nonblocking_sqlite_checkout(), index.committed() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (0,)
    with index.committed() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)

    cold = SubagentRunIndex(tmp_path, read_only=True)
    sqlite_pool.invalidate(cold.path)
    with sqlite_pool.nonblocking_sqlite_checkout(), cold.committed() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (0,)
    with cold.committed() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)


def test_concurrent_cold_readonly_reads_and_writers_tolerate_wal_recovery(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.io import sqlite_pool

    index = SubagentRunIndex(tmp_path)
    index.upsert(_task(tmp_path, "run-seed", "root-seed"))
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_PROCESS_COUNT", 0)
    monkeypatch.setattr(sqlite_pool, "SQLITE_CACHE_PER_DB_COUNT", 0)
    sqlite_pool.invalidate(index.path)

    barrier = threading.Barrier(6)

    def writer(worker_id: int) -> None:
        barrier.wait(timeout=10)
        for step in range(25):
            index.upsert(_task(tmp_path, f"run-w{worker_id}-{step}", "root-seed"))

    def reader() -> None:
        barrier.wait(timeout=10)
        for _ in range(25):
            assert index.readiness()["complete"] is True
            assert index.stop_readiness()["complete"] is True
            committed, _pending = index.request_ids_with_pending(("root-seed",), "", None)
            assert "run-seed" in committed

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(writer, i) for i in range(2)] + [pool.submit(reader) for _ in range(4)]
        for future in futures:
            future.result(timeout=30)
