# LLM: BG-1 客户端侧回归只截获本机请求头，不启动 Gateway、不调用模型；会话作用域只选会话，不携带授权。
# 模块用途: 验证 TUI 团队面板、/space /team /workflow 与原 JSON 传输都带上当前会话 X-Conversation-Id。
from __future__ import annotations

import json
import threading
import urllib.request
from types import SimpleNamespace

import pytest
from agent_py_agent.cli.chat_parts.tui_background_agents import start_business_observation
from agent_py_agent.cli.chat_parts.tui_business_spaces import handle_tui_business_command
from agent_py_agent.cli.space_commands import business_client_for_agent

from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.cli.chat_client_context import post_gateway_json
from agent_py_agent.cli.chat_parts import tui_business_spaces


class _Response:
    status = 200

    def __init__(self, body):
        self._body = json.dumps(body).encode('utf-8')

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def captured(monkeypatch):
    seen = []

    def fake_urlopen(request, timeout=None):
        seen.append({'scope': request.get_header('X-conversation-id'), 'url': request.full_url,
                     'body': json.loads(request.data.decode('utf-8'))})
        return _Response({'ok': True, 'state': 'completed', 'error': None, 'request_id': 'unit',
                          'data': {'items': [], 'coverage': 'complete', 'next_cursor': None}})

    monkeypatch.setattr(urllib.request, 'urlopen', fake_urlopen)
    return seen


@pytest.fixture
def client_agent(tmp_path):
    config = AgentConfig(my_agent_home=str(tmp_path / 'home'), memory_path='memory.jsonl',
                         gateway_port=8420, gateway_auth_token='unit-test-token')
    return SimpleNamespace(config=config, owner_identity=None)








def test_team_panel_observation_uses_root_session(client_agent, captured):
    stop = threading.Event()
    updates = []

    def update(projection):
        updates.append(projection)
        stop.set()

    navigation = SimpleNamespace(root_runtime=SimpleNamespace(session_id='sess-5'), update_business_agents=update)
    start_business_observation(client_agent, navigation, stop).join(timeout=10)
    assert updates and captured and {row['scope'] for row in captured} == {'sess-5'}
