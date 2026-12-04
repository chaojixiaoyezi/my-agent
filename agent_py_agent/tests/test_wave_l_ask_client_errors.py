"""普通 TUI 与飞书作用域身份经过真实 HTTP 保留 /ask 的处置事实。"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts.http_handlers import _send_inbox_refused
from agent_py_agent.agent.gateway_parts.inbox_fairness import GatewayInboxRefused
from agent_py_agent.agent.gateway_parts.input_identity import http_input_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_http_client import (
    GatewayAskSubmissionRejected,
    GatewayAskSubmissionUnconfirmed,
    gateway_input_status_path,
)
from agent_py_agent.cli.chat_parts.gateway_client import ChatRequestContent, submit_chat_request


@pytest.fixture
def ask_wire(tmp_path, monkeypatch, request):
    network, identity, scenario = request.param
    calls = []
    allocated = []

    class AskHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            request_id, _ = http_input_identity(
                user_id=payload["user_id"],
                channel=payload["channel"],
                conversation_id=payload["conversation_id"],
                message_id=payload["metadata"]["message_id"],
            )
            calls.append((self.path, dict(self.headers.items()), payload, request_id))
            if scenario == "disconnected":
                self.close_connection = True
                return
            if scenario in {"busy", "oversized"}:
                if scenario == "busy":
                    error = GatewayInboxRefused(
                        "GATEWAY_INBOX_SATURATED", bound="owner_count", limit=1000, occupied=1000, requested=1,
                    )
                else:
                    error = GatewayInboxRefused(
                        "GATEWAY_INBOX_PAYLOAD_TOO_LARGE", bound="owner_bytes",
                        limit=10_000_000, occupied=0, requested=10_000_001,
                    )
                _send_inbox_refused(self, error)
                return

            disposition = "not_started" if scenario == "not_started" else "action_committed"
            returned_id = "different-request" if scenario == "mismatched" else request_id
            raw = json.dumps({
                "ok": False,
                "error_code": "INPUT_SUBMISSION_NOT_STARTED" if scenario == "not_started" else (
                    "INPUT_QUEUED_RECEIPT_WRITE_FAILED"
                ),
                "effect_outcome": disposition,
                "retryable": scenario == "not_started",
                "request_id": returned_id,
                "status_path": gateway_input_status_path(returned_id),
                "next_action": "请核对 Gateway 日志后用原请求 ID 重试。"
                if scenario == "not_started" else gateway_input_status_path(returned_id),
            }).encode() if scenario != "broken" else b'{"effect_outcome":'
            self.send_response(413 if scenario == "broken" else 500)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    with ThreadingHTTPServer(("127.0.0.1", 0), AskHandler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            monkeypatch.setenv("MY_AGENT_TUI_NETWORK", "1" if network else "0")
            agent = SimpleNamespace(
                config=SimpleNamespace(
                    gateway_port=server.server_port, gateway_request_timeout=1, gateway_auth_token="test-token",
                ),
                home_paths=SimpleNamespace(root=tmp_path / "home"),
                gateway_request_identity=lambda: identity,
            )
            content = ChatRequestContent(
                prompt="同一原输入", inject=[], prompt_files=[], save=False, show_prompt=False,
                resume_context=None, chat_session_id="chat-session", client_message_id="stable-message",
            )
            paths = gateway_paths_from_root(tmp_path / "gateway")
            yield SimpleNamespace(
                calls=calls,
                allocated=allocated,
                paths=paths,
                submit=lambda: submit_chat_request(paths, content, agent, on_request_allocated=allocated.append),
                scenario=scenario,
            )
        finally:
            server.shutdown()
            worker.join()

    assert len(calls) == 1
    (path, headers, payload, request_id), = calls
    headers = {key.lower(): value for key, value in headers.items()}
    assert path == "/ask"
    assert allocated == [request_id]
    assert headers["x-user-id"] == payload["user_id"] == identity["user_id"]
    assert headers["x-channel"] == payload["channel"] == identity["channel"]
    assert headers["x-gateway-token"] == "test-token"
    assert payload["metadata"]["message_id"] == "stable-message"
    if "channel_chat_id" in identity:
        assert headers["x-channel-chat-id"] == payload["metadata"]["channel_chat_id"] == identity["channel_chat_id"]
        assert headers["x-channel-chat-type"] == payload["metadata"]["channel_chat_type"] == "group"
    assert not paths.inbox.exists()


_LOCAL = {"user_id": "local-agent", "channel": "chat"}
_FEISHU = {
    "user_id": "ou_scope-user", "channel": "feishu",
    "channel_chat_id": "oc_scope-chat", "channel_chat_type": "group",
}
_TRANSPORT_AND_SCOPE = [(False, _LOCAL), (False, _FEISHU), (True, _LOCAL), (True, _FEISHU)]


@pytest.mark.parametrize(
    "ask_wire",
    [(*target, scenario) for target in _TRANSPORT_AND_SCOPE for scenario in ("busy", "oversized", "not_started")],
    indirect=True,
)
def test_known_rejection_keeps_wire_details(ask_wire):
    with pytest.raises(GatewayAskSubmissionRejected) as captured:
        ask_wire.submit()
    error = captured.value
    assert error.request_id == ask_wire.allocated[0]
    assert error.effect_outcome == "not_started"
    assert error.next_action in str(error)
    assert "请勿重发" not in str(error)
    if ask_wire.scenario == "busy":
        assert (error.status, error.error_code) == (503, "GATEWAY_INBOX_SATURATED")
        assert error.retryable
        assert error.retry_after == str(GatewayInboxRefused.retry_after)
        assert error.retry_after in str(error)
        assert (error.bound, error.limit, error.occupied, error.requested) == ("owner_count", 1000, 1000, 1)
    elif ask_wire.scenario == "oversized":
        assert (error.status, error.error_code) == (413, "GATEWAY_INBOX_PAYLOAD_TOO_LARGE")
        assert not error.retryable and error.retry_after is None
        assert (error.bound, error.limit, error.occupied, error.requested) == ("owner_bytes", 10_000_000, 0, 10_000_001)
        assert "上限 10000000" in str(error) and "本次需要 10000001" in str(error)
        assert "新请求 ID" in error.next_action
    else:
        assert (error.status, error.error_code) == (500, "INPUT_SUBMISSION_NOT_STARTED")
        assert error.retryable


@pytest.mark.parametrize("ask_wire", [(*target, "committed") for target in _TRANSPORT_AND_SCOPE], indirect=True)
def test_committed_with_failed_receipt_keeps_original_observation(ask_wire):
    request_id, chunk_path, response_path = ask_wire.submit()
    assert request_id == ask_wire.allocated[0]
    assert request_id in chunk_path.name and request_id in response_path.name


@pytest.mark.parametrize(
    "ask_wire",
    [(*target, scenario) for target in _TRANSPORT_AND_SCOPE for scenario in ("broken", "disconnected", "mismatched")],
    indirect=True,
)
def test_unconfirmed_response_keeps_only_original_id(ask_wire):
    with pytest.raises(GatewayAskSubmissionUnconfirmed) as captured:
        ask_wire.submit()
    assert captured.value.request_id == ask_wire.allocated[0]
    assert "受理未确认" in str(captured.value)
    assert "请勿重发" in str(captured.value)
    assert "different-request" not in str(captured.value)
