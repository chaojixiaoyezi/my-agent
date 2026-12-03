from __future__ import annotations

import time
from types import SimpleNamespace

from agent_py_agent.agent.collaboration import (
    AgentCapability,
    CollaborationCoordinator,
    CollaborationStore,
)
from agent_py_agent.agent.collaboration import coordinator as coordinator_module
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.user_space.storage_lanes import STORAGE_LANE_SLICE_ENTRIES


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
    request = store.request_collaboration({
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
