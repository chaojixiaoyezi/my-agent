"""60-TUI 2.8 回归：后台主循环规划阶段有时间预算；待唤醒 owner 发现在后台单线程按游标执行，不阻塞拍。

现场：background-main 一拍里 21.9 s 在规划（0 个候选）；owner 发现逐 owner 读盘判事实，同步跑在拍内。
"""

from __future__ import annotations

import threading
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.concurrency import DurableDaemonThreadPoolExecutor
from agent_py_agent.agent.conversation.background_shutdown import BackgroundShutdown
from agent_py_agent.agent.owner_wake_discovery import OwnerWakeDiscoveryPage
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_lane_retry import BackgroundLaneRetry


class _Registry:
    def __init__(self):
        self.records = []

    def record(self, owner, *, hard):
        self.records.append((owner, hard))
        return True


@pytest.fixture
def discovery(monkeypatch, tmp_path):
    executor = DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="test-owner-discovery")
    monkeypatch.setattr(loops, "_OWNER_DISCOVERY_EXECUTOR", executor)
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = SimpleNamespace(config=SimpleNamespace(),
                                             home_paths=SimpleNamespace(owners_dir=str(tmp_path / "owners")))
    supervisor._registry = _Registry()
    supervisor._shutdown_control = BackgroundShutdown()
    supervisor._shutdown_control.bind(supervisor)
    supervisor._inflight = {}
    supervisor._wake_rescan_interval = 60.0
    supervisor._next_wake_rescan_at = 0.0
    supervisor._wake_discovery_cursor = None
    yield supervisor
    executor.shutdown(wait=False, cancel_futures=True)


def test_slow_discovery_never_blocks_the_tick_and_is_applied_on_a_later_tick(discovery, monkeypatch):
    release, entered, calls = threading.Event(), threading.Event(), []
    cursor = ("local", "user", "owner-b")
    page = OwnerWakeDiscoveryPage(("hard-a", "soft-a"), cursor, 2, hard_owners=("hard-a",), soft_owners=("soft-a",))

    def slow_discover(owners_dir, *, limit, after_cursor):
        calls.append((owners_dir, after_cursor))
        entered.set()
        assert release.wait(10)
        return page

    monkeypatch.setattr(loops, "discover_wake_pending_owner_page", slow_discover)
    try:
        discovery._maybe_seed_wake_pending_owners()
        assert entered.wait(5)
        assert discovery._registry.records == [] and discovery._wake_discovery_cursor is None
        discovery._maybe_seed_wake_pending_owners()
        assert len(calls) == 1, "在途发现期间不得重复发起"
    finally:
        release.set()
    pending = discovery._owner_discovery_pending
    pending[0].result(5)
    discovery._maybe_seed_wake_pending_owners()
    assert discovery._registry.records == [("hard-a", True), ("soft-a", False)], "硬先软后、在拍线程种入"
    assert discovery._wake_discovery_cursor == cursor
    assert discovery._next_wake_rescan_at <= time.monotonic(), "未扫完的下一页留给下一拍"
    assert discovery._owner_discovery_pending is None


def test_failed_discovery_keeps_the_cursor_and_seeds_nothing(discovery, monkeypatch, caplog):
    discovery._wake_discovery_cursor = cursor = ("local", "user", "owner-a")

    def broken(owners_dir, *, limit, after_cursor):
        raise OSError("owners dir unreadable")

    monkeypatch.setattr(loops, "discover_wake_pending_owner_page", broken)
    discovery._maybe_seed_wake_pending_owners()
    future = discovery._owner_discovery_pending[0]
    with pytest.raises(OSError, match="owners dir unreadable"):
        future.result(5)
    discovery._maybe_seed_wake_pending_owners()
    assert discovery._registry.records == []
    assert discovery._wake_discovery_cursor == cursor
    assert discovery._wake_discovery_retry_at > time.monotonic()
    discovery._maybe_seed_wake_pending_owners()
    assert discovery._owner_discovery_pending is None
    assert "owner wake discovery failed" in caplog.text


def test_shutdown_leaves_an_unfinished_discovery_page_unpublished(discovery, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def delayed(*_args, **_kwargs):
        entered.set()
        assert release.wait(10)
        return OwnerWakeDiscoveryPage(("owner-a",), None, 1, hard_owners=("owner-a",))

    monkeypatch.setattr(loops, "discover_wake_pending_owner_page", delayed)
    try:
        discovery._maybe_seed_wake_pending_owners()
        assert entered.wait(5)
        future = discovery._owner_discovery_pending[0]
        discovery.shutdown()
        assert not future.done()
        assert discovery._owner_discovery_pending is None
    finally:
        release.set()
    future.result(5)
    discovery._maybe_seed_wake_pending_owners()
    assert discovery._registry.records == []


def _planning_supervisor(monkeypatch, *, owners, plan_seconds):
    clock = [0.0]
    planned, submitted = [], []
    monkeypatch.setattr(loops, "time", SimpleNamespace(monotonic=lambda: clock[0], time=lambda: 1000.0 + clock[0]))

    def scheduler(label):
        def prepare_tick(**_kwargs):
            clock[0] += plan_seconds
            planned.append(label)

        return SimpleNamespace(prepare_tick=prepare_tick, runtime=SimpleNamespace(agent=None),
                               ready_thread_ids=lambda **_kwargs: [f"thread-{label}"])

    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = SimpleNamespace(config=SimpleNamespace(
        background_owner_workers=128, background_threads_per_owner=1, background_admin_threads_per_owner=1))
    supervisor._base_scheduler = scheduler("base")
    supervisor._owner_schedulers = {f"owner-{i}": scheduler(f"owner-{i}") for i in range(1, owners)}
    supervisor._inflight = {}
    supervisor._owner_idle_streaks = {}
    supervisor._lane_retry = BackgroundLaneRetry()
    supervisor._shutdown_control = SimpleNamespace(stopping=False, commit_scope=nullcontext)
    supervisor._retain_owner_planner_scopes = lambda _keys: None
    supervisor._owner_plan_backoff_state = lambda *_args, **_kwargs: (False, 0.0, None, True)
    supervisor._planner_sqlite_scope = lambda _key: nullcontext()
    supervisor._note_owner_plan = lambda *_args: None
    supervisor._thread_lane_can_retry = lambda *_args: True

    def submit(_worker, _scheduler, label, _thread_id):
        submitted.append(label)
        return object()

    supervisor._executor = SimpleNamespace(submit=submit)
    return supervisor, clock, planned, submitted


def test_planning_stops_at_the_stage_budget_and_resumes_from_the_cursor(monkeypatch):
    owner_seconds = loops._THREAD_PLAN_STAGE_BUDGET_SECONDS * 0.6
    supervisor, clock, planned, submitted = _planning_supervisor(monkeypatch, owners=40, plan_seconds=owner_seconds)
    supervisor._submit_ready_thread_ticks()
    assert clock[0] <= loops._THREAD_PLAN_STAGE_BUDGET_SECONDS + owner_seconds, "预算在 owner 之间检查，最多超出一个 owner"
    assert planned == ["base", "owner-1"] and supervisor._thread_submit_counts == (2, 2)
    supervisor._inflight.clear()
    supervisor._submit_ready_thread_ticks()
    assert planned[2:] == ["owner-2", "owner-3"], "下一拍从游标处继续，后面的 owner 不被饿死"
    assert submitted == planned


def test_a_single_slow_owner_still_gets_planned(monkeypatch):
    supervisor, clock, planned, _submitted = _planning_supervisor(monkeypatch, owners=3, plan_seconds=2.0)
    supervisor._submit_ready_thread_ticks()
    assert planned == ["base"], "每拍至少规划一个 owner，预算用尽后不再继续"
    supervisor._submit_ready_thread_ticks()
    assert planned == ["base", "owner-1"]
