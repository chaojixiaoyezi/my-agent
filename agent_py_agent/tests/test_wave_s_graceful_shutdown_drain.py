"""普通宿主停机的自然排空、升级取消和外部等待合同。"""

from __future__ import annotations

import time
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.concurrency import restart_gate
from agent_py_agent.agent.conversation import (
    background_shutdown,
    decision_observe_nonblocking,
    decision_policy,
)
from agent_py_agent.agent.gateway_parts import request_worker, supervisor
from agent_py_agent.agent.gateway_parts.io import read_json_snapshot, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_continuation import (
    GatewayRequestContinuations,
    read_model_wait_closeout,
)
from agent_py_agent.cli import gateway_process as process
from agent_py_agent.cli.gateway_loops import _RequestDispatcher
from agent_py_agent.cli.models import GatewayRunCleanupRequest
from agent_py_agent.tests.test_r4_dispatch_prepared_publish import _model_steps, _original_claim

_OWNER_KEYS = ("local/main", "providers/feishu/users/wave-s")


class _Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class _Thread:
    ident = 1

    def __init__(self, clock, *, on_join=None):
        self.alive = on_join is not None
        self.clock = clock
        self.on_join = on_join

    def join(self, timeout):
        if self.alive:
            self.clock.now += timeout
            self.on_join(self)

    def is_alive(self):
        return self.alive


@pytest.mark.parametrize("owner", _OWNER_KEYS)
@pytest.mark.parametrize("scenario", ("natural", "escalated", "late_admission", "still_live", "observe_flush"))
def test_shutdown_waits_then_escalates_and_settles_only_after_join(tmp_path, monkeypatch, owner, scenario):
    clock = _Clock()
    monkeypatch.setattr(process, "time", clock)
    admission = request_worker.GatewayAdmission()
    monkeypatch.setattr(request_worker, "admission", admission)
    if scenario != "late_admission":
        assert admission.try_acquire(owner, 1, 1)
    stop = process._GatewayHostStop()
    events = []

    def cancel(*, cancel_active):
        assert cancel_active and admission.snapshot()["per_user"] == {owner: 1}
        if scenario == "observe_flush":
            assert clock.now == pytest.approx(stop.natural_drain_deadline)
        events.append("cancel")

    dispatcher = SimpleNamespace(_continuations=SimpleNamespace(drain=cancel))
    stop.bind_drain_escalation(lambda: _RequestDispatcher.escalate_drain(dispatcher))

    def on_join(thread):
        assert stop.is_set()
        if scenario == "late_admission" and not admission.snapshot()["total"]:
            assert admission.try_acquire(owner, 1, 1)
        if (scenario == "natural" and clock.now >= 3) or (events and scenario != "still_live"):
            admission.release(owner)
            thread.alive = False
            events.append("joined")

    config = SimpleNamespace(gateway_stop_timeout=1 if scenario == "observe_flush" else 9)
    context = SimpleNamespace(
        agent=SimpleNamespace(config=config), paths=gateway_paths_from_root(tmp_path),
        process_started_at=0, process_identity={},
    )
    request = GatewayRunCleanupRequest(
        context, 123, stop, _Thread(clock), _Thread(clock, on_join=on_join), _Thread(clock), None,
    )
    if scenario == "observe_flush":
        monkeypatch.setattr(decision_policy, "cancel_active_decisions_for_shutdown", lambda: 0)
        monkeypatch.setattr(decision_observe_nonblocking, "wait_nonblocking_idle", clock.sleep)
    else:
        monkeypatch.setattr(process, "_cancel_active_decisions", Mock())
    monkeypatch.setattr(process, "_mark_host_shutdown_executors", lambda: 0)
    monkeypatch.setattr(process, "_record_surviving_background_sessions", lambda _request: 0)
    monkeypatch.setattr(process, "_flush_decision_reach_counts", lambda: None)
    monkeypatch.setattr(process, "_write_gateway_heartbeat", Mock())
    monkeypatch.setattr(restart_gate, "executing_tool_snapshot", lambda **_kwargs: [])
    monkeypatch.setattr(background_shutdown, "model_shutdown_blockers", lambda: [])

    def settle():
        assert not request.request_thread.is_alive()
        assert admission.snapshot()["total"] == 0
        events.append("settled")
        return 0

    monkeypatch.setattr(process, "_settle_interrupted_model_calls", settle)
    report = process._cmd_gateway_run_cleanup(request)
    assert report["drain_complete"] is (scenario != "still_live")
    assert report["alive_threads"] == (["request"] if scenario == "still_live" else [])
    assert clock.now < config.gateway_stop_timeout
    if scenario == "natural":
        assert events == ["joined", "settled"] and clock.now >= 3
    elif scenario == "still_live":
        assert events == ["cancel"]
        assert report["unresolved_operation_refs"][0]["reason"] == "foreground_turn_unsettled"
    else:
        assert events == ["cancel", "joined", "settled"]


@pytest.mark.parametrize("owner", _OWNER_KEYS)
def test_dispatch_escalation_writes_original_gateway_shutdown_marker(tmp_path, monkeypatch, owner):
    claim = _original_claim(tmp_path, "held")
    entered, release = Event(), Event()

    def backend(*_args):
        entered.set()
        assert release.wait(10)
        return "迟到的输出"

    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    with ThreadPoolExecutor(max_workers=1) as body:
        continuations = GatewayRequestContinuations(body)
        dispatcher = SimpleNamespace(_continuations=continuations)
        stop = process._GatewayHostStop()
        stop.bind_drain_escalation(lambda: _RequestDispatcher.escalate_drain(dispatcher))
        result = continuations.submit(claim, lambda: _model_steps(claim), owner_key=owner)
        try:
            assert entered.wait(5)
            stop.begin(cancel_active=False)
            drained = continuations.drain(cancel_active=False)
            assert not drained.done()
            stop.escalate_drain()
            deadline = time.monotonic() + 5
            while True:
                row = read_model_wait_closeout(read_json_snapshot(claim.path).payload)
                if row is not None and row.get("phase") == "stop":
                    break
                assert time.monotonic() < deadline
                release.wait(.01)
            assert row["reason"] == "gateway_shutdown"
            assert not drained.done()
        finally:
            release.set()
            continuations.drain().result(timeout=10)
        with pytest.raises(InterruptedError):
            result.result(timeout=5)


def test_supervisor_preserves_configured_wait_but_ordinary_cli_has_a_total_cap(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    config = SimpleNamespace(gateway_stop_timeout=37, config_path=str(tmp_path / "agent_config.yaml"))
    agent = SimpleNamespace(config=config)
    monitor = supervisor.GatewaySupervisor(config.config_path, agent=agent)
    monitor._paths = paths
    requested = []
    pid = 123
    identity = {"pid": pid, "host_id": "host", "start_time": "first"}
    monkeypatch.setattr(supervisor, "get_running_pid_report", lambda *_args, **_kwargs: SimpleNamespace(
        pid=pid, load_error=None,
    ))
    monkeypatch.setattr(supervisor, "read_pid_record_report", lambda *_args: SimpleNamespace(
        payload={**identity, "kind": "my-agent-gateway"}, load_error=None,
    ))
    monkeypatch.setattr(supervisor, "process_identity_is_live", lambda actual: actual == identity)
    monkeypatch.setattr(supervisor, "_write_supervisor_stop_request", lambda *_args: identity)
    monkeypatch.setattr(supervisor, "_wait_gateway_exit",
                        lambda _monitor, _pid, _identity, timeout: requested.append(timeout) or True)
    assert monitor._stop_gateway()
    write_json_file_atomic(paths.pid, {**identity, "kind": "my-agent-gateway"})
    monkeypatch.setattr(process, "make_lightweight_cli_agent_context", lambda *_args, **_kwargs: agent)
    monkeypatch.setattr(process, "gateway_paths", lambda _agent: paths)
    monkeypatch.setattr(process, "_background_processes_for_stop", lambda _agent: ([], []))
    monkeypatch.setattr(process, "get_running_pid", lambda _path, **kw: pid)
    monkeypatch.setattr(process, "refuse_stopping_hosting_gateway", lambda _pid: False)
    monkeypatch.setattr(process, "write_targeted_gateway_stop_request", lambda *_args, **_kwargs: identity)
    monkeypatch.setattr(process, "wait_for_pid_exit", lambda _pid, timeout: requested.append(timeout) or True)
    assert process.cmd_gateway_stop(SimpleNamespace(reason="", timeout=None)) == 0
    assert process.cmd_gateway_stop(SimpleNamespace(reason="", timeout=3)) == 0
    assert requested[0] == 37 and 0 < requested[1] <= 15 and requested[2] == 3


def test_live_background_future_respects_small_configured_shutdown_budget(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(process, "time", clock)
    monkeypatch.setattr(background_shutdown, "time", clock)
    background = background_shutdown.BackgroundShutdown()
    future = Future()
    background.bind(SimpleNamespace(_inflight={("local/main", "busy"): future}))
    stop = process._GatewayHostStop()
    config = SimpleNamespace(gateway_stop_timeout=1)
    context = SimpleNamespace(
        agent=SimpleNamespace(config=config),
        paths=gateway_paths_from_root(tmp_path),
        process_started_at=0,
        process_identity={},
        background_shutdown=background,
    )
    request = GatewayRunCleanupRequest(context, 123, stop, _Thread(clock), _Thread(clock), _Thread(clock), None)
    monkeypatch.setattr(process, "_cancel_active_decisions", Mock())
    monkeypatch.setattr(process, "_mark_host_shutdown_executors", lambda: 0)
    monkeypatch.setattr(process, "_record_surviving_background_sessions", lambda _request: 0)
    monkeypatch.setattr(process, "_flush_decision_reach_counts", lambda: None)
    monkeypatch.setattr(process, "_write_gateway_heartbeat", Mock())
    settle = Mock()
    monkeypatch.setattr(process, "_settle_interrupted_model_calls", settle)

    report = process._cmd_gateway_run_cleanup(request)

    assert clock.now == stop.cleanup_deadline < config.gateway_stop_timeout < background.deadline
    assert not future.done()
    assert report["drain_complete"] is False
    assert report["background_blockers"] == [{
        "reason": "background_future_unsettled", "ref": '["local/main","busy"]',
    }]
    settle.assert_not_called()


@pytest.mark.parametrize("hanging", ["_mark_host_shutdown_executors", "_record_surviving_background_sessions",
                                     "_flush_decision_reach_counts"])
def test_a_user_folder_that_does_not_answer_does_not_hold_the_stop(tmp_path, monkeypatch, caplog, hanging):
    stop, answers = process._GatewayHostStop(), Event()
    context = SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(gateway_stop_timeout=1)),
        paths=gateway_paths_from_root(tmp_path), process_started_at=0, process_identity={},
        background_shutdown=background_shutdown.BackgroundShutdown(),
    )
    thread = _Thread(_Clock())
    request = GatewayRunCleanupRequest(context, 123, stop, thread, thread, thread, None)
    for name in ("_cancel_active_decisions", "_write_gateway_heartbeat", "_settle_interrupted_model_calls"):
        monkeypatch.setattr(process, name, Mock(return_value=0))
    done, ends = [], []
    monkeypatch.setattr(process, "end_process_by", lambda deadline, code: ends.append((deadline - stop.cleanup_deadline, code)))
    for name in ("_mark_host_shutdown_executors", "_record_surviving_background_sessions", "_flush_decision_reach_counts"):
        def step(*_request, name=name):
            if name == hanging:
                answers.wait(60)
            done.append(name)
            return 3
        monkeypatch.setattr(process, name, step)
    began = time.monotonic()
    try:
        report = process._cmd_gateway_run_cleanup(request)
        took = time.monotonic() - began
    finally:
        answers.set()
    assert took < 1 and report["drain_complete"] is True, report
    assert [(round(left, 3), code) for left, code in ends] == [(10, 2)], "停机一开始就定下进程最晚什么时候结束"
    assert hanging not in done[:2] and len(done) >= 2 and "GATEWAY_CLOSEOUT_LATE steps=1" in caplog.text
    assert report["host_shutdown_executors"] == (None if hanging == "_mark_host_shutdown_executors" else 3)
    assert report["surviving_background_sessions"] == (None if hanging == "_record_surviving_background_sessions" else 3)


@pytest.mark.parametrize("owner", _OWNER_KEYS)
def test_host_drain_allows_curator_slice_to_finish_after_local_wait(tmp_path, monkeypatch, owner):
    clock = _Clock()
    monkeypatch.setattr(process, "time", clock)
    monkeypatch.setattr(background_shutdown, "time", clock)
    control = background_shutdown.BackgroundShutdown()
    stop = process._GatewayHostStop()
    context = SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(gateway_stop_timeout=5)),
        paths=gateway_paths_from_root(tmp_path), process_started_at=0, process_identity={},
        background_shutdown=control,
    )
    request = GatewayRunCleanupRequest(context, 123, stop, _Thread(clock), _Thread(clock), _Thread(clock), None)
    for name in ("_cancel_active_decisions", "_mark_host_shutdown_executors", "_record_surviving_background_sessions",
                 "_flush_decision_reach_counts", "_write_gateway_heartbeat", "_settle_interrupted_model_calls"):
        monkeypatch.setattr(process, name, Mock(return_value=0))

    # 整理线程还在原反馈片内。用同一单调钟驱动退出，不另建等待器。
    from contextlib import ExitStack

    with ExitStack() as stack:
        stack.enter_context(control.observe(None))
        finished = []
        control.bind(SimpleNamespace(_curator_inflight={owner: SimpleNamespace(done=lambda: bool(finished))}))

        def advance(seconds):
            clock.now += seconds
            if not finished and clock.now >= 3:
                stack.close()
                finished.append(clock.now)

        monkeypatch.setattr(clock, "sleep", advance)
        report = process._cmd_gateway_run_cleanup(request)
        assert report["drain_complete"], report["background_blockers"]
        assert finished and finished[0] <= clock.now < stop.cleanup_deadline < 5
        assert not control.blockers()


@pytest.mark.parametrize("release_after", [3.0, None])
def test_ordinary_drain_fences_new_model_turns_and_waits_for_real_holders(tmp_path, monkeypatch, release_after):
    from agent_py_agent.agent.contracts.model_call_ledger import (
        ModelCallAdmissionClosedError,
        ModelCallFinishParams,
        ModelCallLedger,
        ModelCallStartedParams,
    )

    clock = _Clock()
    monkeypatch.setattr(process, "time", clock)
    stop = process._GatewayHostStop()
    context = SimpleNamespace(
        agent=SimpleNamespace(config=SimpleNamespace(gateway_stop_timeout=5)),
        paths=gateway_paths_from_root(tmp_path), process_started_at=0, process_identity={},
        background_shutdown=background_shutdown.BackgroundShutdown(),
    )
    request = GatewayRunCleanupRequest(context, 123, stop, _Thread(clock), _Thread(clock), _Thread(clock), None)
    for name in ("_cancel_active_decisions", "_mark_host_shutdown_executors", "_record_surviving_background_sessions",
                 "_flush_decision_reach_counts", "_write_gateway_heartbeat"):
        monkeypatch.setattr(process, name, Mock(return_value=0))

    def start(ledger, key):
        return ledger.started(ModelCallStartedParams(call_id=key, backend="echo", model="echo", input_tokens=1))

    ledger = ModelCallLedger()
    start(ledger, "in-progress")
    token = ledger.retain_call("in-progress")
    late = ModelCallLedger()
    admitted = []

    def next_round():
        try:
            admitted.append(start(late, "next-round"))
        except ModelCallAdmissionClosedError:
            pass

    stop.subscribe_dispatch_stop(next_round)
    released = []

    def advance(seconds):
        clock.now += seconds
        if not released and release_after is not None and clock.now >= release_after:
            # 宿主先关门，原模型在释放最后一个句柄之前仍可提交真实结果。
            assert ledger.record("in-progress").status == "started"
            ledger.finished(ModelCallFinishParams(call_id="in-progress", output_tokens=12))
            token.release()
            released.append(clock.now)

    monkeypatch.setattr(clock, "sleep", advance)
    try:
        result = process._cmd_gateway_run_cleanup(request)
        assert not admitted and not late.records()
        assert result["interrupted_model_calls"] == 0
        if release_after is not None:
            assert result["drain_complete"] and not result["background_blockers"]
            assert released and release_after <= clock.now < stop.cleanup_deadline
            assert ledger.record("in-progress").status == "finished"
        else:
            assert not result["drain_complete"] and clock.now == stop.cleanup_deadline
            assert result["background_blockers"] == [{"reason": "model_call_retained", "ref": "in-progress"}]
            assert ledger.record("in-progress").status == "started"
    finally:
        token.release()
