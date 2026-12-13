"""停掉同一根任务后，已结案的后台观察不反复领取，下一份工作仍按原车道执行。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    ConversationStore,
)
from agent_py_agent.agent.conversation import runtime as rt
from agent_py_agent.agent.conversation.models import BackgroundMainAgentReport
from agent_py_agent.agent.settings import AgentConfig


def _case(tmp_path, monkeypatch, channel="internal", status="cancelled"):
    provider, owner = ("local", "main") if channel == "internal" else ("feishu", "ou_synthetic")
    store = ConversationStore(tmp_path / provider / owner / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": owner, "channel_user_id": owner, "channel": channel,
        "channel_conversation_id": "synthetic-room", "now": 1.0,
    }).thread_id
    store.tasks.bind({"thread_id": thread, "task_id": "root", "now": 1.0})
    store.tasks.update_status({"task_id": "root", "status": status, "now": 2.0})
    calls = []
    child = SimpleNamespace(id="child", status="DONE", root_id="root", capability_requests=[], capability_gaps=[])
    agent = SimpleNamespace(config=AgentConfig(model_backend="echo"), conversation_store=store,
                            subagents=SimpleNamespace(load=lambda _key: child))

    def run(request):
        calls.append(request)
        return BackgroundMainAgentReport(
            request["thread_id"], request["task_id"], request["reason"], "ok",
            request["route_channel"], request["route_target"], request["now"],
        )

    def build(repository):
        agent.conversation_store = repository
        runtime = BackgroundMainAgentRuntime(agent=agent, store=repository)
        monkeypatch.setattr(runtime, "run_once", run)
        return BackgroundMainAgentScheduler({"runtime": runtime, "store": repository})

    return thread, store, build(store), calls, build


def _append(store, thread, *kinds, root="root"):
    return [store.observations.append({
        "thread_id": thread, "event_type": kind, "root_task_id": root, "source_agent_id": "child",
        "requires_main_agent": True, "now": 3.0 + i / 100.0, "metadata": {"status": "DONE"},
    }) for i, kind in enumerate(kinds)]


def _pending(store, thread):
    return [item.observation_id for item in store.observations.unhandled_requiring_main(limit=0, thread_id=thread)]


_PAIR = ("subagent_runner_finished", "subagent_activity_notice")


@pytest.mark.parametrize("channel", ["internal", "feishu"])
@pytest.mark.parametrize("incoming", ["incoming_channel_message", "task_input_resolved", "due"])
def test_settled_mixed_lifecycle_never_reclaims_or_delays_new_work(tmp_path, monkeypatch, channel, incoming):
    thread, store, scheduler, calls, build = _case(tmp_path, monkeypatch, channel)
    _append(store, thread, *_PAIR)
    assert scheduler.ready_thread_ids(now=4) == (thread,)
    assert scheduler.tick_thread(thread, now=4) == []
    claim = store.claims.load(thread)
    assert claim["last_runtime_facts"]["admission"] == "terminal_task_link"
    assert _pending(store, thread) == []
    assert scheduler.ready_thread_ids(now=5) == ()
    for t in (6, 7, 8):
        assert scheduler.tick_thread(thread, now=t) == []
        assert store.observations._index.last_work["json_decodes"] == 0
    assert not calls and store.claims.load(thread) == claim

    writer = ConversationStore(store.storage.root)
    assert build(writer).ready_thread_ids(now=9) == ()
    writer.tasks.bind({"thread_id": thread, "task_id": "new", "now": 9.0})
    if incoming == "due":
        policy = writer.progress.create({"thread_id": thread, "task_id": "new", "interval_seconds": 1, "now": 9.0})
        assert scheduler.tick_thread(thread, now=9.99) == []
    else:
        writer.threads.record_user_activity(thread, request_id="new-input", now=10.0)
        wake = writer.wakes.raise_signal({
            "thread_id": thread, "reason": incoming, "root_task_id": "new", "now": 10.0,
        })
    assert scheduler.ready_thread_ids(now=10) == (thread,)
    assert len(scheduler.tick_thread(thread, now=10)) == 1
    assert [request["task_id"] for request in calls] == ["new"]
    if incoming == "due":
        assert store.progress.load(policy.policy_id).next_due_at > 10
    else:
        assert store.wakes.pending_one(wake.wake_signal_id) is None
    assert store.tasks.load("root").status == "cancelled"


def test_terminal_lookup_does_not_expand_archived_history_or_reack_other_events(tmp_path, monkeypatch):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)
    store.observations.append({"thread_id": thread, "event_type": "history", "now": 1.0})
    selected, = _append(store, thread, _PAIR[0])
    original = store.observations.recent_report
    unbounded = []

    def track(*args, **kwargs):
        if not kwargs.get("limit") and not kwargs.get("observation_ids"):
            unbounded.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(store.observations, "recent_report", track)
    assert scheduler.tick_thread(thread, now=4) == []
    assert not calls and not unbounded
    rows, errors = original(thread, limit=0)
    assert not errors and [e.observation_id for e in rows if e.handled_at] == [selected.observation_id]


@pytest.mark.parametrize("case", ["unknown", "mixed_unknown", "active", "recovery", "busy", "stop"])
def test_never_infer_terminal_source_from_empty_report(tmp_path, monkeypatch, case):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch, status="active" if case == "active" else "cancelled")
    kinds = {"unknown": ("unclassified",), "mixed_unknown": (_PAIR[0], "unclassified")}.get(case, _PAIR)
    original = _append(store, thread, *kinds)
    if case == "recovery":
        monkeypatch.setattr(scheduler._recovery_guard, "block_for_task", lambda task_id: {"reason": "pending"})
    elif case == "busy":
        monkeypatch.setattr(store.claims, "acquire", lambda request: None)
    elif case == "stop":
        monkeypatch.setattr(rt, "current_slice_stopping", lambda: True)
    reports = scheduler.tick_thread(thread, now=4)
    if case == "active":
        assert len(reports) == len(calls) == 1
        assert calls[0]["reason"] == "observation_requires_main_agent" and calls[0]["wake_signal"] is None
        assert not _pending(store, thread)
    else:
        assert not calls and not reports
        assert set(_pending(store, thread)) == {event.observation_id for event in original}


@pytest.mark.parametrize("change", ["new", "reopen", "finish_lost", "linked_wake", "recovery", "restart", "stop", "next_claim"])
def test_claim_boundary_rechecks_source_and_does_not_ack_unseen_or_live_work(tmp_path, monkeypatch, change):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)
    if change == "linked_wake":
        event, wake = store.wakes.append_observation({
            "thread_id": thread, "event_type": _PAIR[0], "root_task_id": "root", "requires_main_agent": True,
            "source_agent_id": "child", "metadata": {"status": "DONE"},
        }, {"thread_id": thread, "root_task_id": "root", "reason": _PAIR[0]})
        with monkeypatch.context() as patch:
            patch.setattr(store.wakes, "_mark_observations_handled", lambda *a, **kw: None)
            store.wakes.mark_handled(wake.wake_signal_id)
        events = [event, *_append(store, thread, _PAIR[1])]
    else:
        events = _append(store, thread, *_PAIR)
    late = []
    finish = store.claims.finish

    def race(request):
        receipt = finish(request)
        if change == "new":
            late.extend(_append(store, thread, _PAIR[0]))
        elif change == "reopen":
            store.tasks.update_status({"task_id": "root", "status": "active", "now": 5.0})
        elif change == "finish_lost":
            return None
        elif change == "next_claim":
            assert store.claims.acquire({"thread_id": thread, "task_id": "new", "reason": "new", "now": 5.0})
        elif change == "recovery":
            monkeypatch.setattr(scheduler._recovery_guard, "block_for_task", lambda task_id: {"reason": "pending"})
        elif change == "restart":
            monkeypatch.setattr(rt, "current_slice_restart_parked", lambda: True)
        elif change == "stop":
            monkeypatch.setattr(rt, "current_slice_stopping", lambda: True)
        else:
            monkeypatch.setattr(store.wakes, "pending_one", lambda key: wake if key == wake.wake_signal_id else None)
        return receipt

    monkeypatch.setattr(store.claims, "finish", race)
    assert scheduler.tick_thread(thread, now=4) == []
    assert not calls
    pending = _pending(store, thread)
    if change == "new":
        assert pending == [late[0].observation_id]
    elif change == "linked_wake":
        assert events[0].observation_id in pending
    else:
        assert set(pending) == {event.observation_id for event in events}


def test_ack_write_failure_retries_exact_batch_without_another_model_turn(tmp_path, monkeypatch):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)
    pair = _append(store, thread, *_PAIR)

    def fail(*args, **kwargs):
        raise OSError("synthetic ack pending")

    with monkeypatch.context() as patch:
        patch.setattr(store.observations._index, "_append", fail)
        with pytest.raises(OSError, match="synthetic ack pending"):
            scheduler.tick_thread(thread, now=4)
    assert set(_pending(store, thread)) == {item.observation_id for item in pair}
    assert scheduler.tick_thread(thread, now=5) == []
    assert not _pending(store, thread) and not calls


@pytest.mark.parametrize("case", ["open", "active", "unreadable", "capability", "unknown_source", "incomplete"])
def test_mixed_coverage_cannot_discard_actionable_or_unknown_events(tmp_path, monkeypatch, case):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)
    manager = scheduler.runtime.agent.subagents
    child = manager.load("child")
    kinds = (*_PAIR, "subagent_capability_request_open") if case == "capability" else _PAIR
    events = _append(store, thread, *kinds)
    if case == "open":
        child.capability_gaps = [SimpleNamespace(status="OPEN")]
    elif case == "active":
        child.status = "RUNNING"
    elif case == "unreadable":
        def unavailable(_key):
            raise OSError("busy")

        manager.load = unavailable
    elif case == "unknown_source":
        child.root_id = "other"
    elif case == "incomplete":
        original = store.observations.unhandled_requiring_main_report

        def partial(*args, **kwargs):
            if "observation_ids" in kwargs:
                return events, [{"reason": "pending"}]
            return original(*args, **kwargs)

        monkeypatch.setattr(store.observations, "unhandled_requiring_main_report", partial)
    assert scheduler.tick_thread(thread, now=4) == []
    assert not calls and set(_pending(store, thread)) == {item.observation_id for item in events}


def test_exact_pending_selector_keeps_whole_thread_cache_and_other_pending_ids(tmp_path, monkeypatch):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)
    events = _append(store, thread, *(_PAIR * 21))
    ids = [item.observation_id for item in events]
    assert _pending(store, thread) == ids
    check = store.observations.unhandled_requiring_main_report
    subset, errors = check(thread, observation_ids=(ids[1], ids[1], ids[-1], "absent"))
    assert not errors and [item.observation_id for item in subset] == [ids[1], ids[-1]]
    assert store.observations._index.last_work["json_decodes"] == 2
    assert check(thread, observation_ids=("absent",)) == ([], [])
    assert _pending(store, thread) == ids
    store.observations.mark_handled([ids[1]], now=4)
    assert check(thread, observation_ids=(ids[1],)) == ([], [])
    assert _pending(store, thread) == ids[:1] + ids[2:]
    assert not calls


@pytest.mark.parametrize("status", ["DONE", "RUNNING", ""])
def test_absent_child_requires_archived_completion_evidence(tmp_path, monkeypatch, status):
    thread, store, scheduler, calls, _ = _case(tmp_path, monkeypatch)

    def archived(_key):
        raise FileNotFoundError("removed after retention")

    scheduler.runtime.agent.subagents.load = archived
    _append(store, thread, _PAIR[0])
    store.observations.append({
        "thread_id": thread, "event_type": _PAIR[1], "source_agent_id": "child", "root_task_id": "root",
        "requires_main_agent": True, "now": 5.0, "metadata": {"status": status},
    })
    assert scheduler.tick_thread(thread, now=6) == []
    assert not calls and len(_pending(store, thread)) == (0 if status == "DONE" else 2)
