"""配对的输入等待时间按逻辑工作单对齐；工作路径、生成的请求 ID 不进入分配。"""

from __future__ import annotations

import sys

from scripts.bench import gateway_heap_rate, live_gateway_heap_soak


def test_equal_logical_work_gets_equal_wait_despite_wire_paths_and_ids():
    def wire(key, root, nonce, stages=0):
        messages = [
            {"role": "system", "content": root},
            {"role": "user", "content": key + " read the synthetic note in " + root},
        ]
        for _ in range(stages):
            messages.extend((
                {"role": "assistant", "content": "", "tool_calls": [{"id": nonce}]},
                {"role": "tool", "content": root, "tool_call_id": nonce},
            ))
        return {"stream": True, "messages": messages}

    for marker in ("heap743-work=3/8;", "heap743-child=4/2/1;"):
        for n in range(4):
            left = wire(marker, "/left", "alpha", n)
            right = wire(marker, "/right", "beta", n)
            assert gateway_heap_rate.matched_delay(759, left) == gateway_heap_rate.matched_delay(759, right)
    waits = {gateway_heap_rate.matched_delay(759, wire(f"heap743-work=0/{i};", "/tmp", "x"))
             for i in range(50)}
    assert waits == {1 + i / 4 for i in range(9)}


def test_pair_observation_keeps_normal_gateway_thread_dispatch():
    import threading

    old = threading.Thread.start
    rows = live_gateway_heap_soak.pair_observation()
    assert rows["gil_enabled"] is bool(sys._is_gil_enabled())
    assert rows["sample_monotonic_s"] > 0
    assert rows["dispatch_uses_test_thread_seam"] is False
    assert threading.Thread.start is old
