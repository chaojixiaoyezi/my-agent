"""60-TUI 2.6 回归：按供应商端点共享退避（抖动窗口 + 半开单探针），跨重排统一请求期限，长退避让出执行槽改持久重排。

现场：供应商故障时 59 个回合里 56 个各自在执行槽内睡阶梯退避，同一时刻成批重试，执行槽被睡眠占满。
"""

from __future__ import annotations

import threading
import time
import urllib.error
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume as retry
from agent_py_agent.agent.backends import gateway_helpers as http
from agent_py_agent.agent.backends import provider_backoff as pb
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.gateway_parts import recovery
from agent_py_agent.agent.gateway_parts.request_execution import (
    _provider_retry_not_before,
    _provider_retry_scope_for,
)

ENDPOINT = "https://api.example.test"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_circuit_opens_once_per_wave_and_admits_a_single_half_open_probe():
    clock = _Clock()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)  # 抖动系数固定为 1.0
    first, wait = gate.acquire(ENDPOINT)
    second, second_wait = gate.acquire(ENDPOINT)
    assert first is not None and second is not None and wait == second_wait == 0.0
    assert gate.finish(first, outcome="failed") == pytest.approx(pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS)
    assert gate.finish(second, outcome="failed") == pytest.approx(pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS), (
        "同一波失败不放大窗口"
    )
    assert gate.acquire(ENDPOINT) == (None, pytest.approx(pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS))
    clock.now += pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    probe, wait = gate.acquire(ENDPOINT)
    assert probe is not None and probe.probe and wait == 0.0
    assert gate.acquire(ENDPOINT) == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    assert gate.finish(probe, outcome="failed") == pytest.approx(2 * pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS)
    clock.now += 2 * pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    probe, wait = gate.acquire(ENDPOINT)
    assert probe is not None and probe.probe and wait == 0.0
    gate.finish(probe, outcome="success")
    first, wait = gate.acquire(ENDPOINT)
    second, second_wait = gate.acquire(ENDPOINT)
    assert first is not None and second is not None and wait == second_wait == 0.0, "成功才关闭"
    gate.finish(first, outcome="success")
    gate.finish(second, outcome="success")
    assert pb.provider_endpoint_key("https://user:secret@API.example.test/v1/chat?x=1") == ENDPOINT


@pytest.fixture
def fast_retry(monkeypatch):
    shared = pb.ProviderBackoff()
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", shared)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda policy=None: (0.01,) * 40)
    monkeypatch.setattr(retry, "provider_transient_total_budget_seconds", lambda policy=None: 0.0)
    monkeypatch.setattr(pb, "PROVIDER_SHARED_BACKOFF_BASE_SECONDS", 0.05)
    monkeypatch.setattr(pb, "PROVIDER_SHARED_BACKOFF_MAX_SECONDS", 0.2)
    monkeypatch.setattr(pb, "PROVIDER_HALF_OPEN_POLL_SECONDS", 0.01)
    return shared


def test_concurrent_retries_go_out_one_probe_at_a_time_during_an_outage(fast_retry):
    recovered = threading.Event()
    lock = threading.Lock()
    in_flight, peak, attempts = [0], [0], []

    def call():
        pb.note_provider_endpoint(ENDPOINT + "/v1/messages")
        with lock:
            in_flight[0] += 1
            peak[0] = max(peak[0], in_flight[0])
            attempts.append(time.monotonic())
        try:
            time.sleep(0.02)
            if not recovered.is_set():
                raise ProviderTransientError("503 overloaded")
            return "ok"
        finally:
            with lock:
                in_flight[0] -= 1

    results, errors = [], []
    start = threading.Barrier(6)

    def worker():
        start.wait(5)
        try:
            results.append(retry.run_with_provider_transient_auto_resume(call))
        except BaseException as exc:  # noqa: BLE001 断言里统一报告
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    time.sleep(0.6)
    with lock:
        peak[0] = 0  # 首发尝试不受闸约束；只看故障期间的重试并发
    time.sleep(0.6)
    with lock:
        outage_peak = peak[0]
    recovered.set()
    for thread in threads:
        thread.join(10)
    assert not errors, errors
    assert results == ["ok"] * 6
    assert outage_peak == 1, f"故障期间的重试应一次只放一个半开探针，实际并发 {outage_peak}"


def test_long_shared_backoff_releases_the_execution_slot_when_gateway_can_requeue(fast_retry, monkeypatch):
    monkeypatch.setattr(pb, "PROVIDER_SHARED_BACKOFF_BASE_SECONDS", 120.0)
    monkeypatch.setattr(pb, "PROVIDER_SHARED_BACKOFF_MAX_SECONDS", 120.0)

    def call():
        pb.note_provider_endpoint(ENDPOINT)
        raise ProviderTransientError("503 overloaded")

    started = time.monotonic()
    with pb.provider_retry_scope(slot_release=True):
        with pytest.raises(ProviderTransientError) as caught:
            retry.run_with_provider_transient_auto_resume(call)
    assert time.monotonic() - started < 5, "让出执行槽不应在槽内睡共享退避"
    assert pb.provider_retry_plan(caught.value).first_failed_at > 0
    assert caught.value.provider_retry_not_before_at >= time.time() + 50
    wrapped = RuntimeError("turn failed")
    wrapped.__cause__ = caught.value
    assert _provider_retry_not_before(wrapped) == caught.value.provider_retry_not_before_at


def test_request_deadline_across_requeues_stops_retrying(fast_retry):
    calls = []

    def call():
        calls.append(1)
        raise AssertionError("截止已到，不得进入 operation")

    with pb.provider_retry_scope(slot_release=False, deadline_wall=time.time() - 1, resumed=True):
        with pytest.raises(pb.ProviderRetryBudgetExpired) as caught:
            retry.run_with_provider_transient_auto_resume(call)
    assert caught.value.error_code == retry.PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
    assert calls == []


def test_requeue_keeps_first_failure_time_and_never_resumes_before_shared_reopen():
    now = time.time()
    fresh = {"id": "req-1", "active_turn_recovery": {"schema_version": "gateway_active_turn_recovery.v1",
                                                     "request_id": "req-1", "cause": "provider_transient_resume",
                                                     "provider_first_failed_at": now - 300}}
    resume = recovery.ProviderTransientResume(resume_count=1, error_code="PROVIDER_UNAVAILABLE",
                                              not_before_at=now + 900)
    payload = recovery._provider_transient_requeued_payload(fresh, "req-1", "attempt-1", resume)
    assert payload["not_before_at"] >= now + 900
    assert payload["active_turn_recovery"]["provider_first_failed_at"] == pytest.approx(now - 300)
    first = recovery._provider_transient_requeued_payload(
        {"id": "req-2"}, "req-2", "attempt-1",
        recovery.ProviderTransientResume(1, "TRANSIENT_ERROR", first_failed_at=now),
    )
    assert first["active_turn_recovery"]["provider_first_failed_at"] >= now


def test_gateway_scope_derives_slot_release_and_request_deadline(tmp_path):
    from inspect import signature
    from types import SimpleNamespace

    agent = SimpleNamespace(config=SimpleNamespace(provider_transient_turn_resume_max_count=3),
                            runtime_guard_policy=None)
    def provider_scope(request):
        # W04 可独立核验，也随 W15 的绑定执行上下文做集成核验。
        if "context" in signature(_provider_retry_scope_for).parameters:
            return _provider_retry_scope_for({
                "agent": agent, "request": request, "request_id": request["id"],
                "request_path": tmp_path / "queue" / "processing" / "req-1.json",
            }, request_eligible=lambda: True)
        return _provider_retry_scope_for(agent, request)

    first = time.time() - 60
    request = {"id": "req-1", "kind": "ask", "active_turn_recovery": {
        "schema_version": "gateway_active_turn_recovery.v1", "request_id": "req-1",
        "cause": "provider_transient_resume", "provider_resume_count": 1, "provider_first_failed_at": first,
    }}
    with provider_scope(request) as scope:
        assert scope.slot_release is True
        budget = retry.provider_transient_total_budget_seconds(None)
        assert scope.deadline_wall == (pytest.approx(first + budget) if budget > 0 else 0.0)
        assert pb.current_provider_retry_scope() is scope
    assert pb.current_provider_retry_scope().slot_release is False
    exhausted = {"id": "req-1", "kind": "ask", "active_turn_recovery": {
        "schema_version": "gateway_active_turn_recovery.v1", "request_id": "req-1",
        "cause": "provider_transient_resume", "provider_resume_count": 3,
    }}
    with provider_scope(exhausted) as scope:
        assert scope.slot_release is False, "续跑用满后不能再让出执行槽"


def test_real_http_attempt_circuit_denies_peer_and_expires_before_send(monkeypatch):
    import io

    clock = _Clock()
    base = clock.now = time.monotonic()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(pb, "time", SimpleNamespace(time=clock, monotonic=clock))
    monkeypatch.setattr(retry, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(retry, "apply_retry_jitter", lambda seconds: seconds)
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _policy: (1.0,))
    monkeypatch.setattr(pb, "PROVIDER_SHARED_BACKOFF_BASE_SECONDS", 45.0)
    sent = []

    def open_once(req, request, **kwargs):
        sent.append((req.full_url, request.backoff_profile))
        raise urllib.error.HTTPError(req.full_url, 503, "test outage", {}, io.BytesIO(b"unavailable"))

    monkeypatch.setattr(http, "_gateway_urlopen", open_once)
    request = http.GatewayRequest(ENDPOINT, "dummy", "/messages", {}, {}, 1, backoff_profile="profile-a")

    with pb.provider_retry_scope(slot_release=True, budget_seconds=90):
        with pytest.raises(ProviderTransientError) as actual:
            retry.run_with_provider_transient_auto_resume(lambda: http.post_json(request))
    plan = pb.provider_retry_plan(actual.value)
    assert plan is not None and plan.logical_call_id and plan.episode_generation == 1
    assert (plan.first_failed_at, plan.deadline_at, plan.not_before_at) == (base, base + 90, base + 45)
    assert len(sent) == 1

    clock.now = base + 1
    with pb.provider_retry_scope(slot_release=True):
        with pytest.raises(pb.ProviderRetryBlocked) as peer:
            retry.run_with_provider_transient_auto_resume(lambda: http.post_json(request))
    peer_plan = pb.provider_retry_plan(peer.value)
    assert peer_plan is not None and peer_plan.logical_call_id != plan.logical_call_id
    assert (peer_plan.first_failed_at, peer_plan.deadline_at, peer_plan.not_before_at) == (0.0, 0.0, base + 45)
    assert len(sent) == 1

    # 新 profile 不消费别人的熔断。当前请求的过期恢复仍禁止物理发送。
    other = http.GatewayRequest(ENDPOINT, "dummy", "/messages", {}, {}, 1, backoff_profile="profile-b")
    with pb.provider_retry_scope(slot_release=True):
        with pytest.raises(ProviderTransientError):
            retry.run_with_provider_transient_auto_resume(lambda: http.post_json(other))
    assert [profile for _, profile in sent] == ["profile-a", "profile-b"]

    clock.now = base + 90
    with pb.provider_retry_scope(slot_release=True, deadline_wall=base + 90, resumed=True, first_failed_wall=base):
        with pytest.raises(pb.ProviderRetryBudgetExpired):
            retry.run_with_provider_transient_auto_resume(lambda: http.post_json(request))
    assert len(sent) == 2


def test_cancelled_waiter_keeps_active_probe_fenced_until_transport_exits(monkeypatch):
    clock = _Clock()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    key = pb.provider_backoff_digest((ENDPOINT, "", ""))
    first, _ = gate.acquire(key)
    gate.finish(first, outcome="failed")
    clock.now += pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS

    physical_entered = threading.Event()
    release_physical = threading.Event()
    from contextvars import copy_context

    with pb.provider_attempt_scope(pb.ProviderRetryScope()):
        def hold_transport():
            with pb.provider_transport_scope():
                pb.note_provider_endpoint(ENDPOINT)
                physical_entered.set()
                assert release_physical.wait(5)

        copied = copy_context()
        worker = threading.Thread(target=copied.run, args=(hold_transport,))
        worker.start()
        assert physical_entered.wait(5)
    try:
        clock.now += 10_000
        assert gate.acquire(key) == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    finally:
        release_physical.set()
        worker.join(5)
    assert not worker.is_alive()
    new_probe, wait = gate.acquire(key)
    assert new_probe is not None and new_probe.probe and wait == 0
    gate.finish(new_probe, outcome="success")


def test_circuit_capacity_never_evicts_live_probe(monkeypatch):
    monkeypatch.setattr(pb, "PROVIDER_BACKOFF_MAX_KEYS_COUNT", 1)
    clock = _Clock()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    first, _ = gate.acquire("held")
    gate.finish(first, outcome="failed")
    clock.now += pb.PROVIDER_SHARED_BACKOFF_BASE_SECONDS
    probe, _ = gate.acquire("held")
    clock.now += 10_000
    assert gate.acquire("other") == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    assert gate.acquire("held") == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    gate.finish(probe, outcome="success")
    other, wait = gate.acquire("other")
    assert other is not None and wait == 0
    gate.finish(other, outcome="success")


def test_origin_normalization_and_profile_digest_hide_credentials():
    assert pb.provider_endpoint_key("https://u:p@[2001:DB8::1]:443/a?q=secret") == "https://[2001:db8::1]"
    route = pb.provider_backoff_route_identity("https://example.test:443/api/?key=secret")
    same = pb.provider_backoff_route_identity("https://EXAMPLE.test/api?key=secret")
    assert route == same and len(route) == 64 and "secret" not in route
    assert pb.provider_backoff_digest((route, "profile-a")) != pb.provider_backoff_digest((route, "profile-b"))


def test_normal_model_scope_keeps_same_wire_distinct_profiles_isolated(tmp_path):
    from dataclasses import replace

    from agent_py_agent.agent.settings.model_scope import prepare_model_dependencies
    from agent_py_agent.tests.test_gateway_request_runtime_errors import _make_agent

    agent, _ = _make_agent(tmp_path)
    source_config = replace(agent.config, model_backend="openai_compatible", model_name="same-model",
                            api_base=ENDPOINT, api_key="test-only")
    left = replace(source_config, config_sources={"model_name": {"source": "owner_model_profile", "profile_id": "a"}})
    right = replace(source_config, config_sources={"model_name": {"source": "owner_model_profile", "profile_id": "b"}})

    def backend(config):
        return dict(prepare_model_dependencies(agent, config).values)["backend"]

    first, second = backend(left), backend(right)
    assert first is not second
    assert first.provider_backoff_profile() != second.provider_backoff_profile()
    assert backend(left) is first


@pytest.mark.parametrize("reference", [None, "shared:deployment-approved", "private-profile"])
def test_factory_shares_effective_inherited_route_but_isolates_owner_profiles(reference):
    from dataclasses import replace

    from agent_py_agent.agent.backends.factory import get_backend
    from agent_py_agent.agent.settings.config import AgentConfig

    sources = {} if reference is None else {"model_name": {"source": "owner_model_profile", "profile_id": reference}}
    config = AgentConfig(model_backend="openai_compatible", model_name="same-model", api_base=ENDPOINT,
                         api_key="test-only", config_sources=sources, my_agent_owner_provider="feishu")

    def identity(owner, **expected):
        scoped = replace(config, my_agent_owner_id=owner, **expected)
        return get_backend(scoped.model_backend, scoped).provider_backoff_profile()

    left = identity("owner-a")
    right = identity("owner-b")
    assert (left == right) == (reference != "private-profile")
    assert left != identity("owner-a", api_key="other-test-key")
    assert left != identity("owner-a", model_custom_headers={"x-provider-route": "other"})


def test_single_retry_plan_rejects_unsettled_input_dependency(monkeypatch):
    failure = ProviderTransientError("synthetic failure")
    effects = []
    monkeypatch.setattr(retry, "provider_transient_retry_delays", lambda _policy: (1.0,))

    def call():
        effects.append("original")
        raise failure

    with pytest.raises(ProviderTransientError) as caught:
        retry.run_with_provider_transient_auto_resume(
            call, callbacks=retry.ProviderTransientRetryCallbacks(retry_guard=lambda: False),
        )
    assert caught.value is failure
    plan = pb.provider_retry_plan(failure)
    assert plan is not None and not plan.eligible
    assert (plan.first_failed_at, plan.deadline_at, plan.not_before_at) == (0.0, 0.0, 0.0)
    assert effects == ["original"]


def test_deadline_after_physical_admission_prevents_send_and_returns_permit(monkeypatch):
    clock = _Clock()
    base = clock.now = time.monotonic()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    monkeypatch.setattr(pb, "SHARED_PROVIDER_BACKOFF", gate)
    monkeypatch.setattr(pb, "time", SimpleNamespace(time=clock, monotonic=clock))
    sends = []

    def physically_send(*args, **kwargs):
        sends.append(args)
        raise AssertionError("超出截止后禁止物理发送")

    monkeypatch.setattr(http, "_gateway_urlopen", physically_send)
    request = http.GatewayRequest(ENDPOINT, "dummy", "/messages", {}, {}, 1, backoff_profile="profile-a")
    with pb.provider_retry_scope(slot_release=True, deadline_wall=base + 1, resumed=True):
        with http.provider_attempt_admission(lambda _event: setattr(clock, "now", base + 1)):
            with pytest.raises(pb.ProviderRetryBudgetExpired):
                retry.run_with_provider_transient_auto_resume(lambda: http.post_json(request))

    assert sends == []
    key = pb.provider_backoff_digest((ENDPOINT, "profile-a", ""))
    replacement, wait = gate.acquire(key, resumed=True)
    assert replacement is not None and replacement.probe and wait == 0
    gate.finish(replacement, outcome="success")


def test_restart_first_durable_retry_is_single_half_open_probe():
    clock = _Clock()
    gate = pb.ProviderBackoff(clock=clock, jitter=lambda: 0.5)
    first, wait = gate.acquire("restored-domain", resumed=True)
    assert first is not None and first.probe and wait == 0
    assert gate.acquire("restored-domain", resumed=True) == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    assert gate.acquire("restored-domain") == (None, pb.PROVIDER_HALF_OPEN_POLL_SECONDS)
    gate.finish(first, outcome="success")
    left, _ = gate.acquire("restored-domain", resumed=True)
    right, _ = gate.acquire("restored-domain", resumed=True)
    assert left is not None and right is not None and not left.probe and not right.probe
    gate.finish(left, outcome="success")
    gate.finish(right, outcome="success")


def test_response_replay_refusal_remains_visible_without_an_exception():
    incomplete = object()
    with pb.provider_retry_scope(slot_release=True) as scope:
        response = retry.run_with_provider_transient_auto_resume(
            lambda: incomplete,
            callbacks=retry.ProviderTransientRetryCallbacks(
                should_retry_result=lambda value: value is incomplete,
                retry_guard=lambda: False,
            ),
        )
        assert response is incomplete
        assert scope.replay_allowed is False
