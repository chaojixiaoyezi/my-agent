"""一句话答完，它自己的输入回执和答复同一笔提交结清；对账车道不用隔几秒再开一笔，别的情况照旧归它管。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.kept_helpers import kept_json, put_kept
from agent_py_agent.tests.test_turn_transition_lock_retire import _agent, _finish, _prepare

CHANNELS = pytest.mark.parametrize("channel", ["tui", "feishu"])


@pytest.fixture
def turn(tmp_path, monkeypatch):
    """按渠道准备好一句已经答完、还没封口的话，它的回执还在排队状态。"""
    reported = []
    monkeypatch.setattr(request_worker.side_effect_logging, "_report_gateway_side_effect_error",
                        lambda operation, _request, _exc: reported.append(operation))

    def make(channel):
        agent = _agent(tmp_path, channel)
        paths = gateway_paths_from_root(agent.home_paths.root / "owners/local/main/workspace/runtime/services/gateway")
        paths.root.mkdir(parents=True, exist_ok=True)
        kept_files.enable_gateway_on_startup(paths.root)
        paths, path, row = _prepare(agent, channel, 0)
        row["metadata"] = {**row["metadata"], "client_input_digest": "a" * 64}
        put_kept(path, row)
        with inputs.gateway_input_transition(paths, row["id"]):
            receipt, _created = inputs.load_or_prepare_gateway_input_locked(
                paths, request_id=row["id"], client_input_digest="a" * 64, client_message_id="message-1",
                guidance_dedupe_key="", prepared_request=dict(row))
            inputs.queue_gateway_input_locked(paths, receipt)
        return agent, paths, path, row

    make.reported = reported
    return make


def _pending(paths):
    return [key for key, *_rest in kept_files.pending_page(paths.root, "gateway_input_receipt", pending_state=1, limit=8)]


def _receipt(paths, request_id):
    return kept_json(inputs.gateway_input_receipt_path(paths, request_id))


@CHANNELS
def test_the_receipt_is_settled_in_the_commit_that_publishes_the_answer(turn, channel):
    agent, paths, path, row = turn(channel)
    assert _receipt(paths, row["id"])["state"] == "queued" and len(_pending(paths)) == 1
    _finish(agent, paths, path, row)
    assert _receipt(paths, row["id"])["state"] == "terminal_unknown"
    assert "reconcile_error" not in _receipt(paths, row["id"])
    assert _pending(paths) == [] and turn.reported == []
    # 车道再来看，没有事可做，也不改它
    before = kept_files.read(inputs.gateway_input_receipt_path(paths, row["id"]))
    summary = inputs.reconcile_gateway_input_receipts(paths, agent)
    assert summary["errors"] == 0 and summary["checked"] == 0
    assert kept_files.read(inputs.gateway_input_receipt_path(paths, row["id"])) == before


@CHANNELS
def test_a_receipt_that_cannot_be_settled_never_holds_up_the_answer(turn, channel, monkeypatch):
    agent, paths, path, row = turn(channel)

    def unreadable(*_args):
        raise inputs.DataCorruptionError("合成：引导账读不出来")

    with monkeypatch.context() as patch:
        patch.setattr(inputs, "gateway_input_guidance_binding", unreadable)
        _finish(agent, paths, path, row)  # 里面核对了终态和答复都在
    assert turn.reported == ["settle_finished_input"]
    assert _receipt(paths, row["id"])["state"] == "queued" and len(_pending(paths)) == 1
    # 账修好以后，对账车道的那一步照旧把它结清
    assert inputs.reconcile_gateway_input_request(
        paths, request_id=row["id"], conversation_store=agent.conversation_store) == "terminal_unknown"
    assert _pending(paths) == []


@CHANNELS
def test_a_busy_receipt_and_one_with_other_content_stay_with_the_lane(turn, channel):
    agent, paths, path, row = turn(channel)
    with inputs.gateway_input_transition(paths, row["id"]), \
            inputs.finished_input_settlement(paths, row["id"], agent.conversation_store) as settle:
        assert settle is None
    _finish(agent, paths, path, row)
    receipt = _receipt(paths, row["id"])
    put_kept(inputs.gateway_input_receipt_path(paths, row["id"]), {**receipt, "state": "consumed"})
    with inputs.finished_input_settlement(paths, row["id"], agent.conversation_store) as settle:
        assert settle is None
