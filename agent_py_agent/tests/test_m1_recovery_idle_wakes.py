"""空载不重扫；真正到来的终态、回执和归还不等长审计。"""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import record_canonical_change
from agent_py_agent.agent.gateway_parts.request_event_hub import (
    RequestEventHub,
    bind_hub,
    publish_request_wake,
    unbind_hub,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
from agent_py_agent.cli import gateway_loop_backoff
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import IdleBackoff, LaneIdle
from agent_py_agent.tests.kept_helpers import put_kept
from agent_py_agent.tests.test_m1_idle_dispatch import OWNERS, _Clock
from agent_py_agent.tests.test_perf_r2_w2_projection_idle_backoff import _run, _setup
from agent_py_agent.tests.test_s4_5f_projection_stall_idle import _dispatcher


@pytest.fixture(params=OWNERS)
def root(tmp_path, request):
    return resolve_owner_home(tmp_path, request.param).home_dir / "workspace/runtime/services/gateway"


def test_inline_tick_does_not_wait_for_the_next_audit(root, monkeypatch):
    monkeypatch.setattr(gateway_loop_backoff, "random", SimpleNamespace(random=lambda: 0))
    dispatcher, terminal, clock, calls = _setup(root, monkeypatch, [(0, [])])
    dispatcher._scan_gate = SimpleNamespace(_last_mtime_ns=None)
    kept_files.enable_gateway_on_startup(root)
    _run(dispatcher, clock, 120, calls)
    assert dispatcher._next_terminal_projection_at - clock[0] > 30
    assert not _run(dispatcher, clock, 5, calls)
    put_kept(terminal / "fixture.json", "{}")
    assert _run(dispatcher, clock, 1, calls) >= 1
    assert not dispatcher.tick_failed


def test_full_page_transition_and_wake_revoke_stale_retry(root, monkeypatch):
    dispatcher, _ = _dispatcher(root)
    selected = [2]
    dispatcher._projection_progress_signature = lambda: ("unchanged",)

    def repair(*args, page_report, **kwargs):
        page_report.update(selected=selected[0], retry_due_at=loops.time.monotonic() + 80)
        return 0, []

    monkeypatch.setattr(loops, "repair_gateway_terminal_projections", repair)
    step = dispatcher._projection_lane_step
    assert max(step() for _ in range(4)) > 60
    selected[0] = 16
    assert step() == 0.75
    assert max(step() for _ in range(3)) > 60  # 同一批满页且无进展时仍能退避。
    dispatcher._note_projection_woken()
    assert step() == 0.75


@pytest.mark.parametrize("projection", [False, True])
@pytest.mark.parametrize("change", ["first", "added", "replaced", "stop"])
def test_records_of_another_process_and_stop_interrupt_the_wait(root, monkeypatch, projection, change):
    """记录在库里：别的进程写进第一条、加一条或改一条，长等待都在一个观察间隔内结束，不等 90 秒的审计；停止立刻结束。"""
    paths = gateway_paths_from_root(root)
    kept_files.enable_gateway_on_startup(root)
    directory = paths.terminal if projection else root / "input_receipts"
    if change != "first":
        put_kept(directory / "earlier.json", "{}")
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    lanes = loops._DispatcherMaintenanceLanes(dispatcher)
    site = loops._PROJECTION_SITE if projection else loops._RECONCILE_SITE
    clock = _Clock()
    monkeypatch.setattr(loops, "time", clock)
    if projection:
        lanes._projection_wake = clock
    else:
        lanes._reconcile_wake = clock
    arrivals, changed = [], []

    def step():
        arrivals.append(clock.now)
        if len(arrivals) >= 12:
            lanes._stop.set()
            clock.set()
        return 90.0 if projection else LaneIdle(0.75)

    def change_during_wait(_duration):
        if len(arrivals) != 11 or changed:
            return
        changed.append(clock.now)
        if change == "stop":
            lanes._stop.set()
        else:
            put_kept(directory / ("earlier.json" if change == "replaced" else "new.json"), '{"later": true}')

    clock.after = change_during_wait
    lanes._run(site, step)
    assert 60 <= arrivals[10] - arrivals[9] <= 90
    assert clock.now - changed[0] <= (0.75 if change == "stop" else loops._RECOVERY_OBSERVE_SECONDS)
    assert len(arrivals) == (11 if change == "stop" else 12)


@pytest.mark.parametrize("kind", ["terminal", "receipt", "inbox_return", "hub_terminal", "hub_input"])
def test_mid_step_writes_survive_a_full_hub_and_shutdown(root, kind):
    projection = kind in ("terminal", "hub_terminal")
    topic = ("terminal" if projection else "input",)
    paths = gateway_paths_from_root(root)
    paths.terminal.mkdir(parents=True)
    hub = RequestEventHub(ring_events=2, topic_capacity=8, subscribers_per_topic=1, idle_seconds=60)
    bind_hub(paths, hub)
    occupied = None if kind.startswith("hub_") else hub.subscribe(topic)
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    idle = dispatcher._projection_idle_backoff = IdleBackoff()
    lanes = loops._DispatcherMaintenanceLanes(dispatcher)
    site = loops._PROJECTION_SITE if projection else loops._RECONCILE_SITE
    checks = []

    def step():
        checks.append(idle.idle_streak if projection else getattr(dispatcher, "_receipt_rotation", None))
        if len(checks) == 1:
            # 若订阅已满，先让车道消费首次 Gap；它不能代替下一次真实唤醒。
            return 0.2
        if len(checks) == 2:
            if projection:
                idle.next_wait(LaneIdle(0.75))
            else:
                dispatcher._receipt_rotation = ("previous", True)
            if kind == "inbox_return":
                publish_request_wake(paths, "", kind)
            elif occupied:
                directory = paths.terminal if projection else root / "input_receipts"
                record_canonical_change(directory / "change.json")
            else:
                hub.publish(topic, topic[0], "fixture", {})
        else:
            lanes._stop.set()
        return 90.0

    worker = threading.Thread(target=lanes._run, args=(site, step), daemon=True)
    try:
        worker.start()
        worker.join(2)
        assert not worker.is_alive()
        # 记录在库里：提示让车道马上再跑一步；档位和回执轮转靠签名自己判断，不凭提示从头来。
        assert len(checks) == 3 and checks[-1] == (1 if projection else ("previous", True))
    finally:
        lanes.stop(0)
        worker.join(5)
        if occupied is not None:
            occupied.close()
        unbind_hub(paths, hub)
        hub.close()
    assert not worker.is_alive()
