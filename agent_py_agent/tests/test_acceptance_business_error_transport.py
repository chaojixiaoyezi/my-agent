"""原 NetworkGatewayObserver→BusinessClient 的错误回执运输，不放宽业务封套。

合法拒绝走真实 Gateway 路由；坏字节走回环故障服务；读取异常仅注入最低 HTTP 流。
"""
from __future__ import annotations

import copy
import io
import json
import threading
import urllib.error
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from agent_py_agent.cli.space_commands import BusinessClient

from agent_py_agent.agent.common import authenticated_http
from agent_py_agent.cli.chat_parts.gateway_client import (
    STREAM_CHUNK_READ_MAX_BYTES,
    NetworkGatewayObserver,
)


def _client(observer):
    return BusinessClient(lambda route, payload, timeout: observer.request_json(
        'POST', route, payload, total_deadline_seconds=timeout))


@pytest.fixture
def error_streams(monkeypatch):
    """旁观真实 opener 抛出的原异常，既不替换正文，也不补关闭。"""
    opened = authenticated_http.open_authenticated_request
    errors = []

    def observe(request, *, timeout):
        try:
            return opened(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            errors.append(error)
            raise

    monkeypatch.setattr(authenticated_http, 'open_authenticated_request', observe)
    return errors


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    home = tmp_path / 'home'
    monkeypatch.setenv('MY_AGENT_HOME', str(home))
    agent = SimpleAgent(AgentConfig(model_backend='echo',
        my_agent_home=str(home)), tmp_path / 'workspace')
    monkeypatch.setattr(agent, 'run', lambda *a, **k: pytest.fail('错误回执测试不得调用模型'))
    server = GatewayHTTPServer(0, gateway_paths_from_root(home / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    agent.gateway_network_headers = lambda: {'X-Gateway-Token': server._local_client_credential}
    observer = NetworkGatewayObserver(agent, f'http://127.0.0.1:{server.server.server_address[1]}')
    try:
        yield agent, _client(observer)
    finally:
        server.stop()




@pytest.fixture
def wire_server():
    """只提供坏字节/跳转故障，不模拟授权；规范封套来自原服务生产者。"""
    state = SimpleNamespace(status=403, body=b'', redirect=False, requests=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get('Content-Length', '0')))
            state.requests.append((self.path, self.headers, json.loads(raw)))
            self.send_response(state.status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(state.body)))
            if state.redirect:
                self.send_header('Location', '/redirect-target')
            self.end_headers()
            self.wfile.write(state.body)

        def do_GET(self):
            state.requests.append((self.path, self.headers, None))
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'{}')

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    state.url = f'http://127.0.0.1:{server.server_port}'
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        assert not worker.is_alive()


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
