from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_execution
from agent_py_agent.agent.conversation.background_delivery import (
    BackgroundDeliveryDependencies,
    cached_owner_delivery,
    frozen_owner_delivery,
    record_background_response,
)
from agent_py_agent.agent.conversation.background_transcript import (
    read_background_transcript_events,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext, FakeDeliveryService
from agent_py_agent.agent.conversation.display_archive import read_display_archive_page
from agent_py_agent.agent.conversation.history_display import conversation_history_display_events
from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.tooling.host_output_redaction import TurnCredentialRedaction


@pytest.mark.parametrize("outcome", ["frozen", "verified", "ordinary"])
def test_credential_provenance_display_deferral(tmp_path, monkeypatch, outcome):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "w17-owner", "channel": "tui",
        "channel_conversation_id": "w17-session", "channel_user_id": "w17-owner",
    })
    agent = SimpleNamespace(conversation_store=store)
    wake = store.wakes.raise_signal({
        "thread_id": thread.thread_id, "root_task_id": "w17-task",
        "reason": "scheduled_progress_report",
    })
    if outcome != "ordinary":
        wake = store.wakes.cache_delivery(wake.wake_signal_id, {
            "schema_version": "wake-owner-delivery.v2",
            "reason": wake.reason, "task_id": wake.root_task_id, "content": "合成冻结投递",
            "message_metadata": {"credential_delivery_scoped": True},
        })
        assert wake is not None
    request = BackgroundRunRequest(
        thread_id=thread.thread_id, task_id=wake.root_task_id,
        wake_signal=wake.to_dict(),
    )
    marker = "w17-synthetic-display-marker"
    body = (marker + "\n") * 600
    redaction = None
    before = None

    def inspect_display():
        messages = store.messages.history_page_report(thread.thread_id, limit=50).rows
        replay = conversation_history_display_events(messages)
        live = read_background_transcript_events(agent, thread_id=thread.thread_id, after=0)["events"]
        artifacts = tuple(
            path for path in tmp_path.rglob("*")
            if path.is_file() and marker.encode() in path.read_bytes()
        )
        return SimpleNamespace(messages=messages, replay=replay, live=live, files=artifacts)

    def run(*_args, activity_sink, **_kwargs):
        nonlocal before
        activity_sink.write_thinking(body)
        before = inspect_display()
        return SimpleNamespace(response="合成回合完毕", archive_tool_calls=[{}])

    monkeypatch.setattr(background_execution, "run_background_turn_with_compact", run)
    result, snapshot = background_execution.invoke_background_turn(
        background_execution.BackgroundExecutionDependencies(agent, store, None),
        thread, request, user_prompt="合成回合", continuation_injection=[],
        proactive_delivery_available=False,
    )
    frozen = None
    if outcome == "frozen":
        cached = cached_owner_delivery(wake)
        assert cached is not None
        frozen = frozen_owner_delivery(cached)
    if outcome == "verified":
        redaction = TurnCredentialRedaction(
            owner_key="w17-owner", conversation_root=str(store.storage.root),
            thread_id=thread.thread_id, turn_key=request.conversation_turn_id,
        )
        redaction.register_values(("w17-separate-synthetic-redaction-value",))
    try:
        commit = record_background_response(
            BackgroundDeliveryDependencies(agent, store, FakeDeliveryService(), lambda _: "completed"),
            request, DeliveryContext(channel="tui", target="w17-owner", thread_id=thread.thread_id),
            frozen.content if frozen is not None else result.response,
            display_snapshot=snapshot, tool_call_count=1, deliver=True,
            delivery_reason=request.reason, frozen_retry=frozen,
        )
    finally:
        if redaction is not None:
            redaction.close()

    assert commit.persisted
    after = inspect_display()
    assert before is not None
    if outcome == "frozen":
        row = next(row for row in after.messages if row.role == "assistant")
        assert row.metadata["credential_delivery_withheld"]["reason_code"] == "UNVERIFIED_CREDENTIAL_FROZEN_DELIVERY"

    if outcome == "ordinary":
        assert marker in repr(before.replay)
        assert _marked_archive(store, before.live, marker)
        assert before.files
    elif outcome == "verified":
        assert _visible_marker_ports(before, marker) == []
    else:
        assert {
            "before": _visible_marker_ports(before, marker),
            "after": _visible_marker_ports(after, marker),
        } == {"before": [], "after": []}

    if outcome != "frozen":
        assert sum(event["kind"] == "thinking_completed" and marker in repr(event) for event in after.replay) == 1
        assert _marked_archive(store, after.live, marker)


def _marked_archive(store, events, marker):
    completed = [event for event in events if event["kind"] == "thinking_completed" and marker in repr(event)]
    assert len(completed) == 1
    reference = completed[0]["payload"]["display_archive_ref"]
    archive = read_display_archive_page(store, reference, 0)
    return archive["rows"] and all(row["kind"] == "thinking" and row["text"] == marker for row in archive["rows"])


def _visible_marker_ports(display, marker):
    ports = [
        port for port, rows in (("checkpoint", display.messages), ("replay", display.replay), ("live", display.live))
        if marker in repr(rows)
    ]
    if any({"display_days", "display_archives"}.intersection(path.parts) for path in display.files):
        ports.append("archive")
    if display.files:
        ports.append("disk")
    return ports
