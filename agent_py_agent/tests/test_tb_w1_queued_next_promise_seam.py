"""真实 HTTP 受理与原派发器兑现排到下一轮的回执。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.base import EchoBackend, ModelResponse
from agent_py_agent.agent.gateway_parts import input_delivery_service as inputs
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.gateway_parts import request_worker as worker
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.cli.chat_client_context import (
    ActiveTurnInputDelivery,
    GatewayChatClientAgent,
    _active_turn_input_result,
)
from agent_py_agent.cli.gateway_process import _build_gateway_auth_middleware
from agent_py_agent.tests.test_steer_delivery_recovery import _free_port, _gateway_agent
from agent_py_agent.tests.test_v13_w4_conversation_steer_stop import _count0_steer, _terminal_target


@pytest.mark.parametrize('at_closeout', [False, True], ids=['after_done', 'during_closeout'])
def test_late_http_steer_runs_as_next_turn(tmp_path, monkeypatch, at_closeout):
    agent, paths = _gateway_agent(tmp_path)
    port = _free_port()
    client = GatewayChatClientAgent(SimpleNamespace(), replace(agent.config, gateway_port=port), agent.root,
                                    [agent.root], SimpleNamespace())
    server = GatewayHTTPServer(port, paths, params=GatewayHTTPServerParams(
        agent=agent, auth_middleware=_build_gateway_auth_middleware(agent.config)))
    monkeypatch.setattr(EchoBackend, 'generate', lambda _self, _prompt, **_options: ModelResponse(text='完成', backend='echo'))
    server.start()
    try:
        code, first = client.post_gateway_json('/ask', {'goal': '第一轮', 'conversation_id': 'active-cid',
            'metadata': {'message_id': 'turn-one'}}, timeout=5)
        assert code == 202 and first['input_state'] == 'queued', first
        request_id = first['request_id']
        claim = claim_request(paths, paths.inbox / (request_id + '.json'))
        assert claim is not None
        receipts = []

        def submit_steer():
            status, received = client.post_gateway_json('/ask', {'goal': '下一条消息', 'conversation_id': 'active-cid',
                'metadata': {'message_id': 'turn-two', 'expected_turn_id': request_id}}, timeout=5)
            assert status == 202, received
            if not at_closeout:
                assert _active_turn_input_result(status, received).delivery is ActiveTurnInputDelivery.QUEUED
            receipts.append(received['request_id'])

        if at_closeout:
            settle = request_execution._settle_pending_gateway_guidance

            def during_closeout(agent, turn_id, failure):
                assert turn_id == request_id
                submit_steer()
                return settle(agent, turn_id, failure)

            monkeypatch.setattr(request_execution, '_settle_pending_gateway_guidance', during_closeout)
        assert worker._process_claimed_gateway_request_path(agent, paths, claim.path, claim.lease_owner, claim=claim)
        assert read_json_file(paths.terminal / (request_id + '.json'))['terminal_response']['ok']
        if at_closeout:
            # 单进程由既有对账车道兑现未消费的插话，先观察终态再试派发。
            summary = inputs.reconcile_gateway_input_receipts(paths, agent)
            assert summary['errors'] == 0, summary
        else:
            submit_steer()
        assert len(receipts) == 1
        queued = inputs.read_gateway_input_receipt(paths, receipts[0])
        assert queued.state == 'queued' and queued.prepared_request['metadata']['expected_turn_id'] == request_id
        assert read_json_file(paths.inbox / (receipts[0] + '.json')) == queued.prepared_request
        received_claims = []
        monkeypatch.setattr(worker, 'admission', worker.GatewayAdmission())
        assert worker.dispatch_pending_requests(paths, worker.AdmissionLimits(1, 1), lambda claim, *_: received_claims.append(claim)) == 1
        assert [claim.request_id for claim in received_claims] == receipts
        assert not (paths.terminal / (receipts[0] + '.json')).exists()
    finally:
        server.stop()


@pytest.mark.parametrize("status", ["done", "failed"])
def test_count0_self_closed_target_dispatches(tmp_path, monkeypatch, status):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _terminal_target(paths, status)
    write_json_file_atomic(paths.inbox / "ordinary-id.json", _count0_steer())
    monkeypatch.setattr(worker, "admission", worker.GatewayAdmission())
    calls = []
    assert worker.dispatch_pending_requests(paths, worker.AdmissionLimits(1, 1), lambda *args: calls.append(args)) == 1
    assert len(calls) == 1 and calls[0][0].request_id == "ordinary-id"
    assert not (paths.terminal / "ordinary-id.json").exists()


@pytest.mark.parametrize("status", ["cancelled", "stopped", "interrupted"])
def test_stop_family_still_expires_with_typed_client_message(tmp_path, monkeypatch, status):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _terminal_target(paths, status)
    write_json_file_atomic(paths.inbox / "ordinary-id.json", _count0_steer())
    monkeypatch.setattr(worker, "admission", worker.GatewayAdmission())
    assert worker.dispatch_pending_requests(paths, worker.AdmissionLimits(1, 1), lambda *_: pytest.fail("ran")) == 0
    assert read_json_file(paths.terminal / "ordinary-id.json")["terminal_response"]["error_code"] == "EXPIRED_TARGET_TURN"
    message = gateway_client_error_message("EXPIRED_TARGET_TURN")
    assert "原状态、版本或目标" not in message and "重新发送" in message
    assert "已被停止" in message and "没有送入" in message and "没有开始新回合" in message
