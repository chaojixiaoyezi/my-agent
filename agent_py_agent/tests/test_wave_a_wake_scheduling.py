"""用可控 Future 与真实任务锁核对唤醒调度的分片、让行和重试。"""

import json
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import runtime
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.owner_wake_discovery import UnfinishedTaskScan
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.settings import AgentConfig


def _scheduler(owner_home, *, entries=128):
    repo = RuntimeRepository(owner_home / "runtime.db")
    store = ConversationStore(
        owner_home / "workspace" / "runtime" / "workspaces" / "main" / "conversations",
        initialize=False,
    )
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=owner_home),
        subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=store,
        config=AgentConfig(retention_scan_slice_entries=entries, retention_scan_slice_ms=1000),
    )
    return runtime.BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})


# 函数用途: 核对读盘时允许退避，结果就绪后逐片应用，关闭时撤销后续工作。
@pytest.mark.parametrize("owner_id", ["local/main", "feishu/tenant-user"])
def test_idle_owner_backs_off_during_discovery_and_applies_finished_pages(tmp_path, monkeypatch, owner_id):
    scheduler = _scheduler(tmp_path / owner_id, entries=1)
    first, final, pending_on_close = Future(), Future(), Future()
    cursor = object()
    submissions = []
    futures = iter((first, final, pending_on_close))
    applied = []

    # 函数用途: 控制每片维护的完成时刻，观察续片是否需要规划器来派。
    def submit(work, args):
        submissions.append(work)
        return next(futures)

    def apply(_agent, _repo, task_id, _snapshot, *, now):
        applied.append(task_id)
        return True

    monkeypatch.setattr(runtime, "submit_maintenance_slice", submit)
    monkeypatch.setattr(scheduler, "_reconcile_wake_candidate_safely", apply)

    assert scheduler.gateway_ready_planning_incomplete() is False
    scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
    assert scheduler.gateway_ready_planning_incomplete() is False
    first.set_result(UnfinishedTaskScan(cursor=cursor))
    assert len(submissions) == 2
    assert scheduler.gateway_ready_planning_incomplete() is False

    scheduler._advance_wake_reconcile(now=1001.0, deadline=float("inf"))
    assert len(submissions) == 2
    assert scheduler.gateway_ready_planning_incomplete() is False
    final.set_result(UnfinishedTaskScan(task_ids=("task-a", "task-b"), complete=True))
    assert scheduler.gateway_ready_planning_incomplete() is True

    scheduler._advance_wake_reconcile(now=1002.0, deadline=float("inf"))
    assert applied == ["task-a"]
    assert scheduler.gateway_ready_planning_incomplete() is True
    scheduler._advance_wake_reconcile(now=1003.0, deadline=float("inf"))
    assert applied == ["task-a", "task-b"]
    assert scheduler.gateway_ready_planning_incomplete() is False

    scheduler._advance_wake_reconcile(now=2000.0, deadline=float("inf"))
    assert scheduler.gateway_ready_planning_incomplete() is False
    pending = scheduler._wake_reconcile_job.future
    scheduler.close_gateway_ready_planning()
    assert pending.cancelled() and submissions[-1]() is None
    pending_on_close.set_result(UnfinishedTaskScan(cursor=cursor))
    assert len(submissions) == 3
    assert scheduler.gateway_ready_planning_incomplete() is False


def _stale_cancelled_task(scheduler, owner_id):
    agent = scheduler.runtime.agent
    repo, store = agent.subagents.runtime_db, agent.conversation_store
    task_id = "task-cancelled"
    run = repo.record_run_creation(
        owner_id=owner_id, goal="整理目录", conversation_task_id=task_id, run_id=task_id, role="main",
    )
    repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="cancelled", attempt_id=run["attempt_id"])
    relative_root = "tasks/2026-12-04/tidy"
    work = agent.home_paths.owner_home_dir / relative_root / "work"
    work.mkdir(parents=True)
    identity = {"request_id": task_id, "run_id": task_id, "task_id": task_id}
    (work / "run_workspace.json").write_text(json.dumps(identity), encoding="utf-8")
    state = work / "state.json"
    state.write_text(json.dumps({**identity, "status": "RUNNING", "primary_run_id": task_id}), encoding="utf-8")
    link = store.storage.tasks_dir / f"{task_id}.json"
    link.parent.mkdir(parents=True)
    link.write_text(json.dumps({
        "task_id": task_id, "status": "active", "task_path": relative_root,
        "thread_id": "thread-1", "goal": "整理目录",
    }), encoding="utf-8")
    return task_id, link, state, run


def _finish_discovery(scheduler, *, now):
    for _ in range(12):
        job = scheduler._wake_reconcile_job
        receipt = job.future.result(timeout=5)
        scheduler._advance_wake_reconcile(now=now, deadline=float("inf"))
        if receipt.cursor is None:
            return receipt, job.snapshot
    pytest.fail("真实发现切片未在预期片数内结束")


def _assert_cancelled(scheduler, link, state, run):
    assert json.loads(link.read_text(encoding="utf-8"))["status"] == "cancelled"
    assert json.loads(state.read_text(encoding="utf-8"))["status"] == "CANCELLED"
    task_run = scheduler.runtime.agent.subagents.runtime_db.get_task_run(run["task_run_id"])
    assert task_run["status"] == "cancelled" and task_run["closed_at"] > 0


@pytest.mark.parametrize("owner_ids", [("local/main", "feishu/tenant-user"), ("feishu/tenant-user", "local/main")])
def test_busy_cancellation_projection_releases_discovery_slot_and_retries(tmp_path, monkeypatch, owner_ids):
    busy_id, other_id = owner_ids
    busy, other = (_scheduler(tmp_path / owner_id) for owner_id in owner_ids)
    task_id, link, state, run = _stale_cancelled_task(busy, busy_id)
    _, other_link, other_state, other_run = _stale_cancelled_task(other, other_id)
    agent = busy.runtime.agent
    repo = agent.subagents.runtime_db
    busy_wake = dict(repo.upsert_wake(root_task_id=task_id, root_thread_id="thread-1", next_due_at=5000.0))
    completed_id = "task-completed"
    link.with_name(f"{completed_id}.json").write_text(json.dumps({
        "task_id": completed_id, "status": "completed", "thread_id": "thread-1", "goal": "整理目录",
    }), encoding="utf-8")
    completed_wake = repo.upsert_wake(root_task_id=completed_id, root_thread_id="thread-1", next_due_at=5000.0)

    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: executor)
        with agent.conversation_store.tasks.transition_guard(task_id):
            busy._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
            receipt, snapshot = _finish_discovery(busy, now=1001.0)
            assert receipt.complete is True and receipt.stop_reason == "task_lock_busy"
            assert receipt.deferred_task_ids == (task_id,)
            assert task_id not in receipt.task_ids
            assert snapshot.candidates == (completed_id,)
            assert repo.read_runtime_wake(completed_wake["wake_id"]) is None
            assert repo.read_runtime_wake(busy_wake["wake_id"]) == busy_wake
            assert json.loads(link.read_text(encoding="utf-8"))["status"] == "active"
            assert json.loads(state.read_text(encoding="utf-8"))["status"] == "RUNNING"
            assert repo.get_task_run(run["task_run_id"])["closed_at"] == 0
            assert repo.events_for_agent_run(run["agent_run_id"], event_type="status_conflict") == []
            assert busy.gateway_ready_planning_incomplete() is True

            other._advance_wake_reconcile(now=1001.0, deadline=float("inf"))
            _finish_discovery(other, now=1002.0)
            _assert_cancelled(other, other_link, other_state, other_run)

        busy._advance_wake_reconcile(now=1002.0, deadline=float("inf"))
        _finish_discovery(busy, now=1003.0)
        _assert_cancelled(busy, link, state, run)
        assert repo.read_runtime_wake(busy_wake["wake_id"]) is None


def test_c12c_open_run_cursor_yields_on_runtime_writer_contention(tmp_path, monkeypatch):
    scheduler = _scheduler(tmp_path / "local/main")
    repo = scheduler.runtime.agent.subagents.runtime_db
    task_run_ids = []
    for index in range(2):
        task_id = f"orphan-{index}"
        run = repo.record_run_creation(
            owner_id="local/main", goal="恢复孤儿任务总账", conversation_task_id=task_id, run_id=task_id, role="main",
        )
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], status="done", attempt_id=run["attempt_id"])
        task_run_ids.append(run["task_run_id"])

    read_page = RuntimeRepository.open_task_runs_page

    def one_open_run(current, **options):
        return read_page(current, **dict(options, limit=1))

    monkeypatch.setattr(RuntimeRepository, "open_task_runs_page", one_open_run)
    with ThreadPoolExecutor(max_workers=1) as executor:
        monkeypatch.setattr(runtime, "_wake_reconcile_discovery_executor", lambda: executor)
        writer = sqlite3.connect(repo.db_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            scheduler._advance_wake_reconcile(now=1000.0, deadline=float("inf"))
            receipt, _snapshot = _finish_discovery(scheduler, now=1001.0)
            assert receipt.complete and receipt.stop_reason == "runtime_db_busy"
            assert scheduler.gateway_ready_planning_incomplete() is True
            assert all(repo.get_task_run(key)["closed_at"] == 0 for key in task_run_ids)
        finally:
            writer.close()

        scheduler._advance_wake_reconcile(now=1002.0, deadline=float("inf"))
        _finish_discovery(scheduler, now=1003.0)
        assert repo.get_task_run(task_run_ids[0])["closed_at"] > 0
