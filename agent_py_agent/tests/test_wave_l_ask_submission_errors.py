"""用真实回环 HTTP、认证和入队事务验证输入提交故障的处置回执。"""

import errno
import json
import threading
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts import http_handlers, inbox_fairness, input_delivery_service
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.io import read_json_file
from agent_py_agent.agent.gateway_parts.request_owner_binding import frozen_request_owner
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.kept_helpers import kept_exists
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
        ("inbox", "INPUT_SUBMISSION_NOT_STARTED", "not_started"),
        ("queued", "INPUT_SUBMISSION_NOT_STARTED", "not_started"),
        ("commit", "INPUT_SUBMISSION_UNCONFIRMED", "unknown"),
        ("after commit", "INPUT_QUEUE_RECEIPT_FINALIZATION_FAILED", "action_committed"),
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
        real_reserve = inbox_fairness.reserve_gateway_inbox

        def fail_before_receipt(server, scope, payload):
            real_prepare(server, scope, payload)
            raise OSError(errno.EIO, private_detail, str(receipt_path))

        def fail_write(path, payload, **options):
            real_write(path, payload, **options)
            if failure == (payload.get("state") if path == receipt_path else "inbox" if path == inbox_path else None):
                raise OSError(errno.EIO, private_detail, str(path))

        @contextmanager
        def fail_reservation(*args, **options):
            with real_reserve(*args, **options):
                yield
                if failure == "commit":
                    raise OSError(errno.EIO, private_detail)
            raise OSError(errno.EIO, private_detail)

        with monkeypatch.context() as fault:
            if failure == "prepare":
                fault.setattr(http_handlers, "_prepare_http_gateway_input", fail_before_receipt)
            elif failure.endswith("commit"):
                fault.setattr(inbox_fairness, "reserve_gateway_inbox", fail_reservation)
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

        # 名额、回执和排队请求一笔提交：要么都在，要么都不在。
        assert kept_exists(receipt_path) is kept_exists(inbox_path) is (outcome == "action_committed")
        if outcome == "not_started":
            assert "原请求 ID" in body["next_action"]
        else:
            assert body["status_path"] == status_path
            assert status_path in body["next_action"]
            code, status = request(server, "GET", body["status_path"], headers=headers)
            assert (code, status.get("input_state")) == ((200, "queued") if outcome == "action_committed" else (404, None))

        code, retry = request(server, "POST", "/ask", ask, headers=headers)
        assert code == 202
        assert retry["request_id"] == request_id and retry["input_state"] == "queued"
        assert frozen_request_owner(read_json_file(inbox_path)) == owner
        assert sorted(server.paths.inbox.glob("*.json")) == [inbox_path]


@pytest.mark.parametrize("intent", ["queue", "auto"])
def test_a_fresh_message_is_accepted_in_one_commit(tmp_path, monkeypatch, intent):
    """没有进行中的回合可接时，名额、回执和排队请求只落一次盘；重发同一条不再写新的请求。"""
    headers = {"X-User-Id": "alice", "X-Channel": "feishu"}
    ask = {"goal": "整理资料", "conversation_id": "one-commit", "delivery_intent": intent,
           "metadata": {"message_id": "one-commit", "channel_chat_type": "private"}}
    commits = []
    real = kept_files.transaction

    @contextmanager
    def counted(root, **options):
        outermost = (options.get("scope", "gateway") == "gateway"
                     and kept_files.open_transaction(kept_files.db_path_for_root(root, "gateway")) is None)
        with real(root, **options) as conn:
            before = conn.total_changes
            yield conn
            changed = conn.total_changes != before
        if outermost and changed:
            commits.append(threading.current_thread().name)

    with _http_case(tmp_path, monkeypatch) as (_agent, _gate, server):
        kept_files.enable_gateway_on_startup(server.paths.root)
        monkeypatch.setattr(kept_files, "transaction", counted)
        code, first = request(server, "POST", "/ask", ask, headers=headers)
        assert (code, first["input_state"]) == (202, "queued")
        accepted = [name for name in commits if "http" in name]
        assert len(accepted) == 1, commits
        stored = kept_files.read(server.paths.inbox / f"{first['request_id']}.json")
        code, again = request(server, "POST", "/ask", ask, headers=headers)
        assert (code, again["request_id"], again["input_state"]) == (202, first["request_id"], "queued")
        assert kept_files.read(server.paths.inbox / f"{first['request_id']}.json") == stored
