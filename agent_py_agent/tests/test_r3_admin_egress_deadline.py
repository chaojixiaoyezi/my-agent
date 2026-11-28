"""管理员只读时限耗尽时，真实 HTTP 客户端仍能收到具体回执。"""

from agent_py_agent.agent.gateway_parts import http_service
from agent_py_agent.tests.test_gateway_admin_network_egress import _ROUTE, _get, _update
from agent_py_agent.tests.test_gateway_admin_network_egress import gateway as gateway


def test_admin_reads_expired_and_write_independent(gateway, monkeypatch):
    owner = gateway.other
    digest = _get(gateway, owner)["permissions_sha256"]
    monkeypatch.setattr(http_service, "gateway_request_remaining_seconds", lambda: 0)
    for suffix in ("", "/get?owner_id=local%2Fmain", "/audit"):
        status, error = gateway.request(f"{_ROUTE}{suffix}")
        assert status == 503 and error["error_code"] == "GATEWAY_HTTP_READ_DEADLINE_EXPIRED"
        assert error["ok"] is False and error["retry"] is True
        assert error["effect_outcome"] == "not_started" and error["next_action"]

    headers = dict(gateway.headers)
    del headers["X-My-Agent-Admin-Password"]
    status, error = gateway.request(_ROUTE, headers=headers)
    assert status == 403 and error["error_code"] == "ADMIN_AUTHORITY_REQUIRED"

    status, result = gateway.request(f"{_ROUTE}/update", _update(owner, digest, enabled=False))
    assert status == 200 and result["policy"]["effective_mode"] == "disabled"
