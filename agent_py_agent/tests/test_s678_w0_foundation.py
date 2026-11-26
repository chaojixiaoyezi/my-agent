"""S6-S8 Wave 0 共享底座回归测试：容量派生与托管作用域、内存余量信号、健康提供者注册表与子进程准入闸门。"""
from __future__ import annotations

import ast
import contextvars
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import capacity_profile as cp
from agent_py_agent.agent.common import memory_headroom as mh
from agent_py_agent.agent.common import subprocess_admission as sa
from agent_py_agent.agent.gateway_parts import status_health as sh
from agent_py_agent.agent.observability import health_metrics as hm
from agent_py_agent.cli import gateway_process

GIB = 1024 ** 3
MIB = 1024 ** 2
WAIT_TIMEOUT = 10.0


def _start_thread(target, *, args=(), name="w0-test-worker") -> threading.Thread:
    ctx = contextvars.Context()
    thread = threading.Thread(target=ctx.run, args=(target, *args), name=name, daemon=True)
    thread.start()
    return thread


def _join_threads(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.join(WAIT_TIMEOUT)
    assert not any(thread.is_alive() for thread in threads)


@pytest.fixture(autouse=True)
def _clean_w0_state():
    cp.reset_gateway_hosted_for_tests()
    yield
    cp.reset_gateway_hosted_for_tests()


# ---------------------------------------------------------------------------
# 1. capacity_profile: new derived rows, lock-free helpers, hosted scope
# ---------------------------------------------------------------------------


def test_derive_capacity_subprocess_and_cache_budget_bounds():
    # Memory-bound host: 64C but only 4 GiB RAM -> floor(0.4 * 4G / 256M) = 6 < 64.
    mem_bound = cp.derive_capacity(64, 4 * GIB, 262144)
    assert mem_bound["subprocess_concurrency"] == {"value": 6, "bound": "memory"}
    assert mem_bound["cache_total_budget_bytes"] == {
        "value": 4 * GIB * cp.CACHE_MEMORY_BUDGET_PERCENT // 100,
        "bound": "formula",
    }

    # Tiny memory host -> subprocess_concurrency floors at 1, cache budget floors at 64 MiB.
    tiny = cp.derive_capacity(8, 128 * MIB, 262144)
    assert tiny["subprocess_concurrency"] == {"value": 1, "bound": "memory"}
    assert tiny["cache_total_budget_bytes"] == {
        "value": cp.CACHE_TOTAL_BUDGET_MIN_BYTES,
        "bound": "floor",
    }

    # Unreadable/zero memory -> subprocess falls back to cpu, cache budget falls back to floor.
    zero_mem = cp.derive_capacity(12, 0, 262144)
    assert zero_mem["subprocess_concurrency"] == {"value": 12, "bound": "cpu"}
    assert zero_mem["cache_total_budget_bytes"] == {
        "value": cp.CACHE_TOTAL_BUDGET_MIN_BYTES,
        "bound": "floor",
    }

    # Large memory host -> cache budget capped at 2 GiB ceiling, subprocess CPU-bound.
    large = cp.derive_capacity(32, 256 * GIB, 262144)
    assert large["subprocess_concurrency"] == {"value": 32, "bound": "cpu"}
    assert large["cache_total_budget_bytes"] == {
        "value": cp.CACHE_TOTAL_BUDGET_MAX_BYTES,
        "bound": "ceiling",
    }


def test_lock_free_capacity_helpers_with_and_without_profile(monkeypatch):
    class _ForbidLock:
        def __enter__(self):
            raise AssertionError("hot-path helper must be lock-free")

        def __exit__(self, *args):
            return False

    with monkeypatch.context() as mp:
        mp.setattr(cp, "_PROFILE", None)
        mp.setattr(cp, "_LOCK", _ForbidLock())
        mp.setattr(
            cp,
            "derived_at_least",
            lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call derived_at_least")),
        )

        assert cp.derived_cache_budget_bytes(0.2, floor_bytes=16 * MIB, ceiling_bytes=256 * MIB) == 16 * MIB
        assert cp.derived_subprocess_concurrency() == 1
        assert cp.derived_subprocess_concurrency(floor=4) == 4
        assert cp.derived_subprocess_concurrency(floor=0) == 1

        # Active profile with 200 MiB cache budget and 12 subprocess concurrency.
        profile = {
            "derived": {
                "cache_total_budget_bytes": {"value": 200 * MIB, "bound": "formula"},
                "subprocess_concurrency": {"value": 12, "bound": "memory"},
            },
        }
        mp.setattr(cp, "_PROFILE", profile)
        assert cp.derived_cache_budget_bytes(0.2, floor_bytes=16 * MIB, ceiling_bytes=256 * MIB) == 40 * MIB
        assert cp.derived_cache_budget_bytes(0.01, floor_bytes=16 * MIB, ceiling_bytes=256 * MIB) == 16 * MIB
        assert cp.derived_cache_budget_bytes(2.0, floor_bytes=16 * MIB, ceiling_bytes=128 * MIB) == 128 * MIB
        # ceiling < floor clamps cleanly to floor.
        assert cp.derived_cache_budget_bytes(0.5, floor_bytes=64 * MIB, ceiling_bytes=32 * MIB) == 64 * MIB
        assert cp.derived_subprocess_concurrency() == 12
        assert cp.derived_subprocess_concurrency(floor=16) == 16

        # Ignored context treats profile as absent.
        with cp.capacity_profile_ignored():
            assert cp.derived_cache_budget_bytes(0.2, floor_bytes=16 * MIB, ceiling_bytes=256 * MIB) == 16 * MIB
            assert cp.derived_subprocess_concurrency(floor=4) == 4

        # Missing rows in active profile fall back to floor.
        mp.setattr(cp, "_PROFILE", {"derived": {}})
        assert cp.derived_cache_budget_bytes(0.2, floor_bytes=16 * MIB, ceiling_bytes=256 * MIB) == 16 * MIB
        assert cp.derived_subprocess_concurrency(floor=3) == 3


def test_gateway_hosted_scope_nesting_lifo_hooks_and_isolation(caplog):
    assert not hasattr(cp, "set_gateway_hosted")
    assert cp.is_gateway_hosted() is False

    events: list[tuple[str, bool]] = []

    def hook_a():
        events.append(("a", cp.is_gateway_hosted()))

    def hook_b():
        events.append(("b", cp.is_gateway_hosted()))
        raise RuntimeError("hook failure")

    def hook_c():
        events.append(("c", cp.is_gateway_hosted()))

    # Dedup by identity.
    cp.register_gateway_shutdown_hook(hook_a)
    cp.register_gateway_shutdown_hook(hook_a)
    cp.register_gateway_shutdown_hook(hook_b)
    cp.register_gateway_shutdown_hook(hook_c)

    with caplog.at_level(logging.WARNING, logger=cp.__name__):
        with cp.gateway_hosted_scope():
            assert cp.is_gateway_hosted() is True
            with cp.gateway_hosted_scope():
                assert cp.is_gateway_hosted() is True
            # Inner scope exit must NOT run shutdown hooks and must stay hosted.
            assert cp.is_gateway_hosted() is True
            assert events == []

    # Outermost exit ran hooks LIFO while is_gateway_hosted() was still True, isolating errors.
    assert cp.is_gateway_hosted() is False
    assert events == [("c", True), ("b", True), ("a", True)]
    assert any("hook_b" in rec.getMessage() and "RuntimeError" in rec.getMessage() for rec in caplog.records)

    # Exception inside scope still runs hooks and decrements depth.
    events.clear()
    with pytest.raises(ValueError):
        with cp.gateway_hosted_scope():
            assert cp.is_gateway_hosted() is True
            raise ValueError("boom")
    assert cp.is_gateway_hosted() is False
    assert [name for name, _ in events] == ["c", "b", "a"]

    # Reset clears hooks.
    cp.reset_gateway_hosted_for_tests()
    events.clear()
    with cp.gateway_hosted_scope():
        pass
    assert events == []


def test_gateway_hosted_scope_parallel_scopes_run_hooks_once_on_last_exit():
    both_entered = threading.Barrier(2)
    t1_exited = threading.Event()
    hook_calls: list[bool] = []
    cp.register_gateway_shutdown_hook(lambda: hook_calls.append(cp.is_gateway_hosted()))

    def worker1():
        with cp.gateway_hosted_scope():
            both_entered.wait(WAIT_TIMEOUT)
        t1_exited.set()

    def worker2():
        with cp.gateway_hosted_scope():
            both_entered.wait(WAIT_TIMEOUT)
            assert t1_exited.wait(WAIT_TIMEOUT)
            assert cp.is_gateway_hosted() is True
            assert hook_calls == []

    threads = [_start_thread(worker1, name="hosted-1"), _start_thread(worker2, name="hosted-2")]
    _join_threads(threads)
    assert cp.is_gateway_hosted() is False
    assert hook_calls == [True]


def test_apply_capacity_auto_does_not_leak_hosted_state_and_run_timed_scopes_it(monkeypatch):
    from agent_py_agent.agent import owner_scoped_pool

    monkeypatch.setattr(cp, "_PROFILE", None)
    monkeypatch.setattr(mh, "_GATE", None)
    monkeypatch.setattr(owner_scoped_pool, "apply_owner_construction_slots", lambda: 4)
    gateway_process._apply_capacity_auto(SimpleNamespace(gateway_global_inflight_limit=500, _capacity_resolution={}))
    assert cp.is_gateway_hosted() is False

    # Verify _cmd_gateway_run_timed enters gateway_hosted_scope after _apply_capacity_auto.
    names = gateway_process._cmd_gateway_run_timed.__code__.co_names
    assert names.index("_apply_capacity_auto") < names.index("gateway_hosted_scope")


# ---------------------------------------------------------------------------
# 2. memory_headroom: swapouts, read_process_memory_detail, foreground helper
# ---------------------------------------------------------------------------


def test_memory_sample_includes_swapouts_and_never_reads_smaps_rollup():
    assert mh._unavailable("err")["swapouts"] is None

    seen_paths: list[str] = []
    files = {
        "/proc/meminfo": "MemTotal: 134217728 kB\nMemAvailable: 67108864 kB\n",
        "/proc/self/statm": "1000 300 100 1 0 200 0\n",
    }

    def reader(path: str) -> str | None:
        seen_paths.append(path)
        return files.get(path)

    sample = mh._linux_sample(reader)
    assert sample["swapouts"] is None
    assert "/proc/self/smaps_rollup" not in seen_paths

    if sys.platform == "darwin":
        real = mh.read_memory_sample()
        assert real["error"] == ""
        assert type(real["swapouts"]) is int and real["swapouts"] >= 0


def test_read_process_memory_detail_linux_rollup_statm_and_platform(monkeypatch):
    rollup = (
        "55a0-7fff ---p 00000000 00:00 0 [rollup]\n"
        "Rss:                4096 kB\n"
        "Pss:                2048 kB\n"
    )
    detail = mh._linux_process_memory_detail({"/proc/self/smaps_rollup": rollup}.get)
    assert detail == {
        "rss_bytes": 4096 * 1024,
        "pss_bytes": 2048 * 1024,
        "footprint_bytes": None,
        "source": "smaps_rollup",
        "error": "",
    }

    # Fallback to statm when smaps_rollup is unreadable.
    page_size = int(os.sysconf("SC_PAGE_SIZE"))
    statm_detail = mh._linux_process_memory_detail({"/proc/self/statm": "1000 300 100 1 0 200 0\n"}.get)
    assert statm_detail == {
        "rss_bytes": 300 * page_size,
        "pss_bytes": None,
        "footprint_bytes": 200 * page_size,
        "source": "statm",
        "error": "",
    }

    # Both unreadable.
    missing = mh._linux_process_memory_detail({}.get)
    assert missing["rss_bytes"] is None and missing["pss_bytes"] is None and missing["error"] == "process_memory_unreadable"

    # Real platform diagnostics call.
    if sys.platform == "darwin":
        real = mh.read_process_memory_detail()
        assert real["error"] == "" and real["source"] == "task_info"
        assert real["rss_bytes"] is None and real["pss_bytes"] is None
        assert type(real["footprint_bytes"]) is int and real["footprint_bytes"] > 0

    # Exception folds into error.
    monkeypatch.setattr(mh.sys, "platform", "linux")
    monkeypatch.setattr(mh, "_linux_process_memory_detail", lambda _r: (_ for _ in ()).throw(OSError("denied")))
    errored = mh.read_process_memory_detail()
    assert errored["error"] == "reader_error:OSError"
    assert errored["rss_bytes"] is None and errored["pss_bytes"] is None and errored["footprint_bytes"] is None


def test_is_held_or_ramping_and_foreground_memory_headroom_low_never_spends_ramp(monkeypatch):
    monkeypatch.setattr(mh, "_GATE", None)
    assert mh.foreground_memory_headroom_low() is False

    memory = 100 * GIB  # hold=5G, release=8G
    now = [100.0]
    avail = [50 * GIB]

    def reader():
        return {
            "available_bytes": avail[0],
            "total_bytes": memory,
            "footprint_bytes": 1000,
            "swapouts": 0,
            "source": "test",
            "error": "",
        }

    gate = mh.MemoryAdmissionGate(requested=10, memory_bytes=memory, reader=reader, clock=lambda: now[0])
    monkeypatch.setattr(mh, "_GATE", gate)

    # Open with plenty of headroom.
    assert mh.foreground_memory_headroom_low() is False
    assert gate.is_held_or_ramping() is False

    # Open inside hysteresis band (6G < release 8G) -> under_memory_pressure() makes foreground low True.
    now[0] += mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS
    avail[0] = 6 * GIB
    assert mh.foreground_memory_headroom_low() is True
    assert gate.is_held_or_ramping() is False

    # Held (< 5G).
    now[0] += mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS
    avail[0] = 2 * GIB
    assert mh.foreground_memory_headroom_low() is True
    assert gate.is_held_or_ramping() is True

    # Recover into ramp (>= 8G) -> foreground_memory_headroom_low is True AND must NOT consume ramp_left!
    now[0] += mh.MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS
    avail[0] = 20 * GIB
    assert mh.foreground_memory_headroom_low() is True
    assert gate.is_held_or_ramping() is True
    initial_left = gate.status()["ramp_left"]
    assert initial_left == mh.MEMORY_HEADROOM_RAMP_INITIAL_COUNT
    for _ in range(10):
        assert mh.foreground_memory_headroom_low() is True
    assert gate.status()["ramp_left"] == initial_left


# ---------------------------------------------------------------------------
# 3. health_metrics provider registry & status_health keys
# ---------------------------------------------------------------------------


def test_health_metrics_stdlib_only_no_cache_ops_and_provider_registry():
    assert not hasattr(hm, "CACHE_OPS")

    source = Path(hm.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("agent_py_agent")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("agent_py_agent")

    section = "w0_test_section"
    try:
        hm.register_health_provider(section, "p1", lambda: {"v": 1})
        hm.register_health_provider(section, "p1", lambda: {"v": 2})  # replace
        hm.register_health_provider(section, "broken", lambda: (_ for _ in ()).throw(RuntimeError("bad")))

        # Provider runs outside registry lock (can safely register/read without deadlocking).
        def reentrant_provider():
            hm.register_health_provider(section, "late", lambda: {"ok": True})
            return {"reentrant": True}

        hm.register_health_provider(section, "p2", reentrant_provider)
        snap = hm.health_provider_snapshot(section)
        assert snap["p1"] == {"v": 2}
        assert snap["p2"] == {"reentrant": True}
        assert snap["broken"] == {"error": "RuntimeError"}

        hm.unregister_health_provider(section, "p1")
        hm.unregister_health_provider(section, "broken")
        hm.unregister_health_provider(section, "p2")
        hm.unregister_health_provider(section, "late")
        assert hm.health_provider_snapshot(section) == {}
    finally:
        for name in ("p1", "p2", "broken", "late"):
            hm.unregister_health_provider(section, name)


def test_status_health_exposes_caches_and_subprocess_admission():
    hm.register_health_provider("caches", "w0_dummy_cache", lambda: {"entries": 3, "bytes": 128})
    hm.register_health_provider("subprocess_admission", "w0_dummy_detail", lambda: {"active": 0})
    try:
        server = SimpleNamespace(
            server=SimpleNamespace(_deferred=SimpleNamespace(parked_count=lambda: 0)),
            business_stream_pool=SimpleNamespace(active_count=0),
        )
        health = sh.status_health(server)
        assert health["caches"]["w0_dummy_cache"] == {"entries": 3, "bytes": 128}
        sub = health["subprocess_admission"]
        assert set(sub) == {"counts", "wait", "details"}
        assert sub["details"]["w0_dummy_detail"] == {"active": 0}
        json.dumps(health)
    finally:
        hm.unregister_health_provider("caches", "w0_dummy_cache")
        hm.unregister_health_provider("subprocess_admission", "w0_dummy_detail")


# ---------------------------------------------------------------------------
# 4. SubprocessAdmissionGate
# ---------------------------------------------------------------------------


def test_subprocess_admission_unhosted_bypass_and_no_liveness_pipe():
    assert not hasattr(sa, "ParentLivenessPipe")
    gate = sa.SubprocessAdmissionGate(capacity=1)
    before = hm.SUBPROCESS_ADMISSION.snapshot().get("w0_unhosted:unhosted", 0)
    assert cp.is_gateway_hosted() is False
    l1 = gate.acquire("owner-a", kind="w0_unhosted")
    l2 = gate.acquire("owner-b", kind="w0_unhosted")
    assert l1.state == "unhosted" and l2.state == "unhosted"
    assert gate.snapshot()["active"] == 0
    gate.release(l1)
    gate.release(l1)  # idempotent
    gate.release(l2)
    assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_unhosted:unhosted", 0) - before == 2


def test_subprocess_admission_capacity_priority_order(monkeypatch):
    provider_calls = [0]

    def provider():
        provider_calls[0] += 1
        return 7

    with cp.gateway_hosted_scope():
        # Explicit wins over provider/profile/cpu.
        explicit_gate = sa.SubprocessAdmissionGate(capacity=3, capacity_provider=provider)
        assert explicit_gate.snapshot()["capacity"] == 3
        assert provider_calls[0] == 0

        # Provider wins over profile/cpu, called at most once per acquire.
        provider_gate = sa.SubprocessAdmissionGate(capacity_provider=provider)
        lease = provider_gate.acquire("owner-a", kind="w0_cap")
        assert provider_calls[0] == 1
        provider_gate.release(lease)

        # Active profile derived_subprocess_concurrency wins over cpu fallback.
        monkeypatch.setattr(cp, "_PROFILE", {"derived": {"subprocess_concurrency": {"value": 9, "bound": "memory"}}})
        profile_gate = sa.SubprocessAdmissionGate()
        assert profile_gate.snapshot()["capacity"] == 9

        # No profile -> falls back to effective_cpu_count()[0].
        monkeypatch.setattr(cp, "_PROFILE", None)
        monkeypatch.setattr(cp, "effective_cpu_count", lambda: (11, "physical", []))
        fallback_gate = sa.SubprocessAdmissionGate()
        assert fallback_gate.snapshot()["capacity"] == 11


def test_subprocess_admission_reentrant_nested_noop():
    gate = sa.SubprocessAdmissionGate(capacity=1)
    before_nested = hm.SUBPROCESS_ADMISSION.snapshot().get("w0_nest:nested", 0)
    with cp.gateway_hosted_scope():
        with gate.slot("owner-a", kind="w0_nest") as outer:
            assert outer.state == "active"
            assert gate.snapshot()["active"] == 1
            with gate.slot("owner-a", kind="w0_nest") as inner:
                assert inner.state == "nested"
                assert gate.snapshot()["active"] == 1
            # Releasing inner nested lease must NOT release the outer slot.
            assert gate.snapshot()["active"] == 1
            assert outer.state == "active"
        assert gate.snapshot()["active"] == 0
        assert outer.state == "released"
    assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_nest:nested", 0) - before_nested == 1


def test_subprocess_admission_capacity_fairness_and_timeout():
    gate = sa.SubprocessAdmissionGate(capacity=2)
    with cp.gateway_hosted_scope():
        # Owner A saturates both slots from two distinct worker threads.
        hold_a1, hold_a2 = threading.Event(), threading.Event()
        got_a1, got_a2 = threading.Event(), threading.Event()

        def holder(got: threading.Event, hold: threading.Event):
            with gate.slot("owner-a", kind="w0_fair"):
                got.set()
                hold.wait(WAIT_TIMEOUT)

        t_a1 = _start_thread(holder, args=(got_a1, hold_a1), name="fair-a1")
        t_a2 = _start_thread(holder, args=(got_a2, hold_a2), name="fair-a2")
        assert got_a1.wait(WAIT_TIMEOUT) and got_a2.wait(WAIT_TIMEOUT)
        assert gate.snapshot()["active"] == 2

        # Immediate timeout (timeout_seconds=0) raises SubprocessAdmissionTimeout cleanly.
        before_to = hm.SUBPROCESS_ADMISSION.snapshot().get("w0_fair:timeout", 0)
        with pytest.raises(sa.SubprocessAdmissionTimeout):
            gate.acquire("owner-c", kind="w0_fair", timeout_seconds=0.0)
        assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_fair:timeout", 0) - before_to == 1
        assert gate.snapshot()["waiting"] == 0

        # Both owner-a (greedy, already holds 2) and owner-b (starved, holds 0) queue up.
        order: list[str] = []
        order_lock = threading.Lock()
        b_done = threading.Event()

        def waiter(owner: str, done_ev: threading.Event | None = None):
            with gate.slot(owner, kind="w0_fair", timeout_seconds=WAIT_TIMEOUT):
                with order_lock:
                    order.append(owner)
                if done_ev is not None:
                    done_ev.set()

        t_wait_a = _start_thread(waiter, args=("owner-a",), name="fair-wait-a")
        t_wait_b = _start_thread(waiter, args=("owner-b", b_done), name="fair-wait-b")

        deadline = time.monotonic() + WAIT_TIMEOUT
        while gate.snapshot()["waiting"] < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert gate.snapshot()["waiting"] == 2

        # Free ONE slot of owner-a -> owner-b must win it via ContentionFairShare.
        hold_a1.set()
        assert b_done.wait(WAIT_TIMEOUT)
        assert order[0] == "owner-b"

        # Free remaining slot -> owner-a's queued waiter finishes cleanly.
        hold_a2.set()
        _join_threads([t_a1, t_a2, t_wait_a, t_wait_b])
        assert order == ["owner-b", "owner-a"]
        assert gate.snapshot()["active"] == 0 and gate.snapshot()["waiting"] == 0


def test_subprocess_admission_cancellation_polling():
    gate = sa.SubprocessAdmissionGate(capacity=1)

    class _Cancelled(RuntimeError):
        pass

    with cp.gateway_hosted_scope():
        # Pre-cancelled check fails immediately before blocking.
        before_cancel = hm.SUBPROCESS_ADMISSION.snapshot().get("w0_cancel:cancelled", 0)
        with pytest.raises(_Cancelled):
            gate.acquire("owner-a", kind="w0_cancel", check_cancelled=lambda: (_ for _ in ()).throw(_Cancelled()))
        assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_cancel:cancelled", 0) - before_cancel == 1

        # Hold the single slot on another thread, then cancel a queued waiter.
        got, release = threading.Event(), threading.Event()

        def holder():
            with gate.slot("owner-a", kind="w0_cancel"):
                got.set()
                release.wait(WAIT_TIMEOUT)

        t_hold = _start_thread(holder, name="cancel-holder")
        assert got.wait(WAIT_TIMEOUT)

        cancel_flag = threading.Event()
        waiter_exc: list[BaseException] = []

        def check_cancel():
            if cancel_flag.is_set():
                raise _Cancelled("stopped")

        def waiter():
            try:
                gate.acquire("owner-b", kind="w0_cancel", timeout_seconds=WAIT_TIMEOUT, check_cancelled=check_cancel)
            except BaseException as exc:
                waiter_exc.append(exc)

        t_wait = _start_thread(waiter, name="cancel-waiter")
        deadline = time.monotonic() + WAIT_TIMEOUT
        while gate.snapshot()["waiting"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert gate.snapshot()["waiting"] == 1

        cancel_flag.set()
        t_wait.join(WAIT_TIMEOUT)
        assert not t_wait.is_alive()
        assert len(waiter_exc) == 1 and isinstance(waiter_exc[0], _Cancelled)
        assert gate.snapshot()["waiting"] == 0
        assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_cancel:cancelled", 0) - before_cancel == 2

        release.set()
        _join_threads([t_hold])
        assert gate.snapshot()["active"] == 0


def test_subprocess_admission_unconfirmed_exit_retention_and_confirm_late_exit(caplog):
    gate = sa.SubprocessAdmissionGate(capacity=1)
    before_unconf = hm.SUBPROCESS_ADMISSION.snapshot().get("w0_unconf:exit_unconfirmed", 0)

    with cp.gateway_hosted_scope():
        with caplog.at_level(logging.WARNING, logger=sa.__name__):
            with gate.slot("owner-a", kind="w0_unconf") as lease:
                lease.exit_confirmed = False

        assert lease.state == "unconfirmed_retained"
        snap = gate.snapshot()
        assert snap["active"] == 0 and snap["unconfirmed"] == 1
        assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_unconf:exit_unconfirmed", 0) - before_unconf == 1
        warnings = [r for r in caplog.records if "unconfirmed" in r.getMessage()]
        assert len(warnings) == 1

        # Idempotent release must NOT double-warn, double-count, or free the slot.
        gate.release(lease, exit_confirmed=True)
        gate.release(lease, exit_confirmed=False)
        assert gate.snapshot()["unconfirmed"] == 1
        assert hm.SUBPROCESS_ADMISSION.snapshot().get("w0_unconf:exit_unconfirmed", 0) - before_unconf == 1

        # Same thread must NOT bypass as nested after unconfirmed release; slot is still retained -> timeout!
        with pytest.raises(sa.SubprocessAdmissionTimeout):
            gate.acquire("owner-a", kind="w0_unconf", timeout_seconds=0.05)

        # Waiter unblocks once confirm_late_exit returns the retained slot.
        unblocked = threading.Event()

        def late_waiter():
            with gate.slot("owner-b", kind="w0_unconf", timeout_seconds=WAIT_TIMEOUT) as next_lease:
                assert next_lease.state == "active"
                unblocked.set()

        t_wait = _start_thread(late_waiter, name="late-exit-waiter")
        deadline = time.monotonic() + WAIT_TIMEOUT
        while gate.snapshot()["waiting"] < 1 and time.monotonic() < deadline:
            time.sleep(0.01)

        gate.confirm_late_exit(lease)
        gate.confirm_late_exit(lease)  # idempotent
        assert lease.state == "released" and lease.exit_confirmed is True
        assert unblocked.wait(WAIT_TIMEOUT)
        _join_threads([t_wait])
        assert gate.snapshot()["active"] == 0 and gate.snapshot()["unconfirmed"] == 0


def test_subprocess_admission_bounded_snapshot_and_global_singleton():
    gate = sa.SubprocessAdmissionGate(capacity=20)
    with cp.gateway_hosted_scope():
        started = threading.Barrier(13)
        release = threading.Event()

        def hold_owner(owner: str):
            with gate.slot(owner, kind="w0_snap"):
                started.wait(WAIT_TIMEOUT)
                release.wait(WAIT_TIMEOUT)

        threads = [_start_thread(hold_owner, args=(f"owner-{idx:02d}",), name=f"snap-{idx}") for idx in range(12)]
        started.wait(WAIT_TIMEOUT)
        snap = gate.snapshot()
        assert snap["active"] == 12
        assert snap["by_owner_total"] == 12
        assert len(snap["by_owner_active"]) == sa.SUBPROCESS_ADMISSION_SNAPSHOT_TOP_OWNERS_COUNT <= 8
        release.set()
        _join_threads(threads)

    # Global singleton and reset replace the health provider cleanly.
    g1 = sa.reset_global_subprocess_admission_for_tests(capacity=4)
    assert sa.global_subprocess_admission() is g1
    assert hm.health_provider_snapshot("subprocess_admission")["gate"]["capacity"] == 4
    g2 = sa.reset_global_subprocess_admission_for_tests(capacity=6)
    assert g2 is not g1 and sa.global_subprocess_admission() is g2
    assert hm.health_provider_snapshot("subprocess_admission")["gate"]["capacity"] == 6
    sa.reset_global_subprocess_admission_for_tests()
