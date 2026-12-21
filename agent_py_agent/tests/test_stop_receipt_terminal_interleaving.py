"""冻结的原回合自然完成时，停止回执始终绑定原回合。"""
from contextlib import ExitStack
from functools import partial

import pytest

from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import control_operation_service as operations, stop_convergence
from agent_py_agent.agent.gateway_parts.control_service import GatewayControlScope
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_execution import _handle_gateway_request
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.gateway_parts.response_renderer import read_gateway_terminal_envelope_report
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation


@pytest.fixture
def local_stop(tmp_path):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    enable_plugins=False, enable_self_learning=False,
                                    memory_curator_enabled=False), tmp_path)
    profile_id = "b53f1b7e-724f-463e-88c4-40e03e6291b0"
    assert execute_model_profile_operation(agent, "add", {"profile_id": profile_id, "profile": {
        "model_backend": "echo", "model_name": "test", "transport": "offline", "capability": "agentic",
    }})["ok"]
    assert execute_model_profile_operation(agent, "set_default", {"profile_id": profile_id})["ok"]
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    scope = GatewayControlScope("local-agent", "chat", "receipt-race", {"message_id": "stop-original"})
    command = parse_conversation_control("/stop")
    submit = partial(operations.execute_gateway_control_operation, agent, paths, command, scope,
                     command_text="/stop")
    with ExitStack() as maintenance:
        maintenance.callback(stop_convergence.register_stop_obligation_waker(paths, lambda: None))
        try:
            yield agent, paths, submit, maintenance.close
        finally:
            agent.tools.close_mcp_clients()


def _observe(agent, paths, operation_id):
    receipt = operations.reconcile_gateway_control_operation(agent, paths, operation_id)
    assert receipt is not None
    return operations.gateway_control_operation_status_payload(receipt)


@pytest.mark.parametrize("finish_order", ["before_lane", "during_delivery"])
def test_bound_stop_finishes_after_the_original_turn_closes(local_stop, monkeypatch, finish_order):
    agent, paths, submit, retire_lane = local_stop
    target, pending, _ = submit_gateway_ask(paths, params=GatewayAskParams(
        prompt="回执测试。", chat_session_id="receipt-race",
    ))
    claim = claim_request(paths, pending)
    assert claim is not None
    response = _handle_gateway_request(agent, claim.path)
    assert response["ok"] is True
    terminal_path = paths.terminal / claim.path.name
    assert claim.path.exists() and not terminal_path.exists()

    initial = operations.gateway_control_operation_status_payload(submit())
    op_id = initial["operation_id"]
    assert (initial["receipt_id"], initial["request_id"], initial["ok"], initial["delivery_status"],
            initial["control_state"]) == (op_id, target, True, "unknown", "stop_convergence_pending")
    assert initial["details"]["convergence"]["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, False)

    def finish():
        _finish_claimed_gateway_request(
            paths, claim.path, target, response, execution_agent=agent, conversation_store=agent.conversation_store,
            expected_execution_attempt_id=claim.execution_attempt_id, expected_lease_epoch=claim.lease_epoch,
        )
        terminal = read_gateway_terminal_envelope_report(terminal_path, request_id=target)
        assert terminal.load_error is None and not terminal.durability_pending
        assert terminal.payload["terminal_response"]["status"] == response["status"]
        assert not claim.path.exists()

    observed = []
    if finish_order == "before_lane":
        finish()
        # 调度消费者退出后，原件仍是 prepared；查同一回执不得因没有在线接管者而失去目标。
        retire_lane()
        observed.append(_observe(agent, paths, op_id))
    else:
        deliver = operations.execute_gateway_conversation_control

        def complete_before_delivery(*args, **kwargs):
            assert not terminal_path.exists()
            finish()
            return deliver(*args, **kwargs)

        monkeypatch.setattr(operations, "execute_gateway_conversation_control", complete_before_delivery)

    # 第一拍可只发布栅栏，第二拍按同一份既有义务投递；不是等待/重试操作。
    operations._advance_stop_obligation(agent, paths, op_id)
    observed.append(_observe(agent, paths, op_id))
    if observed[-1]["control_state"] != "completed":
        operations._advance_stop_obligation(agent, paths, op_id)
        observed.append(_observe(agent, paths, op_id))
    assert terminal_path.exists(), "阶段接缝未执行真实终态发布"
    assert all(r["operation_id"] == r["receipt_id"] == op_id for r in observed)
    assert [r["request_id"] for r in observed] == [target] * len(observed), [
        (r["control_state"], r["request_id"], r["ok"], r["delivery_status"],
         (r.get("details") or {}).get("convergence", {}).get("manifest_complete"))
        for r in observed
    ]
    final = observed[-1]
    convergence = final["details"]["convergence"]
    assert (final["control_state"], final["ok"], final["delivery_status"], convergence["manifest_complete"]) == (
        "completed", True, "accepted", True,
    ), final
    assert convergence["proofs"] == dict.fromkeys(stop_convergence.STOP_PROOF_NAMES, True)
    assert operations.gateway_control_operation_status_payload(submit()) == final


def test_idle_stop_does_not_claim_delivery_to_a_target(local_stop):
    agent, paths, submit, _ = local_stop
    initial = operations.gateway_control_operation_status_payload(submit())
    assert initial["request_id"] == "" and initial["ok"] is False
    assert initial["control_state"] == "completed" and "没有运行" in initial["message"]
    assert _observe(agent, paths, initial["operation_id"]) == initial
