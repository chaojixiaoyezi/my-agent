"""Two real owner stores, one synthetic published profile, zero external transports."""
from __future__ import annotations

import json
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent import backends, core
from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends.errors import ProviderQuotaExhaustedError, ProviderTransientError
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    FakeDeliveryService,
    background_supply_backoff,
    runtime,
    wake_attempt_tracking,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.shared_model_catalog import set_initial_profile
from agent_py_agent.tests.test_model_profiles import add

_native_submit = background_supply_backoff._submit_provider_work


class FakeProvider:
    name = "synthetic"
    supports_provider_request_options = True

    def __init__(self):
        self.now = 100
        self.failure = "transient"
        self.calls = []
        self.probe_response = None
        self.notices = Counter()
        self.waits = []

    def generate(self, prompt, *, request_options=None, **kwargs):
        probe = bool(getattr(request_options, "is_probe", False))
        self.calls.append((self.now, probe, len(prompt)))
        if probe:
            assert len(prompt) < 40 and 0 < request_options.max_output_tokens <= 32
        if self.failure == "quota":
            raise ProviderQuotaExhaustedError("synthetic", details={"retry_after_seconds": 750})
        if self.failure:
            raise ProviderTransientError("synthetic", status_code=503)
        if probe and self.probe_response is not None:
            return self.probe_response
        return ModelResponse(text="OK", backend=self.name)

    def generate_structured(self, prompt, **kwargs):
        self.generate(prompt, **kwargs)
        return ModelResponse(text=json.dumps(self.result), backend=self.name)

    def notice(self, scheduler, notice):
        owner = scheduler.runtime.agent.home_paths.owner_provider
        self.notices[owner, notice.recovered] += 1
        return "" if owner == "feishu" else "合成任务"


@pytest.fixture
def owners(tmp_path, monkeypatch):
    fake = FakeProvider()
    no_elapsed = NS(monotonic=lambda: 0.0, time=lambda: fake.now)
    monkeypatch.setattr(availability, "time", no_elapsed)
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", lambda callback: callback())
    monkeypatch.setattr(background_supply_backoff, "time", no_elapsed)
    monkeypatch.setattr(wake_attempt_tracking, "time", no_elapsed)
    monkeypatch.setattr(provider_transient_auto_resume, "wait_interruptibly", fake.waits.append)
    monkeypatch.setattr(runtime, "_send_supply_notice", fake.notice)
    owners = []
    for channel, provider, kind, user in (("tui", "local", "main", "main"), ("feishu", "feishu", "user", "ou_case")):
        config = AgentConfig(
            my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_tools=False, enable_plugins=False,
            my_agent_owner_provider=provider, my_agent_owner_kind=kind, my_agent_owner_id=user,
        )
        agent = core.SimpleAgent(config, tmp_path)
        if provider == "local":
            profile, _ = add(agent, model_name="synthetic-model")
            set_initial_profile(agent, profile)
            execute_model_profile_operation(agent, "set_default", {"profile_id": profile})
        store = agent.conversation_store
        rt = BackgroundMainAgentRuntime(agent=agent, store=store, channels=FakeDeliveryService())
        scheduler = BackgroundMainAgentScheduler({"runtime": rt, "store": store})
        thread = store.threads.get_or_create({
            "canonical_user_id": user, "channel": channel, "channel_user_id": user,
            "owner_id": agent.home_paths.owner_id, "channel_conversation_id": "conversation", "now": 1.0,
        })
        store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "subagent_runner_finished", "now": 2.0})
        owners.append(scheduler)
        agent.config.memory_curator_model_profile = profile if provider == "local" else "shared:" + profile
    monkeypatch.setattr(backends, "get_backend", lambda *args, **kw: fake)
    monkeypatch.setattr(core, "get_backend", lambda *args, **kw: fake)
    try:
        yield fake, owners
    finally:
        for scheduler in owners:
            scheduler.runtime.agent.tools.close_mcp_clients()


def test_ten_minutes_per_window(owners, capsys):
    fake, schedulers = owners
    schedulers[0].tick(now=fake.now)
    seed = len(fake.calls)

    def window(start, end):
        cpu = time.process_time()
        calls = len(fake.calls)
        admissions = 0
        for elapsed in range(start, end, 10):
            fake.now = 100 + elapsed
            fake.failure = "transient" if elapsed < 450 else "quota"
            for scheduler in schedulers:
                for tid in scheduler.ready_thread_ids(now=fake.now):
                    admissions += 1
                    scheduler.tick_thread(tid, now=fake.now)
        result = len(fake.calls) - calls, admissions, sum(fake.notices.values())
        with capsys.disabled():
            print("window", start, "seed", seed, "calls/admitted/notices", result,
                  "cpu_ms", round((time.process_time() - cpu) * 1000, 2),
                  "pending", [len(s.store.wakes.pending()) for s in schedulers])
        return result

    first = window(0, 600)
    second = window(600, 1200)
    assert seed == 1 and not fake.waits
    assert first == (4, 0, 2) and second == (0, 0, 2)
    assert [when for when, probe, _ in fake.calls if probe] == [130, 190, 310, 550]
    assert all(len(s.store.wakes.pending()) == 1 for s in schedulers)
    fake.now, fake.failure = 1300, ""
    for scheduler in schedulers:
        scheduler.ready_thread_ids(now=fake.now)
        for tid in scheduler.ready_thread_ids(now=fake.now):
            scheduler.tick_thread(tid, now=fake.now)
    assert all(not s.store.wakes.pending() for s in schedulers)
    assert sum(probe for _, probe, _ in fake.calls) == 5
    assert len(fake.calls) == 8
    assert fake.notices == {("local", False): 1, ("local", True): 1, ("feishu", False): 1}


def _key(scheduler):
    from agent_py_agent.agent.settings.curator_profile import curator_model_config
    from agent_py_agent.agent.settings.model_scope import provider_availability_key

    agent = scheduler.runtime.agent
    return provider_availability_key(agent, curator_model_config(agent, agent.config.memory_curator_model_profile))


def test_quota_first_and_foreground(owners):
    from agent_py_agent.agent.conversation.model_execution_scope import selected_model_scope
    from agent_py_agent.agent.gateway_model_observation import (
        ForegroundSupply,
        ForegroundSupplyUnavailable,
    )
    from agent_py_agent.agent.settings.model_scope import current_model_selection

    fake, (local, feishu) = owners
    fake.failure = "quota"
    local.tick(now=100)
    key = _key(local)
    assert key == _key(feishu) and availability.current(key).deadline == 850
    assert feishu.ready_thread_ids(now=110) == ()
    for scheduler in (local, feishu):
        pending, = scheduler.store.wakes.pending()
        agent = scheduler.runtime.agent
        with selected_model_scope(agent, thread_id=pending.thread_id):
            turn = ForegroundSupply(NS(agent=agent, request={}), current_model_selection(agent), "tui")
            with pytest.raises(ForegroundSupplyUnavailable, match="额度"):
                turn.before_probe(agent)
        assert not scheduler.tick_thread(pending.thread_id, now=849)
        assert scheduler.store.wakes.pending() == [pending]
    assert len(fake.calls) == 1 and not fake.waits
    fake.now, fake.failure = 850, ""
    local.ready_thread_ids(now=850)
    assert availability.current(key) is None
    assert len(fake.calls) == 2 and fake.calls[-1][1]


@pytest.mark.parametrize("hint,channel", [(750, "feishu"), (None, "tui")])
def test_foreground_input_after_quota_reset_tries_route(owners, monkeypatch, hint, channel):
    from agent_py_agent.agent.conversation.model_execution_scope import selected_model_scope
    from agent_py_agent.agent.gateway_model_observation import (
        ForegroundSupplyUnavailable,
        foreground_supply,
    )

    fake, (local, feishu) = owners
    scheduler = feishu if channel == "feishu" else local
    agent = scheduler.runtime.agent
    tid = scheduler.store.wakes.pending()[0].thread_id
    key = _key(scheduler)
    err = ProviderQuotaExhaustedError("synthetic", details={"retry_after_seconds": hint})
    availability.record_failure(key, "quota", err, fake.now)
    deadline = fake.now + (hint or 3600)
    queue = []
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", queue.append)

    def ask():
        with selected_model_scope(agent, thread_id=tid):
            observer = NS(context=NS(agent=agent, request={"kind": "ask"}, request_id="ask"), adoption=None)
            turn = foreground_supply(observer, NS(thread_id=tid, scope=NS(channel=channel)))
            assert turn is not None
            turn.before_probe(agent)

    fake.now = deadline - 1
    with pytest.raises(ForegroundSupplyUnavailable, match="额度已用完"):
        ask()
    assert availability.current(key) and not queue and not fake.calls
    # No scheduler visit yet: once the reset has passed the input itself is the one honest try.
    fake.now, fake.failure = deadline, ""
    ask()
    assert availability.current(key) is None and not queue and not fake.calls
    assert background_supply_backoff.curator_available(local.runtime.agent)


def test_user_input_and_profile_change(owners):
    from agent_py_agent.agent.conversation.model_execution_scope import selected_model_scope
    from agent_py_agent.agent.gateway_model_observation import ForegroundSupply
    from agent_py_agent.agent.settings.model_scope import current_model_selection

    fake, (local, feishu) = owners
    local.tick(now=100)
    key = _key(local)
    assert availability.current(key)
    other = feishu.runtime.agent
    private, _ = add(other, model_name="synthetic-model")
    tid = feishu.store.wakes.pending()[0].thread_id
    execute_model_profile_operation(other, "select", {"profile_id": private}, thread_id=tid)
    assert feishu.ready_thread_ids(now=101) == (tid,)
    assert availability.current(key)
    agent = local.runtime.agent
    with selected_model_scope(agent, thread_id=local.store.wakes.pending()[0].thread_id):
        turn = ForegroundSupply(NS(agent=agent, request={}), current_model_selection(agent), "tui")
        turn.before_probe(agent)
        assert not turn.since
    assert availability.current(key) is None
    assert len(fake.calls) == 1 and not fake.waits


def test_curator_quota_stops_work_before_claim_and_replays(owners, tmp_path):
    from agent_py_agent.agent.memory_store.curator import MemoryCuratorService
    from agent_py_agent.cli.gateway_loops import _curator_run_allowed
    from agent_py_agent.tests.test_memory_curator_v2 import _conversation, _service, _valid_output

    fake, (local, feishu) = owners
    local_agent = local.runtime.agent
    store, thread, msg = _conversation(tmp_path / "curator")
    fake.result = _valid_output(thread.thread_id, msg.message_id, msg.content)
    fake.failure = "quota"
    source = _service(tmp_path / "curator", fake, store, timezone_name="UTC")
    live = local_agent.memory_curator.dependencies
    curator = MemoryCuratorService(config=replace(source.config, max_retries=3), dependencies=replace(
        source.dependencies, model_router=live.model_router, provider_ready=live.provider_ready,
    ))
    result = curator.run(reason="admin")
    assert result.status == "failed" and len(fake.calls) == 1
    window = availability.current(_key(feishu))
    assert window and window.kind == "quota"
    fake.now = window.deadline - 1
    supervisor = NS(_curator_has_pending_reason=lambda agent: True, _curator_quota_available=lambda: True)
    assert not _curator_run_allowed(supervisor, feishu.runtime.agent)
    assert feishu.ready_thread_ids(now=fake.now) == ()
    before = curator.state_store.load().to_dict()
    assert curator.run_if_due(now=datetime.fromtimestamp(fake.now, timezone.utc)).status == "not_due"
    assert curator.run(reason="admin").status == "not_due"
    assert len(fake.calls) == 1 and curator.state_store.load().to_dict() == before
    fake.now, fake.failure = window.deadline, ""
    assert not _curator_run_allowed(supervisor, feishu.runtime.agent)
    assert _curator_run_allowed(supervisor, feishu.runtime.agent)
    assert fake.calls[-1][1] and len(fake.calls) == 2
    replay = curator.run(reason="admin")
    assert replay.status == "succeeded" and replay.processed_messages == 1


def test_probe_claim_coalesces_late_results_and_caps(monkeypatch):
    from collections import OrderedDict

    monkeypatch.setattr(availability, "_windows", OrderedDict())
    monkeypatch.setattr(availability, "time", NS(monotonic=lambda: 0.0))
    err = ProviderTransientError("synthetic", status_code=503)
    key = "test"
    queue = []
    availability.record_failure(key, "unavailable", err, 100)
    for i in range(128):
        availability.check(key, 130, lambda: True, queue.append)
    assert len(queue) == 1
    assert availability.user_input(key, 130) is None and availability.current(key) is None
    newer = availability.record_failure(key, "quota", ProviderQuotaExhaustedError("synthetic"), 131)
    queue.pop()()
    assert availability.current(key) is newer and newer.deadline == 3731
    for i in range(12):
        due = availability.current(key).deadline
        availability.check(key, due, lambda: (_ for _ in ()).throw(err), queue.append)
        queue.pop()()
    assert availability.current(key).delay == 1800
    for i in range(availability._MAX_ROUTES + 100):
        availability.record_failure(str(i), "unavailable", err, 100)
    assert len(availability._windows) == availability._MAX_ROUTES


def test_identity_bound_to_authorized_profile_and_credential(owners):
    from agent_py_agent.agent.settings.curator_profile import curator_model_config
    from agent_py_agent.agent.settings.model_scope import provider_availability_key

    _, (local, feishu) = owners
    agent = feishu.runtime.agent
    key = _key(local)
    config = curator_model_config(agent, agent.config.memory_curator_model_profile)
    assert key == provider_availability_key(agent, config)
    assert key != provider_availability_key(agent, replace(config, api_key="synthetic-rotation"))
    assert key != provider_availability_key(agent, replace(config, model_name="different"))
    assert key != provider_availability_key(agent, replace(config, api_base="https://other.invalid"))
    assert not provider_availability_key(agent, replace(config, config_sources={}))
    assert len(key) == 64 and "synthetic" not in key


def test_native_probe_worker_uses_original_ledger(owners, monkeypatch):
    from agent_py_agent.agent.agent_core.model.call_runtime import model_call_ledger

    fake, (local, other) = owners
    local.tick(now=100)
    assert other.ready_thread_ids(now=110) == ()
    key = _key(local)
    fake.now, fake.failure = 130, ""
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", _native_submit)
    assert not local.ready_thread_ids(now=fake.now)
    deadline = time.monotonic() + 8
    while availability.current(key) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert availability.current(key) is None
    assert len(fake.calls) == 2 and fake.calls[-1][1]
    records = model_call_ledger(local.runtime.agent).records()
    probes = [record for record in records if record.metadata.get("purpose") == "probe:availability"]
    assert len(probes) == 1 and probes[0].is_probe
    assert local.ready_thread_ids(now=131) and other.ready_thread_ids(now=131)


def test_length_probe_requires_native_terminal_and_measured_generation(owners):
    from agent_py_agent.agent.backends.response_completion import incomplete_response_fields

    fake, (local, other) = owners
    local.tick(now=100)
    key = _key(local)
    assert other.ready_thread_ids(now=110) == ()
    fake.failure = ""
    length = ModelResponse(text="", backend=fake.name, usage={"completion_tokens": 16},
                           **incomplete_response_fields("length"))
    for response in (
        replace(length, usage={}), replace(length, usage={"output_tokens": 0}),
        replace(length, runtime_source=""), replace(length, runtime_status="error"),
        replace(length, runtime_reason="MODEL_STREAM_INCOMPLETE"), replace(length, stop_reason=""),
        replace(length, truncated_tool_names=["synthetic"]), replace(length, tool_use_blocks=[{}]),
        replace(length, tool_protocol_violations=[{}]),
    ):
        fake.now, fake.probe_response = availability.current(key).deadline, response
        assert local.ready_thread_ids(now=fake.now) == ()
        assert availability.current(key) and local.store.wakes.pending()
    fake.now, fake.probe_response = availability.current(key).deadline, length
    local.ready_thread_ids(now=fake.now)
    assert availability.current(key) is None
    assert local.ready_thread_ids(now=fake.now) and other.ready_thread_ids(now=fake.now)
    assert local.store.wakes.pending() and other.store.wakes.pending()
    assert fake.notices["local", True] == 0 and len(fake.calls) == 11


def test_structured_quota_hints_and_local_pressure():
    from io import BytesIO
    from urllib.error import HTTPError

    from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error
    from agent_py_agent.agent.llm_scale.concurrency import ConcurrencyTimeout

    quota = _runtime_http_error(HTTPError(
        "https://synthetic.invalid", 429, "synthetic", {"Retry-After": "900"},
        BytesIO(b'{"error":{"code":"insufficient_quota"}}'),
    ))
    assert isinstance(quota, ProviderQuotaExhaustedError)
    assert availability.record_failure("quota-header", "quota", quota, 100).deadline == 1000
    quota = ProviderQuotaExhaustedError("synthetic", details={"provider_error": {"error": {"reset_at": 7200}}})
    assert availability.record_failure("quota-epoch", "quota", quota, 100).deadline == 7200
    busy = ProviderTransientError("synthetic")
    busy.__cause__ = ConcurrencyTimeout()
    assert not availability.failure_kind(busy)
    assert not background_supply_backoff.is_supply_outage(busy)


def test_failed_quota_notice_not_retried_across_owner_reopen(owners):
    fake, (local, other) = owners
    fake.failure = "quota"
    local.tick(now=100)
    assert other.ready_thread_ids(now=110) == ()
    assert fake.notices["feishu", False] == 1
    reopened = BackgroundMainAgentScheduler({"runtime": other.runtime, "store": other.store})
    assert reopened.ready_thread_ids(now=120) == ()
    assert reopened.ready_thread_ids(now=130) == ()
    assert reopened.ready_thread_ids(now=190) == ()
    assert fake.notices["feishu", False] == 1
    assert reopened.store.wakes.pending()


def test_simultaneous_failures_log_one_transition_and_restore_no_notice(owners, capsys):
    fake, (local, _) = owners
    key = _key(local)
    error = ProviderTransientError("synthetic", status_code=503)
    error.supply_provider_key = key
    error.supply_route_key = "synthetic"
    for _ in range(16):
        assert background_supply_backoff._absorb_provider_supply_failure(
            local._supply_backoff, "thread", 100, error, "", lambda notice: fake.notice(local, notice),
        )
    assert capsys.readouterr().out.count("provider_route_backoff") == 1
    assert not fake.notices and availability.current(key).deadline == 130


def test_no_probe_for_stale_authority(owners, monkeypatch):
    from agent_py_agent.agent.settings.shared_model_catalog import set_shared_profile

    fake, (local, other) = owners
    local.tick(now=100)
    assert other.ready_thread_ids(now=110) == ()
    queue = []
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", queue.append)
    assert not other.ready_thread_ids(now=130) and len(queue) == 1
    key = _key(local)
    agent = local.runtime.agent
    set_shared_profile(agent, agent.config.memory_curator_model_profile, False)
    queue.pop()()
    assert len(fake.calls) == 1 and availability.current(key)
    assert not availability.current(key).probing
    assert other.ready_thread_ids(now=131)
