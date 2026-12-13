"""线程拍只展开自己的候选；旧账、同线程合批和跨实例写入仍以原记录为准。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
    background_claim,
    store_index,
)
from agent_py_agent.agent.conversation import runtime as runtime_module
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport
from agent_py_agent.agent.settings import AgentConfig


def _fixture(tmp_path, monkeypatch, channel="internal"):
    owner = "main" if channel == "internal" else "ou_synthetic"
    store = ConversationStore(tmp_path / "conversations")
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"))
    runtime = BackgroundMainAgentRuntime(agent=agent, store=store)
    scheduler = BackgroundMainAgentScheduler({"runtime": runtime, "store": store})
    calls = []

    def run(_, request):
        calls.append(request)
        return BackgroundMainAgentReport(
            request["thread_id"], request["task_id"], request["reason"], "ok",
            request["route_channel"], request["route_target"], request["now"],
        )

    monkeypatch.setattr(background_claim, "run_claimed", run)

    def thread(name):
        return store.threads.get_or_create({
            "canonical_user_id": owner, "channel_user_id": owner,
            "channel": channel, "channel_conversation_id": name, "now": 1.0,
        }).thread_id

    return store, scheduler, thread("one"), thread("two"), calls


@pytest.mark.parametrize("channel", ["internal", "feishu"])
def test_warm_thread_neither_walks_queue_nor_rehydrates_other_threads(tmp_path, monkeypatch, channel):
    store, scheduler, one, two, calls = _fixture(tmp_path, monkeypatch, channel)
    for i in range(20):
        store.wakes.raise_signal({"thread_id": two, "urgency": "urgent" if i % 2 else "normal", "now": 1.0})
        store.progress.create({"thread_id": two, "interval_seconds": 30, "now": 1.0})
    assert scheduler.tick_thread(one, now=2.0) == []
    reads, scans = [], []
    read = store.storage.indexes.read
    scan = store_index._scan_dir_match_names

    def track(index, path, *args, **kwargs):
        reads.append(path.stem)
        return read(index, path, *args, **kwargs)

    def track_scan(directory, *args, **kwargs):
        if directory == store.storage.policies_dir or directory.parent == store.storage.wake_queue_dir:
            scans.append(directory)
        return scan(directory, *args, **kwargs)

    monkeypatch.setattr(store.storage.indexes, "read", track)
    monkeypatch.setattr(store_index, "_scan_dir_match_names", track_scan)
    assert scheduler.tick_thread(one, now=3.0) == []
    low = store.wakes.raise_signal({"thread_id": one, "urgency": "normal", "now": 3.0})
    high = store.wakes.raise_signal({"thread_id": one, "dedupe_key": "selected", "now": 4.0})
    assert len(scheduler.tick_thread(one, now=5.0)) == 1
    assert calls[0]["wake_signal"].metadata["batched_wake_signal_ids"] == [
        high.wake_signal_id, low.wake_signal_id,
    ]
    assert scheduler.tick_thread(one, now=6.0) == []
    assert not scans and not set(reads) - {high.wake_signal_id, low.wake_signal_id}
    assert all(item.thread_id == two for item in store.wakes.pending(limit=0))
    assert len(store.wakes.pending(limit=0)) == 20


def test_policy_clock_advances_without_a_write_and_external_updates_are_visible(tmp_path, monkeypatch):
    store, scheduler, one, two, _ = _fixture(tmp_path, monkeypatch)
    other = ConversationStore(store.storage.root)
    policy = store.progress.create({"thread_id": one, "task_id": "p", "interval_seconds": 5, "now": 1.0})
    store.progress.create({"thread_id": two, "task_id": "other", "interval_seconds": 2, "now": 1.0})
    offered = []

    def observe(store, policies, **kw):
        offered.extend(row.policy_id for row in policies)
        return [], []

    monkeypatch.setattr(runtime_module, "_runnable_due_policies", observe)
    assert scheduler.tick_thread(one, now=5.0) == []
    assert not offered
    assert scheduler.tick_thread(one, now=6.0) == []
    assert offered == [policy.policy_id]
    other.progress.disable(policy.policy_id, now=7.0)
    signal = other.wakes.raise_signal({"thread_id": one, "reason": "incoming_channel_message", "now": 7.0})
    assert len(scheduler.tick_thread(one, now=8.0)) == 1
    assert offered == [policy.policy_id]
    assert store.wakes.pending_one(signal.wake_signal_id) is None


def test_warm_observation_scope_sees_same_shard_append_and_ack(tmp_path, monkeypatch):
    store, scheduler, one, _, _ = _fixture(tmp_path, monkeypatch)
    other = ConversationStore(store.storage.root)
    store.observations.append({"thread_id": one, "event_type": "test", "now": 1.0})
    seen = []

    def observe(scheduler, thread_id, events, *, now):
        seen.extend(event.observation_id for event in events)

    monkeypatch.setattr(runtime_module, "_run_observation_batch", observe)
    assert scheduler.tick_thread(one, now=2.0) == []
    assert not seen
    event = other.observations.append({
        "thread_id": one, "event_type": "test", "requires_main_agent": True, "now": 3.0,
    })
    assert scheduler.tick_thread(one, now=4.0) == []
    assert seen == [event.observation_id]
    other.observations.mark_handled([event.observation_id], now=5.0)
    assert scheduler.tick_thread(one, now=6.0) == []
    assert seen == [event.observation_id]


def test_unchanged_pending_batch_keeps_fresh_metadata_and_still_checks_linkage(tmp_path, monkeypatch):
    store, scheduler, one, _, _ = _fixture(tmp_path, monkeypatch)
    seen = []

    def waits(_, item):
        seen.append(list(item.metadata["nested"]))
        item.metadata["nested"].append("caller")
        return True

    monkeypatch.setattr(runtime_module, "_observation_waits_for_linked_wake", waits)
    event = store.observations.append({
        "thread_id": one, "event_type": "test", "requires_main_agent": True, "metadata": {"nested": ["seed"]},
    })
    assert scheduler.tick_thread(one, now=2.0) == []
    assert scheduler.tick_thread(one, now=3.0) == []
    assert store.observations._index.last_work["json_decodes"] == 0
    assert seen == [["seed"], ["seed"]]
    store.observations.mark_handled([event.observation_id], now=4.0)
    assert scheduler.tick_thread(one, now=5.0) == []
    assert len(seen) == 2


def test_unrelated_and_disabled_policies_do_not_expand_on_every_tick(tmp_path, monkeypatch):
    store, scheduler, one, two, _ = _fixture(tmp_path, monkeypatch)
    for i in range(20):
        policy = store.progress.create({"thread_id": one, "interval_seconds": i + 1, "now": 1.0})
        if i < 10:
            store.progress.disable(policy.policy_id, now=1.0)
    assert scheduler.tick_thread(one, now=2.0) == []
    reads = []
    original = store.storage.indexes.read

    def read(index, path, *args, **kwargs):
        if path.parent == store.storage.policies_dir:
            reads.append(path.stem)
        return original(index, path, *args, **kwargs)

    monkeypatch.setattr(store.storage.indexes, "read", read)
    assert scheduler.tick_thread(one, now=4.0) == []
    assert not reads
    other = ConversationStore(store.storage.root)
    other_policy = other.progress.create({"thread_id": two, "interval_seconds": 1, "now": 1.0})
    assert scheduler.tick_thread(one, now=6.0) == []
    assert reads == [other_policy.policy_id]


def test_overlap_freeze_and_stop_recheck_do_not_drop_wakes(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import store_wakes

    store, scheduler, one, two, calls = _fixture(tmp_path, monkeypatch)
    other = ConversationStore(store.storage.root)
    assert scheduler.tick_thread(one, now=2.0) == []
    write = store_wakes.write_json_file_atomic
    nested = []

    def publish(path, row):
        if row.get("thread_id") == one and row.get("status") == "pending" and not nested:
            nested.append(other.wakes.raise_signal({"thread_id": two, "now": 3.0}))
        return write(path, row)

    monkeypatch.setattr(store_wakes, "write_json_file_atomic", publish)
    signal = store.wakes.raise_signal({"thread_id": one, "reason": "task_input_resolved", "now": 4.0})
    other.wakes.cache_delivery(nested[0].wake_signal_id, {"response": "synthetic"})
    with monkeypatch.context() as stopped:
        stopped.setattr(runtime_module, "current_slice_stopping", lambda: True)
        assert scheduler.tick_thread(one, now=5.0) == []
        assert not calls
    assert store.wakes.pending_one(signal.wake_signal_id) is not None
    assert len(scheduler.tick_thread(one, now=6.0)) == 1
    assert store.wakes.pending_one(signal.wake_signal_id) is None
    assert store.wakes.pending(limit=0, thread_id=two)[0].metadata["owner_delivery"]["response"] == "synthetic"


def test_cold_index_does_not_hide_atomic_arrival_or_failed_unlink(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import store_wakes

    store, scheduler, one, two, _ = _fixture(tmp_path, monkeypatch)
    signal = store.wakes.raise_signal({"thread_id": two, "now": 2.0})
    assert scheduler.tick_thread(one, now=3.0) == []
    source = store.storage.wake_signal_path(signal)
    moved = source.with_suffix(".tmp")
    moved.write_text(source.read_text().replace(two, one), encoding="utf-8")
    moved.replace(source)
    assert [w.wake_signal_id for w in store.wakes.pending(thread_id=one)] == [signal.wake_signal_id]
    with monkeypatch.context() as failed:
        failed.setattr(store_wakes, "unlink_quietly", lambda path: None)
        store.wakes.mark_handled(signal.wake_signal_id, now=4.0)
    assert [w.wake_signal_id for w in store.wakes.pending(thread_id=one)] == [signal.wake_signal_id]
    store.wakes.mark_handled(signal.wake_signal_id, now=5.0)
    assert store.wakes.pending(thread_id=one) == []
