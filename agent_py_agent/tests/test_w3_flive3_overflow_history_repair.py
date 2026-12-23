"""历史准备在维护车道推进，溢出恢复保持已执行事实。"""
from __future__ import annotations

import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.errors import ProviderContextWindowError
from agent_py_agent.agent.gateway_parts import request_context, request_execution, request_history
from agent_py_agent.agent.gateway_parts.history_ledger import GatewayHistoryLedger
from agent_py_agent.agent.gateway_parts.request_errors import GatewayHistoryPreparationPending
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_model_adoption import fake_http
from agent_py_agent.tests.test_gateway_model_observation import install_backend


def _load(fixture, *, defer=False):
    context = fixture.context
    return request_context.gateway_conversation_context(request_context.GatewayConversationLoadRequest(
        fixture.agent, context.request, context.request_id, context.request["prompt"], allow_history_defer=defer))


@pytest.fixture(autouse=True)
def isolated_history_jobs(monkeypatch):
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_QUEUE", OrderedDict())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_RUNNING", set())
    monkeypatch.setattr(request_context, "_HISTORY_REPAIR_FAILURES", OrderedDict())
    monkeypatch.setattr(request_context, "_HISTORY_LEGACY_VERIFIED", OrderedDict())


def _verify_before_execution(fixture):
    return request_history.verify_gateway_history_preparation(fixture.agent, fixture.context.request, _load(fixture, defer=True))


# 函数用途: 让下一次历史修复需要多片：排队 101 条补交（每片 100 条），或像转录轮换那样让去重索引失效重建。
def _unsettle(agent, thread_id, kind):
    store = agent.conversation_store
    if kind == "queued_repairs":
        conversation = SimpleNamespace(thread_id=thread_id)
        for index in range(101):
            request_history._queue_gateway_conversation_repair(
                agent, {}, conversation, request_id=f"old-reply-{index}", role="assistant", content=f"old reply {index}")
        return
    for index in range(620):
        store.messages.append({"thread_id": thread_id, "role": "user", "content": f"旧消息 {index}",
                               "metadata": {"gateway_request_id": f"old-{index}"}})
    ledger = GatewayHistoryLedger(store)
    with ledger.connection() as conn:
        while not ledger.catch_up(conn, thread_id):
            pass
        conn.execute("UPDATE coverage SET identity=? WHERE thread=?", ('["rotated"]', thread_id))


def _ledger_state(agent, thread_id):
    with GatewayHistoryLedger(agent.conversation_store).connection() as conn:
        repairs = conn.execute("SELECT COUNT(*) FROM repairs WHERE thread=?", (thread_id,)).fetchone()[0]
        cursor = conn.execute("SELECT cursor FROM coverage WHERE thread=?", (thread_id,)).fetchone()[0]
    return repairs, cursor


def _assistant_finals(fixture):
    rows = fixture.agent.conversation_store.messages.recent(fixture.thread_id, limit=2000)
    return [row for row in rows if row.role == "assistant"
            and row.metadata.get("gateway_request_id") == fixture.context.request_id]


@pytest.mark.parametrize("kind", ["queued_repairs", "ledger_reset"])
def test_overflow_refresh_finishes_a_progressing_history_repair(tmp_path, monkeypatch, kind):
    fixture = _history_request(tmp_path)
    install_backend(monkeypatch, fixture)
    agent, seen = fixture.agent, []

    def on_business(_wire):
        host = _HOST.get()
        if not seen:
            seen.append("overflow")
            _unsettle(agent, fixture.thread_id, kind)
            raise ProviderContextWindowError("测试供应商上下文溢出")
        if host.compact_recovery is not None and not host.compact_recovery.committed:
            seen.append("summary")
            return
        seen.append("restored")

    fake_http(monkeypatch, fixture, on_business=on_business)
    result = request_execution._handle_gateway_request(agent, fixture.context.request_path)
    if kind == "queued_repairs":
        assert result["ok"] is False and result["error_code"] == "CONVERSATION_PERSISTENCE_UNAVAILABLE"
        assert seen == ["overflow"] and not _assistant_finals(fixture)
        assert request_context.history_repair_status(agent.conversation_store, fixture.thread_id)["status"] == "queued"
        return
    assert result["ok"] and seen == ["overflow", "summary", "restored"]
    # 溢出恢复后允许最终回复先交付，未追平的转录账本仍走原维护车道。
    _load(fixture)
    deadline = time.monotonic() + 15
    while not _assistant_finals(fixture) and time.monotonic() < deadline:
        if request_context.maintain_gateway_history_repairs(limit=1):
            continue
        due = request_context.gateway_history_repair_due_seconds()
        if due is None:
            break
        time.sleep(min(due or 0.02, max(0, deadline - time.monotonic())))
    assert _ledger_state(agent, fixture.thread_id)[0] == 0
    assert len(_assistant_finals(fixture)) == 1
    assert seen == ["overflow", "summary", "restored"]


def test_first_claim_still_yields_after_one_bounded_slice(tmp_path):
    fixture = _history_request(tmp_path)
    _unsettle(fixture.agent, fixture.thread_id, "queued_repairs")
    store = fixture.agent.conversation_store
    repair_files = set((Path(store.storage.root) / "message_repairs").glob("*.json"))
    assert len(repair_files) == 101
    with pytest.raises(GatewayHistoryPreparationPending) as pending:
        _verify_before_execution(fixture)
    assert pending.value.retryable and not pending.value.operation_entered
    assert all(path.exists() for path in repair_files)
    assert request_context.maintain_gateway_history_repairs(limit=1) == 1
    assert _ledger_state(fixture.agent, fixture.thread_id)[0] <= 100
    assert request_context.history_repair_status(store, fixture.thread_id)["status"] == "queued"


def test_stalled_repair_fails_closed_after_one_slice(tmp_path, monkeypatch):
    fixture = _history_request(tmp_path)
    with GatewayHistoryLedger(fixture.agent.conversation_store).connection() as conn:
        conn.execute("DELETE FROM coverage_revision WHERE thread=?", (fixture.thread_id,))
    calls = []
    # 固定本次维护时钟，区分纯无进展故障和真实预算耗尽后的退避。
    fake_time = SimpleNamespace(monotonic=lambda: 0.0, time=time.time, time_ns=time.time_ns)
    monkeypatch.setattr(request_context, "time", fake_time)
    monkeypatch.setattr(request_history, "time", fake_time)

    def stalled(self, conn, thread, *, progress=None):
        calls.append(thread)
        return False

    monkeypatch.setattr(GatewayHistoryLedger, "catch_up", stalled)
    with pytest.raises(GatewayHistoryPreparationPending):
        _verify_before_execution(fixture)
    assert request_context.maintain_gateway_history_repairs(limit=1) == 1
    assert calls == [fixture.thread_id]
    status = request_context.history_repair_status(fixture.agent.conversation_store, fixture.thread_id)
    assert (status["status"], status["error_code"]) == ("failed", "GATEWAY_HISTORY_REPAIR_STALLED")
    with pytest.raises(DataCorruptionError, match="GATEWAY_HISTORY_REPAIR_STALLED"):
        _verify_before_execution(fixture)


def test_repair_still_progressing_at_the_deadline_tells_the_user_to_continue(tmp_path, monkeypatch):
    fixture = _history_request(tmp_path)
    with GatewayHistoryLedger(fixture.agent.conversation_store).connection() as conn:
        conn.execute("DELETE FROM coverage_revision WHERE thread=?", (fixture.thread_id,))
    clock, calls = [0.0], []

    def advancing(self, conn, thread, *, progress=None):
        calls.append(thread)
        clock[0] += 7.0
        if progress is not None:
            progress.update(cursor_before=len(calls), cursor_after=len(calls) + 1, source_end=10_000, reset_removed=0)
        return False

    monkeypatch.setattr(GatewayHistoryLedger, "catch_up", advancing)
    fake_time = SimpleNamespace(monotonic=lambda: clock[0], time=time.time, time_ns=time.time_ns)
    monkeypatch.setattr(request_context, "time", fake_time)
    monkeypatch.setattr(request_history, "time", fake_time)
    with pytest.raises(GatewayHistoryPreparationPending):
        _verify_before_execution(fixture)
    for _ in range(2):
        assert request_context.maintain_gateway_history_repairs(limit=1) == 1
    assert calls == [fixture.thread_id, fixture.thread_id]
    with pytest.raises(GatewayHistoryPreparationPending) as pending:
        _verify_before_execution(fixture)
    assert pending.value.request_id == fixture.context.request_id and pending.value.retryable
    assert not pending.value.operation_entered and "无需重发" in str(pending.value)
