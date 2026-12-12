"""MCP 配置、原参数事务及单服务目录的隔离回归；不启动任何外部服务。"""
from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import replace
from itertools import count
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import STRUCTURED_PARAMETER_KEYS
from agent_py_agent.agent.tooling.mcp_client import MCPError, MCPServerConfig, MCPToolInfo
from agent_py_agent.agent.tooling.mcp_registration import build_proxy_tool


def _entry():
    return {'command': 'python3', 'args': ['service.py'], 'env': {'VISIBLE': 'fixture-value', 'TOKEN': 'fixture-secret'}}


def test_validator_uses_each_real_server_constructor(monkeypatch):
    assert 'mcp_servers' in STRUCTURED_PARAMETER_KEYS
    original = MCPServerConfig.from_mapping
    seen = []

    def validate(name, raw):
        seen.append(name)
        return original(name, raw)
    monkeypatch.setattr(MCPServerConfig, 'from_mapping', validate)
    value = {'one': _entry(), 'two': {'command': 'node', 'args': ['service.js']}}
    expected, _ = changes._render_structured('mcp_servers', value)
    assert expected == value and seen == ['one', 'two']


@pytest.mark.parametrize('value', [[], {'bad': None}, {'bad': {}}, {'Bad': {'command': 'x'}},
    {'ok': {'command': 'x', 'tool_effects': {'x': 'invalid'}}},
    {'ok': {'command': 'x', 'catalog_category': 'bad category'}},
    '{"same":{"command":"x"},"same":{"command":"y"}}'])
def test_validator_rejects_bad_entry_instead_of_skipping(value):
    with pytest.raises(changes.ParameterChangeError) as error:
        changes._render_structured('mcp_servers', value)
    assert error.value.code == 'PARAMETER_INVALID'


def _client(name, running=True):
    transport = object()
    return SimpleNamespace(config=MCPServerConfig(name, 'fixture'), publication=None,
                           is_running=lambda: running, connection=lambda: transport)
