"""A08: cold (incomplete-projection) model usage reads/appends must not hold the ledger locks while scanning."""
import json
import threading

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.models import ThreadModelUsageEvent
from agent_py_agent.agent.conversation.store_usage import _thread_model_usage_event

_LEGACY_EVENTS = 1000
_WAIT_SECONDS = 10.0


def _request(thread_id, number, *, amount=7):
    bucket = {"logical_model_turn_count": 1, "physical_model_attempt_count": 1,
              "accounted_input_tokens": amount, "output_tokens": 2, "total_tokens": amount + 2,
              "status_counts": {"finished": 1}, "backends": ["test"], "models": ["test"],
              "backend_attempt_counts": {"test": 1}, "model_attempt_counts": {"test": 1},
              "usage_breakdown": {"provider": {"input_tokens": amount, "output_tokens": 2, "call_count": 1},
                                  "estimated": {"input_tokens": 3, "call_count": 1}}}
    return {"thread_id": thread_id, "event_id": f"usage-{number}", "request_id": "request",
            "run_id": "run", "task_id": "task", "source": "main", "now": number + 2,
            "model_calls": {"schema": "model_call_summary.v1", **bucket,
                            "purpose_breakdown": {"schema": "model_call_purpose_breakdown.v1", "main": bucket}}}


def _legacy_store(tmp_path):
    """A legacy flat ledger written without any projection, as left by an older release."""
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "user", "now": 1}).thread_id
    with open(store.model_usage._path(thread_id), "w", encoding="utf-8") as handle:
        for number in range(_LEGACY_EVENTS):
            event = _thread_model_usage_event(_request(thread_id, number, amount=number % 11 + 1))
            handle.write(json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
    return store, thread_id


def _pause_decoding_in(monkeypatch, owner: dict, event_id: str):
    """Block the thread recorded in owner['thread'] when it decodes event_id; other threads decode freely."""
    reached, release = threading.Event(), threading.Event()
    real = ThreadModelUsageEvent.from_dict

    def from_dict(data):
        if (threading.current_thread() is owner.get("thread") and data.get("event_id") == event_id
                and not reached.is_set()):
            reached.set()
            release.wait(_WAIT_SECONDS * 3)
        return real(data)

    monkeypatch.setattr(ThreadModelUsageEvent, "from_dict", staticmethod(from_dict))
    return reached, release


def _run(target, results, key):
    def body():
        try:
            results[key] = target()
        except BaseException as error:  # noqa: BLE001 - surfaced by the assertions below
            results[key] = error
    worker = threading.Thread(target=body, daemon=True)
    return worker


def test_cold_summary_folds_outside_the_ledger_locks(tmp_path, monkeypatch):
    store, thread_id = _legacy_store(tmp_path)
    owner, results = {}, {}
    reached, release = _pause_decoding_in(monkeypatch, owner, f"usage-{_LEGACY_EVENTS - 10}")
    reader = _run(lambda: store.model_usage.summary(thread_id), results, "summary")
    owner["thread"] = reader
    writer = _run(lambda: store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS)), results, "append")
    try:
        reader.start()
        assert reached.wait(_WAIT_SECONDS)
        writer.start()
        # The base release folded the whole ledger while holding the append-once and ledger locks.
        writer.join(_WAIT_SECONDS)
        assert not writer.is_alive()
    finally:
        release.set()
        reader.join(_WAIT_SECONDS * 3)
        writer.join(_WAIT_SECONDS * 3)
    assert isinstance(results["append"], ThreadModelUsageEvent)
    summary = results["summary"]
    assert isinstance(summary, dict)
    # The fold resumed after the concurrent append and includes it exactly once.
    exact = store.model_usage._exact_summary(thread_id)
    assert summary == exact
    assert exact["event_count"] == _LEGACY_EVENTS + 1


def test_events_report_reads_the_frozen_prefix_outside_the_ledger_locks(tmp_path, monkeypatch):
    # model_metrics._previous_totals reads every usage event through events_report once per turn.
    store, thread_id = _legacy_store(tmp_path)
    owner, results = {}, {}
    reached, release = _pause_decoding_in(monkeypatch, owner, f"usage-{_LEGACY_EVENTS - 10}")
    reader = _run(lambda: store.model_usage.events_report(thread_id), results, "report")
    owner["thread"] = reader
    writer = _run(lambda: store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS)), results, "append")
    try:
        reader.start()
        assert reached.wait(_WAIT_SECONDS)
        writer.start()
        writer.join(_WAIT_SECONDS)
        assert not writer.is_alive()
    finally:
        release.set()
        reader.join(_WAIT_SECONDS * 3)
        writer.join(_WAIT_SECONDS * 3)
    assert isinstance(results["append"], ThreadModelUsageEvent)
    events, errors = results["report"]
    assert errors == []
    # The frozen prefix plus the increment read back under the locks: every event exactly once, in ledger order.
    assert [event.event_id for event in events] == [f"usage-{number}" for number in range(_LEGACY_EVENTS + 1)]
    limited, _ = store.model_usage.events_report(thread_id, limit=5)
    assert [event.event_id for event in limited] == [f"usage-{number}" for number in range(5)]


def test_cold_append_scans_prefix_outside_the_ledger_locks_and_keeps_dedupe(tmp_path, monkeypatch):
    store, thread_id = _legacy_store(tmp_path)
    owner, results = {}, {}
    reached, release = _pause_decoding_in(monkeypatch, owner, f"usage-{_LEGACY_EVENTS - 10}")
    first = _run(lambda: store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS)), results, "first")
    owner["thread"] = first
    second = _run(lambda: store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS + 1)), results, "second")
    try:
        first.start()
        assert reached.wait(_WAIT_SECONDS)
        second.start()
        second.join(_WAIT_SECONDS)
        assert not second.is_alive()
    finally:
        release.set()
        first.join(_WAIT_SECONDS * 3)
        second.join(_WAIT_SECONDS * 3)
    assert results["first"].event_id == f"usage-{_LEGACY_EVENTS}"
    assert results["second"].event_id == f"usage-{_LEGACY_EVENTS + 1}"
    # Replays of both ids are still recognised (dedupe sees the prefix and the increment).
    assert store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS)).event_id == f"usage-{_LEGACY_EVENTS}"
    assert store.model_usage.append_once(_request(thread_id, 5, amount=6)).event_id == "usage-5"
    events, errors = store.model_usage.events_report(thread_id)
    assert errors == []
    assert sorted(event.event_id for event in events) == sorted(
        f"usage-{number}" for number in range(_LEGACY_EVENTS + 2))


def test_repeated_cold_summary_reuses_the_published_prefix(tmp_path, monkeypatch):
    store, thread_id = _legacy_store(tmp_path)
    first = store.model_usage.summary(thread_id)
    assert first == store.model_usage._exact_summary(thread_id)
    store.model_usage.append_once(_request(thread_id, _LEGACY_EVENTS))
    decoded = {"count": 0}
    real = ThreadModelUsageEvent.from_dict
    reader = threading.get_ident()

    def counting(data):
        # append_once 之后，用量来源的后台工位也会读一批；这里只数本线程这次汇总自己读的。
        decoded["count"] += threading.get_ident() == reader
        return real(data)

    monkeypatch.setattr(ThreadModelUsageEvent, "from_dict", staticmethod(counting))
    second = store.model_usage.summary(thread_id)
    monkeypatch.setattr(ThreadModelUsageEvent, "from_dict", staticmethod(real))
    assert second == store.model_usage._exact_summary(thread_id)
    assert second["event_count"] == _LEGACY_EVENTS + 1
    # Two bounded projection steps (128 rows each) plus the one new event, independent of the ledger length.
    assert decoded["count"] <= 2 * 128 + 1
