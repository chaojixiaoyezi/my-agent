"""R8 回归测试：终态投影 settle 超时边界、run-index 写锁瘦身、以及 store/ready-index 争用恢复。"""

from __future__ import annotations

import errno
import json
import logging
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.concurrency.retry import bind_retry_remaining
from agent_py_agent.agent.conversation import process_events
from agent_py_agent.agent.gateway_parts import gateway_history_index, recovery
from agent_py_agent.agent.gateway_parts.io import (
    append_gateway_history_once,
    gateway_request_deadline_scope,
    locked_file_transition,
    read_json_snapshot,
    write_gateway_request,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.io.readonly_sqlite import ProjectionReadUnavailableError
from agent_py_agent.agent.io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from agent_py_agent.agent.scheduler.repository import (
    SchedulerStateError,
    SchedulerStoreBusyError,
    _read_store_bytes,
)
from agent_py_agent.agent.subagents.capability_request_expiry import (
    close_existing_capability_requests,
)
from agent_py_agent.agent.subagents.coordination import subagent_creation_guard
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import service as persistence_service
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionListReport
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loops import LaneIdle
from agent_py_agent.tests.kept_helpers import drop_kept, kept_paths


def _make_gateway_paths(tmp_path: Path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (
        paths.root,
        paths.inbox,
        paths.processing,
        paths.responses,
        paths.terminal,
        paths.failed,
        paths.root / "projection_state",
    ):
        folder.mkdir(parents=True, exist_ok=True)
    return paths


def test_repair_terminal_projections_stops_after_unprojected_settle_exceeds_slice_budget(tmp_path, monkeypatch):
    paths = _make_gateway_paths(tmp_path)
    ensure_gateway_folders(paths)
    canonicals = []
    for idx in range(3):
        req_id = f"req-stall-{idx:02d}"
        queued = write_gateway_request(paths, {"id": req_id, "kind": "ask", "prompt": "终态投影测试"})
        claim = claim_request(paths, queued)
        assert claim is not None
        canonical = recovery.terminalize_gateway_request_file(
            paths, claim.path, paths.done, req_id,
            terminal_response={"id": req_id, "status": "done", "ok": True},
        )
        drop_kept(paths.done / canonical.name)
        if kept_files.is_enabled(paths.root, scope="gateway"):
            kept_files.set_pending_cas(canonical, 1)
        canonicals.append(canonical)
    index = RecoveryPendingIndex(paths.root)
    index.refresh("terminal", paths.terminal, force=True)
    original_pending = index.page("terminal")
    assert [request_id for request_id, _ in original_pending] == [path.stem for path in canonicals]

    # 使用共享单调时钟，使 I/O 截止点与调用方的时间片一致。
    clock_now = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock_now[0])
    settle_calls: list[str] = []

    def slow_noop_settle(_paths, canonical, _payload, _context):
        settle_calls.append(canonical.stem)
        clock_now[0] += 2.05
        return ""

    monkeypatch.setattr(recovery, "_settle_committed_terminal", slow_noop_settle)

    page = {}
    projected, errors = recovery.repair_gateway_terminal_projections(
        paths, agent=None, limit=16, slice_ms=25, full_scan=True, page_report=page,
    )
    assert projected == 0 and errors == []
    assert settle_calls == [canonicals[0].stem]
    assert page["budget_exhausted"] and page["scan_pending"]
    cursor = paths.root / "projection_state" / "terminal_cursor.json"
    cursor_payload = (
        recovery._KEPT_TERMINAL_CURSORS[cursor]
        if kept_files.is_enabled(paths.root, scope="gateway")
        else read_json_snapshot(cursor).payload
    )
    assert cursor_payload["last_name"] == canonicals[0].name
    assert index.page("terminal") == original_pending
    assert not kept_paths(paths.done, "*.json")


def test_close_existing_capability_requests_and_metadata_mutation_honor_retry_deadline(tmp_path):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    child = manager.create_run(goal="cap-child")
    entered_guard = threading.Event()
    release_guard = threading.Event()

    def hold_creation_guard():
        with subagent_creation_guard(manager.workspace):
            entered_guard.set()
            release_guard.wait(5)

    holder = threading.Thread(target=hold_creation_guard, daemon=True)
    holder.start()
    try:
        assert entered_guard.wait(5)
        deadline = time.monotonic() + 0.05
        with bind_retry_remaining(lambda: max(0.0, deadline - time.monotonic())):
            started = time.monotonic()
            with pytest.raises(BlockingIOError):
                close_existing_capability_requests(
                    manager.workspace,
                    "parent-1",
                    "parent_turn_ended",
                    {child.id: ("cap-1",)},
                )
            assert time.monotonic() - started < 0.5
    finally:
        release_guard.set()
        holder.join(5)

    entered_meta = threading.Event()
    release_meta = threading.Event()
    guard_path = persistence_service._canonical_state_guard_path(manager.workspace, child)

    def hold_canonical_guard():
        with locked_json_path(guard_path):
            entered_meta.set()
            release_meta.wait(5)

    meta_holder = threading.Thread(target=hold_canonical_guard, daemon=True)
    meta_holder.start()
    try:
        assert entered_meta.wait(5)
        deadline = time.monotonic() + 0.05
        with bind_retry_remaining(lambda: max(0.0, deadline - time.monotonic())):
            started = time.monotonic()
            with pytest.raises(BlockingIOError):
                persistence_service.mutate_existing_subagent_metadata(
                    manager.workspace,
                    child.id,
                    lambda task: None,
                )
            assert time.monotonic() - started < 0.5
    finally:
        release_meta.set()
        meta_holder.join(5)

    # 验证 .run-index.sqlite3 写锁（writer guard / BEGIN IMMEDIATE）也服从 retry_remaining_seconds 截止期限。
    entered_idx = threading.Event()
    release_idx = threading.Event()

    def hold_run_index_write():
        with manager.persistence.run_index.connect(write=True):
            entered_idx.set()
            release_idx.wait(5)

    idx_holder = threading.Thread(target=hold_run_index_write, daemon=True)
    idx_holder.start()
    try:
        assert entered_idx.wait(5)
        deadline = time.monotonic() + 0.05
        with bind_retry_remaining(lambda: max(0.0, deadline - time.monotonic())):
            started = time.monotonic()
            with pytest.raises(BlockingIOError):
                close_existing_capability_requests(
                    manager.workspace,
                    "parent-1",
                    "parent_turn_ended",
                    {child.id: ("cap-1",)},
                )
            assert time.monotonic() - started < 0.5
    finally:
        release_idx.set()
        idx_holder.join(5)

    # 验证 yield 体内部抛出 BlockingIOError 时绝不被锁获取重试循环捕获或二次 yield。
    reducer_calls = 0

    def fail_inside_body(_task):
        nonlocal reducer_calls
        reducer_calls += 1
        raise BlockingIOError("inner body error")

    deadline = time.monotonic() + 1.0
    with bind_retry_remaining(lambda: max(0.0, deadline - time.monotonic())):
        with pytest.raises(BlockingIOError, match="inner body error"):
            persistence_service.mutate_existing_subagent_metadata(
                manager.workspace,
                child.id,
                fail_inside_body,
            )
    assert reducer_calls == 1


def test_gateway_history_index_append_honors_cleanup_deadline(tmp_path):
    paths = _make_gateway_paths(tmp_path)
    index = gateway_history_index.GatewayHistoryIndex(paths)
    index.transition.parent.mkdir(parents=True, exist_ok=True)
    entered = threading.Event()
    release = threading.Event()

    def hold_transition():
        with locked_file_transition(index.transition):
            entered.set()
            release.wait(5)

    holder = threading.Thread(target=hold_transition, daemon=True)
    holder.start()
    try:
        assert entered.wait(5)
        started = time.monotonic()
        with pytest.raises(BlockingIOError):
            index.append({"id": "req-hist-timeout", "status": "completed"}, deadline=time.monotonic() + 0.05)
        assert time.monotonic() - started < 0.5

        with gateway_request_deadline_scope(0.05, cleanup=True):
            started = time.monotonic()
            with pytest.raises(BlockingIOError):
                append_gateway_history_once(paths, {"id": "req-hist-scope", "status": "completed"})
            assert time.monotonic() - started < 0.5
    finally:
        release.set()
        holder.join(5)


def test_project_terminals_once_defers_retryable_projection_unavailable_only(tmp_path, monkeypatch):
    paths = _make_gateway_paths(tmp_path)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace(retention_scan_slice_ms=25))
    dispatcher._terminal_projection_startup = False
    dispatcher._projection_page_active = False
    dispatcher._projection_progress = None

    err = ProjectionReadUnavailableError("sqlite busy", reason="sqlite_busy", retryable=True)
    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", lambda *_a, **_k: (_ for _ in ()).throw(err))

    dispatcher._project_terminals_once()
    assert dispatcher._projection_busy_deferral_streak == 1
    dispatcher._project_terminals_once()
    assert dispatcher._projection_busy_deferral_streak == 2

    with pytest.raises(ProjectionReadUnavailableError):
        dispatcher._project_terminals_once()
    assert dispatcher._projection_busy_deferral_streak == 0

    non_retryable = ProjectionReadUnavailableError("corrupt", reason="schema_corrupt", retryable=False)
    monkeypatch.setattr(gateway_loops, "repair_gateway_terminal_projections", lambda *_a, **_k: (_ for _ in ()).throw(non_retryable))
    with pytest.raises(ProjectionReadUnavailableError):
        dispatcher._project_terminals_once()


def test_run_index_uses_full_sync_wal_bounded_journal_and_preserves_pool_on_backfill(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    index = manager.persistence.run_index
    with index.connect(write=True) as db:
        assert str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert db.execute("PRAGMA journal_size_limit").fetchone()[0] == SQLITE_JOURNAL_SIZE_LIMIT_BYTES

    bumps = []
    orig_bump = index._pool.bump_generation
    monkeypatch.setattr(index._pool, "bump_generation", lambda: (bumps.append(1), orig_bump())[1])
    with index.connect(write=True) as db:
        db.execute("UPDATE meta SET value=0 WHERE key='complete'")
    report = index.backfill(manager.load, batch_size=8)
    assert report["complete"] is True
    assert bumps == []


def test_heartbeat_upsert_skips_unchanged_membership_and_unchanged_locators(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    task = manager.create_run(goal="heartbeat-perf")
    index = manager.persistence.run_index

    with index.committed() as db:
        seq_before = index._stop_dirty_seq(db)

    locator_writes: list[Path] = []
    orig_write = persistence_service.write_private_json_file_atomic

    def spy_write(path, payload, *args, **kwargs):
        locator_writes.append(Path(path))
        return orig_write(path, payload, *args, **kwargs)

    monkeypatch.setattr(persistence_service, "write_private_json_file_atomic", spy_write)
    # 1) 心跳推进 updated_at 时：不重写未变更 membership，不触发额外 membership 触发器。
    task.updated_at = (task.updated_at or 0.0) + 1.0
    manager.save(task)

    with index.committed() as db:
        seq_after = index._stop_dirty_seq(db)
    # 仅 runs 更新触发 1 次 stop_dirty_runs_update，不再触发 membership delete + insert 两次额外触发器。
    assert seq_after - seq_before <= 1
    assert index.stop_readiness()["stop_ready"] is True

    # 2) locator 内容未变时的重复持久化（例如同时间戳重保存）跳过冗余原子重写与 fsync。
    locator_writes.clear()
    manager.save(task)
    assert not [p for p in locator_writes if p.name in ("task.json", "run.json")], (
        f"未变更的 locator 不应重刷 fsync: {locator_writes}"
    )


def test_backfill_stop_obligations_skips_write_lock_when_ready_and_maintains_across_transient_pending(
    tmp_path, monkeypatch,
):
    manager = SubAgentManager(tmp_path / "runs", workspace_root=tmp_path)
    manager.create_run(goal="stop-ready")
    service = manager.persistence
    index = service.run_index

    write_connects = []
    orig_connect = index.connect

    def spy_connect(*, write: bool = False):
        if write:
            write_connects.append(write)
        return orig_connect(write=write)

    monkeypatch.setattr(index, "connect", spy_connect)
    ready_report = index.backfill_stop_obligations(manager.load, batch_size=16)
    assert ready_report["stop_ready"] is True
    assert write_connects == []

    monkeypatch.setattr(index, "connect", orig_connect)
    calls = [0]
    results = [
        {"complete": True, "pending": True, "stop_ready": False, "stop_remaining": 1, "remaining": 0,
         "errors": [{"run_id": "r1", "error_type": "PendingCanonicalCommit"}]},
        {"complete": True, "pending": False, "stop_ready": True, "stop_remaining": 0, "remaining": 0, "errors": []},
    ]

    def fake_backfill(*, batch_size=64, commit=None):
        idx = min(calls[0], len(results) - 1)
        calls[0] += 1
        return results[idx]

    monkeypatch.setattr(service, "backfill_run_index", fake_backfill)
    service._maintain_run_index()
    assert calls[0] == 2
    assert service._run_index_maintenance_report["stop_ready"] is True
    assert service._run_index_maintenance_report["errors"] == []


def test_reconcile_process_completions_retries_and_suppresses_single_tick_scan_incomplete(tmp_path, caplog):
    owner_home = tmp_path / "owner"
    owner_home.mkdir(parents=True, exist_ok=True)
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path / "conv"))
    agent = SimpleNamespace(
        conversation_store=store,
        config=SimpleNamespace(background_process_notifications=True),
        home_paths=SimpleNamespace(owner_home_dir=owner_home),
        effective_workspace_root=str(owner_home),
    )
    process_root = process_events._agent_process_root(agent)
    assert process_root is not None
    process_root.mkdir(parents=True, exist_ok=True)
    incomplete_err = {
        "error_type": "ProcessSessionScanIncomplete",
        "error_code": "PROCESS_SESSION_LIST_INCOMPLETE",
        "message": "process_session_scan_budget_exceeded: deadline",
    }

    with process_events._PROCESS_COMPLETION_PRUNE_LOCK:
        process_events._PROCESS_SCAN_INCOMPLETE_STREAK.pop(str(process_root), None)

    reports = iter([
        ProcessSessionListReport([], [incomplete_err]),
        ProcessSessionListReport([], []),
    ])

    orig = process_events._pending_completion_report
    orig_has_sessions = process_events.process_root_has_sessions
    try:
        process_events.process_root_has_sessions = lambda _root: True
        process_events._pending_completion_report = lambda *_a, **_k: next(reports)
        with caplog.at_level(logging.WARNING):
            assert process_events.reconcile_process_completions(agent) == 0
        assert not [r for r in caplog.records if "PROCESS_COMPLETION_STORE_ERRORS" in r.getMessage()]

        # 若重试后仍为单拍 PROCESS_SESSION_LIST_INCOMPLETE：首拍降级调试日志，连续两拍才报警。
        process_events._pending_completion_report = lambda *_a, **_k: ProcessSessionListReport([], [incomplete_err])
        with caplog.at_level(logging.WARNING):
            assert process_events.reconcile_process_completions(agent) == 0
            assert not [r for r in caplog.records if "PROCESS_COMPLETION_STORE_ERRORS" in r.getMessage()]
            assert process_events.reconcile_process_completions(agent) == 0
            assert len([r for r in caplog.records if "PROCESS_COMPLETION_STORE_ERRORS" in r.getMessage()]) == 1

        # 非 scan_incomplete 的真实解析错误仍首拍立即报警。
        real_err = {"error_type": "JSONDecodeError", "error_code": "PROCESS_SESSION_CORRUPT", "message": "bad json"}
        process_events._pending_completion_report = lambda *_a, **_k: ProcessSessionListReport([], [real_err])
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert process_events.reconcile_process_completions(agent) == 0
            assert len([r for r in caplog.records if "PROCESS_COMPLETION_STORE_ERRORS" in r.getMessage()]) == 1
    finally:
        process_events._pending_completion_report = orig
        process_events.process_root_has_sessions = orig_has_sessions


def test_background_main_and_scheduler_store_busy_handling(tmp_path, monkeypatch, capsys):
    store_path = tmp_path / "scheduler.json"
    store_path.write_text("{}", encoding="utf-8")

    def busy_read(_path):
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    from agent_py_agent.agent.scheduler import repository as sched_repo

    monkeypatch.setattr(sched_repo, "read_atomic_store_bytes", busy_read)
    with pytest.raises(SchedulerStoreBusyError) as caught:
        _read_store_bytes(store_path)
    assert isinstance(caught.value, SchedulerStateError)
    assert caught.value.error_code == "SCHEDULER_STORE_BUSY"
    assert caught.value.errno == errno.EAGAIN

    loop = object.__new__(gateway_loops._BackgroundMainSupervisor)
    failed_calls = []
    loop._lane_retry = SimpleNamespace(failed=lambda label, tid, exc, **kw: failed_calls.append((label, tid, exc)))
    loop._record_thread_failure("owner-a", "thread-1", caught.value)
    err = capsys.readouterr().err
    assert len(failed_calls) == 1
    assert "[gateway-loop-error]" not in err


def test_ready_index_lane_deferred_step_waits_without_instant_ready_wake_spin(tmp_path):
    paths = _make_gateway_paths(tmp_path)
    dispatcher = SimpleNamespace(paths=paths, _ready_index_deferral_streak=1)
    lanes = gateway_loops._DispatcherMaintenanceLanes(dispatcher)
    step_times: list[float] = []

    def fake_step():
        step_times.append(time.monotonic())
        if len(step_times) == 1:
            dispatcher._ready_index_deferral_streak = 1
            lanes._ready_wake.set()
            return 0.15
        dispatcher._ready_index_deferral_streak = 0
        lanes._stop.set()
        return LaneIdle(0.15)

    worker = threading.Thread(target=lanes._run, args=(gateway_loops._READY_INDEX_SITE, fake_step), daemon=True)
    worker.start()
    try:
        worker.join(timeout=5)
    finally:
        lanes.stop(2)
    assert len(step_times) >= 2
    assert step_times[1] - step_times[0] >= 0.12
