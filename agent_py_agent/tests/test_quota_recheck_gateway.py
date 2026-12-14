"""Loopback gateway + loopback provider; only the 20-minute outage clock is virtual."""
from __future__ import annotations

import json
import re
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from agent_py_agent.agent import core
from agent_py_agent.agent.backends import provider_availability as availability
from agent_py_agent.agent.backends import provider_quota_status as status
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
from agent_py_agent.agent.settings.shared_model_catalog import (
    set_initial_profile,
    set_shared_profile,
)
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver
from agent_py_agent.tests.test_b3_rework_provider_capability import _Provider, _response
from agent_py_agent.tests.test_model_profiles import add
from agent_py_agent.tests.test_takeover_p1_gateway_model_wait_wire import _serve_gateway

_MODEL = "MiniMax-M2.7"
_SEATS = (("chat", "local-agent"), ("feishu", "ou_quota_fixture"))


@contextmanager
def _provider(clock, recovering):
    fake = _Provider()
    fake.reads = []
    fake.posts = []
    refusal = {"error": {"code": 2067, "reset_at": clock.start + 3600}}

    class Handler(BaseHTTPRequestHandler):
        def send(self, code, data):
            body = json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802
            assert self.path == "/v1/token_plan/remains"
            assert not int(self.headers.get("Content-Length", 0))
            fake.reads.append(clock.elapsed)
            if not recovering or clock.elapsed < 120:
                return self.send(429, refusal)
            self.send(200, {"base_resp": {"status_code": 0}, "model_remains": [{
                "model_name": _MODEL, "start_time": clock.start * 1000, "end_time": (clock.start + 3600) * 1000,
                "current_interval_status": 1, "current_interval_total_count": 100,
                "current_interval_remaining_percent": 20, "current_weekly_status": 3,
            }]})

        def do_POST(self):  # noqa: N802
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            fake.posts.append(clock.elapsed)
            if not recovering or clock.elapsed < 120:
                return self.send(429, refusal)
            if any(t.get("function", {}).get("name") == "my_agent_capability_probe" for t in data.get("tools", [])):
                return self.send(*fake.reply(self.path, data))
            fake.business.append(data)
            self.send(200, _response(False, "", {}, len(fake.business)))

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", fake
        finally:
            server.shutdown()
            worker.join(timeout=5)


def _ask(wire, seat, marker):
    channel, user = seat
    client = NetworkGatewayObserver(NS(
        config=NS(gateway_request_timeout=20),
        gateway_request_identity=lambda: {"channel": channel, "user_id": user, "channel_chat_type": "p2p"},
        gateway_network_headers=lambda: {"X-Gateway-Token": wire.token},
    ), f"http://127.0.0.1:{wire.port}")
    code, receipt = client.request_json("POST", "/ask", {
        "prompt": marker, "conversation_id": user, "delivery_intent": "queue",
        "metadata": {"message_id": uuid4().hex},
    })
    assert code == 202 and receipt.get("delivery_status") == "accepted"
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        code, result = client.request_json("GET", "/result/" + receipt["request_id"])
        if code == 200:
            return result
        assert code in (0, 202, 404, 503)
        time.sleep(0.15)
    pytest.fail("Gateway result not ready")


def _configure(agent, owner, origin, start):
    profile, result = add(agent, model_name=_MODEL, model_backend="openai_compatible", api_base=origin + "/v1",
                          api_key="sk-cp-synthetic-only", model_context_window_tokens=250_000)
    assert result["ok"]
    set_shared_profile(agent, profile, True)
    set_initial_profile(agent, profile)
    assert execute_model_profile_operation(agent, "set_default", {"profile_id": profile})["ok"]
    for host, (channel, user) in zip((agent, owner), _SEATS, strict=True):
        thread = host.conversation_store.threads.get_or_create({
            "canonical_user_id": user, "channel": channel, "channel_user_id": user,
            "owner_id": host.home_paths.owner_id, "channel_conversation_id": user, "now": start - 5,
        })
        selected = profile if channel == "chat" else "shared:" + profile
        result = execute_model_profile_operation(host, "select", {"profile_id": selected}, thread_id=thread.thread_id)
        assert result["ok"]
    store = agent.conversation_store
    scheduler = BackgroundMainAgentScheduler({"runtime": BackgroundMainAgentRuntime(
        agent=agent, store=store, channels=FakeDeliveryService()), "store": store})
    thread = store.threads.get_or_create({
        "canonical_user_id": "local-agent", "channel": "tui", "channel_user_id": "local-agent",
        "owner_id": agent.home_paths.owner_id, "channel_conversation_id": "bg", "now": start - 2,
    })
    store.wakes.raise_signal({"thread_id": thread.thread_id, "reason": "subagent_runner_finished", "now": start - 1})
    return scheduler, thread.thread_id


@pytest.mark.parametrize("recovering", [True, False])
def test_gateway_new_input_after_recheck(tmp_path, monkeypatch, capsys, recovering):
    home = str(tmp_path / "home")
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("MY_AGENT_HOME", home)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    clock = NS(start=int(time.time()), elapsed=0)
    now = lambda: clock.start + clock.elapsed  # noqa: E731
    for module in (availability, background_supply_backoff, wake_attempt_tracking):
        monkeypatch.setattr(module, "time", NS(time=now, monotonic=lambda: 0.0))
    monkeypatch.setattr(status, "time", NS(time=now, monotonic=time.monotonic))
    monkeypatch.setattr(availability, "_windows", availability.OrderedDict())
    monkeypatch.setattr(availability, "_inflight", {})
    monkeypatch.setattr(background_supply_backoff, "_submit_provider_work", lambda work: work())
    monkeypatch.setattr(runtime, "_send_supply_notice", lambda *_: "")

    def host(**identity):
        return core.SimpleAgent(AgentConfig(
            my_agent_home=home, model_backend="echo", enable_tools=False, enable_plugins=False,
            enable_subagents=False, enable_self_learning=False, stream_enabled=False, prompt_files=[],
            gateway_per_user_owner_scoping=True, **identity), tmp_path / "workspace")

    agent = host()
    owner = host(my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=_SEATS[1][1])
    try:
        with _provider(clock, recovering) as (origin, fake):
            # Only this loopback server is eligible in the fixture. No real plan credentials.
            monkeypatch.setattr(status, "_ORIGIN", re.compile(f"({re.escape(origin)})(/[^?#]*)?"))
            scheduler, pending = _configure(agent, owner, origin, clock.start)
            with _serve_gateway(agent, tmp_path) as wire:
                scheduler.tick(now=now())
                notices = [json.loads(line.split("] ", 1)[1]) for line in capsys.readouterr().out.splitlines()
                           if line.startswith("[gateway-supply-backoff] ")]
                event, = [item for item in notices if item["event"] == "provider_route_backoff"]
                assert event["provider"] != "-" and event["model"] == _MODEL
                assert (event["http_status"], event["error_code"], event["attempt"], event["wait_s"]) == (
                    429, "2067", 1, 300,
                )
                assert fake.posts == [0]
                (key, row), = availability._windows.items()
                assert row.kind == "quota" and row.deadline == clock.start + 3600
                clock.elapsed = 30
                for seat in _SEATS:
                    result = _ask(wire, seat, "declined-" + seat[0])
                    assert "额度已用完" in str(result.get("response"))
                assert fake.posts == [0]
                for clock.elapsed in range(40, 1201, 10):
                    scheduler.ready_thread_ids(now=now())
                    if clock.elapsed == 310 and recovering:
                        assert availability.current(key) is None
                        assert pending in scheduler.ready_thread_ids(now=now())
                        for seat in _SEATS:
                            result = _ask(wire, seat, "fresh-" + seat[0])
                            assert "检查完成" in str(result.get("response"))
                assert fake.reads == ([300] if recovering else [300, 600, 900, 1200])
                if recovering:
                    assert len(fake.business) == 2
                    for seat, data in zip(_SEATS, fake.business, strict=True):
                        assert "fresh-" + seat[0] in str(data["messages"])
                else:
                    assert availability.current(key).deadline == clock.start + 3600
                    assert fake.posts == [0]
                with capsys.disabled():
                    print("gateway virtual_s=1200 seats=2 refused=2 status_s=", fake.reads,
                          "fresh=", len(fake.business), "reset_held=", not recovering,
                          "ports=", wire.port, origin.rsplit(":", 1)[-1])
    finally:
        agent.tools.close_mcp_clients()
        owner.tools.close_mcp_clients()
