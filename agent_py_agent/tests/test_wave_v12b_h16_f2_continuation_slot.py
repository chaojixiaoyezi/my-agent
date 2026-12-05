"""请求执行片遇线程启动压力时，Gateway 双渠道准入必须完整归还。"""
from __future__ import annotations

import json
import threading
from collections import Counter
from concurrent.futures import Future
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_model_generation import (
    _GenerationInterruptWake,
    _GenerationResultQueue,
    _ParkedModelCall,
)
from agent_py_agent.agent.concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.concurrency.interrupt import register_interrupt_callback
from agent_py_agent.agent.concurrency.work_item_pool import ParkedFutureGroup, WorkItemPool
from agent_py_agent.agent.gateway_parts import request_continuation, request_worker
from agent_py_agent.agent.gateway_parts.owner_retention import gateway_terminal_exists
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import GatewayClaim, ensure_gateway_folders
from agent_py_agent.cli import gateway_loops

_TIMEOUT = 5
_START_ERROR = "can't start new thread"
_EMPTY = {"total": 0, "per_user": {}, "per_conversation": {}}


@pytest.fixture(params=[
    pytest.param(("local/main", "chat"), id="tui-local-main"),
    pytest.param(("ou_continuation_slot", "feishu"), id="feishu-scoped-owner"),
])
def owner(request):
    return request.param


def _keys(owner, conversation):
    user, channel = owner
    payload = {
        "user_id": user,
        "conversation": {
            "canonical_user_id": user,
            "channel": channel,
            "channel_conversation_id": conversation,
        },
    }
    return request_worker.request_user_key(payload), request_worker.request_conversation_key(payload)


class _ObservedAdmission(request_worker.GatewayAdmission):
    def __init__(self):
        super().__init__()
        self.observed = threading.Condition()
        self.releases = Counter()

    def release(self, user_key, *, conversation_key=""):
        super().release(user_key, conversation_key=conversation_key)
        with self.observed:
            self.releases[user_key, conversation_key] += 1
            self.observed.notify_all()

    def wait_released(self, keys, count):
        with self.observed:
            assert self.observed.wait_for(lambda: self.releases[keys] >= count, _TIMEOUT)
            assert self.releases[keys] == count


class _Dispatch:
    def __init__(self, monkeypatch, tmp_path):
        self.admission = _ObservedAdmission()
        monkeypatch.setattr(gateway_loops, "admission", self.admission)
        monkeypatch.setattr(request_worker, "admission", self.admission)
        self.body = DurableDaemonThreadPoolExecutor(1, thread_name_prefix="v12b-body")
        self.ready = DurableDaemonThreadPoolExecutor(1, thread_name_prefix="v12b-ready")
        self.reactor = request_continuation.GatewayRequestContinuations(
            self.body, max_running=1, max_owner_running=1, ready_executor=self.ready,
        )
        dispatcher = object.__new__(gateway_loops._RequestDispatcher)
        dispatcher._continuations = self.reactor
        dispatcher._request_futures = {}
        dispatcher._future_gate = threading.Lock()
        dispatcher.bootstrap_agent = None
        dispatcher.paths = gateway_paths_from_root(tmp_path / "gateway")
        ensure_gateway_folders(dispatcher.paths)
        self.dispatcher = dispatcher

    def submit(self, request_id, keys):
        user, conversation = keys
        assert self.admission.try_acquire(user, 4, 4, conversation_key=conversation)
        claim = GatewayClaim(
            self.dispatcher.paths.processing / f"{request_id}.json", request_id, f"{request_id}-attempt", 1, "gateway",
        )
        claim.path.write_text(json.dumps({
            "id": request_id,
            "status": "processing",
            "execution_attempt_id": claim.execution_attempt_id,
            "lease_epoch": claim.lease_epoch,
            "lease_owner": claim.lease_owner,
        }), encoding="utf-8")
        handed_off = False
        try:
            self.dispatcher._submit(claim, user, conversation)
            handed_off = True
        finally:
            if not handed_off:
                self.admission.release(user, conversation_key=conversation)
        with self.dispatcher._future_gate:
            return next(future for future, work in self.dispatcher._request_futures.items() if work[0] == claim)

    def assert_followup_and_drain(self, keys):
        assert self.admission.snapshot() == _EMPTY
        assert self.submit("followup", keys).result(_TIMEOUT) == "followup"
        self.reactor.drain(cancel_active=False).result(_TIMEOUT)
        self.admission.wait_released(keys, 2)
        assert self.admission.snapshot() == _EMPTY

    def close(self):
        self.reactor.drain()
        self.body.shutdown(wait=False, cancel_futures=True)
        self.ready.shutdown(wait=False, cancel_futures=True)


@pytest.fixture
def dispatch(monkeypatch, tmp_path):
    harness = _Dispatch(monkeypatch, tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def test_unstarted_continuation_releases_admission_after_failed_thread_starts(monkeypatch, dispatch, owner):
    holder_keys = _keys(owner, "occupied-worker")
    keys = _keys(owner, "queued-turn")
    holder_entered, holder_exit, queued_entered = threading.Event(), threading.Event(), threading.Event()

    def steps(agent, paths, path, worker, *, claim):
        if claim.request_id == "holder":
            holder_entered.set()
            assert holder_exit.wait(_TIMEOUT)
        elif claim.request_id == "queued":
            queued_entered.set()
        yield from ()
        return claim.request_id

    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path_steps", steps)
    real_submit = dispatch.body.submit
    remaining = request_continuation._RESUME_SUBMIT_RETRY_COUNT

    def start_slice(callback):
        nonlocal remaining
        if remaining:
            remaining -= 1
            raise RuntimeError(_START_ERROR)
        return real_submit(callback)

    try:
        holder = dispatch.submit("holder", holder_keys)
        assert holder_entered.wait(_TIMEOUT)
        queued = dispatch.submit("queued", keys)
        with dispatch.reactor._gate:
            queued_item = next(item for item in dispatch.reactor._active.values() if item.result is queued)
            assert queued_item.steps is None and queued_item.enqueued == "body"
        assert dispatch.admission.try_acquire_report(keys[0], 4, 4, conversation_key=keys[1]) == "conversation_busy"
        monkeypatch.setattr(dispatch.body, "submit", start_slice)
    finally:
        holder_exit.set()

    with pytest.raises(RuntimeError, match=_START_ERROR):
        queued.result(_TIMEOUT)
    assert remaining == 0
    assert not queued_entered.is_set()
    assert holder.result(_TIMEOUT) == "holder"
    dispatch.admission.wait_released(holder_keys, 1)
    dispatch.admission.wait_released(keys, 1)
    assert gateway_terminal_exists(dispatch.dispatcher.paths, "queued.json")
    dispatch.assert_followup_and_drain(keys)


@pytest.mark.parametrize("draining", [False, True], ids=["capacity-recovers", "shutdown"])
def test_parked_continuation_keeps_admission_until_worker_exit(monkeypatch, dispatch, owner, draining):
    keys = _keys(owner, "parked-turn")
    physical = Future()
    physical_started, physical_exit, closed = threading.Event(), threading.Event(), threading.Event()
    capacity_restored, probe_started = threading.Event(), threading.Event()

    def physical_work():
        physical.set_running_or_notify_cancel()
        physical_started.set()
        physical_exit.wait(_TIMEOUT * 2)
        physical.set_result(None)

    worker = threading.Thread(target=physical_work, name="v12b-physical", daemon=True)
    parked = ParkedFutureGroup([physical])

    def steps(agent, paths, path, worker_id, *, claim):
        if claim.request_id == "parked":
            try:
                yield parked
                assert not draining, "draining continuation resumed its business generator"
            finally:
                closed.set()
        return claim.request_id

    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path_steps", steps)
    real_start = threading.Thread.start

    def start(thread):
        if not thread.name.startswith("v12b-ready_"):
            return real_start(thread)
        if not capacity_restored.is_set():
            raise RuntimeError(_START_ERROR)
        real_start(thread)
        probe_started.set()

    worker.start()
    try:
        assert physical_started.wait(_TIMEOUT)
        # 首个物理工作仍在途。注入探针线程启动错误，让实际 park 注册触发续片。
        monkeypatch.setattr(threading.Thread, "start", start)
        result = dispatch.submit("parked", keys)
        with dispatch.reactor._gate:
            item = next(item for item in dispatch.reactor._active.values() if item.result is result)
            assert dispatch.reactor._gate.wait_for(
                lambda: item.submit_failures >= request_continuation._RESUME_SUBMIT_RETRY_COUNT, _TIMEOUT,
            )
        assert not parked.exited()
        assert not result.done()
        assert dispatch.admission.snapshot() == {
            "total": 1, "per_user": {keys[0]: 1}, "per_conversation": {keys[1]: 1},
        }
        if draining:
            drained = dispatch.reactor.drain(cancel_active=False)
            assert not drained.done()
        else:
            capacity_restored.set()
            assert probe_started.wait(_TIMEOUT)
    finally:
        physical_exit.set()
        worker.join(_TIMEOUT)

    if draining:
        with pytest.raises(RuntimeError, match=_START_ERROR):
            result.result(_TIMEOUT)
        drained.result(_TIMEOUT)
        assert gateway_terminal_exists(dispatch.dispatcher.paths, "parked.json")
    else:
        assert result.result(_TIMEOUT) == "parked"
    assert parked.exited() and closed.is_set()
    dispatch.admission.wait_released(keys, 1)
    assert dispatch.admission.snapshot() == _EMPTY
    if not draining:
        dispatch.assert_followup_and_drain(keys)


def test_execution_finally_and_future_completion_release_only_once(monkeypatch, owner):
    admission = _ObservedAdmission()
    user, conversation = keys = _keys(owner, "racing-release")
    assert admission.try_acquire(user, 4, 4, conversation_key=conversation)
    monkeypatch.setattr(gateway_loops, "admission", admission)
    release_entered, finish_release, callback_entered = threading.Event(), threading.Event(), threading.Event()
    release = admission.release
    future = Future()

    def held_release(user_key, *, conversation_key):
        release_entered.set()
        assert finish_release.wait(_TIMEOUT)
        release(user_key, conversation_key=conversation_key)

    def future_done(completed):
        callback_entered.set()
        release_once()

    def leave_execution():
        try:
            assert not future.done()
        finally:
            release_once()

    monkeypatch.setattr(admission, "release", held_release)
    release_once = gateway_loops._RequestDispatcher._request_admission_release_once(user, conversation)
    future.add_done_callback(future_done)
    execution = threading.Thread(target=leave_execution, name="v12b-finally", daemon=True)
    completion = threading.Thread(target=future.set_result, args=(None,), name="v12b-completion", daemon=True)
    execution.start()
    try:
        assert release_entered.wait(_TIMEOUT)
        completion.start()
        assert callback_entered.wait(_TIMEOUT)
    finally:
        finish_release.set()
        execution.join(_TIMEOUT)
        if completion.ident is not None:
            completion.join(_TIMEOUT)

    assert not execution.is_alive() and not completion.is_alive()
    admission.wait_released(keys, 1)
    assert admission.snapshot() == _EMPTY


def test_initial_observer_start_failure_returns_to_original_caller(monkeypatch, dispatch, owner):
    keys = _keys(owner, "observer-failure")
    generator_calls = []

    def steps(agent, paths, path, worker_id, *, claim):
        generator_calls.append(claim.request_id)
        yield from ()
        return claim.request_id

    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path_steps", steps)
    real_start = threading.Thread.start

    def start(thread):
        if thread.name == "gw-ready-consumer":
            raise RuntimeError(_START_ERROR)
        return real_start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", start)
        with pytest.raises(RuntimeError, match=_START_ERROR):
            dispatch.submit("before-handoff", keys)
    with dispatch.reactor._gate:
        assert dispatch.reactor._observer is None
        assert not dispatch.reactor._active
    assert not generator_calls
    dispatch.admission.wait_released(keys, 1)
    dispatch.assert_followup_and_drain(keys)
    assert generator_calls == ["followup"]


def test_prepared_model_worker_is_proven_unstarted_after_publish_failures(monkeypatch, dispatch, owner):
    keys = _keys(owner, "prepared-model-turn")
    model_entered, generator_closed = threading.Event(), threading.Event()
    pool = WorkItemPool("v12b-prepared-model", max_threads=1)
    worker = pool.prepare(model_entered.set, context=copy_context())
    results = _GenerationResultQueue()
    wake = _GenerationInterruptWake(results)
    parked = _ParkedModelCall(
        None, SimpleNamespace(call_id="v12b-model-call"), results, worker, _TIMEOUT, wake, worker.start,
        has_deadline=False, fence_output=False,
    )

    def steps(agent, paths, path, worker_id, *, claim):
        try:
            with register_interrupt_callback(worker.interrupt):
                yield parked
                pytest.fail("未启动的模型请求继续进入业务片")
        finally:
            if worker.proven_not_started():
                generator_closed.set()
            worker.cancel_if_not_started()

    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path_steps", steps)
    real_start = threading.Thread.start
    failed_starts = []

    def start(thread):
        if thread.name.startswith(("gw-model-publish_", "v12b-ready_")):
            failed_starts.append(thread.name)
            raise RuntimeError(_START_ERROR)
        return real_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start)
    assert not worker.proven_not_started()
    result = dispatch.submit("prepared", keys)
    with pytest.raises(RuntimeError, match=_START_ERROR):
        result.result(_TIMEOUT)
    dispatch.reactor.drain(cancel_active=False).result(_TIMEOUT)
    assert len(failed_starts) >= request_continuation._RESUME_SUBMIT_RETRY_COUNT
    assert generator_closed.is_set() and worker.proven_not_started()
    assert not model_entered.is_set() and not parked.started
    assert gateway_terminal_exists(dispatch.dispatcher.paths, "prepared.json")
    dispatch.admission.wait_released(keys, 1)
    assert dispatch.admission.snapshot() == _EMPTY
