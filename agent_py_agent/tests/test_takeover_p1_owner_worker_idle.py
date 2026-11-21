"""验证后台 owner 工位只在原任务完成后退役，仍能独立服务下一批。"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.cli import gateway_loops


def _verify_independent_idle_retirement(submit, prefix):
    entered = threading.Barrier(3)
    release = {key: threading.Event() for key in ("first", "second")}
    threads = {}
    worker_lock = threading.Lock()

    def work(key):
        with worker_lock:
            threads[key] = threading.current_thread()
        entered.wait(15)
        assert release[key].wait(40)
        return key

    first = submit(work, "first")
    second = submit(work, "second")
    try:
        entered.wait(15)
        assert threads["first"] is not threads["second"]
        assert all(thread.name.startswith(prefix) for thread in threads.values())
        release["second"].set()
        assert second.result(timeout=10) == "second"
        threads["second"].join(timeout=5)
        assert not threads["second"].is_alive()
        assert threads["first"].is_alive() and not first.done()

        release["first"].set()
        assert first.result(timeout=10) == "first"
        threads["first"].join(timeout=5)
        assert not threads["first"].is_alive()

        future = submit(lambda _: threading.current_thread(), "next")
        replacement = future.result(timeout=10)
        assert replacement.name.startswith(prefix) and replacement not in threads.values()
        replacement.join(timeout=5)
        assert not replacement.is_alive()
    finally:
        for signal in release.values():
            signal.set()


def test_completed_owner_warmup_retires_while_a_peer_remains_active():
    supervisor = object.__new__(gateway_loops._BackgroundMainSupervisor)
    supervisor._shutdown_control = BackgroundShutdown()
    executor = supervisor._get_owner_warmup_executor()

    def submit(work, key):
        target = SimpleNamespace(get=lambda owner, **_: work(owner))
        return executor.submit(supervisor._warm_owner, target, key, False)

    try:
        _verify_independent_idle_retirement(submit, "owner-warmup")
    finally:
        executor.shutdown(wait=True)


def test_completed_orphan_sweep_retires_while_a_peer_remains_active(monkeypatch):
    reconciler = object.__new__(gateway_loops._GatewayOrphanReconciler)
    reconciler._coordinator_requests = False
    reconciler._owner_worker_limit = 2
    reconciler._owner_next_at = {}
    reconciler.interval = 60.0
    stop = threading.Event()

    def exercise(stop_event, tick, site):
        assert stop_event is stop
        assert tick == reconciler._async_tick
        assert site.worker_id == "orphan-reconcile"

        def submit(work, key):
            owner = SimpleNamespace(provider="local", owner_kind="user", owner_id=key, work=work)
            return reconciler._owner_executor.submit(reconciler._sweep_owner, owner, key)

        _verify_independent_idle_retirement(submit, "orphan-owner")

    monkeypatch.setattr(gateway_loops, "_run_loop_with_backoff", exercise)
    monkeypatch.setattr(reconciler, "_ensure_owner_pool", lambda: SimpleNamespace(get=lambda owner, **_: owner))
    monkeypatch.setattr(reconciler, "_ensure_managed_owner_pool", lambda: None)
    monkeypatch.setattr(reconciler, "_sweep", lambda owner, label: owner.work(label))
    reconciler.run(stop)
