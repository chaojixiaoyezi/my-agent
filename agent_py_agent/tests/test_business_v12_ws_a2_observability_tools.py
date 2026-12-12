"""WS-A2业务观察规范测试：涵盖BIZ-002空thread_id与空间过滤分页、BIZ-013工具回执投影及新增Reader。

LLM: 专职检验空thread_id容错、空间过滤扫描预算分页、耗时/生效结果/脱敏输入投影及missing readers。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.business_contracts import (
    BusinessContextIntent,
    BusinessExecutionContext,
)
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_threads import create_thread_atomic
from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.tooling.executor import _bound_redacted_input
from agent_py_agent.agent.tooling.models import BaseTool, ToolHandlerOutcome
from agent_py_agent.agent.tooling.tool_operation_coordinator import _result_payload
from agent_py_agent.tests._tool_runtime_harness import (
    execute_canonical_test_call,
    make_test_model_spec,
    make_test_runtime_policy,
)


# LLM: 验证BIZ-013输入脱敏边界与大小上限裁剪（<= 16384字节）。
# 函数用途: 验证_bound_redacted_input对敏感键的脱敏及超长字典的深度及字节截断。
def test_biz013_bound_redacted_input_sanitization():
    sensitive_args = {
        'api_key': 'secret-token-12345678',
        'password': 'my-super-secret-password',
        'normal_field': 'hello world',
        'nested': {'token': 'nested-secret-value', 'safe': 'safe-data'},
    }
    redacted = _bound_redacted_input(sensitive_args)
    redacted_str = json.dumps(redacted)
    assert 'secret-token' not in redacted_str
    assert 'my-super-secret-password' not in redacted_str
    assert 'nested-secret-value' not in redacted_str
    assert redacted['normal_field'] == 'hello world'
    assert redacted['nested']['safe'] == 'safe-data'
    assert len(redacted_str.encode('utf-8')) <= 16384

    huge_args = {'data': 'a' * 30000, 'safe': 'ok'}
    bounded = _bound_redacted_input(huge_args, max_bytes=512)
    bounded_bytes = len(json.dumps(bounded).encode('utf-8'))
    assert bounded_bytes <= 1024




















class _BizMutatingTool(BaseTool):
    def __init__(self) -> None:
        self.calls = 0
        self.model_spec = make_test_model_spec(
            "biz_mutate",
            description="biz mutate tool",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "password": {"type": "string"},
                },
                "required": ["name"],
                "additionalProperties": False,
            },
        )
        self.runtime_policy = make_test_runtime_policy("mutating")

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        self.calls += 1
        return ToolHandlerOutcome(
            "biz_mutate",
            True,
            json.dumps({"status": "created", "name": params["name"]}),
            result_envelope={"created": True, "name": params["name"]},
        )


def test_biz013_executor_managed_operation_persists_committed_and_replays_cleanly(tmp_path: Path) -> None:
    store = LocalStore(tmp_path / "local.db", enable_fts=False)
    tool = _BizMutatingTool()
    tools = {"biz_mutate": tool}

    first = execute_canonical_test_call(
        tmp_path,
        tools=tools,
        tool_name="biz_mutate",
        arguments={"name": "test-space", "password": "secret-credentials"},
        operation_store=store,
        operation_owner_id="owner-biz",
        run_id="run-biz-1",
        call_id="call-biz-1",
        operation_id="tool_call:biz_mutate:1",
        idempotency_key="idemp-biz-1",
    )

    assert first.result.ok is True
    assert first.result.effect_outcome == "confirmed"
    assert tool.calls == 1

    record = store.get_tool_operation(
        owner_id="owner-biz",
        run_id="run-biz-1",
        operation_id="tool_call:biz_mutate:1",
    )
    assert record is not None
    assert record.status == "succeeded"
    assert isinstance(record.result, dict)
    assert record.result["effect_outcome"] == "committed"
    assert record.result["duration_ms"] >= 0
    assert "redacted_input" in record.result
    assert record.result["redacted_input"].get("name") == "test-space"
    assert record.result["redacted_input"].get("password") == "<redacted>"

    replay = execute_canonical_test_call(
        tmp_path,
        tools=tools,
        tool_name="biz_mutate",
        arguments={"name": "test-space", "password": "secret-credentials"},
        operation_store=store,
        operation_owner_id="owner-biz",
        run_id="run-biz-1",
        call_id="call-biz-2",
        operation_id="tool_call:biz_mutate:1",
        idempotency_key="idemp-biz-1",
    )

    assert replay.result.ok is True
    assert replay.result.operation is not None
    assert replay.result.operation.replayed is True
    assert replay.result.effect_outcome == "confirmed"
    assert replay.result.error_code != "TOOL_OPERATION_OUTCOME_UNKNOWN"
    assert tool.calls == 1
    assert _result_payload(ToolHandlerOutcome("biz_mutate", True, "{}"))["effect_outcome"] == ""
    assert _result_payload(ToolHandlerOutcome("biz_mutate", True, "{}"), "committed")["effect_outcome"] == "committed"
