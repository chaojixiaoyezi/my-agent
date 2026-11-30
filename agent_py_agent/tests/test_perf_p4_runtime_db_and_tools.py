"""Perf-P4 regressions: runtime.db SQLITE_BUSY bounded retries, tool settlement stall avoidance,
lock-free blob sweeping, and narrowed CG/CG_BARRIER guard scope in create_subagents.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import orchestration_tools
from agent_py_agent.agent.agent_core.orchestration.create_constraints import (
    _persist_delegation_scope,
)
from agent_py_agent.agent.agent_core.orchestration.delegation_constraints import (
    StructuredDelegationConstraints,
)
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.runtime_mixin import _bind_main_agent_authority
from agent_py_agent.agent.local_storage.tool_operations import (
    TOOL_OPERATION_SUCCEEDED,
    ToolOperationClaimRequest,
    ToolOperationCompletionRequest,
    new_tool_operation_holder,
)
from agent_py_agent.agent.runtime_db import managed_operation_store as managed
from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.agent.runtime_db import repository as runtime_repository
from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services import base as subagent_base_service
from agent_py_agent.agent.subagents.services.run_authority import write_create_run_authority
from agent_py_agent.agent.tooling import tool_operation_coordinator as coordinator
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import (
    ToolOperationExecutionRequest,
    execute_tool_operation,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.support.ci_host_context_fixtures import bind_local_task
from agent_py_agent.tests.test_decision_settings import host_at
from agent_py_agent.tests.test_orchestration_create_subagents_items import (
    _agent as _base_test_agent,
)
from agent_py_agent.tests.test_tool_operation_managed_gate import (
    _direct_register_chain,
    _repo,
)


def _sqlite_busy_error(message: str = "database is locked") -> sqlite3.OperationalError:
    err = sqlite3.OperationalError(message)
    err.sqlite_errorcode = sqlite3.SQLITE_BUSY
    err.sqlite_errorname = "SQLITE_BUSY"
    return err


def _persisted_child_thread_stems(agent) -> set[str]:
    threads_dir = agent.conversation_store.storage.threads_dir
    stems: set[str] = set()
    for path in threads_dir.glob("*.json"):
        payload = json.loads(path.read_text(encoding="utf-8"))
        metadata = payload.get("metadata") if isinstance(payload, dict) else None
        if (isinstance(metadata, dict) and metadata.get("agent_run_id")) or "agent" in path.stem:
            stems.add(path.stem)
    return stems


def _make_orchestration_agent(tmp_path):
    host = host_at(tmp_path)
    host.home_paths.owner_home_dir = resolve_owner_home(
        host.home_paths.root,
        OwnerIdentity(
            provider=host.home_paths.owner_provider,
            owner_kind=host.home_paths.owner_kind,
            owner_id=host.home_paths.owner_id,
        ),
    ).home_dir
    thread = host.conversation_store.threads.get_or_create(
        {"canonical_user_id": "owner-p4", "owner_id": host.home_paths.owner_id}
    )
    agent = _base_test_agent()
    agent.config = host.config
    agent.config.enable_subagents = True
    agent.config.max_subagents = 10
    agent.home_paths = host.home_paths
    agent.backend = host.backend
    agent.conversation_store = host.conversation_store
    agent.scheduler_repository = SchedulerRepository(
        tmp_path / "scheduler",
        owner_provider=host.home_paths.owner_provider,
        owner_kind=host.home_paths.owner_kind,
        owner_id=host.home_paths.owner_id,
    )
    agent.capability_config = host.capability_config
    agent._model_profile_backends = {}
    manager = SubAgentManager(
        tmp_path / "subagents",
        workspace_root=tmp_path,
        owner_id=host.home_paths.owner_id,
        owner_home_dir=host.home_paths.owner_home_dir,
        execution_mode="managed",
    )
    manager.conversation_store = host.conversation_store
    agent.subagents = manager
    repo = manager.runtime_db
    bind_local_task(agent, thread.thread_id, "root-task")
    agent._current_run_params = _bind_main_agent_authority(
        agent,
        RunParams(
            request_id="root-task",
            run_id="root-task",
            task_id="root-task",
            context_scope="conversation",
            task_attributes={
                "conversation_thread_id": thread.thread_id,
                "conversation_task_id": "root-task",
            },
        ),
    )
    assert agent.conversation_store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "root-task",
            "reason": "perf_p4_test",
            "lease_seconds": 60,
        }
    ) is not None
    return agent, manager, repo, host.home_paths.owner_id


# ---------------------------------------------------------------------------
# 1. Single-tx delegation scope + skip redundant save + SQLITE_BUSY deferral
# ---------------------------------------------------------------------------


def test_record_run_creation_persists_delegation_scope_in_single_tx_and_skips_double_save(tmp_path, monkeypatch):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)

    authority_conn_calls = []
    record_kwargs_seen = []
    real_conn = repo._runtime_connection
    real_record = repo.record_run_creation
    in_record = {"active": False}

    @contextmanager
    def counted_conn(*args, **kwargs):
        if in_record["active"]:
            authority_conn_calls.append(1)
        with real_conn(*args, **kwargs) as conn:
            yield conn

    def wrapped_record(*args, **kwargs):
        record_kwargs_seen.append(kwargs)
        in_record["active"] = True
        try:
            return real_record(*args, **kwargs)
        finally:
            in_record["active"] = False

    monkeypatch.setattr(repo, "_runtime_connection", counted_conn)
    monkeypatch.setattr(repo, "record_run_creation", wrapped_record)

    save_calls = []
    real_save = manager.save

    def counted_save(task, *args, **kwargs):
        save_calls.append(task.id)
        return real_save(task, *args, **kwargs)

    monkeypatch.setattr(manager, "save", counted_save)

    persist_scope_calls = []
    monkeypatch.setattr(
        "agent_py_agent.agent.agent_core.orchestration.create_constraints._persist_delegation_scope",
        lambda *a, **kw: persist_scope_calls.append(1),
    )

    monkeypatch.setattr(
        orchestration_tools,
        "publish_created_subagents",
        lambda req: SimpleNamespace(auto_start={"status": "not_attempted"}, conversation_bind_errors=[]),
    )

    scope = {"max_cumulative_children": 3, "prohibited_actions": ["git_push"]}
    outcome = orchestration_tools.execute_create_subagents_service(
        agent,
        {
            "items": [
                {
                    "goal": "inspect repository layout",
                    "thought": "read files",
                    "plan": ["inspect"],
                    "delegation_constraints": scope,
                    "attributes": {"work_scope_key": "scope-1"},
                }
            ]
        },
    )
    assert outcome.ok, outcome.output
    # record_run_creation handled delegation_scope in a single connection/transaction:
    assert len(record_kwargs_seen) == 1
    assert "delegation_scope" in record_kwargs_seen[0]
    assert len(authority_conn_calls) == 1
    assert persist_scope_calls == []
    # create_run -> _finalize_created_task saved once; _save_created_items did NOT save a second time:
    assert len(save_calls) == 1

    with repo._runtime_connection() as conn:
        row = conn.execute(
            "SELECT d.granted_scope_json FROM delegations d "
            "JOIN agent_runs ar ON ar.agent_run_id = d.child_agent_run_id "
            "WHERE ar.run_id = ?",
            (save_calls[0],),
        ).fetchone()
    assert row is not None
    saved = json.loads(row["granted_scope_json"])
    assert saved["max_cumulative_children"] == 3
    assert "git_push" in saved["prohibited_actions"]


def test_direct_persist_delegation_scope_still_supported_for_legacy_callers(tmp_path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    manager = SubAgentManager(tmp_path / "subagents", workspace_root=tmp_path, owner_id="owner-p4")
    manager.runtime_db = repo
    parent = manager.create_run(goal="parent", thought="p", plan=["1"])
    child = manager.create_run(goal="child", thought="c", plan=["1"], parent_id=parent.id)
    child.attributes["delegation_constraints"] = StructuredDelegationConstraints(
        max_cumulative_children=4,
    ).to_dict()
    _persist_delegation_scope(manager, child)
    with repo._runtime_connection() as conn:
        row = conn.execute(
            "SELECT d.granted_scope_json FROM delegations d "
            "JOIN agent_runs ar ON ar.agent_run_id = d.child_agent_run_id WHERE ar.run_id = ?",
            (child.id,),
        ).fetchone()
    assert json.loads(row[0])["max_cumulative_children"] == 4


def test_record_run_creation_retries_transient_sqlite_busy_and_caps_timeout(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    sleeps = []
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 2.0)

    real_conn = repo._runtime_connection
    attempts = {"n": 0}
    observed_timeouts = []

    @contextmanager
    def flaky_conn(*args, **kwargs):
        with real_conn(*args, **kwargs) as conn:
            attempts["n"] += 1
            should_fail = attempts["n"] <= 2

            class _ObservedBeginConn:
                def __getattr__(self, name):
                    return getattr(conn, name)

                def execute(self, sql, *p, **kw):
                    if str(sql).strip().upper() == "BEGIN IMMEDIATE":
                        observed_timeouts.append(int(conn.execute("PRAGMA busy_timeout").fetchone()[0]))
                        if should_fail:
                            raise _sqlite_busy_error()
                    return conn.execute(sql, *p, **kw)

            yield _ObservedBeginConn()

    monkeypatch.setattr(repo, "_runtime_connection", flaky_conn)
    result = repo.record_run_creation(
        owner_id="owner-p4",
        goal="retry test",
        conversation_task_id="task-busy",
        run_id="run-busy",
        role="assistant",
    )
    assert result["agent_run_id"]
    assert attempts["n"] == 3
    assert len(sleeps) == 2
    assert len(observed_timeouts) == 3
    assert all(t <= recovery_guard.RUNTIME_WRITE_BUSY_TIMEOUT_MS for t in observed_timeouts)


def test_create_subagents_item0_persistent_sqlite_busy_returns_not_started_and_is_idempotent_on_retry(
    tmp_path, monkeypatch,
):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_BUSY_TIMEOUT_MS", 50)
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        orchestration_tools,
        "publish_created_subagents",
        lambda req: SimpleNamespace(auto_start={"status": "not_attempted"}, conversation_bind_errors=[]),
    )

    real_record = repo.record_run_creation
    fail_busy = {"active": True}

    def maybe_busy(*args, **kwargs):
        if fail_busy["active"]:
            raise _sqlite_busy_error("database is locked")
        return real_record(*args, **kwargs)

    monkeypatch.setattr(repo, "record_run_creation", maybe_busy)

    before_threads = _persisted_child_thread_stems(agent)
    params = {
        "items": [
            {
                "goal": "inspect file A",
                "thought": "t",
                "plan": ["p"],
                "attributes": {"work_scope_key": "idempotent-item-0"},
            }
        ]
    }
    first = orchestration_tools.execute_create_subagents_service(agent, params)
    assert first.ok is False
    assert first.error_code == "RUNTIME_DB_RECOVERY_DEFERRED"
    assert first.effect_outcome == "not_started"
    assert first.retryable is True
    assert first.result_envelope["partial_creation_possible"] is False
    assert first.result_envelope["retryable"] is True
    assert first.result_envelope["failure_stage"] == "materialization_pre_commit"
    assert manager.list_runs() == []
    assert _persisted_child_thread_stems(agent) - before_threads == set()

    # Lock clears -> retry succeeds cleanly with exactly 1 child created, idempotent on second call
    fail_busy["active"] = False
    second = orchestration_tools.execute_create_subagents_service(agent, params)
    assert second.ok is True, second.output
    runs_after_second = manager.list_runs()
    assert len(runs_after_second) == 1
    assert len(_persisted_child_thread_stems(agent) - before_threads) == 1

    third = orchestration_tools.execute_create_subagents_service(agent, params)
    assert third.ok is True, third.output
    assert [r.id for r in manager.list_runs()] == [runs_after_second[0].id]
    assert len(_persisted_child_thread_stems(agent) - before_threads) == 1


def test_create_subagents_item1_failure_still_reports_partial_creation_possible(tmp_path, monkeypatch):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: None)

    real_record = repo.record_run_creation
    calls = {"n": 0}

    def fail_on_second(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] >= 2:
            raise _sqlite_busy_error("database is locked on item 1")
        return real_record(*args, **kwargs)

    monkeypatch.setattr(repo, "record_run_creation", fail_on_second)
    before_threads = _persisted_child_thread_stems(agent)

    outcome = orchestration_tools.execute_create_subagents_service(
        agent,
        {
            "items": [
                {"goal": "task one", "thought": "t1", "plan": ["p1"], "attributes": {"work_scope_key": "k1"}},
                {"goal": "task two", "thought": "t2", "plan": ["p2"], "attributes": {"work_scope_key": "k2"}},
            ]
        },
    )
    assert outcome.ok is False
    assert outcome.effect_outcome == "unknown"
    assert outcome.result_envelope["partial_creation_possible"] is True
    assert len(manager.list_runs()) == 1
    assert len(_persisted_child_thread_stems(agent) - before_threads) == 1


def test_create_subagents_item0_real_begin_immediate_lock_leaves_zero_orphan_threads_and_retries_cleanly(
    tmp_path, monkeypatch,
):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)

    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_BUSY_TIMEOUT_MS", 5)

    before_threads = _persisted_child_thread_stems(agent)
    params = {
        "items": [
            {
                "goal": "inspect module cleanly",
                "thought": "t",
                "plan": ["p"],
                "allowed_tools": ["read_file", "get_goal", "update_goal"],
                "attributes": {
                    "work_scope_key": "real-busy-item-0",
                    "persistent_goal": "finish inspection",
                },
            }
        ]
    }
    blocker = sqlite3.connect(repo.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        first = orchestration_tools.execute_create_subagents_service(agent, params)
    finally:
        blocker.rollback()
        blocker.close()

    assert first.ok is False
    assert first.error_code == "RUNTIME_DB_RECOVERY_DEFERRED"
    assert first.effect_outcome == "not_started"
    assert first.result_envelope["partial_creation_possible"] is False
    assert _persisted_child_thread_stems(agent) - before_threads == set()
    assert list(agent.conversation_store.storage.goals_dir.glob("*.json")) == []
    assert manager.list_runs() == []
    with repo._runtime_connection() as conn:
        delegation_count = conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0]
    assert delegation_count == 0

    monkeypatch.setattr(
        orchestration_tools,
        "publish_created_subagents",
        lambda req: SimpleNamespace(auto_start={"status": "not_attempted"}, conversation_bind_errors=[]),
    )
    second = orchestration_tools.execute_create_subagents_service(agent, params)
    assert second.ok is True, second.output
    new_threads = _persisted_child_thread_stems(agent) - before_threads
    assert len(new_threads) == 1
    assert len(list(agent.conversation_store.storage.goals_dir.glob("*.json"))) == 1
    runs = manager.list_runs()
    assert len(runs) == 1
    assert runs[0].agent_thread_id in new_threads
    with repo._runtime_connection() as conn:
        delegation_count = conn.execute("SELECT COUNT(*) FROM delegations").fetchone()[0]
    assert delegation_count == 1


def test_create_subagents_item0_thread_rollback_failure_never_reports_not_started(
    tmp_path, monkeypatch,
):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_BUSY_TIMEOUT_MS", 5)

    def broken_rollback(*args, **kwargs):
        raise OSError("simulated thread unlink failure")

    monkeypatch.setattr(
        subagent_base_service.SubAgentBaseService,
        "_delete_new_agent_thread_and_goal",
        broken_rollback,
    )

    blocker = sqlite3.connect(repo.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        outcome = orchestration_tools.execute_create_subagents_service(
            agent,
            {
                "items": [
                    {
                        "goal": "inspect rollback failure",
                        "thought": "t",
                        "plan": ["p"],
                        "attributes": {"work_scope_key": "rollback-fail"},
                    }
                ]
            },
        )
    finally:
        blocker.rollback()
        blocker.close()

    assert outcome.ok is False
    assert outcome.effect_outcome == "unknown"
    assert outcome.result_envelope["partial_creation_possible"] is True
    assert manager.list_runs() == []


def test_create_run_pre_existing_thread_not_deleted_on_sqlite_busy(tmp_path, monkeypatch):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_BUSY_TIMEOUT_MS", 5)

    prepared = manager.base_service.prepare_run(
        params=subagent_base_service.CreateRunParams(
            goal="reused thread test",
            thought="t",
            plan=["p"],
            owner=agent.home_paths.owner_id,
        )
    )
    pre_existing = agent.conversation_store.threads.ensure_agent(
        {
            "thread_id": prepared.task.agent_thread_id,
            "agent_run_id": prepared.task.id,
            "canonical_user_id": agent.home_paths.owner_id,
            "owner_id": agent.home_paths.owner_id,
        }
    )
    thread_path = agent.conversation_store.storage.thread_path(pre_existing.thread_id)
    assert thread_path.exists()

    blocker = sqlite3.connect(repo.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            manager.create_run(params=prepared.params, prepared=prepared)
    finally:
        blocker.rollback()
        blocker.close()

    assert thread_path.exists()
    assert manager.list_runs() == []


def test_sqlite_attempt_busy_timeout_restores_timeout_inside_active_transaction(tmp_path):
    db_path = tmp_path / "timeout_probe.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("CREATE TABLE IF NOT EXISTS probe(x INTEGER)")
        conn.commit()
        conn.execute("BEGIN IMMEDIATE")
        assert conn.in_transaction is True
        with pytest.raises(RuntimeError, match="abort inside tx"):
            with recovery_guard.sqlite_attempt_busy_timeout(conn, 2500):
                assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 2500
                raise RuntimeError("abort inside tx")
        assert conn.in_transaction is True
        assert int(conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 30000
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def test_run_authority_does_not_stack_retry_after_exhausted_or_existing_only(tmp_path, monkeypatch):
    busy_exhausted = _sqlite_busy_error("already exhausted")
    busy_exhausted._busy_retry_exhausted = True
    assert recovery_guard.is_transient_sqlite_busy_error(busy_exhausted) is False

    agent, manager, repo, owner_id = _make_orchestration_agent(tmp_path)
    monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(runtime_repository, "RUNTIME_WRITE_BUSY_TIMEOUT_MS", 5)

    sleeps = []
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: sleeps.append(s))

    real_record = repo.record_run_creation
    authority_calls = {"n": 0}

    def counted_record(*args, **kwargs):
        authority_calls["n"] += 1
        return real_record(*args, **kwargs)

    monkeypatch.setattr(repo, "record_run_creation", counted_record)

    prepared = manager.base_service.prepare_run(
        params=subagent_base_service.CreateRunParams(
            goal="no stacked retry",
            thought="t",
            plan=["p"],
            owner=owner_id,
        )
    )
    blocker = sqlite3.connect(repo.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError) as exc_info:
            write_create_run_authority(manager, prepared.task, prepared.params)
        assert getattr(exc_info.value, "_busy_retry_exhausted", False) is True
        assert getattr(exc_info.value, "_run_authority_not_committed", False) is True
        # Outer retry_transient_sqlite_busy in write_create_run_authority must not invoke repo.record_run_creation a second time.
        assert authority_calls["n"] == 1

        existing_only_repo = RuntimeRepository(repo.db_path, existing_only=True)
        ro_manager = SimpleNamespace(runtime_db=existing_only_repo, owner_id=owner_id)
        monkeypatch.setattr(recovery_guard, "RUNTIME_WRITE_RETRY_BUDGET_SECONDS", 10.0)
        sleeps.clear()
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError) as ro_exc:
            write_create_run_authority(ro_manager, prepared.task, prepared.params)
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert sleeps == []
        assert getattr(ro_exc.value, "_run_authority_not_committed", False) is True
    finally:
        blocker.rollback()
        blocker.close()


# ---------------------------------------------------------------------------
# 2. Coordinator & ManagedOperationStore SQLITE_BUSY retry + no double-30s stall
# ---------------------------------------------------------------------------


def test_coordinator_claim_and_finish_retry_transient_sqlite_busy_idempotently(tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    store = ManagedOperationStore(repo)
    _agent_run_id, attempt_id = _direct_register_chain(repo, "run-busy", task_id="task-busy")

    sleeps = []
    monkeypatch.setattr(coordinator.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: sleeps.append(s))

    real_claim = store.claim_tool_operation
    claim_calls = {"n": 0}

    def flaky_claim(req):
        claim_calls["n"] += 1
        if claim_calls["n"] <= 2:
            raise _sqlite_busy_error()
        return real_claim(req)

    monkeypatch.setattr(store, "claim_tool_operation", flaky_claim)

    real_settle = managed._settle_operation_via_repo
    settle_calls = {"n": 0}

    def flaky_settle(*args, **kwargs):
        settle_calls["n"] += 1
        if settle_calls["n"] == 1:
            raise _sqlite_busy_error()
        return real_settle(*args, **kwargs)

    monkeypatch.setattr(managed, "_settle_operation_via_repo", flaky_settle)

    handler_runs = {"n": 0}

    def invoke():
        handler_runs["n"] += 1
        return ToolHandlerOutcome("synthetic_write", True, "done")

    outcome = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-busy",
            task_id="task-busy",
            operation_id=f"tool_call:{attempt_id}:op-1",
            tool_name="synthetic_write",
            args_hash="sha256:123",
            idempotency_key="idem-1",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=10,
            invoke=invoke,
            attempt_id=attempt_id,
        )
    )
    assert outcome.ok is True
    assert handler_runs["n"] == 1
    assert claim_calls["n"] == 3
    assert settle_calls["n"] == 2
    assert len(sleeps) == 3

    # Replay is strictly idempotent: handler never runs again
    replay = execute_tool_operation(
        ToolOperationExecutionRequest(
            store=store,
            store_required=True,
            owner_id="owner-a",
            run_id="run-busy",
            task_id="task-busy",
            operation_id=f"tool_call:{attempt_id}:op-1",
            tool_name="synthetic_write",
            args_hash="sha256:123",
            idempotency_key="idem-1",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            timeout_seconds=10,
            invoke=lambda: (_ for _ in ()).throw(AssertionError("must not rerun")),
            attempt_id=attempt_id,
        )
    )
    assert replay.ok is True and replay.handler_executed is False


def test_finish_tool_operation_does_not_burn_30s_in_mark_settle_failure_under_persistent_busy(
    tmp_path, monkeypatch,
):
    repo = _repo(tmp_path)
    store = ManagedOperationStore(repo)
    _agent_run_id, attempt_id = _direct_register_chain(repo, "run-stall", task_id="task-stall")
    claim = store.claim_tool_operation(
        ToolOperationClaimRequest(
            owner_id="owner-a",
            run_id="run-stall",
            task_id="task-stall",
            operation_id=f"tool_call:{attempt_id}:op-stall",
            tool="synthetic_write",
            args_hash="sha256:stall",
            idempotency_key="idem-stall",
            idempotency_scope="operation",
            idempotency_namespace="ns",
            holder=new_tool_operation_holder(),
            lease_expires_at=time.time() + 600,
            attempt_id=attempt_id,
        )
    )
    assert claim.action == "execute"

    # Tighten timeouts for fast test execution and verify mark_settle_failure caps busy_timeout <= 500ms.
    monkeypatch.setattr(recovery_guard, "SETTLE_ADMISSION_RETRY_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(managed, "SETTLE_BUSY_TIMEOUT_MS", 50)
    monkeypatch.setattr(managed, "SETTLE_FAILURE_MARK_BUSY_TIMEOUT_MS", 1500)
    monkeypatch.setattr(recovery_guard.time, "sleep", lambda s: None)

    recorded_timeouts = []
    real_mark = managed._mark_unknown_single_transaction

    def spy_mark(*args, **kwargs):
        recorded_timeouts.append(kwargs.get("busy_timeout_ms"))
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(managed, "_mark_unknown_single_transaction", spy_mark)

    blocker = sqlite3.connect(repo.db_path)
    blocker.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    try:
        with pytest.raises(sqlite3.OperationalError):
            store.finish_tool_operation(
                ToolOperationCompletionRequest(
                    owner_id="owner-a",
                    run_id="run-stall",
                    operation_id=claim.record.operation_id,
                    holder_id=claim.record.holder_id,
                    generation=claim.record.generation,
                    status=TOOL_OPERATION_SUCCEEDED,
                    result={"ok": True},
                    error_code="",
                )
            )
    finally:
        blocker.rollback()
        blocker.close()
    elapsed = time.monotonic() - started
    assert elapsed < 2.0, f"persistent SQLITE_BUSY stalled too long: {elapsed:.2f}s"
    assert recorded_timeouts == [500]
    with repo._runtime_connection() as conn:
        row = conn.execute(
            "SELECT status FROM tool_operations WHERE operation_id = ?",
            (claim.record.operation_id,),
        ).fetchone()
    assert row["status"] == "EXECUTING"


# ---------------------------------------------------------------------------
# 3. sweep_tool_result_blobs does NOT hold BEGIN IMMEDIATE across listdir/lstat/unlink
# ---------------------------------------------------------------------------


def test_sweep_tool_result_blobs_performs_fs_io_outside_begin_immediate(tmp_path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    _, orphaned_blob = blobs.externalize_tool_result({"output": "orphan-" * 500}, min_chars=1)
    _, stray_blob = blobs.externalize_tool_result({"output": "stray-" * 500}, min_chars=1)
    assert orphaned_blob is not None and stray_blob is not None
    blobs.write_tool_result_blob(tmp_path, orphaned_blob)
    blobs.write_tool_result_blob(tmp_path, stray_blob)

    old_stamp = time.time() - blobs.TOOL_RESULT_BLOB_GRACE_SECONDS - 120
    for b in (orphaned_blob, stray_blob):
        path = tmp_path.joinpath(*blobs._parts(b.digest))
        os.utime(path, (old_stamp, old_stamp))

    with repo.transaction() as conn:
        conn.execute(
            "INSERT INTO tool_operation_result_blob_orphans(blob_ref, orphaned_at) VALUES (?, ?)",
            (orphaned_blob.ref, old_stamp),
        )

    probe_states = []
    real_listdir = blobs.os.listdir
    real_lstat = blobs.os.lstat
    real_unlink = blobs.os.unlink

    def assert_no_write_lock(op_name):
        other = sqlite3.connect(repo.db_path, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()
        probe_states.append(op_name)

    monkeypatch.setattr(blobs.os, "listdir", lambda p: (assert_no_write_lock("listdir"), real_listdir(p))[1])
    monkeypatch.setattr(blobs.os, "lstat", lambda p: (assert_no_write_lock("lstat"), real_lstat(p))[1])
    monkeypatch.setattr(blobs.os, "unlink", lambda p: (assert_no_write_lock("unlink"), real_unlink(p))[1])

    conn = sqlite3.connect(repo.db_path)
    try:
        cursor, complete, items, deleted, released = blobs.sweep_tool_result_blobs(
            conn,
            tmp_path,
            cursor=int(stray_blob.digest[:2], 16),
            max_files=10,
            now=time.time(),
        )
        assert not conn.in_transaction
        remaining = conn.execute("SELECT blob_ref FROM tool_operation_result_blob_orphans").fetchall()
    finally:
        conn.close()

    assert "listdir" in probe_states
    assert "lstat" in probe_states
    assert "unlink" in probe_states
    assert deleted == 2 and released > 0
    assert complete is True and items >= 2
    assert remaining == []
    assert not tmp_path.joinpath(*blobs._parts(orphaned_blob.digest)).exists()
    assert not tmp_path.joinpath(*blobs._parts(stray_blob.digest)).exists()


# ---------------------------------------------------------------------------
# 4. orchestration_tools does NOT hold CG_BARRIER/CG during non-critical prep/publish
# ---------------------------------------------------------------------------


def test_create_subagents_keeps_prep_stale_refresh_and_publish_outside_guard(tmp_path, monkeypatch):
    agent, manager, repo, _owner_id = _make_orchestration_agent(tmp_path)

    guard_depth = [0]
    real_root_guard = manager.root_creation_guard
    real_creation_guard = manager.creation_guard

    @contextmanager
    def tracked_root_guard(root_id, *, blocking=True):
        with real_root_guard(root_id, blocking=blocking):
            guard_depth[0] += 1
            try:
                yield
            finally:
                guard_depth[0] -= 1

    @contextmanager
    def tracked_creation_guard(*, blocking=True):
        with real_creation_guard(blocking=blocking):
            guard_depth[0] += 1
            try:
                yield
            finally:
                guard_depth[0] -= 1

    monkeypatch.setattr(manager, "root_creation_guard", tracked_root_guard)
    monkeypatch.setattr(manager, "creation_guard", tracked_creation_guard)

    observed_depths: dict[str, list[int]] = {"prepare": [], "apply_prep": [], "publish": []}
    real_prepare = orchestration_tools._prepare_create_subagents
    real_apply_prep = orchestration_tools._apply_creation_prep

    def spy_prepare(*args, **kwargs):
        observed_depths["prepare"].append(guard_depth[0])
        return real_prepare(*args, **kwargs)

    def spy_apply_prep(*args, **kwargs):
        observed_depths["apply_prep"].append(guard_depth[0])
        return real_apply_prep(*args, **kwargs)

    def spy_publish(req):
        observed_depths["publish"].append(guard_depth[0])
        return SimpleNamespace(auto_start={"status": "not_attempted"}, conversation_bind_errors=[])

    # Force _prepared_is_stale to return True once so we verify the stale re-prep runs OUTSIDE guard.
    stale_calls = {"n": 0}
    real_stale = orchestration_tools._prepared_is_stale

    def spy_stale(*args, **kwargs):
        stale_calls["n"] += 1
        if stale_calls["n"] == 1:
            return True
        return real_stale(*args, **kwargs)

    monkeypatch.setattr(orchestration_tools, "_prepare_create_subagents", spy_prepare)
    monkeypatch.setattr(orchestration_tools, "_apply_creation_prep", spy_apply_prep)
    monkeypatch.setattr(orchestration_tools, "publish_created_subagents", spy_publish)
    monkeypatch.setattr(orchestration_tools, "_prepared_is_stale", spy_stale)

    outcome = orchestration_tools.execute_create_subagents_service(
        agent,
        {
            "items": [
                {
                    "goal": "check guard scope",
                    "thought": "t",
                    "plan": ["p"],
                    "attributes": {"work_scope_key": "guard-scope-1"},
                }
            ]
        },
    )
    assert outcome.ok is True, outcome.output
    assert stale_calls["n"] == 2
    assert observed_depths["prepare"] == [0, 0]
    assert observed_depths["apply_prep"] == [0, 0]
    assert observed_depths["publish"] == [0]
