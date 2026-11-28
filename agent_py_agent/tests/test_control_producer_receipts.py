"""规范控制回执区分显式空目标和未声明目标。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_control_receipt_delivery_closure import completed_case


def test_v4_null_target_presence_survives_restoration(tmp_path):
    receipt = completed_case(tmp_path, "/help")
    scope = ops._receipt_scope(receipt)
    scope = replace(scope, metadata={**scope.metadata, "expected_execution": None})
    changed = replace(receipt, expected_execution=None, input_digest_version=4,
        input_digest=ops._control_operation_input_digest(scope, receipt.command_text, version=4))
    restored = ops.GatewayControlOperationReceipt.from_dict(changed.to_dict())
    assert "expected_execution" in ops._receipt_scope(restored).metadata
    assert ops._receipt_scope(restored).metadata["expected_execution"] is None


def test_local_control_does_not_resume_old_dispatch(tmp_path):
    receipt = completed_case(tmp_path, "/help")
    for state in ("claimed", "executing", "completed"):
        old = {**receipt.to_dict(), "state": state, "dispatch": {"instance_id": "retired-worker"}}
        with pytest.raises(DataCorruptionError, match="dispatched control receipt"):
            ops.GatewayControlOperationReceipt.from_dict(old)
    assert ops.GatewayControlOperationReceipt.from_dict(receipt.to_dict()) == receipt
