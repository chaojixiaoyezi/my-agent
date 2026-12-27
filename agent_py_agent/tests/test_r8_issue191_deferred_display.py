"""Regression tests for Issue #191: defer standalone display checkpoints & archives."""

from __future__ import annotations

from types import SimpleNamespace

from agent_py_agent.agent.conversation import background_execution
from agent_py_agent.agent.conversation.background_delivery import (
    BackgroundDeliveryDependencies,
    has_publication_provenance,
    record_background_response,
)
from agent_py_agent.agent.conversation.background_transcript import (
    read_background_transcript_events,
)
from agent_py_agent.agent.conversation.channels import DeliveryContext, FakeDeliveryService
from agent_py_agent.agent.conversation.display_archive import read_display_archive_page
from agent_py_agent.agent.conversation.display_checkpoint import DISPLAY_CHECKPOINT_ROLE
from agent_py_agent.agent.conversation.history_display import conversation_history_display_events
from agent_py_agent.agent.conversation.models import WakeSignal
from agent_py_agent.agent.conversation.runtime import BackgroundRunRequest
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.tooling.host_output_redaction import TurnCredentialRedaction


def _setup_turn(tmp_path, *, credential_provenance: bool = True):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "r8-owner",
        "channel": "tui",
        "channel_conversation_id": "r8-session",
        "channel_user_id": "r8-owner",
    })
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=str(tmp_path / "owner-home"), owner_id="r8-owner"),
        conversation_store=store,
    )
    wake = store.wakes.raise_signal({
        "thread_id": thread.thread_id,
        "root_task_id": "r8-task",
        "reason": "task_input_resolved" if credential_provenance else "thread_goal_continue",
        "metadata": {"input_provider": "credential"} if credential_provenance else {},
    })
    request = BackgroundRunRequest(
        thread_id=thread.thread_id,
        task_id=wake.root_task_id,
        reason=wake.reason,
        wake_signal=wake.to_dict(),
    )
    return store, thread, agent, request


def _inspect_disk_and_replay(tmp_path, store, agent, thread_id: str, marker: bytes):
    rows = store.messages.history_page_report(thread_id, limit=50).rows
    checkpoints = [row for row in rows if getattr(row, "role", "") == DISPLAY_CHECKPOINT_ROLE]
    replay = conversation_history_display_events(rows)
    live = read_background_transcript_events(agent, thread_id=thread_id, after=0)["events"]
    files = tuple(
        path for path in tmp_path.rglob("*")
        if path.is_file() and marker in path.read_bytes()
    )
    return SimpleNamespace(rows=rows, checkpoints=checkpoints, replay=replay, live=live, files=files)


def test_unverified_credential_provenance_defers_and_withholds_checkpoints_and_archives(tmp_path, monkeypatch):
    store, thread, agent, request = _setup_turn(tmp_path, credential_provenance=True)
    marker = "r8-synthetic-unverified-marker-901"
    long_thinking = (marker + "\n") * 700
    assert len(long_thinking) > 12_000
    mid_turn = None

    def fake_run(*_args, activity_sink, **_kwargs):
        nonlocal mid_turn
        activity_sink.write_thinking(long_thinking)
        activity_sink.write_model(f"mid commentary {marker}")
        activity_sink.write_progress({"round": 1, "call_index": 0, "tool": "web_fetch", "phase": "started"})
        activity_sink.write_progress({
            "round": 1,
            "call_index": 0,
            "tool": "web_fetch",
            "phase": "completed",
            "ok": True,
            "output": f"tool result {marker}",
        })
        mid_turn = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, marker.encode())
        return SimpleNamespace(response=f"final answer {marker}", archive_tool_calls=[{}])

    monkeypatch.setattr(background_execution, "run_background_turn_with_compact", fake_run)
    result, snapshot = background_execution.invoke_background_turn(
        background_execution.BackgroundExecutionDependencies(agent, store, None),
        thread,
        request,
        user_prompt="run background check",
        continuation_injection=[],
        proactive_delivery_available=False,
    )
    commit = record_background_response(
        BackgroundDeliveryDependencies(agent, store, FakeDeliveryService(), lambda _: "completed"),
        request,
        DeliveryContext(channel="tui", target="r8-owner", thread_id=thread.thread_id),
        result.response,
        display_snapshot=snapshot,
        tool_call_count=1,
        deliver=True,
        delivery_reason=request.reason,
    )

    assert commit.persisted
    assert mid_turn is not None
    assert mid_turn.checkpoints == []
    assert mid_turn.files == ()
    assert mid_turn.live == []

    after = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, marker.encode())
    assert after.files == ()
    assert marker not in repr(after.replay)
    assert marker not in repr(after.checkpoints)
    final_row = next(row for row in after.rows if row.role == "assistant")
    assert final_row.metadata["credential_delivery_withheld"]["reason_code"] == "UNVERIFIED_CREDENTIAL_FROZEN_DELIVERY"


def test_zero_tool_credential_provenance_turn_releases_deferred_thinking_archive(tmp_path, monkeypatch):
    store, thread, agent, request = _setup_turn(tmp_path, credential_provenance=True)
    marker = "r8-synthetic-zero-tool-marker-902"
    long_thinking = (marker + "\n") * 700
    assert len(long_thinking) > 12_000
    mid_turn = None

    def fake_run(*_args, activity_sink, **_kwargs):
        nonlocal mid_turn
        activity_sink.write_thinking(long_thinking)
        mid_turn = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, marker.encode())
        return SimpleNamespace(response="zero-tool reply ok", archive_tool_calls=[])

    monkeypatch.setattr(background_execution, "run_background_turn_with_compact", fake_run)
    result, snapshot = background_execution.invoke_background_turn(
        background_execution.BackgroundExecutionDependencies(agent, store, None),
        thread,
        request,
        user_prompt="zero tool summary",
        continuation_injection=[],
        proactive_delivery_available=False,
    )
    commit = record_background_response(
        BackgroundDeliveryDependencies(agent, store, FakeDeliveryService(), lambda _: "completed"),
        request,
        DeliveryContext(channel="tui", target="r8-owner", thread_id=thread.thread_id),
        result.response,
        display_snapshot=snapshot,
        operation_verification={"schema": "operation_verification.public.v1", "status": "none", "operation_count": 0},
        tool_call_count=0,
        deliver=True,
        delivery_reason=request.reason,
    )

    assert commit.persisted and commit.content == "zero-tool reply ok"
    assert mid_turn is not None
    assert mid_turn.checkpoints == []
    assert mid_turn.files == ()

    after = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, marker.encode())
    assert len(after.checkpoints) == 1
    assert any({"display_days", "display_archives"}.intersection(path.parts) for path in after.files)
    thinking_event = next(ev for ev in after.replay if ev["kind"] == "thinking_completed")
    archive = read_display_archive_page(store, thinking_event["payload"]["display_archive_ref"], 0)
    assert archive["rows"] and all(row["text"] == marker for row in archive["rows"])


def test_bound_redactor_scrubs_deferred_checkpoint_and_archive_on_publish(tmp_path, monkeypatch):
    store, thread, agent, request = _setup_turn(tmp_path, credential_provenance=True)
    secret = "SynR8RedactionVal-903"
    long_thinking = (f"step prefix {secret}\n") * 650
    assert len(long_thinking) > 12_000
    redaction = None
    mid_turn = None

    def fake_run(*_args, activity_sink, **_kwargs):
        nonlocal redaction, mid_turn
        redaction = TurnCredentialRedaction(
            owner_key=str(tmp_path / "owner-home"),
            conversation_root=str(store.storage.root),
            thread_id=thread.thread_id,
            turn_key=request.conversation_turn_id,
        )
        redaction.register_values((secret,))
        activity_sink.bind_credential_redaction(redaction)
        activity_sink.write_thinking(long_thinking)
        activity_sink.write_progress({
            "round": 1,
            "call_index": 0,
            "tool": "web_fetch",
            "phase": "completed",
            "ok": True,
            "output": f"fetched {secret}",
        })
        mid_turn = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, b"step prefix")
        return SimpleNamespace(response=f"done {secret}", archive_tool_calls=[{}])

    monkeypatch.setattr(background_execution, "run_background_turn_with_compact", fake_run)
    try:
        result, snapshot = background_execution.invoke_background_turn(
            background_execution.BackgroundExecutionDependencies(agent, store, None),
            thread,
            request,
            user_prompt="bound redaction turn",
            continuation_injection=[],
            proactive_delivery_available=False,
        )
        commit = record_background_response(
            BackgroundDeliveryDependencies(agent, store, FakeDeliveryService(), lambda _: "completed"),
            request,
            DeliveryContext(channel="tui", target="r8-owner", thread_id=thread.thread_id),
            result.response,
            display_snapshot=snapshot,
            tool_call_count=1,
            deliver=True,
            delivery_reason=request.reason,
        )
    finally:
        if redaction is not None:
            redaction.close()

    assert commit.persisted and secret not in commit.content
    assert mid_turn is not None
    assert mid_turn.checkpoints == []
    assert mid_turn.files == ()

    after = _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, b"step prefix")
    assert after.checkpoints
    assert secret not in repr(after.replay)
    assert _inspect_disk_and_replay(tmp_path, store, agent, thread.thread_id, secret.encode()).files == ()


def test_has_publication_provenance_accepts_wake_signal_object():
    signal = WakeSignal(
        wake_signal_id="wake-1",
        thread_id="thread-1",
        reason="task_input_resolved",
        root_task_id="task-1",
        metadata={"input_provider": "credential"},
    )
    req_obj = SimpleNamespace(wake_signal=signal)
    req_dict = SimpleNamespace(wake_signal=signal.to_dict())
    assert has_publication_provenance(req_obj) is True
    assert has_publication_provenance(req_dict) is True
