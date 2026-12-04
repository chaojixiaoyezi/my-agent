"""规范会话冷转的日历、大小和旧读口行为回归。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.context_compactor import RuntimeCompactPolicy
from agent_py_agent.agent.common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
)
from agent_py_agent.agent.conversation import compact, compact_checkpoint
from agent_py_agent.agent.conversation.message_scan import TranscriptReader, transcript_manifest
from agent_py_agent.agent.conversation.models import ConversationCompactCommit, MessageLogEntry
from agent_py_agent.agent.gateway_parts.owner_conversation_store import (
    owner_conversation_store_from_config,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home


def _day(day):
    return datetime(2026, 8, day, tzinfo=UTC).timestamp()


def _owner_store(root, identity):
    resolved = resolve_owner_home(root, identity)
    home = SimpleNamespace(owner_home_dir=resolved.home_dir, owner_compact_dir=resolved.home_dir / "compact")
    store = owner_conversation_store_from_config(SimpleNamespace(), home, initialize=True)
    agent = SimpleNamespace(home_paths=home, backend=SimpleNamespace(name="test", model_name="test-model"))
    return store, agent


def _legacy_messages(store, thread, channel, schedule, *, body_chars):
    messages = [
        MessageLogEntry(
            message_id=f"msg-{number}", thread_id=thread.thread_id, role="user",
            content=f"{number}:" + "x" * body_chars, channel=channel,
            metadata={"dedupe_key": f"message-{number}"}, created_at=timestamp,
        )
        for number, timestamp in enumerate(schedule)
    ]
    path = store.storage.message_path(thread.thread_id)
    with locked_json_path(path):
        append_private_jsonl_records_unlocked(path, [entry.to_dict() for entry in messages])
    return messages


def _policy():
    return RuntimeCompactPolicy(
        context_window_tokens=1000, trigger_percent=90, trigger_tokens=900,
        recovery_target_percent=60, recovery_target_tokens=600, allow_persistent_apply=True,
        recent_tail_max_turns=4, recent_tail_tokens=100, failure_threshold=3, failure_cooldown_seconds=300.0,
    )


def _publish(store, agent, thread, messages, *, boundary_at, now, period, max_bytes):
    through = store.messages.byte_offset_after(thread.thread_id, messages[boundary_at].message_id)
    prefix = tuple(messages[:boundary_at + 1])
    tail = tuple(messages[boundary_at + 1:])
    summary = "会话已覆盖"
    checkpoint_id = compact_checkpoint.write_compact_checkpoint(
        agent, compact_checkpoint.CompactCheckpointRequest(
            thread=thread, summary=summary, operation_evidence={}, compact_rows=prefix,
            retained_tail=tail, source_end_byte_offset=through,
            projected_tokens_before=900, projected_tokens_after=300, policy=_policy(), forced=False,
        ),
    )
    return store.threads.update_compact_state(
        thread.thread_id,
        commit=ConversationCompactCommit(
            summary=summary, operation_evidence={}, checkpoint_id=checkpoint_id,
            compacted_through_message_id=messages[boundary_at].message_id,
            compacted_through_byte_offset=through, source_messages=len(prefix), source_tool_pairs=0,
        ),
        expected_generation=thread.compact_generation,
        compact_root=agent.home_paths.owner_compact_dir,
        cold_segment_period=period,
        cold_segment_max_bytes=max_bytes,
        now=now,
    )


def _segments(path):
    directory = path.parent / "archive" / path.stem
    return [item.read_bytes() for item in sorted(directory.glob("seg-*.jsonl"))]


@pytest.mark.parametrize(("identity", "channel"), [
    (OwnerIdentity.local_main(), "tui"),
    (OwnerIdentity.provider_user("feishu", "scope"), "feishu"),
])
@pytest.mark.parametrize(("period", "old_days"), [
    ("day", (8, 9, 10)),
    ("week", (8, 9)),
])
def test_closed_calendar_prefix_preserves_order_bytes_and_current_tail(tmp_path, identity, channel, period, old_days):
    store, agent = _owner_store(tmp_path, identity)
    thread = store.threads.get_or_create({"canonical_user_id": identity.owner_id, "now": _day(8)})
    # 8 日周六、9 日周日、10 日周一。当前期或未知时间挡住按日历冷转的后续行。
    schedule = [_day(8)] * 25 + [_day(9)] * 25 + [_day(10)] * 25 + [0.0] + [_day(11)] * 90
    messages = _legacy_messages(store, thread, channel, schedule, body_chars=400)
    path = store.storage.message_path(thread.thread_id)
    original = path.read_bytes()
    _publish(store, agent, thread, messages, boundary_at=90, now=_day(11), period=period, max_bytes=4096)

    segments = _segments(path)
    assert segments and all(len(raw) <= 4096 for raw in segments)
    assert b"".join(segments) + path.read_bytes() == original
    assert transcript_manifest(path)["cold_message_count"] == len(old_days) * 25
    segment_days = [{datetime.fromtimestamp(json.loads(line)["created_at"], UTC).day
                     for line in raw.splitlines()} for raw in segments]
    assert set().union(*segment_days) == set(old_days)
    if period == "day":
        assert all(len(days) == 1 for days in segment_days)
    else:
        assert any(days == {8, 9} for days in segment_days)
    with TranscriptReader(path) as reader:
        assert reader.read() == original
    for row in (messages[0], messages[-1]):
        found, errors = store.messages.by_id_report(thread.thread_id, row.message_id)
        assert not errors and found == row
    assert store.messages.append_once(messages[0].to_dict(), dedupe_key="message-0") == messages[0]


@pytest.mark.parametrize(("config_bytes", "segment_bytes"), [
    (50 * 1024 * 1024, 1024 * 1024),
    (256 * 1024, 256 * 1024),
])
def test_compact_commit_uses_configured_cap_within_reader_window(tmp_path, config_bytes, segment_bytes):
    store, agent = _owner_store(tmp_path, OwnerIdentity.local_main())
    thread = store.threads.get_or_create({"canonical_user_id": "main", "now": _day(8)})
    messages = _legacy_messages(store, thread, "tui", [_day(8)] * 146, body_chars=8_000)
    path = store.storage.message_path(thread.thread_id)
    original = path.read_bytes()
    agent.config = AgentConfig(cold_segment_period="day", cold_segment_max_bytes=config_bytes)
    result = compact._commit_compact_candidate(
        compact._CompactRunRequest(
            agent=agent, store=store, thread=thread, current_prompt="", pending=messages, policy=_policy(),
            projected_tokens=900, forced=False, attempted_at=_day(8), operation_id="test-cold-cap",
        ),
        compact._CompactCandidate(
            summary="会话已覆盖", operation_evidence={}, compact_rows=messages[:-1],
            retained_tail=messages[-1:], projected_tokens_after=300,
        ),
    )
    assert result.compacted
    segments = _segments(path)
    assert sum(map(len, segments)) > 1024 * 1024
    assert all(len(raw) <= segment_bytes for raw in segments)
    assert b"".join(segments) + path.read_bytes() == original
