"""验证后台轮转保留 owner、冷读分页与待处理事实的覆盖范围。"""
from __future__ import annotations

import time
from types import SimpleNamespace

from agent_py_agent.agent.conversation import runtime, store_wakes
from agent_py_agent.agent.conversation.observation_index import ObservationIndexIncomplete
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.tests.test_opus60_p2_background_main_budget import _planning_supervisor


def test_planner_keeps_unvisited_owner_ahead_of_continuously_added_owners(monkeypatch):
    supervisor, clock, planned, _submitted = _planning_supervisor(monkeypatch, owners=5, plan_seconds=0.6)
    original = dict(supervisor._owner_schedulers)
    supervisor._submit_ready_thread_ticks()
    assert planned == ["base"]
    for i in range(4):
        key = f"new-{i}"
        # 通过生产增量表登记，保留“新 owner 排在最前面”的对照，不重置老成员的登记代次。
        schedulers = supervisor._owner_schedulers
        schedulers[key] = supervisor._base_scheduler
        schedulers.data = {key: schedulers[key], **schedulers.data}
        assert next(iter(schedulers)) == key
        supervisor._inflight.clear()
        supervisor._submit_ready_thread_ticks()
        assert supervisor._thread_submit_counts[0] == 1
    assert planned == ["base", *original]
    assert clock[0] == 3


def _thread(store, name):
    return store.threads.get_or_create({
        "canonical_user_id": "local", "channel": "cli_chat",
        "channel_conversation_id": name, "channel_user_id": "local",
    }).thread_id


def test_ready_walk_advances_past_repeatedly_deferred_wakes(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path / "conversations")
    count = 35
    for index in range(count):
        store.wakes.raise_signal({"thread_id": _thread(store, str(index)), "reason": "manual_wake", "now": 15.0})
    visited = []
    reads = []
    read_snapshot = store_wakes.read_json_snapshot

    def observe_read(path, **kwargs):
        reads.append(path.name)
        return read_snapshot(path, **kwargs)

    def defer_until_tail(_scheduler, signal, _current):
        if signal.thread_id not in visited:
            visited.append(signal.thread_id)
        return len(visited) <= 19

    monkeypatch.setattr(store_wakes, "read_json_snapshot", observe_read)
    monkeypatch.setattr(runtime, "_wake_waits_this_tick", defer_until_tail)
    scheduler = SimpleNamespace(
        store=SimpleNamespace(
            wakes=store.wakes,
            observations=SimpleNamespace(planning_pending_page=lambda **_: ([], None)),
            progress=store.progress,
        ),
        runtime=SimpleNamespace(agent=None),
        _supply_backoff=SimpleNamespace(should_attempt=lambda *_a, **_kw: True),
        _recovery_guard=SimpleNamespace(block_for_task=lambda *_: None),
    )
    ready = ()
    for _ in range(count + 4):
        previous = len(reads)
        ready = runtime._ready_background_thread_ids(
            scheduler, current=20.0, limit=1, deadline=time.monotonic() + 10,
        )
        assert len(reads) - previous <= 16
        if ready:
            break
    assert len(visited) == 20 and ready == (visited[-1],)
    assert len(set(reads)) == len(reads) == 20
    scheduler._gateway_ready_wake_cursor.close()


def test_observation_ready_page_ties_use_exact_id_and_bounded_payload_reads(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = _thread(store, "observed")
    ids = [
        store.observations.append({
            "thread_id": thread_id, "event_type": "manual_wake", "summary": str(i),
            "requires_main_agent": True, "now": 25.0,
        }).observation_id
        for i in range(11)
    ]
    index = store.observations._index
    # 冷索引的恢复工作有自己的页预算；先让它完成，再衡量候选正文的读取量。
    for _ in range(30):
        try:
            index.planning_pending_page(1)
        except ObservationIndexIncomplete:
            continue
        break
    else:
        raise AssertionError("observation index did not establish coverage")
    visited = []
    cursor = None
    for _ in range(30):
        try:
            page, after = index.planning_pending_page(2, after=cursor)
        except ObservationIndexIncomplete:
            continue
        assert index.last_work["candidate_rows"] <= 2
        assert index.last_work["json_decodes"] <= 2
        visited.extend(row.observation_id for row in page)
        cursor = after
        if after is None:
            break
    assert visited == sorted(ids)
