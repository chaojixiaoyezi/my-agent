"""单次唤醒驱动的优先分页和投影自愈；全程使用隔离目录和内联执行器。"""
from __future__ import annotations

import time
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.owner_activity_index import (
    OwnerActivityIndex,
    next_hint_revision,
    owner_key,
)
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_gateway_cold_wake_slices import _context


@pytest.mark.parametrize("pool,mixed,late", [(64, False, False), (3, True, False), (64, True, True)])
def test_one_wake_drains_equal_deadlines_with_sticky_heads(tmp_path, monkeypatch, pool, mixed, late):
    context = _context(tmp_path)
    context.agent.config.owner_agent_pool_max_agents = pool
    hints = loops._OwnerWakeHints(context)
    supervisor = object.__new__(loops._BackgroundMainSupervisor)
    supervisor._base_agent = context.agent
    supervisor._registry = context.agent._active_owner_registry
    supervisor._wake_rescan_interval = 120
    supervisor._next_wake_rescan_at = float("inf")
    supervisor._wake_discovery_cursor = None
    hints.bind_controller("runtime_wake", supervisor)
    hints.discovery.next_sweep_at = float("inf")
    visited, submitted = [], []
    hints.discovery.note_owner = lambda key, home: visited.append(key)
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda _home: "hard")
    monkeypatch.setattr(discovery, "discover_owner_home_page", lambda *_a, **_kw: pytest.fail("unexpected disk sweep"))
    monkeypatch.setattr(discovery, "time", SimpleNamespace(time=time.time, monotonic=lambda: 1))

    def submit(fn, *args, **kwargs):
        page = fn(*args, **kwargs)
        submitted.append(page.scanned)
        finished = Future()
        finished.set_result(page)
        return finished

    def due(uid, kind="runtime_wake", deadline=10):
        key = ("feishu", "user", uid)
        (tmp_path / "owners/providers/feishu/users" / uid).mkdir(parents=True)
        hints.index.note_facts(key, False, False, revision=next_hint_revision())
        hints.index.note_deadline(key, kind, deadline, revision=next_hint_revision())
        return key

    monkeypatch.setattr(loops, "_owner_discovery_executor", lambda: SimpleNamespace(submit=submit))
    try:
        expected = {due(f"u{i:02}") for i in range(24)}
        if mixed:
            expected.update(due(f"job{i}", "scheduler_due") for i in range(8))
            # 主身份由 base 直接调度，不应占用 scoped 登记表。
            hints.index.note_deadline(("local", "main", "main"), "runtime_wake", 1, revision=next_hint_revision())
        supervisor._wake_event.set()
        for tick in range(32):
            supervisor._maybe_seed_wake_pending_owners()
            assert not supervisor._wake_event.is_set()
            supervisor._maybe_seed_wake_pending_owners()
            if tick == 0 and late:
                expected.add(due("arrived", deadline=2))
                supervisor._wake_event.set()
            elif supervisor._wake_discovery_cursor is None:
                break
        assert {owner_key(owner) for owner in supervisor._registry.hard_snapshot()} == expected
        assert set(visited) == expected
        assert max(submitted) <= min(pool, loops._OWNER_SYNC_SLICE_COUNT)
        assert supervisor._wake_discovery_cursor is None and supervisor._next_wake_rescan_at > time.monotonic()
        if not mixed:
            assert len(submitted) == 2 and len(visited) == 24
    finally:
        hints.close()


def test_index_exposes_incremental_facts_only(tmp_path):
    index = OwnerActivityIndex(tmp_path / "activity.sqlite3")
    key = ("local", "main", "main")
    index.note_deadline(key, "runtime_wake", 42, revision=next_hint_revision())
    index.note_facts(key, False, False, revision=next_hint_revision())
    assert index.row(key)["next_wake_at"] == 42
    assert not hasattr(index, "rebuild")


@pytest.mark.parametrize("error", [ValueError, OSError])
def test_unavailable_priority_heals_without_invalidating_complete_sweep(tmp_path, monkeypatch, error):
    context = _context(tmp_path)
    hints = loops._OwnerWakeHints(context)
    key = ("feishu", "user", "sample")
    completed, forgotten = [], []
    owners = context.agent.home_paths.owners_dir
    (owners / "providers/feishu/users/healthy").mkdir(parents=True)
    monkeypatch.setattr(discovery, "_owner_fact_kind", lambda _home: "hard")

    def refuse(_root, candidate):
        assert candidate == key
        raise error("synthetic projection failure")

    def complete(success):
        completed.append(success)
        hints._source_sweep_complete(success)

    monkeypatch.setattr(hints.discovery, "_priority_target", refuse)
    hints.discovery.forget_owner = forgotten.append
    hints.discovery.on_sweep_complete = complete
    try:
        hints.index.note_deadline(key, "runtime_wake", 1, revision=next_hint_revision())
        start = time.time()
        page = discovery.discover_wake_pending_owner_page(owners, limit=4)
        assert [owner.owner_id for owner in page.hard_owners] == ["healthy"]
        row = hints.index.row(key)
        if error is ValueError:
            assert forgotten == [key] and row is None
        else:
            assert not forgotten and row["next_wake_at"] == 1
            assert row["hard_facts"] is None and row["soft_facts"] is None and row["facts_checked_at"] >= start
            checked = row["facts_checked_at"]
            assert key not in hints.index.priority_owners(now=checked, facts_before=checked - hints.backstop, limit=4)
            assert key in hints.index.priority_owners(now=checked + hints.backstop, facts_before=checked, limit=4)
        assert completed == [True] and hints.due_index.source_discovery_ready()
    finally:
        hints.close()
