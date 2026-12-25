"""回执对账遇到持写者时沿用结算期限，下一拍仍能结清同一条。"""
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import io
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_fc_input_settled_with_answer import _finish, _pending, _receipt
from agent_py_agent.tests.test_fc_input_settled_with_answer import turn as _turn

turn = _turn


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_queued_receipt_reconciliation_respects_its_budget(turn, channel, monkeypatch):
    agent, paths, path, row = turn(channel)
    key = row["id"]

    def unreadable(*_args):
        raise inputs.DataCorruptionError("尚未读到引导账")

    with monkeypatch.context() as patch:
        patch.setattr(inputs, "gateway_input_guidance_binding", unreadable)
        _finish(agent, paths, path, row)
    assert _receipt(paths, key)["state"] == "queued" and len(_pending(paths)) == 1
    with closing(sqlite3.connect(kept_files.db_path_for_root(paths.root))) as other:
        other.execute("BEGIN IMMEDIATE")
        with io.gateway_request_deadline_scope(0.1, cleanup=True):
            with pytest.raises(io.GatewayLockDeadlineExpired) as busy:
                inputs.reconcile_gateway_input_request(
                    paths, request_id=key, conversation_store=agent.conversation_store, busy_skip=True)
            assert busy.value.effect_outcome == "not_started"
    assert _receipt(paths, key)["state"] == "queued" and len(_pending(paths)) == 1
    assert inputs.reconcile_gateway_input_request(
        paths, request_id=key, conversation_store=agent.conversation_store) == "terminal_unknown"
    assert _pending(paths) == []
