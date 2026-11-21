"""验证历史覆盖如何阻断同一请求的首次写入和模型调用。"""
from __future__ import annotations

import sqlite3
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
    assert request_context.maintain_gateway_history_repairs(limit=4) >= 1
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
