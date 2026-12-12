"""真实 Gateway HTTP 夹具与请求助手，供其它测试共用；原业务入口用例已随业务空间移除。"""
from dataclasses import replace
from types import SimpleNamespace

import pytest


@pytest.fixture
def host(tmp_path):
    return SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path / "alice", owner_id="local/user/alice",
        config_dir=tmp_path / "alice" / "config"),
        config=SimpleNamespace(business_spaces_enabled=True))




















@pytest.fixture
def native_http(tmp_path):
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    root = tmp_path / 'native-home'
    base = SimpleNamespace(home_paths=home_paths(root), config=AgentConfig())
    server = GatewayHTTPServer(0, gateway_paths_from_root(root / 'gateway'), params=GatewayHTTPServerParams(agent=base))
    server.start()
    try:
        yield server, base
    finally:
        server.stop()


def native_request(native_http, method, path, data=None, *, user='business-alice', headers=None, raw=None):
    import http.client
    import json
    server, _ = native_http
    conn = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=10)
    request_headers = {'X-Gateway-Token': server._local_client_credential, 'X-User-Id': user,
        'X-Channel': 'feishu', 'Content-Type': 'application/json', **(headers or {})}
    body = raw if raw is not None else json.dumps(data).encode() if data is not None else None
    try:
        conn.request(method, path, body, request_headers)
        response = conn.getresponse()
        content = response.read()
        return response.status, dict(response.getheaders()), content
    finally:
        conn.close()










@pytest.fixture
def background_http(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'background-home'))
    agent = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=False,
        memory_path='memory.jsonl'), tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(agent.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=agent))
    server.start()
    try:
        yield server, agent
    finally:
        server.stop()


def background_call(server, action, params=None, *, user='business-alice', **extra):
    import json
    if 'idempotency_key' in extra:
        extra['idempotency_key'] = 'background-wire-' + extra['idempotency_key']
    status, _, raw = native_request(server, 'POST', '/client/business', {
        'action': action, 'request_id': 'native-' + action, 'params': params or {}, **extra}, user=user)
    return status, json.loads(raw)


def create_background(server, *, user='business-alice'):
    status, space = background_call(server, 'spaces.create', {'name': '后台空间'},
        user=user, idempotency_key='wire-space')
    assert status == 200, space
    params = {'space_id': space['data']['space_id'], 'name': '原后台身份'}
    status, result = background_call(server, 'background_agents.create', params,
        user=user, idempotency_key='wire-background')
    assert status == 200, result
    return params, result['data']['agent']
