"""可选出站诊断配置无效时，回环 HTTP 仍发布本代队列状态。"""

import json
import os
import time

import pytest

from agent_py_agent.agent.gateway_parts.io import write_gateway_request
from agent_py_agent.tests._gateway_status_sampling import wait_status_wire
from agent_py_agent.tests.test_gateway_identity_trust import _TOKEN, _server
from agent_py_agent.tests.test_v13_w2_status_result_contract import _wire


@pytest.mark.parametrize("prewarm", [False, True])
@pytest.mark.parametrize(
    ("setting", "field"),
    [
        ("MY_AGENT_NETNS_TIMEOUT_SECONDS", "MY_AGENT_NETNS_TIMEOUT_SECONDS"),
        ("MY_AGENT_NETNS_VETH_POOL", "veth_ipv4_pool"),
        ("MY_AGENT_NETNS_VETH_V6_POOL", "veth_ipv6_pool"),
    ],
)
def test_invalid_optional_egress_config_preserves_fresh_status(tmp_path, monkeypatch, prewarm, setting, field):
    server = _server(tmp_path)
    server.paths.state.write_text(
        json.dumps({"status": "running", "pid": os.getpid(), "started_at": time.time()}), encoding="utf-8",
    )
    monkeypatch.delenv("MY_AGENT_EGRESS_LAYER", raising=False)
    monkeypatch.setenv("MY_AGENT_NETNS_IPV6", "true")
    monkeypatch.delenv(setting, raising=False)
    if not prewarm:
        monkeypatch.setenv(setting, "fixture-invalid-value")

    def read():
        return _wire(server, "/status", credential=_TOKEN)

    def current_count(reply, pending):
        code, body = reply
        return (
            code == 200
            and body.get("pid") == os.getpid()
            and body["requests"].get("pending") == pending
            and body["snapshot"]["coverage"] in {"complete", "partial"}
            and body["read_views"]["requests"]["state"] == "ready"
        )

    server.start()
    try:
        publisher = server.status_publisher
        if prewarm:
            _, good = wait_status_wire(read, lambda reply: current_count(reply, 0), publisher)
            good_version = good["snapshot"]["version"]
            monkeypatch.setenv(setting, "fixture-invalid-value")
        else:
            good_version = 0

        write_gateway_request(server.paths, {"id": "pending"})
        _, affected = wait_status_wire(read, lambda reply: current_count(reply, 1), publisher)
        assert affected["snapshot"]["version"] > good_version
        netns = affected["egress"]["netns"]
        assert netns["ready"] is False
        assert netns["code"] == "NETNS_CONFIG_INVALID" and netns["field"] == field
        assert field in netns["next_action"]
        assert "fixture-invalid-value" not in json.dumps(affected)
        assert "health" in affected

        monkeypatch.delenv(setting)
        _, restored = wait_status_wire(
            read,
            lambda reply: current_count(reply, 1) and reply[1]["egress"]["netns"]["code"] != "NETNS_CONFIG_INVALID",
            publisher,
        )
        assert restored["snapshot"]["version"] > affected["snapshot"]["version"]
        assert restored["snapshot"]["captured_at"] > affected["snapshot"]["captured_at"]
    finally:
        server.stop()
