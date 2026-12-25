"""Ordinary in-process maintenance fixtures. No listener, real request or live lock holder."""

import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import session_list_index
from agent_py_agent.agent.gateway_parts import (
    http_handlers,
    owner_conversation_store,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import ActiveOwnerRegistry
from agent_py_agent.agent.user_space import kept_files, storage_migration
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    resolve_owner_home_location,
)
from agent_py_agent.cli import gateway_loops as loops

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


class _Clock:
    now = 1000.0

    def monotonic(self):
        return self.now

    time = monotonic

    def is_set(self):
        return False


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(loops, "time", clock)
    home = home_paths(tmp_path)
    config = SimpleNamespace(storage_migration_cpu_budget_percent=25, retention_scan_slice_entries=32,
                             retention_scan_slice_ms=75, retention_scan_slice_bytes=1024,
                             owner_maintenance_scan_interval_seconds=60)
    registry = ActiveOwnerRegistry(max_owners=8)
    agent = SimpleNamespace(home_paths=home, config=config, _active_owner_registry=registry)
    paths = gateway_paths_from_root(tmp_path / "mock")
    for directory in (paths.inbox, paths.processing, paths.responses):
        directory.mkdir(parents=True)
    identities = [OwnerIdentity.local_main(), *(OwnerIdentity.provider_user("feishu", f"demo-{i}") for i in range(12))]
    homes = {identity: resolve_owner_home_location(tmp_path, identity).owner_home_dir for identity in identities}
    for directory in homes.values():
        directory.mkdir(parents=True)
    return SimpleNamespace(agent=agent, registry=registry, paths=paths, clock=clock, homes=homes, ids=identities)


@pytest.fixture(params=[0, -1], ids=["base", "feishu"])
def owner(env, request):
    return env.ids[request.param]


def _drain(controller):
    for _ in range(500):
        if not controller.tick():
            return
    pytest.fail("expected bounded owner work")


def _warm(env, monkeypatch):
    calls = Counter()

    def quiet(path, **budget):
        calls[path] += 1
        return {"complete": True}

    monkeypatch.setattr(storage_migration, "run_storage_migration_slice", quiet)
    controller = loops._GatewayStorageMigrationController(env)
    _drain(controller)
    calls.clear()
    return controller, calls


def _wait_for_the_next_look(env, controller):
    """看过一遍的人满一小时才再看；冷盘巡查停住，只留“这个人刚动过”的提示这条路。"""
    controller._audit_at = float("inf")
    env.clock.now += loops._OWNER_STORAGE_REVISIT_SECONDS


@pytest.mark.parametrize("restart", [False, True])
def test_no_rescan_of_populated_queue_on_json_churn_or_restart(env, monkeypatch, restart):
    paths = env.paths
    (paths.responses / "existing.json").touch()
    sweep = loops._LockSidecarSweeper(paths)
    assert not sweep.tick(now=10_000)
    if restart:
        sweep.close()
        sweep = loops._LockSidecarSweeper(paths)
    visits = []
    scan = sweep._open_scan
    monkeypatch.setattr(sweep, "_open_scan", lambda folder: visits.append(folder) or scan(folder))
    for step in range(1, 100):
        if not restart:
            (paths.responses / f"row-{step}.json").touch()
        sweep.tick(now=10_000 + step)
    sweep.close()
    assert visits == []


def test_transient_directory_error_retries_only_that_directory(env, monkeypatch):
    sweep = loops._LockSidecarSweeper(env.paths)
    scan, visits = os.scandir, Counter()

    def transient(folder):
        visits[folder] += 1
        if folder == env.paths.inbox and visits[folder] == 1:
            raise PermissionError("temporary")
        return scan(folder)

    monkeypatch.setattr(os, "scandir", transient)
    sweep.tick(now=10_000)
    sweep.tick(now=10_061)
    sweep.close()
    assert visits[env.paths.inbox] == 2
    assert visits[env.paths.processing] == 1


def test_steady_large_counts_retain_complete_and_resume_without_poll_delay(env):
    view = http_handlers._status_counts_view(env)
    entry = view._scope(str(env.paths.root), view.build, view.stamp)
    (env.paths.inbox / "first.json").touch()
    expected = {"pending": 1, "processing": 0}

    def sample():
        return view._build_and_publish(entry, raise_errors=True, export=False)

    assert sample().data == expected
    for index in range(1024):
        (env.paths.inbox / f"new-{index}.json").touch()
    for step in range(3):
        (env.paths.inbox / f"change-{step}.json").touch()
        partial = sample()
        assert partial.coverage == "partial" and partial.data == expected
        assert view._stale(entry, partial)
        assert view._continue_build_locked(entry)
        complete = sample()
        expected = {"pending": 1026 + step, "processing": 0}
        assert complete.coverage == "complete" and complete.data == expected
        assert not view._continue_build_locked(entry)
    env.paths.processing.rmdir()
    lost = sample()
    assert lost.coverage == "unavailable" and lost.data == expected


@pytest.mark.parametrize("during_page", [False, True])
def test_shutdown_releases_parked_or_inflight_directory(env, monkeypatch, during_page):
    view = http_handlers._status_counts_view(env)
    for index in range(1025):
        (env.paths.inbox / f"new-{index}.json").touch()
    real = os.scandir
    closed = []

    class Tracked:
        def __init__(self, folder):
            self.iterator = real(folder)

        def __next__(self):
            if during_page and not closed:
                view.close()
            return next(self.iterator)

        def close(self):
            self.iterator.close()
            closed.append(True)

    monkeypatch.setattr(os, "scandir", Tracked)
    view.build()
    view.close()
    view.close()
    assert closed == [True] and view._cursor is None
    assert view.build()[1] == "unavailable" and closed == [True]


@pytest.mark.parametrize("busy", [False, True])
def test_retry_unfinished_store_before_disk_rotation(env, owner, busy, monkeypatch):
    views = loops._GatewayViewMaintenance(env, env.paths)
    views._owner_next = env.clock.now + 30
    store = SimpleNamespace(storage=SimpleNamespace(
        root=env.homes[owner], session_tasks_dir=env.homes[owner] / "workspace/session_tasks"))
    calls = []
    monkeypatch.setattr(owner_conversation_store, "owner_conversation_store_from_config", lambda *a: store)

    def step():
        calls.append(env.clock.now)
        if len(calls) == 1 and busy:
            raise BlockingIOError
        return {"coverage": "partial" if len(calls) == 1 else "complete", "generation": 1,
                "publication_position": 3}

    monkeypatch.setattr(owner_conversation_store, "refresh_owner_conversation_views",
                        lambda store, *, run_slice, **kw: run_slice(step))
    monkeypatch.setattr(loops, "discover_owner_home_page",
                        lambda *args, **kw: SimpleNamespace(targets=(), next_cursor=None))
    env.registry.record(owner)
    for _ in range(16):
        env.clock.now += 0.5
        views.tick(env.clock)
    assert 3 <= len(calls) < 6


def test_failed_publication_targets_the_failed_owner(env, owner, monkeypatch):
    views = loops._GatewayViewMaintenance(env, env.paths)
    index = session_list_index.SessionListIndex(env.homes[owner] / "workspace/tasks", kind="session_task", reader=None)
    visited = []
    monkeypatch.setattr(views, "_refresh_owner", lambda target, stop: visited.append(target) or True)
    views._owner_next = env.clock.now + 30

    def fail(*args, **kw):
        raise OSError("temporary")

    monkeypatch.setattr(index, "_publish_projection", fail)
    unregister = views.register_wakers()
    try:
        with pytest.raises(OSError):
            index.publish(index.root / "test.json")
        env.clock.now += 1
        views.tick(env.clock)
        assert visited == [owner]
    finally:
        unregister()


def test_post_turn_hints_are_independent_of_admission_and_retirement(env, monkeypatch, owner):
    controller, calls = _warm(env, monkeypatch)
    path = env.homes[owner]
    scoped = SimpleNamespace(home_paths=SimpleNamespace(owner_id=path.relative_to(controller.owners_dir).as_posix()))
    with storage_migration.foreground_activity():
        env.registry.record(owner)
        _drain(controller)
        calls.clear()
        (path / "late.json").touch()
    request_worker._note_completed_owner_turn(env.agent, scoped)
    _wait_for_the_next_look(env, controller)
    _drain(controller)
    assert calls == {path: len(storage_migration.DOMAIN_ORDER)}


def test_base_audited_once_not_every_page(env, monkeypatch):
    controller, calls = _warm(env, monkeypatch)
    env.clock.now += loops._OWNER_STORAGE_REVISIT_SECONDS
    for _ in range(3):
        env.clock.now += 60
        _drain(controller)
    assert len(calls) > 5
    assert calls[env.homes[env.ids[0]]] == len(storage_migration.DOMAIN_ORDER)


def test_unmatched_lexical_observation_is_refused_without_aborting_lane(env, owner, monkeypatch):
    controller, calls = _warm(env, monkeypatch)
    _wait_for_the_next_look(env, controller)
    env.registry.record(owner)
    different = SimpleNamespace(owner_home_dir=Path(env.agent.home_paths.root) / "unmatched")
    with monkeypatch.context() as patch:
        patch.setattr(loops, "resolve_owner_home_location", lambda *args: different)
        _drain(controller)
    assert not calls
    env.registry.record(owner)
    _drain(controller)
    assert calls == {env.homes[owner]: len(storage_migration.DOMAIN_ORDER)}


def test_hint_lru_and_idle_detach_are_independent(env, owner):
    registry = ActiveOwnerRegistry(max_owners=2)
    first, second = env.ids[1:3]
    for identity in (owner, first, owner, second):
        registry.record(identity)
    assert registry.take_view_activity() == owner
    assert registry.take_migration_activity() == owner


def test_idle_detach_does_not_consume_maintenance_hints(env, owner):
    registry, second = env.registry, owner
    registry.record(second)
    key = (second.provider, second.owner_kind, second.owner_id)
    assert registry.discard_idle(key, float("inf"))
    assert registry.take_view_activity() == second
    assert registry.take_migration_activity() == second


def test_original_worker_finishes_multiple_pages_in_one_wake(env, monkeypatch):
    from agent_py_agent.agent.gateway_parts import read_views

    clock = env.clock
    monkeypatch.setattr(read_views, "time", clock)
    view = http_handlers._status_counts_view(env)
    for index in range(1025):
        (env.paths.processing / f"new-{index}.json").touch()
    entry = view._scope(str(env.paths.root), view.build, view.stamp)
    # Run the existing worker synchronously. Advance only its final idle sleep.
    monkeypatch.setattr(view._work, "wait", lambda seconds: setattr(clock, "now", clock.now + seconds + 1))
    with view._work:
        entry.queued = True
        view._enqueue_locked(entry.owner, entry)
    view._run()
    assert entry.attempts == 2
    assert entry.snapshot.coverage == "complete"
    assert entry.snapshot.data == {"pending": 0, "processing": 1025}
    assert view._cursor is None and view._pending_jobs == 0


def test_changed_stamp_interrupts_only_one_immediate_restart(env):
    view = http_handlers._status_counts_view(env)
    for index in range(1025):
        (env.paths.inbox / f"new-{index}.json").touch()
    for index in range(3):
        (env.paths.inbox / f"change-{index}.json").touch()
        assert view.build() == ({}, "partial")
    assert view._cursor is None
    assert view.build() == ({}, "partial")
    assert view.build() == ({"pending": 1028, "processing": 0}, "complete")
