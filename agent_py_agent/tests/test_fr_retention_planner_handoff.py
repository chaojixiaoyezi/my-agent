"""Ordinary owner retention: transfer fresh evidence, not an execution attempt."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.memory_store.retired_thread_journal import iter_retired_threads
from agent_py_agent.agent.user_space.home_layout_v2 import owner_retention_view
from agent_py_agent.agent.user_space.owner_policy_seed_payloads import default_retention_payload


@pytest.fixture(params=["local/main", "providers/feishu/users/ordinary"])
def owner(tmp_path, request, monkeypatch):
    root = tmp_path / "owners" / request.param
    home = owner_retention_view(root)
    write_private_json_file_atomic(home.owner_retention_json, {**default_retention_payload(), "trash_days": 0})
    # Keep just our newly written policy in the conservative, byte-recheck-required state
    # even on a slow host. No source is classified as cold and no evidence is fabricated.
    stamp = scan.reference_pins._metadata_stamp(home.owner_retention_json.lstat())
    is_settled = scan.reference_pins._is_settled
    monkeypatch.setattr(scan.reference_pins, "_is_settled", lambda value: value != stamp and is_settled(value))
    yield home
    with scan._PIN_BUILDS_LOCK:
        planner = scan._PIN_BUILDS.pop(root, None)
        resident = scan._CURRENT_PIN_BUILDS.pop(root, None)
        scan._EXECUTION_PLANS.pop(root, None)
    for snapshot in {planner, resident} - {None}:
        snapshot.close()


def test_due_handoff_commits_once_and_preserves_bound_peer(owner):
    now = datetime.now(timezone.utc) + timedelta(days=400)
    store = ConversationStore(owner.owner_home_dir / "conversations")
    due = store.threads.create(canonical_user_id="ordinary")
    bound = store.threads.get_or_create({"canonical_user_id": "bound", "channel": "internal",
        "channel_conversation_id": "bound-room", "channel_user_id": "bound"})
    service = MemoryRetentionService(home_paths=owner, candidates=CandidateService(owner.owner_memory_candidates_jsonl),
        config=SimpleNamespace(retention_scan_slice_ms=10000, memory_curator_enabled=True, memory_curator_model_profile=""))
    # Complete two ordinary maintenance cycles (including any genuine discovery-only slices).
    results, complete_cycles = [], 0
    for _ in range(32):
        report = service.apply(now=now)
        assert not report.errors
        results.extend((action.action_id, action.status) for action in report.actions if action.record_id == due.thread_id)
        assert store.threads.load(bound.thread_id) is not None
        complete_cycles += not report.scan_partial
        if complete_cycles == 2:
            break
    assert complete_cycles == 2
    assert [status for _, status in results] == ["trashed"]
    assert store.threads.load(due.thread_id) is None
    assert [row["action_id"] for row in iter_retired_threads(owner).rows if row["thread_id"] == due.thread_id] == [
        results[0][0]]


def test_handoff_revalidates_ordinary_updated_reference_within_budget(owner):
    now = datetime.now(timezone.utc)
    run = owner.owner_memory_curator_runs_dir / "ordinary.json"
    write_private_json_file_atomic(run, {"source_ref": "first-item"})

    def read(batch, entries):
        errors = []
        budget = RetentionScanBudget(entries, 2 << 20, float("inf"))
        pins, complete = scan.current_retention_pins(owner, (), errors, now=now, scan_budget=budget, batch=batch)
        assert not errors and budget.entries <= entries and budget.size <= budget.max_bytes
        return pins, complete

    pins, complete = read(object(), 512)
    assert complete and "first-item" in pins.ids
    write_private_json_file_atomic(run, {"source_ref": "next-item"})
    pins, complete = read(object(), 1)
    assert not complete and not pins.complete
    pins, complete = read(object(), 512)
    assert complete and "next-item" in pins.ids
