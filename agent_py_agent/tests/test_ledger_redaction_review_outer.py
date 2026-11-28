"""两份工具账本在提交前抛错时，回滚并保留异常与原始原因。"""
import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.common.owner_write_errors import ToolWriteContextUnavailable
from agent_py_agent.agent.local_storage import ledger_redaction
from agent_py_agent.tests.test_ledger_redaction_coordinator import SECRET, ledger_store, rows


@pytest.mark.parametrize("error", [
    ToolWriteContextUnavailable("controlled write"),
    BoundedCallExitUnconfirmedError("controlled-call", "controlled_exit"),
])
def test_sql_writes_then_actual_outer_keeps_object_and_rolls_back(tmp_path, monkeypatch, error):
    store = ledger_store(tmp_path)
    tables = ("runtime_gate_ledger", "tool_operations")
    before = [rows(store, table) for table in tables]
    cause, context = OSError("controlled cause"), ValueError("controlled context")
    redact = ledger_redaction._redact_tool_operation_rows

    def write_then_fail(conn, **kwargs):
        assert redact(conn, **kwargs) == 1
        try:
            raise context
        except ValueError:
            raise error from cause

    monkeypatch.setattr(ledger_redaction, "_redact_tool_operation_rows", write_then_fail)
    with pytest.raises(type(error)) as caught:
        store.redact_tool_ledger_content(tool="remember", contents={SECRET})
    assert caught.value is error and error.__cause__ is cause and error.__context__ is context
    assert [rows(store, table) for table in tables] == before
