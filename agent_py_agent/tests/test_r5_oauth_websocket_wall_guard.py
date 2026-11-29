"""ChatGPT OAuth Responses WebSocket 首包后墙钟守卫（model_call_max_seconds）回归测试。"""
from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest
from websockets.exceptions import ConnectionClosed, ConnectionClosedError
from websockets.sync.server import serve

from agent_py_agent.agent.backends import get_backend, http
from agent_py_agent.agent.backends import responses_websocket as ws
from agent_py_agent.agent.backends.errors import ProviderTimeoutError
from agent_py_agent.agent.backends.gateway_helpers import (
    GatewayRequest,
    PostTtftStreamBudgetExpired,
)
from agent_py_agent.agent.backends.provider_backoff import (
    SHARED_PROVIDER_BACKOFF,
    provider_retry_scope,
)
from agent_py_agent.agent.backends.provider_headers import provider_session_scope
from agent_py_agent.agent.backends.request_scope import provider_endpoint_counts
from agent_py_agent.agent.concurrency.interrupt import interrupt_by_name, register_interruptible
from agent_py_agent.agent.settings.model_profiles import (
    execute_model_profile_operation,
    selected_model_config,
)
from agent_py_agent.tests.test_model_oauth import host, login, setup


@pytest.fixture
def isolated_ws_pool(monkeypatch: pytest.MonkeyPatch):
    pool = type(ws._POOL)()
    monkeypatch.setattr(ws, "_POOL", pool)
    yield pool
    pool.close()


class _ClockSocket:
    """可控单调时钟的假 WebSocket 连接，按每次 send 分段喂入帧并可模拟迟到终态。"""

    def __init__(self, steps, *, state: str = "node-ws", per_send: bool = False):
        self._plans = [list(plan) for plan in steps] if per_send else [list(steps)]
        self._steps: list = []
        self.sent: list[dict] = []
        self.closed = False
        self.closed_socket = False
        self.recv_timeouts: list[float | None] = []
        self.response = SimpleNamespace(headers={"x-codex-turn-state": state})

    def send(self, text: str) -> None:
        if self.closed:
            raise ConnectionClosedError(None, None)
        self.sent.append(json.loads(text))
        if self._plans:
            self._steps.extend(self._plans.pop(0))

    def recv(self, timeout=None):
        self.recv_timeouts.append(timeout)
        if self.closed:
            raise ConnectionClosedError(None, None)
        if not self._steps:
            raise TimeoutError()
        step = self._steps.pop(0)
        if callable(step):
            step = step()
        if isinstance(step, BaseException):
            raise step
        return step if isinstance(step, str) else json.dumps(step)

    def close(self) -> None:
        self.closed = True

    def close_socket(self) -> None:
        self.closed = True
        self.closed_socket = True


def _oauth_chatgpt_backend(tmp_path, monkeypatch: pytest.MonkeyPatch, *, max_seconds: int = 10,
                           request_timeout: int = 30, provider_limit: int = 1):
    alice = host(tmp_path)
    key = setup(alice, "chatgpt")
    login(alice, monkeypatch)
    execute_model_profile_operation(alice, "set_default", {"profile_id": key})
    config = selected_model_config(alice)
    config.stream_enabled = True
    config.request_timeout = request_timeout
    config.model_call_max_seconds = max_seconds
    config.provider_max_concurrent_requests = provider_limit
    return get_backend(config.model_backend, config)


def _set_subsecond_wall_limit(backend, seconds: float) -> None:
    backend.config = SimpleNamespace(
        model_call_max_seconds=seconds,
        model_retry_backoff_seconds=(),
    )


def _ws_request(**changes) -> GatewayRequest:
    payload = changes.pop(
        "payload",
        {"model": "gpt-test", "stream": True, "input": [{"role": "user", "content": "hi"}]},
    )
    return GatewayRequest(
        api_base="https://chatgpt.example.test/backend-api/codex",
        api_key="fixture-key",
        path="/responses",
        payload=payload,
        headers=changes.pop("headers", {"Authorization": "Bearer fixture-key"}),
        timeout=changes.pop("timeout", 30.0),
        provider_max_concurrent_requests=changes.pop("provider_max_concurrent_requests", 1),
        **changes,
    )


class _LoopbackWsServer:
    """本地真实 loopback WebSocket 服务，按请求内容路由到不同流式时序场景。"""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.first_frame_sent = threading.Event()
        self.peer_disconnected = threading.Event()
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        owner = self

        def handler(connection) -> None:
            try:
                for raw in connection:
                    req = json.loads(raw)
                    with owner._lock:
                        owner.requests.append(req)
                    scenario = owner._scenario(req)
                    if scenario == "healthy":
                        connection.send(json.dumps({"type": "response.output_text.delta", "delta": "ok"}))
                        connection.send(json.dumps({
                            "type": "response.output_item.done",
                            "item": {"type": "message", "role": "assistant", "status": "completed",
                                     "content": [{"type": "output_text", "text": "ok"}]},
                        }))
                        connection.send(json.dumps({
                            "type": "response.completed",
                            "response": {"id": "resp-ok", "status": "completed", "output": []},
                        }))
                        continue
                    if scenario == "silence":
                        connection.send(json.dumps({"type": "response.created", "response": {"status": "in_progress"}}))
                        connection.send(json.dumps({"type": "response.output_text.delta", "delta": "first-ws"}))
                        owner.first_frame_sent.set()
                        owner._wait_for_disconnect(connection, max_seconds=2.5)
                        return
                    if scenario == "late_complete":
                        connection.send(json.dumps({"type": "response.output_text.delta", "delta": "partial-ws"}))
                        owner.first_frame_sent.set()
                        if not owner.stop_event.wait(0.20):
                            try:
                                connection.send(json.dumps({
                                    "type": "response.completed",
                                    "response": {"id": "resp-late", "status": "completed", "output": []},
                                }))
                            except (ConnectionClosed, OSError):
                                owner.peer_disconnected.set()
                        return
                    if scenario == "slow_prefill":
                        if owner.stop_event.wait(0.18):
                            return
                        connection.send(json.dumps({"type": "response.output_text.delta", "delta": "after-prefill"}))
                        connection.send(json.dumps({
                            "type": "response.output_item.done",
                            "item": {"type": "message", "role": "assistant", "status": "completed",
                                     "content": [{"type": "output_text", "text": "after-prefill"}]},
                        }))
                        connection.send(json.dumps({
                            "type": "response.completed",
                            "response": {"id": "resp-prefill", "status": "completed", "output": []},
                        }))
                        continue
                    if scenario == "incomplete_tool":
                        connection.send(json.dumps({
                            "type": "response.output_item.added",
                            "output_index": 0,
                            "item": {"type": "function_call", "call_id": "call_ws_1", "name": "write_file", "arguments": ""},
                        }))
                        connection.send(json.dumps({
                            "type": "response.function_call_arguments.delta",
                            "output_index": 0,
                            "delta": '{"path":',
                        }))
                        owner.first_frame_sent.set()
                        owner._wait_for_disconnect(connection, max_seconds=2.0)
                        return
            except ConnectionClosed:
                owner.peer_disconnected.set()

        self._server = serve(handler, "127.0.0.1", 0)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @staticmethod
    def _scenario(req: dict) -> str:
        items = req.get("input") or []
        for item in reversed(items):
            if isinstance(item, dict) and isinstance(item.get("content"), str):
                return item["content"]
        return "healthy"

    def _wait_for_disconnect(self, connection, *, max_seconds: float) -> None:
        deadline = time.monotonic() + max_seconds
        while time.monotonic() < deadline and not self.stop_event.is_set():
            try:
                connection.recv(timeout=0.05)
            except TimeoutError:
                continue
            except ConnectionClosed:
                self.peer_disconnected.set()
                return

    @property
    def ws_url(self) -> str:
        port = self._server.socket.getsockname()[1]
        return f"ws://127.0.0.1:{port}/backend-api/codex/responses"

    def reset_events(self) -> None:
        self.first_frame_sent.clear()
        self.peer_disconnected.clear()

    def close(self) -> None:
        self.stop_event.set()
        ws._POOL.close()
        self._server.shutdown()
        self._thread.join(timeout=3.0)


@pytest.fixture
def loopback_ws_server(isolated_ws_pool, monkeypatch: pytest.MonkeyPatch):
    srv = _LoopbackWsServer()
    monkeypatch.setattr(ws, "websocket_url", lambda _url: srv.ws_url)
    try:
        yield srv
    finally:
        srv.close()


@pytest.mark.parametrize("use_on_chunk", [True, False])
def test_oauth_ws_continuous_frames_exceeding_limit_returns_length_and_closes_socket(
    tmp_path, monkeypatch: pytest.MonkeyPatch, isolated_ws_pool, use_on_chunk: bool,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=10)

    def step(at: float, payload: dict):
        def _advance():
            clock[0] = at
            return payload
        return _advance

    conn = _ClockSocket([
        step(25.0, {"type": "response.created", "response": {"status": "in_progress"}}),
        step(28.0, {"type": "response.output_text.delta", "delta": "alpha "}),
        step(32.0, {"type": "response.output_text.delta", "delta": "beta"}),
        step(36.0, {"type": "response.output_text.delta", "delta": " runaway"}),
        step(37.0, {"type": "response.completed", "response": {"id": "r-runaway", "status": "completed", "output": []}}),
    ])
    seen_req: list[GatewayRequest] = []
    monkeypatch.setattr(ws, "_connect", lambda req: seen_req.append(req) or conn)
    chunks: list[str] = []

    with provider_retry_scope(slot_release=True):
        res = backend.generate("hi", on_chunk=chunks.append if use_on_chunk else None)

    assert seen_req and seen_req[0].post_ttft_max_seconds == 10.0
    assert conn.closed_socket is True
    assert res.truncated is True
    assert res.stop_reason == "max_output_tokens"
    assert res.runtime_status == "unfinished"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.turn_end_reason == "max-tokens"
    assert res.text == "alpha beta"
    assert res.tool_use_blocks == []
    if use_on_chunk:
        assert "".join(chunks) == "alpha beta"
    assert provider_endpoint_counts(seen_req[0]) == (0, 0)
    assert SHARED_PROVIDER_BACKOFF.open_seconds() == 0.0
    assert not isolated_ws_pool._idle


def test_oauth_ws_real_loopback_post_ttft_silence_cuts_promptly_and_releases_slot(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=1, request_timeout=10, provider_limit=1)
    _set_subsecond_wall_limit(backend, 0.08)

    warm = backend.generate("healthy", on_chunk=lambda _c: None)
    assert warm.truncated is False and warm.text == "ok"

    loopback_ws_server.reset_events()
    chunks: list[str] = []
    started = time.monotonic()
    with provider_retry_scope(slot_release=True):
        res = backend.generate("silence", on_chunk=chunks.append)
    elapsed = time.monotonic() - started

    assert loopback_ws_server.first_frame_sent.is_set()
    assert elapsed < 0.75, f"blocking WS recv outlived post_ttft limit: elapsed={elapsed:.3f}s"
    assert res.truncated is True
    assert res.stop_reason == "max_output_tokens"
    assert res.runtime_status == "unfinished"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.text == "first-ws"
    assert "".join(chunks) == "first-ws"
    assert loopback_ws_server.peer_disconnected.wait(0.8), "server did not observe WS disconnect"

    follow_up = backend.generate("healthy", on_chunk=lambda _c: None)
    assert follow_up.truncated is False and follow_up.text == "ok"
    assert SHARED_PROVIDER_BACKOFF.open_seconds() == 0.0


def test_oauth_ws_late_terminal_frame_after_deadline_is_rejected_not_completed(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    # 1) 真实 loopback 服务器在超限后才发送 response.completed：必须被拦截，收口为 length
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=1, request_timeout=10)
    _set_subsecond_wall_limit(backend, 0.06)

    started = time.monotonic()
    res = backend.generate("late_complete", on_chunk=lambda _c: None)
    elapsed = time.monotonic() - started

    assert loopback_ws_server.first_frame_sent.is_set()
    assert elapsed < 0.25, f"should cut before 200ms late terminal frame, got {elapsed:.3f}s"
    assert res.truncated is True
    assert res.stop_reason == "max_output_tokens"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.text == "partial-ws"

    # 2) 直接验证 _events / iter_responses_websocket：越限后紧跟着的 response.completed 绝不能产出或建锚点
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def late_completed():
        clock[0] = 112.0
        return {"type": "response.completed", "response": {"id": "r-late", "status": "completed", "output": []}}

    conn = _ClockSocket([
        {"type": "response.output_text.delta", "delta": "ok"},
        late_completed,
    ])
    monkeypatch.setattr(ws, "_connect", lambda req: conn)
    req = _ws_request(post_ttft_max_seconds=10.0)
    yielded: list[str] = []
    with provider_session_scope(("local", "alice"), "late-terminal"):
        stream = ws.iter_responses_websocket(req)
        with pytest.raises(PostTtftStreamBudgetExpired) as caught:
            for item in stream:
                yielded.append(item)
    assert caught.value.max_seconds == 10.0
    assert len(yielded) == 1
    assert not any("response.completed" in item for item in yielded)
    assert conn.closed_socket is True
    assert provider_endpoint_counts(req) == (0, 0)
    assert not ws._POOL._idle


def test_oauth_ws_slow_prefill_before_ttft_succeeds_without_triggering_post_ttft_guard(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=1, request_timeout=5)
    _set_subsecond_wall_limit(backend, 0.08)

    res = backend.generate("slow_prefill", on_chunk=lambda _c: None)
    assert res.truncated is False
    assert res.stop_reason == "end_turn"
    assert res.text == "after-prefill"


def test_oauth_ws_disabled_at_zero_and_natural_finish_before_limit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, isolated_ws_pool,
) -> None:
    clock = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def at(ts: float, event: dict):
        def _advance():
            clock[0] = ts
            return event
        return _advance

    seen_reqs: list[GatewayRequest] = []
    # 每次间隔 20s（低于 request_timeout=30s 空闲阈值），总跨度 80s：limit=0 放行，limit=50 截断
    conn_disabled = _ClockSocket([
        at(10.0, {"type": "response.output_text.delta", "delta": "o"}),
        at(30.0, {"type": "response.in_progress"}),
        at(50.0, {"type": "response.in_progress"}),
        at(70.0, {"type": "response.output_text.delta", "delta": "k"}),
        at(80.0, {
            "type": "response.output_item.done",
            "item": {"type": "message", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": "ok"}]},
        }),
        at(90.0, {"type": "response.completed", "response": {"id": "r-zero", "status": "completed", "output": []}}),
    ])
    monkeypatch.setattr(ws, "_connect", lambda req: seen_reqs.append(req) or conn_disabled)
    disabled = _oauth_chatgpt_backend(tmp_path / "zero", monkeypatch, max_seconds=0, request_timeout=30)
    res_zero = disabled.generate("hi", on_chunk=lambda _c: None)
    assert seen_reqs[-1].post_ttft_max_seconds is None
    assert res_zero.truncated is False and res_zero.stop_reason == "end_turn" and res_zero.text == "ok"

    clock[0] = 0.0
    conn_within = _ClockSocket([
        at(10.0, {"type": "response.output_text.delta", "delta": "done"}),
        at(15.0, {
            "type": "response.output_item.done",
            "item": {"type": "message", "role": "assistant", "status": "completed",
                     "content": [{"type": "output_text", "text": "done"}]},
        }),
        at(19.0, {"type": "response.completed", "response": {"id": "r-within", "status": "completed", "output": []}}),
    ])
    monkeypatch.setattr(ws, "_connect", lambda req: seen_reqs.append(req) or conn_within)
    guarded = _oauth_chatgpt_backend(tmp_path / "guarded", monkeypatch, max_seconds=10, request_timeout=30)
    with provider_session_scope(("local", "alice"), "natural-within"):
        res_within = guarded.generate("hi", on_chunk=lambda _c: None)
    assert seen_reqs[-1].post_ttft_max_seconds == 10.0
    assert res_within.truncated is False and res_within.stop_reason == "end_turn" and res_within.text == "done"
    assert len(isolated_ws_pool._idle) == 1


def test_oauth_ws_user_stop_wins_over_post_ttft_limit(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=1, request_timeout=10)
    _set_subsecond_wall_limit(backend, 0.8)

    interrupt_name = "test-r5-oauth-ws-stop"
    with register_interruptible(interrupt_name):
        def trigger_stop() -> None:
            if loopback_ws_server.first_frame_sent.wait(2.0):
                time.sleep(0.03)
                interrupt_by_name(interrupt_name)

        stopper = threading.Thread(target=trigger_stop, daemon=True)
        stopper.start()
        with pytest.raises(InterruptedError):
            backend.generate("silence", on_chunk=lambda _c: None)
        stopper.join(timeout=2.0)

    assert loopback_ws_server.peer_disconnected.wait(0.8)
    assert SHARED_PROVIDER_BACKOFF.open_seconds() == 0.0


def test_oauth_ws_earlier_explicit_deadline_and_idle_timeout_preserved(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=10, request_timeout=10)

    # 1) 调用方显式 total_deadline_seconds（wall_clock）早于 post_ttft_max_seconds
    loopback_ws_server.reset_events()
    with pytest.raises(ProviderTimeoutError) as wall_exc:
        list(
            backend.request_stream_iter(
                "/responses",
                {"model": "explicit-model", "stream": True, "input": [{"role": "user", "content": "silence"}]},
                {},
                options=http.StreamCallOptions(total_deadline_seconds=0.08),
            )
        )
    assert wall_exc.value.stage == "wall_clock"

    # 2) 空闲超时短于 post_ttft_max_seconds 时保留 stream_idle，不伪装成 length
    monkeypatch.setattr(ws, "_connect", lambda req: _ClockSocket([
        json.dumps({"type": "response.created", "response": {"status": "in_progress"}}),
    ]))
    idle_req = _ws_request(timeout=0.05, post_ttft_max_seconds=10.0)
    with pytest.raises(ProviderTimeoutError) as idle_exc:
        list(ws.iter_responses_websocket(idle_req))
    assert idle_exc.value.stage == "stream_idle"


def test_oauth_ws_incomplete_tool_args_discarded_on_post_ttft_cutoff(
    tmp_path, monkeypatch: pytest.MonkeyPatch, loopback_ws_server: _LoopbackWsServer,
) -> None:
    backend = _oauth_chatgpt_backend(tmp_path, monkeypatch, max_seconds=1, request_timeout=10)
    _set_subsecond_wall_limit(backend, 0.06)

    started = time.monotonic()
    res = backend.generate("incomplete_tool", on_chunk=lambda _c: None)
    elapsed = time.monotonic() - started

    assert elapsed < 0.75
    assert res.truncated is True
    assert res.stop_reason == "max_output_tokens"
    assert res.runtime_status == "unfinished"
    assert res.runtime_reason == "MODEL_RESPONSE_TRUNCATED"
    assert res.tool_use_blocks == []


def test_oauth_ws_reused_pooled_connection_expiry_discards_without_retry_backoff_or_anchor(
    monkeypatch: pytest.MonkeyPatch, isolated_ws_pool,
) -> None:
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    # Turn 1：完整结束并回池建立 r1 锚点；Turn 2：复用同一连接，在收到 response.created 后超时
    def late_step():
        clock[0] = 112.0
        return TimeoutError()

    call_item = {"type": "function_call", "call_id": "c1", "name": "read_file",
                 "arguments": json.dumps({"path": "a"}, sort_keys=True)}
    tool_res = {"type": "function_call_output", "call_id": "c1", "output": "ok"}
    user_item = {"role": "user", "content": "hi"}

    reused_conn = _ClockSocket(
        [
            [
                {"type": "response.output_item.done", "output_index": 0, "item": call_item},
                {"type": "response.completed", "response": {"id": "r1", "status": "completed", "output": []}},
            ],
            [
                # Turn 2（复用同一连接，只收到非可见帧 response.created 后静默越限）
                {"type": "response.created", "response": {"status": "in_progress"}},
                late_step,
            ],
        ],
        per_send=True,
    )
    fresh_conn = _ClockSocket([
        {"type": "response.output_text.delta", "delta": "fresh-ok"},
        {"type": "response.completed", "response": {"id": "r2", "status": "completed", "output": []}},
    ])
    opened: list[GatewayRequest] = []
    sockets = iter([reused_conn, fresh_conn])
    monkeypatch.setattr(ws, "_connect", lambda req: opened.append(req) or next(sockets))

    req1 = _ws_request(payload={"model": "gpt-test", "stream": True, "input": [user_item]}, post_ttft_max_seconds=5.0)
    req2 = _ws_request(payload={"model": "gpt-test", "stream": True, "input": [user_item, call_item, tool_res]},
                       post_ttft_max_seconds=5.0)

    with provider_session_scope(("local", "alice"), "reuse-expiry"), provider_retry_scope(slot_release=True):
        # Turn 1 完成并回池
        turn1 = list(ws.iter_responses_websocket(req1))
        assert any("response.completed" in line for line in turn1)
        assert len(isolated_ws_pool._idle) == 1
        assert provider_endpoint_counts(req1) == (0, 0)

        # Turn 2 借出旧连接发增量包，首包后墙钟到期：绝不重试、不记退避、丢弃池连接、清锚点、释放槽位
        with pytest.raises(PostTtftStreamBudgetExpired):
            list(ws.iter_responses_websocket(req2))

        assert len(opened) == 1, "post-TTFT budget expiry on reused socket must NOT retry"
        assert reused_conn.sent[1]["previous_response_id"] == "r1"
        assert reused_conn.closed_socket is True
        assert not isolated_ws_pool._idle
        assert provider_endpoint_counts(req2) == (0, 0)
        assert SHARED_PROVIDER_BACKOFF.open_seconds() == 0.0
        assert not SHARED_PROVIDER_BACKOFF.active_route_states()

        # 校验 recv 超时被收紧到不超过 post_ttft 剩余秒数
        assert any(t is not None and t <= 5.0 for t in reused_conn.recv_timeouts)

        # Turn 3 必须建新连接且发全量 input（未残留 r1 锚点）
        turn3 = list(ws.iter_responses_websocket(req2))
        assert any("fresh-ok" in line for line in turn3)
        assert len(opened) == 2
        assert "previous_response_id" not in fresh_conn.sent[0]
        assert fresh_conn.sent[0]["input"] == [user_item, call_item, tool_res]
