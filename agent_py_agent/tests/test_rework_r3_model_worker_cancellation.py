"""R3-R1：默认超时的真实业务取消，以及原模型 worker 的保留权交接。"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFailureParams,
    ModelCallLedger,
    ModelCallStartedParams,
    model_call_drain_snapshot,
)
from agent_py_agent.agent.conversation.background_team_lifecycle import (
    identity_outstanding,
    reconcile_background_identity,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.test_mega_background_lifecycle_controls import (
    native_cancellation_case,
    native_task_work_file,
    ready_index,
)
from agent_py_agent.tests.test_tool_model_generation import _capture_model_work_items


def _started_call(ledger, call_id, *, run_id="original-run", attempt_id="original-attempt"):
    ledger.started(ModelCallStartedParams(call_id=call_id, backend="controlled", model="fixture",
        input_tokens=1, output_tokens_estimate=1, run_id=run_id, metadata={"attempt_id": attempt_id}))


def _retentions(ledger, call_id):
    return [token for source, row, tokens in model_call_drain_snapshot()
            if source is ledger and row.call_id == call_id for token in tokens]


# LLM: The held model call runs as one RUNNING item on a reusable pool thread. Select that exact item by the thread
#   ident C1.7 publishes while it runs, so completion is judged per item instead of by the pool thread's lifetime.
def _held_model_item(handles, backend):
    held, = [handle for handle in handles if handle.ident == backend.waiting_worker.ident]
    return held


def _facts(agent, worker, future, task_id):
    task = agent.conversation_store.session_tasks.require(task_id)
    claim = agent.conversation_store.claims.load(task.target_thread_id)
    ref = claim["runtime_authority"]
    repo = agent.subagents.runtime_db
    return {"timeout": agent.config.request_timeout, "worker_alive": worker.is_alive(),
        "scheduler_done": future.done(), "claim_id": claim["claim_id"], "claim_status": claim["status"],
        "run_id": ref["run_id"], "attempt_id": ref["attempt_id"],
        "attempt_status": repo.get_attempt(ref["attempt_id"])["status"],
        "execution_lock": repo.get_agent_run_exec_lock(ref["agent_run_id"]),
        "worker_exit_unknown": task.metadata.get("cancellation_control", {}).get("model_worker_exit_unknown", False),
        "retained_original": any(row.run_id == ref["run_id"] and row.metadata.get("attempt_id") == ref["attempt_id"]
                                 for _ledger, row, _tokens in model_call_drain_snapshot())}


@pytest.mark.parametrize("execution_only", [False, True])
def test_default_timeout_cancellation_waits_for_worker_then_retires(tmp_path, monkeypatch, execution_only):
    timeout = AgentConfig().request_timeout
    assert timeout == 240
    agent, backend, scheduler, call, task_id, view = native_cancellation_case(tmp_path, request_timeout=timeout)
    store, repo = agent.conversation_store, agent.subagents.runtime_db
    foreign = ModelCallLedger()
    foreign_tokens = []
    handles, held = _capture_model_work_items(monkeypatch), None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scheduler.tick)
        try:
            assert backend.waiting.wait(15)
            held = _held_model_item(handles, backend)
            task = store.session_tasks.require(task_id)
            ref = store.claims.load(task.target_thread_id)["runtime_authority"]
            # 同 run 的另一 attempt、同 attempt 的另一 run 都不能阻塞本次准确核收。
            for index, (run, attempt) in enumerate(((ref["run_id"], "other-attempt"), ("other-run", ref["attempt_id"]))):
                call_id = f"foreign-{index}"
                _started_call(foreign, call_id, run_id=run, attempt_id=attempt)
                foreign_tokens.append(foreign.retain_call(call_id))
                foreign.failed(ModelCallFailureParams(call_id=call_id, error_type="logical_terminal"))
            action = "executions.cancel" if execution_only else "tasks.cancel"
            params = ({"run_id": ref["run_id"], "attempt_id": ref["attempt_id"], "include_descendants": True}
                      if execution_only else {"task_id": task_id, "include_descendants": True})
            assert call(action, params)["state"] == "pending"
            future.result(timeout=15)
            live = _facts(agent, held, future, task_id)
            print("cancelled-worker-live", live)
            assert live["worker_alive"] and live["scheduler_done"]
            assert live["claim_status"] == "cancelled" and live["attempt_status"] == "cancelled"
            assert live["execution_lock"] is None
            assert call(action, params)["state"] == "pending"
            if not execution_only:
                ready_index(store)
                retiring = call("background_agents.retire", {"agent_id": view["agent_id"], "disposition": "drain"},
                    expected_revision=view["revision"], idempotency_key="default-timeout-retire")
                assert retiring["agent"]["identity_state"] == "retiring"
            backend.release.set()
            assert held.join(timeout=15) and backend.returned.is_set()
            exited = _facts(agent, held, future, task_id)
            print("original-worker-joined", exited)
            assert call(action, params)["state"] == "completed"
            assert foreign_tokens and all(_retentions(foreign, f"foreign-{index}") for index in range(2))
            if execution_only:
                assert call("tasks.cancel", {"task_id": task_id, "include_descendants": True})["state"] == "completed"
                pending = [wake for wake in store.wakes.pending(limit=0) if wake.thread_id == task.target_thread_id]
                assert len(pending) == 1
                wake = pending[0]
                assert wake.reason == "session_task" and wake.metadata["session_task_id"] == task_id
                assert wake.dedupe_key == f"session_task:{task_id}:dispatch"
                state, error = store.wakes.attempts.state_report(wake.wake_signal_id)
                assert error is None
                due = max(time.time(), state.next_attempt_at, scheduler._wake_retry_after.get(wake.wake_signal_id, 0))
                print("original-dispatch-wake-backoff", state.to_dict())
                # 原派活 wake 在 execution 取消后仍处退避；沿公开时钟推进到真实到期点，由原调度器核收。
                scheduler.tick_thread(task.target_thread_id, now=due)
                assert not any(row.wake_signal_id == wake.wake_signal_id for row in store.wakes.pending(limit=0))
                assert backend.calls == 2
                ready_index(store)
                call("background_agents.retire", {"agent_id": view["agent_id"], "disposition": "drain"},
                    expected_revision=view["revision"], idempotency_key="default-timeout-retire")
            for _ in range(3):
                retired = reconcile_background_identity(agent, view["agent_id"])
                if retired.metadata["background_agent"]["identity_state"] == "retired":
                    break
            assert retired.metadata["background_agent"]["identity_state"] == "retired", (
                identity_outstanding(agent, retired), store.session_tasks.require(task_id).metadata["cancellation_control"])
            assert not store.session_tasks.require(task_id).metadata["cancellation_control"]["outstanding_refs"]
            assert repo.get_agent_run_exec_lock(ref["agent_run_id"]) is None
            assert backend.calls == 2
            assert native_task_work_file(agent, task_id, "before-cancel-result.txt").read_text() == "harmless original result"
            assert not native_task_work_file(agent, task_id, "after-cancel-result.txt").exists()
        finally:
            backend.release.set()
            if held is not None:
                held.join(timeout=15)
            for token in foreign_tokens:
                token.release()
            future.result(timeout=15)


def _guard_state(ledger, call_id="guard-call"):
    return SimpleNamespace(ledger=ledger, call_id=call_id,
                           liveness=SimpleNamespace(abandon=lambda: None))


def _guard_request():
    return SimpleNamespace(agent=SimpleNamespace(config=AgentConfig(), backend=SimpleNamespace()), prompt="fixture")


def test_logical_failure_and_caller_timeout_do_not_release_worker_retention(monkeypatch):
    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    entered, release = Event(), Event()
    workers = _capture_model_work_items(monkeypatch)

    def backend(*_args):
        entered.set()
        assert release.wait(10)
        return "late"

    monkeypatch.setattr(generation, "_effective_model_request_timeout_seconds", lambda *_args: .01)
    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    try:
        with pytest.raises(generation.ProviderTimeoutError):
            generation._generate_through_wall_guard(_guard_request(), _guard_state(ledger))
        assert entered.is_set() and workers[0].is_alive()
        ledger.failed(ModelCallFailureParams(call_id="guard-call", error_type="logical_failure"))
        assert _retentions(ledger, "guard-call"), "logical terminal cannot release the actual worker"
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=10)
    assert not _retentions(ledger, "guard-call")


@pytest.mark.parametrize("missing", ["ledger", "call", "retention"])
def test_missing_or_failed_exact_retention_prevents_backend_start(monkeypatch, missing):
    ledger = ModelCallLedger()
    if missing != "call":
        _started_call(ledger, "guard-call")
    calls = []
    monkeypatch.setattr(generation, "_generate_backend_response", lambda *_args: calls.append(True))
    if missing == "retention":
        def deny(_call_id):
            raise RuntimeError("retention unavailable")
        monkeypatch.setattr(ledger, "retain_call", deny)
    with pytest.raises((AttributeError, KeyError, RuntimeError, ValueError)):
        generation._generate_through_wall_guard(_guard_request(), _guard_state(None if missing == "ledger" else ledger))
    assert calls == []


@pytest.mark.parametrize("factory", ["_GenerationResultQueue", "copy_context", "MODEL_CALL_POOL"])
def test_failure_before_worker_construction_leaves_no_retention(monkeypatch, factory):
    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("worker construction failed before start")

    # The model pool's prepare builds the work item; the other two names are called directly.
    monkeypatch.setattr(generation, factory,
                        SimpleNamespace(prepare=unavailable) if factory == "MODEL_CALL_POOL" else unavailable)
    with pytest.raises(RuntimeError, match="construction failed"):
        generation._generate_through_wall_guard(_guard_request(), _guard_state(ledger))
    assert not _retentions(ledger, "guard-call")


def test_start_ack_failure_keeps_retention_until_original_worker_cleanup(monkeypatch):
    from agent_py_agent.agent.conversation import background_shutdown

    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    entered, release = Event(), Event()
    workers = []

    def backend(*_args):
        entered.set()
        assert release.wait(10)
        return "late"

    def lose_ack(handle, *, on_proven_not_started=None):
        workers.append(handle)
        handle.start()
        assert entered.wait(5)
        raise RuntimeError("worker started but startup acknowledgement lost")

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    monkeypatch.setattr(background_shutdown, "start_background_model_work_item", lose_ack)
    try:
        with pytest.raises(RuntimeError, match="acknowledgement lost"):
            generation._generate_through_wall_guard(_guard_request(), _guard_state(ledger))
        ledger.failed(ModelCallFailureParams(call_id="guard-call", error_type="logical_failure"))
        assert workers[0].is_alive()
        assert _retentions(ledger, "guard-call"), "startup error is not proof of no worker"
    finally:
        release.set()
        for worker in workers:
            worker.join(timeout=10)
    assert not _retentions(ledger, "guard-call")


def test_worker_retention_includes_final_interrupt_cleanup(monkeypatch):
    from agent_py_agent.agent.concurrency import work_item_pool

    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    entered_cleanup, release_cleanup = Event(), Event()
    threads, workers = [], _capture_model_work_items(monkeypatch)
    original_cleanup = work_item_pool.set_interrupt

    def backend(*_args):
        threads.append(current_thread())
        return "result"

    # After the item the pool clears the interrupt flag and only then runs the item-local reset that releases the
    # retention. Hold that final clear, and only on the thread that ran the provider call.
    def cleanup(active, thread_id=None):
        if threads and current_thread() is threads[0] and not entered_cleanup.is_set():
            entered_cleanup.set()
            assert release_cleanup.wait(10)
        return original_cleanup(active, thread_id)

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    monkeypatch.setattr(work_item_pool, "set_interrupt", cleanup)
    try:
        assert generation._generate_through_wall_guard(_guard_request(), _guard_state(ledger)) == "result"
        assert entered_cleanup.wait(5)
        ledger.failed(ModelCallFailureParams(call_id="guard-call", error_type="logical_terminal"))
        assert workers[0].is_alive() and _retentions(ledger, "guard-call")
    finally:
        release_cleanup.set()
        for worker in workers:
            worker.join(timeout=10)
    assert not _retentions(ledger, "guard-call")


def test_zero_timeout_direct_call_keeps_existing_untracked_compatibility(monkeypatch):
    monkeypatch.setattr(generation, "_effective_model_request_timeout_seconds", lambda *_args: 0)
    calls = []
    monkeypatch.setattr(generation, "_invoke_backend_generate", lambda *_args: calls.append("direct") or "done")
    assert generation._generate_through_wall_guard(_guard_request(), _guard_state(None)) == "done"
    assert calls == ["direct"]


def test_untracked_legacy_marker_is_not_cleared_by_empty_current_ledger(tmp_path, monkeypatch):
    agent, backend, scheduler, call, task_id, _view = native_cancellation_case(
        tmp_path, request_timeout=AgentConfig().request_timeout)
    store, repo = agent.conversation_store, agent.subagents.runtime_db
    handles, held = _capture_model_work_items(monkeypatch), None
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(scheduler.tick)
        try:
            assert backend.waiting.wait(15)
            held = _held_model_item(handles, backend)
            task = store.session_tasks.require(task_id)
            binding = store.claims.load(task.target_thread_id)["runtime_authority"]
            params = {"task_id": task_id, "include_descendants": True}
            assert call("tasks.cancel", params)["state"] == "pending"
            future.result(timeout=15)
            backend.release.set()
            assert held.join(timeout=15)
            assert not any(row.run_id == binding["run_id"] and row.metadata.get("attempt_id") == binding["attempt_id"]
                           for _ledger, row, _tokens in model_call_drain_snapshot())
            ref = repo.parent_execution_ref(owner_id=str(agent.home_paths.owner_id), run_id=binding["run_id"],
                                           attempt_id=binding["attempt_id"])
            # 模拟无原worker/进程身份的旧canonical记录；外部测试持有的Thread不能替它补签证据。
            store.session_tasks.record_execution_cancellation_control(task_id, execution_ref=ref,
                outstanding_refs=[ref.run_id], model_worker_exit_unknown=True)
            current = store.session_tasks.record_execution_cancellation_control(task_id, execution_ref=ref,
                outstanding_refs=[], model_worker_exit_unknown=False)
            assert current.metadata["cancellation_control"]["model_worker_exit_unknown"] is True
            assert call("tasks.cancel", params)["state"] == "pending"
            with pytest.raises(ValueError, match="MODEL_WORKER_EXIT_UNCONFIRMED"):
                store.session_tasks.record_cancellation_control(task_id, outstanding_refs=[], execution_ref=ref,
                    confirmed_refs=(ref.run_id, task_id, current.conversation_request_id),
                    expected_resource_refs=current.metadata["cancellation_control"]["resource_refs"])
        finally:
            backend.release.set()
            if held is not None:
                held.join(timeout=15)
            future.result(timeout=15)


@pytest.mark.parametrize("ending", ["success", "cancel", "timeout"])
def test_wall_guard_can_park_one_physical_model_call(monkeypatch, ending):
    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    entered, release, abandoned = Event(), Event(), Event()
    calls = []
    state = _guard_state(ledger)
    state.liveness.abandon = abandoned.set

    def backend(*_args):
        calls.append(current_thread().ident)
        entered.set()
        assert release.wait(10)
        return "one result"

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    if ending == "timeout":
        monkeypatch.setattr(generation, "_effective_model_request_timeout_seconds", lambda *_: .01)

    with register_interruptible("parked-original-model"):
        steps = generation._generate_through_wall_guard_steps(_guard_request(), state)
        parked = next(steps)
        try:
            assert entered.wait(5)
            assert len(calls) == 1 and calls[0] != current_thread().ident
            assert not parked.exited() and _retentions(ledger, "guard-call")
            if ending != "timeout":
                assert parked.try_result() is None

            if ending == "success":
                release.set()
                assert parked.worker.join(5)
                with pytest.raises(StopIteration) as result:
                    steps.send(parked.try_result())
                assert result.value.value == "one result"
                assert not abandoned.is_set()
            else:
                if ending == "cancel":
                    assert interrupt_by_name("parked-original-model")
                    error = InterruptedError
                else:
                    assert parked.deadline is not None
                    while time.monotonic() < parked.deadline:
                        time.sleep(.001)
                    error = generation.ProviderTimeoutError
                with pytest.raises(error):
                    steps.send(parked.try_result())
                assert abandoned.is_set()
                assert not parked.exited() and _retentions(ledger, "guard-call")
        finally:
            steps.close()
            release.set()
            assert parked.worker.join(5)
    assert parked.exited() and not _retentions(ledger, "guard-call")
    assert parked.results.empty() and len(calls) == 1


@pytest.mark.parametrize("phase,reject_resume", [("stop", False), ("timeout", False), ("stop", True)])
def test_gateway_model_continuation_releases_only_the_parent_worker(tmp_path, monkeypatch, phase, reject_resume):
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import (
        GatewayRequestContinuations,
        read_model_wait_closeout,
    )

    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    entered, release, abandoned = Event(), Event(), Event()
    state = _guard_state(ledger)
    state.liveness.abandon = abandoned.set
    physical_calls = []

    def backend(*_args):
        marker = read_model_wait_closeout(json.loads(path.read_text()))
        assert marker is not None and marker["phase"] == "prepared"
        physical_calls.append(current_thread().ident)
        entered.set()
        assert release.wait(10)
        return "late result"

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    if phase == "timeout":
        monkeypatch.setattr(generation, "_effective_model_request_timeout_seconds", lambda *_: .2)
    path = tmp_path / "gateway/requests/processing/request.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "id": "request", "request_id": "request", "status": "processing",
        "execution_attempt_id": "attempt", "lease_epoch": 7, "lease_owner": "worker",
    }))
    claim = GatewayClaim(path, "request", "attempt", 7, "worker")
    with gateway_turn_transition(gateway_paths_from_root(path.parent.parent.parent), claim.request_id):
        pass

    def gateway_steps():
        with register_interruptible("original-request-name"):
            return (yield from generation._generate_through_wall_guard_steps(_guard_request(), state, force_park=True))

    rejected = Event()
    submissions = 0

    with ThreadPoolExecutor(max_workers=1) as executor:
        def submit_fragment(*args):
            nonlocal submissions
            submissions += 1
            if reject_resume and submissions == 2:
                rejected.set()
                raise RuntimeError("resuming pool temporarily refused work")
            return executor.submit(*args)

        continuations = GatewayRequestContinuations(SimpleNamespace(submit=submit_fragment))
        future = continuations.submit(claim, gateway_steps)
        try:
            assert entered.wait(5)
            parent_reused = executor.submit(lambda: current_thread().ident).result(5)
            assert len(physical_calls) == 1 and physical_calls[0] != parent_reused
            assert not future.done() and _retentions(ledger, "guard-call")
            if phase == "stop":
                assert interrupt_by_name("original-request-name")
            if reject_resume:
                assert rejected.wait(5)
                assert not future.done() and _retentions(ledger, "guard-call")
            assert abandoned.wait(5)
            until = time.monotonic() + 5
            while True:
                row = json.loads(path.read_text())
                marker = read_model_wait_closeout(row)
                if marker is not None and marker["phase"] == phase:
                    break
                assert time.monotonic() < until
                time.sleep(.001)
            assert row["status"] == "processing" and row["status_phase"] == "closing"
            assert not future.done() and _retentions(ledger, "guard-call")
        finally:
            release.set()
        error = InterruptedError if phase == "stop" else generation.ProviderTimeoutError
        with pytest.raises(error):
            future.result(5)
        assert continuations.drain().result(5) is None
    assert not _retentions(ledger, "guard-call") and len(physical_calls) == 1


def test_rejected_gateway_model_executor_leaves_no_active_continuation(tmp_path):
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations

    path = tmp_path / "unstarted.json"
    claim = GatewayClaim(path, "unstarted", "attempt", 1, "worker")
    executor = ThreadPoolExecutor(max_workers=1)
    executor.shutdown()
    controller = GatewayRequestContinuations(executor)
    states = []

    def steps():
        states.append("entered")
        yield None

    with pytest.raises(RuntimeError, match="cannot schedule new futures"):
        controller.submit(claim, steps)
    observer = controller._observer
    assert controller.drain().result(2) is None
    if observer is not None:
        observer.join(2)
        assert not observer.is_alive()
    assert not states and not path.exists() and controller._observer is None


def test_gateway_body_uses_parked_model_recovery_scope_without_running_it_synchronously(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_execution

    original = {"id": "test-request"}
    body = {
        "response": {"kind": "ask"}, "agent": SimpleNamespace(config=AgentConfig()), "request": original,
        "request_path": tmp_path / "processing.json", "response_path": tmp_path / "response.json",
        "request_id": original["id"],
    }
    parked = object()
    recorded = []

    def run_steps(context):
        assert context.request is original
        response = yield parked
        return response

    def sync_run(_context):
        pytest.fail("Parked Gateway body ran the synchronous model adapter")

    monkeypatch.setattr(request_execution, "_run_gateway_ask_steps", run_steps)
    monkeypatch.setattr(request_execution, "_run_gateway_ask", sync_run)
    monkeypatch.setattr(request_execution, "_update_response_from_result",
                        lambda response, result, source: recorded.append((response, result, source)))
    steps = request_execution._execute_gateway_request_body_steps(body, None)
    assert next(steps) is parked and not recorded
    with pytest.raises(StopIteration):
        steps.send("worker result")
    assert recorded == [(body["response"], "worker result", original)]


@pytest.mark.parametrize("reason,control_owns_cancel", [("request_cancelled", True), ("gateway_shutdown", False)])
def test_model_closeout_preserves_original_interruption_reason(tmp_path, reason, control_owns_cancel):
    from agent_py_agent.agent.gateway_parts import request_execution

    original = {"id": "model-request", "execution_attempt_id": "attempt", "lease_epoch": 7, "lease_owner": "writer"}
    marker = {
        "schema_version": "gateway_model_wait_closeout.v1", "request_id": original["id"],
        "execution_attempt_id": "attempt", "lease_epoch": 7, "lease_owner": "writer",
        "model_call_id": "model-call", "phase": "stop", "reason": reason,
    }
    path = tmp_path / "retained-processing.json"
    path.write_text(json.dumps({**original, "model_wait_closeout": marker, "cancel_requested": control_owns_cancel}))
    context = {"request_id": original["id"], "request": original, "request_path": path}
    response = {}

    assert request_execution._observe_gateway_execution_failure(
        SimpleNamespace(), context, response, InterruptedError("physical model exited"),
    ) is False
    assert response["status"] == "interrupted" and response["error_code"] == "INTERRUPTED"
    assert response["interruption_reason"] == reason and response["ok"] is control_owns_cancel
    assert ("channel_delivery" in response) is control_owns_cancel

    later = {**context, "request": {**original, "execution_attempt_id": "different"}}
    assert request_execution._apply_model_wait_interruption(later, {}) is False
    path.write_text(json.dumps({**original, "model_wait_closeout": {**marker, "phase": ["stop"]}}))
    assert request_execution._apply_model_wait_interruption(context, {}) is False


def test_model_wall_deadline_closeout_keeps_timeout_separate(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_execution

    request = {"id": "model-request", "execution_attempt_id": "attempt", "lease_epoch": 7, "lease_owner": "writer"}
    marker = {
        "schema_version": "gateway_model_wait_closeout.v1", "request_id": request["id"],
        "execution_attempt_id": "attempt", "lease_epoch": 7, "lease_owner": "writer",
        "model_call_id": "model-call", "phase": "timeout", "reason": "provider_wall_deadline",
    }
    path = tmp_path / "retained-processing.json"
    path.write_text(json.dumps({**request, "model_wait_closeout": marker}))
    context = {"request_id": request["id"], "request": request, "request_path": path}
    response = {}
    monkeypatch.setattr(request_execution, "_gateway_user_error", lambda *_: "timeout projection")

    error = generation.ProviderTimeoutError("physical model exited", stage="wall_clock")
    assert request_execution._observe_gateway_execution_failure(SimpleNamespace(), context, response, error) is False
    assert response["status"] == "failed" and response["error_code"] == "PROVIDER_TIMEOUT"
    assert response["interruption_reason"] == "provider_wall_deadline"


def test_gateway_runnable_owner_budget_keeps_model_stop_probe_available(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
    from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations

    parked_entered, backend_release = Event(), Event()
    cancelled, body_a, body_b, same_owner_entered = Event(), Event(), Event(), Event()
    release_a, release_b = Event(), Event()
    ledger = ModelCallLedger()
    _started_call(ledger, "guard-call")
    state = _guard_state(ledger)
    state.liveness.abandon = cancelled.set

    def backend(*_args):
        parked_entered.set()
        assert backend_release.wait(10)
        return "discarded reply"

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    paths = gateway_paths_from_root(tmp_path)
    paths.processing.mkdir(parents=True)

    def claim(name):
        path = paths.processing / f"{name}.json"
        path.write_text(json.dumps({
            "id": name, "status": "processing", "execution_attempt_id": "attempt",
            "lease_epoch": 1, "lease_owner": "worker",
        }))
        with gateway_turn_transition(paths, name):
            pass
        return GatewayClaim(path, name, "attempt", 1, "worker")

    def blocking_body(entered, release):
        entered.set()
        assert release.wait(10)
        yield from ()

    def model_body():
        with register_interruptible("held-model-stop"):
            yield from generation._generate_through_wall_guard_steps(_guard_request(), state, force_park=True)

    with ThreadPoolExecutor(max_workers=2) as executor, ThreadPoolExecutor(max_workers=1) as ready:
        scheduler = GatewayRequestContinuations(executor, max_running=2, max_owner_running=1, ready_executor=ready)
        try:
            first = scheduler.submit(claim("a1"), lambda: blocking_body(body_a, release_a), owner_key="a")
            assert body_a.wait(5)
            same = scheduler.submit(claim("a2"), lambda: blocking_body(same_owner_entered, release_a), owner_key="a")
            parked_claim = claim("b1")
            parked = scheduler.submit(parked_claim, model_body, owner_key="b")
            assert parked_entered.wait(5) and not same_owner_entered.is_set()
            second = scheduler.submit(claim("b2"), lambda: blocking_body(body_b, release_b), owner_key="b")
            assert body_b.wait(5) and not same_owner_entered.is_set()
            assert interrupt_by_name("held-model-stop")
            assert cancelled.wait(5)
            end = time.monotonic() + 5
            while json.loads(parked_claim.path.read_text())["model_wait_closeout"]["phase"] != "stop":
                assert time.monotonic() < end
                time.sleep(.001)
            assert not parked.done() and not first.done() and not second.done()
            assert _retentions(ledger, "guard-call")
        finally:
            backend_release.set()
            release_a.set()
            release_b.set()
        with pytest.raises(InterruptedError):
            parked.result(5)
        assert first.result(5) is same.result(5) is second.result(5) is None
        assert scheduler.drain().result(5) is None
