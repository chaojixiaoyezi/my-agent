"""回环慢首包与后台压缩：合成 owner、真实 HTTP/SSE、真实会话提交和故障窗口。"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS

import pytest

from agent_py_agent.agent.agent_core import provider_transient_auto_resume
from agent_py_agent.agent.agent_core.model.call_runtime import model_call_ledger
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends.errors import ProviderTransientError
from agent_py_agent.agent.backends.keepalive_transport import keepalive_route, main_connection_pool
from agent_py_agent.agent.backends.request_scope import (
    provider_request_budget,
    provider_request_timeout,
)
from agent_py_agent.agent.conversation import auxiliary_model_call as auxiliary
from agent_py_agent.agent.conversation import background_supply_backoff as supply
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_model_observation import (
    ForegroundSupply,
    ForegroundSupplyUnavailable,
)
from agent_py_agent.agent.gateway_parts.compact_operations import maybe_auto_compact_idle_session
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.defaults import DEFAULT_MODEL_HTTP_MAX_IDLE_CONNECTION_COUNT
from agent_py_agent.agent.settings.model_profiles import (
    execute_model_profile_operation,
    selected_model_config,
)
from agent_py_agent.agent.settings.model_scope import provider_availability_key
from agent_py_agent.tests.test_model_profiles import add
from agent_py_agent.tests.test_provider_down_idle import owners  # noqa: F401


@contextmanager
def _provider():
    fake = NS(status=200, headers=0, event=0, clients=[], probes=[])

    class Server(ThreadingHTTPServer):
        daemon_threads = False

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 15

        def do_POST(self):  # noqa: N802
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert self.path == "/v1/chat/completions" and payload["stream"]
            fake.clients.append(self.client_address[1])
            fake.probes.append(payload["max_tokens"] == 16)
            if fake.status != 200:
                data = b'{"error":{"message":"synthetic","type":"unavailable"}}'
            else:
                delta = {"content": "资料已核对，待确认下一步。"}
                event = {"choices": [{"index": 0, "delta": delta, "finish_reason": "stop"}]}
                data = ("data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n").encode()
            # 等待发生在服务端读完请求之后，不把慢响应或首个 SSE 事件伪称为 TLS。
            time.sleep(fake.headers)
            try:
                self.send_response(fake.status)
                self.send_header("Content-Type", "text/event-stream" if fake.status == 200 else "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                time.sleep(fake.event)
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

        def log_message(self, *_args):
            pass

    with Server(("127.0.0.1", 0), Handler) as server:
        fake.url = f"http://127.0.0.1:{server.server_port}/v1"
        fake.port = server.server_port
        worker = threading.Thread(target=server.serve_forever, args=(0.025,))
        worker.start()
        try:
            yield fake
        finally:
            main_connection_pool(DEFAULT_MODEL_HTTP_MAX_IDLE_CONNECTION_COUNT).drop_idle(keepalive_route(fake.url))
            server.shutdown()
            worker.join(timeout=5)
            assert not worker.is_alive()
    assert server.fileno() == -1


@contextmanager
def _seat(root, endpoint, *, index=0):
    user = f"ou_offline_{index}"
    agent = SimpleAgent(AgentConfig(
        my_agent_home=str(root / "home"), model_backend="echo", enable_tools=False,
        enable_plugins=False, enable_self_learning=False, prompt_files=[], max_tokens=1024,
        stream_enabled=True, memory_compact_idle_trigger_percent=5,
        my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=user,
    ), root)
    try:
        profile, _ = add(agent, model_backend="openai_compatible", model_name="synthetic-stream",
                         api_base=endpoint, api_key="synthetic", model_context_window_tokens=100_000)
        store = agent.conversation_store
        row = store.threads.get_or_create({
            "canonical_user_id": user, "channel": "feishu", "channel_user_id": user,
            "owner_id": agent.home_paths.owner_id, "channel_conversation_id": "offline", "now": 1.0,
        })
        result = execute_model_profile_operation(agent, "select", {"profile_id": profile}, thread_id=row.thread_id)
        assert result["ok"]
        for i in range(12):
            for role in ("user", "assistant"):
                store.messages.append({"thread_id": row.thread_id, "role": role,
                                       "content": f"{i}：" + "核对证据段落。" * 130})
        row = store.threads.record_user_activity(row.thread_id, now=10.0)
        resolve = partial(selected_model_config, agent, profile_id=profile)
        key = provider_availability_key(agent, resolve())
        assert key
        yield NS(agent=agent, key=key, resolve=resolve, row=row, store=store,
                 read=partial(store.threads.require, row.thread_id),
                 compact=partial(maybe_auto_compact_idle_session, agent, store, row))
    finally:
        agent.tools.close_mcp_clients()


@pytest.fixture
def isolated(monkeypatch):
    monkeypatch.setattr(availability, "_windows", OrderedDict())
    monkeypatch.setattr(availability, "_inflight", {})
    monkeypatch.setattr(supply, "_submit_provider_work", lambda run: run())


@pytest.mark.parametrize("event", [0.0, 3.4])
def test_slow_probe_reopens_compaction_on_the_same_socket(tmp_path, isolated, capsys, event):
    with _provider() as fake, _seat(tmp_path, fake.url) as seat:
        fake.headers, fake.event = 5.2, event
        now = 10_000
        window = availability.record_failure(seat.key, "unavailable", ProviderTransientError("synthetic"), now)
        backoff = supply.ProviderSupplyBackoff(agent=seat.agent)
        start = time.monotonic()
        assert not backoff.should_attempt(seat.row.thread_id, window.deadline)
        elapsed = time.monotonic() - start
        ready = backoff.should_attempt(seat.row.thread_id, window.deadline + elapsed + 1)
        with capsys.disabled():
            print("probe", fake.port, event, round(elapsed, 3), "ready", ready)
        assert ready and availability.current(seat.key) is None and fake.probes == [True]
        fake.event = 0
        start = time.monotonic()
        outcome = seat.compact(now=now + 100)
        assert outcome["compacted"] and seat.read().compact_generation == 1
        assert fake.probes == [True, False] and len(set(fake.clients)) == 1
        with capsys.disabled():
            print("compact", fake.port, round(time.monotonic() - start, 3), "reused", True)


def test_idle_failure_is_paced_and_recovers_without_foreground(tmp_path, isolated, monkeypatch, capsys):
    monkeypatch.setattr(provider_transient_auto_resume, "provider_transient_retry_delays", lambda _policy: (0.01,))
    with _provider() as fake, _seat(tmp_path, fake.url) as seat:
        fake.status = 503
        before = seat.read()
        with pytest.raises((ConversationCompactError, ProviderTransientError)):
            seat.compact(now=10_000)
        failed = seat.read()
        assert failed.compact_generation == before.compact_generation == 0
        assert failed.compact_consecutive_failures == 1
        row = availability.current(seat.key)
        with capsys.disabled():
            print("outage", fake.port, "sends", len(fake.clients), "delay", row and row.delay)
        assert fake.probes == [False] and row and row.delay == 30
        for delay in (60, 120, 240, 480, 960, 1800, 1800):
            count = len(fake.clients)
            assert not seat.compact(now=row.deadline - 1)["compacted"]
            assert len(fake.clients) == count
            assert not seat.compact(now=row.deadline)["compacted"]
            assert len(fake.clients) == count + 1 and fake.probes[-1]
            row = availability.current(seat.key)
            assert row.delay == delay and not row.probing
        assert seat.read().compact_consecutive_failures == 1
        fake.status = 200
        assert not seat.compact(now=row.deadline)["compacted"]
        assert availability.current(seat.key) is None
        assert seat.compact(now=row.deadline + 1)["compacted"]
        assert fake.probes == [False] + [True] * 8 + [False]
        assert seat.read().compact_generation == 1 and not seat.read().compact_consecutive_failures


def test_transient_background_is_silent_for_both_channels(owners):  # noqa: F811
    fake, schedulers = owners
    schedulers[0].tick(now=100)
    for fake.now in range(101, 310, 2):
        for scheduler in schedulers:
            assert not scheduler.ready_thread_ids(now=fake.now)
            assert scheduler.store.wakes.pending()
    assert len(fake.calls) == 3 and not fake.waits
    fake.failure, fake.now = "", 311
    for scheduler in schedulers:
        scheduler.ready_thread_ids(now=fake.now)
        scheduler.tick(now=fake.now)
        assert not scheduler.store.wakes.pending()
    assert not fake.notices


def test_route_probe_budgets_preserve_parent_deadline(owners, monkeypatch):  # noqa: F811
    fake, (local, _) = owners
    agent = local.runtime.agent
    resolve = partial(selected_model_config, agent, profile_id=agent.config.memory_curator_model_profile)
    key = provider_availability_key(agent, resolve())
    observed = []
    generate = fake.generate

    def observe(prompt, *, request_options):
        observed.append((request_options.first_event_timeout_seconds, request_options.total_deadline_seconds,
                         provider_request_timeout(100)))
        return generate(prompt, request_options=request_options)

    monkeypatch.setattr(fake, "generate", observe)
    fake.failure, fake.request_timeout = "", 240
    for connect in (6, 14, 1000):
        fake.connect_timeout = connect
        assert auxiliary.probe_background_provider(agent, resolve, key)
    with provider_request_budget(0.25):
        assert auxiliary.probe_background_provider(agent, resolve, key)
    assert 6 <= observed[0][0] < observed[1][0] <= observed[2][0] <= 30
    assert observed[1][1] >= 14 + observed[1][0]
    assert all(first < total <= 62 and 0 < remaining <= total for first, total, remaining in observed)
    assert observed[-1][2] <= 0.25


def test_short_dynamic_compact_estimate_respects_queue_and_cap():
    agent = NS(backend=NS(connect_timeout=14, request_timeout=240, stream_enabled=True),
               config=NS(dynamic_timeout_min=5, dynamic_timeout_max=60, model_queue_wait_seconds=4,
                         model_name="synthetic", max_tokens=512))
    request = auxiliary.AuxiliaryModelCallRequest(agent, "摘要", purpose="conversation_compact_summary")
    # 不在后台单次调用域中时，仍按 (3s + 10/2000) × 2 + 4s 估算。
    assert auxiliary._auxiliary_first_event_budget(request, 10) == pytest.approx(10.01)
    with availability.one_attempt(True):
        ledger, call, tokens = auxiliary._start_auxiliary_call(request, agent.backend)
        budget = auxiliary._auxiliary_first_event_budget(request, tokens)
        assert budget >= 18
        assert ledger.record(call).metadata["first_token_timeout_estimate"]["timeout_seconds"] == budget
        agent.config.model_first_event_timeout_max_seconds = 12
        assert auxiliary._auxiliary_first_event_budget(request, tokens) == 16
    assert model_call_ledger(agent) is ledger


@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_only_affected_foreground_gets_one_sentence(channel):
    turn = ForegroundSupply(NS(), NS(), channel)
    turn.original, turn.since = "示例", 100
    with pytest.raises(ForegroundSupplyUnavailable) as error:
        turn.unavailable()
    text = str(error.value)
    assert "连不上" in text and text.count("。") == 1 and "停止" not in text and "Esc" not in text
