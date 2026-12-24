"""The search index is written once per question, or once more when the turn goes on to use tools."""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.history_index import conversation_record
from agent_py_agent.agent.conversation.models import MessageLogEntry
from agent_py_agent.agent.gateway_parts import request_execution as execution
from agent_py_agent.agent.gateway_parts import request_history
from agent_py_agent.agent.gateway_parts.audit_service import (
    AuditRequestCompletedParams,
    audit_request_completed,
    audit_request_processing,
)
from agent_py_agent.agent.gateway_parts.logging import RequestIndexRows
from agent_py_agent.agent.gateway_parts.stream_writer import BufferedChunkStreamWriter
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


def _finish(agent, context):
    audit_request_completed(agent, params=AuditRequestCompletedParams(
        {"id": "ask", "kind": "ask", "ok": True, "status": "done", "response": "在的"}, context["request"],
        context["request_path"], context["response_path"]), index_rows=context["index_rows"])


def test_question_answer_and_audit_are_one_write(place):
    store, agent, context, transactions = place
    rows = context["index_rows"]
    audit_request_processing(agent, context)
    question, transcript = _message("user", "你好")
    rows.add(conversation_record(agent, transcript, question))
    answer, transcript = _message("assistant", "在的")
    rows.add(conversation_record(agent, transcript, answer))
    assert not transactions
    _finish(agent, context)
    assert transactions == ["_upsert_records_batch"]
    request_row = store.make_record_id("gateway_request", "ask")
    assert store.get_record(request_row).metadata["status"] == "done"
    assert store.get_record(store.make_record_id("conversation_message", "t1:user-1")).content == "你好"
    assert store.get_record(store.make_record_id("conversation_message", "t1:assistant-1")).content == "在的"
    assert _events(store) == ["record_upserted", "gateway_request_processing", "record_upserted", "record_upserted",
                              "record_upserted", "gateway_request_completed"]
    with store._connection() as conn:
        assert conn.execute("SELECT count(*) FROM records_fts WHERE id=?", (request_row,)).fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 3
    assert '"status": "processing"' not in store.get_record(request_row).content
    rows.write()
    assert transactions == ["_upsert_records_batch"]


def test_the_question_can_be_found_as_soon_as_the_turn_uses_a_tool(place, tmp_path):
    store, agent, context, transactions = place
    rows = context["index_rows"]
    audit_request_processing(agent, context)
    question, transcript = _message("user", "整理一下上个月的账单")
    rows.add(conversation_record(agent, transcript, question))
    writer = BufferedChunkStreamWriter(tmp_path / "ask.chunks.jsonl", before_tool=rows.write)
    started = {"phase": "started", "round": 1, "tool_name": "read_file"}
    writer.write_progress(started, "")
    assert transactions == ["_upsert_records_batch"]
    assert [hit.source_id for hit in store.search("上个月的账单", source_type="conversation_message")] == ["t1:user-1"]
    writer.write_progress({**started, "phase": "finished"}, "")
    writer.write_progress(started, "")
    assert transactions == ["_upsert_records_batch"]
    _finish(agent, context)
    assert transactions[1:] == ["_upsert_records_batch", "_upsert_record_serialized"]  # 一行时交给单行的写法，仍是一笔
    assert store.get_record(store.make_record_id("gateway_request", "ask")).metadata["status"] == "done"


def test_tools_that_start_together_write_every_row_once(place):
    store, agent, _context, _transactions = place
    rows, written = RequestIndexRows(agent, "ask"), []
    store.upsert_records = written.extend
    for number in range(400):
        rows.add(number)
    with ThreadPoolExecutor(8) as tools:
        list(tools.map(lambda _number: rows.write(), range(64)))
    assert sorted(written) == list(range(400))


def test_continuing_a_killed_request_writes_the_missing_row(place):
    store, agent, context, _transactions = place
    question, transcript = _message("user", "被打断的问题")
    question = replace(question, metadata={"gateway_request_id": "ask"})
    other = replace(question, message_id="user-0", content="更早的问题", metadata={"gateway_request_id": "before"})
    transcript.messages = SimpleNamespace(recent=lambda _thread: [other, question])
    request_history._index_the_question_again(agent, transcript, "t1", "ask", context["index_rows"])
    context["index_rows"].write()
    assert store.get_record(store.make_record_id("conversation_message", "t1:user-1")).content == "被打断的问题"
    assert store.get_record(store.make_record_id("conversation_message", "t1:user-0")) is None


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
