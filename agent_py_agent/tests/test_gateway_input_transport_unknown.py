"""输入结算原typed未知不改普通失败、空集合或游标进度。"""
import hashlib
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.tests.test_gateway_prepared_route_immutability import _prepare
from agent_py_agent.tests.test_gateway_prepared_route_immutability import context as context


@pytest.fixture
def prepared_case(context):
    receipt, _ = _prepare(context.paths)
    error = BoundedCallExitUnconfirmedError("original-input","synthetic_input_read")
    def fail(*_args, **_kwargs):
        raise error
    return context.paths, receipt.request_id, error, fail


def test_settlement_keeps_original_typed_unknown_instead_of_error_count(prepared_case):
    paths, request_id, error, fail = prepared_case
    receipt = delivery.gateway_input_receipt_path(paths, request_id)
    before = receipt.read_bytes()
    store = SimpleNamespace(guidance=SimpleNamespace(recovery=SimpleNamespace(reject_pending=fail)))
    with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
        delivery.settle_gateway_inputs_for_turn(paths, target_turn_id=request_id, conversation_store=store)
    assert caught.value is error and receipt.read_bytes() == before


def test_closeout_read_unknown_is_not_treated_as_empty_replay(prepared_case):
    paths, request_id, error, fail = prepared_case
    store = SimpleNamespace(guidance=SimpleNamespace(recovery=SimpleNamespace(closeout_replay_receipts=fail)))
    with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
        delivery._settle_steer_closeout(paths, store, request_id, {"errors": 0})
    assert caught.value is error


def test_unknown_input_read_does_not_advance_reconcile_cursor(prepared_case, monkeypatch):
    paths, _request_id, error, fail = prepared_case
    cursor = paths.root / "input_receipts" / "state" / "reconcile_cursor.json"
    assert not cursor.exists()
    monkeypatch.setattr(delivery, "read_gateway_input_receipt", fail)
    with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
        delivery.reconcile_gateway_input_receipts(paths, SimpleNamespace())
    assert caught.value is error and not cursor.exists()


def test_broken_turn_index_does_not_report_clean_input_settlement(prepared_case):
    paths, request_id, _, _ = prepared_case
    digest = hashlib.sha256(request_id.encode()).hexdigest()
    path = paths.root / "input_receipts" / "by_turn" / digest / "broken.json"
    write_json_file_atomic(path, {"schema_version": "synthetic_bad_index"})
    store = SimpleNamespace(guidance=SimpleNamespace(recovery=SimpleNamespace(
        reject_pending=lambda *_args, **_kwargs: None,
        closeout_replay_receipts=lambda *_args: [],
    )))
    summary = delivery.settle_gateway_inputs_for_turn(
        paths, target_turn_id=request_id, conversation_store=store)
    assert summary["errors"] == 1
    assert summary["consumed"] == summary["queued"] == 0
