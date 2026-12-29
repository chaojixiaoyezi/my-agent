"""W7 回归单测：覆盖 #28–#33 租约心跳/获取、RuntimeDB 重开/并发闭环、批次缓存隔离与目标续跑韧性。"""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends.errors import (
    ProviderQueueTimeoutError,
    ProviderStreamIncompleteError,
    ProviderTransientError,
)
from agent_py_agent.agent.concurrency.interrupt import (
    is_interrupted,
    register_interruptible,
)
from agent_py_agent.agent.conversation import FakeDeliveryService, store_io, store_tasks
from agent_py_agent.agent.conversation.background_goal import (
    GoalContinuationDependencies,
    continue_goal_after_report,
)
from agent_py_agent.agent.conversation.goal_clock import GoalClockGroup
from agent_py_agent.agent.conversation.goal_progress_fuse import FUSE_METADATA_KEY
from agent_py_agent.agent.conversation.goal_runtime import raise_goal_continuation_wake
from agent_py_agent.agent.conversation.models import (
    BackgroundMainAgentReport,
    ThreadGoal,
    WakeSignal,
)
from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunClaimHeartbeat,
    conversation_claim_interrupt_name,
)
from agent_py_agent.agent.conversation.runtime import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    _background_goal_dependencies,
    _complete_wake_report,
    _handle_nonquota_wake_error,
    _select_same_reason_wake_batch,
    _select_successful_completion_batch,
    ensure_goal_progress_continuation,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.task_run_closeout import settle_terminal_task_run
from agent_py_agent.agent.conversation.technical_continuation import (
    WAKE_REASON,
    claim_wake,
    receipt_for,
    record_closeout,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.run_creation import RunCreation, create_run_chain
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.tool_work import execute_scheduled_tool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import EffectResolverPolicy, ToolRuntimePolicy


def _make_thread(store: ConversationStore, cid: str = "conv-w7"):
    return store.threads.get_or_create(
        {
            "canonical_user_id": "owner-w7",
            "channel": "internal",
            "channel_conversation_id": cid,
            "channel_user_id": "owner-w7",
            "now": 10.0,
        }
    )


def _closeout_events(repo: RuntimeRepository, task_run_id: str) -> list[dict]:
    with repo._runtime_connection() as conn:
        rows = conn.execute(
            "SELECT event_type, payload_json FROM runtime_events "
            "WHERE task_run_id = ? ORDER BY created_at, event_id",
            (task_run_id,),
        ).fetchall()
    return [
        {"event_type": row["event_type"], "data": json.loads(row["payload_json"])}
        for row in rows
    ]


# ------------------------------------------------------------------ #28


def test_heartbeat_stop_before_start_and_post_stop_rearm_do_not_leak():
    renew_calls: list[dict] = []

    class _FakeClaims:
        def renew(self, req: dict) -> dict:
            renew_calls.append(dict(req))
            return {"claim_id": req["claim_id"]}

    hb = ConversationRunClaimHeartbeat(
        {
            "store": SimpleNamespace(claims=_FakeClaims()),
            "thread_id": "thread-stop-first",
            "claim_id": "claim-stop-first",
            "lease_seconds": 30,
            "interval_seconds": 0.05,
        }
    )
    hb.stop()
    assert not hb.is_alive()
    assert hb._pending is None
    assert hb._done.is_set()

    hb.start()
    assert not hb.is_alive()
    assert hb._pending is None
    time.sleep(0.12)
    assert renew_calls == []


def test_heartbeat_concurrent_stop_during_in_flight_renew_prevents_rearm():
    entered, release = threading.Event(), threading.Event()
    start_calls: list[str] = []

    class _SlowClaims:
        def renew(self, req: dict) -> dict:
            entered.set()
            release.wait(3.0)
            return {"claim_id": req["claim_id"]}

    hb = ConversationRunClaimHeartbeat(
        {
            "store": SimpleNamespace(claims=_SlowClaims()),
            "thread_id": "thread-race",
            "claim_id": "claim-race",
            "lease_seconds": 30,
            "interval_seconds": 0.05,
        }
    )
    orig_start = hb.start

    def tracked_start() -> None:
        start_calls.append("start")
        orig_start()

    hb.start = tracked_start  # type: ignore[method-assign]
    hb.start()
    assert entered.wait(3.0)
    stopper = threading.Thread(target=hb.stop, daemon=True)
    stopper.start()
    time.sleep(0.05)
    assert stopper.is_alive()
    release.set()
    stopper.join(3.0)
    hb.join(3.0)
    assert not stopper.is_alive()
    assert not hb.is_alive()
    assert start_calls == ["start"]


@pytest.mark.parametrize(
    "bad_owner",
    [
        {},
        None,
        "invalid-string",
        ["list"],
        {"pid": "not-an-int"},
        {"host_id": "host-only", "pid": 123},
        {"host_id": "host-only", "pid": True, "start_time": 1},
    ],
)
def test_claim_acquire_handles_malformed_owner_process_without_crashing(tmp_path: Path, bad_owner):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-malformed")
    first = store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-1",
            "reason": "test",
            "lease_seconds": 30,
            "now": 100.0,
        }
    )
    assert first is not None
    claim_path = store.storage.background_claims_dir / f"{thread.thread_id}.json"
    record = json.loads(claim_path.read_text(encoding="utf-8"))
    record["owner_process"] = bad_owner
    claim_path.write_text(json.dumps(record), encoding="utf-8")

    # Unexpired claim waits cleanly without raising KeyError/TypeError
    assert (
        store.claims.acquire(
            {
                "thread_id": thread.thread_id,
                "task_id": "task-2",
                "reason": "test",
                "now": 110.0,
            }
        )
        is None
    )
    # Expired claim with malformed owner_process reclaims cleanly
    recovered = store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-2",
            "reason": "test",
            "now": 200.0,
        }
    )
    assert recovered is not None
    assert recovered["claim_id"] != first["claim_id"]
    assert recovered["acquisition"]["reason"] == "lease_expired"


def test_stale_finished_claim_handles_malformed_and_overflow_finished_at(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-overflow")
    claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "t1", "now": 10.0})
    assert claim is not None
    finished = store.claims.finish(
        {"thread_id": thread.thread_id, "claim_id": claim["claim_id"], "status": "finished", "now": 20.0}
    )
    assert finished is not None
    claim_path = store.storage.background_claims_dir / f"{thread.thread_id}.json"
    for bad_finished_at in ("not-a-float", 1e309, "1e500"):
        raw = dict(finished, finished_at=bad_finished_at)
        claim_path.write_text(json.dumps(raw), encoding="utf-8")
        assert store.claims.archive_stale(current=1000.0, retention_seconds=60.0) == 0


def test_claim_acquire_blocks_stealing_expired_live_body_and_allows_exited_body(
    tmp_path: Path, monkeypatch
):
    from agent_py_agent.agent.conversation import store_claims as store_claims_mod

    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-live-expired")
    claim = store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-live",
            "reason": "thread_goal_continue",
            "lease_seconds": 1,
            "now": 100.0,
        }
    )
    assert claim is not None

    # 1. In-process live body holding register_interruptible(conversation-claim:<id>)
    with register_interruptible(conversation_claim_interrupt_name(claim["claim_id"])):
        assert (
            store.claims.acquire(
                {
                    "thread_id": thread.thread_id,
                    "task_id": "task-competitor",
                    "reason": "test",
                    "now": 500.0,
                }
            )
            is None
        )

    # 2. Exited body whose finish failed settles cleanly after register_interruptible exits
    taken = store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-recover",
            "reason": "test",
            "now": 500.0,
        }
    )
    assert taken is not None and taken["claim_id"] != claim["claim_id"]

    # 3. Foreign live PID with active/no settled runtime_authority blocks takeover;
    #    once RuntimeDB proves that attempt settled & unlocked, takeover succeeds cleanly.
    repo = RuntimeRepository(runtime_db_path(tmp_path))
    created = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="task-live",
        run_id="run-live",
        attempt_status="pending",
    )
    claimed_attempt = repo.create_attempt(created["agent_run_id"], reuse_pending=True)

    claim2 = store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "task_id": "task-live",
            "reason": "thread_goal_continue",
            "lease_seconds": 1,
            "now": 600.0,
        }
    )
    assert claim2 is not None
    claim_path = store.storage.background_claims_dir / f"{thread.thread_id}.json"
    persisted = json.loads(claim_path.read_text(encoding="utf-8"))
    persisted["owner_process"] = {"host_id": "remote-test-host", "pid": 999888, "start_time": 42}
    persisted["runtime_authority"] = {
        "schema_version": "conversation_claim_execution.v1",
        "claim_id": claim2["claim_id"],
        "invocation_run_id": "inv-1",
        "task_id": "task-live",
        "run_id": "run-live",
        "agent_run_id": created["agent_run_id"],
        "attempt_id": claimed_attempt["attempt_id"],
    }
    claim_path.write_text(json.dumps(persisted), encoding="utf-8")

    monkeypatch.setattr(store_claims_mod, "process_identity_is_live", lambda _ident: True)
    assert (
        store.claims.acquire(
            {"thread_id": thread.thread_id, "task_id": "task-other", "reason": "test", "now": 900.0}
        )
        is None
    )

    repo.settle_agent_run(
        agent_run_id=created["agent_run_id"],
        status="done",
        attempt_id=claimed_attempt["attempt_id"],
    )
    settled_recovery = store.claims.acquire(
        {"thread_id": thread.thread_id, "task_id": "task-other", "reason": "test", "now": 900.0}
    )
    assert settled_recovery is not None and settled_recovery["claim_id"] != claim2["claim_id"]


# ------------------------------------------------------------------ #29


def test_closed_task_run_reopens_on_followup_agent_run_child_chain_queue_and_reuse_pending(
    tmp_path: Path,
):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    created = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="task-reopen",
        run_id="run-root",
        attempt_status="pending",
    )
    task_run_id = created["task_run_id"]
    root_agent_run_id = created["agent_run_id"]
    attempt_1 = repo.create_attempt(root_agent_run_id, reuse_pending=True)
    repo.settle_agent_run(
        agent_run_id=root_agent_run_id, status="done", attempt_id=attempt_1["attempt_id"]
    )
    settled = repo.settle_task_run_if_agent_tree_terminal(
        task_run_id=task_run_id, task_id=created["task_id"], operator="test", reason="done"
    )
    assert settled["settled"] is True
    assert repo.get_task_run(task_run_id)["closed_at"] > 0

    # 1. create_agent_run on closed task_run_id reopens TaskRun
    followup = repo.create_agent_run(
        task_run_id=task_run_id,
        parent_agent_run_id=root_agent_run_id,
        role="worker",
        run_id="run-followup",
    )
    reopened_1 = repo.get_task_run(task_run_id)
    assert (reopened_1["status"], reopened_1["closed_at"]) == ("created", 0)
    followup_attempt = repo.create_attempt(followup["agent_run_id"])
    repo.settle_agent_run(
        agent_run_id=followup["agent_run_id"],
        status="done",
        attempt_id=followup_attempt["attempt_id"],
    )
    assert repo.settle_task_run_if_agent_tree_terminal(
        task_run_id=task_run_id, task_id=created["task_id"], operator="test", reason="done"
    )["settled"] is True

    # 2. create_run_chain with parent_run_id referencing a closed TaskRun reopens TaskRun
    with repo.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        child = create_run_chain(
            conn,
            RunCreation(
                owner_id="owner-w7",
                conversation_task_id="task-reopen",
                run_id="run-child-chain",
                role="worker",
                attempt_status="pending",
                attempt_metadata={},
                parent_run_id="run-root",
            ),
            now=time.time(),
        )
    reopened_2 = repo.get_task_run(task_run_id)
    assert (reopened_2["status"], reopened_2["closed_at"]) == ("created", 0)
    child_attempt = repo.create_attempt(child["agent_run_id"], reuse_pending=True)
    repo.settle_agent_run(
        agent_run_id=child["agent_run_id"], status="done", attempt_id=child_attempt["attempt_id"]
    )
    assert repo.settle_task_run_if_agent_tree_terminal(
        task_run_id=task_run_id, task_id=created["task_id"], operator="test", reason="done"
    )["settled"] is True

    # 3. queue_pending_attempt reopens closed TaskRun
    queued = repo.queue_pending_attempt(root_agent_run_id, source="external_input")
    reopened_3 = repo.get_task_run(task_run_id)
    assert (reopened_3["status"], reopened_3["closed_at"]) == ("created", 0)

    # 4. create_attempt(..., reuse_pending=True) also reopens a closed TaskRun row atomically
    with repo.transaction() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE task_runs SET status = 'done', closed_at = 123.0 WHERE task_run_id = ?",
            (task_run_id,),
        )
    activated = repo.create_attempt(
        root_agent_run_id,
        reuse_pending=True,
        expected_pending_attempt_id=queued["attempt_id"],
    )
    assert activated["attempt_id"] == queued["attempt_id"]
    reopened_4 = repo.get_task_run(task_run_id)
    assert (reopened_4["status"], reopened_4["closed_at"]) == ("created", 0)
    events = _closeout_events(repo, task_run_id)
    assert sum(1 for item in events if item["event_type"] == "task_run.reopened") >= 4


# ------------------------------------------------------------------ #30


def test_closeout_enters_begin_immediate_before_eligibility_select(tmp_path: Path):
    db_path = tmp_path / "runtime.db"
    repo = RuntimeRepository(db_path)
    created = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="task-lock",
        run_id="run-main",
        attempt_status="pending",
    )
    attempt_1 = repo.create_attempt(created["agent_run_id"], reuse_pending=True)
    repo.settle_agent_run(
        agent_run_id=created["agent_run_id"], status="done", attempt_id=attempt_1["attempt_id"]
    )

    # Hold an external BEGIN IMMEDIATE writer, start settle_task_run_if_agent_tree_terminal on another thread,
    # add a running child inside the writer before committing, and verify closeout rejects closing the TaskRun.
    external = sqlite3.connect(str(db_path), timeout=10.0)
    external.isolation_level = None
    external.execute("BEGIN IMMEDIATE")
    results: list[dict] = []
    started = threading.Event()

    def closeout_worker():
        started.set()
        results.append(
            repo.settle_task_run_if_agent_tree_terminal(
                task_run_id=created["task_run_id"],
                task_id=created["task_id"],
                operator="test",
                reason="race",
            )
        )

    worker = threading.Thread(target=closeout_worker, daemon=True)
    worker.start()
    try:
        assert started.wait(2.0)
        time.sleep(0.08)
        # If closeout had NOT issued BEGIN IMMEDIATE before SELECT, it could read before waiting.
        # Here worker MUST still be blocked waiting on our write lock.
        assert worker.is_alive()
        now = time.time()
        external.execute(
            "INSERT INTO agent_runs(agent_run_id, task_run_id, parent_agent_run_id, delegation_id, "
            "run_id, role, status, current_attempt_id, current_attempt_generation, workspace_epoch, "
            "created_at, updated_at) VALUES('child-1', ?, ?, '', 'run-child', 'worker', 'created', "
            "'attempt-child', 1, 1, ?, ?)",
            (created["task_run_id"], created["agent_run_id"], now, now),
        )
        external.execute(
            "INSERT INTO agent_attempts(attempt_id, agent_run_id, attempt_generation, status, started_at) "
            "VALUES('attempt-child', 'child-1', 1, 'running', ?)",
            (now,),
        )
        external.execute("COMMIT")
        worker.join(5.0)
    finally:
        external.close()

    assert results and results[0] == {"settled": False, "reason": "agent_tree_active"}
    assert repo.get_task_run(created["task_run_id"])["closed_at"] == 0


def test_settle_terminal_task_run_closes_standalone_nolink_nonmain_run(tmp_path: Path):
    repo = RuntimeRepository(tmp_path / "runtime.db")
    store = ConversationStore(tmp_path / "conversations")
    created = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="sched-run-1",
        run_id="sched-run-1",
        role="scheduled",
        attempt_status="pending",
    )
    attempt = repo.create_attempt(created["agent_run_id"], reuse_pending=True)
    repo.settle_agent_run(
        agent_run_id=created["agent_run_id"], status="done", attempt_id=attempt["attempt_id"]
    )
    assert repo.main_agent_run_for_task(created["task_id"]) is None
    assert store.tasks.load(created["task_id"]) is None

    # Passing task_id without run_id previously skipped non-'main' root runs
    settle_terminal_task_run(repo, store, task_id=created["task_id"])
    row = repo.get_task_run(created["task_run_id"])
    assert row is not None and row["closed_at"] > 0 and row["status"] == "done"


# ------------------------------------------------------------------ #31


def test_completion_and_same_reason_batches_exclude_cached_owner_delivery(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-batch")
    agent = SimpleNamespace(config=AgentConfig(background_context_max_total_tokens=8000))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})

    cached_primary = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": "root-task-1",
            "reason": "subagent_runner_finished",
            "source_agent_id": "child-a",
            "metadata": {
                "status": "DONE",
                "owner_delivery": {
                    "schema_version": "wake-owner-delivery.v2",
                    "reason": "subagent_runner_finished",
                    "task_id": "root-task-1",
                    "content": "frozen cached delivery",
                    "route_channel": "internal",
                    "route_target": "conv-batch",
                },
            },
        }
    )
    fresh_sibling = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": "root-task-1",
            "reason": "subagent_runner_finished",
            "source_agent_id": "child-b",
            "metadata": {"status": "DONE"},
        }
    )

    batch_from_cached = _select_successful_completion_batch(
        scheduler, cached_primary, [cached_primary, fresh_sibling]
    )
    assert [w.wake_signal_id for w in batch_from_cached] == [cached_primary.wake_signal_id]

    batch_from_fresh = _select_successful_completion_batch(
        scheduler, fresh_sibling, [fresh_sibling, cached_primary]
    )
    assert [w.wake_signal_id for w in batch_from_fresh] == [fresh_sibling.wake_signal_id]

    cached_generic = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": "root-task-2",
            "reason": "scheduled_job_due",
            "metadata": {
                "owner_delivery": {
                    "schema_version": "wake-owner-delivery.v2",
                    "reason": "scheduled_job_due",
                    "task_id": "root-task-2",
                    "content": "frozen generic delivery",
                    "route_channel": "internal",
                    "route_target": "conv-batch",
                }
            },
        }
    )
    fresh_generic = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": "root-task-2",
            "reason": "scheduled_job_due",
            "metadata": {},
        }
    )
    assert [
        w.wake_signal_id
        for w in _select_same_reason_wake_batch(scheduler, cached_generic, [cached_generic, fresh_generic])
    ] == [cached_generic.wake_signal_id]
    assert [
        w.wake_signal_id
        for w in _select_same_reason_wake_batch(scheduler, fresh_generic, [fresh_generic, cached_generic])
    ] == [fresh_generic.wake_signal_id]


# ------------------------------------------------------------------ #32 & #33


def _goal_deps(
    store: ConversationStore,
    goal: ThreadGoal,
    *,
    phase_fn,
    raise_wake_fn,
    idle_limit: int = 3,
) -> GoalContinuationDependencies:
    return GoalContinuationDependencies(
        goals=store.goals,
        tasks=store.tasks,
        goal_clock=GoalClockGroup(),
        task_status=lambda _thread_id, _task_id: "active",
        subagent_phase=phase_fn,
        raise_wake=raise_wake_fn,
        task_registry=lambda: None,
        goal_continuation_idle_limit=idle_limit,
    )


def test_continue_goal_after_report_handles_state_error_and_retries_raise_wake(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-goal-w7")
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "goal-task-1", "goal": "keep moving"})
    goal = store.goals.create(
        {"thread_id": thread.thread_id, "objective": "keep moving", "task_id": "goal-task-1"}
    )
    signal = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": goal.task_id,
            "reason": "thread_goal_continue",
            "metadata": {"goal_id": goal.goal_id, "channel": "internal", "conversation_id": "conv-goal-w7"},
        }
    )
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id,
        task_id=goal.task_id,
        reason="thread_goal_continue",
        response="progress slice",
        route_channel="internal",
        route_target="conv-goal-w7",
        created_at=50.0,
        tool_call_count=1,
        tool_success_count=1,
        material_progress_count=1,
        goal_continuation_allowed=True,
    )

    raised_attempts: list[int] = []

    def flaky_wake(*_args, **_kwargs):
        raised_attempts.append(len(raised_attempts) + 1)
        if len(raised_attempts) == 1:
            raise OSError("transient wake queue lock error")
        return WakeSignal(
            wake_signal_id="w-retried",
            thread_id=thread.thread_id,
            root_task_id=goal.task_id,
            reason="thread_goal_continue",
        )

    # 1. state_error != "" still continues & raise_wake retries idempotently once on exception
    deps = _goal_deps(
        store,
        goal,
        phase_fn=lambda _tid: ("subagent_state_unknown", "subagent_state_load_error"),
        raise_wake_fn=flaky_wake,
    )
    continue_goal_after_report(deps, signal, report=report, now=50.0)
    assert raised_attempts == [1, 2]
    assert store.goals.load(thread.thread_id).status == "active"

    # 2. Confirmed subagents_active still returns early without charging idle streak or waking
    active_calls: list[int] = []
    deps_active = _goal_deps(
        store,
        goal,
        phase_fn=lambda _tid: ("subagents_active", ""),
        raise_wake_fn=lambda *a, **kw: active_calls.append(1),
    )
    # 已裁决的旧唤醒重放原决定；活跃子代理应约束下一条未裁决唤醒。
    fresh = store.wakes.raise_signal({
        **signal.to_dict(), "dedupe_key": "goal-fresh-w7", "wake_signal_id": "w-fresh-w7",
    })
    assert fresh.wake_signal_id != signal.wake_signal_id
    continue_goal_after_report(deps_active, fresh, report=report, now=60.0)
    assert active_calls == []


@pytest.mark.parametrize(
    "transient_exc",
    [
        ProviderStreamIncompleteError("upstream stream truncated before finish"),
        ProviderQueueTimeoutError("local queue wait expired"),
        ProviderTransientError("HTTP 503: upstream busy"),
    ],
)
def test_nonquota_wake_error_preserves_goal_and_wake_on_transient_provider_errors(
    tmp_path: Path, transient_exc: BaseException
):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-transient")
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "goal-task-2", "goal": "survive"})
    goal = store.goals.create(
        {"thread_id": thread.thread_id, "objective": "survive", "task_id": "goal-task-2"}
    )
    signal = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": goal.task_id,
            "reason": "thread_goal_continue",
            "metadata": {"goal_id": goal.goal_id},
        }
    )
    runtime = BackgroundMainAgentRuntime(
        agent=SimpleNamespace(config=AgentConfig()), store=store, channels=FakeDeliveryService()
    )
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    released: list[object] = []
    finished: list[object] = []
    scheduler.scheduler_service = SimpleNamespace(
        release=lambda c, **kw: released.append(c),
        finish=lambda c, **kw: finished.append(kw),
    )
    claim = object()

    _handle_nonquota_wake_error(
        scheduler,
        signal,
        lifecycle_reason="thread_goal_continue",
        claim=claim,
        error=transient_exc,
    )

    assert released == [claim]
    assert finished == []
    assert store.goals.load(thread.thread_id).status == "active"
    pending_ids = {w.wake_signal_id for w in store.wakes.pending()}
    assert signal.wake_signal_id in pending_ids


def test_stopped_technical_cutoff_no_longer_suppresses_goal_continuation(tmp_path: Path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.create(canonical_user_id="owner-w7", owner_id="owner-w7")
    store.messages.append(
        {
            "thread_id": thread.thread_id,
            "role": "user",
            "content": "finish goal",
            "metadata": {"conversation_request_id": "req-1"},
        }
    )
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "goal-cutoff-1", "goal": "finish goal"})
    goal = store.goals.create(
        {"thread_id": thread.thread_id, "objective": "finish goal", "task_id": "goal-cutoff-1"}
    )
    policy = ToolRuntimePolicy(effect_resolver=EffectResolverPolicy(default_effect="mutating"))
    tools = SimpleNamespace(
        runtime_snapshot=lambda: SimpleNamespace(
            runtime=lambda _name: SimpleNamespace(runtime_policy=policy)
        )
    )
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_id="owner-w7"),
        config=AgentConfig(
            technical_cutoff_continuation_enabled=True,
            goal_continuation_idle_limit=3,
        ),
        tools=tools,
    )
    # Drive cutoff receipt into terminal "stopped" state (no progress on continuation slice)
    ctx1 = SimpleNamespace(
        do_save=True,
        context_scope="conversation",
        source="gateway",
        request_id="req-1",
        run_id="run-1",
        attempt_id="attempt-1",
        task_attributes={"conversation_task_id": "goal-cutoff-1", "conversation_thread_id": thread.thread_id},
        archive_tool_calls=[{"tool": "write", "ok": True, "handler_executed": True}],
        final_response=SimpleNamespace(
            runtime_reason="TOOL_ROUND_LIMIT_REACHED",
            runtime_source="tool_loop",
            runtime_status="unfinished",
        ),
    )
    record_closeout(agent, ctx1)
    cutoff_wake = next(w for w in store.wakes.pending(limit=20) if w.reason == WAKE_REASON)
    assert claim_wake(agent, store, cutoff_wake)

    ctx2 = SimpleNamespace(
        **{
            **vars(ctx1),
            "source": "background_main_agent",
            "do_save": False,
            "attempt_id": "attempt-2",
            "archive_tool_calls": [],
        }
    )
    stopped_receipt = record_closeout(agent, ctx2)
    assert stopped_receipt is not None and stopped_receipt.status == "stopped"
    assert receipt_for(store.tasks.load("goal-cutoff-1")).status == "stopped"

    # Now record a wake outcome after cutoff became "stopped": Goal continuation must still raise its wake.
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    goal_wake = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": goal.task_id,
            "reason": "thread_goal_continue",
            "metadata": {"goal_id": goal.goal_id},
        }
    )
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id,
        task_id=goal.task_id,
        reason="thread_goal_continue",
        response="progress slice",
        route_channel="internal",
        route_target=thread.thread_id,
        created_at=time.time(),
        tool_call_count=1,
        tool_success_count=1,
        material_progress_count=1,
        wake_handled=True,
        goal_continuation_allowed=True,
    )
    _complete_wake_report(
        scheduler,
        goal_wake,
        report,
        lifecycle_reason="thread_goal_continue",
        now=time.time(),
    )

    pending_reasons = [w.reason for w in store.wakes.pending(limit=20)]
    assert "thread_goal_continue" in pending_reasons


# ------------------------------------------------------------------ R6: U-10 & U-11


def test_claim_acquire_nested_workspace_layout_resolves_owner_runtime_db(
    tmp_path: Path, monkeypatch
):
    from agent_py_agent.agent.conversation import store_claims as store_claims_mod

    owner_home = tmp_path / "owner-home"
    ws_conversations = (
        owner_home / "workspace" / "runtime" / "workspaces" / "ws-prod-key" / "conversations"
    )
    store = ConversationStore(ws_conversations, compact_root=owner_home / "compact")
    repo = RuntimeRepository(runtime_db_path(owner_home))

    active_run = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="task-nested-active",
        run_id="run-nested-active",
        attempt_status="pending",
    )
    active_attempt = repo.create_attempt(active_run["agent_run_id"], reuse_pending=True)
    settled_run = repo.record_run_creation(
        owner_id="owner-w7",
        conversation_task_id="task-nested-settled",
        run_id="run-nested-settled",
        attempt_status="pending",
    )
    settled_attempt = repo.create_attempt(settled_run["agent_run_id"], reuse_pending=True)

    thread_active = _make_thread(store, "conv-nested-active")
    thread_settled = _make_thread(store, "conv-nested-settled")

    claim_active = store.claims.acquire(
        {
            "thread_id": thread_active.thread_id,
            "task_id": "task-nested-active",
            "reason": "thread_goal_continue",
            "lease_seconds": 1,
            "now": 100.0,
        }
    )
    claim_settled = store.claims.acquire(
        {
            "thread_id": thread_settled.thread_id,
            "task_id": "task-nested-settled",
            "reason": "thread_goal_continue",
            "lease_seconds": 1,
            "now": 100.0,
        }
    )
    assert claim_active is not None and claim_settled is not None

    for thread_obj, claim_obj, run_id_val, run_info, attempt_info in (
        (thread_active, claim_active, "run-nested-active", active_run, active_attempt),
        (thread_settled, claim_settled, "run-nested-settled", settled_run, settled_attempt),
    ):
        claim_path = store.storage.background_claims_dir / f"{thread_obj.thread_id}.json"
        persisted = json.loads(claim_path.read_text(encoding="utf-8"))
        persisted["owner_process"] = {"host_id": "remote-nested-host", "pid": 888777, "start_time": 99}
        persisted["runtime_authority"] = {
            "schema_version": "conversation_claim_execution.v1",
            "claim_id": claim_obj["claim_id"],
            "invocation_run_id": f"inv-{run_id_val}",
            "task_id": persisted["task_id"],
            "run_id": run_id_val,
            "agent_run_id": run_info["agent_run_id"],
            "attempt_id": attempt_info["attempt_id"],
        }
        claim_path.write_text(json.dumps(persisted), encoding="utf-8")

    # 模拟首任持有人执行已终态落账但 claim finish 写入遇到 EIO，且外部进程仍存活。
    repo.settle_agent_run(
        agent_run_id=settled_run["agent_run_id"],
        status="done",
        attempt_id=settled_attempt["attempt_id"],
    )
    original_finish = store.claims.finish
    with monkeypatch.context() as patched:
        def fail_finish_once(_req):
            raise OSError(errno.EIO, "simulated claim finish write error")

        patched.setattr(store.claims, "finish", fail_finish_once)
        with pytest.raises(OSError):
            store.claims.finish({"thread_id": thread_settled.thread_id, "claim_id": claim_settled["claim_id"]})
    assert original_finish is not None

    monkeypatch.setattr(store_claims_mod, "process_identity_is_live", lambda _ident: True)

    # 仍在 RuntimeDB 中 running 的异机持有人仍受保护，禁止抢占。
    assert (
        store.claims.acquire(
            {
                "thread_id": thread_active.thread_id,
                "task_id": "task-nested-competitor",
                "reason": "test",
                "now": 500.0,
            }
        )
        is None
    )

    # 已在 <owner_home>/runtime.db 终态释放执行锁的记录即使在嵌套工作区下也能被准确核验并接管。
    recovered = store.claims.acquire(
        {
            "thread_id": thread_settled.thread_id,
            "task_id": "task-nested-recover",
            "reason": "test",
            "now": 500.0,
        }
    )
    assert recovered is not None and recovered["claim_id"] != claim_settled["claim_id"]


@pytest.mark.parametrize("stage", ["goal_load", "task_status", "fuse_write", "wake_after_fuse"])
def test_continue_goal_after_report_retries_once_across_all_stages(
    tmp_path: Path, monkeypatch, stage: str
):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, f"conv-u11-{stage}")
    task_id = f"task-u11-{stage}"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "keep moving", "status": "active"})
    goal = store.goals.create(
        {"thread_id": thread.thread_id, "objective": "keep moving", "task_id": task_id}
    )
    signal = raise_goal_continuation_wake(
        store,
        goal,
        channel="internal",
        conversation_id=thread.thread_id,
        now=5.0,
    )
    assert signal is not None
    store.wakes.mark_handled(signal.wake_signal_id, now=10.0)
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_id="owner-w7"),
        config=AgentConfig(goal_continuation_idle_limit=3),
    )
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    deps = _background_goal_dependencies(scheduler)
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id,
        task_id=goal.task_id,
        reason="thread_goal_continue",
        response="idle slice",
        route_channel="internal",
        route_target=thread.thread_id,
        created_at=50.0,
        tool_call_count=0,
        tool_success_count=0,
        material_progress_count=0,
        goal_continuation_allowed=True,
    )

    calls = {"target": 0}
    if stage == "goal_load":
        orig_load = store.goals.load

        def flaky_load(*args, **kwargs):
            calls["target"] += 1
            if calls["target"] == 1:
                raise OSError(errno.EIO, "transient goal read error")
            return orig_load(*args, **kwargs)

        monkeypatch.setattr(store.goals, "load", flaky_load)
    elif stage == "task_status":
        orig_link_report = store.tasks.link_report

        def flaky_link_report(*args, **kwargs):
            calls["target"] += 1
            if calls["target"] == 1:
                raise OSError(errno.EIO, "transient link read error")
            return orig_link_report(*args, **kwargs)

        monkeypatch.setattr(store.tasks, "link_report", flaky_link_report)
    elif stage == "fuse_write":
        orig_fuse = store.goals.record_continuation_fuse

        def flaky_fuse(*args, **kwargs):
            calls["target"] += 1
            if calls["target"] == 1:
                raise OSError(errno.EIO, "transient fuse persist error")
            return orig_fuse(*args, **kwargs)

        monkeypatch.setattr(store.goals, "record_continuation_fuse", flaky_fuse)
    elif stage == "wake_after_fuse":
        orig_raise = store.wakes.raise_signal

        def flaky_raise(*args, **kwargs):
            calls["target"] += 1
            if calls["target"] == 1:
                persisted_goal = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
                assert persisted_goal is not None
                assert persisted_goal.metadata[FUSE_METADATA_KEY]["idle_slices"] == 1
                raise OSError(errno.EIO, "transient wake queue error")
            return orig_raise(*args, **kwargs)

        monkeypatch.setattr(store.wakes, "raise_signal", flaky_raise)

    continue_goal_after_report(deps, signal, report=report, now=50.0)

    assert calls["target"] == 2
    pending = [w for w in store.wakes.pending(limit=20) if w.reason == "thread_goal_continue"]
    assert len(pending) == 1
    refreshed = store.goals.load(thread.thread_id, goal_id=goal.goal_id)
    assert refreshed is not None and refreshed.status == "active"
    assert refreshed.metadata[FUSE_METADATA_KEY]["idle_slices"] == 1


def test_continue_goal_after_report_never_reopens_terminal_goal_or_task(tmp_path: Path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    thread = _make_thread(store, "conv-terminal-u11")
    store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": "task-term", "goal": "done", "status": "completed"}
    )
    goal = store.goals.create(
        {"thread_id": thread.thread_id, "objective": "done", "task_id": "task-term"}
    )
    signal = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "root_task_id": goal.task_id,
            "reason": "thread_goal_continue",
            "metadata": {"goal_id": goal.goal_id},
        }
    )
    store.wakes.mark_handled(signal.wake_signal_id, now=10.0)
    agent = SimpleNamespace(
        conversation_store=store,
        home_paths=SimpleNamespace(owner_id="owner-w7"),
        config=AgentConfig(goal_continuation_idle_limit=3),
    )
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    deps = _background_goal_dependencies(scheduler)
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id,
        task_id=goal.task_id,
        reason="thread_goal_continue",
        response="done",
        route_channel="internal",
        route_target=thread.thread_id,
        created_at=20.0,
        goal_continuation_allowed=True,
    )

    continue_goal_after_report(deps, signal, report=report, now=20.0)
    assert store.tasks.load("task-term").status == "completed"
    assert store.wakes.pending(limit=20) == []

    # 目标已终态完成时也不得因重试重新激活。
    thread2 = _make_thread(store, "conv-terminal-u11-goal")
    store.tasks.bind(
        {"thread_id": thread2.thread_id, "task_id": "task-term-goal", "goal": "done", "status": "active"}
    )
    goal2 = store.goals.create(
        {"thread_id": thread2.thread_id, "objective": "done", "task_id": "task-term-goal"}
    )
    store.goals.update({"thread_id": thread2.thread_id, "goal_id": goal2.goal_id, "status": "complete"})
    signal2 = WakeSignal(
        wake_signal_id="wake-term-goal",
        thread_id=thread2.thread_id,
        root_task_id=goal2.task_id,
        reason="thread_goal_continue",
        metadata={"goal_id": goal2.goal_id},
    )
    report2 = BackgroundMainAgentReport(
        thread_id=thread2.thread_id,
        task_id=goal2.task_id,
        reason="thread_goal_continue",
        response="done",
        route_channel="internal",
        route_target=thread2.thread_id,
        created_at=20.0,
        goal_continuation_allowed=True,
    )
    calls = {"load": 0}
    orig_load = store.goals.load

    def flaky_terminal_load(*args, **kwargs):
        calls["load"] += 1
        if calls["load"] == 1:
            raise OSError(errno.EIO, "transient terminal goal read")
        return orig_load(*args, **kwargs)

    monkeypatch.setattr(store.goals, "load", flaky_terminal_load)
    continue_goal_after_report(deps, signal2, report=report2, now=30.0)
    assert calls["load"] == 2
    assert store.goals.load(thread2.thread_id, goal_id=goal2.goal_id).status == "complete"
    assert store.wakes.pending(limit=20) == []


def test_ensure_goal_progress_continuation_retries_once_and_reraises_on_double_error(
    tmp_path: Path, monkeypatch
):
    agent = SimpleAgent(AgentConfig(model_backend="echo", memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    thread = _make_thread(store, "conv-ensure-u11")
    task_id = "task-ensure-u11"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "keep moving", "status": "active"})
    goal = store.goals.create({"thread_id": thread.thread_id, "objective": "keep moving", "task_id": task_id})

    def _clear_pending() -> None:
        for idx, pending in enumerate(store.wakes.pending(limit=20)):
            store.wakes.mark_handled(pending.wake_signal_id, now=100.0 + idx)

    # 1. wake 发布出现 1 次瞬态 EIO：重试后返回 True 并入队 1 条唤醒。
    orig_raise = store.wakes.raise_signal
    wake_calls = {"n": 0}
    with monkeypatch.context() as patched:
        def flaky_wake_once(*args, **kwargs):
            wake_calls["n"] += 1
            if wake_calls["n"] == 1:
                raise OSError(errno.EIO, "transient wake write error")
            return orig_raise(*args, **kwargs)

        patched.setattr(store.wakes, "raise_signal", flaky_wake_once)
        assert ensure_goal_progress_continuation(
            agent, task_id=task_id, thread_id=thread.thread_id, store=store, goal_id=goal.goal_id, now=10.0
        ) is True
    assert wake_calls["n"] == 2
    assert len(store.wakes.pending(limit=20)) == 1
    _clear_pending()

    # 2a. 目标读取出现 1 次瞬态 EIO：重试后返回 True 并入队 1 条唤醒。
    orig_load = store.goals.load
    load_calls = {"n": 0}
    with monkeypatch.context() as patched:
        def flaky_load_once(*args, **kwargs):
            load_calls["n"] += 1
            if load_calls["n"] == 1:
                raise OSError(errno.EIO, "transient goal read error")
            return orig_load(*args, **kwargs)

        patched.setattr(store.goals, "load", flaky_load_once)
        assert ensure_goal_progress_continuation(
            agent, task_id=task_id, thread_id=thread.thread_id, store=store, goal_id=goal.goal_id, now=20.0
        ) is True
    assert load_calls["n"] == 2
    assert len(store.wakes.pending(limit=20)) == 1
    _clear_pending()

    # 2b. link_report 出现 1 次瞬态 EIO（_background_task_link_status 返回空串）：重试后返回 True 并入队 1 条唤醒。
    orig_link = store.tasks.link_report
    link_calls = {"n": 0}
    with monkeypatch.context() as patched:
        def flaky_link_once(*args, **kwargs):
            link_calls["n"] += 1
            if link_calls["n"] == 1:
                raise OSError(errno.EIO, "transient task link read error")
            return orig_link(*args, **kwargs)

        patched.setattr(store.tasks, "link_report", flaky_link_once)
        assert ensure_goal_progress_continuation(
            agent, task_id=task_id, thread_id=thread.thread_id, store=store, goal_id=goal.goal_id, now=30.0
        ) is True
    assert link_calls["n"] == 2
    assert len(store.wakes.pending(limit=20)) == 1
    _clear_pending()

    # 3. 连续两次 EIO：原样上抛第二次异常，不吞错、不伪装成功。
    double_wake_calls = {"n": 0}
    with monkeypatch.context() as patched:
        def always_fail_wake(*_args, **_kwargs):
            double_wake_calls["n"] += 1
            raise OSError(errno.EIO, f"persistent wake error #{double_wake_calls['n']}")

        patched.setattr(store.wakes, "raise_signal", always_fail_wake)
        with pytest.raises(OSError) as exc_info:
            ensure_goal_progress_continuation(
                agent, task_id=task_id, thread_id=thread.thread_id, store=store, goal_id=goal.goal_id, now=40.0
            )
    assert double_wake_calls["n"] == 2
    assert exc_info.value.errno == errno.EIO
    assert "persistent wake error #2" in str(exc_info.value)
    assert store.wakes.pending(limit=20) == []

    double_load_calls = {"n": 0}
    with monkeypatch.context() as patched:
        def always_fail_load(*_args, **_kwargs):
            double_load_calls["n"] += 1
            raise OSError(errno.EIO, f"persistent goal read #{double_load_calls['n']}")

        patched.setattr(store.goals, "load", always_fail_load)
        with pytest.raises(OSError) as load_exc_info:
            ensure_goal_progress_continuation(
                agent, task_id=task_id, thread_id=thread.thread_id, store=store, goal_id=goal.goal_id, now=50.0
            )
    assert double_load_calls["n"] == 2
    assert load_exc_info.value.errno == errno.EIO
    assert "persistent goal read #2" in str(load_exc_info.value)
    assert store.wakes.pending(limit=20) == []


def test_ensure_goal_progress_continuation_handles_corrupt_goal_file_without_raising(tmp_path: Path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", memory_path="memory.jsonl"), tmp_path)
    store = agent.conversation_store
    thread = _make_thread(store, "conv-corrupt-goal-u11")
    task_id = "task-corrupt-goal-u11"
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": task_id, "goal": "keep moving", "status": "active"})
    goal = store.goals.create({"thread_id": thread.thread_id, "objective": "keep moving", "task_id": task_id})

    store.storage.goal_path(thread.thread_id).write_text("{corrupt", encoding="utf-8")

    result = ensure_goal_progress_continuation(
        agent,
        task_id=task_id,
        thread_id=thread.thread_id,
        store=store,
        goal_id=goal.goal_id,
        now=10.0,
    )
    assert result is False
    assert store.wakes.pending(limit=20) == []


@pytest.fixture
def real_goal_io_boundary(tmp_path: Path, monkeypatch):
    home = tmp_path / "native-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            memory_path="memory.jsonl",
            technical_cutoff_continuation_enabled=True,
        ),
        tmp_path,
    )
    store = agent.conversation_store
    owner_id = agent.home_paths.owner_id
    thread = store.threads.create(canonical_user_id=owner_id, owner_id=owner_id)
    task_id = "task-goal-read"
    store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": task_id,
            "goal": "continue assigned work",
            "status": "active",
        }
    )
    goal = store.goals.create(
        {
            "thread_id": thread.thread_id,
            "task_id": task_id,
            "objective": "continue assigned work",
        }
    )
    runner = BackgroundMainAgentRuntime(
        agent=agent,
        store=store,
        channels=FakeDeliveryService(),
    )
    scheduler = BackgroundMainAgentScheduler({"runtime": runner, "store": store})
    report = BackgroundMainAgentReport(
        thread_id=thread.thread_id,
        task_id=task_id,
        reason="thread_goal_continue",
        response="completed work slice",
        route_channel="internal",
        route_target=thread.thread_id,
        created_at=20.0,
        tool_call_count=1,
        tool_success_count=1,
        material_progress_count=1,
        wake_handled=True,
        goal_continuation_allowed=True,
    )
    return store, thread, task_id, goal, agent, scheduler, report


def _inject_path_read_error(monkeypatch, target: Path, *, persistent: bool = False) -> dict[str, int]:
    original = store_io.read_private_text
    counts = {"reads": 0, "errors": 0}

    def read(path: Path) -> str:
        if path == target:
            counts["reads"] += 1
            if persistent or counts["errors"] == 0:
                counts["errors"] += 1
                raise OSError(errno.EIO, "simulated record read error")
        return original(path)

    # 任务和目标各在自己的模块里读，同一个读口两处都换。
    for module in (store_io, store_tasks):
        monkeypatch.setattr(module, "read_private_text", read)
    return counts


def _task_fds(root: Path) -> Counter[Path]:
    """同一批次的其它任务可能正在收尾；只比较本用例目录内每个路径的打开重数。"""
    from agent_py_agent.agent.io.sqlite_pool import _fd_path

    root = root.resolve()
    fd_dir = Path("/proc/self/fd") if Path("/proc/self/fd").is_dir() else Path("/dev/fd")
    counts: Counter[Path] = Counter()
    for name in os.listdir(fd_dir):
        if name.isdecimal():
            target = Path(_fd_path(int(name)))
            if target.is_relative_to(root):
                counts[target.relative_to(root)] += 1
    return counts


def test_task_fds_count_reopened_files_but_not_sibling_activity(tmp_path: Path):
    root = tmp_path / "task"
    root.mkdir()
    leaf = root / "record"
    leaf.touch()
    with (tmp_path / "other").open("w"):
        assert _task_fds(root) == {}
        with leaf.open(), leaf.open():
            assert _task_fds(root) == {Path("record"): 2}
    assert _task_fds(root) == {}


def test_closeout_retries_one_real_task_io_error(tmp_path, real_goal_io_boundary, monkeypatch):
    store, thread, task_id, goal, _agent, scheduler, report = real_goal_io_boundary
    signal = raise_goal_continuation_wake(store, goal, now=10.0)
    path = store.storage.task_path(task_id)
    with store_tasks._TASK_LINK_CACHE_LOCK:
        store_tasks._TASK_LINK_CACHE.pop(str(path), None)
    counts = _inject_path_read_error(monkeypatch, path)
    fd_before = _task_fds(tmp_path)
    actual = _complete_wake_report(
        scheduler,
        signal,
        report,
        lifecycle_reason="thread_goal_continue",
        now=20.0,
    )
    assert _task_fds(tmp_path) == fd_before
    assert actual is report
    assert counts == {"reads": 2, "errors": 1}
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    pending = store.wakes.pending(limit=20)
    assert len(pending) == 1
    assert pending[0].wake_signal_id != signal.wake_signal_id
    assert store.goals.load(thread.thread_id, goal_id=goal.goal_id).status == "active"
    assert store.tasks.load(task_id).status == "active"


def test_closeout_retains_current_wake_if_task_stays_unreadable(tmp_path, real_goal_io_boundary, monkeypatch):
    store, _thread, task_id, goal, _agent, scheduler, report = real_goal_io_boundary
    signal = raise_goal_continuation_wake(store, goal, now=10.0)
    path = store.storage.task_path(task_id)
    with store_tasks._TASK_LINK_CACHE_LOCK:
        store_tasks._TASK_LINK_CACHE.pop(str(path), None)
    counts = _inject_path_read_error(monkeypatch, path, persistent=True)
    fd_before = _task_fds(tmp_path)
    with pytest.raises(DataCorruptionError):
        _complete_wake_report(
            scheduler,
            signal,
            report,
            lifecycle_reason="thread_goal_continue",
            now=20.0,
        )
    assert _task_fds(tmp_path) == fd_before
    assert counts == {"reads": 2, "errors": 2}
    assert store.wakes.pending_one(signal.wake_signal_id) is not None
    assert len(store.wakes.pending(limit=20)) == 1


def test_ensure_retries_real_goal_reader_error(tmp_path, real_goal_io_boundary, monkeypatch):
    store, thread, task_id, goal, agent, _scheduler, _report = real_goal_io_boundary
    counts = _inject_path_read_error(monkeypatch, store.storage.goal_path(thread.thread_id))
    fd_before = _task_fds(tmp_path)
    assert (
        ensure_goal_progress_continuation(
            agent,
            store=store,
            task_id=task_id,
            thread_id=thread.thread_id,
            goal_id=goal.goal_id,
            now=20.0,
        )
        is True
    )
    assert _task_fds(tmp_path) == fd_before
    assert counts == {"reads": 2, "errors": 1}
    assert len(store.wakes.pending(limit=20)) == 1


def test_corrupt_goal_remains_fail_closed(real_goal_io_boundary):
    store, thread, task_id, goal, agent, _scheduler, _report = real_goal_io_boundary
    store.storage.goal_path(thread.thread_id).write_text("{invalid record", encoding="utf-8")
    assert not ensure_goal_progress_continuation(
        agent,
        store=store,
        task_id=task_id,
        thread_id=thread.thread_id,
        goal_id=goal.goal_id,
        now=20.0,
    )
    assert store.wakes.pending(limit=20) == []


def test_ensure_goal_ambiguity_not_retried_and_persistent_goal_io_fail_closed(
    real_goal_io_boundary, monkeypatch
):
    store, thread, task_id, goal, agent, _scheduler, _report = real_goal_io_boundary
    goal_path = store.storage.goal_path(thread.thread_id)
    with monkeypatch.context() as patched:
        counts = _inject_path_read_error(patched, goal_path, persistent=True)
        assert (
            ensure_goal_progress_continuation(
                agent,
                store=store,
                task_id=task_id,
                thread_id=thread.thread_id,
                goal_id=goal.goal_id,
                now=20.0,
            )
            is False
        )
        assert counts == {"reads": 2, "errors": 2}
    assert store.wakes.pending(limit=20) == []

    goals_doc = json.loads(goal_path.read_text(encoding="utf-8"))
    second_row = dict(goals_doc["goals"][0])
    second_row["goal_id"] = "goal-second-active"
    second_row["name"] = "second-goal"
    goals_doc["goals"].append(second_row)
    goal_path.write_text(json.dumps(goals_doc), encoding="utf-8")

    ambiguity_reads = {"reads": 0}
    original_read = store_io.read_private_text

    def count_goal_reads(path: Path) -> str:
        if path == goal_path:
            ambiguity_reads["reads"] += 1
        return original_read(path)

    with monkeypatch.context() as patched:
        patched.setattr(store_io, "read_private_text", count_goal_reads)
        assert (
            ensure_goal_progress_continuation(
                agent,
                store=store,
                task_id=task_id,
                thread_id=thread.thread_id,
                goal_id="",
                now=30.0,
            )
            is False
        )
    assert ambiguity_reads["reads"] == 1
    assert store.wakes.pending(limit=20) == []


def _w7_stack_in_update_task_status_completed() -> bool:
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_code.co_name == "_update_task_status":
            req = frame.f_locals.get("request")
            if isinstance(req, dict) and str(req.get("status") or "") == "completed":
                return True
        frame = frame.f_back
    return False


def test_scheduled_workflow_single_stat_eio_completes_task_and_guards_missing_or_read_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home_w7_r4_stat_eio"
    workspace = tmp_path / "ws_w7_r4_stat_eio"
    home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))

    agent = SimpleAgent(
        AgentConfig(
            my_agent_home=str(home),
            enable_tools=True,

            memory_path="memory.jsonl",
            orphan_supervision_interval_seconds=0,
        ),
        workspace,
    )
    store = agent.conversation_store
    thread = _make_thread(store, cid="conv-w7-r4-stat-eio")
    ScriptStore(agent.home_paths.owner_home_dir, workspace_root=workspace).save_script(
        AssetDescriptor(
            id="script-r4-stat-eio",
            kind="script",
            name="script-r4-stat-eio",
            owner_id=agent.home_paths.owner_id,
        ),
        'print("{}")\n',
    )
    schedule = {
        "kind": "every",
        "every_seconds": 600,
        "anchor_at": 1000,
        "timezone": "UTC",
    }
    job = agent.scheduler_repository.create_job(
        SchedulerJobCreateRequest(
            name="定时脚本 stat 容错",
            prompt="",
            thread_id=thread.thread_id,
            schedule=schedule,
            rules=[
                {
                    "id": "run-script",
                    "name": "运行空脚本",
                    "use_llm": False,
                    "schedule": schedule,
                    "tool": {
                        "name": "scripts",
                        "arguments": {
                            "action": "run",
                            "script_id": "script-r4-stat-eio",
                            "inputs": {},
                        },
                    },
                }
            ],
            now=900,
        )
    )[0]

    agent.scheduler_service.monitor_jitter_window_seconds = 0
    enqueued = agent.scheduler_service.enqueue_ready_runs(now=1000)
    assert len(enqueued) == 1
    pending = store.wakes.pending(limit=20)
    assert len(pending) == 1
    signal = pending[0]
    claim_res = agent.scheduler_service.claim_wake(signal, now=1000)
    claim = claim_res.claim
    assert claim is not None
    agent.scheduler_repository.mark_run_running(claim.run_id, claim.claim_id, now=1000)
    kwargs = {
        "thread_id": str(claim.run["thread_id"]),
        "task_id": claim.run_id,
        "reason": signal.reason,
        "route_channel": "internal",
        "route_target": "",
        "now": 1000.0,
        "wake_signal": signal,
    }
    task_path = store.storage.task_path(claim.run_id).resolve()

    from agent_py_agent.agent.runtime_db.recovery_guard import retire_idle_runtime_connections

    runtime_path = runtime_db_path(agent.home_paths.owner_home_dir)

    def retire_idle() -> None:
        for database in (runtime_path, *tmp_path.rglob("local.db")):
            assert retire_idle_runtime_connections(database)

    # 两端都只退役这个合成目录里已归还的连接；仍借出的连接和所有文件描述符继续计入泄漏断言。
    retire_idle()
    fd_before = _task_fds(tmp_path)
    original_stat = os.stat
    stat_fault = {"faults": 0}
    target_abs = os.path.abspath(task_path)

    def fault_once_stat(path, *args, **kwargs):
        if (
            stat_fault["faults"] == 0
            and isinstance(path, (str, os.PathLike))
            and kwargs.get("dir_fd") is None
            and os.path.abspath(os.fspath(path)) == target_abs
            and _w7_stack_in_update_task_status_completed()
        ):
            stat_fault["faults"] += 1
            raise OSError(errno.EIO, "simulated stat EIO")
        return original_stat(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", fault_once_stat)
        if original_stat in os.supports_dir_fd:
            patched.setattr(
                os, "supports_dir_fd", os.supports_dir_fd | {fault_once_stat}
            )
        if original_stat in os.supports_follow_symlinks:
            patched.setattr(
                os,
                "supports_follow_symlinks",
                os.supports_follow_symlinks | {fault_once_stat},
            )
        execute_scheduled_tool(agent, agent.scheduler_service, claim, signal, kwargs)

    assert stat_fault["faults"] == 1
    history, history_errors = agent.scheduler_repository.history(job_id=job["job_id"])
    assert history_errors == []
    assert any(
        run.get("run_id") == claim.run_id and run.get("status") == "done"
        for run in history
    )
    link = store.tasks.load(claim.run_id)
    assert link is not None
    assert link.status == "completed"
    runtime_task = agent.subagents.runtime_db.get_task(claim.run_id)
    assert runtime_task is not None
    task_runs = agent.subagents.runtime_db.task_runs_for_task(claim.run_id)
    assert len(task_runs) >= 1
    assert task_runs[-1]["status"] == "done"
    assert task_runs[-1]["closed_at"] > 0
    assert store.wakes.pending_one(signal.wake_signal_id) is None

    # Control 1: genuine missing task returns None and never creates a missing file.
    missing_task_id = "missing-task-w7-r4-stat"
    missing_path = store.storage.task_path(missing_task_id)
    assert not missing_path.exists()
    assert (
        store.tasks.update_status(
            {
                "task_id": missing_task_id,
                "status": "completed",
                "expected_status": "active",
                "now": 1001.0,
            }
        )
        is None
    )
    assert not missing_path.exists()

    # Control 2: actual uncached record read EIO preserves DataCorruptionError facade and active link.
    active_task_id = "active-task-w7-r4-read-eio"
    store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": active_task_id,
            "goal": "verify update_status read error boundary",
            "status": "active",
            "now": 1002.0,
        }
    )
    active_path = store.storage.task_path(active_task_id).resolve()
    with store_tasks._TASK_LINK_CACHE_LOCK:
        store_tasks._TASK_LINK_CACHE.pop(str(active_path), None)

    original_read = store_tasks.read_private_text
    read_fault = {"faults": 0}

    def fault_once_read(path: Path) -> str:
        if read_fault["faults"] == 0 and path.resolve() == active_path:
            read_fault["faults"] += 1
            raise OSError(errno.EIO, "simulated record read error")
        return original_read(path)

    with monkeypatch.context() as patched:
        patched.setattr(store_tasks, "read_private_text", fault_once_read)
        with pytest.raises(DataCorruptionError):
            store.tasks.update_status(
                {
                    "task_id": active_task_id,
                    "status": "abandoned",
                    "expected_status": "active",
                    "now": 1003.0,
                }
            )
    assert read_fault["faults"] == 1
    persisted_active = store.tasks.load(active_task_id)
    assert persisted_active is not None
    assert persisted_active.status == "active"

    retire_idle()
    fd_after = _task_fds(tmp_path)
    assert fd_after == fd_before
