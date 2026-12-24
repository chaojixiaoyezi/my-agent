"""正常同户停止：登记不是送达；插话只在原代收到停止后收尾。"""

import hashlib
import json
from contextlib import closing
from http.client import HTTPConnection
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations
from agent_py_agent.agent.gateway_parts import stop_convergence
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    reconcile_gateway_input_request,
)
from agent_py_agent.agent.gateway_parts.io import gateway_turn_transition, read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_execution import _handle_gateway_request
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation


@pytest.fixture
def loopback(tmp_path):
    token = uuid4().hex
    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False,
        enable_self_learning=False, memory_curator_enabled=False, gateway_auth_token=token,
    ), tmp_path)
    profile_id = uuid4().hex
    assert execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": {
        "model_backend": "echo", "model_name": "test", "transport": "offline", "capability": "agentic",
    }})["ok"]
    assert execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})["ok"]
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    server = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))

    def request(method, route, body=None):
        headers = {"X-User-Id": "local-agent", "X-Channel": "chat", "X-Gateway-Token": token,
                   "X-Conversation-Id": "held-stop", "Content-Type": "application/json"}
        data = None if body is None else json.dumps({"conversation_id": "held-stop", **body})
        with closing(HTTPConnection(*server.server.server_address, timeout=10)) as client:
            client.request(method, route, data, headers)
            with client.getresponse() as response:
                return response.status, json.loads(response.read())

    def advance(operation_id):
        step = server.server._lanes.submit_stop_maintenance(
            lambda: operations._advance_stop_obligation(agent, paths, operation_id),
        )
        assert step is not None
        return step.result(timeout=10)

    server.start()
    unregister = stop_convergence.register_stop_obligation_waker(paths, lambda: None)
    try:
        yield SimpleNamespace(agent=agent, paths=paths, request=request, advance=advance)
    finally:
        unregister()
        server.stop()
        agent.tools.close_mcp_clients()


def _claim_ask(loopback, prompt):
    code, reply = loopback.request("POST", "/ask", {
        "prompt": prompt, "delivery_intent": "queue", "metadata": {"message_id": prompt},
    })
    assert code == 202 and reply["delivery_status"] == "accepted", (code, reply)
    claim = claim_request(loopback.paths, loopback.paths.inbox / f"{reply['request_id']}.json")
    assert claim is not None
    return claim


def _finish(loopback, claim):
    response = _handle_gateway_request(loopback.agent, claim.path)
    _finish_claimed_gateway_request(
        loopback.paths, claim.path, claim.request_id, response, execution_agent=loopback.agent,
        conversation_store=loopback.agent.conversation_store,
        expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
    )
    code, result = loopback.request("GET", f"/result/{claim.request_id}")
    assert code == 200, (code, result)
    return result


def _stop_status(loopback, operation_id):
    code, result = loopback.request("GET", f"/control-status/{operation_id}")
    assert code == 200 and result["operation_id"] == result["receipt_id"] == operation_id
    return result


def _delivered_to_original(reply, turn):
    facts = reply.get("details", {}).get("convergence", {})
    return (reply["request_id"] == turn and reply["delivery_status"] == "accepted"
            and facts.get("proofs", {}).get("cancel_delivered") is True)


@pytest.mark.parametrize("with_steer", [False, True], ids=["held-turn", "steer-closeout-new-turn"])
def test_held_stop_distinguishes_admission_from_delivery(loopback, monkeypatch, with_steer):
    original = _claim_ask(loopback, "held-original")
    target = original.request_id
    observations = {}
    generate = EchoBackend.generate

    def during_model(self, prompt, *args, **kwargs):
        if observations:
            return generate(self, prompt, *args, **kwargs)
        original_turn = read_json_file(original.path)
        observations["thread"] = original_turn["conversation_claim"]["thread_id"]
        if with_steer:
            code, steer = loopback.request("POST", "/control", {
                "command": "/btw follow-up", "metadata": {"message_id": "steer-ordinary", "expected_turn_id": target},
            })
            assert code in (200, 202) and steer["ok"] and steer["guidance_dedupe_key"], (code, steer)
            observations["steer"] = steer
        with gateway_turn_transition(loopback.paths, target):
            code, first = loopback.request("POST", "/control", {
                "command": "/stop", "metadata": {"message_id": "stop-ordinary"},
            })
            assert code == 202 and first["ok"], (code, first)
            operation_id = first["operation_id"]
            observations["first"] = first
            if not with_steer:
                loopback.advance(operation_id)
            observations["held"] = _stop_status(loopback, operation_id)
        assert not _delivered_to_original(observations["held"], target)
        loopback.advance(operation_id)  # 发布已有原代围栏。
        observations["started"] = _stop_status(loopback, operation_id)
        loopback.advance(operation_id)  # 执行首次送达和证据检查，原模型仍在此接缝。
        observations["delivered"] = _stop_status(loopback, operation_id)
        # pending 条目只表示收敛义务。放行原模型前须确认同一目标实际收到取消。
        assert _delivered_to_original(observations["delivered"], target), observations["delivered"]
        return generate(self, prompt, *args, **kwargs)

    monkeypatch.setattr(EchoBackend, "generate", during_model)
    result = _finish(loopback, original)
    assert result["status"] == "interrupted", (result["status"], observations.get("held"))
    first, held, started, delivered = (observations[name] for name in ("first", "held", "started", "delivered"))
    operation_id = first["operation_id"]
    for reply in (first, held):
        assert (reply["control_state"], reply["delivery_status"], reply["request_id"]) == ("prepared", "unknown", target), reply
        assert "等待送达" in reply["message"] and "预计" in reply["message"]
        assert "convergence" not in reply.get("details", {})
    assert (started["control_state"], started["delivery_status"]) == ("executing", "unknown"), started
    assert "尚未确认送达" in started["message"]
    assert delivered["control_state"] == "stop_convergence_pending" and delivered["delivery_status"] == "accepted"
    assert delivered["details"]["convergence"]["proofs"]["cancel_delivered"] is True
    assert delivered["details"]["convergence"]["proofs"]["physical_exit"] is False
    loopback.advance(operation_id)
    finished = _stop_status(loopback, operation_id)
    assert finished["control_state"] == "completed" and finished["ok"] and finished["delivery_status"] == "accepted"
    assert finished["details"]["convergence"]["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, True)
    assert all(reply["operation_id"] == reply["receipt_id"] == operation_id and reply["request_id"] == target
               for reply in (first, held, started, delivered, finished))

    if with_steer:
        thread = observations["thread"]
        key = observations["steer"]["guidance_dedupe_key"]
        digest = hashlib.sha256(f"steer_closeout_replay|{thread}|{key}".encode()).hexdigest()
        replay_id = f"steer-replay-{digest[:24]}"
        replay = claim_request(loopback.paths, loopback.paths.inbox / f"{replay_id}.json")
        assert replay is not None
        reply = _finish(loopback, replay)
        assert reply["ok"] and reply["kind"] == "steer_closeout_replay"
        # 规范终态与输入账由独立维护阶段对账，GET 本身不写入状态。
        assert reconcile_gateway_input_request(
            loopback.paths, request_id=replay_id, conversation_store=loopback.agent.conversation_store,
        ) == "consumed"
        code, input_status = loopback.request("GET", f"/input-status/{replay_id}")
        assert code == 200 and input_status["input_state"] == "consumed"
        assert not (loopback.paths.inbox / f"{replay_id}.json").exists()
        code, new = loopback.request("POST", "/control", {
            "command": "/new", "metadata": {"message_id": "new-ordinary"},
        })
        assert code == 200 and new["ok"] and new["details"]["binding_confirmed"]
        assert new["details"]["thread_id"] != thread
        next_turn = _claim_ask(loopback, "next-ordinary")
        assert _finish(loopback, next_turn)["ok"]
        next_record = read_json_file(loopback.paths.terminal / next_turn.path.name)
        assert next_record["conversation_claim"]["thread_id"] == new["details"]["thread_id"]
