"""#207 diagnostics: a DataCorruptionError receipt names where the integrity check failed.

Before this change every corruption closed a run with the bare class name, so a
damaged message row and a damaged sealed ledger produced identical receipts.
The structured ``corruption`` detail now carries the explicit record family,
invariant and record key when the raise site sets them, and always the
package-relative raise site (module + function), sanitized: no row content, no
absolute paths.
"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.conversation import ConversationStore, thread_ledger_segments
from agent_py_agent.agent.conversation.message_selection import select_message_snapshot
from agent_py_agent.agent.runtime_errors import (
    DataCorruptionError,
    data_corruption_detail,
    runtime_error_report,
)


# 函数用途: 断言脱敏明细不含测试目录等绝对路径，也不含行正文。
def _assert_sanitized(detail: dict, *forbidden: str) -> None:
    text = json.dumps(detail, ensure_ascii=False)
    for value in forbidden:
        assert value not in text


# 函数用途: 封存账本尾行不完整（真实损坏）时，收口明细指向账本分段校验点而不是笼统类名。
def test_sealed_ledger_row_boundary_damage_names_its_check(tmp_path):
    ledger = tmp_path / "usage.jsonl"
    ledger.write_bytes(b'{"event_id": "e1"}\n{"event_id": "e2", "secret_body": "row text"')

    with pytest.raises(DataCorruptionError) as caught:
        thread_ledger_segments._measure(ledger, ledger.stat().st_size)

    detail = runtime_error_report(caught.value, context="agent.run")["corruption"]
    assert detail == {"raise_site": "agent.conversation.thread_ledger_segments._measure"}
    _assert_sanitized(detail, str(tmp_path), "row text")


# 函数用途: 消息行线程身份不符（真实损坏）时，收口明细指向消息身份校验点，与封存账本损坏可区分。
def test_foreign_thread_message_row_names_its_check(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "internal",
        "channel_conversation_id": "parent", "channel_user_id": "owner",
    })
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "hello"})
    path = store.storage.message_path(thread.thread_id)
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    row.update(message_id="msg-foreign", thread_id="thread-foreign", content="private words")
    with open(path, "ab") as handle:
        handle.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")

    with pytest.raises(DataCorruptionError) as caught:
        select_message_snapshot(store.messages, thread.thread_id)

    detail = data_corruption_detail(caught.value)
    assert detail == {
        "record_family": "conversation.messages", "invariant": "row_thread_identity",
        "record_key": f"thread:{thread.thread_id}",
        "raise_site": "agent.conversation.message_selection._validated_positions",
    }
    _assert_sanitized(detail, str(tmp_path), "private words")


# 函数用途: 显式结构化字段经诊断脱敏与截断；非数据损坏异常不产生明细。
def test_explicit_fields_are_redacted_and_bounded():
    try:
        raise DataCorruptionError("ledger check failed", record_family="conversation.example",
                                  invariant="i" * 1000, record_key="Bearer abcdefghijklmnopqrstuvwxyz0123456789")
    except DataCorruptionError as exc:
        detail = data_corruption_detail(exc)

    assert detail["record_family"] == "conversation.example"
    assert detail["invariant"] == "i" * 300
    assert "abcdefghijklmnopqrstuvwxyz0123456789" not in detail["record_key"]
    assert detail["raise_site"].endswith("test_explicit_fields_are_redacted_and_bounded")
    assert data_corruption_detail(ValueError("not corruption")) == {}
    assert "corruption" not in runtime_error_report(ValueError("not corruption"))
