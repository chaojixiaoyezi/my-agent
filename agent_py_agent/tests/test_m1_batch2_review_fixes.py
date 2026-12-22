"""Regression tests for the three P1 findings of review gm-m1-batch2 (afa22bff3..e1dbe1312).

1. A paged wake-queue receipt keeps the earliest consumed backoff and the schedule stamp, so a Feishu owner
   wakes on time like local/main.
2. A user's new foreground input (TUI and Feishu) tries the route again after a transient window or a passed
   quota reset, instead of being rejected with zero attempts.
3. A provider window never writes a durable curator denial; recovered urgent work waits at most one day-end visit.

Synthetic owners, temporary homes and a loopback provider only.
"""
from __future__ import annotations

import json
import time
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import backends, core
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.backends import ModelResponse, gateway_helpers
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends.errors import ProviderQuotaExhaustedError, ProviderTransientError
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
    FakeDeliveryService,
    background_supply_backoff,
    wake_attempt_tracking,
)
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.wake_poison import WAKE_VERDICT_FAILURE, WakeAttemptVerdict
from agent_py_agent.agent.gateway_parts import request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.settings.shared_model_catalog import (
    set_initial_profile,
    set_shared_profile,
)
from agent_py_agent.cli import gateway_loops
from agent_py_agent.tests.test_b3_rework_provider_capability import _Provider, _response, _serve
from agent_py_agent.tests.test_memory_curator_v2 import _valid_output
from agent_py_agent.tests.test_model_profiles import add

FAILED = WakeAttemptVerdict(WAKE_VERDICT_FAILURE, "error:SYNTHETIC_DELIVERY_FAILED")


def _store(home):
    store = ConversationStore(home / "conversations")
    store.threads.write(ConversationThread(thread_id="thread-a", canonical_user_id="u"))
    return store


def test_wake_backed_off_on_an_earlier_page_seeds_feishu_when_due_like_local_main(tmp_path, monkeypatch):
    now = [1_700_000_000.0]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])
    # Pin the page boundary: a loaded host must not slice page 1 on time instead.
    monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 5000)
    owners_dir = tmp_path / "owners"
    homes = {"local": owners_dir / "local" / "main",
             "feishu": owners_dir / "providers" / "feishu" / "users" / "ou_paged_case"}
    stores, early = {}, {}
    for label, home in homes.items():
        home.mkdir(parents=True)
        store = stores[label] = _store(home)
        signals = {}
        for index in range(35):
            signal = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "subagent_runner_finished",
                                               "summary": f"synthetic-{index}", "now": now[0]})
            signals[f"{signal.wake_signal_id}.json"] = signal
        # 35 wakes + 35 lock sidecars span two 64-entry pages.
        names, _cursor, eof = discovery.directory_page(home, ("conversations", "wake_queue", "urgent"), {}, 64,
                                                       require_dir_fd=False)
        assert not eof
        first = next(name for name in names if name.endswith(".json"))
        early[label] = store.wakes.attempts.record(signals[first], FAILED, now=now[0]).state.next_attempt_at
        later = []
        for name, signal in signals.items():
            if name != first:
                for _ in range(3):
                    due = store.wakes.attempts.record(signal, FAILED, now=now[0]).state.next_attempt_at
                later.append(due)
        assert early[label] < min(later)
    assert early["local"] == early["feishu"]
    due = early["feishu"]

    now[0] += 1.0
    schedule = (False, False, None)
    for _ in range(8):
        schedule = discovery.owner_wake_schedule(homes["local"], "local/main", stores["local"].storage.root)
        if schedule[0]:
            break
    assert schedule == (True, False, due)
    # Feishu consumes page 1 (the early wake is still backed off) and keeps its due time in the receipt.
    assert [owner.owner_id for owner in discovery.discover_wake_pending_owner_page(owners_dir).hard_owners] == []

    now[0] = due
    assert discovery.owner_wake_schedule(homes["local"], "local/main", stores["local"].storage.root,
                                         advance=False) == (True, True, None)
    seeded = discovery.discover_wake_pending_owner_page(owners_dir).hard_owners
    assert [owner.owner_id for owner in seeded] == ["ou_paged_case"]


@pytest.mark.parametrize("parts", [("local", "main"), ("providers", "feishu", "users", "ou_same_gen")],
                         ids=["local-main", "feishu"])
def test_new_wake_in_same_directory_generation_is_not_hidden_by_cached_tail(tmp_path, monkeypatch, parts):
    now = [1_700_150_000.0]
    monkeypatch.setattr(discovery.time, "time", lambda: now[0])
    # A loaded host must not cut the three-entry rescan short on time.
    monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 5000)
    home = tmp_path.joinpath("owners", *parts)
    home.mkdir(parents=True)
    owner_id = discovery._pending_owner_id(home)
    store = _store(home)
    w_due = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "subagent_runner_finished",
                                      "now": now[0]})
    w_backoff = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "subagent_runner_finished",
                                          "now": now[0]})
    store.wakes.attempts.record(w_backoff, FAILED, now=now[0])
    page = discovery.directory_page
    due_name = f"{w_due.wake_signal_id}.json"

    def due_first(owner_home, source, *args, **kwargs):
        names, cursor, eof = page(owner_home, source, *args, **kwargs)
        return sorted(names, key=lambda name: name != due_name), cursor, eof

    monkeypatch.setattr(discovery, "directory_page", due_first)
    root = store.storage.root
    # The positive probe keeps the backed-off tail and the witness in the receipt.
    assert discovery._has_pending_wake_signal(root, owner_home=home) is True
    assert discovery.owner_wake_schedule(home, owner_id, root)[:2] == (True, True)

    # Coarse-tick filesystem: the directory metadata does not change for the next two writes.
    urgent = store.storage.wake_queue_dir / "urgent"
    frozen = discovery._pending_source_stamp(urgent)
    source_stamp = discovery._pending_source_stamp
    monkeypatch.setattr(discovery, "_pending_source_stamp",
                        lambda directory: list(frozen) if directory == urgent else source_stamp(directory))
    store.wakes.attempts.record(w_due, FAILED, now=now[0])
    w_new = store.wakes.raise_signal({"thread_id": "thread-a", "reason": "agent_event", "now": now[0]})
    assert store.wakes.pending_one(w_new.wake_signal_id) is not None
    assert discovery.owner_wake_schedule(home, owner_id, root, advance=False) == (False, False, None)
    assert discovery.owner_wake_schedule(home, owner_id, root)[:2] == (True, True)
    assert discovery._has_pending_wake_signal(root, owner_home=home) is True


class _SwitchableProvider(_Provider):
    def __init__(self):
        super().__init__()
        self.status = 503
        self.calls = []

    def reply(self, path, payload):
        self.calls.append(str(payload.get("model") or ""))
        if self.status != 200:
            return self.status, {"error": {"message": "synthetic-upstream-down", "code": "503"}}
        if any(tool.get("function", {}).get("name") == "my_agent_capability_probe"
               for tool in payload.get("tools", ())):
            return super().reply(path, payload)
        self.business.append(payload)
        return 200, _response(False, "", {}, len(self.business))


def _agent(tmp_path, **owner):
    return core.SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                        enable_tools=False, stream_enabled=False, **owner), tmp_path)


@pytest.mark.parametrize("channel,window", [("chat", "expired"), ("feishu", "expired"),
                                            ("chat", "quota_reset"), ("feishu", "active")])
def test_new_foreground_input_tries_the_recovered_route(tmp_path, monkeypatch, channel, window):
    monkeypatch.setattr(gateway_helpers, "_request_retry_schedule", lambda _request: ())
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays", lambda _policy: ())
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setattr(availability, "_windows", availability.OrderedDict())
    probes = []
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", probes.append)
    local = _agent(tmp_path)
    feishu = _agent(tmp_path, my_agent_owner_provider="feishu", my_agent_owner_kind="user",
                    my_agent_owner_id="ou_fg_user")
    try:
        with ExitStack() as stack:
            server = _SwitchableProvider()
            endpoint = stack.enter_context(_serve(server))
            profile, _ = add(local, model_name="recovered-primary", api_base=endpoint,
                             model_backend="openai_compatible", model_context_window_tokens=250_000)
            set_shared_profile(local, profile, True)
            set_initial_profile(local, profile)
            execute_model_profile_operation(local, "set_default", {"profile_id": profile})
            # One background 503 opens the shared transient window (local/main wake, t=100).
            store = local.conversation_store
            scheduler = BackgroundMainAgentScheduler({"runtime": BackgroundMainAgentRuntime(
                agent=local, store=store, channels=FakeDeliveryService()), "store": store})
            thread = store.threads.get_or_create({
                "canonical_user_id": "local-agent", "channel": "tui", "channel_user_id": "local-agent",
                "owner_id": local.home_paths.owner_id, "channel_conversation_id": "bg", "now": 1.0})
            store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "subagent_runner_finished",
                                      "now": 2.0})
            scheduler.tick(now=100.0)
            assert len(server.calls) == 1
            (key, row), = availability._windows.items()
            if window == "active":
                availability._windows[key] = replace(row, deadline=time.time() + 600)
            elif window == "quota_reset":
                availability._windows[key] = replace(row, kind="quota", deadline=time.time() - 1)
            server.status = 200
            probes.clear()  # outage notices only; no probe may be claimed below

            agent = feishu if channel == "feishu" else local
            user = "ou_fg_user" if channel == "feishu" else "local-agent"
            paths = gateway_paths(agent)
            for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses):
                folder.mkdir(parents=True, exist_ok=True)
            request = {
                "id": f"fg-{channel}", "kind": "ask", "prompt": "你好，请确认当前状态。", "user_id": user,
                "status": "processing", "turn_phase": "open", "execution_attempt_id": "attempt-1",
                "metadata": {"channel": channel, "channel_chat_type": "p2p", "user_id": user},
                "conversation": {"canonical_user_id": user, "channel": channel,
                                 "channel_conversation_id": "fg-conv", "channel_user_id": user},
            }
            path = paths.processing / f"{request['id']}.json"
            path.write_text(json.dumps(request), encoding="utf-8")
            thread_id = request_context.preflight_gateway_conversation(request_context.GatewayConversationLoadRequest(
                agent, request, request["id"], request["prompt"])).thread_id
            selected = f"shared:{profile}" if channel == "feishu" else profile
            execute_model_profile_operation(agent, "select", {"profile_id": selected}, thread_id=thread_id)

            before = len(server.calls)
            response = request_execution._handle_gateway_request(agent, path)
            assert len(server.calls) > before
            assert response.get("runtime_source") != "foreground_supply"
            assert "这条消息还没处理" not in str(response.get("response"))
            assert not availability.outages_pending() and not probes
    finally:
        local.tools.close_mcp_clients()
        feishu.tools.close_mcp_clients()


def test_quota_window_still_holds_foreground_input_until_its_reset(monkeypatch):
    monkeypatch.setattr(availability, "_windows", availability.OrderedDict())
    window = availability.record_failure("route", "quota", ProviderQuotaExhaustedError("synthetic"), 100.0)
    assert availability.user_input("route", 100.0 + window.delay - 1) is window
    assert availability.current("route") is window
    assert availability.user_input("route", 100.0 + window.delay) is None
    assert not availability.outages_pending()


class _CuratorBackend:
    name = "synthetic"
    supports_provider_request_options = True

    def __init__(self):
        # Near the real clock: the curator's own first-enable window is computed from the real date.
        self.now = time.time()
        self.failing = True
        self.calls = []
        self.result = {}

    def generate(self, prompt, *, request_options=None, **kwargs):
        self.calls.append((self.now, bool(getattr(request_options, "is_probe", False))))
        if self.failing:
            raise ProviderTransientError("synthetic", status_code=503)
        return ModelResponse(text="OK", backend=self.name)

    def generate_structured(self, prompt, **kwargs):
        self.generate(prompt, **kwargs)
        return ModelResponse(text=json.dumps(self.result), backend=self.name)


def _curator_note(agent, owner, channel, now):
    store = agent.conversation_store
    thread = store.threads.get_or_create({
        "canonical_user_id": owner, "channel": channel, "channel_user_id": owner,
        "owner_id": agent.home_paths.owner_id, "channel_conversation_id": "c1", "now": now - 20})
    message = store.messages.append({"thread_id": thread.thread_id, "role": "user",
                                     "content": "记住：部署前必须先跑只读冒烟检查。", "created_at": now - 10})
    agent.memory_curator.state_store.request("pre_compact")
    return thread, message


def test_transient_window_never_freezes_urgent_curator_work(tmp_path, monkeypatch):
    fake = _CuratorBackend()
    clock = SimpleNamespace(monotonic=lambda: 0.0, time=lambda: fake.now)
    monkeypatch.setattr(availability, "_windows", availability.OrderedDict())
    monkeypatch.setattr(availability, "time", clock)
    monkeypatch.setattr(background_supply_backoff, "time", clock)
    monkeypatch.setattr(wake_attempt_tracking, "time", clock)
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", lambda callback: callback())
    monkeypatch.setattr(gateway_loops.time, "time", lambda: fake.now)
    monkeypatch.setattr(provider_transient_auto_resume, "wait_interruptibly", lambda _seconds: None)
    local = core.SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                         enable_tools=False, enable_plugins=False), tmp_path)
    feishu = core.SimpleAgent(AgentConfig(
        my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_tools=False, enable_plugins=False,
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id="ou_cur_case"), tmp_path)
    try:
        profile, _ = add(local, model_name="curator-shared-model")
        set_initial_profile(local, profile)
        execute_model_profile_operation(local, "set_default", {"profile_id": profile})
        local.config.memory_curator_model_profile = profile
        feishu.config.memory_curator_model_profile = f"shared:{profile}"
        monkeypatch.setattr(backends, "get_backend", lambda *a, **k: fake)
        monkeypatch.setattr(core, "get_backend", lambda *a, **k: fake)
        feishu_note = _curator_note(feishu, "ou_cur_case", "feishu", fake.now)
        local_note = _curator_note(local, "main", "tui", fake.now)

        # A local/main background wake hits one 503: a 30 s shared window opens.
        store = local.conversation_store
        scheduler = BackgroundMainAgentScheduler({"runtime": BackgroundMainAgentRuntime(
            agent=local, store=store, channels=FakeDeliveryService()), "store": store})
        wake_thread = store.threads.get_or_create({
            "canonical_user_id": "main", "channel": "tui", "channel_user_id": "main",
            "owner_id": local.home_paths.owner_id, "channel_conversation_id": "c0", "now": fake.now - 20})
        store.wakes.raise_signal({"thread_id": wake_thread.thread_id, "reason": "subagent_runner_finished",
                                  "now": fake.now - 5})
        scheduler.tick(now=fake.now)
        assert len(fake.calls) == 1 and availability.outages_pending()

        deferred = []
        supervisor = SimpleNamespace(
            _shutdown_control=None, _curator_inflight={}, _base_agent=local,
            _registry=SimpleNamespace(defer_curator=lambda *args: deferred.append(args)),
            _curator_quota_available=lambda: True, _curator_quota_record_consumed=lambda: None)
        for name in ("_curator_has_pending_reason", "_run_memory_curator", "_safe_run_curator"):
            method = getattr(gateway_loops._BackgroundMainSupervisor, name)
            setattr(supervisor, name, lambda agent, *rest, _method=method: _method(supervisor, agent, *rest))

        # Inside the window both owners skip the model, write no durable denial and wait in memory only.
        fake.now += 5.0
        for agent, label in ((feishu, "feishu/user/ou_cur_case"), (local, "local/main")):
            assert gateway_loops._curator_candidate_is_admitted(supervisor, agent, is_soft=True, pool=None)
            result = supervisor._safe_run_curator(agent, label)
            state = agent.memory_curator.state_store.load()
            assert not state.dispatch_retry and state.pending_reasons == ["pre_compact"]
            assert gateway_loops._curator_run_allowed(supervisor, agent) is None
            gateway_loops._record_quiet_curator(supervisor, agent, ("owner", "ticket"), result)
        assert [args[:2] for args in deferred] == [("owner", "ticket")] * 2
        assert len(fake.calls) == 1

        # The shared probe releases both owners without a durable retry.
        fake.now += 25.0
        fake.failing = False
        scheduler.ready_thread_ids(now=fake.now)
        assert not availability.outages_pending()
        fake.now += 30.0
        for agent, label, (thread, message) in ((feishu, "feishu/user/ou_cur_case", feishu_note),
                                               (local, "local/main", local_note)):
            fake.result = _valid_output(thread.thread_id, message.message_id, message.content)
            curator = agent.memory_curator
            assert supervisor._curator_has_pending_reason(agent)
            assert discovery.curator_work_is_due(agent.home_paths.owner_home_dir, curator.state_store.load(),
                                                 curator_config=curator._effective_config())
            result = supervisor._safe_run_curator(agent, label)
            if result.reason == "daily_finalize":
                # One day-end turn may precede pre_compact; it must not consume the request or defer it.
                state = curator.state_store.load()
                assert result.status == "succeeded" and state.pending_reasons == ["pre_compact"] and not state.dispatch_retry
                gateway_loops._record_quiet_curator(supervisor, agent, ("owner", "ticket"), result)
                assert len(deferred) == 2
                assert supervisor._curator_has_pending_reason(agent)
                result = supervisor._safe_run_curator(agent, label)  # no clock advance
            assert (result.status, result.reason) == ("succeeded", "pre_compact")
            state = curator.state_store.load()
            assert state.per_thread_cursors[thread.thread_id] == message.message_id
            assert state.processed_count == 1 and not state.pending_reasons and not state.dispatch_retry
    finally:
        local.tools.close_mcp_clients()
        feishu.tools.close_mcp_clients()
