"""模型末跳合同：缺桩立即失败，默认池与显式关闭都不能越过替身。"""

import io
import urllib.request

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends.keepalive_transport import main_connection_pool


def test_missing_model_response_is_immediate_on_both_paths(fake_model_http):
    assert gateway.urllib.request is not urllib.request
    fake_model_http.assert_missing("https://provider.invalid/v1/chat")


@pytest.mark.parametrize("pool, expected", [(True, 64), (False, 0)])
def test_model_response_keeps_request_bytes_and_timeout(fake_model_http, pool, expected):
    req = gateway.GatewayRequest("https://provider.invalid", "fixture", "/chat", {"model": "demo"}, {},
                                 timeout=30, connection_pool=main_connection_pool(64))
    sent = []

    def answer(request, *, timeout):
        sent.append((request.full_url, request.data, timeout))
        return io.BytesIO(b'{"ok":true}')

    fake_model_http.respond(answer, pool=pool)
    assert gateway.post_json(req) == {"ok": True}
    assert sent == [(req.url, gateway.gateway_request_body(req.payload), req.timeout)]
    assert fake_model_http.capacities == [expected]
