"""原请求结束后用同一幂等键重放 sessions.submit：回执须带原请求身份且不可重放，不再报宿主未就绪。"""
from __future__ import annotations

from uuid import uuid4

from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    raise_if_input_reconcile_unsettled,
    read_gateway_input_receipt,
    reconcile_gateway_input_receipts,
)
from agent_py_agent.tests.test_gateway_managed_workspace_submit import (  # noqa: F401
    P1_2_PENDING,
    _call,
    _workspace,
    portal,
)
from agent_py_agent.tests.test_mega_business_api_actions import background_http  # noqa: F401

# 全部用例都经已移除的 sessions.submit 入口，随 P1-2 的 owner 决定一并移植或删除。
pytestmark = P1_2_PENDING


# 函数用途: 走真实受理→认领→处理→对账链，把一条本人门户输入推进到终态未知并返回其原请求编号与参数。
def _terminal_unknown_submission(portal, monkeypatch):  # noqa: F811
    from agent_py_agent.agent.backends import http
    from agent_py_agent.agent.gateway_parts.queue_service import (
        claim_request,
        ensure_gateway_folders,
    )
    from agent_py_agent.agent.gateway_parts.request_worker import (
        _process_claimed_gateway_request_path,
    )
    from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
    from agent_py_agent.tests.test_session_task_real_chain import ScriptedWire

    server, base, accounts, _lifecycle = portal
    ensure_gateway_folders(server.paths)
    base.config.stream_enabled = False
    profile = str(uuid4())
    execute_model_profile_operation(base, "add", {"profile_id": profile, "profile": {
        "model_backend": "openai_compatible", "model_name": "managed-receipt-stub",
        "api_base": "http://127.0.0.1:9/v1", "api_key": "synthetic-model-credential",
    }})
    execute_model_profile_operation(base, "set_initial", {"profile_id": profile})
    monkeypatch.setattr(http, "post_json", ScriptedWire())
    params = {"goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "alice"))}}
    status, accepted = _call(portal, "sessions.submit", params)
    assert status == 202, accepted
    request_id = accepted["data"]["request_id"]
    claim = claim_request(server.paths, server.paths.inbox / f"{request_id}.json")
    assert claim is not None
    assert _process_claimed_gateway_request_path(base, server.paths, claim.path, claim.lease_owner, claim=claim)
    summary = reconcile_gateway_input_receipts(server.paths, base)
    raise_if_input_reconcile_unsettled(summary)
    receipt = read_gateway_input_receipt(server.paths, request_id, snapshot_only=True)
    assert receipt.state == "terminal_unknown", receipt
    return request_id, params, receipt


def test_terminal_replay_reports_original_request_identity_without_replay(portal, monkeypatch):  # noqa: F811
    server = portal[0]
    request_id, params, receipt = _terminal_unknown_submission(portal, monkeypatch)
    for _ in range(2):
        status, replay = _call(portal, "sessions.submit", params)
        assert status == 503 and replay["effect_outcome"] == "unknown", replay
        error = replay["error"]
        assert error["code"] == "OUTCOME_UNKNOWN", replay
        details = {item["key"]: item["value"] for item in error["details"]}
        assert details["request_id"] == request_id and details["input_state"] == "terminal_unknown", details
        assert details["retry_same_request"] is False and "新的幂等键" in details["next_action"], details
        assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == receipt
        assert not (server.paths.inbox / f"{request_id}.json").exists()


def test_terminal_replay_with_changed_input_still_conflicts(portal, monkeypatch):  # noqa: F811
    server = portal[0]
    request_id, params, receipt = _terminal_unknown_submission(portal, monkeypatch)
    status, conflict = _call(portal, "sessions.submit", {**params, "goal": "另一条输入"})
    assert status == 409 and conflict["error"]["code"] == "IDEMPOTENCY_CONFLICT", conflict
    assert not any(item["key"] == "request_id" for item in conflict["error"]["details"]), conflict
    assert read_gateway_input_receipt(server.paths, request_id, snapshot_only=True) == receipt


def test_other_user_with_same_key_gets_independent_acceptance(portal, monkeypatch):  # noqa: F811
    request_id, _params, _receipt = _terminal_unknown_submission(portal, monkeypatch)
    accounts = portal[2]
    status, accepted = _call(portal, "sessions.submit",
                             {"goal": "请检查本人工作区", "workspace": {"cwd": str(_workspace(accounts, "bob"))}},
                             user="bob", conversation="portal-bob")
    assert status == 202 and accepted["data"]["request_id"] != request_id, accepted
