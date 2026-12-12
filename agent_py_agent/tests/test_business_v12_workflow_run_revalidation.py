"""并发队列接管时的重复登记。"""
import time
from contextvars import copy_context

from agent_py_agent.agent.workflows import concurrency_policy


def test_repeat_successor_registration_preserves_takeover_wake(tmp_path, monkeypatch):
    arbiter = concurrency_policy._AssetQueueArbiter()
    # 由测试依次消费真实 ready 槽，不启动异步循环抢读本次探测。
    monkeypatch.setattr(arbiter, '_serve', lambda: None)
    scope = concurrency_policy._scope(tmp_path, 'workflow', 'cold-wire-flow', 'following')
    successor = concurrency_policy._QueuedCall({'nonce': 'following'}, copy_context(), lambda: None)
    duplicate = concurrency_policy._QueuedCall(dict(successor.ticket), copy_context(), lambda: None)
    predecessor = concurrency_policy._QueuedCall({'nonce': 'original'}, copy_context(), lambda: None)

    arbiter.add(scope, successor)
    assert scope in arbiter._ready
    assert arbiter._next() == scope
    takeover = time.monotonic() + arbiter._takeover_interval
    with arbiter._changed:
        arbiter._due[scope] = takeover
    arbiter.add(scope, duplicate)
    assert arbiter._tickets[scope]['following'] is successor
    assert arbiter._due.get(scope) == takeover and scope not in arbiter._ready

    arbiter.add(scope, predecessor)
    assert scope in arbiter._ready and scope not in arbiter._due
    assert arbiter._next() == scope
    assert arbiter._tickets[scope] == {'following': successor, 'original': predecessor}
