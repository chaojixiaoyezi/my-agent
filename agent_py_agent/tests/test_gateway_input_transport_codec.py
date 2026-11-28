"""本机只接受原受理回执；旧运输记录不能重放或被原地改写。"""
import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.runtime_errors import DataCorruptionError
from agent_py_agent.tests.test_gateway_prepared_route_immutability import _prepare
from agent_py_agent.tests.test_gateway_prepared_route_immutability import context as context


@pytest.mark.parametrize("old_wire", [False, True])
def test_receipt_does_not_take_over_previous_delivery(context, old_wire):
    receipt, _ = _prepare(context.paths)
    row = receipt.to_dict()
    if old_wire:
        row["schema_version"] = "gateway_input_receipt.v3"
        row["transport"] = {"target": {"turn_id": "already-selected"}}
    path = inputs.gateway_input_receipt_path(context.paths, receipt.request_id)
    write_json_file_atomic(path, row)
    raw = path.read_bytes()
    if old_wire:
        with pytest.raises(DataCorruptionError):
            inputs.read_gateway_input_receipt(context.paths, receipt.request_id)
    else:
        assert inputs.read_gateway_input_receipt(context.paths, receipt.request_id).to_dict() == row
    assert path.read_bytes() == raw
