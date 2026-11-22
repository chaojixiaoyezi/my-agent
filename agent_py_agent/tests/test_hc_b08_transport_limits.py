"""验证 MCP 响应配对与提交上限，使用临时协议进程与可控执行交错。"""

import threading
import time
from concurrent.futures import CancelledError
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.plugin_channel import PluginChannelPool
from agent_py_agent.agent.plugin_events import tool_gate_review
from agent_py_agent.agent.plugin_events.decision_ledger import (
    PLUGIN_GATE_DECISION_EVIDENCE_KEY,
    plugin_gate_decision_payload,
)
from agent_py_agent.agent.tooling.action_policy import ActionDecision
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPStdioClient, MCPToolInfo
from agent_py_agent.agent.tooling.mcp_registration import build_proxy_tool
from agent_py_agent.agent.tooling.nested_dispatch import DispatchCapacityExceeded, _SharedDispatch
from agent_py_agent.agent.tooling.plugin_gate_policy import tighten_plugin_decision
from agent_py_agent.tests.test_mcp_client import _config
from agent_py_agent.tests.test_mcp_lifecycle import _run_thread
from agent_py_agent.tests.test_plugin_tool_gate_execution import _Harness

_SERVER = """
import json
import sys

held = []
def respond(request, result):
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)

for raw in sys.stdin:
    request = json.loads(raw)
    method = request['method']
    if method == 'initialize':
        respond(request, {'protocolVersion': request['params']['protocolVersion'],
                          'serverInfo': {}, 'capabilities': {}})
    elif method == 'tools/call':
        name = request['params']['name']
        if name in ('slow', 'stateful'):
            held.append(request)
        else:
            respond(request, {'content': [{'type': 'text', 'text': name}]})
    elif method == 'release':
        for previous in held:
            respond(previous, {'content': [{'type': 'text', 'text': previous['params']['name']}]})
        held.clear()
        respond(request, {})
"""


@pytest.fixture
def connected_client():
    config = replace(_config(_SERVER), timeout=3, tool_effects={"slow": "read_only", "fast": "read_only"})
    client = MCPStdioClient(config)
    client.start()
    yield client
    assert client.stop().confirmed


def _watch_sent(monkeypatch, transport, tool_name):
    sent = threading.Event()
    original = transport.send

    def send(message, **kwargs):
        original(message, **kwargs)
        if message.get("params", {}).get("name") == tool_name:
            sent.set()

    monkeypatch.setattr(transport, "send", send)
    return sent


def test_read_only_response_completes_by_id_behind_slow_read(connected_client, monkeypatch):
    client = connected_client
    transport = client.connection()
    sent = _watch_sent(monkeypatch, transport, "slow")
    thread, values, errors = _run_thread(lambda: client.call_tool("slow", {}, transport=transport))
    assert sent.wait(2)
    try:
        assert client.call_tool("fast", {}, transport=transport)["content"] == "fast"
        assert thread.is_alive() and values == []
    finally:
        transport.request("release", {}, timeout=1, parallel_safe=True)
        thread.join(3)
    assert errors == [] and [value["content"] for value in values] == ["slow"]


def test_stateful_request_excludes_read_until_its_response(connected_client, monkeypatch):
    client = connected_client
    transport = client.connection()
    sent = _watch_sent(monkeypatch, transport, "stateful")
    thread, values, errors = _run_thread(lambda: client.call_tool("stateful", {}, transport=transport))
    assert sent.wait(2)
    try:
        with pytest.raises(MCPError) as error:
            transport.request("tools/call", {"name": "fast"}, timeout=0.1, parallel_safe=True)
        assert (error.value.code, error.value.effect_outcome) == ("MCP_TIMEOUT", "not_started")
        assert thread.is_alive()
    finally:
        transport.send({"jsonrpc": "2.0", "id": 9999, "method": "release", "params": {}})
        thread.join(3)
    assert errors == [] and [value["content"] for value in values] == ["stateful"]
    assert client.call_tool("fast", {}, transport=transport)["content"] == "fast"


def test_cancelled_read_does_not_consume_late_reply_or_other_result(connected_client, monkeypatch):
    client = connected_client
    transport = client.connection()
    token = CancellationToken()

    def slow():
        with bind_cancellation_token(token):
            return client.call_tool("slow", {}, transport=transport)

    sent = _watch_sent(monkeypatch, transport, "slow")
    thread, _, errors = _run_thread(slow)
    assert sent.wait(2)
    token.cancel()
    thread.join(2)
    assert [(exc.code, exc.effect_outcome) for exc in errors] == [("MCP_CANCELLED", "unknown")]
    transport.request("release", {}, timeout=1, parallel_safe=True)
    assert client.call_tool("fast", {}, transport=transport)["content"] == "fast"
    assert not transport.inbox.pending and not transport.inbox.responses


def test_old_disconnect_does_not_settle_read_on_new_generation(connected_client, monkeypatch):
    client = connected_client
    old_transport = client.connection()
    sent = _watch_sent(monkeypatch, old_transport, "slow")
    old_thread, _, errors = _run_thread(lambda: client.call_tool("slow", {}, transport=old_transport))
    assert sent.wait(2)
    assert client.disconnect(transport=old_transport).confirmed
    old_thread.join(2)
    assert [(exc.code, exc.effect_outcome) for exc in errors] == [("MCP_CONNECTION_CLOSED", "unknown")]
    new_transport = client.reconnect()
    assert old_transport.connection_id != new_transport.connection_id
    sent = _watch_sent(monkeypatch, new_transport, "slow")
    new_thread, values, errors = _run_thread(lambda: client.call_tool("slow", {}, transport=new_transport))
    try:
        assert sent.wait(2)
        assert client.disconnect(transport=old_transport).confirmed
        old_transport.inbox.dispatch({"jsonrpc": "2.0", "id": 2, "result": {"wrong": True}})
        assert new_thread.is_alive() and values == []
    finally:
        new_transport.request("release", {}, timeout=1, parallel_safe=True)
        new_thread.join(3)
    assert errors == [] and [value["content"] for value in values] == ["slow"]


def test_shared_lanes_bound_owners_plugins_and_queue_without_waiting(tmp_path):
    dispatch = _SharedDispatch(lane_limit=2, owner_limit=1, plugin_limit=1, queue_limit=2)
    started, release = threading.Event(), threading.Event()
    owner, other = tmp_path / "owner", tmp_path / "other"

    def block():
        started.set()
        assert release.wait(5)
        return "ended"

    first = dispatch.submit(block, owner_key=owner, plugin_key="slow")
    try:
        assert started.wait(2)
        ran = threading.Event()
        cancelled = dispatch.submit(ran.set, owner_key=other, plugin_key="slow")
        expired = dispatch.submit(ran.set, owner_key=owner, plugin_key="second",
                                  deadline=time.monotonic() - 1)
        denied = dispatch.submit(ran.set, owner_key=owner, plugin_key="third")
        with pytest.raises(DispatchCapacityExceeded):
            denied.result(timeout=1)
        assert cancelled.cancel()
        with pytest.raises(CancelledError):
            cancelled.result(timeout=1)
        fast = dispatch.submit(lambda: "fast", owner_key=other, plugin_key="fast")
        assert fast.result(timeout=2) == "fast"
        assert not expired.done() and not ran.is_set()
    finally:
        release.set()
    assert first.result(timeout=2) == "ended"
    with pytest.raises(TimeoutError):
        expired.result(timeout=2)
    assert not ran.is_set()


def test_full_nested_lane_can_still_consult_plugin_and_inline_same_owner(tmp_path):
    dispatch = _SharedDispatch(lane_limit=1, owner_limit=1, plugin_limit=1, queue_limit=1)

    def parent():
        child = dispatch.submit(lambda: "nested", owner_key=tmp_path)
        gate = dispatch.submit(lambda: "gate", owner_key=tmp_path, plugin_key="guard")
        cross_owner = dispatch.submit(lambda: "wrong", owner_key=tmp_path / "foreign")
        with pytest.raises(DispatchCapacityExceeded):
            cross_owner.result(timeout=1)
        return child.result(timeout=1), gate.result(timeout=1)

    assert dispatch.submit(parent, owner_key=tmp_path).result(timeout=3) == ("nested", "gate")


def test_gate_cancellation_keeps_completed_deny_and_running_permit(tmp_path, monkeypatch):
    dispatch = _SharedDispatch(lane_limit=2, owner_limit=2, plugin_limit=1, queue_limit=2)
    harness = _Harness()
    harness.owner.home_dir = tmp_path
    harness.config.plugin_tool_gate_timeout_ms = 3000
    harness.rows = [harness.row("slow", "act-slow"), harness.row("deny", "act-deny")]
    token = CancellationToken()
    started, release, deny_done = threading.Event(), threading.Event(), threading.Event()
    original_submit = dispatch.submit

    def submit(callback, **kwargs):
        future = original_submit(callback, **kwargs)
        if kwargs["plugin_key"] == "deny":
            future.add_done_callback(lambda _: deny_done.set())
        return future

    monkeypatch.setattr(tool_gate_review, "submit_shared_dispatch", submit)

    def answer(row, *_rest):
        if row.manifest.plugin_id == "slow":
            started.set()
            assert release.wait(5)
        return {"verdict": "deny", "reason_code": "DENIED"}

    def review():
        request = SimpleNamespace(call_origin="model", plugin_gate_reviewer=harness.reviewer.review,
                                  trusted_run_context={"interactive": True}, write_boundary={},
                                  runtime_snapshot=SimpleNamespace(owner_type="main_agent"),
                                  cancellation_token=token)
        return tighten_plugin_decision(request, harness.call(tmp_path).call,
                                       ActionDecision("allow", ("TEST_ALLOW",), resolved_effect="read_only"))

    harness.answer = answer
    thread, values, errors = _run_thread(review)
    try:
        assert started.wait(2) and deny_done.wait(2)
        token.cancel()
        thread.join(2)
        assert errors == [] and not thread.is_alive()
        decision = values[0]
        assert decision.status == "deny"
        rows = [plugin_gate_decision_payload(row) for row in decision.evidence[PLUGIN_GATE_DECISION_EVIDENCE_KEY]]
        assert [(row["outcome"], row["verdict"]) for row in rows] == [("cancelled", "ask"), ("ok", "deny")]
        next_gate = dispatch.submit(lambda: "released", owner_key=tmp_path / "another", plugin_key="slow")
        assert not next_gate.done()
    finally:
        release.set()
        thread.join(3)
        harness.pool.close()
    assert next_gate.result(timeout=2) == "released"


def test_proxy_opts_in_from_host_policy_not_transport_config(connected_client, monkeypatch):
    client = connected_client
    transport = client.connection()
    slow = build_proxy_tool(client, "test", MCPToolInfo("slow", "", {}),
                            effect="read_only", transport=transport)
    fast = build_proxy_tool(client, "test", MCPToolInfo("fast", "", {}),
                            effect="read_only", transport=transport)
    client.config.tool_effects.clear()
    sent = _watch_sent(monkeypatch, transport, "slow")
    thread, values, errors = _run_thread(lambda: slow.execute({}))
    try:
        assert sent.wait(2)
        assert fast.execute({}).ok
        assert thread.is_alive()
    finally:
        transport.request("release", {}, timeout=1, parallel_safe=True)
        thread.join(3)
    assert errors == [] and values[0].ok


def test_review_budget_leaves_only_original_channel_bootstrap_in_flight(tmp_path):
    harness = _Harness()
    harness.owner.home_dir = tmp_path
    harness.config.plugin_tool_gate_timeout_ms = 1000
    started, release = tmp_path / "started", tmp_path / "release"
    script = _SERVER.replace("    if method == 'initialize':", f"""
    if method == 'initialize':
        import pathlib, time
        pathlib.Path({str(started)!r}).touch()
        until = time.monotonic() + 8
        while not pathlib.Path({str(release)!r}).exists() and time.monotonic() < until:
            time.sleep(0.01)""")
    client = MCPStdioClient(_config(script, connect_timeout=10))
    client.activation_ref = SimpleNamespace(require=lambda: harness.rows[0])
    harness.pool = PluginChannelPool(client_factory=lambda _owner, _row: client)
    try:
        result = harness.reviewer.review(harness.call(tmp_path))
        assert [(item.outcome, item.reply.verdict) for item in result] == [("timeout", "ask")]
        (connection_key,) = harness.pool.owner_keys(str(tmp_path))
        connection = harness.pool.get(connection_key)
        assert connection is not None and not connection.start_event.is_set()
        start_wait = time.monotonic() + 2
        while not started.exists() and time.monotonic() < start_wait:
            time.sleep(0.01)
        assert started.exists()
        assert connection.transport is None
        release.touch()
        assert connection.start_event.wait(3) and connection.transport is not None
        assert harness.pool.owner_keys(str(tmp_path)) == (connection_key,)
    finally:
        release.touch(exist_ok=True)
        harness.pool.close()
