"""LLM: 三方复审 H05/H06 并发回归（3.14t 自由线程下尤其相关）：多线程同时取路由、显式释放或丢弃租约、触发回收，
同时各路由监听线程按空闲周期自查退役。不变量：持有租约期间路由始终在表内且在服务（退役绝不打到持有中的路由）；
全部释放后路由、租约、在途 socket 归零，监听线程全部退出。只用本机回环临时端口，不联网。
"""

from __future__ import annotations

import random
import threading
import time

from agent_py_agent.agent.attempt.egress_broker import EgressBroker
from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy

_WORKERS = 12
# 每个线程的运行时长覆盖至少两个监听线程空闲周期（0.5 s），让周期自查与取路由真实交错。
_RUN_SECONDS = 1.6


def test_concurrent_acquire_release_and_idle_ticks_never_retire_a_held_route():
    broker = EgressBroker()
    policies = [NetworkEgressPolicy("allowlist", allow=(f"h{index}.example.com:443",), source="explicit")
                for index in range(4)]
    violations: list[str] = []
    failures: list[BaseException] = []
    threads_seen: set[threading.Thread] = set()
    barrier = threading.Barrier(_WORKERS)

    def worker(seed: int) -> None:
        rng = random.Random(seed)
        try:
            barrier.wait()
            deadline = time.monotonic() + _RUN_SECONDS
            while time.monotonic() < deadline:
                lease = broker.acquire_route(policies[rng.randrange(len(policies))], owner_id="o-1", kind="tcp")
                with broker._lock:
                    listener = broker._routes.get(lease.route.key)
                    if listener is None or listener.route != lease.route or listener.closing:
                        violations.append(f"held route retired: {lease.route.key}")
                    elif listener.thread is not None:
                        threads_seen.add(listener.thread)
                if rng.random() < 0.2:
                    time.sleep(rng.random() * 0.01)  # 持有一小段时间，跨过其它线程的释放与回收
                if rng.random() < 0.5:
                    lease.release()
                    lease.release()  # 幂等
                del lease  # 未显式释放的由回收（finalize）释放
                if rng.random() < 0.05:
                    broker.reap_idle_routes()
        except BaseException as exc:  # 记录后由主线程断言
            failures.append(exc)

    workers = [threading.Thread(target=worker, args=(seed,)) for seed in range(_WORKERS)]
    try:
        for thread in workers:
            thread.start()
        for thread in workers:
            thread.join(30)
        assert not any(thread.is_alive() for thread in workers)
        assert failures == [] and violations == []
        broker.reap_idle_routes()
        snapshot = broker.snapshot()
        assert (snapshot["routes"], snapshot["route_leases"], snapshot["active_sockets"]) == (0, 0, 0)
        assert snapshot["routes_retired_total"] >= len(policies)
        for thread in threads_seen:
            thread.join(5)
        assert not any(thread.is_alive() for thread in threads_seen)
    finally:
        broker.close()
