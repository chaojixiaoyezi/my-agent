"""D01：使用实际线程与 Event 验证通知、到期和停止交错。"""

import gc
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import request_event_hub
from agent_py_agent.agent.gateway_parts.request_event_hub import Gap, RequestEventHub


def _hub(*, topics=4, idle=0):
    return RequestEventHub(ring_events=4, topic_capacity=topics, subscribers_per_topic=2, idle_seconds=idle)


def test_blocked_event_notification_leaves_other_scope_and_committed_cursor_runnable(monkeypatch):
    hub = _hub()
    left, right = ("request", "left"), ("owner", "right")
    before = hub.subscribe(left)
    entered, release = threading.Event(), threading.Event()
    original_set = threading.Event.set

    def controlled_set(event):
        if event is before.event and not entered.is_set():
            original_set(entered)
            assert release.wait(10)
        original_set(event)

    monkeypatch.setattr(threading.Event, "set", controlled_set)
    with ThreadPoolExecutor(max_workers=2) as workers:
        blocked = workers.submit(hub.publish, left, "chunk", "left", {})
        try:
            assert entered.wait(5)
            assert not blocked.done()

            def other_scope():
                subscriber = hub.subscribe(right)
                assert hub.publish(right, "terminal", "right", {}) == 1
                assert subscriber.wait(0)
                return subscriber.read()

            result, = workers.submit(other_scope).result(5)
            assert result.request_id == "right" and result.seq == 1
            assert before.wait(0), "序号已提交，挂起的 Event.set 只是通知"
            first, = before.read()
            assert first.seq == 1
            assert hub.publish(left, "chunk", "left", {}) == 2
            assert before.event.is_set()
            second, = before.read()
            assert second.seq == 2
        finally:
            release.set()
        assert blocked.result(5) == 1
    assert before.read() == ()
    assert not before.wait(0)
    hub.close()


def _topic_mark(hub, topic):
    key = request_event_hub._topic_key(topic)
    with hub._scope_lock(key), hub._lock:
        state = hub._topics.get(key)
        return state, state.last_seq if state is not None else 0


def test_full_capacity_evicts_only_expired_idle_head_without_scanning_old_topics(monkeypatch):
    class NoTopicScan(dict):
        def items(self):
            raise AssertionError("满载准入遍历了主题目录")

    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(request_event_hub, "time", SimpleNamespace(monotonic=lambda: clock.now))
    hub = _hub(topics=66, idle=10)
    old, recent = ("owner", "old"), ("owner", "recent")
    assert hub.publish(old, "written", "", {}) == 1
    stale, _ = _topic_mark(hub, old)
    active = [hub.subscribe(("request", f"active-{i}")) for i in range(64)]
    clock.now += 9
    assert hub.publish(recent, "written", "", {}) == 1
    hub._topics = NoTopicScan(hub._topics)
    assert hub.subscribe("early").read() == (Gap(reason="topic_capacity"),)
    clock.now += 1
    assert hub.publish("fresh", "written", "", {}) == 1
    assert _topic_mark(hub, old) == (None, 0)
    assert _topic_mark(hub, recent)[1] == 1
    assert all(_topic_mark(hub, ("request", f"active-{i}"))[0] is not None for i in range(len(active)))
    assert hub.subscribe("full").read() == (Gap(reason="topic_capacity"),)
    hub._topics = dict(hub._topics)
    active[0].close()
    clock.now += 10
    revived = hub.subscribe(old, after_seq=1)
    assert revived.read() == (Gap(reason="restarted"),)
    assert _topic_mark(hub, old)[0] is not stale
    hub.close()


def test_weak_subscription_releases_capacity_and_hub_close_wakes_original_waiter():
    hub = _hub(topics=1)
    original = hub.subscribe("old")
    reference = weakref.ref(original)
    del original
    gc.collect()
    assert reference() is None
    current = hub.subscribe("current")
    assert _topic_mark(hub, "old") == (None, 0)

    ready = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as worker:
        def actual_wait():
            ready.set()
            return current.wait(None)

        waiting = worker.submit(actual_wait)
        try:
            assert ready.wait(5) and not waiting.done()
        finally:
            hub.close()
        assert waiting.result(5) is False
    assert current.read() == ()
    assert hub.subscribe("closed").read() == (Gap(reason="closed"),)
    assert hub.publish("closed", "terminal", "", {}) == 0
