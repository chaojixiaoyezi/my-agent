"""通用有界 worker 的期限、准确取消、保留和 ContextVar 传播。"""
from __future__ import annotations

import contextvars
import threading
import time
from contextlib import contextmanager
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.backends import bounded_call as bounded
from agent_py_agent.agent.concurrency.interrupt import (
    InterruptHandle,
    interrupt_by_name,
    is_interrupted,
    register_interrupt_callback,
    register_interruptible,
)
from agent_py_agent.tests.support.slice_clock import slice_clock

# 不该到期的调用给十分钟：用例里的先后只由事件决定，机器慢时不会自己走到期限；真漏唤醒由用例超时判红。
LONG = 600


@pytest.fixture
def releases():
    events = []
    yield events
    for event in events:
        event.set()
    for call in tuple(bounded._CALLS.values()):
        call.interrupt.cancel()
        if call.worker is not None:
            call.worker.join(LONG)
        call.interrupt.wait_cleanup_until(time.monotonic() + LONG)
        assert not call.retained()
    with bounded._CALL_LOCK:
        bounded._reap_calls_locked()


# LLM: 测试 caller 的命名身份独立于被测 worker；所有等待可由事件释放，不使用收费网络。
# 函数用途: 启动可准确取消的宿主调用，保留异常和完成事件供竞态断言。
def _caller(operation, *, key, seconds=LONG, handle=None, optional=False, outer_cleanup=None):
    result = {}
    done = threading.Event()
    name = f"test-caller:{key}"

    def run():
        try:
            with register_interruptible(name), register_interrupt_callback(outer_cleanup or (lambda: None)):
                result["value"] = bounded.call_with_deadline(
                    operation, deadline=time.monotonic() + seconds, resource_key=key,
                    interrupt_handle=handle, optional=optional,
                )
        except BaseException as exc:
            result["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(target=run)
    thread.start()
    return thread, result, done, name


def test_context_and_original_result_or_exception_are_preserved(releases):
    marker = contextvars.ContextVar("bounded-test", default="missing")
    token = marker.set("caller-context")
    try:
        assert bounded.call_with_deadline(marker.get, deadline=time.monotonic() + LONG, resource_key="context") == "caller-context"
        error = ValueError("original")

        def fail():
            raise error

        with pytest.raises(ValueError) as caught:
            bounded.call_with_deadline(fail, deadline=time.monotonic() + LONG, resource_key="exception")
        assert caught.value is error
    finally:
        marker.reset(token)


def test_deadline_returns_without_join_and_retains_noncooperative_worker(releases, monkeypatch):
    release = threading.Event()
    started = threading.Event()
    releases.append(release)

    def operation():
        started.set()
        clock.now += 0.05
        release.wait()
        return "late-result"

    monkeypatch.setattr(threading.Thread, "join", Mock(side_effect=AssertionError("caller 不得 join")))
    clock = slice_clock(monkeypatch, bounded)
    with pytest.raises(bounded.BoundedCallStillRunningError):  # 操作一直卡着，到点照样返回
        bounded.call_with_deadline(operation, deadline=clock.now + 0.05, resource_key="stuck")
    assert started.is_set()
    assert bounded._CALLS["stuck"].worker.is_alive()
    with pytest.raises(bounded.BoundedCallBusyError) as caught:
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="stuck")
    assert caught.value.reason == "resource_busy"
    monkeypatch.undo()


def test_cancellation_before_worker_registration_is_not_lost(releases, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    releases.append(release)
    original = bounded.register_interruptible
    operation = Mock()
    handle = InterruptHandle()

    @contextmanager
    def delayed_registration(*args, **kwargs):
        entered.set()
        release.wait()
        with original(*args, **kwargs):
            yield

    monkeypatch.setattr(bounded, "register_interruptible", delayed_registration)
    thread, outcome, done, name = _caller(operation, key="pre-register", handle=handle)
    entered.wait()
    assert interrupt_by_name(name)
    done.wait()
    assert isinstance(outcome["error"], InterruptedError)
    assert handle.cancelled
    assert bounded._CALLS["pre-register"].worker.is_alive()
    release.set()
    bounded._CALLS["pre-register"].worker.join()
    thread.join()
    operation.assert_not_called()


def test_user_cancel_wakes_before_slow_parent_cleanup(releases):
    release, started, cleanup_release = threading.Event(), threading.Event(), threading.Event()
    releases.extend([release, cleanup_release])

    def operation():
        started.set()
        release.wait()

    thread, outcome, done, name = _caller(operation, key="parent-slow-cleanup", outer_cleanup=cleanup_release.wait)
    started.wait()
    assert interrupt_by_name(name)
    done.wait()
    assert isinstance(outcome["error"], InterruptedError)
    assert not is_interrupted()
    thread.join()


def test_explicit_handle_cancel_only_stops_its_own_call(releases):
    release, ready_a, ready_b = threading.Event(), threading.Event(), threading.Event()
    releases.append(release)
    handle = InterruptHandle()

    def block(ready):
        ready.set()
        release.wait()
        return is_interrupted()

    a, outcome_a, done_a, _ = _caller(lambda: block(ready_a), key="sibling-a", handle=handle)
    b, outcome_b, done_b, _ = _caller(lambda: block(ready_b), key="sibling-b")
    ready_a.wait()
    ready_b.wait()
    handle.cancel()
    done_a.wait()
    assert isinstance(outcome_a["error"], InterruptedError)
    assert not done_b.is_set() and not is_interrupted()
    release.set()
    done_b.wait()
    assert outcome_b["value"] is False
    a.join()
    b.join()


def test_cleanup_keeps_reservation_after_worker_exits_and_cancel_is_deduplicated(releases, monkeypatch):
    worker_exit, cleanup_started, cleanup_release = threading.Event(), threading.Event(), threading.Event()
    releases.extend([worker_exit, cleanup_release])
    handle = InterruptHandle()
    calls = []

    def cleanup():
        calls.append(1)
        cleanup_started.set()
        worker_exit.set()
        cleanup_release.wait()

    clock = slice_clock(monkeypatch, bounded)

    def operation():
        with register_interrupt_callback(cleanup):
            clock.now += 0.05  # 登记好清理之后才到期
            worker_exit.wait()

    with pytest.raises(bounded.BoundedCallStillRunningError):
        bounded.call_with_deadline(operation, deadline=clock.now + 0.05, resource_key="cleanup", interrupt_handle=handle)
    cleanup_started.wait()
    call = bounded._CALLS["cleanup"]
    call.worker.join()
    assert handle.cleanup_pending
    cleanup_run = handle._cleanup_run
    for _ in range(20):
        handle.cancel()
    assert handle._cleanup_run is cleanup_run and calls == [1]
    with pytest.raises(bounded.BoundedCallBusyError):
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="cleanup")
    cleanup_release.set()
    assert handle.wait_cleanup_until(time.monotonic() + LONG)
    assert bounded.call_with_deadline(lambda: "new", deadline=time.monotonic() + LONG, resource_key="cleanup") == "new"


def test_process_capacity_reserves_one_ordinary_call(releases, monkeypatch):
    monkeypatch.setattr(bounded, "_MAX_RETAINED_CALL_COUNT", 3)
    release = threading.Event()
    releases.append(release)
    clock = slice_clock(monkeypatch, bounded)

    def held():
        clock.now += 0.03  # 真正开工之后才到期
        release.wait()

    for key in ("optional-1", "optional-2"):
        with pytest.raises(bounded.BoundedCallStillRunningError):
            bounded.call_with_deadline(held, deadline=clock.now + 0.03, resource_key=key, optional=True)
    with pytest.raises(bounded.BoundedCallBusyError) as caught:
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="optional-3", optional=True)
    assert caught.value.reason == "capacity_exhausted"
    with pytest.raises(bounded.BoundedCallStillRunningError):
        bounded.call_with_deadline(held, deadline=clock.now + 0.03, resource_key="ordinary")
    with pytest.raises(bounded.BoundedCallBusyError):
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="ordinary-over-cap")
    assert len(bounded._CALLS) == 3


@pytest.mark.parametrize("stage", ["context", "construction", "start"])
def test_preparation_failure_releases_only_never_attempted_call(stage, releases, monkeypatch):
    error = RuntimeError("thread setup failed")
    if stage == "context":
        monkeypatch.setattr(bounded.contextvars, "copy_context", Mock(side_effect=error))
    elif stage == "construction":
        monkeypatch.setattr(bounded.threading, "Thread", Mock(side_effect=error))
    else:
        monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=error))
    with pytest.raises(RuntimeError) as caught:
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="setup-failure")
    assert caught.value is error
    if stage == "start":
        call = bounded._CALLS["setup-failure"]
        assert call.retained() and call.worker.ident is None
        with pytest.raises(bounded.BoundedCallBusyError):
            bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="setup-failure")
        # 本注入器根本未调用真实 start；只移除这一准确合成行，不把无 ACK 推广为生产未出生证明。
        bounded._CALLS.pop("setup-failure")
    else:
        assert "setup-failure" not in bounded._CALLS


def test_handle_cannot_be_reused_after_completion_or_cancellation(releases):
    handle = InterruptHandle()
    bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="handle-1", interrupt_handle=handle)
    with pytest.raises(ValueError):
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="handle-2", interrupt_handle=handle)
    cancelled = InterruptHandle()
    cancelled.cancel()
    operation = Mock()
    with pytest.raises(InterruptedError):
        bounded.call_with_deadline(operation, deadline=time.monotonic() + LONG, resource_key="pre-cancel", interrupt_handle=cancelled)
    operation.assert_not_called()


def test_running_handle_cannot_be_bound_to_another_resource(releases):
    handle = InterruptHandle()
    ready, release = threading.Event(), threading.Event()
    releases.append(release)

    def operation():
        ready.set()
        release.wait()
        return "original"

    thread, outcome, done, _ = _caller(operation, key="original-handle", handle=handle)
    ready.wait()
    with pytest.raises(ValueError):
        bounded.call_with_deadline(lambda: None, deadline=time.monotonic() + LONG, resource_key="reused-handle", interrupt_handle=handle)
    assert not handle.cancelled
    release.set()
    done.wait()
    assert outcome["value"] == "original"
    thread.join()


def test_large_finite_deadline_does_not_overflow_wait(releases):
    ready = threading.Event()
    handle = InterruptHandle()
    release = threading.Event()
    releases.append(release)

    def operation():
        ready.set()
        release.wait()

    thread, outcome, done, _ = _caller(operation, key="large-deadline", seconds=threading.TIMEOUT_MAX * 2, handle=handle)
    ready.wait()
    handle.cancel()
    done.wait()
    assert isinstance(outcome["error"], InterruptedError)
    thread.join()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(7)])
def test_caller_base_exception_cancels_only_worker_and_retains_original(error, releases, monkeypatch):
    ready, release = threading.Event(), threading.Event()
    releases.append(release)
    handle = InterruptHandle()

    def operation():
        ready.set()
        release.wait()

    def fail_wait(*_args):
        ready.wait()
        raise error

    monkeypatch.setattr(bounded, "_await_call", fail_wait)
    with pytest.raises(type(error)) as caught:
        bounded.call_with_deadline(operation, deadline=time.monotonic() + LONG, resource_key="base-exception", interrupt_handle=handle)
    assert caught.value is error
    assert handle.cancelled and not is_interrupted()
    assert bounded._CALLS["base-exception"].retained()


def test_user_cancel_takes_priority_over_simultaneous_deadline(releases, monkeypatch):
    clock = slice_clock(monkeypatch, bounded)
    ready, release = threading.Event(), threading.Event()
    releases.append(release)

    def operation():
        ready.set()
        release.wait()
        return "late"

    thread, outcome, done, name = _caller(operation, key="cancel-at-deadline")
    ready.wait()
    clock.now += 2 * LONG  # 期限也已经过了，调用方还没醒
    assert interrupt_by_name(name)
    done.wait()
    assert isinstance(outcome["error"], InterruptedError)
    thread.join()
