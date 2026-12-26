"""飞书 /ask 的确定性拒绝应结清 FIFO 队头，瞬态失败应保留原提交。"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import patch

import pytest

from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.agent.adapter.protocol import IncomingMessage
from agent_py_agent.tests.test_adapter_manager import DummyAdapter

pytestmark = pytest.mark.usefixtures("gateway_client_credential")


@contextmanager
def _ask_gateway(status, error_code):
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            posts.append((self.path, payload))
            if payload["prompt"] == "/new":
                response = {"status": "control", "kind": "new", "ok": True, "message": "新会话已建立。"}
                self.send_response_only(200)
            else:
                response = {"message": "internal-detail-canary", "error": "internal-detail-canary"}
                if error_code is not None:
                    response["error_code"] = error_code
                self.send_response_only(status)
            body = json.dumps(response).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=lambda: server.serve_forever(0.01), daemon=True)
        thread.start()
        try:
            yield server.server_port, posts
        finally:
            server.shutdown()
            thread.join()


def _enqueue_pair(tmp_path, port, chat_type):
    manager = ChannelManager(gateway_port=port, delivery_state_dir=tmp_path / "delivery")
    adapter = DummyAdapter()
    adapter.adapter_name = "feishu"
    manager.register_adapter(adapter)
    for message_id, prompt in (("om_head", "处理这条消息"), ("om_tail", "/new")):
        actor = "ou_second" if chat_type == "group" and message_id == "om_tail" else "ou_first"
        assert manager.route_message(IncomingMessage(
            channel="feishu", user_id=actor, message_id=message_id, content=prompt,
            conversation_id="oc_chat", metadata={"feishu_chat_type": chat_type, "feishu_chat_id": "oc_chat"},
        ))
    return manager, adapter


def _advance(manager, message_id, state):
    # 与常驻调度器相同，每次从持久索引领取一个普通 FIFO 队头，仅推进一个阶段。
    worker = manager._delivery_worker
    now = time.time()
    head, = worker.store.due_lane_heads(now, urgent=False, limit=2)
    assert (head.provider_message_id, head.state) == (message_id, state)
    worker._process_record(head, now, steps=1)


def _steps(chat_type):
    # 单聊的纯文字在领取时就备好了正文；群里的要先领取，再看话题资料。
    return ("prepared", "submitted") if chat_type == "p2p" else ("prepared", "payload_ready", "submitted")


@pytest.mark.parametrize("chat_type", ["p2p", "group"])
@pytest.mark.parametrize(("status", "code", "reason", "action"), [
    (409, "IDEMPOTENCY_CONFLICT", "标识", "冲突"),
    (413, "GATEWAY_INBOX_PAYLOAD_TOO_LARGE", "上限", "精简"),
    (400, "GATEWAY_WORKSPACE_INVALID", "工作目录", "核对"),
])
def test_refused_head_replies_and_releases_queued_new(tmp_path, chat_type, status, code, reason, action):
    with _ask_gateway(status, code) as (port, posts):
        manager, adapter = _enqueue_pair(tmp_path, port, chat_type)
        store = manager._delivery_worker.store
        for state in _steps(chat_type)[:-1]:
            _advance(manager, "om_head", state)
        head, tail = store.records()
        assert (head.state, tail.state) == ("submitted", "prepared")
        receipt = head.submission
        message = receipt["message"]
        assert receipt == {"ok": False, "kind": "input_error", "error_code": code, "message": message}
        assert all(word in message for word in (code, reason, "未受理", action))
        assert "internal-detail-canary" not in message
        assert "/status" not in message and "/new" not in message
        _advance(manager, "om_head", "submitted")
        assert [reply.content for _, reply in adapter._send_calls] == [message]
        for state in _steps(chat_type):
            _advance(manager, "om_tail", state)
        assert [row.state for row in store.records()] == ["completed", "completed"]
        assert [(path, payload["prompt"]) for path, payload in posts] == [
            ("/ask", "处理这条消息"), ("/ask", "/new"),
        ]
        assert [reply.content for _, reply in adapter._send_calls] == [message, "新会话已建立。"]
        assert manager._reply_delivery.store.pending() == []


@pytest.mark.parametrize(("status", "code"), [
    (429, "RATE_LIMITED"), (503, "GATEWAY_INBOX_SATURATED"), (503, "LOCAL_CREDENTIAL_REQUIRED"),
    (404, None), (408, None), (425, None),
])
def test_wait_keeps_head_and_logs_http_diagnostics(tmp_path, caplog, status, code):
    with _ask_gateway(status, code) as (port, posts):
        manager, adapter = _enqueue_pair(tmp_path, port, "group")
        store = manager._delivery_worker.store
        _advance(manager, "om_head", "prepared")
        _advance(manager, "om_head", "payload_ready")
        head, tail = store.records()
        assert (head.state, head.processing_attempts, tail.state) == ("payload_ready", 1, "prepared")
        assert head.next_attempt_at > head.updated_at
        assert store.due_lane_heads(head.updated_at, urgent=False, limit=2) == []
        assert f"error_type=HTTPError http_status={status} error_code={code or '-'}" in caplog.text
        assert "internal-detail-canary" not in caplog.text
        assert store.compare_and_swap(head, replace(head, next_attempt_at=0.0))
        _advance(manager, "om_head", "payload_ready")
        assert posts == [("/ask", head.gateway_payload)] * 2
        assert not adapter._send_calls


@pytest.mark.parametrize(("status", "code", "kind", "expected"), [
    (404, "LOCAL_CREDENTIAL_REQUIRED", "credential_error", "LOCAL_CREDENTIAL_REQUIRED"),
    (400, None, "input_error", "HTTP_400"),
    (413, "internal-detail-canary\nextra line", "input_error", "HTTP_413"),
    (422, "NEW_VALIDATION_CODE", "input_error", "NEW_VALIDATION_CODE"),
    (302, None, "input_error", "HTTP_302"),
])
def test_auth_and_unstructured_refusals_use_safe_receipts(tmp_path, status, code, kind, expected):
    with _ask_gateway(status, code) as (port, _):
        manager, adapter = _enqueue_pair(tmp_path, port, "p2p")
        for state in _steps("p2p"):
            _advance(manager, "om_head", state)
        head, _ = manager._delivery_worker.store.records()
        assert head.state == "completed"
        assert (head.submission["kind"], head.submission["error_code"]) == (kind, expected)
        assert adapter._send_calls[0][1].content == head.submission["message"]
        assert "internal-detail-canary" not in str(head.submission)


def test_restart_after_failed_channel_reply_retries_delivery_without_reposting(tmp_path):
    with _ask_gateway(409, "IDEMPOTENCY_CONFLICT") as (port, posts):
        first, adapter = _enqueue_pair(tmp_path, port, "group")
        _advance(first, "om_head", "prepared")
        _advance(first, "om_head", "payload_ready")
        with patch.object(adapter, "send_message", return_value=False):
            _advance(first, "om_head", "submitted")
        first._delivery_worker.stop()

        resumed = ChannelManager(gateway_port=port, delivery_state_dir=tmp_path / "delivery")
        resumed.register_adapter(adapter)
        store = resumed._delivery_worker.store
        head, tail = store.records()
        # 没送出去的拒绝原因换到自己的车道，重启后照样补发；后面的消息不用等它。
        assert (head.state, tail.state) == ("stop_reply_pending", "prepared")
        now = time.time()
        lanes = {row.provider_message_id: row for row in store.due_lane_heads(now, urgent=False, limit=4)}
        assert set(lanes) == {"om_head", "om_tail"}
        resumed._delivery_worker._process_record(lanes["om_head"], now, steps=1)
        for state in ("prepared", "payload_ready", "submitted"):
            _advance(resumed, "om_tail", state)
        assert [payload["prompt"] for _, payload in posts] == ["处理这条消息", "/new"]
        assert [reply.content for _, reply in adapter._send_calls] == [head.submission["message"], "新会话已建立。"]
        assert store.pending() == []
