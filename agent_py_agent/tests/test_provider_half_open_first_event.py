"""LLM: 半开探针在首个有效流事件即放行（2026-11-27 60 路压测 P1-7 / R8）。

现场形态：max_tokens 50k、单次生成最长 32 分钟；一次瞬态失败后，探针要等整条生成结束才清 probing，
同端点其它新调用一直拿 ProviderRetryBlocked(wait=0)。

规则：
- 探针收到首个有效事件即关闭熔断并唤醒排队者，探针余下的生成按普通票据继续，真失败照常计入熔断，
  且从放行前的失败连击数继续加倍（只发一段就断流的线路不会被打回首级窗口），整条成功才清零；
- 非探针或代次已过期的票据不改状态；
- 流读取只在首个 data 上调用一次放行回调。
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
    probe, wait, _ = gate.reserve("route")
    assert probe is not None and probe.probe and wait == 0
    blocked, wait, change = gate.reserve("route")
    assert blocked is None and wait == 0 and change is not None
    with change.subscribe() as waiter:
        confirmed = gate.confirm_probe(probe)
        assert waiter.done()
    assert confirmed is not None and not confirmed.probe
    peer, wait, change = gate.reserve("route")
    assert peer is not None and not peer.probe and wait == 0 and change is None
    gate.finish(peer, outcome="success")
    # 探针余下的生成真失败：仍按普通失败打开熔断。
    assert gate.finish(confirmed, outcome="failed") > 0
    assert gate.reserve("route")[0] is None


# LLM: 提前放行不能把“只发一段就断流”的线路的退避打回首级：探针放行后仍失败时从原连击数继续加倍；
#   放行后整条成功才清零，之后的新失败从首级开始。
# 函数用途: 验证首个事件放行后的失败沿用原退避级别、整条成功清掉暂存连击数。
def test_confirmed_probe_failure_keeps_escalating_and_full_success_clears_the_streak():
    gate, clock = _opened_then_expired("route")
    base = pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    probe, _, _ = gate.reserve("route")
    confirmed = gate.confirm_probe(probe)
    assert confirmed.confirmed
    # 第 2 次失败：窗口 = 基数 × 2（抖动系数固定为 1.0）。
    assert gate.finish(confirmed, outcome="failed") == base * 2
    clock.now += 10 * base * 2
    probe, _, _ = gate.reserve("route")
    confirmed = gate.confirm_probe(probe)
    gate.finish(confirmed, outcome="success")
    normal, _, _ = gate.reserve("route")
    assert normal is not None and not normal.probe
    # 整条成功后连击清零：新失败从首级窗口开始。
    assert gate.finish(normal, outcome="failed") == base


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
