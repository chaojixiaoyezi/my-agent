"""Text-only synthetic Gateway requests; recorded tool history does not execute external actions."""
import errno
import json
import select
import socket
import struct
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO
from threading import Thread
from time import monotonic
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.agent_core.compact_request_recovery import PreparedCompactRecovery
from agent_py_agent.agent.backends import get_backend, http
from agent_py_agent.agent.backends.errors import ProviderQuotaExhaustedError
from agent_py_agent.agent.backends.gateway_helpers import (
    _runtime_http_error,
    _runtime_network_error,
)
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.model_request_selection import _HOST
from agent_py_agent.agent.settings import AgentConfig, model_profiles
from agent_py_agent.agent.settings.reasoning_effort import set_next_call_reasoning_level
from agent_py_agent.tests.test_compact_reasoning_options import (
    _capture_live_summary,
    _live_compact_provider_context,
)
from agent_py_agent.tests.test_gateway_compact_recovery import _history_request
from agent_py_agent.tests.test_gateway_model_adoption import fake_http
from agent_py_agent.tests.test_gateway_model_observation import install_backend


def _gateway(tmp_path, monkeypatch, *, endpoint=None):
    fixture = _history_request(tmp_path, mode="disabled", original_window=100_000, history_repeat=2500)
    fixture.agent.config.memory_compact_trigger_percent = 50
    path = model_profiles.model_profiles_path(fixture.agent.home_paths)
    profile = model_profiles.read_model_profiles(path)["profiles"][fixture.original]
    if endpoint is not None:
        model_profiles.execute_model_profile_operation(fixture.agent, "save_provider", {
            "provider_id": profile["provider_id"], "editing": True,
            "provider": {"api_base": endpoint, "api_key": "synthetic-loopback"},
        })
    model_profiles.execute_model_profile_operation(fixture.agent, "save_model", {
        "profile_id": fixture.original, "editing": True, "profile": {**profile, "reasoning_control": "budget"},
    })
    if endpoint is not None:
        saved = model_profiles.read_model_profiles(path)
        assert saved["providers"][saved["profiles"][fixture.original]["provider_id"]]["api_base"] == endpoint
    install_backend(monkeypatch, fixture)
    return fixture


def _limit():
    return _runtime_http_error(HTTPError("https://synthetic.invalid/v1/messages", 429, "Too Many Requests",
                                         {}, BytesIO(b'{"error":{"type":"rate_limit_error"}}')))


def _arm_one_call(monkeypatch):
    remember = PreparedCompactRecovery.remember_request

    def remember_one_shot(recovery, params, prompt):
        first = recovery.committed_request is None
        remember(recovery, params, prompt)
        if first:
            assert set_next_call_reasoning_level(params, "off")

    monkeypatch.setattr(PreparedCompactRecovery, "remember_request", remember_one_shot)


@pytest.mark.parametrize("outcome", ["429", "429_one_shot", "429_twice", "quota", "advance", "advance_one_shot", "reset", "timeout", "deadline", "truncated", "sse_truncated"])
def test_received_compact_post_obeys_real_http_outcome(tmp_path, monkeypatch, outcome):
    # The receiver records complete request bytes, not an observer's pre-send notification.
    posted, waits, timed_out_peers = [], [], []

    class Receiver(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            posted.append(self.rfile.read(int(self.headers["Content-Length"])))
            if outcome == "sse_truncated":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if len(posted) == 2:
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"40\r\ndata: ")
                else:
                    frames = [
                        {"type": "message_start", "message": {"content": [], "usage": {"input_tokens": 101}}},
                        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "资料整理完成。"}},
                        {"type": "content_block_stop", "index": 0},
                        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}},
                        {"type": "message_stop"},
                    ]
                    body = "".join("data: " + json.dumps(row) + "\n\n" for row in frames).encode()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                return
            status = 200
            reply = {"content": [{"type": "text", "text": "资料整理完成。"}], "stop_reason": "end_turn",
                     "usage": {"input_tokens": 101, "output_tokens": 5}}
            if len(posted) == 2 or (outcome == "429_twice" and len(posted) == 3):
                if outcome in ("timeout", "deadline"):
                    readable, _, _ = select.select([self.connection], [], [], 5)
                    timed_out_peers.append(bool(readable) and self.connection.recv(1) == b"")
                    self.close_connection = True
                    return
                if outcome == "reset":
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.close_connection = True
                    return
                if outcome in ("429", "429_one_shot", "429_twice", "advance", "advance_one_shot", "quota"):
                    status = 429
                    code = "insufficient_quota" if outcome == "quota" else "rate_limit_error"
                    reply = {"type": "error", "error": {"type": code, "code": code, "message": code}}
            body = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:5] if outcome == "truncated" and len(posted) == 2 else body)

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            fixture = _gateway(tmp_path, monkeypatch, endpoint=endpoint)
            fixture.agent.config.stream_enabled = outcome == "sse_truncated"
            if outcome in ("timeout", "deadline"):
                original = http.HttpBackend._gateway_request

                def local_timeout(backend, *args, **kwargs):
                    request = original(backend, *args, **kwargs)
                    assert request.api_base == endpoint
                    if not posted:
                        return request
                    return replace(request, timeout=1, deadline=monotonic() + 1 if outcome == "deadline" else None)

                monkeypatch.setattr(http.HttpBackend, "_gateway_request", local_timeout)

            def wait(_channel, notice):
                waits.append(notice)
                if outcome in ("advance", "advance_one_shot"):
                    _advance_checkpoint(fixture)

            monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", wait)
            if outcome in ("429", "429_one_shot", "429_twice", "advance", "advance_one_shot"):
                if outcome in ("429_one_shot", "429_twice", "advance_one_shot"):
                    _arm_one_call(monkeypatch)
                result = request_execution._run_gateway_ask(fixture.context)
                assert result.response == "资料整理完成。"
                assert len(posted) == (4 if outcome == "429_twice" else 3)
                assert len(waits) == len(posted) - 2
                if outcome in ("429", "429_one_shot", "429_twice"):
                    assert len(set(posted[1:])) == 1
                    if outcome in ("429_one_shot", "429_twice"):
                        assert json.loads(posted[1])["thinking"] == {"type": "disabled"}
                else:
                    old, new = map(json.loads, posted[1:])
                    if outcome == "advance_one_shot":
                        assert old["thinking"] == new["thinking"] == {"type": "disabled"}
                    assert {key for key in old.keys() | new if old.get(key) != new.get(key)} == {"messages"}
                    assert "第二批合成材料的最新检查点" in str(new["messages"])
                    assert fixture.agent.conversation_store.threads.require(fixture.thread_id).compact_generation == 2
            elif outcome == "quota":
                with pytest.raises(ProviderQuotaExhaustedError):
                    request_execution._run_gateway_ask(fixture.context)
                assert len(posted) == 2 and not waits
            else:
                # 回执丢失（复位、超时、截断）沿原退避重发同一份正文，自愈完成，不让用户核对回执。
                result = request_execution._run_gateway_ask(fixture.context)
                assert result.response == "资料整理完成。"
                assert len(posted) == 3 and posted[1] == posted[2]
                # 超时/截止走供应商超时续发：本身已经等满了超时，不再经过瞬时退避钩子。
                assert len(waits) == (0 if outcome in ("timeout", "deadline") else 1)
        finally:
            server.shutdown()
            thread.join()
    if outcome in ("timeout", "deadline"):
        assert timed_out_peers == [True]


def _advance_checkpoint(fixture):
    from agent_py_agent.agent.conversation.compact import (
        ConversationCompactOptions,
        prepare_conversation_context,
    )
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayConversationLoadRequest,
        gateway_conversation_context,
    )
    from agent_py_agent.agent.gateway_parts.request_history import (
        append_gateway_conversation_message,
    )

    agent, context = fixture.agent, fixture.context
    source = gateway_conversation_context(GatewayConversationLoadRequest(
        agent, context.request, context.request_id, context.request["prompt"],
    ))
    for role in ("user", "assistant"):
        assert append_gateway_conversation_message(agent, {}, source, request_id="new-" + role, role=role,
                                                   content="第二批合成材料已归档" * 800)
    old = agent.conversation_store.threads.require(fixture.thread_id)
    fresh = prepare_conversation_context(
        agent, agent.conversation_store, old,
        options=ConversationCompactOptions(force=True, current_prompt="合成并发摘要", exclude_request_id=context.request_id),
        summarizer=lambda *_args, **_kwargs: "第二批合成材料的最新检查点",
    )
    assert old.compact_generation == 1 and fresh.thread.compact_generation == 2
    assert fresh.thread.compact_checkpoint_id != old.compact_checkpoint_id


def test_unclassified_reset_preserves_existing_payload_digest_guard(tmp_path, monkeypatch):
    fixture = _gateway(tmp_path, monkeypatch)
    _arm_one_call(monkeypatch)
    sent, waits = [], []
    fake_http(monkeypatch, fixture)
    send = http.post_json

    def receiver(request):
        if _HOST.get().compact_recovery.committed:
            sent.append(request.payload)
            raise _runtime_network_error(ConnectionResetError(errno.ECONNRESET, "synthetic receiver reset"), request)
        return send(request)

    monkeypatch.setattr(http, "post_json", receiver)
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", lambda _, notice: waits.append(notice))
    with pytest.raises(ConversationCompactError) as failure:
        request_execution._run_gateway_ask(fixture.context)
    assert len(waits) == len(sent) == 1
    assert sent[0]["thinking"] == {"type": "disabled"}
    assert failure.value.code == "COMPACT_RETRY_PAYLOAD_CHANGED"
    assert failure.value.details["side_effect_state"] == "unknown"
    assert failure.value.details["next_request_sent"] is False


def test_live_tool_summary_keeps_same_handoff_and_wire_after_429(monkeypatch):
    from agent_py_agent.agent.backends.tool_ir import AssistantTurn
    from agent_py_agent.agent.memory_archive.compact_semantic_summary import (
        is_live_semantic_handoff,
    )
    from agent_py_agent.tests._tool_runtime_harness import (
        canonical_history_call,
        canonical_history_result,
    )
    from agent_py_agent.tests.test_native_tool_ir_compact_and_orphan_sweep import (
        _valid_live_handoff,
    )

    config = AgentConfig(model_backend="anthropic_compatible", api_base="https://synthetic.invalid",
                         model_name="synthetic-summary", api_key="synthetic-local", stream_enabled=False,
                         model_context_window_tokens=100_000, max_tokens=4096)
    backend = get_backend("anthropic_compatible", config)
    agent = SimpleNamespace(config=config, backend=backend)
    sends, waits = [], []
    handoff = _valid_live_handoff("合成限流")

    def respond(_path, wire, _headers, **_options):
        sends.append(wire)
        if len(sends) == 1:
            raise _limit()
        return {"content": [{"type": "text", "text": handoff}], "stop_reason": "end_turn"}

    monkeypatch.setattr(backend, "request_json", respond)
    monkeypatch.setattr(provider_transient_auto_resume, "_wait_before_retry", lambda _, notice: waits.append(notice))
    live = _live_compact_provider_context()
    for index in range(4):
        call = canonical_history_call("read_file", {"path": f"synthetic-child-report-{index}.txt"}, call_id=f"report-{index}")
        live.history.extend((AssistantTurn(text="整理已完成的合成子代理报告", tool_calls=[call]),
                             canonical_history_result(call, f"合成资料 {index} 已核对。" * 600)))
    summary = _capture_live_summary(SimpleNamespace(backend=backend, agent=agent, thread_id=""), live)
    assert is_live_semantic_handoff(summary)
    assert handoff in summary
    assert len(sends) == 2 and len(waits) == 1 and sends[0] == sends[1]
    blocks = [block for message in sends[0]["messages"] if isinstance(message["content"], list)
              for block in message["content"]]
    assert sum(block.get("type") == "tool_result" for block in blocks) == 4
