from __future__ import annotations

import http.client
import json
import time
from concurrent.futures import ThreadPoolExecutor

from scripts.bench.gateway_heap_rate import PacingSSE, Windows, foreground_receipt, response_delay


def test_work_pending_needs_explicit_foreground_ended_and_never_counts_as_done():
    assert foreground_receipt(200, {"status": "work_pending"}, "checked") is None
    for flags in ({"foreground_ended": True}, {"foreground_ended": 1, "work_pending": True}):
        assert (
            foreground_receipt(200, {"status": "work_pending", "foreground_work": flags}, "checked") is None
        )
    payload = {
        "status": "work_pending",
        "foreground_work": {"foreground_ended": True, "work_pending": True},
        "text": "checked",
    }
    ended = foreground_receipt(200, payload, "checked")
    assert not foreground_receipt(
        200, {"status": "done", "response": "bench 1/10"}, "bench 1/1"
    ).reply_matches
    assert ended.outcome == "foreground_ended_background_pending" and not ended.reply_matches
    assert foreground_receipt(202, payload, "checked") is None
    assert foreground_receipt(200, {"status": "done", "response": "checked"}, "checked").reply_matches


def test_rate_replenishes_from_acknowledged_end_without_retrying_rejected_id():
    w = Windows(2)
    assert w.next_order(0.0, 0.0, 0.12) == (0, 0)
    assert w.next_order(0.11, 0.0, 0.12) is None
    w.admitted(0, 0, 503, {"error_code": "GATEWAY_INBOX_SATURATED"})
    assert w.next_order(0.12, 0.0, 0.12) == (0, 1)
    w.admitted(0, 1, 202, {"status": "queued", "request_id": "fixture-old"})
    w.observe(1, 200, {"status": "work_pending"}, "fixture")
    assert w.next_order(1, 0, 0.12) is None
    w.observe(
        1,
        200,
        {"status": "work_pending", "foreground_work": {"work_pending": True, "foreground_ended": True}},
        "fixture",
    )
    assert w.next_order(1, 0, 0.12) == (1, 1)
    assert w.next_order(1, 0, 0.12) == (1, 0)
    assert w.closes == {"foreground_ended_background_pending": 1}
    assert w.deferred == {"fixture-old": "0/1"}
    states, n = w.verify_deferred(lambda _rid: (200, {"status": "done", "answer": "fixture 0/1"}), "fixture")
    assert (states, n) == ({"200:done": 1}, 1)


def test_paced_fragmented_sse_fixtures_overlap_not_one_serial_delay():
    def prepare(_request):
        delta = {"content": "ordinary bench fixture demonstrates ordinary fragmented frames " * 2}
        return {}, delta, "stop"

    def call(slot):
        packet = json.dumps({"stream": True, "input": slot}).encode()
        c = http.client.HTTPConnection("127.0.0.1", p.server_port, timeout=10)
        try:
            t = time.monotonic()
            c.request("POST", "/v1/chat/completions", packet)
            reply = c.getresponse()
            first = reply.readline()
            rest = reply.read()
            took = time.monotonic() - t
            return took, first, rest, response_delay(packet)
        finally:
            c.close()

    p = PacingSSE(prepare)
    try:
        with ThreadPoolExecutor(max_workers=4) as executor:
            outcomes = list(executor.map(call, range(4)))
        assert p.counts["sse_finished"] == 4
        assert p.peak_active == 4
        for t, first, rest, expected in outcomes:
            assert t >= expected - 0.05
            assert first.startswith(b"data:") and rest.count(b"data: ") >= 3 and b"data: [DONE]" in rest
    finally:
        p.stop()
