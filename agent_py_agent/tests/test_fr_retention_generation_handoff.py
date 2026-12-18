"""Ordinary mutable pin sources and policy changes on isolated owner roots."""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records,
    write_private_json_file_atomic,
)
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_apply import execute_retention_plan
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.memory_store.retired_thread_journal import iter_retired_threads
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def owner(tmp_path, request):
    root = tmp_path / "owners" / request.param
    home = owner_retention_view(root)
    write_private_json_file_atomic(home.owner_retention_json, {**default_retention_payload(), "trash_days": 0})
    yield home
    with scan._PIN_BUILDS_LOCK:
        snapshots = (scan._PIN_BUILDS.pop(root, None), scan._CURRENT_PIN_BUILDS.pop(root, None))
        scan._EXECUTION_PLANS.pop(root, None)
    for snapshot in set(snapshots) - {None}:
        snapshot.close()


def _finish(home, now, batch, *, entries=64, size=512):
    for _ in range(240):
        errors = []
        budget = RetentionScanBudget(entries, size, float("inf"))
        pins, complete = scan.current_retention_pins(home, (), errors, now=now, batch=batch, scan_budget=budget)
        assert not errors and budget.entries <= entries and budget.size <= size
        if complete:
            return pins
        assert not pins.complete
    pytest.fail("ordinary pin source did not settle within the allotted pages")


def test_mutable_generation_is_read_then_confirmed_once(owner, monkeypatch):
    now = datetime.now(timezone.utc)
    ledger = owner.owner_memory_curator_runs_dir / "ordinary.jsonl"
    thread = owner.owner_home_dir / "conversations/threads/current.json"
    row = {"source_ref": "keep-ledger", "text": "a" * 2048}
    append_private_jsonl_records(ledger, [row])
    payload = ConversationThread("current", "ordinary", updated_at=now.timestamp(),
        metadata={"source_ref": "keep-thread"}, summary="b" * 2048)
    write_private_json_file_atomic(thread, payload.to_dict())
    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)
    seen = Counter()
    original = scan._PinProjection._chunks

    def observe(self, path, **kwargs):
        for block in original(self, path, **kwargs):
            if path in (ledger, thread):
                seen[path, kwargs.get("verifying", False)] += len(block)
            yield block

    monkeypatch.setattr(scan._PinProjection, "_chunks", observe)
    batch = object()
    assert {"keep-ledger", "keep-thread"} <= _finish(owner, now, batch).ids
    expected = Counter({(p, phase): p.stat().st_size for p in (ledger, thread) for phase in (False, True)})
    assert seen == expected
    # A fresh caller can borrow the completed evidence after the synchronous commit
    # check; repeating that lookup must not reopen settled bodies for every action.
    assert {"keep-ledger", "keep-thread"} <= _finish(owner, now, object()).ids
    assert seen == expected

    # A normal new generation of one source does not throw away its unchanged peer.
    append_private_jsonl_records(ledger, [{"source_ref": "added-reference"}])
    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)
    assert {"keep-ledger", "keep-thread", "added-reference"} <= _finish(owner, now, object()).ids
    for phase in (False, True):
        expected[ledger, phase] += ledger.stat().st_size
    assert seen == expected


@pytest.mark.parametrize("update", ["binding", "hold"])
def test_late_owner_decision_keeps_thread_without_a_retirement(owner, update):
    now = datetime.now(timezone.utc) + timedelta(days=400)
    store = ConversationStore(owner.owner_home_dir / "conversations")
    thread = store.threads.create(canonical_user_id="ordinary")
    service = MemoryRetentionService(home_paths=owner, candidates=CandidateService(owner.owner_memory_candidates_jsonl),
        config=SimpleNamespace(retention_scan_slice_ms=10000, memory_curator_enabled=True,
                               memory_curator_model_profile=""))
    cursor = {}
    for _ in range(60):
        plan = service.plan(now=now, scan_budget=RetentionScanBudget(128, 2 << 20, float("inf")), scan_cursor=cursor)
        if any(action.record_id == thread.thread_id for action in plan.actions):
            break
        cursor = plan.scan_cursor
    else:
        pytest.fail("ordinary due conversation was not planned")
    if update == "binding":
        store.threads.bind_channel({"thread_id": thread.thread_id, "canonical_user_id": "ordinary",
            "channel": "internal", "channel_conversation_id": "normal-room", "channel_user_id": "ordinary"})
    else:
        write_private_json_file_atomic(owner.owner_retention_json,
            {**default_retention_payload(), "trash_days": 0, "legal_hold": True})
    report = execute_retention_plan(home=owner, candidates=service.candidates, plan=plan, now=now, config=service.config)
    assert not any(action.status in {"trashed", "deleted"} for action in report.actions)
    if update == "binding":
        assert any(action.record_id == thread.thread_id and action.status == "state_changed" for action in report.actions)
    else:
        assert service.apply(now=now).legal_hold
    assert store.threads.load(thread.thread_id) is not None
    assert not list(iter_retired_threads(owner).rows)


def test_first_tiny_execution_budget_defers_before_new_hold(owner):
    now = datetime.now(timezone.utc) + timedelta(days=400)
    store = ConversationStore(owner.owner_home_dir / "conversations")
    due = [store.threads.create(canonical_user_id="ordinary").thread_id for _ in range(3)]
    service = MemoryRetentionService(home_paths=owner, candidates=CandidateService(owner.owner_memory_candidates_jsonl),
        config=SimpleNamespace(retention_scan_slice_entries=2, retention_scan_slice_ms=10000,
                               memory_curator_enabled=True, memory_curator_model_profile=""))
    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.1)
    for _ in range(256):
        report = service.apply(now=now)
        assert not report.errors
        if scan._EXECUTION_CURSOR_KEY in report.scan_cursor:
            break
    else:
        pytest.fail("planning did not reach the bounded execution handoff")
    # A fresh execution batch cannot buy an entire owner-wide speculative sweep
    # with its two entry slots. A genuine continuation lets the owner stop it.
    assert not list(iter_retired_threads(owner).rows)
    assert all(store.threads.load(thread_id) is not None for thread_id in due)
    write_private_json_file_atomic(owner.owner_retention_json,
        {**default_retention_payload(), "trash_days": 0, "legal_hold": True})
    held = service.apply(now=now)
    assert held.legal_hold and not held.actions
    assert all(store.threads.load(thread_id) is not None for thread_id in due)
