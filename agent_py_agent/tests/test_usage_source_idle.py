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
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest, validate_lane_receipt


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
