"""R8 stop convergence regression tests for bg-main fence, lock deadlines, and dispatch guard."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.background import dispatch
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    bind_cancellation_token,
    conversation_request_attempt_interrupt_name,
)
from agent_py_agent.agent.concurrency.interrupt import register_interruptible
from agent_py_agent.agent.conversation.background_claim import (
    BackgroundClaimDependencies,
    run_claimed,
    run_with_heartbeat,
)
from agent_py_agent.agent.conversation.control_commands import (
    conversation_request_interrupt_name,
    session_task_interrupt_name,
)
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.run_claim import conversation_claim_interrupt_name
from agent_py_agent.agent.conversation.runtime import _wake_signal_is_stale
from agent_py_agent.agent.conversation.wake_poison import WAKE_CLAIM_CANCELLED
from agent_py_agent.agent.gateway_parts import (
    control_service,
    stop_convergence,
)
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.io import (
    GatewayHTTPEffectReference,
    GatewayLockDeadlineExpired,
    bind_gateway_http_effect_reference,
    gateway_request_deadline_scope,
)
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.stop_convergence import (
    STOP_CONVERGENCE_DEADLINE_SECONDS,
    redeliver_stop_interrupts,
    refresh_stop_runner_freeze,
    stop_targets_scope,
)
from agent_py_agent.agent.runtime_db.operations import (
    BackgroundFailedRootAuthorityRequired,
    RuntimeStopFenced,
)
from agent_py_agent.agent.runtime_db.repository import (
    BACKGROUND_INVOCATION_SOURCES,
    RuntimeRepository,
)
from agent_py_agent.agent.subagents.cancellation import (
    CancelSubagentTaskRequest,
    cleanup_subagent_stops,
    deferrable_stop_error,
    prepare_subagent_stops_for_cleanup,
)
from agent_py_agent.agent.subagents.models import TaskStatus
from agent_py_agent.tests.test_stop_convergence_state_machine import _thread
from agent_py_agent.tests.test_stop_convergence_state_machine import (
    gateway as gateway,  # noqa: F401
)
from agent_py_agent.tests.test_stop_tool_claim_fence import hot as hot  # noqa: F401


@pytest.mark.parametrize("settled_status", ["cancelled", "done", "failed"])
@pytest.mark.parametrize("source", sorted(BACKGROUND_INVOCATION_SOURCES))
def test_create_attempt_blocks_background_sources_on_settled_fenced_attempt(tmp_path: Path, settled_status: str, source: str):
    repo = RuntimeRepository(tmp_path / "runtime.sqlite3")
    run = repo.record_run_creation(
        owner_id="owner-a",
        conversation_task_id="gwreq-msg-w52",
        thread_id="thread-w52",
        run_id="main",
        role="main",
    )
    run_id = run["agent_run_id"]
    attempt_id = run["attempt_id"]
    assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=attempt_id, status=settled_status)["settled"]
    assert repo.publish_thread_stop([["thread-w52", run_id, attempt_id]], "stop-w52")
    assert repo.main_agent_run_stop_fenced("gwreq-msg-w52") is True

    expected_exc = BackgroundFailedRootAuthorityRequired if settled_status == "failed" else RuntimeStopFenced
    with pytest.raises(expected_exc) as caught:
        repo.create_attempt(run_id, invocation_source=source)
    if settled_status == "failed":
        assert isinstance(caught.value.__cause__, RuntimeStopFenced)
    assert len(repo.attempts_for_run(run_id)) == 1

    # Explicit foreground turn remains allowed after a settled stopped run.
    if settled_status != "failed":
        next_attempt = repo.create_attempt(run_id, invocation_source="")
        assert next_attempt["attempt_generation"] == 2


def test_wake_signal_is_stale_and_run_with_heartbeat_retire_fenced_bgmain(hot):  # noqa: F811
    agent = hot.agent
    store = agent.conversation_store
    repo = agent.subagents.runtime_db
    thread_id = hot.scope.thread_id
    run_id = hot.record["agent_run_id"]
    attempt_id = hot.record["attempt_id"]
    store.tasks.bind({
        "thread_id": thread_id,
        "task_id": "task",
        "goal": "keep working",
        "task_path": "tasks/task.json",
        "status": "active",
    })
    goal = store.goals.create({
        "thread_id": thread_id,
        "task_id": "task",
        "goal_id": "goal-w52",
        "objective": "keep working",
        "status": "active",
    })
    assert repo.publish_thread_stop([[thread_id, run_id, attempt_id]], "stop-w52")

    for reason in ("thread_goal_continue", "task_ledger_resume", "subagent_runner_finished", "subagent_capability_request_open"):
        signal = WakeSignal(
            wake_signal_id=f"sig-{reason}",
            thread_id=thread_id,
            reason=reason,
            source_agent_id="child-1",
            root_task_id="task",
            metadata={"goal_id": goal.goal_id},
        )
        assert _wake_signal_is_stale(agent, store, signal, reason) is True

    class FakeClaims:
        def __init__(self) -> None:
            self.finished: list[dict] = []

        def finish(self, payload: dict) -> dict:
            self.finished.append(dict(payload))
            return {"status": payload.get("status", "finished")}

        def renew(self, *args, **kwargs) -> dict:
            return {"status": "running"}

        def load(self, *args, **kwargs) -> dict:
            return {"status": "running"}

    attempts_recorded: list[tuple[str, str]] = []
    poison_recorded: list[dict] = []

    class FakeAttempt:
        def begin(self, claim_id: str) -> str:
            return ""

        def settled(self, status: str, admission: str) -> None:
            attempts_recorded.append((status, admission))

    claims = FakeClaims()
    deps = BackgroundClaimDependencies(
        claims=claims,  # type: ignore[arg-type]
        claim_scope_id=lambda t, k: "",
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "admitted",
        retire_source=lambda _: None,
        run_once=lambda _: (_ for _ in ()).throw(RuntimeStopFenced("当前任务已停止")),
        runtime_facts=lambda: {},
        record_policy_failure=poison_recorded.append,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        attempt=FakeAttempt(),
    )
    report = run_with_heartbeat(deps, "claim-w52", {"thread_id": thread_id, "task_id": "task"})
    assert report is None
    assert not poison_recorded
    assert attempts_recorded == [(WAKE_CLAIM_CANCELLED, "authority_recovery_required")]
    assert [(item["thread_id"], item["claim_id"], item["status"]) for item in claims.finished] == [
        (thread_id, "claim-w52", "cancelled")
    ]


def test_deferrable_stop_error_handles_gateway_lock_busy_and_redoes_projection(gateway, monkeypatch):  # noqa: F811
    agent, _paths, _ = gateway
    child = agent.subagents.create_run(goal="child work", parent_id="task", root_id="task", depth=1, role="worker")

    with gateway_request_deadline_scope(0.05, http=True):
        bind_gateway_http_effect_reference(
            GatewayHTTPEffectReference("control", "op-1", "gateway_control_status_reconcile")
        )
        busy_exc = GatewayLockDeadlineExpired("gateway request lock deadline expired")
    assert busy_exc.error_code == "GATEWAY_LOCK_BUSY"
    assert busy_exc.effect_outcome == "unknown"
    assert deferrable_stop_error(busy_exc) is True

    from agent_py_agent.agent.subagents import cancellation as sub_cancel

    orig_close_projection = sub_cancel._close_projection
    calls = {"count": 0}

    def busy_first_projection(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise busy_exc
        return orig_close_projection(*args, **kwargs)

    monkeypatch.setattr(sub_cancel, "_close_projection", busy_first_projection)
    req = CancelSubagentTaskRequest(task=child, reason="stop", kill_process=False, source="gateway")
    batch = prepare_subagent_stops_for_cleanup(agent, [req])
    assert batch.deferred and not batch.failed

    report = Context().run(cleanup_subagent_stops, batch, redo_window_seconds=1.5)
    assert not report["failed"]
    assert agent.subagents.load(child.id).status == TaskStatus.CANCELLED.value


def test_stop_active_task_reraises_lock_deadline_and_handles_bg_rotated_attempt(gateway, monkeypatch):  # noqa: F811
    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    task_file = agent.home_paths.owner_home_dir / "workspace" / "tasks" / "message.json"
    task_file.parent.mkdir(parents=True, exist_ok=True)
    task_file.write_text("{}", encoding="utf-8")
    store.tasks.bind({
        "thread_id": thread.thread_id,
        "task_id": "message",
        "goal": "work",
        "task_path": str(task_file),
        "status": "active",
    })
    record_path = paths.processing / "message.json"
    base_payload = {
        "id": "message",
        "kind": "ask",
        "status": "processing",
        "attempts": 1,
        "lease_epoch": 1,
        "execution_attempt_id": "transport-1",
        "user_id": "u-1",
        "conversation_thread_id": thread.thread_id,
        "conversation_task_id": "message",
        "conversation": {
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
            "canonical_user_id": "u-1",
        },
    }
    record = SimpleNamespace(
        path=record_path,
        payload=dict(base_payload),
        linked_request=SimpleNamespace(
            path=record_path,
            payload=dict(base_payload),
        ),
    )
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )

    # 1) _stop_active_task must propagate GatewayLockDeadlineExpired rather than swallowing it.
    with gateway_request_deadline_scope(0.05):
        bind_gateway_http_effect_reference(
            GatewayHTTPEffectReference("control", "op-stop", "gateway_control_status_reconcile")
        )
        lock_exc = GatewayLockDeadlineExpired("lock busy")

    with monkeypatch.context() as mp:
        mp.setattr(control_service, "_prepare_main_task_stop", lambda *a, **kw: (_ for _ in ()).throw(lock_exc))
        with pytest.raises(GatewayLockDeadlineExpired):
            control_service._stop_active_task(agent, record, scope)

    # 2) Background attempt rotation on the same AgentRun must stay stoppable in _prepare_main_task_stop,
    #    stop_root_generation_allowed, and outstanding_stop_scope.
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id="message",
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
    )
    writer = GatewayTaskBindingWriter(record_path, "message", execution_attempt_id="transport-1")
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic

    write_json_file_atomic(record_path, record.payload)
    assert writer.bind_runtime_authority({
        "invocation_run_id": "message",
        "task_id": "message",
        "run_id": "main",
        "agent_run_id": run["agent_run_id"],
        "attempt_id": run["attempt_id"],
    })
    record.linked_request.payload = read_json_file(record_path)
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"], status="done")["settled"]
    rotated = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")

    manifest = {
        "schema": "gateway_stop_manifest.v1",
        "candidates": {"turns": [], "requests": ["message"], "roots": ["message"], "processes": []},
        "stop_attempts": [[thread.thread_id, run["agent_run_id"], run["attempt_id"]]],
        "turn_claims": {},
        "stop_request_generations": {"message": ["", 1, "transport-1", run["agent_run_id"], run["attempt_id"]]},
        "stop_roots": ["message"],
        "stop_requests": ["message"],
        "stop_processes": [],
    }
    outstanding = stop_convergence.outstanding_stop_scope(
        agent,
        paths,
        scope,
        manifest,
        {"turns": [], "requests": [], "roots": [], "processes": []},
    )
    assert outstanding["candidates"]["roots"] == ["message"]
    assert "fence_errors" not in outstanding

    with stop_targets_scope(manifest, stop_id="stop-bg-rotated"):
        assert stop_convergence.stop_root_generation_allowed("message", repo) is True
        prepared = control_service._prepare_main_task_stop(agent, record, "message", scope)
    assert repo.main_agent_run_stop_fenced("message") is True
    assert prepared.task_link is not None
    assert prepared.resources is not None
    assert not prepared.preparation_errors
    assert repo.get_attempt(rotated["attempt_id"])["status"] == "cancelled"


def test_refresh_stop_runner_freeze_keeps_late_success_and_never_drops_pending_on_truncation(gateway, monkeypatch):  # noqa: F811
    agent, paths, _ = gateway
    thread = _thread(gateway)
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id="task-bg",
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
    )
    run_id = run["agent_run_id"]
    attempt_1 = run["attempt_id"]
    manifest = {
        "schema": "gateway_stop_manifest.v1",
        "complete": True,
        "frozen_at": time.time() - STOP_CONVERGENCE_DEADLINE_SECONDS - 5.0,
        "stop_started_at": time.time() - STOP_CONVERGENCE_DEADLINE_SECONDS - 5.0,
        "pending_runner_freeze": True,
        "candidates": {"turns": [[thread.thread_id, "stask-1"]], "requests": [], "roots": ["task-bg"], "processes": []},
        "acted": {"turns": ["stask-1"], "requests": [], "roots": ["task-bg"], "processes": []},
        "turn_claims": {"stask-1": ["claim-1", "task-bg", run_id, attempt_1]},
        "runner_refs": [],
        "stop_attempts": [[thread.thread_id, run_id, attempt_1]],
        "stop_request_generations": {},
    }

    # 1) Successful late retry preserves newly collected runner_refs and clears pending_runner_freeze.
    def fake_freeze(_owner, _roots, refs, *, window=None, deadline=None):
        refs.add(("task-bg", "sub-1", "att-sub-1", "sess-1"))

    with monkeypatch.context() as mp:
        mp.setattr(stop_convergence, "_freeze_descendant_runners", fake_freeze)
        now = time.time()
        almost_expired = {
            **manifest,
            "frozen_at": now - STOP_CONVERGENCE_DEADLINE_SECONDS + 0.05,
            "stop_started_at": now - STOP_CONVERGENCE_DEADLINE_SECONDS + 0.05,
        }
        calls = {"n": 0}

        def expire_on_second_check(m):
            calls["n"] += 1
            return calls["n"] >= 2 and bool(m.get("pending_runner_freeze"))

        mp.setattr(stop_convergence, "stop_runner_freeze_expired", expire_on_second_check)
        refreshed = refresh_stop_runner_freeze(agent, scope, almost_expired)
        assert "pending_runner_freeze" not in refreshed
        assert refreshed["runner_refs"] == [["task-bg", "sub-1", "att-sub-1", "sess-1"]]

    # 2) Truncated open_subagent_attempt_run_ids keeps complete=False with fence_errors instead of false clean.
    with monkeypatch.context() as mp:
        mp.setattr(stop_convergence, "stop_runner_freeze_expired", lambda m: False)
        mp.setattr(agent, "subagent_runs_for_request", lambda *a, **kw: [])
        mp.setattr(
            repo,
            "open_subagent_attempt_run_ids",
            lambda *, limit=None: (frozenset(), False),
        )
        truncated = refresh_stop_runner_freeze(agent, scope, {**manifest, "pending_runner_freeze": False})
        assert truncated["complete"] is False
        assert truncated["fence_errors"]["runner_freeze"] == "SUBAGENT_RUN_INDEX_UNAVAILABLE"

    # 3) Bounded deadline truncation in _freeze_descendant_runners must keep pending_runner_freeze=True.
    past_window = {
        **manifest,
        "pending_runner_freeze": True,
        "frozen_at": time.time(),
        "stop_started_at": time.time() - STOP_CONVERGENCE_DEADLINE_SECONDS - 5.0,
    }
    calls_d = {"n": 0}

    def first_false_then_true(m):
        calls_d["n"] += 1
        return calls_d["n"] >= 2 and bool(m.get("pending_runner_freeze"))

    with monkeypatch.context() as mp:
        mp.setattr(stop_convergence, "stop_runner_freeze_expired", first_false_then_true)
        mp.setattr(agent, "subagent_runs_for_request", lambda *a, **kw: [])
        truncated_deadline = refresh_stop_runner_freeze(agent, scope, past_window)
        assert truncated_deadline.get("pending_runner_freeze") is True

    # 4) redeliver_stop_interrupts interrupts gen-1 matching run, and NEVER interrupts a gen-2 foreground run.
    root_triggered = []
    turn_triggered = []

    def check_gen1_interrupts():
        with register_interruptible(conversation_request_attempt_interrupt_name("task-bg", attempt_1)):
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            assert not is_interrupted()
            redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
            root_triggered.append(is_interrupted())
        with register_interruptible(conversation_claim_interrupt_name("claim-1")):
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
            turn_triggered.append(is_interrupted())
        # Bare un-scoped legacy names are NOT fired for background/missing-processing roots.
        bare_triggered = []
        with (
            register_interruptible(conversation_request_interrupt_name("task-bg")),
            register_interruptible(session_task_interrupt_name("stask-1")),
        ):
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
            bare_triggered.append(is_interrupted())
        assert bare_triggered == [False]

    Context().run(check_gen1_interrupts)
    assert root_triggered == [True]
    assert turn_triggered == [True]

    # Settle attempt_1 as cancelled and start an explicit foreground gen-2 attempt on task-bg.
    assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=attempt_1, status="cancelled")["settled"]
    gen2 = repo.create_attempt(run_id, invocation_source="")
    assert gen2["attempt_generation"] == 2

    gen2_interrupted = []

    def check_gen2_protected():
        with (
            register_interruptible(conversation_request_interrupt_name("task-bg")),
            register_interruptible(session_task_interrupt_name("stask-1")),
        ):
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
            gen2_interrupted.append(is_interrupted())

    Context().run(check_gen2_protected)
    assert gen2_interrupted == [False]

    # Settle foreground gen-2 and start background gen-3: gen-1 stop MUST NEVER reach post-takeover gen-3.
    assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=gen2["attempt_id"], status="done")["settled"]
    gen3 = repo.create_attempt(run_id, invocation_source="background_main_agent")
    assert gen3["attempt_generation"] == 3

    gen3_interrupted = []

    def check_gen3_protected():
        with (
            register_interruptible(conversation_request_interrupt_name("task-bg")),
            register_interruptible(session_task_interrupt_name("stask-1")),
        ):
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            redeliver_stop_interrupts(paths, manifest, agent=agent, scope=scope)
            gen3_interrupted.append(is_interrupted())

    with monkeypatch.context() as mp:
        mp.setattr(
            repo,
            "attempts_for_run",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("O(N) attempts_for_run must not be called")),
        )
        Context().run(check_gen3_protected)
        assert gen3_interrupted == [False]
        with stop_targets_scope({**manifest, "_delivery_root_attempts": {(run_id, attempt_1)}}):
            assert stop_convergence.stop_root_generation_allowed("task-bg", repo) is False
        post_takeover = stop_convergence.outstanding_stop_scope(
            agent,
            paths,
            scope,
            manifest,
            {"turns": [], "requests": [], "roots": [], "processes": []},
        )
        assert post_takeover["candidates"]["roots"] == []
        assert post_takeover["_unavailable_deliveries"]["root_delivery"] == "original_identity_unavailable"


def test_redeliver_stop_interrupts_toctou_race_gen1_never_interrupts_gen3(gateway, monkeypatch):  # noqa: F811
    """TOCTOU 交错验证：Gen-1 在检出匹配后暂停、Gen-2 接管并启动 Gen-3、Gen-1 恢复补发绝不误伤 Gen-3。"""
    agent, paths, _ = gateway
    thread = _thread(gateway)
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id="task-toctou",
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
    )
    run_id = run["agent_run_id"]
    attempt_1 = run["attempt_id"]
    manifest = {
        "schema": "gateway_stop_manifest.v1",
        "complete": True,
        "candidates": {"turns": [[thread.thread_id, "stask-toctou"]], "requests": [], "roots": ["task-toctou"], "processes": []},
        "acted": {"turns": ["stask-toctou"], "requests": [], "roots": ["task-toctou"], "processes": []},
        "turn_claims": {"stask-toctou": ["claim-gen1", "task-toctou", run_id, attempt_1]},
        "stop_attempts": [[thread.thread_id, run_id, attempt_1]],
        "stop_request_generations": {},
    }

    checked_gen1 = threading.Event()
    gen3_registered = threading.Event()
    redeliver_finished = threading.Event()
    orig_verified = stop_convergence._verified_stop_attempt_ids

    def pause_after_check(*args, **kwargs):
        res = orig_verified(*args, **kwargs)
        if not checked_gen1.is_set() and res:
            checked_gen1.set()
            assert gen3_registered.wait(5), "Gen-3 did not register before Gen-1 resumed"
        return res

    monkeypatch.setattr(stop_convergence, "_verified_stop_attempt_ids", pause_after_check)

    def run_redeliver():
        try:
            Context().run(redeliver_stop_interrupts, paths, manifest, agent=agent, scope=scope)
        finally:
            redeliver_finished.set()

    gen3_interrupted: list[bool] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_redeliver = pool.submit(run_redeliver)
        assert checked_gen1.wait(5), "Gen-1 redeliver did not reach TOCTOU pause window"

        # Gen 1 finishes, Gen 2 runs as explicit foreground takeover, Gen 3 starts as background continuation.
        assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=attempt_1, status="cancelled")["settled"]
        gen2 = repo.create_attempt(run_id, invocation_source="")
        assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=gen2["attempt_id"], status="done")["settled"]
        gen3 = repo.create_attempt(run_id, invocation_source="background_main_agent")

        def run_gen3_worker():
            from agent_py_agent.agent.concurrency.interrupt import is_interrupted

            with (
                register_interruptible(conversation_request_interrupt_name("task-toctou")),
                register_interruptible(session_task_interrupt_name("stask-toctou")),
                register_interruptible(conversation_request_attempt_interrupt_name("task-toctou", gen3["attempt_id"])),
                register_interruptible(conversation_claim_interrupt_name("claim-gen3")),
            ):
                gen3_registered.set()
                assert redeliver_finished.wait(5), "Gen-1 redeliver did not finish"
                gen3_interrupted.append(is_interrupted())

        f_gen3 = pool.submit(Context().run, run_gen3_worker)
        f_redeliver.result(timeout=5)
        f_gen3.result(timeout=5)

    assert gen3_interrupted == [False]


def test_redeliver_stop_interrupts_processing_archived_toctou_with_background_claim_gen3(gateway, monkeypatch):  # noqa: F811
    """Sibling TOCTOU (#861): processing/<task_id>.json 存在时通过检查，之后归档 + Gen2 接管 + Gen3 进 run_claimed，Gen1 恢复发中断绝不误伤 Gen3。"""
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic

    agent, paths, _ = gateway
    thread = _thread(gateway)
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )
    repo = agent.subagents.runtime_db
    task_id = "task-proc-toctou"
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
    )
    run_id = run["agent_run_id"]
    attempt_1 = run["attempt_id"]
    proc_path = paths.processing / f"{task_id}.json"
    write_json_file_atomic(
        proc_path,
        {
            "id": task_id,
            "kind": "ask",
            "status": "processing",
            "cancel_requested": True,
            "attempts": 1,
            "lease_epoch": 1,
            "execution_attempt_id": "exec-1",
            "user_id": "u-1",
            "conversation_thread_id": thread.thread_id,
            "conversation_task_id": task_id,
            "conversation": {
                "channel": "feishu",
                "channel_conversation_id": "c-1",
                "channel_user_id": "u-1",
                "canonical_user_id": "u-1",
            },
            "runtime_authority": {
                "schema_version": "gateway_runtime_authority.v1",
                "request_id": task_id,
                "gateway_execution_attempt_id": "exec-1",
                "invocation_run_id": task_id,
                "task_id": task_id,
                "run_id": "main",
                "agent_run_id": run_id,
                "attempt_id": attempt_1,
            },
        },
    )
    gen_snapshot = stop_convergence._request_generation(read_json_file(proc_path), task_id)
    manifest = {
        "schema": "gateway_stop_manifest.v1",
        "complete": True,
        "candidates": {"turns": [], "requests": [task_id], "roots": [task_id], "processes": []},
        "acted": {"turns": [], "requests": [task_id], "roots": [task_id], "processes": []},
        "turn_claims": {},
        "stop_attempts": [[thread.thread_id, run_id, attempt_1]],
        "stop_request_generations": {task_id: gen_snapshot},
    }

    checked_proc = threading.Event()
    gen3_registered = threading.Event()
    redeliver_finished = threading.Event()
    orig_gen_match = stop_convergence._request_generation_matches

    def pause_after_proc_check(generations, req_id, payload):
        matched = orig_gen_match(generations, req_id, payload)
        if req_id == task_id and matched and not checked_proc.is_set():
            checked_proc.set()
            assert gen3_registered.wait(5), "Gen-3 did not reach run_claimed before resume"
        return matched

    monkeypatch.setattr(stop_convergence, "_request_generation_matches", pause_after_proc_check)

    def run_redeliver():
        try:
            Context().run(redeliver_stop_interrupts, paths, manifest, agent=agent, scope=scope)
        finally:
            redeliver_finished.set()

    gen3_interrupted: list[bool] = []

    class FakeClaims:
        def acquire(self, _payload):
            return {"claim_id": "claim-gen3-real", "previous_claim": {}}

        def finish(self, payload):
            return {"status": payload.get("status", "finished")}

        def renew(self, *args, **kwargs):
            return {"status": "running"}

        def load(self, *args, **kwargs):
            return {"status": "running"}

    def gen3_run_once(_kwargs):
        from agent_py_agent.agent.concurrency.interrupt import is_interrupted

        gen3_registered.set()
        assert redeliver_finished.wait(5), "Gen-1 redeliver did not finish"
        gen3_interrupted.append(is_interrupted())
        return None

    deps = BackgroundClaimDependencies(
        claims=FakeClaims(),  # type: ignore[arg-type]
        claim_scope_id=lambda t, k: "",
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=gen3_run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=repo.recovery_claim_scope,
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_redeliver = pool.submit(run_redeliver)
        assert checked_proc.wait(5), "Gen-1 redeliver did not pause after processing generation check"

        # Simulate processing record archived directly while Gen-1 paused, Gen-2 foreground completes,
        # and Gen-3 enters background_claim.run_claimed.
        proc_path.unlink()
        assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=attempt_1, status="cancelled")["settled"]
        gen2 = repo.create_attempt(run_id, invocation_source="")
        assert repo.settle_agent_run(agent_run_id=run_id, attempt_id=gen2["attempt_id"], status="done")["settled"]
        _gen3 = repo.create_attempt(run_id, invocation_source="background_main_agent")

        f_gen3 = pool.submit(
            Context().run,
            run_claimed,
            deps,
            {"thread_id": thread.thread_id, "task_id": task_id, "reason": "thread_goal_continue"},
        )
        f_redeliver.result(timeout=5)
        f_gen3.result(timeout=5)

    assert gen3_interrupted == [False]


def test_background_dispatch_refuses_stop_fenced_root_and_interrupted_token(tmp_path: Path, monkeypatch):
    repo = RuntimeRepository(tmp_path / "runtime.sqlite3")
    run = repo.record_run_creation(
        owner_id="owner-a",
        conversation_task_id="task-root",
        thread_id="thread-root",
        run_id="main",
        role="main",
    )
    assert repo.publish_thread_stop([["thread-root", run["agent_run_id"], run["attempt_id"]]], "stop-root")

    agent = SimpleNamespace(
        subagents=SimpleNamespace(runtime_db=repo),
    )
    started = []
    monkeypatch.setattr(dispatch, "_start_background_dispatch", lambda *a, **kw: started.append((a, kw)) or {"status": "started"})
    fake_task = SimpleNamespace(id="sub-1", root_id="task-root", status="PENDING")

    res = dispatch.auto_start_tasks(agent, [fake_task], {})
    assert res["status"] == "cancelled"
    assert res["run_ids"] == []
    assert res["skipped_run_ids"] == ["sub-1"]
    assert res["reason"] == "stop_fenced"
    assert not started

    # Token cancellation also refuses before touching dispatch pool.
    unfenced_task = SimpleNamespace(id="sub-2", root_id="other-root", status="PENDING")
    token = CancellationToken()
    token.cancel("user stop")
    with bind_cancellation_token(token):
        res_tok = dispatch.auto_start_tasks(agent, [unfenced_task], {})
    assert res_tok["status"] == "cancelled"
    assert res_tok["reason"] == "stop_requested"
    assert not started

    # Queued worker inner execution aborts before calling dispatch_subagents when root becomes stop-fenced.
    marked = []
    remembered = []
    dispatch_called = []
    monkeypatch.setattr(dispatch, "mark_background_start", lambda req, **kw: marked.append(kw) or [])
    monkeypatch.setattr(dispatch, "_remember_background_result", lambda a, lid, res: remembered.append((lid, res)))

    req_agent = SimpleNamespace(
        subagents=SimpleNamespace(runtime_db=repo),
        dispatch_subagents=lambda *a, **kw: dispatch_called.append(True),
    )
    bg_req = SimpleNamespace(
        agent=req_agent,
        launch_id="launch-w52",
        run_ids=["sub-1"],
        root_id="task-root",
        backend_override=None,
        router=None,
        cfg=None,
        params=SimpleNamespace(expected_attempt_ids={"sub-1": "att-sub"}),
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(Context().run, dispatch._background_dispatch_worker_inner, bg_req).result(timeout=5)
    assert not dispatch_called
    assert marked and marked[0]["status"] == "failed"
    assert remembered and remembered[0][1]["ok"] is False


def _prepare_detached_named_goal_agent(tmp_path: Path, name: str = "周报整理"):
    from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.settings import AgentConfig

    agent = SimpleAgent(
        AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False),
        tmp_path,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "canonical_user_id": "u-1",
            "channel": "feishu",
            "channel_conversation_id": "c-1",
            "channel_user_id": "u-1",
        }
    )
    goal = agent.conversation_store.goals.create(
        {"thread_id": thread.thread_id, "objective": f"持续执行{name}", "name": name}
    )
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": goal.task_id,
            "goal": goal.objective,
            "status": "active",
            "work_kind": "goal",
            "work_name": goal.name,
            "cancellation_scope": "detached",
        }
    )
    run = agent.subagents.runtime_db.record_run_creation(
        owner_id="u-1",
        conversation_task_id=goal.task_id,
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
        invocation_source="background_main_agent",
    )
    scope_id = detached_task_claim_scope_id(thread.thread_id, goal.task_id)
    return agent, thread, goal, run, scope_id


def test_stop_named_work_interrupts_scope_isolated_bg_goal_claim_and_attempt(tmp_path: Path):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted

    agent, thread, goal, run, scope_id = _prepare_detached_named_goal_agent(tmp_path)
    repo = agent.subagents.runtime_db
    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def bg_run_once(_kwargs):
        attempt = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
        observed["attempt_id"] = attempt["attempt_id"]
        entered.set()
        assert release.wait(10), "stop_named_work did not complete in time"
        observed["interrupted"] = is_interrupted()
        return {"status": "done"}

    deps = BackgroundClaimDependencies(
        claims=agent.conversation_store.claims,
        claim_scope_id=lambda _t, _k: scope_id,
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=bg_run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=repo.recovery_claim_scope,
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            Context().run,
            run_claimed,
            deps,
            {
                "thread_id": thread.thread_id,
                "task_id": goal.task_id,
                "reason": "thread_goal_continue",
            },
        )
        assert entered.wait(5)
        agent._current_run_params = RunParams(
            request_id="foreground-req-1",
            task_attributes={
                "conversation_thread_id": thread.thread_id,
                "conversation_task_id": "foreground-ordinary",
            },
        )
        try:
            result = agent.tools.tools["stop_named_work"].execute({"kind": "goal", "name": "周报整理"})
        finally:
            release.set()
            future.result(timeout=10)

    assert result.ok is True
    assert observed.get("interrupted") is True
    assert agent.conversation_store.goals.list(thread.thread_id) == []
    link = agent.conversation_store.tasks.load(goal.task_id)
    assert link is not None and link.status == "cancelled"


def test_stop_named_work_self_stop_in_scope_isolated_bg_spares_own_claim_and_attempt(tmp_path: Path):
    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted

    agent, thread, goal, run, scope_id = _prepare_detached_named_goal_agent(tmp_path, name="日报总结")
    repo = agent.subagents.runtime_db

    sibling_task_id = "audit-sibling-1"
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": sibling_task_id,
            "goal": "同步审计周报",
            "status": "active",
            "work_kind": "audit",
            "work_name": "周报整理",
            "cancellation_scope": "detached",
        }
    )
    sibling_entered = threading.Event()
    sibling_release = threading.Event()
    sibling_observed: dict[str, object] = {}

    def sibling_worker():
        from agent_py_agent.agent.conversation.run_claim import detached_task_claim_scope_id

        sib_scope = detached_task_claim_scope_id(thread.thread_id, sibling_task_id)
        sib_claim = agent.conversation_store.claims.acquire(
            {
                "thread_id": thread.thread_id,
                "claim_scope_id": sib_scope,
                "task_id": sibling_task_id,
                "reason": "thread_goal_continue",
                "lease_seconds": 30,
            }
        )
        assert sib_claim is not None
        with register_interruptible(conversation_claim_interrupt_name(sib_claim["claim_id"])):
            sibling_entered.set()
            assert sibling_release.wait(10)
            sibling_observed["interrupted"] = is_interrupted()

    self_observed: dict[str, object] = {}

    def self_run_once(_kwargs):
        _att = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
        # Deliberately omit attempt_id from RunParams and use a different request_id to test self-exemption via claim/runtime_db.
        agent._current_run_params = RunParams(
            request_id="wake-slice-req",
            task_id=goal.task_id,
            task_attributes={
                "conversation_thread_id": thread.thread_id,
                "conversation_task_id": goal.task_id,
            },
        )
        self_observed["self_stop"] = agent.tools.tools["stop_named_work"].execute({"kind": "goal", "name": "日报总结"})
        self_observed["self_interrupted_after_self_stop"] = is_interrupted()
        self_observed["sibling_stop"] = agent.tools.tools["stop_named_work"].execute({"kind": "audit", "name": "周报整理"})
        self_observed["self_interrupted_after_sibling_stop"] = is_interrupted()
        return {"status": "done"}

    deps = BackgroundClaimDependencies(
        claims=agent.conversation_store.claims,
        claim_scope_id=lambda _t, _k: scope_id,
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=self_run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=repo.recovery_claim_scope,
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_sib = pool.submit(Context().run, sibling_worker)
        assert sibling_entered.wait(5)
        try:
            f_self = pool.submit(
                Context().run,
                run_claimed,
                deps,
                {
                    "thread_id": thread.thread_id,
                    "task_id": goal.task_id,
                    "reason": "thread_goal_continue",
                },
            )
            f_self.result(timeout=10)
        finally:
            sibling_release.set()
            f_sib.result(timeout=10)

    assert self_observed["self_stop"].ok is True
    assert self_observed["self_interrupted_after_self_stop"] is False
    assert self_observed["sibling_stop"].ok is True
    assert self_observed["self_interrupted_after_sibling_stop"] is False
    assert sibling_observed.get("interrupted") is True


def test_stop_named_work_and_interrupt_only_isolate_settled_and_foreign_generations(tmp_path: Path):
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted
    from agent_py_agent.agent.conversation.named_work import active_task_runtime_interrupt_names

    agent, thread, goal, run, _scope_id = _prepare_detached_named_goal_agent(tmp_path, name="已结束代次")
    repo = agent.subagents.runtime_db
    settled_attempt_id = run["attempt_id"]
    assert repo.settle_agent_run(
        agent_run_id=run["agent_run_id"],
        attempt_id=settled_attempt_id,
        status="done",
    )["settled"]

    # Foreign live task running on the same thread must NOT be resolved or interrupted when targeting goal.task_id.
    foreign_task_id = "audit-foreign-1"
    agent.conversation_store.tasks.bind(
        {
            "thread_id": thread.thread_id,
            "task_id": foreign_task_id,
            "goal": "并行任务",
            "status": "active",
            "work_kind": "audit",
            "work_name": "并行任务",
        }
    )
    foreign_claim = agent.conversation_store.claims.acquire(
        {
            "thread_id": thread.thread_id,
            "claim_scope_id": "",
            "task_id": foreign_task_id,
            "reason": "thread_goal_continue",
            "lease_seconds": 30,
        }
    )
    assert foreign_claim is not None

    assert active_task_runtime_interrupt_names(agent, goal.task_id, thread_id=thread.thread_id) == ()
    # Even a wrong-thread caller cannot inspect targets across threads.
    assert active_task_runtime_interrupt_names(agent, foreign_task_id, thread_id="wrong-thread") == ()

    foreign_entered = threading.Event()
    foreign_release = threading.Event()
    stale_attempt_entered = threading.Event()
    stale_attempt_release = threading.Event()
    observed: dict[str, object] = {}

    def foreign_worker():
        with register_interruptible(conversation_claim_interrupt_name(foreign_claim["claim_id"])):
            foreign_entered.set()
            assert foreign_release.wait(10)
            observed["foreign_interrupted"] = is_interrupted()

    def stale_attempt_worker():
        with register_interruptible(conversation_request_attempt_interrupt_name(goal.task_id, settled_attempt_id)):
            stale_attempt_entered.set()
            assert stale_attempt_release.wait(10)
            observed["stale_attempt_interrupted"] = is_interrupted()

    active_record = control_service._GatewayRequestRecord(
        None,
        {
            "id": goal.task_id,
            "request_id": goal.task_id,
            "conversation_thread_id": thread.thread_id,
            "conversation_task_link_status": "active",
            "conversation_cancellation_scope": "detached",
        },
        "task",
    )
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_foreign = pool.submit(Context().run, foreign_worker)
        f_stale = pool.submit(Context().run, stale_attempt_worker)
        assert foreign_entered.wait(5)
        assert stale_attempt_entered.wait(5)
        try:
            res = control_service._stop_active_task(agent, active_record, scope, interrupt_only=True)
        finally:
            foreign_release.set()
            stale_attempt_release.set()
            f_foreign.result(timeout=10)
            f_stale.result(timeout=10)

    assert res.ok is False
    assert observed.get("foreign_interrupted") is False
    assert observed.get("stale_attempt_interrupted") is False


def test_control_service_interrupt_only_without_expected_interrupts_scope_isolated_bg(tmp_path: Path):
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted

    agent, thread, goal, run, scope_id = _prepare_detached_named_goal_agent(tmp_path, name="无快照中断目标")
    repo = agent.subagents.runtime_db
    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def bg_run_once(_kwargs):
        attempt = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
        observed["attempt_id"] = attempt["attempt_id"]
        entered.set()
        assert release.wait(10), "interrupt_only did not fire in time"
        observed["interrupted"] = is_interrupted()
        return {"status": "done"}

    deps = BackgroundClaimDependencies(
        claims=agent.conversation_store.claims,
        claim_scope_id=lambda _t, _k: scope_id,
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=bg_run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=repo.recovery_claim_scope,
    )
    active_record = control_service._GatewayRequestRecord(
        None,
        {
            "id": goal.task_id,
            "request_id": goal.task_id,
            "conversation_thread_id": thread.thread_id,
            "conversation_task_link_status": "active",
            "conversation_cancellation_scope": "detached",
        },
        "task",
    )
    scope = GatewayControlScope(
        user_id="u-1",
        channel="feishu",
        conversation_id="c-1",
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        f_bg = pool.submit(
            Context().run,
            run_claimed,
            deps,
            {
                "thread_id": thread.thread_id,
                "task_id": goal.task_id,
                "reason": "thread_goal_continue",
            },
        )
        assert entered.wait(5)
        try:
            res = control_service._stop_active_task(agent, active_record, scope, interrupt_only=True)
        finally:
            release.set()
            f_bg.result(timeout=10)

    assert res.ok is True
    assert observed.get("interrupted") is True


def test_named_work_runtime_db_sqlite_row_fallback_and_self_exemption(tmp_path: Path):
    import sqlite3

    from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
    from agent_py_agent.agent.concurrency.interrupt import is_interrupted
    from agent_py_agent.agent.conversation.claim_execution_binding import (
        ClaimExecutionBinding,
        bind_claim_execution,
    )
    from agent_py_agent.agent.conversation.named_work import (
        _current_turn_interrupt_names,
        active_task_runtime_interrupt_names,
        stop_named_work_runtime,
    )

    repo = RuntimeRepository(tmp_path / "runtime.sqlite3")
    task_id = "task-sqlite-row-1"
    run = repo.record_run_creation(
        owner_id="u-1",
        conversation_task_id=task_id,
        thread_id="thread-row-1",
        run_id="main",
        role="main",
        invocation_source="background_main_agent",
    )
    row = repo.main_agent_run_for_task(task_id)
    assert isinstance(row, sqlite3.Row)
    attempt = repo.get_attempt(run["attempt_id"])
    assert isinstance(attempt, sqlite3.Row)

    # Agent with runtime_db ONLY (conversation_store=None) exercises pure sqlite3.Row fallback path.
    minimal_agent = SimpleNamespace(
        subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=None,
        _current_run_params=RunParams(
            request_id="wake-row-req",
            task_id=task_id,
            task_attributes={"conversation_thread_id": "thread-row-1", "conversation_task_id": task_id},
        ),
    )
    expected_attempt_name = conversation_request_attempt_interrupt_name(task_id, run["attempt_id"])
    assert active_task_runtime_interrupt_names(minimal_agent, task_id) == (expected_attempt_name,)

    # Simulate stop_named_work_runtime interrupting purely via RuntimeRepository sqlite3.Row fallback.
    observed: dict[str, object] = {}
    entered = threading.Event()
    release = threading.Event()

    def worker():
        with register_interruptible(expected_attempt_name):
            entered.set()
            assert release.wait(10)
            observed["interrupted"] = is_interrupted()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(Context().run, worker)
        assert entered.wait(5)
        try:
            stop_named_work_runtime(minimal_agent, task_id=task_id, kind="goal")
        finally:
            release.set()
            fut.result(timeout=10)
    assert observed.get("interrupted") is True

    # Simulate _current_turn_interrupt_names inside ClaimExecutionBinding without attempt_id on RunParams or claim JSON.
    dummy_claims = SimpleNamespace(load_report=lambda *_a, **_kw: ({}, None))
    binding = ClaimExecutionBinding(
        claims=dummy_claims,
        thread_id="thread-row-1",
        claim_id="claim-row-1",
        claim_scope_id="",
    )
    with bind_claim_execution(binding):
        spared = _current_turn_interrupt_names(minimal_agent, "thread-row-1")
    assert expected_attempt_name in spared
    assert conversation_claim_interrupt_name("claim-row-1") in spared

    # Once settled in RuntimeRepository, sqlite3.Row fallback yields ().
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"], status="done")["settled"]
    assert active_task_runtime_interrupt_names(minimal_agent, task_id) == ()


@pytest.mark.parametrize("scope_kind", ["thread", "session"])
@pytest.mark.parametrize("a2_state", ["between_slices", "running"])
@pytest.mark.parametrize("same_id", [False, True])
def test_turn_stop_fences_rotated_bg_attempt_across_scopes_and_preserves_gen2_gen3(
    gateway, scope_kind, a2_state, same_id  # noqa: F811
):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.runtime_db.operations import RuntimeStopFenced
    from agent_py_agent.agent.runtime_db.repository import BACKGROUND_INVOCATION_SOURCES
    from agent_py_agent.tests.test_stop_convergence_state_machine import (
        _queued,
        _receipt_path,
        _request,
        _thread,
    )

    root_task = "gwreq-msg-r8f1" if same_id else "task-r8f1"
    request_id = "gwreq-msg-r8f1" if same_id else "req-r8f1"
    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    store.tasks.bind({"task_id": root_task, "thread_id": thread.thread_id, "status": "active"})
    queued = _queued(gateway, thread, request_id)
    processing = paths.processing / queued.name
    queued.rename(processing)
    write_json_file_atomic(
        processing,
        {
            **read_json_file(processing),
            "status": "processing",
            "turn_phase": "open",
            "execution_attempt_id": "transport",
            "conversation_task_id": root_task,
        },
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=root_task,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    assert GatewayTaskBindingWriter(
        processing, request_id, execution_attempt_id="transport"
    ).bind_runtime_authority(
        {
            "invocation_run_id": request_id,
            "task_id": root_task,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": run["attempt_id"],
        }
    )
    a1 = run["attempt_id"]
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a1, status="done")["settled"]
    a2 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")["attempt_id"]
    if a2_state == "between_slices":
        assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a2, status="done")["settled"]

    body = {"message_id": f"stop-rot-{scope_kind}-{a2_state}-{same_id}", "scope": scope_kind}
    code, resp = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 202
    op_id = resp["operation_id"]
    manifest = read_json_file(_receipt_path(gateway, op_id))["stop_manifest"]
    assert manifest.get("fence_errors") is None
    assert [thread.thread_id, run["agent_run_id"], a2] in manifest["stop_attempts"]
    with closing(sqlite3.connect(repo.db_path)) as conn:
        fences = conn.execute("SELECT attempt_id, stop_id FROM thread_stop_fences").fetchall()
    assert (a2, op_id) in fences
    assert repo.main_agent_run_stop_fenced(root_task) is True

    for source in sorted(BACKGROUND_INVOCATION_SOURCES):
        with pytest.raises(RuntimeStopFenced):
            repo.create_attempt(run["agent_run_id"], invocation_source=source)

    # Even if a previously running A2 had not settled in RuntimeDB before background exit,
    # once A2 settles, background sources remain fenced while explicit user foreground (Gen 2)
    # and post-Gen-2 background continuation (Gen 3) remain allowed.
    if repo.get_attempt(a2)["status"] == "running":
        assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a2, status="cancelled")[
            "settled"
        ]
        for source in sorted(BACKGROUND_INVOCATION_SOURCES):
            with pytest.raises(RuntimeStopFenced):
                repo.create_attempt(run["agent_run_id"], invocation_source=source)

    gen2 = repo.create_attempt(run["agent_run_id"], invocation_source="")
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=gen2["attempt_id"], status="done")[
        "settled"
    ]
    gen3 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
    assert gen3["attempt_id"] != a2


def test_prepare_main_task_stop_fences_late_rotated_bg_attempt_before_cancel(gateway):  # noqa: F811
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.stop_convergence import stop_targets_scope
    from agent_py_agent.tests.test_stop_convergence_state_machine import _queued, _thread

    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    task_id = "task-late-rot"
    req_id = "req-late-rot"
    store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "status": "active"})
    queued = _queued(gateway, thread, req_id)
    processing = paths.processing / queued.name
    queued.rename(processing)
    write_json_file_atomic(
        processing,
        {
            **read_json_file(processing),
            "status": "processing",
            "turn_phase": "open",
            "execution_attempt_id": "exec-late-1",
            "conversation_task_id": task_id,
        },
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    a1 = run["attempt_id"]
    assert GatewayTaskBindingWriter(
        processing, req_id, execution_attempt_id="exec-late-1"
    ).bind_runtime_authority(
        {
            "invocation_run_id": req_id,
            "task_id": task_id,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": a1,
        }
    )
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a1, status="done")["settled"]
    a2 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")["attempt_id"]

    linked_record = control_service._GatewayRequestRecord(processing, read_json_file(processing))
    active_record = control_service._GatewayRequestRecord(
        None,
        {
            "id": task_id,
            "request_id": task_id,
            "conversation_thread_id": thread.thread_id,
            "conversation_task_link_status": "active",
            "conversation_cancellation_scope": "foreground",
        },
        "task",
        linked_request=linked_record,
    )
    scope = GatewayControlScope(user_id="u-1", channel="feishu", conversation_id="c-1")
    manifest_only_a1 = {
        "schema": "gateway_stop_manifest.v1",
        "complete": True,
        "candidates": {"turns": [], "requests": [req_id], "roots": [task_id], "processes": []},
        "stop_attempts": [[thread.thread_id, run["agent_run_id"], a1]],
    }

    # Without stop_id in scope, rebind must refuse rather than cancelling unfenced A2.
    with stop_targets_scope(manifest_only_a1, stop_id=""):
        with pytest.raises(ValueError, match="补封"):
            control_service._prepare_main_task_stop(agent, active_record, task_id, scope)
    link_pending = store.tasks.load(task_id)
    assert link_pending is not None and link_pending.status == "active"

    # With stop_id, rebind fences A2 under stop_id BEFORE cancelling.
    with stop_targets_scope(manifest_only_a1, stop_id="stop-late-rebind"):
        prepared = control_service._prepare_main_task_stop(agent, active_record, task_id, scope)
    assert prepared.task_link is not None
    with closing(sqlite3.connect(repo.db_path)) as conn:
        fences = conn.execute("SELECT attempt_id, stop_id FROM thread_stop_fences").fetchall()
    assert (a2, "stop-late-rebind") in fences
    assert repo.main_agent_run_stop_fenced(task_id) is True


@pytest.mark.parametrize("reason", ["thread_goal_continue", "scheduled_job_due"])
def test_bg_first_delivery_bare_name_and_prepare_main_task_stop_else_reach_managed_slice(tmp_path: Path, reason: str):
    from agent_py_agent.agent.concurrency.interrupt import (
        interrupt_by_name,
        is_interrupted,
        is_interruptible_registered,
    )

    repo = RuntimeRepository(tmp_path / "runtime.sqlite3")
    task_id = "gwreq-msg-first-delivery"
    run = repo.record_run_creation(
        owner_id="owner-a",
        conversation_task_id=task_id,
        thread_id="thread-fd",
        run_id="main",
        role="main",
    )
    started = threading.Event()
    release = threading.Event()
    seen: dict[str, object] = {}

    class FakeClaims:
        def acquire(self, _payload):
            return {"claim_id": "claim-fd-1", "previous_claim": {}}

        def finish(self, payload):
            return {"status": payload.get("status", "finished")}

        def renew(self, *args, **kwargs):
            return {"status": "running"}

        def load(self, *args, **kwargs):
            return {"status": "running"}

    def run_once(kwargs):
        seen["bare_registered"] = is_interruptible_registered(conversation_request_interrupt_name(task_id))
        seen["claim_registered"] = is_interruptible_registered(conversation_claim_interrupt_name("claim-fd-1"))
        seen["attempt_registered"] = is_interruptible_registered(
            conversation_request_attempt_interrupt_name(task_id, kwargs.get("attempt_id") or run["attempt_id"])
        )
        started.set()
        assert release.wait(5)
        seen["interrupted"] = is_interrupted()
        return None

    deps = BackgroundClaimDependencies(
        claims=FakeClaims(),  # type: ignore[arg-type]
        claim_scope_id=lambda _t, _k: "",
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=repo.recovery_claim_scope,
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(
            Context().run,
            run_claimed,
            deps,
            {"thread_id": "thread-fd", "task_id": task_id, "reason": reason},
        )
        assert started.wait(5)
        try:
            delivered = interrupt_by_name(conversation_request_interrupt_name(task_id))
        finally:
            release.set()
            fut.result(timeout=5)

    assert seen["bare_registered"] is True
    assert seen["claim_registered"] is True
    assert seen["attempt_registered"] is True
    assert delivered is True
    assert seen["interrupted"] is True

    # Also verify control_service._prepare_main_task_stop else branch (no expected_execution target.runtime_authority)
    # interrupts a live managed thread_goal_continue slice cleanly.
    agent, thread, goal, goal_run, scope_id = _prepare_detached_named_goal_agent(tmp_path / "stop_else", name="兜底停止")
    goal_repo = agent.subagents.runtime_db
    else_entered = threading.Event()
    else_release = threading.Event()
    else_seen: dict[str, object] = {}

    def else_run_once(_kwargs):
        goal_repo.create_attempt(goal_run["agent_run_id"], invocation_source="background_main_agent")
        else_entered.set()
        assert else_release.wait(10)
        else_seen["interrupted"] = is_interrupted()
        return {"status": "done"}

    goal_deps = BackgroundClaimDependencies(
        claims=agent.conversation_store.claims,
        claim_scope_id=lambda _t, _k: scope_id,
        child_owns_task=lambda _: False,
        terminal_task=lambda _: False,
        recovery_block=lambda _: None,
        source_admission=lambda _: "",
        retire_source=lambda _: None,
        run_once=else_run_once,
        runtime_facts=lambda: {},
        record_policy_failure=lambda _: None,
        lease_seconds=30,
        heartbeat_interval_seconds=10.0,
        recovery_claim_scope=goal_repo.recovery_claim_scope,
    )
    active_record = control_service._GatewayRequestRecord(
        None,
        {
            "id": goal.task_id,
            "request_id": goal.task_id,
            "conversation_thread_id": thread.thread_id,
            "conversation_task_link_status": "active",
            "conversation_cancellation_scope": "detached",
        },
        "task",
    )
    scope = GatewayControlScope(user_id="u-1", channel="feishu", conversation_id="c-1")

    with ThreadPoolExecutor(max_workers=1) as pool:
        f_else = pool.submit(
            Context().run,
            run_claimed,
            goal_deps,
            {"thread_id": thread.thread_id, "task_id": goal.task_id, "reason": "thread_goal_continue"},
        )
        assert else_entered.wait(5)
        try:
            res = control_service._stop_active_task(agent, active_record, scope, interrupt_only=False)
        finally:
            else_release.set()
            f_else.result(timeout=10)

    assert res.ok is True
    assert else_seen.get("interrupted") is True


@pytest.mark.parametrize("same_id", [True, False])
@pytest.mark.parametrize("with_claim", [False, True])
def test_fg_stop_redelivery_tick_and_retry_with_real_runtime_db(
    gateway, same_id: bool, with_claim: bool, monkeypatch  # noqa: F811
):
    import sqlite3

    from agent_py_agent.agent.concurrency.interrupt import is_interrupted
    from agent_py_agent.agent.gateway_parts import control_operation_service as operations
    from agent_py_agent.agent.gateway_parts import logging as gateway_logging
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.tests.test_stop_convergence_state_machine import (
        _queued,
        _receipt_path,
        _request,
        _thread,
    )

    root_task = "gwreq-msg-fg-r8" if same_id else "task-fg-r8"
    request_id = "gwreq-msg-fg-r8" if same_id else "req-fg-r8"
    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    store.tasks.bind({"task_id": root_task, "thread_id": thread.thread_id, "status": "active"})
    queued = _queued(gateway, thread, request_id)
    processing = paths.processing / queued.name
    queued.rename(processing)
    write_json_file_atomic(
        processing,
        {
            **read_json_file(processing),
            "status": "processing",
            "turn_phase": "open",
            "execution_attempt_id": "transport-fg",
            "conversation_task_id": root_task,
        },
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=root_task,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    assert isinstance(repo.get_attempt(run["attempt_id"]), sqlite3.Row)
    assert repo.attempt_invocation_source(run["attempt_id"]) == ""
    assert GatewayTaskBindingWriter(
        processing, request_id, execution_attempt_id="transport-fg"
    ).bind_runtime_authority(
        {
            "invocation_run_id": request_id,
            "task_id": root_task,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": run["attempt_id"],
        }
    )

    if with_claim:
        claim = store.claims.acquire(
            {
                "thread_id": thread.thread_id,
                "claim_scope_id": "",
                "task_id": f"gateway:{request_id}",
                "reason": "gateway_foreground_turn",
                "lease_seconds": 30,
            }
        )
        assert claim is not None and claim["claim_id"]

    errors: list[tuple[str, str]] = []
    original_report = gateway_logging._report_gateway_side_effect_error

    def capture(stage, ident, exc=None, *args, **kwargs):
        errors.append((stage, f"{type(exc).__name__}: {exc}" if exc is not None else "None"))
        return original_report(stage, ident, exc, *args, **kwargs)

    monkeypatch.setattr(gateway_logging, "_report_gateway_side_effect_error", capture)

    body = {"message_id": f"stop-fg-{same_id}-{with_claim}", "scope": "thread"}
    code, resp = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 202
    op_id = resp["operation_id"]

    # (d) Register bare request interrupt name in a live worker and verify redelivery reaches it cleanly.
    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def live_fg_worker():
        # Match request_worker.py: foreground turns register conversation_request_interrupt_name only.
        with register_interruptible(conversation_request_interrupt_name(request_id)):
            entered.set()
            assert release.wait(10)
            observed["interrupted"] = is_interrupted()

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(Context().run, live_fg_worker)
        assert entered.wait(5)
        try:
            # (a) Lane advance tick succeeds cleanly without raising IndexError or logging errors.
            operations._advance_stop_obligation(agent, paths, op_id)
            # (b) Same-message_id retry returns structured HTTP 202 (never RemoteDisconnected).
            code2, resp2 = _request(gateway, "POST", "/client/turn-stop", body)
            assert code2 == 202 and resp2.get("operation_id") == op_id
        finally:
            release.set()
            fut.result(timeout=10)

    assert errors == []
    assert observed.get("interrupted") is True

    # (c) After convergence deadline expires, drain_stop_obligations converges receipt to physical_exit_unconfirmed.
    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    operations.drain_stop_obligations(agent, paths)
    assert errors == []
    receipt = read_json_file(_receipt_path(gateway, op_id))
    assert receipt["state"] == "physical_exit_unconfirmed"


@pytest.mark.parametrize("proc_present", [True, False])
def test_redeliver_rotated_bg_with_real_runtime_db_preserves_gen2_gen3(
    gateway, proc_present: bool  # noqa: F811
):
    import sqlite3

    from agent_py_agent.agent.concurrency.interrupt import is_interrupted
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.stop_convergence import redeliver_stop_interrupts
    from agent_py_agent.tests.test_stop_convergence_state_machine import _queued, _thread

    agent, paths, _ = gateway
    thread = _thread(gateway)
    scope = GatewayControlScope(user_id="u-1", channel="feishu", conversation_id="c-1")
    task_id = f"task-bg-redeliver-{proc_present}"
    request_id = task_id
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        thread_id=thread.thread_id,
        run_id="main",
        role="main",
    )
    a1 = run["attempt_id"]
    queued = _queued(gateway, thread, request_id)
    proc_path = paths.processing / queued.name
    queued.rename(proc_path)
    write_json_file_atomic(
        proc_path,
        {
            **read_json_file(proc_path),
            "status": "processing",
            "turn_phase": "open",
            "attempts": 1,
            "lease_epoch": 1,
            "execution_attempt_id": "exec-bg-1",
            "conversation_task_id": task_id,
        },
    )
    assert GatewayTaskBindingWriter(
        proc_path, request_id, execution_attempt_id="exec-bg-1"
    ).bind_runtime_authority(
        {
            "invocation_run_id": request_id,
            "task_id": task_id,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": a1,
        }
    )
    write_json_file_atomic(
        proc_path,
        {**read_json_file(proc_path), "cancel_requested": True},
    )
    gen_snapshot = stop_convergence._request_generation(read_json_file(proc_path), request_id)
    if not proc_present:
        proc_path.unlink()

    # Rotate A1 -> background A2 on real RuntimeRepository sqlite3.Row (metadata_json stores invocation_source).
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a1, status="done")["settled"]
    a2 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")["attempt_id"]
    assert isinstance(repo.get_attempt(a2), sqlite3.Row)
    assert repo.attempt_invocation_source(a2) == "background_main_agent"

    manifest = {
        "schema": "gateway_stop_manifest.v1",
        "complete": True,
        "candidates": {"turns": [], "requests": [request_id], "roots": [task_id], "processes": []},
        "acted": {"turns": [], "requests": [request_id], "roots": [task_id], "processes": []},
        "turn_claims": {},
        "stop_attempts": [[thread.thread_id, run["agent_run_id"], a1]],
        "stop_request_generations": {request_id: gen_snapshot},
    }

    entered = threading.Event()
    release = threading.Event()
    observed: dict[str, object] = {}

    def bg_attempt_worker():
        with register_interruptible(conversation_request_attempt_interrupt_name(task_id, a2)):
            entered.set()
            assert release.wait(10)
            observed["attempt_interrupted"] = is_interrupted()

    def bare_listener():
        with register_interruptible(conversation_request_interrupt_name(request_id)):
            entered.set()
            assert release.wait(10)
            observed["bare_interrupted"] = is_interrupted()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_att = pool.submit(Context().run, bg_attempt_worker)
        assert entered.wait(5)
        entered.clear()
        f_bare = pool.submit(Context().run, bare_listener)
        assert entered.wait(5)
        try:
            Context().run(redeliver_stop_interrupts, paths, manifest, agent=agent, scope=scope)
        finally:
            release.set()
            f_att.result(timeout=10)
            f_bare.result(timeout=10)

    assert observed.get("attempt_interrupted") is True
    assert observed.get("bare_interrupted") is False

    # Explicit user Gen 2 and post-Gen-2 background Gen 3 stay allowed after A2 settles.
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a2, status="done")["settled"]
    gen2 = repo.create_attempt(run["agent_run_id"], invocation_source="")
    assert repo.attempt_invocation_source(gen2["attempt_id"]) == ""
    assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=gen2["attempt_id"], status="done")[
        "settled"
    ]
    gen3 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
    assert repo.attempt_invocation_source(gen3["attempt_id"]) == "background_main_agent"


@pytest.mark.parametrize("style", ["background_claim", "direct_attempt"])
def test_redelivery_bare_name_atomic_isolation_against_late_bg_gen3(
    gateway, style: str, monkeypatch  # noqa: F811
):
    from agent_py_agent.agent.concurrency.interrupt import (
        InterruptHandle,
        continuation_interrupt_scope,
        is_interrupted,
    )
    from agent_py_agent.agent.gateway_parts import control_operation_service as operations
    from agent_py_agent.agent.gateway_parts import stop_convergence as sc
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.tests.test_stop_convergence_state_machine import (
        _queued,
        _request,
        _thread,
    )

    agent, paths, _ = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    task_id = f"task-p1-1-{style}"
    request_id = f"req-p1-1-{style}"
    store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "status": "active"})
    queued = _queued(gateway, thread, request_id)
    proc_path = paths.processing / queued.name
    queued.rename(proc_path)
    write_json_file_atomic(
        proc_path,
        {
            **read_json_file(proc_path),
            "status": "processing",
            "turn_phase": "open",
            "execution_attempt_id": f"exec-p1-1-{style}",
            "conversation_task_id": task_id,
        },
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    a1 = run["attempt_id"]
    assert GatewayTaskBindingWriter(
        proc_path, request_id, execution_attempt_id=f"exec-p1-1-{style}"
    ).bind_runtime_authority(
        {
            "invocation_run_id": request_id,
            "task_id": task_id,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": a1,
        }
    )

    body = {"message_id": f"stop-p1-1-{style}", "scope": "thread"}
    code, resp = _request(gateway, "POST", "/client/turn-stop", body)
    assert code == 202
    op_id = resp["operation_id"]
    # Clear pending_first_delivery on the first lane tick while A1 remains open/running so the
    # same-message_id HTTP retry enters redeliver_stop_interrupts directly.
    operations._advance_stop_obligation(agent, paths, op_id)

    # Keep processing/<req>.json unchanged on disk, verify A1 first, then race A1->A2->A3
    # right before bare-name redelivery runs.
    a3_entered = threading.Event()
    release_a3 = threading.Event()
    observed: dict[str, object] = {}
    pool = ThreadPoolExecutor(max_workers=1)
    a3_future_holder: list[object] = []

    class FakeClaims:
        def acquire(self, _payload):
            return {"claim_id": f"claim-p1-1-{style}", "previous_claim": {}}

        def finish(self, payload):
            return {"status": payload.get("status", "finished")}

        def renew(self, *args, **kwargs):
            return {"status": "running"}

        def load(self, *args, **kwargs):
            return {"status": "running"}

    def start_a3_worker(a3_id: str) -> None:
        if style == "background_claim":
            def a3_run_once(_kwargs):
                a3_entered.set()
                assert release_a3.wait(10)
                observed["a3_interrupted"] = is_interrupted()
                return None

            deps = BackgroundClaimDependencies(
                claims=FakeClaims(),  # type: ignore[arg-type]
                claim_scope_id=lambda _t, _k: "",
                child_owns_task=lambda _: False,
                terminal_task=lambda _: False,
                recovery_block=lambda _: None,
                source_admission=lambda _: "",
                retire_source=lambda _: None,
                run_once=a3_run_once,
                runtime_facts=lambda: {},
                record_policy_failure=lambda _: None,
                lease_seconds=30,
                heartbeat_interval_seconds=10.0,
                recovery_claim_scope=repo.recovery_claim_scope,
            )
            a3_future_holder.append(
                pool.submit(
                    Context().run,
                    run_claimed,
                    deps,
                    {"thread_id": thread.thread_id, "task_id": task_id, "reason": "thread_goal_continue"},
                )
            )
        else:
            def direct_worker() -> None:
                handle = InterruptHandle()
                with (
                    continuation_interrupt_scope(handle),
                    register_interruptible(conversation_request_interrupt_name(request_id)),
                    register_interruptible(conversation_request_attempt_interrupt_name(task_id, a3_id)),
                ):
                    a3_entered.set()
                    assert release_a3.wait(10)
                    observed["a3_interrupted"] = is_interrupted() or handle.cancelled

            a3_future_holder.append(pool.submit(Context().run, direct_worker))
        assert a3_entered.wait(5), "A3 worker did not enter registered state"

    orig_source_fn = repo.attempt_invocation_source
    raced = False

    def race_after_a1_source(attempt_id: str) -> str:
        nonlocal raced
        src = orig_source_fn(attempt_id)
        if not raced and attempt_id == a1:
            raced = True
            current_a1 = repo.get_attempt(a1)
            if current_a1 is not None and current_a1["status"] in {"pending", "running"}:
                assert repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=a1, status="done")[
                    "settled"
                ]
            a2 = repo.create_attempt(run["agent_run_id"], invocation_source="")
            assert repo.settle_agent_run(
                agent_run_id=run["agent_run_id"], attempt_id=a2["attempt_id"], status="done"
            )["settled"]
            a3 = repo.create_attempt(run["agent_run_id"], invocation_source="background_main_agent")
            start_a3_worker(a3["attempt_id"])
        return src

    monkeypatch.setattr(repo, "attempt_invocation_source", race_after_a1_source)
    try:
        code2, resp2 = _request(gateway, "POST", "/client/turn-stop", body)
        assert code2 == 202 and resp2.get("operation_id") == op_id
        assert raced is True
    finally:
        release_a3.set()
        for fut in a3_future_holder:
            fut.result(timeout=10)
        pool.shutdown(wait=True)

    assert observed.get("a3_interrupted") is False
    monkeypatch.setattr(sc, "redeliver_stop_interrupts", lambda *_a, **_kw: None)
    code_get, polled = _request(gateway, "GET", f"/control-status/{op_id}")
    assert code_get == 200 and polled["operation_id"] == op_id


def test_drain_stop_obligations_exposes_monotonic_error_counter_in_status_health(
    gateway, monkeypatch  # noqa: F811
):
    from agent_py_agent.agent.gateway_parts import control_operation_service as operations
    from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
    from agent_py_agent.tests.test_stop_convergence_state_machine import (
        _obligations,
        _queued,
        _request,
        _thread,
    )

    agent, paths, server = gateway
    thread = _thread(gateway)
    store = agent.conversation_store
    task_id = "task-p1-3-health"
    request_id = task_id
    store.tasks.bind({"task_id": task_id, "thread_id": thread.thread_id, "status": "active"})
    queued = _queued(gateway, thread, request_id)
    proc_path = paths.processing / queued.name
    queued.rename(proc_path)
    write_json_file_atomic(
        proc_path,
        {
            **read_json_file(proc_path),
            "status": "processing",
            "turn_phase": "open",
            "execution_attempt_id": "exec-p1-3",
            "conversation_task_id": task_id,
        },
    )
    repo = agent.subagents.runtime_db
    run = repo.record_run_creation(
        owner_id=agent.home_paths.owner_id,
        conversation_task_id=task_id,
        run_id="main",
        thread_id=thread.thread_id,
        role="main",
    )
    assert GatewayTaskBindingWriter(
        proc_path, request_id, execution_attempt_id="exec-p1-3"
    ).bind_runtime_authority(
        {
            "invocation_run_id": request_id,
            "task_id": task_id,
            "run_id": "main",
            "agent_run_id": run["agent_run_id"],
            "attempt_id": run["attempt_id"],
        }
    )

    monkeypatch.setattr(agent.config, "gateway_stop_late_proof_window_seconds", 0)
    assert stop_convergence.due_stop_obligations(paths) == ([], None)
    server.status_publisher._refresh_once()
    code_pre, st_pre = _request(gateway, "GET", "/status")
    assert code_pre == 200
    pre_stop = st_pre["health"]["stop"]
    baseline_errors = int(pre_stop["drain_stop_obligation_errors"])
    baseline_count = int(pre_stop["counts"].get("drain_stop_obligation_error", 0))
    baseline_open = int(pre_stop["open_obligations"] or 0)

    code_stop, resp_stop = _request(gateway, "POST", "/client/turn-stop", {"message_id": "stop-p1-3", "scope": "thread"})
    assert code_stop == 202
    op_id = resp_stop["operation_id"]
    assert _obligations(gateway) == [op_id]

    orig_advance = operations._advance_stop_obligation
    injected = False

    def fail_once(ag, p, op):
        nonlocal injected
        if not injected:
            injected = True
            raise OSError("simulated transient drain failure")
        return orig_advance(ag, p, op)

    monkeypatch.setattr(operations, "_advance_stop_obligation", fail_once)
    operations.drain_stop_obligations(agent, paths)
    assert injected is True

    server.status_publisher._refresh_once()
    code_mid, st_mid = _request(gateway, "GET", "/status")
    assert code_mid == 200
    mid_stop = st_mid["health"]["stop"]
    assert mid_stop["drain_stop_obligation_errors"] == baseline_errors + 1
    assert mid_stop["counts"]["drain_stop_obligation_error"] == baseline_count + 1
    assert mid_stop["open_obligations"] == baseline_open + 1

    # Settle underlying execution and expire convergence deadline so drain_stop_obligations settles cleanly.
    proc_path.unlink()
    current_att = repo.get_attempt(run["attempt_id"])
    if current_att is not None and current_att["status"] in {"pending", "running"}:
        assert repo.settle_agent_run(
            agent_run_id=run["agent_run_id"], attempt_id=run["attempt_id"], status="done"
        )["settled"]
    monkeypatch.setattr(stop_convergence, "STOP_CONVERGENCE_DEADLINE_SECONDS", 0.0)
    with stop_convergence._LOCK:
        idx = stop_convergence._INDEXES.get(stop_convergence._root_key(paths))
        if idx is not None and op_id in idx.records:
            idx.records[op_id] = dict(idx.records[op_id], next_check_at=0.0)
    operations.drain_stop_obligations(agent, paths)

    server.status_publisher._refresh_once()
    code_post, st_post = _request(gateway, "GET", "/status")
    assert code_post == 200
    post_stop = st_post["health"]["stop"]
    assert _obligations(gateway) == []
    assert post_stop["open_obligations"] == baseline_open
    assert post_stop["drain_stop_obligation_errors"] == baseline_errors + 1
    assert post_stop["counts"]["drain_stop_obligation_error"] == baseline_count + 1
