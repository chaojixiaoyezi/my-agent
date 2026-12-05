"""LLM: 去掉跨会话共享半开单探针阻塞后的行为验证：

规则：
- 任意调用收到首个流事件或失败后，都不会阻塞同端点其余并发会话；
- `confirm_probe` 与 `provider_first_event_callback` 保持幂等安全兼容接口；
- 单请求独立退避（`independent_delay`）按该请求自身失败连击递增，不受其它会话成功/失败干扰。
"""

from __future__ import annotations

from contextlib import closing
from threading import Event

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends import provider_backoff as pb
from agent_py_agent.tests.test_hc65_provider_episodes_and_streams import _headers, _loopback_stream


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


# 函数用途: 让线路 key 失败一次并走过关闭窗口，返回 (闸门, 时钟)。
def _opened_then_expired(key):
    clock = _Clock()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    first, _ = gate.acquire(key)
    gate.finish(first, outcome="failed")
    clock.now += 10 * pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    return gate, clock


def test_confirmed_probe_releases_peers_and_still_counts_a_later_failure():
    gate, _ = _opened_then_expired("route")
    first, wait, change = gate.reserve("route")
    assert first is not None and not first.probe and wait == 0 and change is None
    peer, peer_wait, peer_change = gate.reserve("route")
    assert peer is not None and not peer.probe and peer_wait == 0 and peer_change is None
    confirmed = gate.confirm_probe(first)
    assert confirmed is first
    gate.finish(peer, outcome="success")
    assert gate.finish(confirmed, outcome="failed") == 0.0
    assert gate.finish(confirmed, outcome="failed", minimum_delay=7.0) == 7.0
    after, after_wait, _ = gate.reserve("route")
    assert after is not None and after_wait == 0


def test_confirmed_probe_failure_keeps_escalating_and_full_success_clears_the_streak():
    gate, _ = _opened_then_expired("route")
    base = pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    # 单请求自己的失败计数独立指数退避，成功回调后重置自身计数，不干扰同端点其他请求。
    assert gate.independent_delay(1, base_delay=base, jitter_ratio=0.0) == base
    assert gate.independent_delay(2, base_delay=base, jitter_ratio=0.0) == base * 2
    assert gate.independent_delay(3, base_delay=base, jitter_ratio=0.0) == base * 4
    with pb.provider_retry_scope(slot_release=False) as scope:
        identity = scope.begin_call()
        scope.note_failure()
        scope.note_failure()
        assert scope.failure_count == 2
        scope.note_success(*identity)
        assert scope.failure_count == 0
        scope.note_failure()
        assert scope.failure_count == 1


def test_non_probe_and_settled_probe_are_left_unchanged():
    gate, _ = _opened_then_expired("route")
    probe, _, _ = gate.reserve("route")
    gate.finish(probe, outcome="success")
    assert gate.confirm_probe(probe) is probe
    normal, _, _ = gate.reserve("route")
    assert normal is not None and not normal.probe
    assert gate.confirm_probe(normal) is normal
    assert gate.confirm_probe(None) is None
    gate.finish(normal, outcome="success")


def test_stream_probe_releases_the_route_on_first_event_while_generation_continues(monkeypatch):
    released = Event()

    def serve(handler):
        _headers(handler)
        handler.wfile.write(b'data: {"delta":"x"}\n\n')
        handler.wfile.flush()
        released.wait(5)

    with _loopback_stream(serve) as request:
        key = pb.provider_backoff_digest((pb.provider_endpoint_key(request.url), request.backoff_profile,
                                          "" if request.backoff_profile else request.api_key))
        gate, _ = _opened_then_expired(key)
        monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
        try:
            with pb.provider_retry_scope(slot_release=True):
                with closing(gateway.post_stream_iter(request)) as stream:
                    assert next(stream) == '{"delta":"x"}'
                    # 探针的生成仍在进行（服务端挂住连接），同线路新调用已可领到票据。
                    peer, wait, change = gate.reserve(key)
                    assert peer is not None and not peer.probe and wait == 0 and change is None
                    gate.finish(peer, outcome="success")
                    released.set()
                    assert list(stream) == []
        finally:
            released.set()


def test_stream_calls_the_first_event_callback_exactly_once(monkeypatch):
    calls = []
    monkeypatch.setattr(gateway, "provider_first_event_callback", lambda: lambda: calls.append(1))

    def serve(handler):
        _headers(handler)
        for index in range(3):
            handler.wfile.write(b'data: {"i":%d}\n\n' % index)
        handler.wfile.flush()

    with _loopback_stream(serve) as request:
        assert len(gateway.post_stream(request)) == 3
    assert calls == [1]
