"""同一代次先登记后发送，慢盘期间其他请求仍能领取已退出的模型结果。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger
from agent_py_agent.agent.gateway_parts import request_continuation as continuation
from agent_py_agent.agent.gateway_parts.io import (
    gateway_turn_transition,
    read_json_snapshot,
    update_json_file_atomic,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.tests.test_rework_r3_model_worker_cancellation import (
    _guard_request,
    _guard_state,
    _started_call,
)


def _original_claim(root, name):
    from agent_py_agent.tests.test_hc_b13_executor_yield import _claim

    claim = _claim(root, name)
    paths = gateway_paths_from_root(claim.path.parent.parent.parent)
    with gateway_turn_transition(paths, name):
        pass
    return claim


def _model_steps(claim):
    ledger = ModelCallLedger()
    _started_call(ledger, claim.request_id)
    return generation._generate_through_wall_guard_steps(
        _guard_request(), _guard_state(ledger, claim.request_id), force_park=True)


@pytest.mark.parametrize("stop_before_publish", [False, True])
def test_slow_claim_publication_does_not_block_another_settled_model(tmp_path, monkeypatch, stop_before_publish):
    claims = {name: _original_claim(tmp_path, name) for name in ("slow", "peer")}
    peer_entered, finish_peer = Event(), Event()
    preparing, publish = Event(), Event()
    sends = []
    original = continuation._record_model_wait

    def record(claim, call_id, phase, **kwargs):
        if claim is claims["slow"] and phase == "prepared":
            preparing.set()
            assert publish.wait(15)
        return original(claim, call_id, phase, **kwargs)

    def backend(request, state, timeout):
        claim = claims[state.call_id]
        record = continuation.read_model_wait_closeout(read_json_snapshot(claim.path).payload)
        assert record and record["model_call_id"] == state.call_id and record["phase"] == "prepared"
        assert record["lease_epoch"] == claim.lease_epoch
        sends.append(state.call_id)
        if state.call_id == "peer":
            peer_entered.set()
            assert finish_peer.wait(15)
        return state.call_id

    monkeypatch.setattr(continuation, "_record_model_wait", record)
    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    with ThreadPoolExecutor(max_workers=1) as body, ThreadPoolExecutor(max_workers=1) as probe:
        reactor = continuation.GatewayRequestContinuations(body, ready_executor=probe, max_ready_running=1)
        peer = reactor.submit(claims["peer"], lambda: _model_steps(claims["peer"]), owner_key="owner-b")
        try:
            assert peer_entered.wait(10)
            slow = reactor.submit(claims["slow"], lambda: _model_steps(claims["slow"]), owner_key="owner-a")
            assert preparing.wait(10)
            assert continuation.read_model_wait_closeout(read_json_snapshot(claims["slow"].path).payload) is None
            finish_peer.set()
            assert peer.result(timeout=3) == "peer"
            assert sends == ["peer"] and not slow.done()
            if stop_before_publish:
                update_json_file_atomic(claims["slow"].path, lambda row: {**row, "cancel_requested": True})
            publish.set()
            if stop_before_publish:
                with pytest.raises(InterruptedError):
                    slow.result(timeout=10)
                assert sends == ["peer"]
            else:
                assert slow.result(timeout=10) == "slow" and sends == ["peer", "slow"]
        finally:
            publish.set()
            finish_peer.set()
            reactor.drain(cancel_active=False).result(timeout=10)


@pytest.mark.parametrize("fence", ["cancel", "file_stop", "timeout"])
def test_existing_prepared_cannot_authorize_after_durable_stop_or_timeout(tmp_path, fence):
    claim = _original_claim(tmp_path, "terminal")
    assert continuation._record_model_wait(claim, "same-call", "prepared") == "recorded"
    if fence == "timeout":
        assert continuation._record_model_wait(claim, "same-call", "timeout") == "recorded"
    else:
        update = {"cancel_requested": True} if fence == "cancel" else {"tool_stop_fence": "stop-original"}
        update_json_file_atomic(claim.path, lambda row: {**row, **update})
    # 被拒的旧工项也不能借此次检查把外部保留的旧序列化/换行重新落盘。
    claim.path.write_text(json.dumps(read_json_snapshot(claim.path).payload) + "\n", encoding="utf-8")
    before = claim.path.read_bytes()
    assert continuation._record_model_wait(claim, "same-call", "prepared") == "stale"
    assert claim.path.read_bytes() == before


def test_new_model_dispatch_progresses_while_another_settlement_read_is_blocked(tmp_path, monkeypatch):
    peer, fresh = [_original_claim(tmp_path, name) for name in ("reading", "dispatching")]
    peer_entered, finish_peer, reading, release_reader, sent = (Event() for _ in range(5))
    read = continuation.read_json_snapshot

    def slow_read(path, *, context):
        if path == peer.path and context == "gateway.model_continuation" and finish_peer.is_set():
            reading.set()
            assert release_reader.wait(15)
        return read(path, context=context)

    def backend(request, state, timeout):
        if state.call_id == peer.request_id:
            peer_entered.set()
            assert finish_peer.wait(15)
        else:
            record = continuation.read_model_wait_closeout(read(fresh.path).payload)
            assert record and record["model_call_id"] == state.call_id and record["phase"] == "prepared"
            sent.set()
        return state.call_id

    monkeypatch.setattr(continuation, "read_json_snapshot", slow_read)
    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    with ThreadPoolExecutor(max_workers=2) as body, ThreadPoolExecutor(max_workers=1) as probe:
        reactor = continuation.GatewayRequestContinuations(body, ready_executor=probe, max_ready_running=1)
        first = reactor.submit(peer, lambda: _model_steps(peer), owner_key="owner-a")
        try:
            assert peer_entered.wait(10)
            finish_peer.set()
            assert reading.wait(10)
            second = reactor.submit(fresh, lambda: _model_steps(fresh), owner_key="owner-b")
            assert sent.wait(3)
            assert not first.done()
            release_reader.set()
            assert first.result(timeout=10) == peer.request_id
            assert second.result(timeout=10) == fresh.request_id
        finally:
            finish_peer.set()
            release_reader.set()
            reactor.drain(cancel_active=False).result(timeout=10)


@pytest.mark.parametrize("interruption", ["stop", "timeout", "successor_lease", "successor_physical_call"])
def test_interruption_after_model_marker_before_ready_handoff_prevents_physical_send(tmp_path, monkeypatch, interruption):
    claim = _original_claim(tmp_path, "pending-release")
    gate_entered, release, prepared = Event(), Event(), Event()
    sends = []
    original = continuation._record_model_wait

    def record(*args, **kwargs):
        result = original(*args, **kwargs)
        if result == "recorded" and args[2] == "prepared":
            prepared.set()
        return result

    def hold_ready():
        gate_entered.set()
        assert release.wait(15)

    monkeypatch.setattr(continuation, "_record_model_wait", record)
    monkeypatch.setattr(generation, "_generate_backend_response", lambda *args: sends.append(True))
    with ThreadPoolExecutor(max_workers=1) as body, ThreadPoolExecutor(max_workers=1) as ready:
        ready.submit(hold_ready)
        assert gate_entered.wait(10)
        reactor = continuation.GatewayRequestContinuations(body, ready_executor=ready, max_ready_running=1)
        active = reactor.submit(claim, lambda: _model_steps(claim), owner_key="principal")
        try:
            assert prepared.wait(3)
            marker = continuation.read_model_wait_closeout(read_json_snapshot(claim.path).payload)
            assert marker and marker["phase"] == "prepared" and marker["model_call_id"] == claim.request_id
            if interruption == "stop":
                update_json_file_atomic(claim.path, lambda row: {**row, "tool_stop_fence": "original-stop"})
            elif interruption == "timeout":
                assert original(claim, claim.request_id, "timeout") == "recorded"
            elif interruption == "successor_lease":
                update_json_file_atomic(claim.path, lambda row: {**row, "lease_epoch": claim.lease_epoch + 1})
            else:
                assert original(claim, "different-physical-call", "prepared") == "recorded"
            before = claim.path.read_bytes()
            release.set()
            with pytest.raises(InterruptedError):
                active.result(timeout=10)
            assert sends == []
            if interruption != "stop":
                assert claim.path.read_bytes() == before
        finally:
            release.set()
            reactor.drain().result(timeout=10)


def _exit_at_publication(root, request_id, window, ready):
    import os

    from agent_py_agent.agent.gateway_parts.queue_service import claim_request

    paths = gateway_paths_from_root(root / "gateway")
    claim = claim_request(paths, paths.inbox / f"{request_id}.json")
    assert claim is not None
    record = continuation._record_model_wait

    def crash(*args, **kwargs):
        if window == "after":
            assert record(*args, **kwargs) == "recorded"
        os._exit(53)

    def observe_unexpected_send(*args):
        (root / "physical-send").touch()

    continuation._record_model_wait = crash
    generation._generate_backend_response = observe_unexpected_send
    with ThreadPoolExecutor(max_workers=1) as body:
        scheduler = continuation.GatewayRequestContinuations(body)
        ready.send(claim.request_id)
        ready.close()
        scheduler.submit(claim, lambda: _model_steps(claim)).result(timeout=15)


@pytest.mark.parametrize("window", ["before", "after"])
def test_gateway_crash_requeues_only_before_original_publication(tmp_path, window):
    from multiprocessing import get_context

    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.recovery import recover_gateway_processing_requests
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )

    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    request_id, inbox, _ = submit_gateway_ask(paths, params=GatewayAskParams(prompt="离线测试请求"))
    spawn = get_context("spawn")
    # 冷启动导入与原领取后的崩溃证明分开计时；回执必须来自已领取该请求的子进程。
    receiver, sender = spawn.Pipe(duplex=False)
    with receiver, sender:
        child = spawn.Process(target=_exit_at_publication, args=(tmp_path, request_id, window, sender))
        child.start()
        sender.close()
        try:
            assert receiver.poll(60) and receiver.recv() == request_id
            child.join(20)
            assert child.exitcode == 53
        finally:
            if child.is_alive():
                child.kill()
                child.join()
            child.close()
    record = read_json_snapshot(paths.processing / inbox.name).payload
    marker = continuation.read_model_wait_closeout(record)
    if window == "after":
        assert marker and marker["model_call_id"] == request_id
    else:
        assert marker is None
    report = recover_gateway_processing_requests(paths, startup=True)
    if window == "before":
        assert report["requeued"] == 1 and inbox.is_file()
        assert not (paths.terminal / inbox.name).exists()
    else:
        assert report["failed"] == 1 and report["requeued"] == 0 and not inbox.exists()
        terminal = read_json_snapshot(paths.terminal / inbox.name).payload["terminal_response"]
        assert (terminal["error_code"], terminal["side_effect_state"]) == ("ACTIVE_TURN_OUTCOME_UNCERTAIN", "unknown")
    assert not (tmp_path / "physical-send").exists()


def test_only_one_durable_intent_precedes_unavailable_single_ready_slot(tmp_path, monkeypatch):
    claims = [_original_claim(tmp_path, f"capped-{i}") for i in range(4)]
    entered, release = Event(), Event()
    issued = []
    parked = []
    original = continuation._record_model_wait

    def record(claim, call_id, phase, **kwargs):
        result = original(claim, call_id, phase, **kwargs)
        if phase == "prepared" and result == "recorded":
            issued.append(call_id)
        return result

    def on_park(claim, _physical, _wake):
        parked.append(claim.request_id)
        if len(parked) == len(claims):
            entered.set()

    started = Event()

    def backend(_req, state, _timeout):
        started.set()
        return state.call_id

    monkeypatch.setattr(continuation, "_record_model_wait", record)
    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    with ThreadPoolExecutor(max_workers=2) as body, ThreadPoolExecutor(max_workers=1) as ready:
        holding_ready = ready.submit(release.wait, 20)
        reactor = continuation.GatewayRequestContinuations(body, ready_executor=ready, max_ready_running=1,
                                                         subscribe_parked=on_park)
        queued = Event()
        enqueue = reactor._enqueue

        def observe_queues(*args, **kwargs):
            enqueue(*args, **kwargs)
            if (reactor._publication.running == 1 and issued
                    and len(reactor._publication.waiting) == len(claims) - 1):
                queued.set()

        monkeypatch.setattr(reactor, "_enqueue", observe_queues)
        try:
            futures = [reactor.submit(claim, lambda claim=claim: _model_steps(claim), owner_key=claim.request_id)
                       for claim in claims]
            assert entered.wait(10)
            assert queued.wait(10)
            assert len(issued) == 1 and not started.is_set()
            assert sum(continuation.read_model_wait_closeout(read_json_snapshot(claim.path).payload) is not None
                       for claim in claims) == 1
            release.set()
            assert [f.result(timeout=10) for f in futures] == [claim.request_id for claim in claims]
            assert len(set(issued)) == len(issued) == len(claims)
        finally:
            release.set()
            assert holding_ready.result(timeout=10)
            reactor.drain().result(timeout=10)


def test_stall_monitor_counts_body_and_excludes_publication_ready_and_model(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from threading import current_thread, local
    from types import SimpleNamespace

    claim = _original_claim(tmp_path, "monitored")
    observed = []
    local_state = local()

    @contextmanager
    def watch_body():
        assert current_thread().name.startswith("gw-exec-test")
        assert not getattr(local_state, "active", False)
        local_state.active = True
        try:
            yield
        finally:
            local_state.active = False

    original_publish = continuation._record_model_wait
    original_start = generation._ParkedModelCall.start

    def publish(*args, **kwargs):
        assert not getattr(local_state, "active", False)
        observed.append("publish")
        return original_publish(*args, **kwargs)

    def start(item):
        assert current_thread().name.startswith("gw-ready-test") and not getattr(local_state, "active", False)
        observed.append("start")
        original_start(item)

    def backend(*_):
        assert not getattr(local_state, "active", False)
        observed.append("backend")
        return claim.request_id

    def steps():
        assert local_state.active
        observed.append("body")
        yield from _model_steps(claim)
        assert local_state.active
        observed.append("resume")

    monkeypatch.setattr(continuation, "_record_model_wait", publish)
    monkeypatch.setattr(generation._ParkedModelCall, "start", start)
    monkeypatch.setattr(generation, "_generate_backend_response", backend)
    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-exec-test") as body,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="gw-ready-test") as ready):
        reactor = continuation.GatewayRequestContinuations(body, ready_executor=ready,
                                                         exec_stall_watch=SimpleNamespace(worker=watch_body))
        try:
            reactor.submit(claim, steps).result(timeout=10)
        finally:
            reactor.drain().result(timeout=10)
    assert observed == ["body", "publish", "start", "backend", "resume"]
