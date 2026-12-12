"""工作流只在所属协调器提交结果，资产排队不占等待线程。"""

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from threading import Event

import pytest

from agent_py_agent.agent.workflows import concurrency_policy


def test_asset_waits_only_schedule_heads_and_keep_call_context(tmp_path, monkeypatch):
    if not concurrency_policy._supported():
        pytest.skip('POSIX 资产闸门不可用')
    arbiter = concurrency_policy._AssetQueueArbiter()
    monkeypatch.setattr(concurrency_policy, '_QUEUE_ARBITER', arbiter)
    request = ContextVar('test_request')
    first_started, second_started, other_done = Event(), Event(), Event()
    release_holder, release_first, holder_started = Event(), Event(), Event()
    received = []
    checked = []
    take_head = arbiter._take_head

    def observe(scope):
        checked.append(scope)
        return take_head(scope)

    monkeypatch.setattr(arbiter, '_take_head', observe)

    def hold():
        holder_started.set()
        assert release_holder.wait(8)

    def first():
        received.append(request.get())
        first_started.set()
        assert release_first.wait(8)

    def second():
        received.append(request.get())
        second_started.set()

    def dispatch(asset, run, body):
        return concurrency_policy.dispatch(tmp_path, 'workflow', asset, run, 'queue', body)

    def enqueue(run, body):
        value = request.set(run)
        try:
            return dispatch('ordered', run, body)
        finally:
            request.reset(value)

    with ThreadPoolExecutor(max_workers=1) as caller:
        holder = caller.submit(dispatch, 'ordered', 'holder', hold)
        try:
            assert holder_started.wait(20)
            assert enqueue('first', first)['queue_position'] == 1
            assert enqueue('second', second)['queue_position'] == 2
            assert not checked
            dispatch('independent', 'other', other_done.set)
            assert other_done.is_set()
            release_holder.set()
            assert first_started.wait(20)
            assert len(checked) == 1
            assert not second_started.is_set()
            release_first.set()
            assert second_started.wait(20)
            assert received == ['first', 'second']
            assert len(checked) == 2
        finally:
            release_holder.set()
            release_first.set()
        holder.result(timeout=5)
