"""Synthetic recovery cursors and the idle index of a detached owner."""
from __future__ import annotations

import time
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as wake
from agent_py_agent.agent.gateway_parts import owner_retention as retire
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.local_storage.owner_read_index import note_pending_projection_dirty
from agent_py_agent.agent.subagents.services.persistence.run_index import SubagentRunIndex
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent
from agent_py_agent.tests.support.sqlite_cache import (
    isolated_sqlite_cache as isolated_sqlite_cache,
)


@pytest.fixture
def clock(monkeypatch):
    now = [10.0]
    monkeypatch.setattr(wake, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    monkeypatch.setattr(wake, "_INTERRUPTED_SOURCES", OrderedDict())
    checks = []

    def check(deadline):
        checks.append((now[0], deadline))
        if now[0] >= deadline:
            raise BlockingIOError("synthetic publication deadline")
        if len(checks) == 1:
            # Parent creation consumed the existing 5 ms commit allowance.
            now[0] += 0.006

    monkeypatch.setattr(wake, "check_io_deadline", check)
    return now, checks


def _policy_page(home, monkeypatch, clock, count=65):
    store = home / "conversations"
    directory = store / "progress_policies"
    directory.mkdir(parents=True)
    for number in range(count):
        (directory / f"policy-{number}.json").write_text('{"enabled":false}')
    reads = []
    original = wake._policy_due

    def track(path, *args, **kwargs):
        reads.append(path)
        if len(reads) == 64:
            clock[0][0] += wake.STORAGE_LANE_SLICE_MS / 1000 + 0.01
        return original(path, *args, **kwargs)

    monkeypatch.setattr(wake, "_policy_due", track)
    dues = []
    assert wake._has_enabled_progress_policy(store, owner_home=home, deadline_out=dues) is None
    assert len(reads) == len(set(reads)) == 64 and len(dues) == 1
    assert len(clock[1]) == 2 and clock[1][-1][0] > clock[1][-1][1]
    assert not list((home / "cache/owner_wake_scan").glob("*.json"))
    return store, reads


@pytest.mark.parametrize("count", [64, 65, 129])
def test_interrupted_first_publish_resumes_without_replaying_the_prefix(tmp_path, monkeypatch, clock, count):
    store, reads = _policy_page(tmp_path, monkeypatch, clock, count)
    if count == 129:
        assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is None
        assert len(reads) == 128
        assert len(list((tmp_path / "cache/owner_wake_scan").glob("*.json"))) == 1
    dues = []
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path, deadline_out=dues) is False
    assert not dues and len(reads) == len(set(reads)) == count
    assert not wake._INTERRUPTED_SOURCES
    first, second = reads[:2]
    first.write_text('{"enabled":true}')
    second.write_text('{"enabled":true}')
    reads.clear()
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    first.write_text('{"enabled":false}')
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    assert reads == [first, second]


@pytest.mark.parametrize("reason", ["directory", "stamp", "expired", "fresh_process", "changed_during_tail"])
def test_interrupted_source_only_has_a_single_same_generation_handoff(tmp_path, monkeypatch, clock, reason):
    store, reads = _policy_page(tmp_path, monkeypatch, clock)
    first = reads[0]
    first.write_text('{"enabled":true}')
    reads.clear()
    if reason == "directory":
        (first.parent / "new.json").write_text('{"enabled":false}')
    elif reason == "stamp":
        note_pending_projection_dirty(store, "schedule")
    elif reason == "expired":
        clock[0][0] += wake._EXEC_LOCK_REPROBE_SECONDS
    elif reason == "fresh_process":
        wake._INTERRUPTED_SOURCES.clear()
    else:
        original = wake._policy_due

        def write_during_tail(*args, **kwargs):
            note_pending_projection_dirty(store, "schedule")
            return original(*args, **kwargs)

        monkeypatch.setattr(wake, "_policy_due", write_during_tail)
        assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is None
        assert len(reads) == 1 and first not in reads
        monkeypatch.setattr(wake, "_policy_due", original)
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is True
    assert first in reads
    assert not wake._INTERRUPTED_SOURCES


def test_handoff_is_owner_scoped_bounded_and_never_overrides_a_disk_receipt(tmp_path, clock):
    stamp = [1, "synthetic", 3]
    value = {"stamp": stamp}
    for i in range(wake._INTERRUPTED_SOURCE_COUNT + 1):
        wake._remember_interrupted_source(tmp_path / str(i), "source", value)
    assert len(wake._INTERRUPTED_SOURCES) == wake._INTERRUPTED_SOURCE_COUNT
    assert wake._take_source_receipt(tmp_path / "0", "source", None, stamp) is None
    assert wake._take_source_receipt(tmp_path / "1", "other", None, stamp) is None
    stored = {"schema": "persisted"}
    assert wake._take_source_receipt(tmp_path / "1", "source", stored, stamp) is stored
    assert wake._take_source_receipt(tmp_path / "1", "source", None, stamp) is None
    assert wake._take_source_receipt(tmp_path / "2", "source", None, [2, "other", 3]) is None
    wake._remember_interrupted_source(tmp_path, "large", {"stamp": stamp, "x": "x" * wake._INTERRUPTED_SOURCE_BYTES})
    assert wake._take_source_receipt(tmp_path, "large", None, stamp) is None


def test_interrupted_wake_retains_witness_and_due(tmp_path, clock):
    store = tmp_path / "store"
    queue = store / "wake_queue/urgent"
    queue.mkdir(parents=True)
    for n in range(3):
        (queue / f"{n}.json").write_text("{}")
    reads, dues = [], []
    due = time.time() + 1000

    def match(path):
        reads.append(path)
        if len(reads) == 1:
            dues.append(due)
        if len(reads) == 2:
            clock[0][0] += wake.STORAGE_LANE_SLICE_MS / 1000 + 0.01
            return True
        return False

    def step():
        return wake._recovery_source_page(tmp_path, queue, dues, matches=match, store_root=store, recheck_wake=True)

    assert step() == (True, False)
    dues.clear()
    assert step() == (False, True)
    assert len(reads) == 4 and len(set(reads)) == 3 and reads[1] == reads[-1]
    assert dues == [due]


@pytest.mark.parametrize("winner", ["before_take", "before_cas", "during_write", "io_busy", "reread_failed"])
def test_recovery_handoff_loses_to_a_winner_or_uncertain_publish(tmp_path, monkeypatch, clock, winner):
    store, reads = _policy_page(tmp_path, monkeypatch, clock)
    _, source = next(iter(wake._INTERRUPTED_SOURCES))
    parts = (*wake._OWNER_SCAN_RECEIPT_DIR, source + ".json")
    publish = wake._publish_scan_receipt
    finished = {"schema": wake._OWNER_SCAN_RECEIPT_SCHEMA}
    write = wake.write_bytes_atomic_beneath
    if winner == "before_take":
        assert publish(tmp_path, parts, None, finished, deadline=clock[0][0] + 1)
        reads[0].write_text('{"enabled":true}')
        reads.clear()
        assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is True
        assert len(reads) == 1 and not wake._INTERRUPTED_SOURCES
        return
    if winner == "before_cas":
        def race(*args, **kwargs):
            assert publish(tmp_path, parts, None, finished, deadline=clock[0][0] + 1)
            return publish(*args, **kwargs)

        monkeypatch.setattr(wake, "_publish_scan_receipt", race)
    elif winner == "reread_failed":
        scan = wake._scan_receipt
        passes = []

        def uncertain(*args):
            passes.append(1)
            if len(passes) == 2:
                raise BlockingIOError("unrelated read error")
            return scan(*args)

        monkeypatch.setattr(wake, "_scan_receipt", uncertain)
    else:
        def concurrent_change(*args):
            if winner == "io_busy":
                raise BlockingIOError("unrelated write error")
            # Point immediately after locked comparison, before publication.
            note_pending_projection_dirty(store, "schedule")
            return write(*args)

        monkeypatch.setattr(wake, "write_bytes_atomic_beneath", concurrent_change)
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is None
    assert not wake._INTERRUPTED_SOURCES and len(reads) == 65
    assert wake._scan_receipt(tmp_path, parts) == (
        None if winner in ("io_busy", "reread_failed") else finished
    )


@pytest.mark.parametrize("conflict", ["io_busy", "competing_publish"])
def test_first_page_without_an_explicit_deadline_never_hands_off(tmp_path, monkeypatch, clock, conflict):
    store = tmp_path / "store"
    folder = store / "progress_policies"
    folder.mkdir(parents=True)
    for i in range(65):
        (folder / f"{i}.json").write_text('{"enabled":false}')
    publish = wake._publish_scan_receipt
    clock[1].append("no injected deadline")

    def before_publish(home, parts, expected, updated, **kwargs):
        if conflict == "io_busy":
            raise BlockingIOError("not a resource deadline")
        winner = {"schema": wake._OWNER_SCAN_RECEIPT_SCHEMA}
        assert publish(home, parts, None, winner, **kwargs)
        assert publish(home, parts, expected, updated, **kwargs) is False
        return False

    monkeypatch.setattr(wake, "_publish_scan_receipt", before_publish)
    assert wake._has_enabled_progress_policy(store, owner_home=tmp_path) is None
    assert not wake._INTERRUPTED_SOURCES


def _index_agent(home):
    paths = SimpleNamespace(owner_home_dir=home, owner_workspace_dir=home / "workspace")
    resolution = resolve_runtime_paths_for_agent(SimpleNamespace(), home, paths)
    workspace = resolution.paths["subagent_workspace"]
    workspace.mkdir(parents=True)
    index = SubagentRunIndex(workspace)
    # 创建新表时探测缺失的 meta 可能使首连接退役。真实借还一次，明确建立退场前提。
    with index.connect() as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
        assert _handles(index)["in_use"] == 1
    assert _handles(index)["idle"] == 1 and _handles(index)["in_use"] == 0
    manager = SimpleNamespace(workspace=workspace, home_paths=paths, persistence=SimpleNamespace(run_index=index))
    return SimpleNamespace(home_paths=paths, runtime_path_resolution=resolution, subagents=manager), index


def _handles(index):
    return sqlite_pool.sqlite_health_snapshot()["by_db"].get(str(index.path), {})


def _finish(agent, observed_at, managed=False):
    closed = []

    class Pool:
        def close_idle(self, entries):
            closed.extend(entries)

    key = Pool()
    supervisor = SimpleNamespace(_managed_owner_pool=key if managed else None)
    item = SimpleNamespace(agent=agent) if managed else agent
    detached = {key: [item]}
    retire._finish_owner_retirement(supervisor, SimpleNamespace(wait=lambda: None), detached, [0, 0],
                                    None, 0, 60, 120, observed_at)
    assert closed == [item] and not detached[key]


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic", "local/managed"])
def test_detached_retires_only_its_expired_index(tmp_path, owner, isolated_sqlite_cache):
    agent, index = _index_agent(tmp_path / owner)
    _, other = _index_agent(tmp_path / "other")
    try:
        assert _handles(index)["idle"] == _handles(other)["idle"] == 1
        cutoff = time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1
        _finish(agent, cutoff, managed=owner == "local/managed")
        assert not _handles(index).get("idle") and not _handles(index).get("reserved")
        assert _handles(other)["idle"] == 1
        with index.connect() as db:
            assert db.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    finally:
        for obj in (index, other):
            sqlite_pool.retire_idle_connections(path=obj.path, now=float("inf"))


def test_active_and_reparked_same_path_are_not_closed(tmp_path, isolated_sqlite_cache):
    agent, index = _index_agent(tmp_path)
    try:
        cutoff = time.monotonic()
        with index.connect() as db:
            _finish(agent, cutoff + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1)
            assert db.execute("SELECT 1").fetchone()[0] == 1 and _handles(index)["in_use"] == 1
        _finish(agent, cutoff)
        assert _handles(index)["idle"] == 1
        rebuilt = SubagentRunIndex(index.workspace)
        _finish(agent, cutoff)
        assert _handles(rebuilt)["idle"] == 1
        agent.home_paths.owner_home_dir = tmp_path / "different"
        _finish(agent, time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1)
        assert _handles(rebuilt)["idle"] == 1
    finally:
        sqlite_pool.retire_idle_connections(path=index.path, now=float("inf"))


@pytest.mark.parametrize("reason", ["override", "owner", "manager", "workspace", "foreign_owner"])
def test_custom_or_replaced_owner_scope_is_not_retired(tmp_path, reason, isolated_sqlite_cache):
    agent, index = _index_agent(tmp_path / "private")
    home = agent.home_paths.owner_home_dir
    try:
        if reason == "override":
            config = SimpleNamespace(subagent_workspace=str(index.workspace))
            agent.runtime_path_resolution = resolve_runtime_paths_for_agent(config, home, agent.home_paths)
            assert "subagent_workspace" in agent.runtime_path_resolution.explicit_overrides
        elif reason == "owner":
            agent.subagents.home_paths = SimpleNamespace(owner_home_dir=home)
        elif reason == "manager":
            agent.subagents.workspace = home / "shared"
        elif reason == "workspace":
            agent.runtime_path_resolution = resolve_runtime_paths_for_agent(SimpleNamespace(), home / "other",
                                                                           agent.home_paths)
        else:
            agent.home_paths.owner_home_dir = tmp_path / "different"
        _finish(agent, time.monotonic() + sqlite_pool.SQLITE_POOL_IDLE_TIMEOUT_SECONDS + 1)
        assert _handles(index)["idle"] == 1
    finally:
        sqlite_pool.retire_idle_connections(path=index.path, now=float("inf"))


def test_optional_retirement_never_skips_mcp_close_or_extends_the_batch(monkeypatch):
    calls = []

    def failure(*args):
        calls.append(1)
        raise RuntimeError("synthetic retirement unavailable")

    monkeypatch.setattr(retire, "_retire_detached_owner_index", failure)
    _finish(object(), 0)
    assert calls == [1]
    ticks = iter((0.0, 0.1, 0.1, 0.1))
    monkeypatch.setattr(retire, "time", SimpleNamespace(monotonic=lambda: next(ticks, 0.1)))
    _finish(object(), 0)
    assert calls == [1]
