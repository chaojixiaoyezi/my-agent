"""Exercise the five periodic passes in the caller; no services, process FD scans or real stdio."""
from __future__ import annotations

import os
import sqlite3
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.gateway_parts import io, status_health
from agent_py_agent.agent.io import sqlite_pool as pools
from agent_py_agent.agent.observability import log_volume_rotation as logs
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.scheduler import timer_service
from agent_py_agent.cli import gateway_loops as loops


class Meter(dict):
    def __init__(self, counts):
        super().__init__()
        self.counts = counts

    def items(self):
        self.counts["walk"] += len(self)
        return super().items()


def _count_io(patch, counts):
    scan = os.scandir

    class Entries:
        def __init__(self, path):
            counts["fs"] += 1
            self.entries = scan(path)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

        def close(self):
            self.entries.close()

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self.entries)
            counts["walk"] += 1

            def measured(*args, **kwargs):
                counts["fs"] += 1
                return entry.stat(*args, **kwargs)

            return NS(name=entry.name, path=entry.path, stat=measured, is_file=entry.is_file)

    patch.setattr(os, "scandir", Entries)

    def hook(module, name, key):
        real = getattr(module, name)

        def call(*args, **kwargs):
            counts[key] += 1
            return real(*args, **kwargs)
        patch.setattr(module, name, call)

    for name in ("stat", "lstat", "fstat", "open"):
        hook(os, name, "fs")
    hook(sqlite3, "connect", "db")


def _supervisor(patch, size, seen):
    registry = ActiveOwnerRegistry(max_owners=512)
    rows = {}
    for index in range(1, size):
        owner = NS(provider="feishu", owner_kind="user", owner_id=str(index))
        registry.record(owner)
        rows["feishu", "user", str(index)] = NS(name=str(index), config=NS())
    pool = NS(hard_agents=lambda: list(rows.values()), resident_scheduler_agent=rows.get)
    base = NS(config=NS(memory_curator_enabled=True), name="local/main")
    supervisor = NS(_registry=registry, _base_agent=base, _next_curator_run_at=0.0, _owner_pool=pool,
                    _managed_owner_pool=pool, _curator_inflight={})

    def admit(supervisor, agent, **kwargs):
        seen.append(agent.name)
        return False

    patch.setattr(loops, "_curator_candidate_is_admitted", admit)
    return supervisor


def _queue_samples(patch, paths, clock, measure):
    # Invoke the installed sampling closure inline. Never start a heartbeat or call its writer.
    def driver(*, target, args, **kwargs):
        sample = args[1]
        for _ in range(10):
            sample()
        measure("queue", sample, 12, 5)
        return NS(start=lambda: None)

    patch.setattr(loops, "threading", NS(Thread=driver, Lock=nullcontext,
                                      Event=lambda: NS(is_set=lambda: False, wait=lambda _: False, set=lambda: None)))
    patch.setattr(loops, "_run_periodic_ticks", lambda *args, **kwargs: None)
    loops._gateway_heartbeat_loop(NS(paths=paths), NS(is_set=lambda: False))


def _minute(root, patch, size, scale):
    paths = NS(inbox=root / "pending", processing=root / "processing")
    for directory in (paths.inbox, paths.processing):
        directory.mkdir(parents=True)
        for index in range(64 * scale):
            (directory / f"slot{index}.json").touch()
    active = root / "daemon"
    active.touch()
    epoch = 2_000_000_000
    for index in range(16 * scale):
        (root / f"daemon.{epoch * 10**9 - index:019d}").write_bytes(b"x")
    counts, results = Counter(), {}
    clock = NS(now=100.0)
    fake = NS(monotonic=lambda: clock.now, time=lambda: epoch + clock.now)
    patch.setattr(loops, "time", fake)
    patch.setattr(timer_service, "time", fake)
    patch.setattr(logs, "_stdio_matches", lambda info: True)
    patch.setattr(logs, "_reopen_stdio", lambda *a, **kw: pytest.fail("unexpected stdio reopen"))
    patch.setattr(pools, "_fd_breakdown", lambda _: {"total": None})
    patch.setattr(pools, "_REGISTRY", pools._Registry())
    patch.setattr(pools, "_CAPACITY", pools._CapacityLedger())
    patch.setattr(status_health, "usable_fd_limit", lambda _: None)
    patch.setattr(loops, "print", lambda *args, **kwargs: None, raising=False)
    pools._REGISTRY.entries = Meter(counts)
    timer = timer_service.TimerService(resample_seconds=30)
    if hasattr(timer, "_live"):
        timer._live = Meter(counts)
    for index in range(size):
        state = pools._REGISTRY.state(root / f"{index}.db")
        pools._REGISTRY.add(pools._Entry(state, object(), (), 0, leased=False))
        timer.schedule((index, "due"), epoch + 5000)
    seen = []
    supervisor = _supervisor(patch, size, seen)
    _count_io(patch, counts)

    def measure(label, call, wakes, step):
        seen.clear()
        counts.clear()
        for _ in range(wakes):
            clock.now += step
            call()
        results[label] = (counts["fs"], counts["db"], wakes, counts["walk"] + len(seen))

    def curate():
        loops._BackgroundMainSupervisor._run_due_curators(supervisor)

    for _ in range(20):
        supervisor._next_curator_run_at = 0.0
        curate()
    assert "local/main" in seen and str(size - 1) in seen
    measure("curator", curate, 1, 60)
    for _ in range(32):
        status_health._sample()
    status_health._sqlite_summary()
    measure("status", status_health._sqlite_summary, 30, 2)
    measure("sample", status_health._sample, 6, 10)
    measure("budget", lambda: loops._RequestDispatcher._log_connection_budget(NS()), 1, 60)
    _queue_samples(patch, paths, clock, measure)

    def rotate():
        report = logs.rotate_log_volumes_once(active, now=fake.time())
        assert report["total_bytes"] == 16 * scale

    rotate()
    measure("logs", rotate, 2, 30)
    measure("timer", lambda: timer._resample_locked(clock.now), 2, 30)
    timer._offset -= 2
    measure("jump", lambda: timer._resample_locked(clock.now), 1, 30)
    assert timer.snapshot()["live_keys"] == size
    return results


def test_warm_minute_cost_does_not_follow_population(tmp_path, monkeypatch):
    samples = []
    for size in (20, 200):
        for scale in (1, 2):
            with monkeypatch.context() as patch:
                sample = _minute(tmp_path / f"{size}-{scale}", patch, size, scale)
                print(size, scale, sample)
                samples.append(sample)
    for sample in samples:
        for label, (fs, db, wakes, visits) in sample.items():
            assert db == 0
            assert fs <= 10 * wakes, label
            assert visits <= 4 * wakes, label
            assert abs(fs - samples[0][label][0]) <= 3, label


def test_clock_changes_and_repeated_reschedules_never_leave_tombstones(monkeypatch):
    wall = [100.0]
    monkeypatch.setattr(timer_service, "time", NS(monotonic=lambda: 0.0, time=lambda: wall[0]))
    timer = timer_service.TimerService(resample_seconds=1)
    for i in range(100):
        timer.schedule((i, "due"), 150.0)
    for i in range(99):
        timer.schedule((i, "due"), 155.0)
    assert timer.snapshot()["stale_entries"] == 0
    wall[0] = 154.0
    timer._resample_locked(1.0)
    assert [item[0] for item in timer._take_due_locked(1.0)] == [(99, "due")]
    timer.cancel((1, "due"))
    assert len(timer._take_due_locked(2.0, limit=10)) == 10


@pytest.mark.parametrize("queue", ["pending", "processing"])
def test_census_resumes_and_applies_live_hints(tmp_path, queue):
    paths = NS(inbox=tmp_path / "pending", processing=tmp_path / "processing")
    paths.inbox.mkdir()
    paths.processing.mkdir()
    parent = tmp_path / queue
    for index in range(7):
        path = parent / f"{index}.json"
        path.touch()
        os.utime(path, (101 + index, 101 + index))
    census = io.GatewayQueueCensus(paths, page=2)
    try:
        assert census.sample() is None
        for _ in range(10):
            sample = census.sample()
        assert getattr(sample, queue) == 7
        assert getattr(sample, f"oldest_{queue}_mtime") == 101
        (parent / "0.json").unlink()
        census.note("0")
        sample = census.sample()
        assert getattr(sample, queue) == 6
        assert getattr(sample, f"oldest_{queue}_mtime") == 102
    finally:
        census.close()


def test_rotation_records_fresh_seal_and_rechecks_grace(tmp_path, monkeypatch):
    active = tmp_path / "daemon"
    active.write_bytes(b"xyz")
    now = 2_000_000_000
    monkeypatch.setattr(logs, "_stdio_matches", lambda info: True)
    monkeypatch.setattr(logs, "_reopen_stdio", lambda path, **kwargs: path.touch() or True)
    monkeypatch.setattr(logs, "time", NS(time_ns=lambda: now * 10**9, monotonic=lambda: 0.0))
    monkeypatch.setattr(logs, "DAEMON_LOG_VOLUME_MAX_BYTES", 3)
    monkeypatch.setattr(logs, "DAEMON_LOG_TOTAL_MAX_BYTES", 1)
    assert logs.rotate_log_volumes_once(active, now=now)["rotated"]
    sealed = tmp_path / f"daemon.{now * 10**9:019d}"
    with sealed.open("ab") as handle:
        handle.write(b"12")
    assert not logs.rotate_log_volumes_once(active, now=now + 59)["deleted"]
    report = logs.rotate_log_volumes_once(active, now=now + 60)
    assert report["deleted"] == 1 and report["freed_bytes"] == 5


def test_incremental_health_and_budget_track_lease_changes(tmp_path, monkeypatch):
    registry = pools._Registry()
    monkeypatch.setattr(pools, "_REGISTRY", registry)
    monkeypatch.setattr(pools, "_CAPACITY", pools._CapacityLedger())
    monkeypatch.setattr(pools, "_fd_breakdown", lambda _: {"total": None})
    entries = [pools._Entry(registry.state(tmp_path / f"{i}.db"), NS(close=lambda: None), (), 0)
               for i in range(12)]
    for entry in entries:
        registry.add(entry)
    report = status_health._sqlite_summary()
    assert len(report["top"]) == 8 and report["totals"]["in_use"] == 12
    for entry in entries[:9]:
        pools.PooledSqlite._release(registry, entry, keep=True)
    report = status_health._sqlite_summary()
    assert report["totals"]["idle"] == 9 and report["totals"]["in_use"] == 3
    for entry in entries:
        registry.close(entry)
    assert status_health._sqlite_summary()["totals"]["databases"] == 0
