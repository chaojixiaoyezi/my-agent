"""单进程请求遇到真实资源退出未知时保留原认领，指导收尾仍按请求拒绝待处理输入。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.gateway_parts import request_errors, request_execution, request_worker
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.tests.test_bounded_call_error_origin import held_call


@pytest.fixture
def claimed(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    ensure_gateway_folders(paths)
    path = paths.inbox / "test-turn.json"
    write_json_file_atomic(path, {"id": path.stem, "kind": "ask", "goal": "核对", "status": "pending"})
    claim = claim_request(paths, path)
    assert claim is not None
    return paths, claim


def test_actual_bounded_unknown_retains_original_call_and_processing(claimed, monkeypatch):
    paths, claim = claimed
    before = claim.path.read_bytes()
    with held_call(monkeypatch, key="gateway-single-claim") as (error, call):
        request_worker.terminalize_unhandled_claimed_gateway_request(
            paths, claim.path, error, expected_execution_attempt_id=claim.execution_attempt_id,
            expected_lease_epoch=claim.lease_epoch)
        assert call.retained() and call.worker.is_alive()
        assert claim.path.read_bytes() == before
        assert not (paths.terminal / claim.path.name).exists()
        assert not (paths.responses / claim.path.name).exists()


@pytest.mark.parametrize("fault", ["none", "id", "attempt", "epoch", "owner", "call", "reason", "entered", "spoof"])
def test_persisted_unknown_requires_original_tuple_and_error(claimed, fault):
    _, claim = claimed
    request = read_json_file(claim.path)
    error = BoundedCallExitUnconfirmedError("bounded-call:original", "worker_exit_unconfirmed")
    observation = {"schema_version": "gateway_execution_outcome.v1", "status": "unknown", "phase": "bounded_call_exit",
                   "operation_entered": None, "error_code": error.error_code, "call_id": error.call_id,
                   "reason": error.reason, "request_id": claim.request_id, "lease_epoch": claim.lease_epoch,
                   "execution_attempt_id": claim.execution_attempt_id, "lease_owner": claim.lease_owner}
    request["execution_outcome"] = observation
    if fault != "none" and fault != "spoof":
        field, replacement = {"id": ("request_id", "other"), "attempt": ("execution_attempt_id", "other"),
                              "epoch": ("lease_epoch", True), "owner": ("lease_owner", "other"),
                              "call": ("call_id", "other"), "reason": ("reason", "other"),
                              "entered": ("operation_entered", False)}[fault]
        observation[field] = replacement
    if fault == "spoof":
        spoof = RuntimeError("unrelated")
        spoof.error_code = error.error_code
        error = spoof
    expected = claim.request_id, claim.execution_attempt_id, claim.lease_epoch
    assert request_errors.recorded_bounded_request_unknown(error, request, expected) is (fault == "none")


@pytest.mark.parametrize("failure", [None, RuntimeError("原业务失败")])
@pytest.mark.parametrize("reject_fails", [False, True])
def test_guidance_settle_rejects_pending_despite_ordinary_failure(failure, reject_fails):
    seen = []

    def reject(request_id, **kwargs):
        seen.append((request_id, kwargs))
        if reject_fails:
            raise OSError("原普通 guidance 失败")

    agent = SimpleNamespace(conversation_store=SimpleNamespace(guidance=SimpleNamespace(
        recovery=SimpleNamespace(reject_pending=reject))))
    request_execution._settle_pending_gateway_guidance(agent, "same-request", failure)
    assert seen == [("same-request", {"reject_reserved": True, "failure": failure})]
