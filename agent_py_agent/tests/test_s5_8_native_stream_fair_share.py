"""S5-8（D-9）：原生流池（SSE/NDJSON）在竞争下的 owner 公平份额。

真实 BusinessStreamPool，按 http_service 组合根的方式构造：max_streams = gateway_native_stream_max，
per_owner_max = gateway_user_inflight_limit。两键都在 auto 下限（128/128）、或显式 user_inflight >= stream_max 时，
旧实现里单个 owner 可占满整个流池，别的 owner 只能拿到 None（路由答 503 GATEWAY_STREAM_BUSY）。D-9 之后无竞争时至多
借到 75%，有饥饿 owner 时已达保障份额的 owner 不再新开流；已在输出的流从不被停。
"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.gateway_parts.business_stream_pool import BusinessStreamPool

# 流池容量：75% 借用上限 = 6。
_STREAMS = 8


def _owner(name):
    return (name, f"/owners/{name}")


@pytest.fixture
def pool():
    result = BusinessStreamPool(max_streams=_STREAMS, per_owner_max=_STREAMS, write_timeout_seconds=0.5)
    result.start()
    yield result
    result.close()


def test_one_owner_cannot_take_the_whole_stream_budget(pool):
    held = []
    while len(held) <= _STREAMS and (ticket := pool.reserve(_owner("A"))) is not None:
        held.append(ticket)
    assert len(held) == 6, f"单个 owner 拿到 {len(held)}/{_STREAMS} 条流"
    newcomer = pool.reserve(_owner("B"))
    assert newcomer is not None
    for ticket in (*held, newcomer):
        ticket.release()
    assert pool.active_count == 0


def test_tiny_pools_keep_their_per_owner_limit():
    # 2~3 条的小池 75% 向上取整仍是整池：同一 owner 断线重连时旧流尚未归还，第二条照旧放行。
    tiny = BusinessStreamPool(max_streams=2, per_owner_max=2, write_timeout_seconds=0.5)
    tiny.start()
    try:
        first, second = tiny.reserve(_owner("A")), tiny.reserve(_owner("A"))
        assert first is not None and second is not None
        first.release()
        second.release()
    finally:
        tiny.close()


@pytest.mark.parametrize("starving", [1, 3])
def test_heavy_owner_yields_streams_to_refused_owners_as_its_streams_end(pool, starving):
    heavy = [pool.reserve(_owner("A")) for _ in range(6)]
    light = [pool.reserve(_owner("B")) for _ in range(2)]
    assert all(heavy) and all(light) and pool.active_count == _STREAMS
    others = [f"S{index}" for index in range(starving)]
    assert all(pool.reserve(_owner(owner)) is None for owner in others)
    # A 的 6 条流依次结束；A 每次都比被拒的 owner 先重开，被拒的 owner 随后各重试一次。
    rounds, granted, reopened = [], {}, []
    for ticket in heavy:
        ticket.release()
        again = pool.reserve(_owner("A"))
        row = [("A", again is not None)]
        if again is not None:
            reopened.append(again)
        for owner in others:
            if owner not in granted:
                retry = pool.reserve(_owner(owner))
                row.append((owner, retry is not None))
                if retry is not None:
                    granted[owner] = retry
        rounds.append(row)
    assert set(granted) == set(others), f"A 的流全部轮换一遍后仍开不了流的 owner：{set(others) - set(granted)}；{rounds}"
    assert [row[0][1] for row in rounds] == [False] * starving + [True] * (6 - starving)
    # 只限新准入：B 与各 owner 已拿到的流从未被停止，池仍满。
    survivors = [*light, *granted.values(), *reopened]
    assert not any(ticket.stop_event.is_set() for ticket in survivors)
    assert pool.active_count == _STREAMS
    for ticket in survivors:
        ticket.release()
    assert pool.active_count == 0
