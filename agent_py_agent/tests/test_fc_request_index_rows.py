"""The search index is written twice per question: with the question itself and with the end of the request."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.history_index import conversation_record
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.gateway_parts import request_execution as execution
from agent_py_agent.agent.gateway_parts.audit_service import (
    AuditRequestCompletedParams,
    audit_request_completed,
    audit_request_processing,
)
from agent_py_agent.agent.gateway_parts.logging import RequestIndexRows
from agent_py_agent.agent.local_storage import records
from agent_py_agent.agent.local_storage.store import LocalStore


@pytest.fixture
def place(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    agent = SimpleNamespace(local_store=store)
    transactions = []
    for name in ("_upsert_record_serialized", "_upsert_records_batch"):
        real = getattr(records, name)

        def counted(target, rows, _real=real, _name=name, **options):
            transactions.append(_name)
            return _real(target, rows, **options)

        monkeypatch.setattr(records, name, counted)
    context = {"request": {"id": "ask", "prompt": "你好"}, "request_id": "ask", "kind": "ask", "started_at": 1.0,
               "request_path": tmp_path / "ask.json", "response_path": tmp_path / "answer.json",
               "index_rows": RequestIndexRows(agent, "ask")}
    return store, agent, context, transactions


def _message(role, content):
    entry = MessageLogEntry(thread_id="t1", role=role, content=content, message_id=f"{role}-1", created_at=1.0)
    transcript = SimpleNamespace(storage=SimpleNamespace(message_path=lambda thread: f"/messages/{thread}.jsonl"))
    return entry, transcript


def _events(store):
    return [json.loads(line)["event_type"] for line in store.events_path.read_text(encoding="utf-8").splitlines()]


def test_question_and_answer_take_the_audit_rows_along(place):
    store, agent, context, transactions = place
    rows = context["index_rows"]
    audit_request_processing(agent, context)
    assert not transactions
    question, transcript = _message("user", "你好")
    rows.write(conversation_record(agent, transcript, question))
    assert transactions == ["_upsert_records_batch"]
    request_row = store.make_record_id("gateway_request", "ask")
    assert store.get_record(request_row).metadata["status"] == "processing"
    assert store.get_record(store.make_record_id("conversation_message", "t1:user-1")).content == "你好"
    assert _events(store) == ["record_upserted", "gateway_request_processing", "record_upserted"]

    answer, transcript = _message("assistant", "在的")
    rows.add(conversation_record(agent, transcript, answer))
    assert transactions == ["_upsert_records_batch"]
    audit_request_completed(agent, params=AuditRequestCompletedParams(
        {"id": "ask", "kind": "ask", "ok": True, "status": "done", "response": "在的"}, context["request"],
        context["request_path"], context["response_path"]), index_rows=rows)
    assert transactions == ["_upsert_records_batch"] * 2
    assert store.get_record(request_row).metadata["status"] == "done"
    assert store.get_record(store.make_record_id("conversation_message", "t1:assistant-1")).content == "在的"
    assert _events(store)[3:] == ["record_upserted", "record_upserted", "gateway_request_completed"]
    rows.write()
    assert transactions == ["_upsert_records_batch"] * 2


def test_a_question_that_leaves_early_still_writes_its_rows(place, monkeypatch):
    store, agent, context, transactions = place

    def prepared(_agent, _path):
        audit_request_processing(agent, context)
        return context

    def leaves(*_args, **_options):
        raise OSError("synthetic")
        yield

    monkeypatch.setattr(execution, "_prepare_gateway_request_context", prepared)
    monkeypatch.setattr(execution, "_handle_prepared_gateway_request_steps", leaves)
    with pytest.raises(OSError, match="synthetic"):
        execution._handle_gateway_request(agent, context["request_path"])
    assert store.get_record(store.make_record_id("gateway_request", "ask")).metadata["status"] == "processing"
    assert transactions == ["_upsert_record_serialized"] or transactions == ["_upsert_records_batch", "_upsert_record_serialized"]
    assert _events(store) == ["record_upserted", "gateway_request_processing"]


def test_a_store_that_cannot_write_is_reported_and_not_raised(place, monkeypatch, capsys):
    store, agent, context, _ = place
    audit_request_processing(agent, context)

    def broken(_rows):
        raise OSError("synthetic: disk is full")

    monkeypatch.setattr(store, "upsert_records", broken)
    context["index_rows"].write()
    said = capsys.readouterr().err
    assert "request_index_rows" in said and '"request_id": "ask"' in said
    monkeypatch.undo()
    context["index_rows"].write()
    assert store.get_record(store.make_record_id("gateway_request", "ask")) is None
