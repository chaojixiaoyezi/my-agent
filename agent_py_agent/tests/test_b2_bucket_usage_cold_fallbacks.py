"""A08 semantics: the off-lock cold paths fall back to the original locked scan and never zero-fill."""
import json
import os

import pytest

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_usage import ModelUsageStore, _thread_model_usage_event
from agent_py_agent.agent.runtime_errors import DataCorruptionError

_EVENTS = 300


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


def _legacy_store(tmp_path, *, tail=b"", corrupt_at=None):
    store = ConversationStore(tmp_path / "conversations")
    thread_id = store.threads.get_or_create({"canonical_user_id": "user", "now": 1}).thread_id
    path = store.model_usage._path(thread_id)
    with open(path, "wb") as handle:
        for number in range(_EVENTS):
            if number == corrupt_at:
                handle.write(b"{not json\n")
                continue
            event = _thread_model_usage_event(_request(thread_id, number, amount=number % 11 + 1))
            handle.write((json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode())
        handle.write(tail)
    return store, thread_id, path


def _swap_inode(path):
    replacement = path.with_name(path.name + ".swap")
    replacement.write_bytes(path.read_bytes())
    os.chmod(replacement, 0o600)
    os.replace(replacement, path)


def test_generation_change_between_passes_uses_the_original_locked_scan(tmp_path, monkeypatch):
    store, thread_id, path = _legacy_store(tmp_path)
    usage = store.model_usage
    # Every pass hands its usage-source intent to the background drain, whose repair advances this same projection
    # (128 rows a beat) between and inside the calls below; under load it completes the projection before a call and
    # that call takes the hot path. Leave the intents to maintenance, as a full drain queue does, so only the passes
    # under test move the projection.
    monkeypatch.setattr(usage, "_refresh_usage_source", lambda *intent: None)
    real_prefix = ModelUsageStore._cold_append_prefix
    calls = {"count": 0}

    def prefix_then_new_generation(self, snapshot, snapshot_request, generation):
        result = real_prefix(self, snapshot, snapshot_request, generation)
        calls["count"] += 1
        _swap_inode(path)  # what a concurrent seal/recovery looks like to the frozen generation check
        return result

    monkeypatch.setattr(ModelUsageStore, "_cold_append_prefix", prefix_then_new_generation)
    # A replay of a prefix event is still recognised and nothing is appended twice.
    assert usage.append_once(_request(thread_id, 7, amount=8)).event_id == "usage-7"
    assert calls["count"] == 1
    assert usage.append_once(_request(thread_id, _EVENTS)).event_id == f"usage-{_EVENTS}"
    with pytest.raises(DataCorruptionError):
        usage.append_once(_request(thread_id, 7, amount=99))
    # Every call above crossed a generation change between its two passes (each swap resets the projection).
    assert calls["count"] == 3
    events, errors = usage.events_report(thread_id)
    assert errors == []
    assert [event.event_id for event in events] == [f"usage-{number}" for number in range(_EVENTS + 1)]


def test_torn_tail_keeps_the_original_errors(tmp_path):
    store, thread_id, _ = _legacy_store(tmp_path, tail=b'{"thread_id": "torn')
    usage = store.model_usage
    with pytest.raises(DataCorruptionError):
        usage.summary(thread_id)
    events, errors = usage.events_report(thread_id)
    assert len(events) == _EVENTS
    assert len(errors) == 1


def test_corrupt_prefix_row_is_reported_never_zero_filled(tmp_path):
    store, thread_id, _ = _legacy_store(tmp_path, corrupt_at=_EVENTS // 2)
    usage = store.model_usage
    with pytest.raises(DataCorruptionError):
        usage.summary(thread_id)
    with pytest.raises(DataCorruptionError):
        usage.append_once(_request(thread_id, _EVENTS))
    events, errors = usage.events_report(thread_id)
    assert len(events) == _EVENTS - 1
    assert len(errors) == 1
    limited, limited_errors = usage.events_report(thread_id, limit=3)
    assert [event.event_id for event in limited] == ["usage-0", "usage-1", "usage-2"]
    assert limited_errors == []
