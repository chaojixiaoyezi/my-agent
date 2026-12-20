"""验证模型请求体直写 UTF-8 中文、全部摘要与指纹保持修前值一致、以及本地回环 HTTP 真实收包解析。"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

from agent_py_agent.agent.backends import responses_websocket as ws
from agent_py_agent.agent.backends.base import (
    BackendOptions,
    NativeWireView,
    ProviderRequestOptions,
    native_request_wire_view,
)
from agent_py_agent.agent.backends.cache_diagnostics import request_surface
from agent_py_agent.agent.backends.decision_protocol import DecisionBinding, DecisionRequest
from agent_py_agent.agent.backends.gateway_helpers import (
    GatewayRequest,
    gateway_request_body,
    post_json,
)
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.backends.provider_headers import provider_session_scope
from agent_py_agent.agent.backends.responses_ws_pool import (
    ConnectionEntry,
    SessionState,
    incremental_payload,
    remember_completed,
    session_pool_key,
)
from agent_py_agent.agent.backends.typesafe_decision import TypesafeDecisionBackend
from agent_py_agent.agent.capability.decision_candidates import candidate_digest
from agent_py_agent.agent.conversation.tool_discovery import _payload_digest
from agent_py_agent.agent.gateway_parts.io import gateway_request_fingerprint
from agent_py_agent.agent.memory_archive.tokens import estimate_tokens
from agent_py_agent.agent.runtime_db.operations import tool_operation_request_fingerprint

CHINESE_2000 = "模型请求体直写中文编码与摘要指纹兼容核验" * 100
assert len(CHINESE_2000) == 2000

# e137abcac 修前（ensure_ascii=True，\uXXXX 转义）算出的精确字节数与摘要/指纹常量。
LEGACY_ESCAPED_BODY_BYTES = 12680
LEGACY_ESCAPED_WS_CREATE_BYTES = 12240

PINNED_REQUEST_SURFACE = {
    "schema": "request_surface.v2",
    "endpoint": "ce6886096ee0b7fe75c71b4a34de82bf7ec7fc340e2fb70ef5a4774750b248dd",
    "model": "e98d638851947d32cad623d495009bf6f7e6689668e4d8a0f33e4669c25a4cdc",
    "system": "c8d1ccefd66a1c11839d239e067655a4f2ec900f7b478fc1fbca768d810ffd07",
    "tools": "a1e5178d695f96156fb2d55592f3518df6cb940d2a90dc514739f7fff50ae52f",
    "options": "fbf49c95f6c9d21c1845bdb1ebd3a3bb697e67b0c7908d0557392a44b776d3f7",
    "tool_count": 1,
    "tool_names_digest": "5603fa042543fc28118f3b5ff39ef4c3eb6c93b579f2131aeaa5d6cb6eb0537e",
    "tool_names_schema": "tool_names.v2",
    "partition_options": {},
    "chain_checkpoints": [
        {
            "index": 2,
            "chain": "e25d3deddb0988d70eef6636072f1c448127adde095888cff0a896937a342307",
        }
    ],
    "message_count": 2,
    "content_chain_schema": "message_cache_control_excluded.v1",
    "content_chain_checkpoints": [
        {
            "index": 2,
            "chain": "e25d3deddb0988d70eef6636072f1c448127adde095888cff0a896937a342307",
        }
    ],
    "partial": False,
    "components_unavailable_reason": "components_not_provided",
}
PINNED_GATEWAY_REQUEST_FINGERPRINT = "260d98b4123e8f507a8a89f7eb49810757da87d396b38542d187d69bef1595cc"
PINNED_TOOL_OPERATION_FINGERPRINT = "sha256:a189df823401b737d83accb33f578fb11255b8f3cf3d4aac7edbd2134cb81c14"
PINNED_DECISION_INPUT_DIGEST = "eef5ea867dae9fbe5d2200d3822b12634c3d2024af582a9a7f68f143cc9ce9a7"
PINNED_CANDIDATE_DIGEST = "ed83da15626ea68f9e06105b97ebb4e478c8b1caad26b7a6ab62db7dc511a32e"
PINNED_TOOLS_DIGEST = "sha256:243610285a03c528dccdf4f8a1a2928c5dec06b49eff20461a641f6b93dad441"
PINNED_COMPACT_PAYLOAD_DIGEST = "dfeec338e92221e9b12c23230f9e9de7b80dd20c552b644b01cb55c53cd9cddb"
PINNED_ESTIMATED_TOKENS = 2187
PINNED_WS_SESSION_POOL_KEY = (
    "openai",
    "https://api.example.invalid/v1/responses",
    "96af49b16c64f58b58d3eb119e4f9b994b7b58da6d99f27c6ada4f96dddda0b3",
    "gpt-responses-synthetic",
    "00b292f76050f67cc4ee7a7e51067cc857ba82a57e1701bbc511a765eef5f5ab",
)


def _build_wire_view() -> NativeWireView:
    tools_spec = [
        {
            "name": "read_file",
            "description": "读取工作区指定文件内容",
            "input_schema": {
                "type": "object",
                "properties": {
                    "zeta_path": {"type": "string", "description": "文件路径"},
                    "alpha_encoding": {"type": "string", "description": "文件编码"},
                },
                "required": ["zeta_path"],
            },
        }
    ]
    backend = OpenAICompatibleBackend(
        BackendOptions(
            api_base="https://api.example.invalid/v1",
            api_key="synthetic-test-key",
            model_name="deepseek-v4-flash",
            max_tokens=1024,
            stream_enabled=False,
        )
    )
    view = native_request_wire_view(
        backend,
        CHINESE_2000,
        tools=tools_spec,
        tool_choice=None,
        messages=None,
        request_options=ProviderRequestOptions(
            system_instruction="你是一个严谨的工程助手，请保持键序与摘要稳定。"
        ),
    )
    assert view is not None
    return view


def _ws_body() -> dict:
    return {
        "model": "gpt-responses-synthetic",
        "instructions": "保持连接增量前缀一致",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": CHINESE_2000}],
            }
        ],
    }


def test_request_body_2000_chinese_utf8_bytes_at_most_60_percent():
    wire_view = _build_wire_view()
    body = gateway_request_body(wire_view.payload)
    assert len(body) <= int(LEGACY_ESCAPED_BODY_BYTES * 0.60)
    assert CHINESE_2000.encode("utf-8") in body

    class RawConnection:
        def __init__(self) -> None:
            self.frames: list[str] = []

        def send(self, text: str) -> None:
            self.frames.append(text)

    ws_request = GatewayRequest(
        api_base="http://127.0.0.1:1",
        api_key="synthetic-test-key",
        path="/v1/responses",
        payload=_ws_body(),
        headers={},
        timeout=10.0,
    )
    conn = RawConnection()
    ws._send_create_message(conn, ws_request)
    ws_bytes = conn.frames[0].encode("utf-8")
    assert len(ws_bytes) <= int(LEGACY_ESCAPED_WS_CREATE_BYTES * 0.60)
    assert CHINESE_2000.encode("utf-8") in ws_bytes

    decision_backend = TypesafeDecisionBackend(
        BackendOptions("https://example.invalid/v1", "synthetic-test-key", "jev-synthetic")
    )
    decision_request = DecisionRequest(
        DecisionBinding("skill_tool", "local:user:synthetic", "op-ag22", "policy-v1", "cand-v1"),
        {"query": CHINESE_2000},
        {"q1": {"type": "noul", "instructions": "是否展示中文能力候选"}},
    )
    prepared = decision_backend.prepare(decision_request, deadline=time.monotonic() + 10.0)
    assert CHINESE_2000.encode("utf-8") in prepared.body


def test_request_body_json_loads_and_key_order_match_legacy():
    wire_view = _build_wire_view()
    body = gateway_request_body(wire_view.payload)
    legacy_decoded = json.loads(json.dumps(wire_view.payload, ensure_ascii=True))
    decoded = json.loads(body.decode("utf-8"))
    assert decoded == legacy_decoded == wire_view.payload
    properties = decoded["tools"][0]["function"]["parameters"]["properties"]
    assert list(properties.keys()) == ["zeta_path", "alpha_encoding"]


def test_digests_fingerprints_and_ws_prefix_match_pinned_legacy_values():
    wire_view = _build_wire_view()
    assert (
        request_surface(wire_view.payload, "https://api.example.invalid/v1/chat/completions")
        == PINNED_REQUEST_SURFACE
    )
    assert wire_view.tools_digest == PINNED_TOOLS_DIGEST
    assert _payload_digest(wire_view.payload) == PINNED_COMPACT_PAYLOAD_DIGEST
    assert estimate_tokens(wire_view.payload) == PINNED_ESTIMATED_TOKENS

    ask_record = {
        "kind": "ask",
        "goal": CHINESE_2000,
        "prompt": CHINESE_2000,
        "source": "tui",
        "user_id": "synthetic-user",
        "channel": "local",
    }
    assert gateway_request_fingerprint(ask_record, "req-ag22-utf8") == PINNED_GATEWAY_REQUEST_FINGERPRINT
    assert (
        tool_operation_request_fingerprint(
            "read_file", "sha256:args", "turn", "读取中文文件", "key-中文-1"
        )
        == PINNED_TOOL_OPERATION_FINGERPRINT
    )

    decision_request = DecisionRequest(
        DecisionBinding("skill_tool", "local:user:synthetic", "op-ag22", "policy-v1", "cand-v1"),
        {"query": CHINESE_2000},
        {"q1": {"type": "noul", "instructions": "是否展示中文能力候选"}},
    )
    assert decision_request.input_digest == PINNED_DECISION_INPUT_DIGEST
    assert (
        candidate_digest({"name": "read_file", "description": "读取工作区指定文件内容"})
        == PINNED_CANDIDATE_DIGEST
    )

    first_ws = _ws_body()
    ws_request = GatewayRequest(
        api_base="https://api.example.invalid",
        api_key="synthetic-test-key",
        path="/v1/responses",
        payload=first_ws,
        headers={"Authorization": "Bearer synthetic-test-key"},
        timeout=10.0,
    )
    with provider_session_scope(("local", "synthetic"), "thread-ag22"):
        assert session_pool_key(ws_request, "openai") == PINNED_WS_SESSION_POOL_KEY

    class DummySocket:
        def close_socket(self) -> None:
            pass

    entry = ConnectionEntry(DummySocket(), SessionState(expires=time.monotonic() + 60.0))
    completed_response = {
        "id": "resp_ag22_1",
        "status": "completed",
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "已收到中文请求"}],
            }
        ],
    }
    remember_completed(entry, first_ws, completed_response, [])
    replay_assistant = json.loads(entry._ws_last_items)[-1]
    follow_up_item = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "继续第二轮中文增量追问"}],
    }
    second_ws = {
        **first_ws,
        "input": [*first_ws["input"], replay_assistant, follow_up_item],
    }
    incremental = incremental_payload(entry, second_ws)
    assert incremental == {
        "model": "gpt-responses-synthetic",
        "instructions": "保持连接增量前缀一致",
        "input": [follow_up_item],
        "previous_response_id": "resp_ag22_1",
    }


def test_loopback_http_receiver_parses_utf8_request_body():
    wire_view = _build_wire_view()
    captured: list[tuple[str, bytes, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            decoded_text = raw.decode("utf-8")
            parsed = json.loads(decoded_text)
            captured.append((self.path, raw, parsed))
            reply = json.dumps(
                {"ok": True, "user_chars": len(parsed["messages"][1]["content"])}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        request = GatewayRequest(
            api_base=f"http://127.0.0.1:{server.server_port}",
            api_key="synthetic-loopback-key",
            path="/v1/chat/completions",
            payload=wire_view.payload,
            headers={"Content-Type": "application/json"},
            timeout=5.0,
            connect_timeout=5.0,
        )
        result = post_json(request)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert result == {"ok": True, "user_chars": 2000}
    assert len(captured) == 1
    path, raw_bytes, parsed_body = captured[0]
    assert path == "/v1/chat/completions"
    assert raw_bytes == gateway_request_body(wire_view.payload)
    assert raw_bytes.decode("utf-8")
    assert parsed_body == wire_view.payload
