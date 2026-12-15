"""停止、失败和父级收口的确定性交错；只用同一临时主体自己的请求。"""
from __future__ import annotations

import time

import pytest

from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_execution as execution
from agent_py_agent.agent.gateway_parts.io import read_json_file, update_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import (
    claim_request,
    ensure_gateway_folders,
    mark_request_stopping_payload,
)
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_continuation import (
    _clear_prepared_model_wait,
    _record_model_wait,
)
from agent_py_agent.agent.gateway_parts.request_worker import _finish_claimed_gateway_request
from agent_py_agent.agent.runtime_db.operations import model_transport_scope
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture(params=["local", "feishu"])
def turn(tmp_path, request):
    feishu = request.param == "feishu"
    owner = dict(my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="fixture") if feishu else {}
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False, **owner)
    agent = SimpleAgent(config, tmp_path / "work")
    try:
        paths = gateway_paths(agent)
        ensure_gateway_folders(paths)
        user = "fixture" if feishu else agent.home_paths.owner_id
        channel = {"channel": "feishu"} if feishu else {}
        params = GatewayAskParams(prompt="fixture", chat_session_id="turn", canonical_user_id=user,
                                  channel_user_id=user, tui_streaming=not feishu, **channel)
        _, pending, _ = submit_gateway_ask(paths, params=params)
        claim = claim_request(paths, pending)
        assert claim is not None
        yield agent, paths, claim, user
    finally:
        agent.tools.close_mcp_clients()


@pytest.mark.parametrize("order,stopped", [
    ("stop_then_error", True),
    ("fence_then_interrupt", True),
    ("cancel_then_interrupt", True),
    ("stop_marker_alone", True),
    ("stop_during_shutdown", True),
    ("fence_then_cancel", True),
    ("transport_only", True),
    ("transport_fence", True),
    ("transport_cancel", True),
    ("transport_both", True),
    ("transport_unfenced", False),
    ("failure_then_stop", False),
    ("projected_failure_then_stop", False),
    ("timeout_then_stop", False),
    ("unrelated_error", False),
    ("other_epoch", False),
])
def test_stop_winner_is_frozen_before_guidance_and_parent_closeout(turn, monkeypatch, order, stopped):
    agent, paths, claim, user = turn
    request_id = claim.request_id

    def fence():
        update_json_file_atomic(claim.path, lambda row: {**row, "tool_stop_fence": "fixture-stop"})

    def cancel():
        update_json_file_atomic(claim.path, lambda row: mark_request_stopping_payload(row, user_id=user, now=time.time()))

    def transport(context):
        # 原模型工项可在封闭 RuntimeDB 后、外层控制写入请求前就退出。
        repo = agent.subagents.runtime_db
        task = repo.create_task(task_id=request_id, owner_id=agent.home_paths.owner_id, thread_id="turn")
        task_run = repo.create_task_run(task_id=task["task_id"])
        run = repo.create_agent_run(task_run_id=task_run["task_run_id"], run_id=request_id, role="main")
        root = run["agent_run_id"]
        attempt = repo.create_attempt(root)["attempt_id"]
        writer = GatewayTaskBindingWriter(claim.path, request_id, context["request"], claim.execution_attempt_id)
        assert writer.bind_runtime_authority({
            "invocation_run_id": request_id, "task_id": request_id, "run_id": request_id,
            "agent_run_id": root, "attempt_id": attempt,
        })
        assert _record_model_wait(claim, "fixture-call", "prepared") == "recorded"
        if order != "transport_unfenced":
            assert repo.publish_thread_stop([("turn", root, attempt)], "fixture-stop")
        try:
            with model_transport_scope(agent, attempt):
                assert order == "transport_unfenced"
                raise InterruptedError("fixture unrelated I/O")
        finally:
            assert _clear_prepared_model_wait(claim, "fixture-call") == "recorded"
            if order in ("transport_fence", "transport_both"):
                fence()
            if order in ("transport_cancel", "transport_both"):
                cancel()
            repo.settle_agent_run(agent_run_id=root, attempt_id=attempt,
                                  status="failed" if order == "transport_unfenced" else "cancelled")

    def body(context, _writer):
        if order.startswith("transport_"):
            return transport(context)
        if order == "projected_failure_then_stop":
            context["response"].update(status="failed", ok=False, error_code="UNKNOWN_ERROR")
            return
        assert _record_model_wait(claim, "fixture-call", "prepared") == "recorded"
        if order == "timeout_then_stop":
            assert _record_model_wait(claim, "fixture-call", "timeout") == "recorded"
            fence()
            cancel()
            raise ProviderTimeoutError("fixture deadline", stage="wall_clock")
        if order == "stop_then_error":
            fence()
            assert _record_model_wait(claim, "fixture-call", "stop") == "recorded"
            raise RuntimeError("fixture teardown error")
        if order in ("stop_marker_alone", "stop_during_shutdown"):
            shutdown = order == "stop_during_shutdown"
            assert _record_model_wait(claim, "fixture-call", "stop", shutdown=shutdown) == "recorded"
            if shutdown:
                fence()
            raise InterruptedError("fixture")
        if order == "fence_then_cancel":
            fence()
            cancel()
            raise InterruptedError("fixture")
        if order == "fence_then_interrupt":
            fence()
            raise InterruptedError("fixture")
        if order == "cancel_then_interrupt":
            cancel()
            raise InterruptedError("fixture")
        if order == "other_epoch":
            update_json_file_atomic(claim.path, lambda row: {**row, "lease_epoch": claim.lease_epoch + 1})
            cancel()
            raise InterruptedError("fixture")
        raise ValueError("fixture business failure")

    settle = execution._settle_pending_gateway_guidance

    def cleanup(*args, **kwargs):
        if order in ("failure_then_stop", "projected_failure_then_stop"):
            fence()
            cancel()
        return settle(*args, **kwargs)

    monkeypatch.setattr(execution, "_execute_gateway_request_body", body)
    monkeypatch.setattr(execution, "_settle_pending_gateway_guidance", cleanup)
    response = execution._handle_gateway_request(agent, claim.path)
    expected = ("interrupted", True) if stopped else ("failed", False)
    assert response["owner_id"] == agent.home_paths.owner_id
    assert (response["status"], response["ok"]) == expected
    if stopped:
        assert response["error_code"] == "INTERRUPTED" and not response.get("user_error")
        assert response["interruption_reason"] == "request_cancelled"
    elif order == "timeout_then_stop":
        assert response["interruption_reason"] == "provider_wall_deadline"
    if order == "other_epoch":
        return  # 旧续片不为新一代提交终态。
    _finish_claimed_gateway_request(paths, claim.path, request_id, response, execution_agent=agent,
                                    expected_execution_attempt_id=claim.execution_attempt_id,
                                    expected_lease_epoch=claim.lease_epoch)
    terminal = read_json_file(paths.terminal / claim.path.name)
    proof = terminal["capability_closeout"]
    assert proof["acknowledged"] is True
    assert proof["reason"] == ("parent_turn_interrupted" if stopped else "parent_turn_ended")
    for row in (terminal, terminal["terminal_response"], proof["terminal_response"]):
        assert (row["status"], row["ok"]) == expected


@pytest.mark.parametrize("failure", ["result", "exception"])
@pytest.mark.parametrize("order", ["stop_first", "stop_marker", "failure_first", "deadline_first", "other_epoch"])
def test_provider_failure_freezes_stop_order_before_cleanup(turn, monkeypatch, failure, order):
    from agent_py_agent.tests.test_provider_transient_turn_resume import (
        _budget_error,
        _failed_result,
    )

    agent, paths, claim, user = turn

    def cancel():
        update_json_file_atomic(claim.path, lambda row: mark_request_stopping_payload(row, user_id=user, now=time.time()))

    def ask(_context):
        if order == "stop_marker":
            assert _record_model_wait(claim, "fixture-call", "prepared") == "recorded"
            assert _record_model_wait(claim, "fixture-call", "stop") == "recorded"
        elif order != "failure_first":
            if order == "deadline_first":
                assert _record_model_wait(claim, "fixture-call", "prepared") == "recorded"
                assert _record_model_wait(claim, "fixture-call", "timeout") == "recorded"
            elif order == "other_epoch":
                update_json_file_atomic(claim.path, lambda row: {**row, "lease_epoch": claim.lease_epoch + 1})
            cancel()
        if failure == "exception":
            raise _budget_error()
        return _failed_result("MODEL_STREAM_INCOMPLETE", tool_rounds=3)

    stop_lease = execution._stop_gateway_request_lease

    def cleanup(*args):
        if order == "failure_first":
            cancel()  # 错误已投影，清理才收到停止；此时不得重排，也不能改口说已停止。
        return stop_lease(*args)

    monkeypatch.setattr(execution, "_run_gateway_ask", ask)
    monkeypatch.setattr(execution, "_stop_gateway_request_lease", cleanup)
    response = execution._handle_gateway_request(agent, claim.path)
    stopped = order in {"stop_first", "stop_marker"}
    expected = ("interrupted", True, "已停止") if stopped else ("failed", False, "执行失败")

    def check(row):
        assert (row["status"], row["ok"], row.get("status_message")) == expected
        assert "provider_transient_resume" not in row and "restart_resume" not in row
        if stopped:
            assert row["interruption_reason"] == "request_cancelled"
            assert row["error_code"] == "INTERRUPTED" and not row.get("user_error") and not row["error"]
            assert not row["response"] and row["channel_delivery"]["projection_status"] == "suppressed_user_stop"
        else:
            assert row["error_code"] == ("MODEL_STREAM_INCOMPLETE" if failure == "result"
                                         else "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED")
        if failure == "result":
            assert row["tool_rounds"] == 3

    check(response)
    if order == "other_epoch":
        return  # 不替后继租约结算。
    _finish_claimed_gateway_request(paths, claim.path, claim.request_id, response, execution_agent=agent,
                                    expected_execution_attempt_id=claim.execution_attempt_id,
                                    expected_lease_epoch=claim.lease_epoch)
    assert not (paths.inbox / claim.path.name).exists()
    terminal = read_json_file(paths.terminal / claim.path.name)
    check(terminal["terminal_response"])
    check(terminal["capability_closeout"]["terminal_response"])
    check(read_json_file(paths.responses / claim.path.name))
