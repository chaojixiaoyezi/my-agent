"""隔离 Gateway 往返验证模型 CAS、回执未知和当前窗口继任。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import model_profile_service
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import model_profiles_path
from agent_py_agent.cli.chat_client_context import GatewayChatClientAgent
from agent_py_agent.tests.test_model_profiles import profile


@pytest.fixture
def gateway(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    service = GatewayHTTPServer(0, paths, params=GatewayHTTPServerParams(agent=agent))
    service.start()
    try:
        cfg = AgentConfig(gateway_port=service.server.server_address[1])
        client = GatewayChatClientAgent(None, cfg, tmp_path, [tmp_path], agent.home_paths)
        yield client, agent
    finally:
        service.stop()


def model(client, operation, **payload):
    return client.post_gateway_json("/client/models", {
        "conversation_id": "isolated-slot", "operation": operation, **payload,
    }, timeout=6)


def new(client, message_id):
    return client.post_gateway_json("/control", {
        "conversation_id": "isolated-slot", "command": "/new", "metadata": {"message_id": message_id},
    }, timeout=6)


def target(client):
    key = str(uuid4())
    synthetic = profile(api_base="http://127.0.0.1:40129/v1")
    status, listing = model(client, "add", profile_id=key, profile=synthetic)
    assert status == 200 and listing["ok"], listing
    row = next(row for row in listing["profiles"] if row["id"] == key)
    assert row["api_base"] == synthetic["api_base"]
    return key, row["provider_id"]


def condition(before, key, provider):
    return {"profile_id": key, "expected_provider_id": provider,
            "expected_thread_id": before["thread_id"], "expected_revision": before["selection_revision"]}


def test_model_selection_busy_and_lost_ack_use_same_version_cas(gateway):
    client, agent = gateway
    key, provider = target(client)
    _, before = model(client, "list")
    payload = condition(before, key, provider)
    with locked_json_path(model_profiles_path(agent.home_paths)):
        status, busy = model(client, "select", **payload)
    assert status == 503 and busy["error_code"] == "MODEL_METADATA_BUSY"
    assert busy["effect_outcome"] == "unknown" and busy["retryable"] is False
    _, unchanged = model(client, "list")
    assert unchanged["thread_id"] == before["thread_id"]
    assert unchanged["selection_revision"] == before["selection_revision"]
    status, rejected = model(client, "select", **{**payload, "expected_provider_id": str(uuid4())})
    assert status == 409 and rejected["effect_outcome"] == "not_started"

    # 两个调用者同时持有同一读回版本，迟到的原请求与条件补发最多提交一个。
    go = Event()

    def select():
        assert go.wait(4)
        return model(client, "select", **payload)

    with ThreadPoolExecutor(max_workers=2) as callers:
        left, right = callers.submit(select), callers.submit(select)
        go.set()
        responses = [left.result(timeout=8), right.result(timeout=8)]
    assert sum(status == 200 and receipt.get("ok") is True for status, receipt in responses) == 1, responses
    # 即使提交成功的那个响应在运输层丢失，读回也给出一次提交后的完整事实。
    _, saved = model(client, "list")
    assert saved["thread_id"] == before["thread_id"]
    assert (saved["selected"], saved["selected_provider_id"], saved["selection_revision"]) == (
        key, provider, before["selection_revision"] + 1,
    )


def test_simultaneous_new_prevents_stale_select_and_control_replays(gateway, monkeypatch):
    client, agent = gateway
    key, provider = target(client)
    _, before = model(client, "list")
    entered, proceed = Event(), Event()
    original = model_profile_service.scoped_model_operation

    def pause_select(host, operation, *args, **kwargs):
        if operation == "select":
            entered.set()
            assert proceed.wait(5)
        return original(host, operation, *args, **kwargs)

    monkeypatch.setattr(model_profile_service, "scoped_model_operation", pause_select)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(model, client, "select", **condition(before, key, provider))
        try:
            assert entered.wait(4)
            status, receipt = new(client, "new-hc65-isolated")
            assert status == 200 and receipt["ok"] and receipt["control_state"] == "completed", receipt
        finally:
            proceed.set()
        status, stale = pending.result(timeout=6)
    assert status == 409 and stale["effect_outcome"] == "not_started", stale
    details = receipt["details"]
    assert details["binding_confirmed"] and details["predecessor_thread_id"] == before["thread_id"]
    _, current = model(client, "list")
    assert current["thread_id"] == details["thread_id"] != before["thread_id"]
    assert agent.conversation_store.threads.require(before["thread_id"]).model_selection_revision == before["selection_revision"]
    assert new(client, "new-hc65-isolated") == (200, receipt)
    _, still_current = model(client, "list")
    assert still_current["thread_id"] == details["thread_id"]
    status, saved = model(client, "select", **condition(current, key, provider))
    assert status == 200 and saved["thread_id"] == details["thread_id"] and saved["selected_provider_id"] == provider
