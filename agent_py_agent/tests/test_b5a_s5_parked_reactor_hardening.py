"""B5A-S5：停泊 reactor 的补查周期、订阅保留期、关闭次序与 select 出错恢复。

- T5A-02：有存活订阅的来源按事件中心的兜底轮询间隔补查（显式值生效，0 仍是原 2 秒周期）。
- T5A-24：最后一条停泊连接离开后，订阅在保留期满时关闭，不靠之后别的唤醒。
- T5A-10：close() 等 reactor 退出之后才关闭领到的客户端连接（reactor 还在 recv/注销时关 FD，号可能被复用）。
- T5A-18：select 偶发出错有界重试，停泊表照常接入与恢复；持续出错才按原路径关闭并让线程异常上报；
  select 后端（原生 Windows）的停泊容量封顶于一次 select 能等的套接字数，超出即前置拒绝。
"""
from __future__ import annotations

import errno
import selectors
import threading
import time
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import http_lanes
from agent_py_agent.agent.gateway_parts.request_event_hub import RequestEventHub
from agent_py_agent.tests.test_s5_4_parked_reactor import (  # noqa: F401 - harness 是夹具
    _WAIT_SECONDS,
    _admitted,
    _Box,
    _Calls,
    _hub,
    _pair,
    _park,
    _response,
    _until,
    harness,
)

# 显式兜底轮询间隔（秒）：远短于停泊补查的默认 2 秒周期。
_FAST_FALLBACK_SECONDS = 0.5
# 调度与线程切换的余量（秒）。
_SLACK_SECONDS = 0.3
# 订阅保留期（秒）：长于提示合并带来的几次收尾唤醒，短到用例不必久等。
_SHORT_LINGER_SECONDS = 0.5
# reactor 处理自唤醒时故意多停的秒数，让 close() 一定赶在它退出之前走到关连接那一步。
_SLOW_EXIT_SECONDS = 0.3


# 类用途: 可注入 select 错误的 selector：failures 大于 0 时每次 select 抛一次 ENOMEM 并减一。
class _FlakySelector(selectors.DefaultSelector):
    failures = 0

    def select(self, timeout=None):
        if type(self).failures > 0:
            type(self).failures -= 1
            raise OSError(errno.ENOMEM, "fixture: transient select failure")
        return super().select(timeout)


def test_hinted_sources_recheck_on_the_hub_fallback_period(harness):  # noqa: F811
    hub = RequestEventHub(ring_events=64, topic_capacity=64, subscribers_per_topic=8, idle_seconds=0,
                          fallback_poll_seconds=_FAST_FALLBACK_SECONDS)
    server, deferred = harness.build()
    box, calls = _Box(), _Calls()
    response = _park(deferred, _response(_pair(harness)[0], box=box, calls=calls, hub=hub))
    _until(lambda: _admitted(deferred, response) and calls.count() >= 3)
    times = [row[1] for row in calls.snapshot()][1:]
    # 撤修复：周期仍是 2 秒，相邻两次计划补查相隔约 2 秒。
    assert all(later - earlier <= _FAST_FALLBACK_SECONDS + _SLACK_SECONDS
               for earlier, later in zip(times, times[1:])), times
    box.value += 1  # 外部写者：没有任何提示。
    written = time.monotonic()
    assert server.resume_event.wait(_WAIT_SECONDS)
    assert server.resumed.snapshot()[0][0] - written <= _FAST_FALLBACK_SECONDS + _SLACK_SECONDS


def test_zero_hub_fallback_keeps_the_original_recheck_period():
    owner = http_lanes._ParkedHubOwner(object(), 0.0, http_lanes._hub_fallback_seconds(_hub()))
    assert owner.period == 0.0
    assert http_lanes._hub_fallback_seconds(SimpleNamespace()) == 0.0
    assert http_lanes._hub_fallback_seconds(SimpleNamespace(fallback_poll_seconds=7)) == 7.0


def test_idle_owner_subscription_closes_when_the_linger_expires(harness, monkeypatch):  # noqa: F811
    monkeypatch.setattr(http_lanes, "PARKED_HUB_LINGER_SECONDS", _SHORT_LINGER_SECONDS)
    hub = _hub()
    server, deferred = harness.build()
    box = _Box()
    response = _park(deferred, _response(_pair(harness)[0], box=box, hub=hub))
    _until(lambda: _admitted(deferred, response) and bool(deferred._hub_owners))
    box.value += 1
    hub.publish(("notice", "owner-a"), "message", "", {})
    assert server.resume_event.wait(_WAIT_SECONDS)
    left = time.monotonic()
    # 恢复之后再没有连接、截止或补查：只有保留期满本身能叫醒 reactor 关闭订阅。撤修复：订阅一直留着。
    _until(lambda: not deferred._hub_owners)
    assert time.monotonic() - left <= _SHORT_LINGER_SECONDS + 1.0


def test_close_shuts_parked_connections_only_after_the_reactor_exits(harness, monkeypatch):  # noqa: F811
    server, deferred = harness.build()
    response = _park(deferred, _response(_pair(harness)[0]))
    _until(lambda: _admitted(deferred, response))
    reactor = deferred._thread
    drain = deferred._drain_wake

    def slow_drain():
        time.sleep(_SLOW_EXIT_SECONDS)
        drain()

    monkeypatch.setattr(deferred, "_drain_wake", slow_drain)
    alive_at_shutdown = []
    shutdown = server.shutdown_request

    def recording_shutdown(connection):
        alive_at_shutdown.append(reactor.is_alive())
        shutdown(connection)

    monkeypatch.setattr(server, "shutdown_request", recording_shutdown)
    server._closing.set()
    deferred.close()
    # 撤修复：close() 敲门后立刻关连接，reactor 还在处理这次唤醒。
    assert alive_at_shutdown == [False]
    assert response.connection.fileno() < 0 and not reactor.is_alive()


def test_a_transient_select_error_keeps_the_parking_lane_open(harness, monkeypatch):  # noqa: F811
    monkeypatch.setattr(selectors, "DefaultSelector", _FlakySelector)
    server, deferred = harness.build()
    box = _Box()
    first = _park(deferred, _response(_pair(harness)[0], box=box))
    _until(lambda: _admitted(deferred, first))
    monkeypatch.setattr(_FlakySelector, "failures", 3)
    deferred._poke()
    _until(lambda: _FlakySelector.failures == 0)
    box.value += 1
    assert server.resume_event.wait(_WAIT_SECONDS), "出错重试之后已停泊的连接照常恢复"
    second = _park(deferred, _response(_pair(harness)[0], thread="thread-b"))
    _until(lambda: _admitted(deferred, second))
    assert deferred._thread.is_alive() and not deferred._closing


def test_persistent_select_errors_still_close_the_lane_and_report(harness, monkeypatch):  # noqa: F811
    monkeypatch.setattr(selectors, "DefaultSelector", _FlakySelector)
    monkeypatch.setattr(http_lanes, "PARKED_SELECT_RETRY_SECONDS", 0.001)
    reported = []
    monkeypatch.setattr(threading, "excepthook", lambda args: reported.append(args.exc_type))
    server, deferred = harness.build()
    response = _park(deferred, _response(_pair(harness)[0]))
    _until(lambda: _admitted(deferred, response))
    monkeypatch.setattr(_FlakySelector, "failures", 10 ** 6)
    deferred._poke()
    deferred._thread.join(_WAIT_SECONDS)
    assert not deferred._thread.is_alive() and deferred._closing
    assert _FlakySelector.failures == 10 ** 6 - http_lanes.PARKED_SELECT_RETRY_MAX_COUNT - 1
    assert reported == [OSError]
    assert server.shut.count(lambda connection: connection is response.connection) == 1
    assert not deferred.reserve(_response(_pair(harness)[0], thread="thread-b"))


def test_select_backend_caps_parked_capacity_with_an_up_front_refusal(harness, monkeypatch):  # noqa: F811
    monkeypatch.setattr(selectors, "DefaultSelector", selectors.SelectSelector)
    _server, deferred = harness.build(outstanding=4096)
    cap = http_lanes.PARKED_SELECT_BACKEND_MAX_COUNT
    assert deferred.capacity == cap and deferred.owner_capacity == cap * 3 // 4
    assert all(deferred.reserve(SimpleNamespace(owner_id=f"owner-{index}", hub=None)) for index in range(cap))
    assert not deferred.reserve(SimpleNamespace(owner_id="one-more", hub=None))
