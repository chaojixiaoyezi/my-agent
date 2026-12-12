from __future__ import annotations

import logging
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.collaboration import (
    AgentCapability,
    CollaborationCoordinator,
    CollaborationStore,
)
from agent_py_agent.agent.collaboration import coordinator as coordinator_module
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES
from agent_py_agent.tests.collaboration_fixtures import seed_request


def _stores(tmp_path):
    store = CollaborationStore(tmp_path / "collaboration")
    conversation = ConversationStore(tmp_path / "conversations")
    thread = conversation.threads.get_or_create({
        "canonical_user_id": "test-user",
        "channel": "internal",
        "channel_conversation_id": "test-thread",
        "channel_user_id": "test-user",
        "now": 1.0,
    })
    return store, conversation, thread.thread_id


def _case(store, thread_id, *, priority="normal"):
    return store.open_case({
        "thread_id": thread_id, "priority": priority, "title": "协作测试", "now": 2.0,
    })


def _clock(monkeypatch):
    clock = SimpleNamespace(current=time.monotonic())
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(monotonic=lambda: clock.current))
    return clock


def test_open_cases_use_keyset_pages_and_only_changed_case_is_recomputed(tmp_path, monkeypatch):
    store, conversation, thread_id = _stores(tmp_path)
    case_ids = sorted(_case(store, thread_id, priority="urgent").case_id for _ in range(500))
    clock = _clock(monkeypatch)
    visited = []
    original = CollaborationCoordinator._tick_case

    def track_case(self, case, *, now):
        visited.append(case.case_id)
        return original(self, case, now=now)

    monkeypatch.setattr(CollaborationCoordinator, "_tick_case", track_case)

    def tick():
        clock.current = time.monotonic()
        # 生产 prepare 每次构造新 coordinator，续点必须存于索引。
        return CollaborationCoordinator(store=store, conversation_store=conversation).tick(now=3.0)

    for _ in range(4):
        before = len(visited)
        assert tick() == []
        assert len(visited) - before <= STORAGE_LANE_SLICE_ENTRIES
    assert visited == case_ids

    visited.clear()
    for _ in range(4):
        assert tick() == []
    assert visited == []

    changed = case_ids[-1]
    store.submit_evidence({
        "case_id": changed, "source_agent_id": "reviewer", "summary": "证据已提交", "now": 3.0,
    })
    decisions = [decision.case_id for _ in range(4) for decision in tick()]
    assert visited == decisions == [changed]
    assert store.load_case(changed).status == "closed"


def test_prepare_deadline_stops_page_and_restart_resumes_after_last_case(tmp_path, monkeypatch):
    store, conversation, thread_id = _stores(tmp_path)
    case_ids = sorted(_case(store, thread_id).case_id for _ in range(3))
    clock = _clock(monkeypatch)
    visited = []
    original = CollaborationCoordinator._tick_case

    def advance_clock(self, case, *, now):
        visited.append(case.case_id)
        clock.current += 0.020
        return original(self, case, now=now)

    monkeypatch.setattr(CollaborationCoordinator, "_tick_case", advance_clock)
    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    assert coordinator.tick(now=3.0, deadline=clock.current) == []
    assert visited == []
    assert coordinator.tick(now=3.0, deadline=clock.current + 0.010) == []
    assert visited == case_ids[:1]

    reopened_store = CollaborationStore(store.root)
    restarted = CollaborationCoordinator(store=reopened_store, conversation_store=conversation)
    assert restarted.tick(now=3.0) == []
    assert visited == case_ids


def test_unchanged_case_is_rechecked_at_earliest_request_timeout(tmp_path, monkeypatch):
    store, conversation, thread_id = _stores(tmp_path)
    now = time.time()
    store.register_agent(AgentCapability(agent_id="reviewer", capabilities=("review",)))
    case = _case(store, thread_id)
    request = seed_request(store, {
        "case_id": case.case_id, "requester_agent_id": "author", "target_agent_ids": ("reviewer",),
        "required_capabilities": ("review",), "question": "请补充证据", "deadline_at": now + 10, "now": now,
    })
    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    assert coordinator.tick(now=now + 1) == []

    original = store.case_status
    visited = []

    def track_case(case_id):
        visited.append(case_id)
        return original(case_id)

    monkeypatch.setattr(store, "case_status", track_case)
    assert coordinator.tick(now=now + 9) == []
    assert visited == []
    assert [decision.case_id for decision in coordinator.tick(now=now + 10)] == [case.case_id]
    assert visited == [case.case_id]
    assert original(case.case_id)["timed_out_request_ids"] == [request.request_id]


def test_new_evidence_cannot_be_hidden_by_an_older_check_result(tmp_path, monkeypatch):
    store, conversation, thread_id = _stores(tmp_path)
    case = _case(store, thread_id, priority="urgent")
    original = store.case_status

    def read_then_commit(case_id):
        snapshot = original(case_id)
        store.submit_evidence({
            "case_id": case_id, "source_agent_id": "reviewer", "summary": "同时提交的证据", "now": 3.0,
        })
        return snapshot

    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    with monkeypatch.context() as concurrent:
        concurrent.setattr(store, "case_status", read_then_commit)
        assert coordinator.tick(now=3.0) == []

    assert [decision.case_id for decision in coordinator.tick(now=4.0)] == [case.case_id]


def test_case_tick_reads_committed_page_while_publisher_holds_history_gate(tmp_path, caplog):
    store, conversation, thread_id = _stores(tmp_path)
    case = _case(store, thread_id)
    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    assert coordinator.tick(now=3.0) == []
    index = store.history_index
    caplog.clear()
    with ThreadPoolExecutor(1) as pool, index.connect() as publisher:
        assert publisher.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        publisher.execute("BEGIN IMMEDIATE")
        publisher.execute("UPDATE cases SET status='closed' WHERE case_id=?", (case.case_id,))
        page = pool.submit(index.tick_page, now=4.0, limits=(1, 2), limit=16,
                           deadline=time.monotonic() + 0.5).result(timeout=2)
        _cursor, rows, partial, dirty = page
        assert [row[1] for row in rows] == [case.case_id]
        assert not partial and not dirty and not rows[0][-1]
        with caplog.at_level(logging.WARNING, logger=coordinator_module.__name__):
            assert pool.submit(coordinator.tick, now=4.0).result(timeout=2) == []
        assert not caplog.records
        publisher.rollback()

    assert store.load_case(case.case_id).status == "open"


def test_case_tick_keeps_exclusive_sqlite_failure_visible(tmp_path, caplog):
    store, conversation, thread_id = _stores(tmp_path)
    case = _case(store, thread_id)
    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    caplog.clear()
    with ThreadPoolExecutor(1) as pool, store.history_index.connect() as publisher:
        publisher.execute("BEGIN EXCLUSIVE")
        assert pool.submit(coordinator.tick, now=3.0).result(timeout=2) == []
        publisher.rollback()

    assert any("COLLABORATION_INDEX_UNAVAILABLE" in event.message for event in caplog.records)
    assert store.load_case(case.case_id).status == "open"


def test_missing_case_tick_index_starts_original_canonical_rebuild(tmp_path):
    store, conversation, thread_id = _stores(tmp_path)
    case = _case(store, thread_id)
    index = store.history_index
    source = store._case_path(case.case_id)
    original = source.read_bytes()
    index.path.unlink()

    assert CollaborationCoordinator(store=store, conversation_store=conversation).tick(now=3.0) == []
    worker = store._history_worker
    assert worker is not None
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert store._history_maintenance_report["complete"]
    assert source.read_bytes() == original
    _, rows, partial, dirty = index.tick_page(now=3.0, limits=(1, 2), limit=32, deadline=time.monotonic() + 1)
    assert [row[1] for row in rows] == [case.case_id]
    assert not partial and not dirty


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX projection permissions")
@pytest.mark.parametrize("legacy_db,legacy_directory", [(True, False), (False, True), (True, True)])
def test_case_tick_repairs_owned_legacy_projection_permissions(tmp_path, caplog, legacy_db, legacy_directory):
    store, conversation, thread_id = _stores(tmp_path)
    case = _case(store, thread_id)
    index = store.history_index
    source = store._case_path(case.case_id)
    original = source.read_bytes()
    identity = index.path.stat()
    if legacy_db:
        index.path.chmod(0o644)
    if legacy_directory:
        store.root.chmod(0o755)

    caplog.clear()
    coordinator = CollaborationCoordinator(store=store, conversation_store=conversation)
    for now in (3.0, 4.0):
        assert coordinator.tick(now=now) == []
    assert stat.S_IMODE(index.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert os.path.samestat(identity, index.path.stat())
    assert not any("COLLABORATION_INDEX_UNAVAILABLE" in event.message for event in caplog.records)
    assert source.read_bytes() == original
    assert store.load_case(case.case_id).status == "open"
