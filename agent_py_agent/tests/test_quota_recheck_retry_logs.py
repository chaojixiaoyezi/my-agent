"""Synthetic quota resets and content-free retry diagnostics. No network or real keys."""
from __future__ import annotations

import json
import ssl
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace as NS
from urllib.error import HTTPError, URLError

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.backends import gateway_helpers as transport
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends.errors import (
    ProviderQuotaExhaustedError,
    ProviderTransientError,
    ProviderUsageLimitError,
)
from agent_py_agent.agent.backends.factory import get_backend
from agent_py_agent.agent.settings import AgentConfig


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(availability, "_windows", availability.OrderedDict())
    monkeypatch.setattr(availability, "_inflight", {})
    monkeypatch.setattr(availability, "time", NS(monotonic=lambda: 0, time=lambda: 100))
    monkeypatch.setattr(transport, "_gateway_urlopen", lambda *_a, **_kw: pytest.fail("unexpected transport"))


def _http(status, code):
    return HTTPError("https://private.invalid/path", status, "private", {}, BytesIO(json.dumps({
        "error": {"code": code, "message": "PRIVATE_BODY", "reset_at": 3700},
    }).encode()))


def _quota():
    return ProviderQuotaExhaustedError("synthetic", details={"status_code": 429, "reset_at": 3700})


def _check(now, read, submit=lambda work: work()):
    return availability.check("route", now, lambda: pytest.fail("billable"), submit, quota_probe=read)


def test_structured_quota_not_prose():
    error = transport._runtime_http_error(_http(429, 2067))
    assert isinstance(error, ProviderQuotaExhaustedError)
    assert availability.record_failure("route", "quota", error, 100).deadline == 3700
    assert isinstance(transport._runtime_http_error(_http(429, "other_2067")), ProviderUsageLimitError)


def test_quota_renewed_and_healthy_early_without_replaying_input():
    availability.record_failure("route", "quota", _quota(), 100)
    submissions, calls = [], []
    now = 100
    for now in range(100, 1301):
        def status():
            calls.append(now)
            if now < 1300:
                raise ProviderQuotaExhaustedError("still exhausted")
            return True

        _check(now, status, submissions.append)
        _check(now, status, submissions.append)
        if submissions:
            assert len(submissions) == 1
            submissions.pop()()
        if now < 1300:
            assert availability.user_input("route", now).deadline == 3700
    assert calls == [400, 700, 1000, 1300]
    assert availability.user_input("route", now) is None


@pytest.mark.parametrize("unknown", [None, False, 1, "200", RuntimeError("not quota"), ProviderTransientError("error")])
def test_status_requires_unambiguous_health_and_keeps_reset(unknown):
    availability.record_failure("route", "quota", _quota(), 100)

    def status():
        if isinstance(unknown, Exception):
            raise unknown
        return unknown

    _check(400, status)
    assert availability.user_input("route", 401).deadline == 3700
    _check(699, lambda: pytest.fail("too soon"))
    _check(700, lambda: True)
    assert availability.current("route") is None


def test_recheck_inflight_and_superseded_answer():
    availability.record_failure("route", "quota", _quota(), 100)
    calls = []

    def read():
        calls.append(1)
        error = ProviderQuotaExhaustedError("renewed", details={"reset_at": 5000})
        availability.record_failure("route", "quota", error, 401)
        _check(900, lambda: pytest.fail("concurrent probe"))
        return True

    _check(400, read)
    assert calls == [1] and availability.current("route").deadline == 5000
    _check(412, lambda: pytest.fail("too soon"))


def test_quiet_hint_from_window_or_status():
    error = _quota()
    error.provider_retry_after_seconds = 450
    availability.record_failure("route", "quota", error, 100)
    _check(549, lambda: pytest.fail("explicit wait"))

    def busy():
        exc = ProviderUsageLimitError("synthetic", status_code=429)
        exc.provider_retry_after_seconds = 500
        raise exc

    _check(550, busy)
    _check(1049, lambda: pytest.fail("status wait"))
    assert availability.current("route").deadline == 3700
    _check(1050, lambda: True)
    assert availability.current("route") is None


def _request():
    config = AgentConfig(model_backend="openai_compatible", model_name="model-2.7",
                         api_base="https://tunnel.invalid/v1", api_key="PRIVATE_HEADER")
    config.config_sources = {"model_name": {"source": "owner_model_profile", "profile_id": "profile-test"}}
    backend = get_backend(config.model_backend, config)
    return backend._gateway_request("/v1/chat/completions", {"model": config.model_name,
                                                             "messages": ["PRIVATE_PROMPT"]}, {})


@pytest.mark.parametrize("cause,expected,status,code", [
    ("429", "ProviderUsageLimitError", 429, "request_limit"),
    ("503", "ProviderTransientError", 503, "service_busy"),
    ("ssl", "SSLEOFError", None, "-"),
    ("first", "ProviderTimeoutError", None, "-"),
])
def test_turn_retry_reports_one_safe_structured_record(cause, expected, status, code, monkeypatch, caplog):
    request = _request()
    attempts = []

    def fake_open(*_a, **_kw):
        attempts.append(1)
        if len(attempts) > 1:
            return BytesIO(b'{"result":1}')
        if status:
            raise _http(status, code)
        if cause == "ssl":
            raise URLError(ssl.SSLEOFError("PRIVATE_BODY"))
        raise transport._stream_timeout_error(request, "first_event")

    monkeypatch.setattr(transport, "_gateway_urlopen", fake_open)
    monkeypatch.setattr(retry, "wait_interruptibly", lambda _: None)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _: (2,))
    assert retry.run_with_provider_transient_auto_resume(lambda: transport.post_json(request)) == {"result": 1}
    record, = [r for r in caplog.records if r.getMessage().startswith("PROVIDER_TRANSIENT_AUTO_RESUME ")]
    facts = record.provider_retry
    assert (facts["provider"], facts["model"], facts["http_status"], facts["error_type"], facts["error_code"]) == (
        "profile-test", "model-2.7", status, expected, code)
    assert facts["attempt"] == 1 and facts["wait_s"] > 0
    assert all(token in record.getMessage() for token in ("profile-test", "model-2.7", expected))
    if cause == "first":
        assert facts["stage"] == "first_event"
    assert all(s not in caplog.text + str(facts) for s in ("PRIVATE_", ".invalid", "https://"))


def test_transport_retry_telemetry_and_untrusted_code(monkeypatch, caplog):
    request = replace(_request(), max_retries=1)
    events = []
    failures = [_http(503, "https://tunnel.invalid/PRIVATE_HEADER")]

    def fake_open(*_a, **_kw):
        if failures:
            raise failures.pop()
        return BytesIO(b'{"result":1}')

    monkeypatch.setattr(transport, "_gateway_urlopen", fake_open)
    monkeypatch.setattr(transport, "_provider_retry_wait", lambda _: None)
    with transport.provider_attempt_observer(events.append):
        assert transport.post_json(request) == {"result": 1}
    event, = [e for e in events if e.get("retry_scheduled")]
    record, = [r for r in caplog.records if hasattr(r, "provider_retry")]
    facts = event["provider_retry"]
    assert facts == record.provider_retry
    assert (facts["provider"], facts["model"], facts["http_status"]) == ("profile-test", "model-2.7", 503)
    assert facts["attempt"] == event["retry_attempt"] and facts["wait_s"] == event["retry_wait_seconds"]
    assert all(s not in caplog.text + str(facts) for s in ("PRIVATE_", ".invalid", "https://"))


def _plan():
    return NS(api_key="sk-cp-synthetic-not-a-credential", model_name="MiniMax-M2.7",
              api_base="https://api.minimax.io/v1", model_backend="openai_compatible")


def _healthy(model):
    return {"model_name": model, "start_time": 90_000, "end_time": 200_000,
            "current_interval_status": 1, "current_interval_total_count": 100,
            "current_interval_remaining_percent": 25, "current_weekly_status": 3}


def test_plan_status_exact_route_and_live_windows_only():
    from agent_py_agent.agent.backends.provider_quota_status import status_healthy, status_origin

    plan = _plan()
    assert status_origin(plan) == "https://api.minimax.io"
    for fields in ({"api_base": "https://api.minimax.io.evil.invalid/v1"},
                   {"api_base": "http://api.minimax.io/v1"}, {"api_base": "https://api.minimax.io/v1?other"},
                   {"api_base": "https://api.minimax.io:443/v1"}, {"api_base": "https://tunnel.invalid"},
                   {"model_auth_ref": {"mode": "oauth"}}, {"model_custom_headers": {"x-route": "custom"}},
                   {"api_key": "synthetic-ordinary"}, {"model_name": "other"}):
        assert not status_origin(NS(**{**vars(plan), **fields}))
    row = _healthy(plan.model_name)
    body = {"base_resp": {"status_code": 0}, "model_remains": [row]}
    assert status_healthy(body, plan.model_name, 100)
    assert not status_healthy(body, plan.model_name, 201)
    assert not status_healthy(body, plan.model_name, 80)
    for override in ({"model_name": "general"}, {"current_interval_status": 2},
                     {"current_interval_status": True}, {"current_interval_remaining_percent": 0},
                     {"current_weekly_status": 2}, {"current_weekly_status": None},
                     {"current_interval_total_count": 0}, {"current_weekly_status": 1}):
        assert not status_healthy({**body, "model_remains": [{**row, **override}]}, plan.model_name, 100)
    for extra in ({"model_remains": [row, row]}, {"base_resp": {}}, {"base_resp": {"status_code": 2067}},
                  {"error": {"code": 2067}}, {"model_remains": []}):
        assert not status_healthy({**body, **extra}, plan.model_name, 100)


def test_only_one_non_generating_get_no_redirects_or_user_input(monkeypatch):
    from agent_py_agent.agent.backends import provider_quota_status as status

    plan = _plan()
    plan.api_base = "https://synthetic.invalid/v1"
    monkeypatch.setattr(transport, "status_origin", lambda _: "https://synthetic.invalid")
    monkeypatch.setattr(status, "time", NS(time=lambda: 100, monotonic=transport.time.monotonic))
    calls = []

    def fake_get(req, request, *, read_error_body):
        assert read_error_body
        calls.append((req.get_method(), req.data, request.payload))
        assert req.full_url == "https://synthetic.invalid/v1/token_plan/remains"
        assert request.max_retries == 0 and not request.allow_redirects
        assert 0 < request.max_response_bytes <= 65536 and request.deadline is not None
        assert {k.lower() for k in req.headers} == {"accept", "authorization", "cache-control"}
        response = BytesIO(json.dumps({
            "base_resp": {"status_code": 0}, "model_remains": [_healthy(plan.model_name)],
        }).encode())
        response.status = 200
        response.geturl = lambda: req.full_url
        return response

    monkeypatch.setattr(transport, "_gateway_urlopen", fake_get)
    assert transport.quota_available(plan) is True
    assert calls == [("GET", None, {})]


def test_status_result_cannot_heal_a_rotated_profile(monkeypatch):
    from agent_py_agent.agent.conversation.background_supply_backoff import _quota_probe
    from agent_py_agent.agent.settings import model_scope

    plan = _plan()
    monkeypatch.setattr(model_scope, "provider_availability_key", lambda agent, config: config.revision)

    def rotated(config):
        config.revision = "new"
        return True

    monkeypatch.setattr(transport, "quota_available", rotated)
    plan.revision = "old"
    assert _quota_probe(NS(), lambda: plan, "old") is False
    assert _quota_probe(NS(), lambda: plan, "old") is None


def test_websocket_retry_has_same_structured_cause(monkeypatch, caplog):
    from agent_py_agent.agent.backends import responses_websocket as ws
    from agent_py_agent.tests.test_responses_websocket import (
        FakeConnection,
        completed_events,
        invalid_status,
        request,
    )

    events = []
    attempts = [invalid_status(503, b'{"error":{"code":"busy","message":"PRIVATE_BODY"}}')]

    def connect(req):
        if attempts:
            raise attempts.pop()
        return FakeConnection(completed_events())

    monkeypatch.setattr(ws, "_connect", connect)
    monkeypatch.setattr(ws, "_request_retry_wait", lambda *_: None)
    with transport.provider_attempt_observer(events.append):
        list(ws.iter_responses_websocket(request(retry_profile="profile-test")))
    event, = [e for e in events if e.get("retry_scheduled")]
    facts = event["provider_retry"]
    assert (facts["provider"], facts["model"], facts["error_code"], facts["http_status"]) == (
        "profile-test", "m", "busy", 503)
    assert "PRIVATE_BODY" not in caplog.text


@pytest.mark.parametrize("status_code,header,content,wait", [
    (429, "930", {}, 930),
    (429, "330", {"error": {"code": 2067, "retry_after_seconds": 750}}, 750),
    (200, None, {"base_resp": {"status_code": 2067, "retry_after_seconds": 800}}, 800),
    (200, "610", {"base_resp": {"status_code": 0}, "model_remains": [_healthy("MiniMax-M2.7")]}, 610),
])
def test_bounded_status_respects_provider_quiet_hint(monkeypatch, status_code, header, content, wait):
    from agent_py_agent.agent.backends import provider_quota_status as status

    plan = _plan()
    plan.api_base = "https://synthetic.invalid/v1"
    monkeypatch.setattr(transport, "status_origin", lambda _: "https://synthetic.invalid")
    monkeypatch.setattr(status, "time", NS(time=lambda: 100, monotonic=transport.time.monotonic))

    def fake_get(req, request, **_):
        headers = {"Retry-After": header} if header else {}
        body = BytesIO(json.dumps(content).encode())
        if status_code != 200:
            raise HTTPError(req.full_url, status_code, "", headers, body)
        body.headers, body.status = headers, status_code
        body.geturl = lambda: req.full_url
        return body

    monkeypatch.setattr(transport, "_gateway_urlopen", fake_get)
    availability.record_failure("route", "quota", _quota(), 100)
    _check(400, lambda: transport.quota_available(plan))
    held = availability.current("route")
    assert held.deadline == 3700
    assert held.recheck_at == 400 + wait


def test_late_status_cannot_shorten_quiet_hint_or_slide_real_reset():
    availability.record_failure("route", "quota", _quota(), 100)

    def challenge():
        availability.record_failure("route", "quota", _quota(), 401)
        exc = ProviderTransientError("busy", status_code=429)
        exc.provider_retry_after_seconds = 600
        raise exc

    _check(400, challenge)
    assert availability.current("route").recheck_at == 1000
    availability.time.monotonic = iter([0, 3]).__next__
    _check(3699, lambda: None)
    assert availability.current("route").deadline == 3700


def test_concurrent_readers_submit_one_status_for_one_route():
    from threading import Thread

    availability.record_failure("route", "quota", _quota(), 100)
    submissions = []

    def read():
        _check(400, lambda: True, submissions.append)

    readers = [Thread(target=read) for _ in range(16)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(timeout=5)
        assert not reader.is_alive()
    assert len(submissions) == 1 and availability.current("route").probing
    submissions[0]()
    assert availability.current("route") is None


def test_overdue_foreground_reader_checks_only_the_selected_profile(monkeypatch):
    from agent_py_agent.agent.conversation import background_supply_backoff as supply
    from agent_py_agent.agent.settings import model_profiles, model_scope

    config = _plan()
    config.config_sources = {"model_name": {"profile_id": "synthetic"}}
    agent = NS(config=config)
    queried = []
    monkeypatch.setattr(supply, "time", NS(time=lambda: 400))
    monkeypatch.setattr(model_scope, "provider_availability_key", lambda a, c: "route" if c is config else "")
    monkeypatch.setattr(model_profiles, "selected_model_config",
                        lambda a, profile_id: config if a is agent and profile_id == "synthetic" else None)
    monkeypatch.setattr(transport, "quota_available", lambda c: queried.append(c is config) or True)
    availability.record_failure("route", "quota", _quota(), 100)
    assert supply.foreground_outage(agent) is None and queried == [True]
    assert supply.foreground_outage(agent) is None and queried == [True]


def test_old_wildcard_or_missing_status_cannot_release_the_window():
    from agent_py_agent.agent.backends.provider_quota_status import status_healthy

    availability.record_failure("route", "quota", _quota(), 100)
    for index, name in enumerate(("MiniMax-M*", "MiniMax-M2.7")):
        row = _healthy(name)
        row.pop("current_interval_status")
        row.pop("current_interval_remaining_percent")
        row["current_interval_usage_count"] = 10
        body = {"base_resp": {"status_code": 0}, "model_remains": [row]}
        _check(400 + 300 * index, lambda: status_healthy(body, "MiniMax-M2.7", 100))
        assert availability.current("route").deadline == 3700
