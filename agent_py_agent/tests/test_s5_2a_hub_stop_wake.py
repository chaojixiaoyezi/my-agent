"""S5-2a：事件中心的等待把可订阅的停止事件并入自己的唤醒，不再每 20 ms 轮询停止。

S5-A 准备默认开启事件中心。开启后带停止事件的等待（带票据的 SSE、业务长流、派发循环、维护车道）原先每
_wait_quantum（20 ms）醒一次复查停止：2,048 条流空闲时每秒约 10 万次唤醒。停止事件改为可订阅唤醒（WakeableEvent，
宿主停机事件沿用同一协议），等待期间订阅、按整段剩余时间等待，停止置位即醒，返回前退订。

锁定：
- WakeableEvent：订阅方在置位时被唤醒一次；置位后的订阅立即唤醒；退订幂等；回调出错不影响其余回调与置位；
- 事件中心等待遇到可订阅的停止：一次等完整段剩余时间，停止置位 1 s 内返回 False，返回前退订（任何出口）；
- 普通 threading.Event 停止仍按原间隔轮询（兼容）；停止已置位时不等待；
- 生产停止来源（流票据、维护车道、宿主停机事件）都可订阅唤醒；
- 事件中心模式的派发循环空闲时一次等满回退周期，停机即退出。
"""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

from agent_py_agent.agent.concurrency.wake_event import WakeableEvent
from agent_py_agent.agent.gateway_parts import request_event_hub
from agent_py_agent.agent.gateway_parts.business_stream_pool import StreamTicket
from agent_py_agent.agent.gateway_parts.request_event_hub import RequestEventHub, SignalView
from agent_py_agent.cli import gateway_loops, gateway_process


# LLM: 只记录 wait 的入参并在进入时置位 entered；其余行为同 threading.Event。
# 类用途: 记录订阅唤醒事件每次等待的间隔。
class _CountingEvent(threading.Event):
    def __init__(self):
        super().__init__()
        self.intervals = []
        self.entered = threading.Event()

    # 函数用途: 记下本次等待间隔再照常等待。
    def wait(self, timeout=None):
        self.intervals.append(timeout)
        self.entered.set()
        return super().wait(timeout)


# 函数用途: 建一个小的事件中心（回退周期按需给定）。
def _hub(fallback=2.0):
    return RequestEventHub(ring_events=8, topic_capacity=8, subscribers_per_topic=4, idle_seconds=60.0,
                           fallback_poll_seconds=fallback)


# LLM: 订阅后把唤醒事件换成计数事件（订阅尚未开始等待，替换是单线程的）。
# 函数用途: 返回一个唤醒事件可观测的订阅。
def _counted_subscription(hub, topic=("dispatch",)):
    subscription = hub.subscribe(topic)
    subscription._event = _CountingEvent()
    return subscription


# LLM: 另起线程等待，返回 (结果容器, 线程)；结果容器在线程结束时写入 (返回值, 结束时刻)。
# 函数用途: 在后台线程里调用订阅等待。
def _wait_in_thread(subscription, timeout, stop):
    result = []

    def run():
        value = subscription.wait(timeout, stop)
        result.append((value, time.monotonic()))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return result, thread


# 函数用途: 一个总是抛错的唤醒回调。
def _broken_wake():
    raise RuntimeError("t5-2a broken wake")


# 订阅方在置位时被唤醒一次；退订的不唤醒；置位后的订阅立即唤醒；再置位不重复回调；回调出错不影响其余回调。
def test_wakeable_event_wakes_subscribers_once_and_late_subscribers_at_once():
    stop = WakeableEvent()
    calls = []
    stop.subscribe_wake(lambda: calls.append("a"))
    unsubscribe_b = stop.subscribe_wake(lambda: calls.append("b"))
    stop.subscribe_wake(_broken_wake)
    stop.subscribe_wake(lambda: calls.append("c"))
    unsubscribe_b()
    unsubscribe_b()
    stop.set()
    assert stop.is_set() and calls == ["a", "c"]
    stop.set()
    assert calls == ["a", "c"], "置位后订阅表清空，不重复唤醒"
    late = stop.subscribe_wake(lambda: calls.append("late"))
    assert calls == ["a", "c", "late"], "置位后的订阅立即唤醒"
    late()
    assert not stop._wakes


# 可订阅的停止：一次等满整段剩余时间（不按 20 ms 轮询）；等待期间登记一条订阅；停止置位 1 s 内返回 False；返回后已退订。
def test_hub_wait_with_a_wakeable_stop_sleeps_the_whole_interval_and_wakes_on_stop():
    subscription = _counted_subscription(_hub())
    stop = WakeableEvent()
    result, thread = _wait_in_thread(subscription, 30.0, stop)
    try:
        assert subscription._event.entered.wait(5.0)
        assert len(stop._wakes) == 1, "等待期间把唤醒挂在停止事件上"
        assert subscription._event.intervals[0] > 20.0, "一次等完整段剩余时间，不按轮询间隔醒来"
        stopped_at = time.monotonic()
        stop.set()
        thread.join(5.0)
        assert result and result[0][0] is False
        assert result[0][1] - stopped_at < 1.0, "停止置位即醒"
        assert len(subscription._event.intervals) == 1, "整个空闲期只等了一次"
        assert not stop._wakes
    finally:
        stop.set()
        thread.join(5.0)


# 普通 threading.Event 停止：仍按原轮询间隔复查（兼容），置位后很快返回 False。
def test_hub_wait_with_a_plain_stop_keeps_the_poll_quantum():
    subscription = _counted_subscription(_hub())
    stop = threading.Event()
    result, thread = _wait_in_thread(subscription, 30.0, stop)
    try:
        assert subscription._event.entered.wait(5.0)
        assert subscription._event.intervals[0] <= 2.0, "普通事件只能轮询复查"
        stop.set()
        thread.join(5.0)
        assert result and result[0][0] is False
    finally:
        stop.set()
        thread.join(5.0)


# 停止已置位：不等待、不留订阅；有通知、超时两种出口也都退订。
def test_hub_wait_unsubscribes_on_every_exit():
    hub = _hub()
    stopped = WakeableEvent()
    stopped.set()
    subscription = _counted_subscription(hub)
    assert subscription.wait(30.0, stopped) is False
    assert subscription._event.intervals == [] and not stopped._wakes

    stop = WakeableEvent()
    notified = _counted_subscription(hub, ("t5-2a", "topic"))
    hub.publish(("t5-2a", "topic"), "progress", "req-1", {})
    assert notified.wait(30.0, stop) is True
    assert not stop._wakes, "收到通知返回时已退订"
    assert notified.read()
    assert notified.wait(0.05, stop) is False
    assert not stop._wakes, "超时返回时已退订"


# 生产停止来源都可订阅唤醒：流票据、维护车道、宿主停机事件；置位时唤醒订阅方。
def test_production_stop_sources_are_wakeable():
    ticket = StreamTicket(pool=None, owner_key=("t5-2a", "owner"))
    lanes = gateway_loops._DispatcherMaintenanceLanes(SimpleNamespace())
    host = gateway_process._GatewayHostStop()
    for stop in (ticket.stop_event, lanes._stop, host):
        woken = threading.Event()
        stop.subscribe_wake(woken.set)
        stop.set()
        assert woken.is_set(), type(stop).__name__


# 事件中心模式的派发循环：空闲时一次等满回退周期（30 s），宿主停机即退出。
def test_hub_dispatch_loop_waits_the_whole_fallback_and_stops_promptly(monkeypatch):
    hub = _hub(fallback=30.0)
    views = []

    def signal(topic):
        view = SignalView(_counted_subscription(hub, topic))
        views.append(view)
        return view

    monkeypatch.setattr(hub, "signal", signal)
    monkeypatch.setattr(request_event_hub, "hub_for_paths", lambda paths: hub)
    monkeypatch.setattr(gateway_loops, "_guarded_dispatch_tick", lambda dispatcher: 10.0)
    dispatcher = SimpleNamespace(paths=object(), _scan_gate=None,
                                 backoff=SimpleNamespace(consecutive_failures=0))
    stop = gateway_process._GatewayHostStop()
    thread = threading.Thread(target=gateway_loops._run_request_dispatch, args=(dispatcher, stop), daemon=True)
    thread.start()
    try:
        assert _until(lambda: views and views[0]._subscription._event.entered.is_set())
        event = views[0]._subscription._event
        assert event.intervals[0] > 20.0, "空闲时一次等满回退周期，不按 20 ms 轮询停机"
        stopped_at = time.monotonic()
        stop.begin(cancel_active=False)
        thread.join(5.0)
        assert not thread.is_alive() and time.monotonic() - stopped_at < 1.0
        assert len(event.intervals) == 1
    finally:
        stop.set()
        thread.join(5.0)


# 函数用途: 有界等待某个条件成立。
def _until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True
