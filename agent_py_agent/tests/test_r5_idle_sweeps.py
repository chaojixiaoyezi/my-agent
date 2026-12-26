"""Synthetic component probes only: no listener, process, service or real lock holder."""

import os
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers, read_views
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry, discovery_record_scope
from agent_py_agent.agent.user_space import storage_lane_proof
from agent_py_agent.agent.user_space import storage_migration as migration
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.cli import gateway_loops as loops


class Clock:
    now = 10_000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def is_set(self):
        return False


def _fixture(root, size):
    home = home_paths(root)
    identities = [OwnerIdentity.local_main(), *(
        OwnerIdentity.provider_user("feishu", f"fixture-{index:04d}") for index in range(1, size)
    )]
    for identity in identities:
        resolve_owner_home_location(root, identity).owner_home_dir.mkdir(parents=True)
    paths = gateway_paths_from_root(root / "mock")
    for directory in (paths.inbox, paths.processing):
        directory.mkdir(parents=True)
    for index in range(size):
        (paths.inbox / f"fixture-{index}.json").write_bytes(b"{}")
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=32,
                             retention_scan_slice_ms=75, retention_scan_slice_bytes=1024,
                             owner_maintenance_scan_interval_seconds=60)
    agent = SimpleNamespace(home_paths=home, config=config, _active_owner_registry=ActiveOwnerRegistry(max_owners=8))
    return SimpleNamespace(agent=agent, paths=paths), identities


def _measure(run, patch):
    counts = Counter()
    thread = threading.get_ident()

    def wrapped(original, key):
        def count(*args, **kwargs):
            if threading.get_ident() == thread:
                target = str(args[0]) if args else ""
                if not (key == "open" and target.startswith("/proc/self/fd/")):
                    counts[key] += 1
            return original(*args, **kwargs)
        return count

    with patch.context() as scope:
        for name, key in (("scandir", "list"), ("listdir", "list"), ("stat", "stat"), ("lstat", "stat"),
                          ("open", "open")):
            scope.setattr(os, name, wrapped(getattr(os, name), key))
        run()
    return tuple(counts[name] for name in ("list", "stat", "open"))


def _status(context, monkeypatch):
    # Use the real collector's builder and freshness check, but run the worker inline.
    class Capture(Exception):
        pass

    monkeypatch.setattr(http_handlers, "_read_state_report", lambda _: ({}, None))
    view = http_handlers._status_counts_view(context)
    entry = None

    def read(scope, build, *, stamp, **kwargs):
        nonlocal entry
        entry = view._scope(scope, build, stamp)
        raise Capture

    monkeypatch.setattr(view, "read", read)
    with pytest.raises(Capture):
        http_handlers.collect_gateway_status(context)

    def sample():
        if entry.snapshot is None or view._stale(entry, entry.snapshot):
            return view._build_and_publish(entry, raise_errors=True, export=False)
        return entry.snapshot

    return sample


def _drain(controller):
    for _ in range(3000):
        if not controller.tick():
            return
    pytest.fail("controller did not yield")


def _quiet(owner, **budget):
    # Real file signatures, fake domain receipts; no archive payload needed for an idle minute.
    migration._source_signature(owner, "runtime")
    return {"complete": True}


def _clock(monkeypatch):
    clock = Clock()
    for module in (loops, read_views, http_handlers, storage_lane_proof):
        monkeypatch.setattr(module, "time", clock)
    return clock


def test_idle_minute_is_bounded_after_first_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(migration, "run_storage_migration_slice", _quiet)
    results = []
    for size in (20, 200):
        context, identities = _fixture(tmp_path / str(size), size)
        clock = _clock(monkeypatch)
        controller = loops._GatewayStorageMigrationController(context)
        _drain(controller)
        views = loops._GatewayViewMaintenance(context, context.paths)
        sweep = loops._LockSidecarSweeper(context.paths)
        while sweep.tick():
            pass
        # Warm one full discovery rotation and the first confirmed idle cycle.
        for _ in range(12 * len(identities) + 120):
            clock.now += 1
            views.tick(clock)
            if views._owner_idle.idle_streak:
                break
        assert views._owner_idle.idle_streak

        def rotation():
            for _ in range(120):
                clock.now += 0.5
                views.tick(clock)
                sweep.tick()

        def poll():
            clock.now += 60
            _drain(controller)

        migration_cost = _measure(poll, monkeypatch)
        sweep_cost = _measure(rotation, monkeypatch)
        status = _status(context, monkeypatch)
        assert status().data["pending"] == size

        def read_minute():
            for _ in range(30):
                clock.now += 2
                assert status().data["pending"] == size

        status_cost = _measure(read_minute, monkeypatch)
        print("idle", size, migration_cost, sweep_cost, status_cost)
        results.append((migration_cost, sweep_cost, status_cost))
        sweep.close()
    for migration_cost, sweep_cost, status_cost in results:
        assert all(m <= cap for m, cap in zip(migration_cost, (12, 400, 45), strict=True))
        assert all(m <= cap for m, cap in zip(sweep_cost, (20, 400, 64), strict=True))
        assert all(m <= cap for m, cap in zip(status_cost, (2, 90, 0), strict=True))


@pytest.mark.parametrize("scoped", [False, True])
def test_changed_owner_bypasses_cold_rotation(tmp_path, monkeypatch, scoped):
    context, identities = _fixture(tmp_path, 20)
    clock = _clock(monkeypatch)
    calls = []

    def visit(owner, **kwargs):
        calls.append(owner)
        return {"complete": True}

    monkeypatch.setattr(migration, "run_storage_migration_slice", visit)
    controller = loops._GatewayStorageMigrationController(context)
    _drain(controller)
    calls.clear()
    chosen = identities[-1 if scoped else 0]
    owner = resolve_owner_home_location(tmp_path, chosen).owner_home_dir
    registry = context.agent._active_owner_registry
    registry.record(chosen)
    registry.record(chosen)
    controller._audit_at = float("inf")  # 只看“这个人刚动过”的提示这条路，冷盘巡查另有用例
    clock.now += loops._OWNER_STORAGE_REVISIT_SECONDS
    _drain(controller)
    assert calls == [owner] * len(migration.DOMAIN_ORDER)
    assert registry.take_view_activity() == chosen
    assert registry.take_view_activity() is None
    with discovery_record_scope():
        registry.record(chosen)
    assert registry.take_view_activity() is None
    assert registry.take_migration_activity() is None


def test_sweep_prioritizes_changed_directory_without_resetting_age(tmp_path, monkeypatch):
    context, _ = _fixture(tmp_path, 2)
    paths = context.paths
    sweep = loops._LockSidecarSweeper(paths)
    visits = []

    def check(directory, name, *, current):
        if name == "young.json.lock":
            return False, 10_500.0
        if name.endswith(".lock"):
            visits.append((directory, name))
        return name == "retired.json.lock", None

    monkeypatch.setattr(loops, "sweep_orphan_lock_name", check)
    client_outbox = paths.root / "client_outbox"
    control_ops = paths.root / "control_operations"
    client_outbox.mkdir(parents=True, exist_ok=True)
    control_ops.mkdir(parents=True, exist_ok=True)
    (client_outbox / "young.json.lock").touch()
    assert not sweep.tick(now=10_000)
    assert sweep._next_pass_at == 10_500
    (control_ops / "retired.json.lock").touch()
    for step in range(1, 31):
        sweep.tick(now=10_000 + step)
    assert sweep.removed_total == 1
    assert visits == [(control_ops, "retired.json.lock")]
    assert sweep._next_pass_at == 10_500
    sweep.close()


def test_status_recounts_only_changed_folder_and_drops_incomplete_results(tmp_path, monkeypatch):
    context, _ = _fixture(tmp_path, 2)
    paths = context.paths
    _clock(monkeypatch)
    sample = _status(context, monkeypatch)
    assert sample().data == {"pending": 2, "processing": 0}
    (paths.inbox / "new.json").write_bytes(b"{}")
    recorded = []
    scan = os.scandir

    def record(path):
        recorded.append(Path(path))
        return scan(path)

    monkeypatch.setattr(os, "scandir", record)
    assert sample().data == {"pending": 3, "processing": 0}
    assert recorded == [paths.inbox]
    prev_in, prev_proc = paths.inbox.stat().st_mtime_ns, paths.processing.stat().st_mtime_ns
    (paths.inbox / "new.json").rename(paths.processing / "new.json")
    for directory, prev_ns in ((paths.inbox, prev_in), (paths.processing, prev_proc)):
        if directory.stat().st_mtime_ns == prev_ns:
            os.utime(directory, ns=(prev_ns + 1_000_000, prev_ns + 1_000_000))
    assert sample().data == {"pending": 2, "processing": 1}
    (paths.processing / "new.json").unlink()
    paths.processing.rmdir()
    assert sample().coverage == "unavailable"
    paths.processing.mkdir()
    assert sample().data == {"pending": 2, "processing": 0}


def test_status_never_publishes_capped_prefix(tmp_path, monkeypatch):
    context, _ = _fixture(tmp_path, 3)
    clock = _clock(monkeypatch)
    monkeypatch.setattr(http_handlers._StatusRequestCounts, "entry_budget", 2)
    sample = _status(context, monkeypatch)
    first = sample()
    assert first.coverage == "partial" and not first.data
    prev_ns = context.paths.inbox.stat().st_mtime_ns
    (context.paths.inbox / "late.json").touch()
    if context.paths.inbox.stat().st_mtime_ns == prev_ns:
        os.utime(context.paths.inbox, ns=(prev_ns + 1_000_000, prev_ns + 1_000_000))
    for _ in range(8):
        clock.now += 2.0
        frame = sample()
        if frame.coverage == "complete":
            break
        assert not frame.data
    assert frame.coverage == "complete"
    assert frame.data == {"pending": 4, "processing": 0}


@pytest.mark.parametrize("scoped", [False, True])
def test_real_scheduler_growth_is_archived_after_quiet(tmp_path, monkeypatch, scoped):
    import json

    context, identities = _fixture(tmp_path, 2)
    clock = _clock(monkeypatch)
    controller = loops._GatewayStorageMigrationController(context)
    _drain(controller)
    identity = identities[int(scoped)]
    location = resolve_owner_home_location(tmp_path, identity).owner_home_dir
    source = location / "data/scheduler/history.jsonl"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("".join(json.dumps({"run_id": f"synthetic-{i}", "ended_at": 1735689600 + i}) + "\n"
                              for i in range(30)), encoding="utf-8")
    context.agent._active_owner_registry.record(identity)
    clock.now += 2
    _drain(controller)
    entry = migration.read_manifest(location)["domains"]["scheduler"]
    assert entry["source_highwater"] == entry["snapshot_end"] == source.stat().st_size
    assert sum(segment["rows"] for segment in entry["sealed_segments"]) == 30


def test_partial_owner_retries_and_lost_activity_recovers_by_cursor(tmp_path, monkeypatch):
    context, identities = _fixture(tmp_path, 20)
    clock = _clock(monkeypatch)
    late = resolve_owner_home_location(tmp_path, identities[-1]).owner_home_dir
    visits = Counter()

    def visit(owner, **kwargs):
        visits[owner] += 1
        return {"complete": owner != late or visits[owner] > len(migration.DOMAIN_ORDER)}

    monkeypatch.setattr(migration, "run_storage_migration_slice", visit)
    controller = loops._GatewayStorageMigrationController(context)
    _drain(controller)
    assert visits[late] == len(migration.DOMAIN_ORDER)
    clock.now += 60
    _drain(controller)
    assert visits[late] == 2 * len(migration.DOMAIN_ORDER)
    visits.clear()
    registry = context.agent._active_owner_registry
    for identity in identities:
        registry.record(identity)
    assert len(registry._migration_activity) == len(registry._view_activity) == 8
    clock.now += loops._OWNER_STORAGE_REVISIT_SECONDS
    for _ in range(6):
        clock.now += 60
        _drain(controller)
    assert len(visits) == len(identities)


def test_status_refuses_changed_or_unreadable_pair(tmp_path, monkeypatch):
    context, _ = _fixture(tmp_path, 2)
    clock = _clock(monkeypatch)
    sample = _status(context, monkeypatch)
    real = http_handlers.gateway_request_counts

    def change(*args, **kwargs):
        result = real(*args, **kwargs)
        prev_ns = context.paths.processing.stat().st_mtime_ns
        (context.paths.processing / "late.json").touch()
        if context.paths.processing.stat().st_mtime_ns == prev_ns:
            os.utime(context.paths.processing, ns=(prev_ns + 1_000_000, prev_ns + 1_000_000))
        return result

    monkeypatch.setattr(http_handlers, "gateway_request_counts", change)
    first = sample()
    assert first.coverage == "partial" and not first.data
    monkeypatch.setattr(http_handlers, "gateway_request_counts", real)

    def unavailable(*_args):
        raise PermissionError("read unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", unavailable)
        with pytest.raises(PermissionError):
            sample()
    clock.now += 3
    assert sample().data == {"pending": 2, "processing": 1}


def test_view_activity_and_failure_wake_bypass_cold_pause(tmp_path, monkeypatch):
    context, identities = _fixture(tmp_path, 4)
    clock = _clock(monkeypatch)
    views = loops._GatewayViewMaintenance(context, context.paths)
    refreshed = []
    views._owner_next = clock.now + 30
    monkeypatch.setattr(views, "_refresh_owner", lambda target, stop: refreshed.append(target) or True)
    context.agent._active_owner_registry.record(identities[-1])
    clock.now += 1
    views.tick(clock)
    assert refreshed == [identities[-1]]
    views._owner_wake.set()
    clock.now += 1
    views.tick(clock)
    assert not views._owner_wake.is_set() and views._turn == 1


def test_calendar_rollover_rechecks_one_bounded_page_per_poll(tmp_path, monkeypatch):
    context, identities = _fixture(tmp_path, 20)
    clock = _clock(monkeypatch)
    visited = set()

    def visit(owner, **kwargs):
        visited.add(owner)
        return {"complete": True}

    monkeypatch.setattr(migration, "run_storage_migration_slice", visit)
    controller = loops._GatewayStorageMigrationController(context)
    _drain(controller)
    visited.clear()
    monkeypatch.setattr(controller, "_period_key", lambda: "next-calendar-bucket")
    for _ in range(5):
        previous = len(visited)
        clock.now += 2
        _drain(controller)
        assert 0 < len(visited) - previous <= 1 + loops._OWNER_MAINTENANCE_PAGE_OWNERS_COUNT
    assert len(visited) == len(identities)


def test_unconfirmed_activity_refresh_cancels_idle_proof(tmp_path, monkeypatch):
    context, identities = _fixture(tmp_path, 3)
    clock = _clock(monkeypatch)
    views = loops._GatewayViewMaintenance(context, context.paths)
    views._discovered_cycle = 1
    for _ in range(5):
        views._owner_pause(True)
    assert views._owner_idle.idle_streak and views._settled_ticks
    views._owner_next = clock.now + 30
    calls = []
    monkeypatch.setattr(views, "_refresh_owner", lambda target, stop: calls.append(target) or False)
    context.agent._active_owner_registry.record(identities[-1])
    clock.now += 1
    views.tick(clock)
    assert calls == [identities[-1]]
    assert views._settled_ticks == views._owner_idle.idle_streak == 0
    assert views._owner_next == clock.now + loops._LOCK_SIDECAR_SLICE_PAUSE_SECONDS
    assert context.agent._active_owner_registry.take_view_activity() is None


def test_calendar_bucket_uses_independent_utc_day_and_only_recomputes_on_change(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from agent_py_agent.agent.contracts import storage_lane_budget

    context, _ = _fixture(tmp_path, 2)
    context.agent.config.cold_segment_period = "day"
    maintenance = _clock(monkeypatch)
    midnight = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp()) * 1_000_000_000  # Monday
    wall_ns = midnight - 1
    calls = []
    bucket = storage_lane_budget.cold_segment_bucket

    def observe(period, stamp):
        calls.append(period)
        return bucket(period, stamp)

    monkeypatch.setattr(loops, "_calendar_time_ns", lambda: wall_ns)
    monkeypatch.setattr(storage_lane_budget, "cold_segment_bucket", observe)
    monkeypatch.setattr(migration, "run_storage_migration_slice", lambda *args, **kwargs: {"complete": True})
    controller = loops._GatewayStorageMigrationController(context)

    def settle(expected, count):
        _drain(controller)
        assert controller._calendar == controller._period_key() == expected
        assert len(calls) == count

    settle((2023, 12, "day-2023-12-31"), 1)
    for _ in range(8):  # 只推进维护车道，不移动日历墙钟。
        maintenance.now += 86_400
        settle((2023, 12, "day-2023-12-31"), 1)
    wall_ns = midnight
    settle((2024, 1, "day-2024-01-01"), 2)
    controller._budget["cold_segment_period"] = "week"
    settle((2024, 1, "week-2024-01-01"), 3)
    wall_ns -= 1
    settle((2023, 12, "week-2023-12-25"), 4)
    wall_ns = int(datetime(2024, 2, 1, tzinfo=timezone.utc).timestamp()) * 1_000_000_000
    settle((2024, 2, "week-2024-01-29"), 5)
    controller._budget["cold_segment_period"] = None
    settle((2024, 2, None), 5)
    assert calls == ["day", "day", "week", "week", "week"]
