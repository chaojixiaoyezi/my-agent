"""工具等待的活跃水位、精确唤醒及物理退出回归。"""

import builtins
import multiprocessing
import os
from concurrent.futures import Future
from contextvars import copy_context
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_loop import tool_wait_input as tool_wait
from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.concurrency.work_item_pool import WorkItemPool
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    bind_hub,
    hub_from_config,
    notify_committed,
    notify_dispatch_ready,
    publish_request_wake,
    subscribe_dispatch_ready,
    subscribe_request_wake,
    unbind_hub,
)

_WAIT = 10


def _request(tmp_path, *, ring=0, token=None):
    config = SimpleNamespace(tool_wait_input_reply_enabled=True, gateway_event_hub_ring_events=ring,
                             gateway_event_fallback_poll_seconds=0.05, gateway_global_inflight_limit=10,
                             gateway_user_inflight_limit=5)
    params = SimpleNamespace(
        task_attributes={}, request_id="request", cancellation_token=token,
    )
    agent = SimpleNamespace(config=config, conversation_store=ConversationStore(tmp_path / "conversation"))
    return SimpleNamespace(agent=agent, params=params)


def _append(request, text):
    request.agent.conversation_store.guidance.append(
        {"target_type": "request", "target_id": request.params.request_id, "message": text},
    )


def _pending(request):
    store = request.agent.conversation_store
    return [entry.message for entry in store.guidance.pending("request", request.params.request_id)]


def _initial_probe(steps):
    parked = next(steps)
    ready = Event()
    parked.notify_when_ready(ready.set)
    assert ready.wait(_WAIT)
    return parked, next(steps)


def _complete(future, steps, parked):
    ready = Event()
    parked.notify_when_ready(ready.set)
    future.set_result("original result")
    assert ready.wait(_WAIT)
    with pytest.raises(StopIteration) as stopped:
        next(steps)
    assert stopped.value.value == ["original result"]


@pytest.mark.parametrize("ring", [0, 4])
def test_durable_input_after_registration_wakes_original_running_tool(tmp_path, monkeypatch, ring):
    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 10)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    request = _request(tmp_path, ring=ring)
    request.agent.config.gateway_event_fallback_poll_seconds = 10
    paths = tmp_path / "gw"
    hub = hub_from_config(request.agent.config)
    if hub is not None:
        bind_hub(paths, hub)
        input_topic = hub.subscribe(("input",))
    else:
        input_topic = None
    probes = []
    future = Future()
    _append(request, "before registration")
    subscribe = tool_wait._input_watermarks.subscribe

    def race(*args):
        unsubscribe = subscribe(*args)
        _append(request, "during registration")
        return unsubscribe

    monkeypatch.setattr(tool_wait._input_watermarks, "subscribe", race)
    steps = tool_wait.await_tool_futures_steps(request, [future], input_reply=lambda req: probes.append(_pending(req)))
    try:
        initial, parked = _initial_probe(steps)
        assert probes == [["before registration", "during registration"]]
        assert parked.deadline is None and not parked.ready()
        registered = subscribe_request_wake(paths, "request", parked.hint_input, kinds={"input"})
        try:
            ready = Event()
            parked.notify_when_ready(ready.set)
            publish_request_wake(paths, "other-request", "input")
            publish_request_wake(tmp_path / "other-gw", "request", "input")
            publish_request_wake(paths, "request", "cancel")
            initial.hint_input()
            assert not ready.is_set()
            _append(request, "after registration")
            publish_request_wake(paths, "request", "input")
            assert ready.wait(_WAIT)
            if input_topic is not None:
                assert any(event.kind == "input" and event.request_id == "request" for event in input_topic.read())
            parked = next(steps)
            assert probes == [
                ["before registration", "during registration"],
                ["before registration", "during registration", "after registration"],
            ]
        finally:
            registered()
        _complete(future, steps, parked)
    finally:
        if not future.done():
            future.set_result(None)
        steps.close()
        if hub is not None:
            input_topic.close()
            unbind_hub(paths, hub)
            hub.close()


@pytest.mark.parametrize("ring", [0, 4])
def test_shared_watermark_sweep_wakes_on_lost_hint_only_after_durable_change(tmp_path, monkeypatch, ring):
    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 0.05)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    request = _request(tmp_path, ring=ring)
    probes = []
    stamp = tool_wait._stamp
    unchanged_sweep, armed = Event(), Event()

    def observe(path):
        observed = stamp(path)
        if path.name == "request.request.jsonl" and armed.is_set():
            unchanged_sweep.set()
        return observed

    monkeypatch.setattr(tool_wait, "_stamp", observe)
    future = Future()
    steps = tool_wait.await_tool_futures_steps(request, [future], input_reply=lambda req: probes.append(_pending(req)))
    try:
        _, parked = _initial_probe(steps)
        ready = Event()
        parked.notify_when_ready(ready.set)
        armed.set()
        assert unchanged_sweep.wait(_WAIT)
        assert not ready.is_set() and probes == [[]]
        _append(request, "durable arrival")
        assert ready.wait(_WAIT)
        parked = next(steps)
        assert probes == [[], ["durable arrival"]]
        _complete(future, steps, parked)
        assert not tool_wait._input_watermarks._pending
    finally:
        if not future.done():
            future.set_result(None)
        steps.close()


def test_committed_http_transport_wakes_original_wait_before_fallback(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.request_event_hub import _request_wake_key
    from agent_py_agent.tests.test_gateway_active_input_transport import (
        foreground,
        params_for,
        send,
    )

    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 60)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    with foreground(tmp_path, monkeypatch) as (agent, _, paths, server, claim, thread, _):
        request = SimpleNamespace(agent=agent, params=params_for(agent, claim, thread))
        future = Future()
        probes = []
        steps = tool_wait.await_tool_futures_steps(
            request, [future],
            input_reply=lambda req: probes.append(tool_wait.has_pending_turn_input(req.agent, req.params, user_input_only=True)),
        )
        try:
            _, parked = _initial_probe(steps)
            assert probes == [False]
            ready = Event()
            parked.notify_when_ready(ready.set)
            publish_request_wake(paths, "other-request", "input")
            publish_request_wake(tmp_path / "other-gateway", claim.request_id, "input")
            publish_request_wake(paths, claim.request_id, "cancel")
            assert not ready.is_set()
            publish_request_wake(paths, claim.request_id, "input")
            assert ready.wait(_WAIT) and not parked.exited()
            parked = next(steps)
            assert probes == [False, False]
            ready.clear()
            parked.notify_when_ready(ready.set)
            code, reply = send(server)
            assert code == 202 and reply["input_state"] == "active_pending", reply
            assert reply["target_turn_id"] == claim.request_id
            assert ready.wait(_WAIT) and not parked.exited()
            parked = next(steps)
            assert probes == [False, False, True]
            _complete(future, steps, parked)
            key, subscriptions, lock = _request_wake_key(paths, claim.request_id)
            with lock:
                assert key not in subscriptions
        finally:
            if not future.done():
                future.set_result(None)
            steps.close()


def test_cancellation_wakes_without_reply_or_early_physical_release(tmp_path):
    token = CancellationToken()
    request = _request(tmp_path, token=token)
    release = Event()
    future = Future()
    worker_entered = Event()
    pool = WorkItemPool("hc65-physical-proof", max_threads=1)

    def run():
        future.set_result("original result")
        worker_entered.set()
        assert release.wait(_WAIT)

    future._tool_wait_worker = pool.submit(run, context=copy_context())
    assert worker_entered.wait(_WAIT)
    probes = []
    steps = tool_wait.await_tool_futures_steps(request, [future], input_reply=lambda _: probes.append(True))
    try:
        _, parked = _initial_probe(steps)
        ready = Event()
        parked.notify_when_ready(ready.set)
        assert not parked.exited() and future.done()
        token.cancel()
        assert ready.wait(_WAIT)
        parked = next(steps)
        assert not parked.exited() and probes == [True]
        ready.clear()
        parked.notify_when_ready(ready.set)
        parked.hint_input()
        assert not ready.is_set()
        release.set()
        assert ready.wait(_WAIT)
        with pytest.raises(StopIteration) as stopped:
            next(steps)
        assert stopped.value.value == ["original result"]
        assert not token._callbacks
    finally:
        release.set()
        steps.close()


def test_durable_claim_change_recovers_lost_cancellation_hint(tmp_path, monkeypatch):
    monkeypatch.setattr(tool_wait, "_WATERMARK_INTERVAL", 0.05)
    monkeypatch.setattr(tool_wait, "_input_watermarks", tool_wait._InputWatermarks())
    claim = tmp_path / "claim.json"
    claim.write_text('{"cancel_requested": false}')
    ready = Event()
    unsubscribe = tool_wait.watch_request_watermark(claim, ready.set)
    try:
        replacement = tmp_path / "claim.next"
        replacement.write_text('{"cancel_requested": true}')
        replacement.replace(claim)
        assert ready.wait(_WAIT)
    finally:
        unsubscribe()
    assert not tool_wait._input_watermarks._pending


def test_dispatch_ready_is_root_scoped_coalesced_and_detaches(tmp_path):
    first, second = Event(), Event()
    paths = SimpleNamespace(root=tmp_path / "gateway")
    other = tmp_path / "other-gateway"
    before = subscribe_dispatch_ready(paths, first.set)
    elsewhere = subscribe_dispatch_ready(other, second.set)
    try:
        notify_dispatch_ready(other)
        assert second.is_set() and not first.is_set()
        notify_dispatch_ready(paths.root)
        notify_dispatch_ready(paths)
        assert first.wait(0)  # 先到和重复的提示共享同一个唤醒位。
        first.clear()
        assert not first.wait(0)
        before()
        before()
        notify_dispatch_ready(paths)
        assert not first.wait(0)
    finally:
        before()
        elsewhere()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="平台未提供 fork")
def test_dispatch_ready_after_fork_drops_inherited_subscriptions_and_locks(tmp_path):
    from agent_py_agent.agent.gateway_parts.request_event_hub import _request_wake_key

    stale = Event()
    parent_close = subscribe_dispatch_ready(tmp_path, stale.set)
    _, _, lock = _request_wake_key(tmp_path, "")

    def use_child_registry():
        child = Event()
        close = subscribe_dispatch_ready(tmp_path, child.set)
        try:
            parent_close()
            notify_dispatch_ready(tmp_path)
            assert child.wait(0) and not stale.is_set()
        finally:
            close()

    process = multiprocessing.get_context("fork").Process(target=use_child_registry)
    try:
        with lock:
            process.start()
            process.join(_WAIT)
            assert process.exitcode == 0
        notify_dispatch_ready(tmp_path)
        assert stale.wait(0)
    finally:
        if process.pid is not None:
            if process.is_alive():
                process.kill()
                process.join(_WAIT)
            process.close()
        parent_close()


def test_notification_fanout_survives_failed_subscriber_and_unsubscribes(tmp_path):
    calls = []

    def fail():
        raise RuntimeError("advisory subscriber failed")

    first = subscribe_request_wake(tmp_path, "request", fail, kinds={"cancel"})
    second = subscribe_request_wake(tmp_path, "request", lambda: calls.append("cancel"), kinds={"cancel"})
    try:
        notify_committed(tmp_path, "request", "cancel")
        assert calls == ["cancel"]
        second()
        notify_committed(tmp_path, "request", "cancel")
        assert calls == ["cancel"]
    finally:
        first()
        second()


def test_steady_state_input_probe_does_not_execute_function_level_imports(tmp_path, monkeypatch):
    request = _request(tmp_path)
    monkeypatch.setattr(tool_wait, "has_pending_turn_input", lambda *_args, **_kwargs: False)
    original = builtins.__import__
    seen = []

    def observe(name, globals=None, locals=None, fromlist=(), level=0):
        if globals is tool_wait.__dict__:
            seen.append(name)
        return original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", observe)
    assert tool_wait.reply_to_pending_input(request) is False
    assert seen == []
