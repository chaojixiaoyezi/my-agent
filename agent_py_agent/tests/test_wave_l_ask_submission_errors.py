"""用真实回环 HTTP、认证和入队事务验证输入提交故障的处置回执。"""

import errno
import json

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers, input_delivery_service
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_gateway_c_http_wait import request
from agent_py_agent.tests.test_local_ask_owner_transport import _http_case


@pytest.mark.parametrize(
    "user_id, channel, owner",
    [
        pytest.param("local-agent", "chat", OwnerIdentity.local_main(), id="local-main"),
        pytest.param("alice", "feishu", OwnerIdentity.provider_user("feishu", "alice"), id="feishu-owner"),
    ],
)
@pytest.mark.parametrize(
    "failure, error_code, outcome",
    [
        ("prepare", "INPUT_SUBMISSION_NOT_STARTED", "not_started"),
        ("pending", "INPUT_SUBMISSION_UNCONFIRMED", "unknown"),
        ("inbox", "INPUT_SUBMISSION_UNCONFIRMED", "unknown"),
        ("queued", "INPUT_QUEUE_RECEIPT_FINALIZATION_FAILED", "action_committed"),
    ],
)
def test_ask_storage_failure_preserves_original_id(tmp_path, monkeypatch, user_id, channel, owner,
                                                  failure, error_code, outcome):
    headers = {"X-User-Id": user_id, "X-Channel": channel}
    ask = {
        "goal": "核对提交状态",
        "conversation_id": "submission-test",
        "delivery_intent": "queue",
        "metadata": {"message_id": "submission-test", "channel_chat_type": "private"},
    }
    request_id, _ = http_input_identity(user_id=user_id, channel=channel, conversation_id="submission-test",
                                        message_id="submission-test")
    status_path = f"/input-status/{request_id}"
    private_detail = "private-storage-detail"

    with _http_case(tmp_path, monkeypatch) as (_agent, _gate, server):
        receipt_path = input_delivery_service.gateway_input_receipt_path(server.paths, request_id)
        inbox_path = server.paths.inbox / f"{request_id}.json"
        real_write = input_delivery_service.write_json_file_atomic
        real_prepare = http_handlers._prepare_http_gateway_input

        def fail_before_receipt(server, scope, payload):
            real_prepare(server, scope, payload)
            raise OSError(errno.EIO, private_detail, str(receipt_path))

        def fail_write(path, payload, **options):
            state = payload.get("state") if path == receipt_path else "inbox" if path == inbox_path else None
            if failure == state == "queued":
                raise OSError(errno.EIO, private_detail, str(path))
            real_write(path, payload, **options)
            if state == failure:
                # 写入调用可在发布后报错，此时调用方还未获得成功证据。
                raise OSError(errno.EIO, private_detail, str(path))

        with monkeypatch.context() as fault:
            if failure == "prepare":
                fault.setattr(http_handlers, "_prepare_http_gateway_input", fail_before_receipt)
            else:
                fault.setattr(input_delivery_service, "write_json_file_atomic", fail_write)
            code, body = request(server, "POST", "/ask", ask, headers=headers)

        assert code == 500
        assert body["ok"] is False
        assert body["error_code"] == error_code
        assert body["request_id"] == request_id
        assert body["effect_outcome"] == outcome
        assert body["error"] == body["message"]
        assert body["retryable"] is (outcome == "not_started")
        assert body["message"]
        assert private_detail not in json.dumps(body) and str(tmp_path) not in json.dumps(body)

        inbox_version = inbox_path.stat().st_ino if failure in {"inbox", "queued"} else None
        if outcome == "not_started":
            assert not receipt_path.exists() and not inbox_path.exists()
            assert "原请求 ID" in body["next_action"]
        else:
            assert body["status_path"] == status_path
            assert status_path in body["next_action"]
            code, status = request(server, "GET", body["status_path"], headers=headers)
            assert code == 200
            assert status["request_id"] == request_id and status["input_state"] == "pending"
            if failure == "pending":
                assert not inbox_path.exists()

        code, retry = request(server, "POST", "/ask", ask, headers=headers)
        assert code == 202
        assert retry["request_id"] == request_id and retry["input_state"] == "queued"
        assert frozen_request_owner(read_json_file(inbox_path)) == owner
        assert sorted(server.paths.inbox.glob("*.json")) == [inbox_path]
        if inbox_version is not None:
            assert inbox_path.stat().st_ino == inbox_version
