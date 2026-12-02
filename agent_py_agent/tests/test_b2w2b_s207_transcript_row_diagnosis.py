"""#207 W2-B-18: the two canonical message-row rejections are told apart in the durable run receipt.

``message_scan._message_from_line`` rejects (a) a row that does not decode into a
message and (b) a well-formed row that belongs to another thread, with the same
class and the same message. Both rejections stay as they are; each now carries
its own invariant, and the run closeout writes the sanitized detail into
``agent_run.completed`` (read back from a real ``runtime.db``) while
``runtime_reason`` stays the bare class name.
"""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime_mixin import _settle_main_agent_run_exception
from agent_py_agent.agent.conversation import ConversationStore, message_scan
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.agent.subagents.manager import SubAgentManager

# 脱敏检查用的合成正文与合成令牌：两者都写进坏行，不得出现在任何明细或持久收口里。
_CONTENT = "synthetic private words 7f3a"
_TOKEN = "s207synthetictokenvalue0123456789"
_EXPECTED_INVARIANT = {"undecodable_row": "decodable_message_row", "foreign_thread_row": "row_thread_identity"}


# 函数用途: 在临时目录建立会话存储、线程与一条健康消息，返回存储、线程、转录路径与原字节。
def _transcript(tmp_path):
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "internal",
        "channel_conversation_id": "diagnosis", "channel_user_id": "owner",
    })
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": f"{_CONTENT} Bearer {_TOKEN}"})
    path = store.storage.message_path(thread.thread_id)
    return store, thread, path, path.read_bytes()


# 函数用途: 把唯一一行换成一种故障：解不开的行（末尾多一个逗号），或完好但属于别的线程的行；两者都保留正文与令牌。
def _damage(path, original: bytes, fault: str) -> None:
    if fault == "undecodable_row":
        path.write_bytes(original.rstrip(b"\n")[:-1] + b",}\n")
    else:
        row = json.loads(original)
        row["thread_id"] = "thread-0000000000000000"
        path.write_bytes(json.dumps(row).encode("utf-8") + b"\n")


# 函数用途: 用真实子代理管理器（真实 runtime.db）建一个运行与执行片，按运行收口路径结算异常并读回 agent_run.completed 负载。
def _settle_and_read(tmp_path, store, exc: BaseException) -> dict:
    ledger = tmp_path / "ledger"
    manager = SubAgentManager(ledger, workspace_root=ledger, owner_home_dir=str(ledger / "home"))
    source = manager.create_run(goal="read history", thought="run", plan=["read"], role="worker")
    agent_run_id = manager.runtime_db.agent_run_for_run_id(source.id)["agent_run_id"]
    attempt = manager.runtime_db.create_attempt(agent_run_id, reuse_pending=True)
    agent = SimpleNamespace(subagents=manager, conversation_store=store)
    _settle_main_agent_run_exception(agent, SimpleNamespace(run_id=source.id, attempt_id=attempt["attempt_id"],
                                                            task_id=""), exc)
    [event] = manager.runtime_db.events_for_agent_run(agent_run_id, event_type="agent_run.completed")
    payload = event.get("payload")
    return payload if isinstance(payload, dict) else json.loads(event.get("payload_json") or "{}")


# 函数用途: 两种行故障照旧拒绝且文案不变，但分页错误报告与持久收口各自给出不同的不变量；明细不含正文、令牌和绝对路径。
@pytest.mark.parametrize("fault", sorted(_EXPECTED_INVARIANT))
def test_each_message_row_rejection_names_its_own_invariant(tmp_path, fault):
    store, thread, path, original = _transcript(tmp_path)
    _damage(path, original, fault)
    expected = {"record_family": "conversation.messages", "invariant": _EXPECTED_INVARIANT[fault],
                "record_key": f"thread:{thread.thread_id}",
                "raise_site": "agent.conversation.message_scan._message_from_line"}

    entries, cursor, errors = store.messages.page_after_offset_report(thread.thread_id, limit=2)
    assert entries == [] and cursor == 0 and len(errors) == 1
    assert errors[0]["error_type"] == "DataCorruptionError"
    assert errors[0]["message"] == "invalid canonical message row"
    assert errors[0]["corruption"] == expected

    with pytest.raises(DataCorruptionError) as caught:
        message_scan.read_message_page(path, thread.thread_id, after=0, limit=2, through=None, max_bytes=None)
    assert str(caught.value) == "invalid canonical message row"
    payload = _settle_and_read(tmp_path, store, caught.value)
    assert payload["runtime_reason"] == "DataCorruptionError" and payload["runtime_source"] == ""
    assert payload["runtime_status"] == "failed" and payload["runtime_detail"] == expected

    for text in (json.dumps(errors[0]["corruption"]), json.dumps(payload)):
        for forbidden in (_CONTENT, _TOKEN, str(tmp_path), os.environ["HOME"]):
            assert forbidden not in text

    path.write_bytes(original)
    healthy, _cursor, errors = store.messages.page_after_offset_report(thread.thread_id, limit=2)
    assert len(healthy) == 1 and errors == []


# 函数用途: 健康对照：转录可读时没有错误明细；非数据损坏的运行失败只记裸类名，不写 runtime_detail。
def test_non_corruption_closeout_keeps_the_bare_reason_without_detail(tmp_path):
    store, thread, _path, _original = _transcript(tmp_path)
    entries, _cursor, errors = store.messages.page_after_offset_report(thread.thread_id, limit=2)
    assert len(entries) == 1 and errors == []

    payload = _settle_and_read(tmp_path, store, RuntimeError("provider call failed"))

    assert payload["runtime_reason"] == "RuntimeError" and payload["runtime_status"] == "failed"
    assert "runtime_detail" not in payload
