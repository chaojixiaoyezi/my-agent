"""W1 综合回归测试：单请求独立退避、HTTP 500/530 与 Retry-After、SSL/解码恢复、配置与三要素报错。"""
from __future__ import annotations

import errno
import http.client
import io
import json
import ssl
import time
import urllib.error
from email.message import Message
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as resume
from agent_py_agent.agent.backends import (
    gateway_helpers,
    responses_wire,
)
from agent_py_agent.agent.backends import (
    http as http_backend,
)
from agent_py_agent.agent.backends import (
    provider_backoff as pb,
)
from agent_py_agent.agent.backends import (
    responses_websocket as ws_backend,
)
from agent_py_agent.agent.backends.base import BackendOptions
from agent_py_agent.agent.backends.errors import (
    ProviderConnectionError,
    ProviderQueueTimeoutError,
    ProviderQuotaExhaustedError,
    ProviderRecoverableError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.backends.openai_chat import OpenAICompatibleBackend
from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS
from agent_py_agent.agent.gateway_parts import request_errors, request_execution, stream_events
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry


def _http_error(status: int, body: bytes = b"{}", headers: dict[str, str] | None = None, url: str = "https://api.example.test/v1/chat"):
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    return urllib.error.HTTPError(url, status, "Err", msg, io.BytesIO(body))


def _gw_request(**overrides):
    defaults = dict(
        api_base="https://api.example.test",
        api_key="test-key",
        path="/v1/responses",
        payload={"model": "m"},
        headers={},
        timeout=30,
        max_retries=2,
        retry_backoff_seconds=(1.0, 2.0),
        retry_after_max_seconds=120.0,
        retry_jitter_ratio=0.0,
    )
    defaults.update(overrides)
    return gateway_helpers.GatewayRequest(**defaults)


def test_independent_backoff_zero_cross_session_block_and_compat_stubs():
    gate = pb.ProviderBackoff(jitter=lambda: 0.5)
    a, wait_a = gate.acquire("route-shared")
    b, wait_b = gate.acquire("route-shared")
    assert a is not None and b is not None and wait_a == wait_b == 0.0
    assert gate.finish(a, outcome="failed", minimum_delay=45.0) == 45.0
    # 会话 A 失败不会阻断同路由会话 B 或任何兼容状态查询。
    assert pb.provider_shared_backoff_open_seconds("route-shared") == 0.0
    assert pb.provider_shared_backoff_open_routes() == 0
    assert pb.provider_backoff_route_state("route-shared") == (0.0, False, False, 0, False)
    assert pb.provider_backoff_active_routes() == {}
    assert pb.try_claim_provider_backoff_probe("route-shared", "req-b") is True
    assert pb.release_provider_backoff_probe("req-b", key="route-shared") is False
    c, wait_c, change_c = gate.reserve("route-shared")
    assert c is not None and not c.probe and wait_c == 0.0 and change_c is None
    gate.finish(b, outcome="success")
    gate.finish(c, outcome="success")


def test_independent_delay_exponential_jitter_and_retry_after_cap():
    low_gate = pb.ProviderBackoff(jitter=lambda: 0.0)
    high_gate = pb.ProviderBackoff(jitter=lambda: 1.0)
    assert low_gate.independent_delay(1, base_delay=2.0, jitter_ratio=0.5) == pytest.approx(2.0)
    assert high_gate.independent_delay(1, base_delay=2.0, jitter_ratio=0.5) == pytest.approx(3.0)
    assert high_gate.independent_delay(3, base_delay=2.0, jitter_ratio=0.5) == pytest.approx(12.0)
    assert high_gate.independent_delay(1, base_delay=2.0, minimum_delay=90.0, retry_after_max=120.0) == pytest.approx(90.0)
    assert high_gate.independent_delay(1, base_delay=2.0, minimum_delay=500.0, retry_after_max=120.0) == pytest.approx(120.0)


@pytest.mark.parametrize("status", [408, 409, 425, 429, 500, 502, 503, 504, 529, 530, 599])
def test_http_500_530_and_transient_codes_are_retryable(status):
    assert gateway_helpers._should_retry_http_error(_http_error(status), 0, 2) is True


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_http_4xx_client_rejections_are_not_retried(status):
    assert gateway_helpers._should_retry_http_error(_http_error(status), 0, 2) is False


def test_http_530_and_500_retry_and_attach_provider_error_details(monkeypatch):
    waits: list[float] = []
    calls = {"n": 0}

    def fake_open(_req, _request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(530, b'{"error":{"code":"origin_unreachable","message":"cf tunnel down"}}', {"retry-after": "3"})
        raw = json.dumps({"ok": True}).encode()
        resp = SimpleNamespace(
            read=lambda: raw,
            close=lambda: None,
            __enter__=lambda self: self,
            __exit__=lambda self, *_a: False,
        )
        return resp

    monkeypatch.setattr(gateway_helpers, "_gateway_urlopen", fake_open)
    monkeypatch.setattr(gateway_helpers, "_provider_retry_wait", waits.append)
    result = gateway_helpers.post_json(_gw_request(retry_after_max_seconds=120.0))
    assert result == {"ok": True}
    assert calls["n"] == 2
    assert waits == [3.0]

    err_530 = gateway_helpers._runtime_http_error(
        _http_error(530, b'{"error":{"code":"cf_530","message":"upstream unreachable","request_id":"r-530"}}')
    )
    assert isinstance(err_530, ProviderTransientError)
    assert err_530.status_code == 530
    assert err_530.details["provider_error"]["code"] == "cf_530"


def test_retry_after_parses_numeric_and_http_date_and_caps_at_120s():
    assert gateway_helpers.retry_after_seconds_from_headers({"Retry-After": "45"}) == 45.0
    future_hdr = formatdate(time.time() + 75.0, usegmt=True)
    parsed = gateway_helpers.retry_after_seconds_from_headers({"Retry-After": future_hdr})
    assert parsed is not None and 70.0 <= parsed <= 77.0
    req_90 = _gw_request(retry_after_max_seconds=120.0)
    assert gateway_helpers._retry_delay_seconds(_http_error(429, headers={"Retry-After": "90"}), 0, request=req_90) == 90.0
    assert gateway_helpers._retry_delay_seconds(_http_error(429, headers={"Retry-After": "500"}), 0, request=req_90) == 120.0


def test_2056_substring_in_request_id_does_not_trigger_quota_exhaustion():
    req_id_err = gateway_helpers._runtime_http_error(
        _http_error(429, b'{"error":{"code":"rate_limit","message":"slow down req-2056-xyz"},"request_id":"trace-2056"}')
    )
    assert isinstance(req_id_err, ProviderUsageLimitError)
    assert not isinstance(req_id_err, ProviderQuotaExhaustedError)

    real_quota_err = gateway_helpers._runtime_http_error(
        _http_error(429, b'{"error":{"code":"2056","message":"insufficient balance"}}')
    )
    assert isinstance(real_quota_err, ProviderQuotaExhaustedError)


def test_ssl_and_httpclient_transient_classification_preserves_cert_rejection():
    for exc in (
        ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
        ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed"),
        http.client.BadStatusLine("bad"),
        http.client.RemoteDisconnected("closed"),
    ):
        wrapped = urllib.error.URLError(exc)
        classified = gateway_helpers._runtime_network_error(wrapped, _gw_request())
        assert isinstance(classified, ProviderTransientError), type(exc)
        assert classified.details.get("host") == "api.example.test"

    cert_err = gateway_helpers._runtime_network_error(
        urllib.error.URLError(ssl.SSLCertVerificationError(1, "certificate verify failed")),
        _gw_request(),
    )
    assert isinstance(cert_err, ProviderConnectionError)
    assert not isinstance(cert_err, ProviderRecoverableError)

    not_ready = gateway_helpers._runtime_network_error(http.client.ResponseNotReady(), _gw_request())
    assert isinstance(not_ready, ProviderConnectionError)
    assert not isinstance(not_ready, ProviderRecoverableError)


def test_ws_handshake_reads_retry_after_and_skips_429_hard_quota(monkeypatch):
    class _HandshakeStatus(Exception):
        def __init__(self, status_code: int, headers: dict[str, str], body: bytes = b"{}"):
            self.response = SimpleNamespace(status_code=status_code, headers=headers, body=body)

    waits: list[float] = []
    attempts = {"n": 0}

    class _FakeConn:
        def send(self, _data: str):
            return None

        def recv(self, timeout=None):
            return '{"type":"response.completed","response":{"status":"completed"}}'

        def close(self):
            return None

        def close_socket(self):
            return None

    def flaky_connect(_req):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise _HandshakeStatus(429, {"Retry-After": "42"}, b'{"error":{"code":"rate_limit_exceeded"}}')
        return _FakeConn()

    monkeypatch.setattr(ws_backend, "_connect", flaky_connect)
    monkeypatch.setattr(ws_backend, "_request_retry_wait", lambda _req, delay: waits.append(delay))
    events = list(ws_backend.iter_responses_websocket(_gw_request(retry_after_max_seconds=120.0)))
    assert len(events) == 1
    assert waits == [42.0]

    monkeypatch.setattr(
        ws_backend,
        "_connect",
        lambda _req: (_ for _ in ()).throw(_HandshakeStatus(429, {"Retry-After": "60"}, b'{"error":{"code":"insufficient_quota"}}')),
    )
    waits.clear()
    with pytest.raises(ProviderQuotaExhaustedError):
        list(ws_backend.iter_responses_websocket(_gw_request()))
    assert waits == []


def test_decode_and_protocol_errors_assign_canonical_codes_and_retry_boundedly(monkeypatch):
    with pytest.raises(ProviderResponseError) as bad_json:
        responses_wire.collect_response(iter(["not-json"]), None, None)
    assert bad_json.value.error_code == "MODEL_RESPONSE_NOT_DECODABLE"

    bad_status_ev = json.dumps({"type": "response.completed", "response": {"status": "weird_state"}})
    collected = responses_wire.collect_response(iter([bad_status_ev]), None, None)
    with pytest.raises(ProviderResponseError) as bad_status:
        responses_wire.response_fields(collected, "m")
    assert bad_status.value.error_code == "MODEL_RESPONSE_FAILED"
    assert bad_status.value.details.get("status") == "weird_state"

    chat = OpenAICompatibleBackend(BackendOptions("https://api.example.test/v1", "k", "m", stream_enabled=False))
    monkeypatch.setattr(chat, "request_json", lambda *_a, **_k: {"unexpected": 1})
    with pytest.raises(ProviderResponseError) as bad_chat:
        chat.generate("hi")
    assert bad_chat.value.error_code == "MODEL_RESPONSE_NOT_DECODABLE"

    # Zero-side-effect MODEL_RESPONSE_NOT_DECODABLE 与 provider_declared 超时有界重试 2 次；wall_clock 0 次。
    sleeps: list[float] = []
    monkeypatch.setattr(resume, "wait_interruptibly", sleeps.append)
    monkeypatch.setattr(resume, "apply_retry_jitter", lambda v: v)
    monkeypatch.setattr(resume, "provider_transient_retry_delays", lambda _p=None: (1.0, 2.0, 4.0, 8.0))

    dec_calls = {"n": 0}

    def dec_op():
        dec_calls["n"] += 1
        if dec_calls["n"] <= 2:
            raise ProviderResponseError("html 502", error_code="MODEL_RESPONSE_NOT_DECODABLE")
        return "ok-decoded"

    assert resume.run_with_provider_transient_auto_resume(dec_op) == "ok-decoded"
    assert dec_calls["n"] == 3 and sleeps == [1.0, 2.0]

    sleeps.clear()
    timeout_calls = {"n": 0}

    def provider_timeout_op():
        timeout_calls["n"] += 1
        raise ProviderTimeoutError("declared timeout", stage="provider_declared")

    with pytest.raises(ProviderTimeoutError):
        resume.run_with_provider_transient_auto_resume(provider_timeout_op)
    assert timeout_calls["n"] == 3 and sleeps == [1.0, 2.0]

    sleeps.clear()
    wall_calls = {"n": 0}

    def wall_timeout_op():
        wall_calls["n"] += 1
        raise ProviderTimeoutError("wall clock", stage="wall_clock")

    with pytest.raises(ProviderTimeoutError):
        resume.run_with_provider_transient_auto_resume(wall_timeout_op)
    assert wall_calls["n"] == 1 and sleeps == []


def test_in_slot_backoff_max_seconds_config_and_budget_expired_context(monkeypatch):
    sleeps: list[float] = []
    clock = [1000.0]

    def fake_wait(delay: float):
        sleeps.append(delay)
        clock[0] += delay

    monkeypatch.setattr(resume, "wait_interruptibly", fake_wait)
    monkeypatch.setattr(resume, "apply_retry_jitter", lambda v: v)
    monkeypatch.setattr(resume, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(resume, "provider_transient_retry_delays", lambda _p=None: (10.0, 25.0, 45.0))
    monkeypatch.setattr(resume, "provider_transient_total_budget_seconds", lambda _p=None: 0.0)

    # 默认 180s（以及 0=不提前让槽）可走完 10+25+45=80s 全部槽内退避。
    n_default = {"n": 0}

    def three_then_ok():
        n_default["n"] += 1
        if n_default["n"] <= 3:
            raise _http_error(530, b"{}")
        return "done"

    def wrap_530():
        n_default["n"] += 1
        if n_default["n"] <= 3:
            raise gateway_helpers._runtime_http_error(_http_error(530, b"{}"))
        return "done"

    with pb.provider_retry_scope(slot_release=True, in_slot_backoff_max_seconds=180.0):
        assert resume.run_with_provider_transient_auto_resume(wrap_530) == "done"
    assert sleeps == [10.0, 25.0, 45.0]

    sleeps.clear()
    n_default["n"] = 0
    with pb.provider_retry_scope(slot_release=True, in_slot_backoff_max_seconds=0.0):
        assert resume.run_with_provider_transient_auto_resume(wrap_530) == "done"
    assert sleeps == [10.0, 25.0, 45.0]

    # 预算到限异常必带 last_http_status / last_error_type / attempts / elapsed_seconds。
    with pb.provider_retry_scope(slot_release=True, deadline_wall=time.time() + 10.0) as scope:
        err = ProviderUsageLimitError("HTTP 429 rate limited", status_code=429)
        err.details = {"host": "api.example.test"}
        scope.note_failure(error=err)
        expired = scope.budget_expired_error()
    assert expired.last_http_status == 429
    assert expired.last_error_type == "ProviderUsageLimitError"
    assert "HTTP 429" in str(expired)
    proj = request_errors.gateway_provider_error_projection(expired)
    assert proj["last_http_status"] == 429
    notice = request_errors.provider_rejection_user_notice(
        request_errors.gateway_client_error_message(expired.error_code),
        proj,
    )
    assert "最近失败=HTTP 429" in notice and "api.example.test" in notice


def test_error_messages_have_no_jargon_and_project_three_elements():
    for code, contract in ERROR_CONTRACTS.items():
        assert "typed provider error" not in contract.recovery_hint.lower(), code
    for code in (
        "TRANSIENT_ERROR",
        "PROVIDER_TIMEOUT",
        "PROVIDER_QUEUE_TIMEOUT",
        "MODEL_EMPTY_RESPONSE",
        "MODEL_RESPONSE_NOT_DECODABLE",
        "MODEL_RESPONSE_FAILED",
        "MODEL_RESPONSE_INCOMPLETE",
        "MODEL_STREAM_INCOMPLETE",
        "MODEL_SCHEMA_INVALID",
    ):
        msg = request_errors.gateway_client_error_message(code)
        assert "typed provider error" not in msg.lower(), code
        assert msg != request_errors.gateway_client_error_message(None), code

    # empty_truncated 必须保留 status="failed" 供终态闭集消费，同时附带可继续文案与 max-tokens 事实
    trunc_proj = request_errors.gateway_model_response_error_projection(
        SimpleNamespace(
            response="",
            runtime_status="unfinished",
            runtime_reason="MODEL_RESPONSE_TRUNCATED",
            runtime_source="model_provider",
            turn_end_reason="max-tokens",
        )
    )
    assert trunc_proj["status"] == "failed" and trunc_proj["ok"] is False
    assert trunc_proj["error_code"] == "MODEL_RESPONSE_TRUNCATED"
    assert trunc_proj["turn_end_reason"] == "max-tokens"
    assert "继续" in trunc_proj["user_error"]

    # ProviderQueueTimeoutError / ProviderConnectionError 三要素投影
    q_err = ProviderQueueTimeoutError("queued out", details={"wait_seconds": 12.0})
    q_msg = request_errors.gateway_client_error_message(q_err.error_code)
    assert "尚未发出" in q_msg

    conn_err = ProviderConnectionError(
        "failed",
        details={"host": "proxy.example.test:443", "socket_errno": errno.ECONNREFUSED, "socket_errno_name": "ECONNREFUSED"},
    )
    conn_proj = request_errors.gateway_provider_error_projection(conn_err)
    conn_notice = request_errors.provider_rejection_user_notice(
        request_errors.gateway_client_error_message("PROVIDER_CONNECTION_FAILED"),
        conn_proj,
    )
    assert "proxy.example.test:443" in conn_notice and "ECONNREFUSED" in conn_notice


def test_stream_retry_event_visibility_and_sanitized_causes():
    ev_429 = stream_events.provider_retry_event(
        scope="transport", attempt=1, total=3, delay_seconds=3.0, error_type="ProviderUsageLimitError",
        params={"http_status": 429},
    )
    assert ev_429["verbose_level"] == "normal"
    assert "HTTP 429 限流" in ev_429["text"]
    assert "未产生新工具副作用" in ev_429["text"]

    ev_530 = stream_events.provider_retry_event(
        scope="model_turn", attempt=2, total=3, delay_seconds=1.0, error_type="ProviderTransientError",
        params={"http_status": 530},
    )
    assert ev_530["verbose_level"] == "normal"
    assert "HTTP 530" in ev_530["text"]

    ev_short = stream_events.provider_retry_event(
        scope="transport", attempt=1, total=3, delay_seconds=1.0, error_type="ProviderTransientError",
        params={"timeout_stage": "first_event"},
    )
    assert ev_short["verbose_level"] == "full"
    assert "等待首包超时" in ev_short["text"]


def test_new_w1_w3_config_keys_roundtrip_and_gateway_resume_codes():
    bundled = Path(__file__).parents[1] / "config" / "agent_config.yaml"
    loaded = load_config(bundled)
    reg = parameter_registry()
    expected_defaults = {
        "model_retry_after_max_seconds": 120.0,
        "model_retry_jitter_ratio": 0.5,
        "provider_in_slot_backoff_max_seconds": 180.0,
        "provider_transient_turn_resume_delays_seconds": [30.0, 120.0],
        "tool_loop_cumulative_repair_limit": 10,
        "tool_loop_invalid_argument_repair_limit": 3,
        "model_empty_response_repair_count": 3,
    }
    fresh = AgentConfig()
    for key, val in expected_defaults.items():
        assert getattr(fresh, key) == val
        assert getattr(loaded, key) == val
        assert key in reg and reg[key].description
    assert {"MODEL_EMPTY_RESPONSE", "MODEL_RESPONSE_NOT_DECODABLE", "MODEL_STREAM_INCOMPLETE"} <= (
        request_execution.PROVIDER_TRANSIENT_TURN_RESUME_CODES
    )
    assert http_backend.request_retry_jitter_ratio(SimpleNamespace(config=fresh)) == 0.5
    assert http_backend.request_retry_after_max_seconds(SimpleNamespace(config=fresh)) == 120.0


def test_overflow_compact_turn_waits_and_reloads_on_canonical_history_changed(monkeypatch, tmp_path):
    from agent_py_agent.agent.gateway_parts import request_context

    loads = {"n": 0}
    waits: list[float] = []

    def fake_context(_load, **_kwargs):
        loads["n"] += 1
        if loads["n"] < 3:
            return SimpleNamespace(
                thread_id="t1",
                load_errors=[],
                history_repair_progress={"verified_read_only": False, "history_repair_cause": "canonical_history_changed"},
                compact_source=None,
                compact_generation=1,
            )
        return SimpleNamespace(
            thread_id="t1",
            load_errors=[],
            history_repair_progress={"verified_read_only": True},
            compact_source=None,
            compact_generation=2,
        )

    monkeypatch.setattr(request_context, "gateway_conversation_context", fake_context)
    monkeypatch.setattr(request_execution, "_publish_gateway_compact_boundary", lambda *_a, **_k: None)
    import agent_py_agent.agent.concurrency.interrupt as interrupt_mod

    monkeypatch.setattr(interrupt_mod, "wait_interruptibly", waits.append)
    ctx = SimpleNamespace(request={"id": "r1"}, agent=SimpleNamespace(), on_chunk=None, compact_cursor=None)
    current = SimpleNamespace(thread_id="t1", compact_generation=1)
    run_params = SimpleNamespace(compact_trigger_source="preflight", native_compact_carry=None)
    monkeypatch.setattr(request_execution, "build_gateway_compact_load_request", lambda *_a, **_k: SimpleNamespace(defer_compact=False))
    monkeypatch.setattr(request_execution, "replace", lambda obj, **kw: SimpleNamespace(**{**obj.__dict__, **kw}))

    refreshed = request_execution._gateway_compact_overflowing_turn(ctx, "hi", current, run_params, [])
    assert refreshed.compact_generation == 2
    assert loads["n"] == 3
    assert len(waits) == 2


def test_p1_1_empty_truncated_terminal_compatible_with_steer_plugin_and_history_index(tmp_path):
    from dataclasses import asdict

    from agent_py_agent.agent.gateway_parts import (
        gateway_history_index,
        queued_steer_expiry,
        request_owner_binding,
    )
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.plugin_host import requests as plugin_requests
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    paths = gateway_paths_from_root(tmp_path / "gw")
    paths.terminal.mkdir(parents=True, exist_ok=True)
    paths.inbox.mkdir(parents=True, exist_ok=True)

    proj = request_errors.gateway_model_response_error_projection(
        SimpleNamespace(
            response="",
            runtime_status="unfinished",
            runtime_reason="MODEL_RESPONSE_TRUNCATED",
            runtime_source="model_provider",
            turn_end_reason="max-tokens",
        )
    )
    assert proj["status"] == "failed"
    assert proj["ok"] is False
    assert proj["error_code"] == "MODEL_RESPONSE_TRUNCATED"
    assert proj["turn_end_reason"] == "max-tokens"
    assert "继续" in proj["user_error"]

    turn_id = "turn-empty-trunc"
    ended_at = 1_700_000_000.0
    term_response = {
        "id": turn_id,
        "kind": "ask",
        **proj,
        "ended_at": ended_at,
    }
    frozen_owner = asdict(OwnerIdentity.local_main())
    envelope = {
        "schema_version": "gateway_terminal_request.v1",
        "id": turn_id,
        "kind": "ask",
        "status": term_response["status"],
        "ok": False,
        "turn_phase": "closed",
        "owner_id": "main",
        request_owner_binding.REQUEST_OWNER_KEY: frozen_owner,
        "conversation": {"channel": "chat", "channel_conversation_id": "conv-1", "channel_user_id": "local-agent"},
        "completed_at": ended_at,
        "error_code": term_response["error_code"],
        "terminal_response": term_response,
    }
    write_json_file_atomic(paths.terminal / f"{turn_id}.json", envelope)

    steer_req = {
        "id": "steer-1",
        "kind": "ask",
        "owner_id": "main",
        request_owner_binding.REQUEST_OWNER_KEY: frozen_owner,
        "conversation": {"channel": "chat", "channel_conversation_id": "conv-1", "channel_user_id": "local-agent"},
        "metadata": {"expected_turn_id": turn_id},
    }
    assert queued_steer_expiry.queued_steer_pre_acquire(paths, steer_req) == ""

    view = plugin_requests._terminal_view(envelope)
    assert view["status"] == "failed" and view["error_code"] == "MODEL_RESPONSE_TRUNCATED"

    assert gateway_history_index._expired_history_body(json.dumps(term_response), cutoff=ended_at + 10.0) is True


def test_p1_2_integer_sequence_parameters_roundtrip_via_set_parameter(tmp_path):
    from agent_py_agent.agent.settings import parameter_changes as changes

    cfg_path = tmp_path / "agent_config.yaml"
    cfg_path.write_text("agent_name: test\n", encoding="utf-8")
    paths = changes.WritePaths(user_path=cfg_path)
    origin = changes.ChangeOrigin("test")

    for key, raw_value, expected in (
        ("model_retry_backoff_seconds", [1, 2], [1, 2]),
        ("provider_transient_turn_resume_delays_seconds", [30, 120], [30, 120]),
    ):
        report = changes.set_parameter(key, raw_value, paths=paths, origin=origin)
        assert report["ok"] is True, (key, report)
        loaded = load_config(cfg_path)
        actual = getattr(loaded, key)
        assert actual == expected
        assert all(type(x) is int for x in actual)


def test_p2_1_physical_attempt_count_not_double_counted(monkeypatch):
    monkeypatch.setattr(gateway_helpers, "_gateway_urlopen", lambda *_a, **_k: (_ for _ in ()).throw(
        _http_error(429, b'{"error":{"message":"rate limited"}}')
    ))
    monkeypatch.setattr(resume, "wait_interruptibly", lambda _d: None)
    monkeypatch.setattr(resume, "apply_retry_jitter", lambda v: v)
    monkeypatch.setattr(resume, "provider_transient_retry_delays", lambda _p=None: (1.0, 2.0))

    req = _gw_request(max_retries=0)
    with pb.provider_retry_scope(slot_release=False) as scope:
        with pytest.raises(ProviderUsageLimitError) as caught:
            resume.run_with_provider_transient_auto_resume(lambda: gateway_helpers.post_json(req))
        assert scope.failure_count == 3
        assert scope.attempts == 3
        assert caught.value.attempts == 3


def test_p2_4_ws_handshake_max_retries_zero_still_forwards_retry_after(monkeypatch):
    class _Handshake429(Exception):
        def __init__(self, headers: dict[str, str], body: bytes):
            self.response = SimpleNamespace(status_code=429, reason_phrase="Too Many Requests", headers=headers, body=body)

    sleeps: list[float] = []
    calls = {"n": 0}

    class _FakeConn:
        def send(self, _data: str):
            return None

        def recv(self, timeout=None):
            return '{"type":"response.completed","response":{"status":"completed"}}'

        def close(self):
            return None

        def close_socket(self):
            return None

    def flaky(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _Handshake429({"Retry-After": "47"}, b'{"error":{"code":"rate_limit_exceeded"}}')
        return _FakeConn()

    monkeypatch.setattr(ws_backend, "_connect", flaky)
    monkeypatch.setattr(resume, "wait_interruptibly", sleeps.append)
    monkeypatch.setattr(resume, "apply_retry_jitter", lambda v: v)
    monkeypatch.setattr(resume, "provider_transient_retry_delays", lambda _p=None: (5.0,))

    req = _gw_request(max_retries=0, retry_after_max_seconds=120.0)
    with pb.provider_retry_scope(slot_release=False):
        events = resume.run_with_provider_transient_auto_resume(lambda: list(ws_backend.iter_responses_websocket(req)))
    assert len(events) == 1
    assert sleeps == [47.0]


def test_p2_5_ws_close_cause_redacted_before_stream_retry_notice():
    sent: list[dict[str, object]] = []

    class _Sink:
        def __call__(self, _text: str) -> None:
            return None

        def write_provider_retry(self, **fields: object) -> bool:
            sent.append(dict(fields))
            return True

    err = ProviderTransientError(
        "closed",
        details={"close_detail": "服务器关闭码 1011，原因 Authorization: Bearer ws-secret-token-xyz sk-live-SECRET999999"},
    )
    resume._emit_retry_notice(_Sink(), resume._RetryNotice(1, 2, 3.0, err))
    assert len(sent) == 1
    cause = sent[0]["params"]["cause"]
    assert "ws-secret-token-xyz" not in cause
    assert "sk-live-SECRET999999" not in cause
    assert "<redacted>" in cause
