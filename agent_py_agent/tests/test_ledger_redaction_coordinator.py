"""从真实 SQLite 与记忆删除入口核对脱敏的内容、身份和事务边界。"""
from __future__ import annotations

import json
import sqlite3

import pytest

from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
from agent_py_agent.agent.local_storage import ledger_redaction as ledger
from agent_py_agent.agent.local_storage.store import LocalStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory

SECRET = "应删除的私有正文"


# LLM: 只生成测试的既有原账本行；身份/状态/字段结构沿真实schema，不替真实任务补产物。
# 函数用途: 准备将由原redaction算法读取的临时SQLite事实。
def seed(store, count=1):
    with sqlite3.connect(store.db_path) as conn:
        for index in range(count):
            payload = json.dumps({"content": SECRET, "nested": [SECRET, {"safe": "unchanged"}], "numbers": [1, 1.0]}, ensure_ascii=False)
            conn.execute("INSERT INTO runtime_gate_ledger(run_id,operation_id,tool,parameters_json,runtime_gate_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         ("r", f"op-{index}", "remember", payload, payload, "succeeded", 1, 2))
            conn.execute("INSERT INTO tool_operations(owner_id,run_id,operation_id,tool,args_hash,idempotency_key,idempotency_scope,idempotency_namespace,status,holder_id,lease_expires_at,result_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         ("owner", "r", f"op-{index}", "remember", "args", f"key-{index}", "business", "test", "succeeded", "holder", 0, payload, 1, 2))


# LLM: 读实际sqlite全行作前后事实，不使用被测Store绕过缺源或修账。
# 函数用途: 精确核对身份/状态/partial，而不引入另一个持久状态。
def rows(store, table):
    assert table in {"runtime_gate_ledger", "tool_operations"}
    with sqlite3.connect(store.db_path) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY operation_id")]


def ledger_store(tmp_path, count=1):
    store = LocalStore(tmp_path / "ledger.db")
    seed(store, count)
    return store


def test_redaction_preserves_identity_and_unrelated_tool(tmp_path):
    store = ledger_store(tmp_path, count=2)
    tables = ("runtime_gate_ledger", "tool_operations")
    with sqlite3.connect(store.db_path) as conn:
        for table in tables:
            conn.execute(f"UPDATE {table} SET tool='other' WHERE operation_id='op-1'")
    before = {table: rows(store, table) for table in tables}
    assert store.redact_tool_ledger_content(tool="remember", contents={SECRET}) == 2
    for table, (changed, untouched) in before.items():
        actual, other = rows(store, table)
        assert other == untouched
        for key, value in changed.items():
            if key not in {"parameters_json", "runtime_gate_json", "result_json"}:
                assert actual[key] == value
            else:
                payload = json.loads(actual[key])
                assert payload == {"content": "[deleted-content]", "nested": ["[deleted-content]", {"safe": "unchanged"}],
                                   "numbers": [1, 1.0]}
                assert [type(number) for number in payload["numbers"]] == [int, float]
    assert store.redact_tool_ledger_content(tool="remember", contents={SECRET}) == 0


@pytest.mark.parametrize("statement", [
    "UPDATE runtime_gate_ledger SET updated_at=999 WHERE operation_id='op-0'",
    "UPDATE tool_operations SET updated_at=999 WHERE operation_id='op-0'",
    "INSERT INTO runtime_gate_ledger(run_id,operation_id,tool,parameters_json,runtime_gate_json,created_at,updated_at) "
    "VALUES('r','new','remember','{}','{}',0,0)",
    "DELETE FROM tool_operations WHERE operation_id='op-0'",
])
def test_redaction_serializes_concurrent_payload_writer(tmp_path, monkeypatch, statement):
    store = ledger_store(tmp_path)
    redact = ledger._redact_json_text
    tried = []

    def interleave(raw, variants):
        if not tried:
            with sqlite3.connect(store.db_path, timeout=0) as concurrent:
                with pytest.raises(sqlite3.OperationalError) as caught:
                    concurrent.execute(statement)
            assert caught.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
            tried.append(True)
        return redact(raw, variants)

    monkeypatch.setattr(ledger, "_redact_json_text", interleave)
    assert store.redact_tool_ledger_content(tool="remember", contents={SECRET}) == 2 and tried
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute(statement).rowcount == 1


def test_redaction_sql_failure_rolls_back_both_ledgers(tmp_path):
    store = ledger_store(tmp_path)
    tables = ("runtime_gate_ledger", "tool_operations")
    before = [rows(store, table) for table in tables]
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("CREATE TRIGGER reject_redaction BEFORE UPDATE ON tool_operations "
                     "BEGIN SELECT RAISE(ABORT, 'controlled update failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="controlled update failure"):
        store.redact_tool_ledger_content(tool="remember", contents={SECRET})
    assert [rows(store, table) for table in tables] == before


def test_actual_jsonl_remove_leaves_memory_intact_when_ledger_write_fails(tmp_path, monkeypatch):
    store = ledger_store(tmp_path)
    memory = JsonlMemory(tmp_path / "memory.jsonl", local_store=store)
    record = memory.add("user", SECRET)
    before = memory.path.read_bytes()
    error = ToolWriteContextUnavailable("retired tool write")

    def reject(*, tool, contents):
        assert tool == "remember" and SECRET in contents
        raise error

    monkeypatch.setattr(store, "redact_tool_ledger_content", reject)
    with pytest.raises(ToolWriteContextUnavailable) as caught:
        memory.remove(record.entry_id)
    assert caught.value is error and memory.path.read_bytes() == before
    assert SECRET in str(rows(store, "runtime_gate_ledger"))


def test_checkpoint_failure_preserves_committed_redaction(tmp_path, monkeypatch):
    store = ledger_store(tmp_path)
    error = ToolWriteContextUnavailable("controlled checkpoint failure")

    def fail():
        raise error

    monkeypatch.setattr(store, "_truncate_redacted_wal", fail)
    with pytest.raises(ToolWriteContextUnavailable) as caught:
        store.redact_tool_ledger_content(tool="remember", contents={SECRET})
    assert caught.value is error
    for table in ("runtime_gate_ledger", "tool_operations"):
        record, = rows(store, table)
        assert record["operation_id"] == "op-0" and SECRET not in str(record)
