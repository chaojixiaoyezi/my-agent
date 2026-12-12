"""原 NetworkGatewayObserver 的错误回执运输：超时合同不变，读取异常仅注入最低 HTTP 流。"""
from __future__ import annotations

import io
import urllib.error
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import authenticated_http
from agent_py_agent.cli.chat_parts.gateway_client import NetworkGatewayObserver


def _observer(url):
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    agent = SimpleNamespace(config=SimpleNamespace(gateway_request_timeout=2),
        owner_identity=OwnerIdentity.local_main(),
        gateway_request_identity=lambda: {'user_id': 'wire-user', 'channel': 'wire-channel',
            'channel_chat_type': 'group', 'channel_chat_id': 'wire-group'},
        gateway_network_headers=lambda: {'X-Gateway-Token': 'isolated-test-token',
            'X-User-Id': 'must-not-replace-original'})
    return NetworkGatewayObserver(agent, url)


@pytest.mark.parametrize('deadline,expected', [(None, 2.0), (0.01, 0.1), (1.25, 1.25)])
def test_timeout_contract_unchanged(monkeypatch, deadline, expected):
    observer = _observer('http://127.0.0.1:1')
    stream = io.BytesIO(b'{}')
    error = urllib.error.HTTPError(observer.base_url, 503, 'isolated failure', {}, stream)
    calls = []

    def fail(request, *, timeout):
        calls.append(timeout)
        raise error

    monkeypatch.setattr(authenticated_http, 'open_authenticated_request', fail)
    assert observer.request_json('POST', '/ask', {}, total_deadline_seconds=deadline) == (503, {})
    assert calls == [expected] and stream.closed
