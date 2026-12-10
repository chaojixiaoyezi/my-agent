"""D-1/D3: conversation claim heartbeats share one deferred-call thread and a durable renew pool instead of one
native thread per model turn."""
from __future__ import annotations

import sys
import threading
import time
from types import SimpleNamespace

from agent_py_agent.agent.concurrency import lease_scheduler
from agent_py_agent.agent.conversation.run_claim import ConversationRunClaimHeartbeat

# 同时持有车道的回合数（每回合一只心跳）。
HEARTBEATS = 12
# 依次起停的批数，覆盖续租池空闲后重新启动的生命周期。
ROUNDS = 4
# 心跳续约间隔（秒）。
INTERVAL_SECONDS = 0.05
# 每只心跳在被停之前至少续约的次数。
RENEWS_BEFORE_STOP = 2
# 等待续约/退出的上限（秒）。
WAIT_SECONDS = 3.0


# 类用途: 记录每个 claim 的续约次数；可让续约返回 None、抛错或阻塞到放行。
class _Claims:
    def __init__(self, result=lambda payload: {"claim_id": payload["claim_id"]}) -> None:
        self.result, self.calls, self.lock = result, [], threading.Lock()

    # 函数用途: 记录一次续约并按设定返回。
    def renew(self, payload: dict):
        with self.lock:
            self.calls.append(dict(payload))
        return self.result(payload)

    # 函数用途: 某个 claim 已续约的次数。
    def count(self, claim_id: str) -> int:
        with self.lock:
            return sum(1 for call in self.calls if call["claim_id"] == claim_id)


# 函数用途: 建一只心跳（不启动）。
def _heartbeat(claims: _Claims, claim_id: str) -> ConversationRunClaimHeartbeat:
    return ConversationRunClaimHeartbeat(
        {"store": SimpleNamespace(claims=claims), "thread_id": f"thread-{claim_id}", "claim_id": claim_id,
         "lease_seconds": 30, "interval_seconds": INTERVAL_SECONDS}
    )


# 函数用途: 等到条件成立或超时。
def _wait_until(predicate) -> bool:
    deadline = time.monotonic() + WAIT_SECONDS
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# 函数用途: 反复起停多批心跳，一条共享调度线程投递到有界续约池。
def test_heartbeat_lifecycles_do_not_start_a_thread_each(monkeypatch):
    lifecycle_thread = threading.current_thread()
    starts = []
    renewal_workers = []
    original_start = threading.Thread.start

    def counting_start(self):
        if threading.current_thread() is lifecycle_thread:
            starts.append(self.name)
        return original_start(self)

    def renew(payload):
        # 空池可回收并重建工位；真实续约期间的在役工位才受并发上限约束。
        renewal_workers.append(lease_scheduler.renewal_executor_snapshot()["workers"])
        return {"claim_id": payload["claim_id"]}

    monkeypatch.setattr(threading.Thread, "start", counting_start)
    claims = _Claims(renew)
    for round_index in range(ROUNDS):
        batch = [_heartbeat(claims, f"r{round_index}-{index}") for index in range(HEARTBEATS)]
        for heartbeat in batch:
            heartbeat.start()
        try:
            assert _wait_until(lambda: all(claims.count(h.claim_id) >= RENEWS_BEFORE_STOP for h in batch))
        finally:
            for heartbeat in batch:
                heartbeat.stop()
        assert not any(heartbeat.is_alive() for heartbeat in batch)
    assert len(starts) <= 1, starts
    assert 1 <= min(renewal_workers) <= max(renewal_workers) <= lease_scheduler.LEASE_RENEW_WORKER_COUNT < HEARTBEATS


# 函数用途: 续约按间隔反复进行且带原字段；stop 返回后不再续约，is_alive 变 False。
def test_renew_cadence_and_stop_fence():
    claims = _Claims()
    heartbeat = _heartbeat(claims, "cadence")
    heartbeat.start()
    try:
        assert _wait_until(lambda: claims.count("cadence") >= 3)
    finally:
        heartbeat.stop()
    renewed = claims.count("cadence")
    assert not heartbeat.is_alive()
    time.sleep(INTERVAL_SECONDS * 4)
    assert claims.count("cadence") == renewed, "stop 之后不得再续约"
    first = claims.calls[0]
    assert first["thread_id"] == "thread-cadence" and first["lease_seconds"] == 30 and "now" in first


# 函数用途: stop 等在途续约写完才返回（调用方随后 finish 租约，不能被迟到的续约覆盖）。
def test_stop_waits_for_the_in_flight_renew():
    entered, release = threading.Event(), threading.Event()

    def blocking(payload):
        entered.set()
        release.wait(WAIT_SECONDS)
        return payload

    heartbeat = _heartbeat(_Claims(blocking), "in-flight")
    heartbeat.start()
    assert entered.wait(WAIT_SECONDS)
    stopper = threading.Thread(target=heartbeat.stop, daemon=True)
    stopper.start()
    stopper.join(INTERVAL_SECONDS * 4)
    assert stopper.is_alive(), "续约未写完时 stop 不能返回"
    release.set()
    stopper.join(WAIT_SECONDS)
    assert not stopper.is_alive() and not heartbeat.is_alive()


# 函数用途: 续约返回 None 或抛错都让心跳自行结束，不经 excepthook 抛出原始异常。
def test_lost_or_failing_renew_ends_the_heartbeat_quietly(monkeypatch):
    hooked = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: hooked.append(args))
    monkeypatch.setattr(threading, "excepthook", lambda args: hooked.append(args))

    def failing(_payload):
        raise RuntimeError("renew failed")

    for name, claims in (("lost", _Claims(lambda _payload: None)), ("failing", _Claims(failing))):
        heartbeat = _heartbeat(claims, name)
        heartbeat.start()
        heartbeat.join(WAIT_SECONDS)
        assert not heartbeat.is_alive() and claims.count(name) == 1
        heartbeat.stop()
    assert hooked == []


# LLM: 续约线程在重排程中途被挂起（CI 负载下的抢占）时，另一线程读 is_alive() 必须仍为真；只挂住新等待的构造，不替换心跳逻辑。
# 函数用途: 守住重排程期间 is_alive() 无 _pending=None 空窗。
def test_is_alive_stays_true_while_a_renewal_rearms_the_timer(monkeypatch):
    from types import SimpleNamespace

    import agent_py_agent.agent.conversation.run_claim as run_claim_mod

    entered, release = threading.Event(), threading.Event()
    real_deferred = run_claim_mod.daemon_executor.DeferredCall

    def held_deferred_call(*args, **kwargs):
        if threading.current_thread() is not threading.main_thread() and not entered.is_set():
            entered.set()
            release.wait(WAIT_SECONDS)
        return real_deferred(*args, **kwargs)

    monkeypatch.setattr(run_claim_mod, "daemon_executor", SimpleNamespace(
        **{**vars(run_claim_mod.daemon_executor), "DeferredCall": held_deferred_call}))
    claims = _Claims()
    hb = _heartbeat(claims, "rearm")
    hb.start()
    try:
        assert entered.wait(WAIT_SECONDS)
        assert claims.count("rearm") == 1
        assert hb.is_alive()
    finally:
        release.set()
        hb.stop()
    assert not hb.is_alive()


def test_transient_os_error_reschedules_within_ttl_and_stops_after_ttl(monkeypatch):
    from agent_py_agent.agent.concurrency.interrupt import (
        is_interrupted,
        register_interruptible,
    )
    from agent_py_agent.agent.conversation.run_claim import (
        conversation_claim_interrupt_name,
    )

    # 1. Single transient OSError within TTL reschedules next tick and recovers without interrupting.
    calls = 0

    def flaky_renew(req):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("temporary i/o glitch")
        return {"claim_id": req["claim_id"]}

    claims = _Claims(flaky_renew)
    hb = _heartbeat(claims, "flaky-ok")
    hb.start()
    try:
        assert _wait_until(lambda: claims.count("flaky-ok") >= 3)
        assert hb.is_alive()
    finally:
        hb.stop()
    assert not hb.is_alive()

    # 2. Persistent OSError past TTL exits heartbeat and fires conversation-claim:<id> interrupt.
    import agent_py_agent.agent.conversation.run_claim as run_claim_mod

    clock = [100.0]
    monkeypatch.setattr(run_claim_mod, "_monotonic", lambda: clock[0])

    attempt_count = 0

    def always_os_error(_req):
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count >= 2:
            clock[0] += 10.0
        raise OSError("persistent disk i/o failure")

    ready, release = threading.Event(), threading.Event()
    interrupted_flag: list[bool] = []

    def worker():
        with register_interruptible(conversation_claim_interrupt_name("expired-io")):
            ready.set()
            assert _wait_until(is_interrupted)
            interrupted_flag.append(is_interrupted())
            release.wait(WAIT_SECONDS)

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    try:
        assert ready.wait(WAIT_SECONDS)
        hb_fail = ConversationRunClaimHeartbeat(
            {
                "store": SimpleNamespace(claims=_Claims(always_os_error)),
                "thread_id": "thread-expired-io",
                "claim_id": "expired-io",
                "lease_seconds": 2,
                "interval_seconds": INTERVAL_SECONDS,
            }
        )
        hb_fail.start()
        hb_fail.join(WAIT_SECONDS)
        assert not hb_fail.is_alive()
        assert attempt_count >= 2
        assert _wait_until(lambda: interrupted_flag == [True])
    finally:
        release.set()
        thread.join(WAIT_SECONDS)


def test_lost_ownership_fires_claim_interrupt_while_normal_stop_does_not():
    from agent_py_agent.agent.concurrency.interrupt import (
        is_interrupted,
        register_interruptible,
    )
    from agent_py_agent.agent.conversation.run_claim import (
        conversation_claim_interrupt_name,
    )

    ready, release = threading.Event(), threading.Event()
    observed: list[bool] = []

    def worker():
        with register_interruptible(conversation_claim_interrupt_name("lost-owner")):
            ready.set()
            assert _wait_until(is_interrupted)
            observed.append(is_interrupted())
            release.wait(WAIT_SECONDS)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    try:
        assert ready.wait(WAIT_SECONDS)
        hb = _heartbeat(_Claims(lambda _req: None), "lost-owner")
        hb.start()
        hb.join(WAIT_SECONDS)
        assert not hb.is_alive()
        assert _wait_until(lambda: observed == [True])
    finally:
        release.set()
        t.join(WAIT_SECONDS)

    # Normal stop() with healthy renewals must NOT fire the claim interrupt.
    stop_ready, stop_release = threading.Event(), threading.Event()
    stop_interrupted: list[bool] = []

    def healthy_worker():
        with register_interruptible(conversation_claim_interrupt_name("healthy-stop")):
            stop_ready.set()
            stop_release.wait(WAIT_SECONDS)
            stop_interrupted.append(is_interrupted())

    healthy_t = threading.Thread(target=healthy_worker, daemon=True)
    healthy_t.start()
    try:
        assert stop_ready.wait(WAIT_SECONDS)
        healthy_hb = _heartbeat(_Claims(), "healthy-stop")
        healthy_hb.start()
        assert _wait_until(lambda: healthy_hb._pending is not None)
        healthy_hb.stop()
        assert not healthy_hb.is_alive()
    finally:
        stop_release.set()
        healthy_t.join(WAIT_SECONDS)
    assert stop_interrupted == [False]
