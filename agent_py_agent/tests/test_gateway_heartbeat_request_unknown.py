"""真实 Curator 心跳仍在运行时，单进程请求不能被普通异常结清。"""
import copy

import pytest

from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.request_errors import recorded_heartbeat_request_unknown
from agent_py_agent.agent.gateway_parts.request_worker import (
    terminalize_unhandled_claimed_gateway_request,
)
from agent_py_agent.tests.test_curator_heartbeat_error_origin import heartbeat_unknown
from agent_py_agent.tests.test_gateway_request_execution_unknown import claimed as claimed


@pytest.mark.parametrize("start_error", [False, True])
def test_unconfirmed_heartbeat_keeps_original_claim_and_exact_lease(claimed, tmp_path, monkeypatch, start_error):
    paths, claim = claimed
    payload = read_json_file(claim.path)
    expected = claim.request_id, claim.execution_attempt_id, claim.lease_epoch
    with heartbeat_unknown(tmp_path / "owner", monkeypatch, start_error=start_error) as (error, heartbeat, _, _env):
        observation = {
            "schema_version": "gateway_execution_outcome.v1", "status": "unknown",
            "phase": "curator_lease_heartbeat_stop", "operation_entered": None,
            "error_code": "TASK_RESOURCE_STOP_UNCONFIRMED", "lease_id": heartbeat.lease_id,
            "request_id": claim.request_id, "execution_attempt_id": claim.execution_attempt_id,
            "lease_owner": payload["lease_owner"], "lease_epoch": claim.lease_epoch,
        }
        payload["execution_outcome"] = observation
        write_json_file_atomic(claim.path, payload)
        before = claim.path.read_bytes()
        assert recorded_heartbeat_request_unknown(error, payload, expected)
        assert not recorded_heartbeat_request_unknown(copy.copy(error), payload, expected)
        for field in ("id", "execution_attempt_id", "lease_epoch", "lease_owner"):
            assert not recorded_heartbeat_request_unknown(error, {**payload, field: None}, expected)
        foreign = {**payload, "execution_outcome": {**observation, "lease_id": "another-lease"}}
        assert not recorded_heartbeat_request_unknown(error, foreign, expected)

        terminalize_unhandled_claimed_gateway_request(
            paths, claim.path, error, expected_execution_attempt_id=claim.execution_attempt_id,
            expected_lease_epoch=claim.lease_epoch)
        assert heartbeat.thread.is_alive() and claim.path.read_bytes() == before
        assert not (paths.terminal / claim.path.name).exists()
        assert not (paths.responses / claim.path.name).exists()
    assert not heartbeat.thread.is_alive()
    assert recorded_heartbeat_request_unknown(error, payload, expected)
