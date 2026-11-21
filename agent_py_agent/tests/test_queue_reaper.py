"""审计 #5 修复真测:崩溃 worker 的租约回收 + 心跳抗瞬时 DB 错误。

真起队列/reaper 线程:worker 领了消息却不再心跳(模拟崩在多步 turn 中途)→ reaper 周期 recover_stale
把它退回 pending、整条 lane 解封。短暂心跳错误允许在已确认期限内恢复，
持续错误超过安全期限时旧代失权。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import queue_worker
from agent_py_agent.agent.ingress_queue import ClaimedMessage, IngressQueue, QueueConfig
from agent_py_agent.agent.queue_worker import (
    DeliveryContext,
    LostDeliveryLease,
    StaleReaper,
    _Heartbeat,
)
from agent_py_agent.agent.storage_backend import StorageBackend


def _queue(tmp_path) -> IngressQueue:
    q = IngressQueue(StorageBackend.for_path(tmp_path / "q.db"), QueueConfig(lane_cap=50))
    q.ensure_schema()
    return q


def test_recover_stale_reclaims_and_frees_lane(tmp_path) -> None:
    q = _queue(tmp_path)
    q.enqueue("e1", "laneX", {"n": 1})
    q.enqueue("e2", "laneX", {"n": 2})  # 同 lane
    assert q.claim(lease_seconds=0) is not None  # 领 e1,lease≈now,laneX 占用
    assert q.claim(lease_seconds=120) is None  # 同 lane 串行 → e2 暂不可领(worker 崩则永久卡这)
    time.sleep(0.02)  # 让当前时间越过 lease_until
    assert q.recover_stale() >= 1  # 过期租约退回 pending
    assert q.claim(lease_seconds=120) is not None  # lane 解封,可继续领


def test_reaper_thread_reclaims_crashed_worker_message(tmp_path) -> None:
    q = _queue(tmp_path)
    q.enqueue("e1", "L", {"n": 1})
    assert q.claim(lease_seconds=0) is not None  # worker 领了却不心跳(模拟崩溃)
    assert q.stats().get("claimed") == 1
    reaper = StaleReaper(q, interval=0.05)
    reaper.start()
    try:
        end = time.monotonic() + 3.0
        while q.stats().get("pending", 0) < 1 and time.monotonic() < end:
            time.sleep(0.05)
    finally:
        reaper.stop()
    assert q.stats().get("pending") == 1  # reaper 真把崩溃 worker 的消息回收成 pending
    assert q.stats().get("claimed", 0) == 0


class _FlakyQueue:
    def __init__(self, errors: int) -> None:
        self.calls = 0
        self.errors = errors

    def heartbeat(self, token: str, lease_seconds: int = 0) -> bool:
        self.calls += 1
        if self.calls <= self.errors:
            raise RuntimeError("transient db blip")
        return True


def _run_pulses(monkeypatch, *, errors, ticks):
    clock = 0.0
    scheduled = iter(ticks)

    def wait(_interval):
        nonlocal clock
        tick = next(scheduled, None)
        if tick is None:
            return True
        clock = tick
        return False

    monkeypatch.setattr(queue_worker, 'time', SimpleNamespace(monotonic=lambda: clock))
    queue = _FlakyQueue(errors)
    delivery = DeliveryContext(ClaimedMessage(1, 'lane', {}, 'tok', 1), 1.8)
    heartbeat = _Heartbeat(queue, delivery, 2)
    heartbeat._stop_event = SimpleNamespace(wait=wait)
    heartbeat.run()
    return queue, delivery


def test_heartbeat_survives_transient_db_error(monkeypatch) -> None:
    queue, delivery = _run_pulses(monkeypatch, errors=1, ticks=(0.6, 1.2))
    assert queue.calls == 2
    assert delivery.is_active()
    assert delivery.safe_until_monotonic == pytest.approx(3.0)


def test_heartbeat_persistent_errors_revoke_at_last_confirmed_expiry(monkeypatch) -> None:
    queue, delivery = _run_pulses(monkeypatch, errors=2, ticks=(0.6, 1.2, 1.8))
    assert queue.calls == 2
    assert delivery.safe_until_monotonic == pytest.approx(1.8)
    with pytest.raises(LostDeliveryLease):
        delivery.require_active()
