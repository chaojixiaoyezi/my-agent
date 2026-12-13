"""Usage-source maintenance and drain are different schedulers. Exercise both without a live worker."""
from __future__ import annotations

import os
import sqlite3
import threading
from collections import Counter, deque
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

import pytest

from agent_py_agent.agent.common import bounded_walk
from agent_py_agent.agent.conversation import store_usage, usage_source_maintenance
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.usage_sources import UsageSourceIndex
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    validate_lane_receipt,
)


class _Inline:
    """Only replace dispatch. Run the submitted Context, combiner, SQLite and filesystem code."""
    def __init__(self):
        self.tasks = deque()
        self.delays = []
        self.now = 1000.0

    def submit(self, callback, *args):
        self.tasks.append((callback, args))

    def start(self, call, delay):
        self.delays.append(delay)
        self.submit(call.context.run, call.fn)

    def drain(self):
        for _ in range(256):
            if not self.tasks:
                return
            fn, args = self.tasks.popleft()
            fn(*args)
        pytest.fail("drain did not yield")


@pytest.fixture
def inline(monkeypatch):
    clock = _Inline()
    monkeypatch.setattr(store_usage, "_USAGE_SOURCE_DRAINS", clock)
    monkeypatch.setattr(store_usage, "_USAGE_SOURCE_RETRIES", clock)
    monkeypatch.setattr(usage_source_maintenance, "monotonic", lambda: clock.now, raising=False)
    return clock


def _owner(root, number, workspace):
    identity = OwnerIdentity.provider_user("feishu", f"synthetic-{number}") if number else OwnerIdentity.local_main()
    layout = resolve_owner_home(root, identity)
    home = SimpleNamespace(owner_home_dir=layout.home_dir, owner_workspace_dir=layout.workspace_dir)
    base = layout.workspace_dir / "runtime/workspaces/example" if workspace else layout.home_dir
    store = ConversationStore(base / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": layout.owner_id, "channel": "internal"})
    return home, store.model_usage, thread.thread_id


def _append(usage, identifier, event):
    return usage.append_once({
        "event_id": event, "thread_id": identifier, "request_id": event, "now": 1000,
        "model_calls": {"schema": "model_call_summary.v1", "total_tokens": 7},
    })


def _step(home, cursor, now):
    request = StorageLaneRequest("usage_sources", home, now, cursor, StorageLaneBudget(4, None, None),
                                 False, False, None, None)
    return validate_lane_receipt(usage_source_maintenance.maintain_usage_sources_lane(request))


def _pass(home, cursor, now):
    for _ in range(64):
        report = _step(home, cursor, now)
        assert not report.get("errors"), report
        cursor = report["cursor"]
        if report["complete"]:
            assert not report.get("deferred_reason")
            return cursor
    pytest.fail("owner pass did not finish")


def _counter(root, monkeypatch):
    counts = Counter()
    ident = threading.get_ident()
    connect = sqlite3.connect

    def trace(sql):
        if threading.get_ident() == ident:
            verb = sql.lstrip().split(None, 1)[0].upper()
            if verb in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
                counts["dml"] += 1
            if sql.upper().startswith("BEGIN IMMEDIATE"):
                counts["writer"] += 1

    def opened(database, *args, **kwargs):
        path = Path(unquote(urlsplit(str(database)).path))
        connection = connect(database, *args, **kwargs)
        if threading.get_ident() == ident and path.is_relative_to(root):
            counts["connect"] += 1
            connection.set_trace_callback(trace)
        return connection

    def wrap(module, name):
        original = getattr(module, name)

        def counted(*args, **kwargs):
            if threading.get_ident() == ident:
                if name in {"directory_page", "scandir"} and not isinstance(args[0], int):
                    assert Path(args[0]).is_relative_to(root)
                counts[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)

    monkeypatch.setattr(sqlite3, "connect", opened)
    # Install SQL traces before priming so a reused connection remains observable.
    return counts, wrap


@pytest.mark.parametrize("owners", [20, 200])
def test_idle_minute(tmp_path, inline, monkeypatch, owners):
    counts, wrap = _counter(tmp_path, monkeypatch)
    homes = []
    for n in range(owners):
        home, usage, thread_id = _owner(tmp_path, n, bool(n))
        _append(usage, thread_id, "past")
        inline.drain()
        assert usage.wait_window_sources(0)
        cursor = _pass(home, {}, inline.now)
        assert [row[0] for row in usage.window_source_plan().rows()] == [thread_id]
        homes.append((home, cursor))
    assert counts["dml"] and counts["writer"]
    for name in ("scandir", "replace", "fsync"):
        wrap(os, name)
    # Native directory_page need not go through Python's scandir.
    wrap(bounded_walk, "directory_page")
    counts.clear()
    for _ in range(60):
        inline.now += 1
        inline.drain()
    assert not counts and not inline.tasks  # settled combiner alone, not owner maintenance
    for home, cursor in homes:
        _pass(home, cursor, inline.now)
    measured = {key: counts[key] for key in ("scandir", "directory_page", "replace", "fsync", "connect", "writer", "dml")}
    assert not any(measured.values()), f"owners={owners} idle={measured}"


@pytest.mark.parametrize("number,workspace", [(0, False), (1, True)])
def test_new_event_and_interrupted_publish(tmp_path, inline, monkeypatch, number, workspace):
    home, usage, thread_id = _owner(tmp_path, number, workspace)
    _append(usage, thread_id, "first")
    inline.drain()
    cursor = _pass(home, {}, inline.now)
    _append(usage, thread_id, "second")
    assert inline.tasks
    inline.drain()
    assert usage.wait_window_sources(0)
    assert list(usage.window_source_plan().rows()) == [(thread_id, usage.revision(thread_id))]
    cursor = _pass(home, cursor, inline.now)
    with monkeypatch.context() as patch:
        # Stop after the canonical append and before the combiner notification.
        patch.setattr(usage, "_refresh_usage_source", lambda *args: None)
        _append(usage, thread_id, "interrupted")
    index = usage._source_index()
    assert index._pending_one()["thread_id"] == thread_id
    assert not inline.tasks
    recovered = []
    reconcile = store_usage.ModelUsageStore._reconcile_usage_source

    def counted(self, identifier, **kwargs):
        recovered.append(identifier)
        return reconcile(self, identifier, **kwargs)

    monkeypatch.setattr(store_usage.ModelUsageStore, "_reconcile_usage_source", counted)
    cursor = _pass(home, cursor, inline.now)
    _pass(home, cursor, inline.now)
    assert recovered == [thread_id] and index._pending_one() is None
    assert list(usage.window_source_plan().rows()) == [(thread_id, usage.revision(thread_id))]
    assert [event.event_id for event in usage._exact_events(thread_id)] == ["first", "second", "interrupted"]


def test_repair_credits_coalesce_and_yield(tmp_path, inline, monkeypatch):
    home, usage, thread_id = _owner(tmp_path, 1, True)
    for n in range(12):
        _append(usage, thread_id, f"batch-{n}")
    calls = []

    def still_partial(self, store, *, limit, deadline):
        calls.append(limit)
        return {"coverage": "partial", "cursor": {"phase": 0}, "sources_examined": limit, "errors": []}

    with monkeypatch.context() as patch:
        patch.setattr(UsageSourceIndex, "prepare", still_partial)
        inline.drain()
    assert usage.wait_window_sources(0)
    assert calls and sum(calls) <= 128 and max(calls) <= 16, calls
    assert len(inline.delays) >= len(calls) - 1 and all(delay > 0 for delay in inline.delays)
    _pass(home, {}, inline.now)
    assert len(list(usage._exact_events(thread_id))) == 12


def test_cold_reopen_after_overflow_keeps_the_durable_work(tmp_path, inline, monkeypatch):
    from agent_py_agent.agent.conversation.usage_sources import UsageSourcePaths

    home, usage, thread_id = _owner(tmp_path, 0, True)
    _append(usage, thread_id, "first")
    inline.drain()
    cursor = _pass(home, {}, inline.now)
    refused = []
    with monkeypatch.context() as patch:
        patch.setattr(store_usage.UsageProjectionCombiner, "_pending_limit", 0)
        patch.setattr(store_usage, "logging", SimpleNamespace(getLogger=lambda name: SimpleNamespace(warning=refused.append)))
        _append(usage, thread_id, "overflow")
    assert refused and not inline.tasks
    index = usage._source_index()
    assert index._pending_one()["thread_id"] == thread_id
    # Losing both process hints and the original store cannot make a durable intent disappear.
    monkeypatch.setattr(UsageSourcePaths, "_visits", type(UsageSourcePaths._visits)())
    _pass(home, cursor, inline.now)
    reopened = ConversationStore(index.directory.parent, initialize=False).model_usage
    assert index._pending_one() is None
    assert list(reopened.window_source_plan().rows()) == [(thread_id, reopened.revision(thread_id))]
    assert [event.event_id for event in reopened._exact_events(thread_id)] == ["first", "overflow"]


def test_paced_safety_recovers_an_unannounced_intent(tmp_path, inline, monkeypatch):
    from agent_py_agent.agent.conversation.usage_sources import UsageSourcePaths

    home, usage, thread_id = _owner(tmp_path, 1, False)
    _append(usage, thread_id, "past")
    inline.drain()
    cursor = _pass(home, {}, inline.now)
    index = usage._source_index()
    with monkeypatch.context() as patch:
        # A separate writer's publication is durable but cannot invalidate this process's hint.
        patch.setattr(UsageSourcePaths, "dirty", lambda directory: None)
        token = index.begin(thread_id)
    assert _step(home, cursor, inline.now)["items"] == 0
    with pytest.raises(ValueError, match="incomplete"):
        usage.window_source_plan()
    inline.now += 301
    monkeypatch.setattr(UsageSourcePaths, "_next_safety", inline.now + 0.25)
    report = _step(home, cursor, inline.now)
    assert not report["complete"] and report["deferred_reason"] == "source_recheck_paced"
    assert report["items"] == 0 and index._pending_one()["token"] == token
    inline.now += 0.25
    cursor = _pass(home, report["cursor"], inline.now)
    assert UsageSourcePaths._next_safety > inline.now
    assert index._pending_one() is None
    assert _step(home, cursor, inline.now)["items"] == 0


def test_publication_during_pass_cannot_be_masked_by_its_completion(tmp_path, inline, monkeypatch):
    home, usage, thread_id = _owner(tmp_path, 0, False)
    _append(usage, thread_id, "past")
    inline.drain()
    index = usage._source_index()
    page = usage_source_maintenance.directory_page

    def publish_after_direct(*args, **kwargs):
        result = page(*args, **kwargs)
        index.begin(thread_id)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(usage_source_maintenance, "directory_page", publish_after_direct)
        cursor = _pass(home, {}, inline.now)
    assert index._pending_one() is not None
    _pass(home, cursor, inline.now)
    assert index._pending_one() is None


def test_eviction_is_a_miss_not_a_coverage_proof(tmp_path, inline, monkeypatch):
    from agent_py_agent.agent.conversation.usage_sources import UsageSourcePaths

    monkeypatch.setattr(UsageSourcePaths, "_visits", type(UsageSourcePaths._visits)())
    monkeypatch.setattr(UsageSourcePaths, "_limit", 2)
    for n in range(8):
        root = tmp_path / f"example-{n}"
        ticket, state = UsageSourcePaths.visit(root, root / "workspaces", continuing=False, now=inline.now)
        assert state is None
        UsageSourcePaths.finished(ticket, inline.now)
        assert len(UsageSourcePaths._visits) <= 2
    root = tmp_path / "example-0"
    ticket, state = UsageSourcePaths.visit(root, root / "workspaces", continuing=False, now=inline.now)
    assert ticket is not None and state is None


def test_consumed_notification_does_not_buy_another_repair(tmp_path, inline, monkeypatch):
    home, usage, thread_id = _owner(tmp_path, 1, False)
    _append(usage, thread_id, "first")
    inline.drain()
    _pass(home, {}, inline.now)
    _append(usage, thread_id, "next")
    # The maintenance writer wins while the in-memory batch is still waiting.
    _pass(home, {}, inline.now)
    assert usage._source_index()._pending_one() is None

    def unexpected(*args, **kwargs):
        pytest.fail("a consumed receipt is not a repair mark")

    monkeypatch.setattr(UsageSourceIndex, "prepare", unexpected)
    inline.drain()
    assert usage.wait_window_sources(0)
    assert list(usage.window_source_plan().rows()) == [(thread_id, usage.revision(thread_id))]


def test_fresh_batch_arriving_at_repair_timeout_is_not_discarded(tmp_path, inline, monkeypatch):
    import time

    home, usage, thread_id = _owner(tmp_path, 0, False)
    # Only advance the combiner clock. SQLite and file lock deadlines remain on real monotonic time.
    inline.now = time.monotonic() + 60
    monkeypatch.setattr(store_usage, "time", SimpleNamespace(monotonic=lambda: inline.now, time=time.time))
    original = UsageSourceIndex.prepare
    attempts = []

    def timed_out(self, store, **options):
        attempts.append(1)
        if len(attempts) == 2:
            inline.now += 2
            _append(usage, thread_id, "arrived")
        if len(attempts) <= 2:
            return {"coverage": "partial", "sources_examined": 0, "cursor": {"busy": True}, "errors": []}
        return original(self, store, **options)

    monkeypatch.setattr(UsageSourceIndex, "prepare", timed_out)
    _append(usage, thread_id, "first")
    inline.drain()
    assert usage.wait_window_sources(0) and len(attempts) >= 3
    assert usage._source_index()._pending_one() is None
    assert list(usage.window_source_plan().rows()) == [(thread_id, usage.revision(thread_id))]
    assert [event.event_id for event in usage._exact_events(thread_id)] == ["first", "arrived"]
