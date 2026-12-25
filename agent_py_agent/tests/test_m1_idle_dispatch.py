"""原写提示与已知到期优先于空载等待。只使用合成目录和可推进的时钟。"""
from __future__ import annotations

import sys
import time
from collections import OrderedDict
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import record_canonical_change
from agent_py_agent.agent.local_storage import owner_read_index
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.gateway_loop_backoff import LaneIdle
from agent_py_agent.cli.gateway_planner_ready import OwnerReadiness, OwnerSchedulers
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context

OWNERS = [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "idle-dispatch")]


class _Clock:
    def __init__(self):
        self.now = 100.0
        self.flag = False
        self.after = None

    def monotonic(self):
        return self.now

    time = monotonic

    def set(self):
        self.flag = True

    def is_set(self):
        return self.flag

    def clear(self):
        self.flag = False

    def wait(self, seconds):
        if self.after is not None and not self.flag:
            self.after(seconds)
        if not self.flag:
            self.now += seconds
        return self.flag


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("terminal", [False, True])
def test_idle_lane_sleeps_and_write_interrupts_long_audit(tmp_path, monkeypatch, owner, terminal):
    paths = gateway_paths_from_root(resolve_owner_home(tmp_path, owner).home_dir / "gateway")
    paths.terminal.mkdir(parents=True)
    receipts = paths.root / "input_receipts"
    receipts.mkdir()
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    dispatcher._projection_page_active = False
    lanes = loops._DispatcherMaintenanceLanes(dispatcher)
    clock = _Clock()
    monkeypatch.setattr(loops, "time", clock)
    arrivals = []
    site = loops._PROJECTION_SITE if terminal else loops._RECONCILE_SITE
    if terminal:
        lanes._projection_wake = clock
    else:
        lanes._reconcile_wake = clock

    def notify(_duration):
        if len(arrivals) == 11:
            clock.now += 0.25
            record_canonical_change((paths.terminal if terminal else receipts) / "fresh.json")

    def step():
        arrivals.append(clock.now)
        if len(arrivals) >= 12:
            lanes._stop.set()
            clock.set()
        if terminal:
            return max(0.75, dispatcher._projection_idle_delay())
        return LaneIdle(0.75)

    clock.after = notify
    lanes._run(site, step)
    assert 60 <= arrivals[-2] - arrivals[-3] <= 90
    assert arrivals[-1] - arrivals[-2] == pytest.approx(0.25)


@pytest.mark.parametrize("owner", OWNERS)
def test_external_receipt_and_terminal_retry_preempt_long_wait(tmp_path, owner, monkeypatch):
    paths = gateway_paths_from_root(resolve_owner_home(tmp_path, owner).home_dir / "gateway")
    paths.terminal.mkdir(parents=True)
    dispatcher = object.__new__(loops._RequestDispatcher)
    dispatcher.paths = paths
    clock = _Clock()
    monkeypatch.setattr(loops, "time", clock)
    lanes = loops._DispatcherMaintenanceLanes(dispatcher)
    stamp = lanes._recovery_idle_stamp(loops._RECONCILE_SITE)
    assert stamp is not None
    rows = lanes._recovery_database_stamp(loops._RECONCILE_SITE)
    clock.after = lambda _: (paths.root / "input_receipts" / "external.json").write_text("{}", encoding="utf-8")
    assert lanes._wait_recovery_lane(loops._RECONCILE_SITE, 90, rows, clock, stamp)
    assert clock.now - 100 <= 24
    dispatcher._projection_page_active = False
    for _ in range(12):
        dispatcher._projection_idle_delay()
    dispatcher._projection_retry_due_at = clock.now + 1.5
    assert dispatcher._projection_idle_delay() == pytest.approx(1.5)


def _planner(clock, owner, monkeypatch):
    sup = object.__new__(loops._BackgroundMainSupervisor)
    sup._base_agent = SimpleNamespace(config=SimpleNamespace(background_idle_owner_max_backoff_seconds=120))
    sup._registry = ActiveOwnerRegistry()
    sup._wake_event = loops._RingingEvent(clock)
    sup._wake_hints = SimpleNamespace(planner_pending=lambda: False, planner_bell=clock)
    sup._shutdown_control = SimpleNamespace(stopping=False)
    sup._wake_rescan_interval = 120
    sup._owner_schedulers = OwnerSchedulers()
    sup._curator_inflight = sup._curator_owner_inflight = sup._curator_retire_futures = ()
    sup._curator_pending_teardowns = sup._inflight = sup._owner_warmups = ()
    sup._next_heartbeat_at = sup._next_curator_run_at = sup._next_wake_rescan_at = clock.now + 120
    sup._planner_ready = OwnerReadiness()
    sup._planner_ready.schedule(owner, clock.now + 90, clock.now + 80, clock.now)
    monkeypatch.setattr(loops, "time", clock)
    monkeypatch.setattr(loops, "restart_draining", lambda: False)
    monkeypatch.setattr(owner_read_index, "_SCHEDULE_CHANGES", OrderedDict())
    return sup


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("change", ["activity", "schedule", "timer", "deadline", "stop", "audit", "published"])
def test_main_dispatch_skips_empty_passes_and_preserves_hints(tmp_path, monkeypatch, owner, change):
    clock = _Clock()
    sup = _planner(clock, owner, monkeypatch)
    stop = _Clock()
    subscriptions = []

    def subscribe(callback):
        subscriptions.append(callback)
        if change == "stop":
            stop.set()
            callback()
        elif change == "published":
            sup._wake_event.set()
        return subscriptions.pop

    stop.subscribe_wake = subscribe
    if change == "deadline":
        sup._planner_ready.deadlines.set(owner, clock.now + 3.25)

    def publish(_duration):
        if clock.now < 102:
            return
        if change == "activity":
            if owner.provider == "local":
                sup._registry.note_main_activity()
            else:
                sup._registry.record(owner)
        elif change == "schedule":
            owner_read_index.note_pending_projection_dirty(tmp_path, "schedule")
        elif change == "timer":
            clock.now += 0.125
            sup._wake_event.set()

    clock.after = publish
    assert sup._wait_for_idle_change(stop, 1)
    assert not subscriptions
    expected = {"stop": 0, "published": 0, "timer": 2.125, "deadline": 3.25, "audit": 60}
    assert clock.now - 100 == pytest.approx(expected.get(change, 3))
    if change == "activity":
        assert sup._registry.planner_pending()
    elif change == "schedule":
        assert owner_read_index.take_schedule_changes(1) == [str(tmp_path)]
    elif change in {"timer", "published"}:
        assert sup._wake_event.is_set()


@pytest.mark.skipif(sys.platform != "darwin", reason="native vnode observation")
@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("change", ["earlier", "paused", "epoch", "unknown", "due", "mismatch", "missing", "unseeded", "memory"])
def test_future_schedule_witness_is_revocable(tmp_path, owner, monkeypatch, change):
    context = _context(tmp_path)
    resolved = resolve_owner_home(tmp_path, owner)
    key = (owner.provider, owner.owner_kind, owner.owner_id)
    index = context.agent.scheduler_repository.due_index
    repo = SchedulerRepository(resolved.scheduler_dir, owner_provider=key[0], owner_kind=key[1],
                               owner_id=resolved.owner_id, due_owner_id=key[2], due_index=index)
    now = time.time()

    jobs = []

    def add(seconds):
        at = datetime.fromtimestamp(now + seconds, timezone.utc).isoformat()
        job, reused = repo.create_job(SchedulerJobCreateRequest(
            name=f"fixture-{seconds}", prompt="idle", thread_id="fixture",
            schedule={"kind": "at", "at": at, "timezone": "UTC"}, now=now,
        ))
        assert not reused
        jobs.append(job)
        return job["next_run_at"]

    due = add(3600)
    migration = resolved.home_dir / "data/storage-migration"
    migration.mkdir(exist_ok=True)
    (migration / "checkpoint.json").write_text("{}")
    if change == "memory":
        (resolved.home_dir / "memory").mkdir(exist_ok=True)
        for relative in (".owner-quota.lock", ".owner-quota-ledger.json", "audit_log.jsonl", "audit_log.jsonl.lock",
                         "trash/.memory-retention-v2.lock", "data/maintenance.json", "data/maintenance.json.lock",
                         "data/retired_business/v1/receipt.json"):
            path = resolved.home_dir / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}")
    if change != "unseeded":
        index.mark_source_discovery_complete()
    hints = loops._OwnerWakeHints(context)
    activity = hints.discovery
    try:
        activity.activate_revisions(hints._source_current)
        feed = activity.revisions
        assert feed is not None
        target = discovery.OwnerHomeDiscoveryTarget(owner, resolved.home_dir)
        if change == "mismatch":
            monkeypatch.setattr(index, "next_due_at", lambda *_: due + 300)
        elif change == "missing":
            monkeypatch.setattr(index, "next_due_at", lambda *_: None)
        assert activity._probe(key, target) == "none"
        if change in {"mismatch", "missing", "unseeded"}:
            assert key in feed.retry and key not in feed.watched
            return
        feed.audit_at = time.monotonic() + 120
        assert key in feed.watched and key in feed.storage and feed.deadlines.get(key) == due
        assert feed.take(time.monotonic(), 1, due - 1) == []
        if change == "due":
            assert feed.take(time.monotonic(), 1, due) == [key]
        elif change == "epoch":
            feed.topology = discovery._quiet_topology(feed.owners)
            activity.next_sweep_at = time.monotonic() + 120
            hints._source_repair_epoch = "earlier-generation"
            activity._changes(hints.index.wake_database_identity(), time.monotonic(), 1)
            assert activity.revisions is None and not feed.handles
        else:
            if change == "earlier":
                due = add(900)
            elif change == "paused":
                repo.pause_job(jobs[0]["job_id"], expected_version=jobs[0]["version"], now=now)
            elif change == "memory":
                (resolved.home_dir / "memory/curator").mkdir()
            else:
                (resolved.home_dir / "data/unrecognised").mkdir()
            feed.poll()
            assert feed.take(time.monotonic(), 1, now) == [key]
            activity._probe(key, target)
            if change == "earlier":
                assert feed.deadlines.get(key) == due
            else:
                assert key not in feed.watched and key in feed.retry and key in feed.storage
    finally:
        hints.close()
