"""B13 的真实执行片、物理结清和共享续租交错。"""

import json
from contextvars import ContextVar, copy_context
from pathlib import Path
from threading import Event, current_thread
from types import SimpleNamespace

from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible
from agent_py_agent.agent.concurrency.work_item_pool import WorkItemPool
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim
from agent_py_agent.agent.gateway_parts.request_continuation import (
    GatewayRequestContinuations,
    read_model_wait_closeout,
)
from agent_py_agent.agent.tooling import tool_operation_coordinator as operations

_WAIT = 15
_owner = ContextVar("test_b13_owner")


def _claim(root: Path, name: str) -> GatewayClaim:
    path = root / "gateway" / "requests" / "processing" / (name + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(id=name, request_id=name, execution_attempt_id="attempt",
                                    lease_epoch=7, lease_owner="worker", status="processing")))
    return GatewayClaim(path, name, "attempt", 7, "worker")


def _request(token=None):
    return SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(tool_wait_input_reply_enabled=False)),
        params=SimpleNamespace(cancellation_token=token),
    )


def test_full_parent_executor_can_advance_child_and_grandchild_without_replay(tmp_path):
    calls = []
    value = object()
    parent, child, grandchild = [_claim(tmp_path, name) for name in ("parent", "child", "grandchild")]
    same_thread = []

    def steps(claim, child_claim=None, grandchild_claim=None):
        calls.append(("start", claim.request_id, _owner.get()))
        same_thread.append(current_thread())
        if child_claim is None:
            return value
        child_future = continuations.submit(
            child_claim, lambda: steps(child_claim, grandchild_claim), owner_key="same-owner",
        )
        [result] = yield from tool_wait_input.await_tool_futures_steps(_request(), [child_future])
        calls.append(("resume", claim.request_id, _owner.get()))
        same_thread.append(current_thread())
        return result

    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        continuations = GatewayRequestContinuations(executor, max_running=1, max_owner_running=1)
        token = _owner.set("frozen-owner")
        try:
            result = continuations.submit(
                parent, lambda: steps(parent, child, grandchild), owner_key="same-owner",
            )
        finally:
            _owner.reset(token)
        assert result.result(_WAIT) is value
        assert continuations.drain().result(_WAIT) is None
    assert calls == [
        ("start", "parent", "frozen-owner"), ("start", "child", "frozen-owner"),
        ("start", "grandchild", "frozen-owner"), ("resume", "child", "frozen-owner"),
        ("resume", "parent", "frozen-owner"),
    ]
    assert len(set(same_thread)) == 1
    assert all(read_model_wait_closeout(json.loads(claim.path.read_text())) is None
               for claim in (parent, child, grandchild))


def test_parent_stop_leaves_actual_worker_cleanup_with_original_error(tmp_path, monkeypatch):
    from agent_py_agent.agent.concurrency import work_item_pool

    pool = WorkItemPool("b13-tool-stop", max_threads=1)
    monkeypatch.setattr(tool_wait_input, "TOOL_WAIT_POOL", pool)
    claim = _claim(tmp_path, "tool")
    body_entered, allow_result = Event(), Event()
    cleanup_entered, allow_cleanup = Event(), Event()
    original = RuntimeError("original durable handler outcome")
    original_reset = work_item_pool._run_item_local_resets
    token = CancellationToken()
    called = []

    def reset():
        original_reset()
        if current_thread().name.startswith(pool.name) and body_entered.is_set():
            cleanup_entered.set()
            assert allow_cleanup.wait(_WAIT)

    monkeypatch.setattr(work_item_pool, "_run_item_local_resets", reset)

    def tool():
        called.append(1)
        body_entered.set()
        assert allow_result.wait(_WAIT)
        raise original

    def steps():
        from agent_py_agent.agent.concurrency.interrupt import register_interrupt_callback

        with register_interruptible("b13-original-tool"):
            with register_interrupt_callback(lambda: token.cancel("interrupted")):
                future = tool_wait_input.submit_wait_item(SimpleNamespace(run=tool, captured_context=copy_context()))
                return (yield from tool_wait_input.await_tool_futures_steps(_request(token), [future]))

    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        continuations = GatewayRequestContinuations(executor, max_running=1)
        result = continuations.submit(claim, steps)
        try:
            assert body_entered.wait(_WAIT)
            assert executor.submit(lambda: 12).result(_WAIT) == 12
            assert interrupt_by_name("b13-original-tool")
            assert token.wait(_WAIT)
            assert not result.done()
            allow_result.set()
            assert cleanup_entered.wait(_WAIT)
            assert executor.submit(lambda: 42).result(_WAIT) == 42
            assert not result.done()
            assert read_model_wait_closeout(json.loads(claim.path.read_text())) is None
        finally:
            allow_result.set()
            allow_cleanup.set()
        assert result.exception(_WAIT) is original
        assert continuations.drain().result(_WAIT) is None
    assert token.cancelled
    assert called == [1]
    assert pool.capacity_snapshot()["overflow_started"] == 0


def test_renewal_shared_tick_preserves_owner_context_and_cancels_scheduled_tick(monkeypatch):
    from threading import Thread

    started, allow_handler_exit = Event(), Event()
    entered_renew, allow_renew_exit, stop_waiting = Event(), Event(), Event()
    renewals = []
    submitted_owners = []
    outcomes = []
    now = operations.time.time()
    record = SimpleNamespace(lease_expires_at=now + 0.2, operation_id="operation", holder_id="holder",
                             owner_id="owner-fair", run_id="run-original")
    submit_real = operations.try_submit_renewal

    def submit(owner, fn, *args):
        submitted_owners.append(owner)
        future = submit_real(owner, fn, *args)
        original_cancel = future.cancel

        def cancel():
            stop_waiting.set()
            return original_cancel()

        future.cancel = cancel
        return future

    def renew(**fields):
        renewals.append((current_thread().name, _owner.get(), fields))
        entered_renew.set()
        assert allow_renew_exit.wait(_WAIT)

    def handler():
        started.set()
        assert allow_handler_exit.wait(_WAIT)
        return "handler-done"

    def execution():
        reset = _owner.set("frozen-renewal")
        try:
            request = SimpleNamespace(
                store=SimpleNamespace(renew_tool_operation_lease=renew), invoke=handler, renewal_owner_root=None,
            )
            outcomes.append(operations._invoke_with_lease_renewal(request, SimpleNamespace(record=record)))
        finally:
            _owner.reset(reset)

    monkeypatch.setattr(operations, "try_submit_renewal", submit)
    parent = Thread(target=execution)
    parent.start()
    try:
        assert started.wait(_WAIT)
        assert entered_renew.wait(_WAIT)
        allow_handler_exit.set()
        assert stop_waiting.wait(_WAIT)
        assert not outcomes
    finally:
        allow_handler_exit.set()
        allow_renew_exit.set()
        parent.join(_WAIT)
    assert not parent.is_alive()
    assert submitted_owners == ["owner-fair"]
    assert outcomes == ["handler-done"]
    [(worker, owner, fields)] = renewals
    assert worker.startswith("lease-renew")
    assert owner == "frozen-renewal"
    assert {key: fields[key] for key in ("operation_id", "holder_id", "owner_id", "run_id")} == {
        "operation_id": "operation", "holder_id": "holder", "owner_id": "owner-fair", "run_id": "run-original",
    }
    assert fields["lease_expires_at"] > now


def test_parked_round_input_and_tool_result_advance_in_original_context(tmp_path, monkeypatch):
    from agent_py_agent.agent.agent_core.tool_loop import round_execution

    pool = WorkItemPool("b13-tool-input", max_threads=1)
    monkeypatch.setattr(tool_wait_input, "TOOL_WAIT_POOL", pool)
    monkeypatch.setattr(round_execution, "scheduler_for_agent", lambda agent: None)
    monkeypatch.setattr(round_execution, "_capture_parallel_thread_context", lambda agent: None)
    req = _request(CancellationToken())
    req.agent.config.tool_wait_input_reply_enabled = True
    req.agent.tools = None
    req.params.tool_runtime_snapshot = None
    req.params.tool_protocol_snapshot = None
    entered, release = Event(), Event()
    events = []
    result = object()
    claim = _claim(tmp_path, "input")

    def tool(*_args):
        events.append(("tool", _owner.get()))
        entered.set()
        assert release.wait(_WAIT)
        return result

    def input_reply(_request):
        # The one gateway caller is free while the physical tool waits.
        assert entered.wait(_WAIT)
        events.append(("reply", _owner.get()))
        release.set()

    monkeypatch.setattr(round_execution, "_owned_serial_call", tool)
    monkeypatch.setattr(tool_wait_input, "reply_to_pending_input", input_reply)
    work = SimpleNamespace(call=SimpleNamespace(call_id="tool-input-id", tool_name="tool"))

    with DurableDaemonThreadPoolExecutor(max_workers=1) as executor:
        continuations = GatewayRequestContinuations(executor, max_running=1)
        token = _owner.set("original-context")
        try:
            outcome = continuations.submit(claim, lambda: round_execution._execute_owned_serial_steps(req, work, park=True))
        finally:
            _owner.reset(token)
        try:
            assert outcome.result(_WAIT) is result
            assert continuations.drain().result(_WAIT) is None
        finally:
            release.set()
    assert events == [("tool", "original-context"), ("reply", "original-context")]


def test_opaque_synchronous_wait_keeps_measurable_overflow():
    pool = WorkItemPool("b13-opaque", max_threads=1)
    blocked, overflowed, release = Event(), Event(), Event()

    def work(entered):
        entered.set()
        assert release.wait(_WAIT)

    first = pool.submit(lambda: work(blocked), context=copy_context())
    try:
        assert blocked.wait(_WAIT)
        second = pool.submit(lambda: work(overflowed), context=copy_context())
        assert overflowed.wait(_WAIT)
        assert pool.capacity_snapshot() == {
            "max_threads": 1, "overflow_active": 1, "overflow_started": 1, "overflow_high_water": 1,
        }
    finally:
        release.set()
    assert first.join(_WAIT) and second.join(_WAIT)
    assert pool.capacity_snapshot()["overflow_high_water"] == 1


def test_tool_ninth_renewal_cannot_consume_gateway_reserve_of_another_provider(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import lease_service
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    owners = [resolve_owner_home(tmp_path, OwnerIdentity.provider_user(provider, "same-user"))
              for provider in ("provider-a", "provider-b", "provider-c")]
    blockers = {f"a{index}": Event() for index in range(8)}
    peer_pulses = {f"peer{index}": Event() for index in (1, 2)}
    release = Event()
    tool_dispatched = Event()
    tool_called = Event()
    handles = []

    def refresh(_path, request_id, *_args):
        if request_id in blockers:
            blockers[request_id].set()
            assert release.wait(_WAIT)
        else:
            peer_pulses[request_id].set()
        return lease_service.LeaseRefreshOutcome.RENEWED, 0

    def heartbeat(owner, name):
        agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=owner.home_dir))
        claim = _claim(tmp_path, name)
        handles.append(lease_service.start_lease_heartbeat(
            agent, claim.path, request_id=name, worker_id="worker", execution_attempt_id="attempt", lease_epoch=7,
        ))

    submit_real = operations.try_submit_renewal

    def submit(owner_key, fn, *args):
        assert owner_key == owners[0].home_dir.resolve()
        future = submit_real(owner_key, fn, *args)
        assert future is not None
        tool_dispatched.set()
        return future

    monkeypatch.setattr(lease_service, "_lease_interval", lambda _: 0.05)
    monkeypatch.setattr(lease_service, "_refresh_outcome", refresh)
    monkeypatch.setattr(operations, "try_submit_renewal", submit)
    record = SimpleNamespace(lease_expires_at=operations.time.time() + 0.2, operation_id="op", holder_id="holder",
                             owner_id=owners[0].owner_id, run_id="run")
    renewal = operations._ToolLeaseRenewal(lambda **_: tool_called.set(), record, owners[0].home_dir.resolve())

    try:
        for name in blockers:
            heartbeat(owners[0], name)
        assert all(event.wait(_WAIT) for event in blockers.values())
        renewal.start()
        assert tool_dispatched.wait(_WAIT) and not tool_called.is_set()
        heartbeat(owners[1], "peer1")
        heartbeat(owners[2], "peer2")
        assert all(event.wait(_WAIT) for event in peer_pulses.values())
        assert not tool_called.is_set()
        assert renewal.stop() is None
    finally:
        for stopped, _ in handles:
            stopped.set()
        release.set()
        renewal.stop()
        for _, handle in handles:
            handle.join(_WAIT)
    assert not tool_called.is_set()
    assert all(not handle.is_alive() for _, handle in handles)


def test_count0_dispatch_defers_only_new_top_level_work_under_real_overflow(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    pool = WorkItemPool("b13-admission-overflow", max_threads=1)
    monkeypatch.setattr(request_worker, "TOOL_WAIT_POOL", pool)
    monkeypatch.setattr(request_worker, "MODEL_CALL_POOL", WorkItemPool("b13-model", max_threads=1))
    admission = request_worker.GatewayAdmission()
    monkeypatch.setattr(request_worker, "admission", admission)
    paths = gateway_paths_from_root(tmp_path)
    paths.inbox.mkdir(parents=True)
    new = paths.inbox / "new.json"
    old = paths.inbox / "old.json"
    epoch_only = paths.inbox / "epoch-only.json"
    new.write_text(json.dumps(dict(id="new", kind="ask", goal="new", user_id="new-user", status="queued")))
    old.write_text(json.dumps(dict(id="old", kind="ask", goal="recover", user_id="old-user",
                                  status="queued", requeued_at=1)))
    epoch_only.write_text(json.dumps(dict(id="epoch-only", kind="ask", goal="readmit", user_id="epoch-user",
                                         status="pending", lease_epoch=7)))
    limits = request_worker.AdmissionLimits(user_inflight=2, global_inflight=2)
    scan_gate = request_worker.GatewayInboxScanGate()
    assert admission.try_acquire("existing-owner", 2, 2)
    submitted = []
    regular, overflow, release = Event(), Event(), Event()
    threads = []

    def work(entered):
        threads.append(current_thread())
        entered.set()
        release.wait()  # 主测试的 finally 负责唯一释放；避免宿主调度延迟自行归还工位。

    def submit(claim, user, conversation):
        submitted.append(claim.request_id)
        admission.release(user, conversation_key=conversation)

    first = pool.submit(lambda: work(regular), context=copy_context())
    try:
        assert regular.wait(_WAIT)
        second = pool.submit(lambda: work(overflow), context=copy_context())
        assert overflow.wait(_WAIT)
        assert pool.overflow_active() == 1
        assert request_worker.dispatch_pending_requests(paths, limits, submit, scan_gate=scan_gate) == 2
        assert set(submitted) == {"old", "epoch-only"}
        pending = json.loads(new.read_text())
        assert pending["admission_wait_reason"] == "executor_overflow"
        assert pending["status"] == "queued" and not pending.get("execution_attempt_id")
        assert request_worker.dispatch_pending_requests(paths, limits, submit, scan_gate=scan_gate) == 0
        assert scan_gate._scan_required
    finally:
        release.set()
    assert first.join(_WAIT) and second.join(_WAIT)
    threads[-1].join(_WAIT)
    assert pool.overflow_active() == 0
    assert request_worker.dispatch_pending_requests(paths, limits, submit, scan_gate=scan_gate) == 1
    assert len(submitted) == 3 and submitted[-1] == "new"
    assert admission.snapshot()["total"] == 1
