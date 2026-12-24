"""验证历史覆盖如何阻断同一请求的首次写入和模型调用。"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import request_context, request_execution
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_opus60_p2_control_and_compact import (
    _append_user,
    _load,
    _loaded_contents,
    _queue_repair,
    _transcript_count,
)


@pytest.mark.parametrize("repair_kind", ["legacy_file", "ledger_row"])
def test_complete_repair_between_freeze_and_append_cannot_hide_transcript_change(tmp_path, repair_kind):
    fixture = _history_request(tmp_path)
    frozen = _load(fixture)
    repair = _queue_repair(fixture, repair_kind)
    pending = _load(fixture)
    assert pending.coverage == "partial" and repair not in _loaded_contents(pending)
    assert _transcript_count(fixture, repair) == 0
    with pytest.raises(GatewayHistoryPreparationPending) as withheld:
        request_execution._require_gateway_history_coverage(fixture.context, pending, deferred=True)
    assert withheld.value.retryable and not withheld.value.progressed
    # 维护返回的是本轮领取的任务数，旧文件迁移和原文补交可能跨多个切片。
    deadline = time.monotonic() + 5
    store = fixture.agent.conversation_store
    while (repair_state := request_context.history_repair_status(store, fixture.thread_id))["status"] != "ready":
        assert repair_state["status"] in {"queued", "running", "backoff"}, repair_state
        assert time.monotonic() < deadline, repair_state
        if request_context.maintain_gateway_history_repairs(limit=4) == 0:
            time.sleep(0.02)
    assert _transcript_count(fixture, repair) == 1
    with pytest.raises(GatewayHistoryPreparationPending) as changed:
        _append_user(fixture, frozen)
    assert changed.value.progress["preflight_reason"] == "canonical_history_changed"
    assert _transcript_count(fixture, "新的用户消息") == 0
    fresh = _load(fixture)
    assert _loaded_contents(fresh).count(repair) == 1
    assert _append_user(fixture, fresh)
    assert _append_user(fixture, _load(fixture))
    assert _transcript_count(fixture, "新的用户消息") == 1


def test_message_writer_rechecks_revision_inside_canonical_lock(tmp_path, monkeypatch):
    fixture = _history_request(tmp_path)
    messages = fixture.agent.conversation_store.messages
    frozen = _load(fixture)
    original = messages.append

    def changed(request, **kwargs):
        if kwargs.get("expected_history_revision") is not None:
            original({"thread_id": fixture.thread_id, "role": "assistant", "content": "concurrent original write"})
        return original(request, **kwargs)

    monkeypatch.setattr(messages, "append", changed)
    with pytest.raises(GatewayHistoryPreparationPending) as failure:
        _append_user(fixture, frozen)
    assert failure.value.progress["preflight_reason"] == "canonical_history_changed"
    assert _transcript_count(fixture, "concurrent original write") == 1
    assert _transcript_count(fixture, "新的用户消息") == 0


def test_incompatible_ledger_is_partial_without_repair_on_read(tmp_path):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        fixture = _history_request(tmp_path)
        store = fixture.agent.conversation_store
        ledger = GatewayHistoryLedger(store)
        with closing(sqlite3.connect(ledger.path)) as connection:
            connection.execute("DROP TABLE IF EXISTS repairs")
            connection.commit()
        before = {path.name: path.read_bytes() for path in ledger.path.parent.glob(".gateway-history.sqlite3*")}
        frozen = _load(fixture)
        after = {path.name: path.read_bytes() for path in ledger.path.parent.glob(".gateway-history.sqlite3*")}
        assert frozen.coverage == "partial" and frozen.history_repair_progress["history_repair_cause"] == "history_state_unreadable"
        assert before == after


def test_blank_compaction_keeps_previous_checkpoint_bytes_and_message_position(tmp_path):
    from agent_py_agent.agent.conversation.compact import (
        ConversationCompactOptions,
        prepare_conversation_context,
    )
    from agent_py_agent.agent.conversation.compact_checkpoint import _compact_root
    from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
    from agent_py_agent.tests.test_gateway_conversation_compact import _agent, _SummaryBackend
    from agent_py_agent.tests.test_opus60_p2_control_and_compact import _seeded_thread

    agent = _agent(tmp_path, context_tokens=20_000)
    agent.backend = _SummaryBackend()
    thread = _seeded_thread(agent, "checkpoint-proof")
    store = agent.conversation_store
    committed = prepare_conversation_context(agent, store, thread, options=ConversationCompactOptions(
        current_prompt="继续", force=True))
    thread = committed.thread
    assert committed.compacted and thread.compact_checkpoint_id
    root = _compact_root(agent, thread.thread_id)
    hot = root / "conversations" / f"{thread.thread_id}.jsonl"
    for role in ("user", "assistant"):
        store.messages.append({"thread_id": thread.thread_id, "role": role, "content": ("新材料" * 1200)})
    thread = store.threads.require(thread.thread_id)
    signature = (hot.stat().st_ino, hot.read_bytes())
    revision = store.messages.history_revision(thread.thread_id)
    with pytest.raises(ConversationCompactError) as caught:
        prepare_conversation_context(agent, store, thread,
            options=ConversationCompactOptions(current_prompt="继续", force=True),
            summarizer=lambda *args, **kwargs: "  \n ")
    assert caught.value.code == "COMPACT_EMPTY_SUMMARY"
    after = store.threads.require(thread.thread_id)
    assert (after.compact_checkpoint_id, after.compact_generation, after.summary) == (
        thread.compact_checkpoint_id, thread.compact_generation, thread.summary)
    assert (hot.stat().st_ino, hot.read_bytes()) == signature
    assert store.messages.history_revision(thread.thread_id) == revision



def test_removed_unsegmented_history_recreates_on_verified_user_append(tmp_path):
    fixture = _history_request(tmp_path)
    store = fixture.agent.conversation_store
    raw = store.storage.message_path(fixture.thread_id)
    assert raw.is_file() and not raw.with_suffix(".manifest.json").exists()
    raw.unlink()
    frozen = _load(fixture)
    assert frozen.history_repair_progress["verified_read_only"] is True
    assert not raw.exists()
    assert _append_user(fixture, frozen)
    assert raw.is_file() and _transcript_count(fixture, "新的用户消息") == 1
