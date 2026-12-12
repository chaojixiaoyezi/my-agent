from __future__ import annotations

import threading
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.backends import bounded_call as bounded


# LLM: 故障只保真实Thread在原run返回后的尾部；最终join实际线程并沿原_CALLS回收，不修改退出观察。
# 函数用途: 制造有结果但仍未物理退出的原调用，保存其原error/Call供来源正反例核对。
@contextmanager
def held_call(monkeypatch, *, operation=lambda: "actual-result", key="origin-call"):
    tail, release = threading.Event(), threading.Event()
    original_run = threading.Thread.run
    seen = {}

    def run(worker):
        result = original_run(worker)
        if worker.name.startswith("bounded-call:") and not seen:
            seen["worker"] = worker
            tail.set()
            assert release.wait(5)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "run", run)
        try:
            with pytest.raises(bounded.BoundedCallExitUnconfirmedError) as caught:
                bounded.call_with_deadline(operation, deadline=time.monotonic() + 0.45,
                                           resource_key=key, wait_for_exit=True)
            assert tail.is_set() and seen["worker"].is_alive()
            call = next(c for c in bounded.bounded_call_drain_snapshot() if c.call_id == caught.value.call_id)
            yield caught.value, call
        finally:
            release.set()
            worker = seen.get("worker")
            if worker is not None:
                worker.join(2)
                assert not worker.is_alive()
            with bounded._CALL_LOCK:
                bounded._reap_calls_locked()
