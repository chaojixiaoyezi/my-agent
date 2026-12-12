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














@pytest.fixture
def native_w5(w5_registry, tmp_path, monkeypatch):
    """沿原 Gateway 和真实 echo Agent 启停，只注入隔离配置，不替换 HTTP/认证/领域处理器。"""
    from agent_py_agent.tests import test_v13_w0_harness as harness
    yield from harness.v13_native.__wrapped__(tmp_path, monkeypatch)


def test_real_http_skill_install_file_cas_owner_isolation_and_switch(native_w5):
    import base64
    import io
    import zipfile

    from agent_py_agent.tests.test_v13_w0_harness import v13_call
    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w') as archive:
        archive.writestr('SKILL.md', '---\nname: sample\ndescription: 演示方法\n---\n\n安全正文。\n')
    archive_b64 = base64.b64encode(data.getvalue()).decode()
    user = 'business-alice'
    status, body = v13_call(native_w5, 'skills_pkg.upload_zip', {'name': 'sample', 'archive_b64': archive_b64},
                           user=user, idempotency_key='http-w5-upload-0001')
    assert status == 200, body
    assert body['data']['skill']['name'] == 'sample' and body['effect_outcome'] == 'committed'
    status, body = v13_call(native_w5, 'skills_pkg.dirs.create', {'name': 'sample', 'dir': 'references'},
                           user=user, idempotency_key='http-w5-dir-0000001')
    assert status == 200 and body['data']['created'] is True, body
    params = {'name': 'sample', 'path': 'references/note.txt', 'content_b64': base64.b64encode(b'hello').decode(),
              'expected_sha256': 'absent'}
    status, body = v13_call(native_w5, 'skills_pkg.files.write', params, user=user,
                           idempotency_key='http-w5-write-00001')
    assert status == 200, body
    digest = body['data']['sha256']
    status, body = v13_call(native_w5, 'skills_pkg.files.read', {'name': 'sample', 'path': 'references/note.txt',
                           'max_bytes': 2}, user=user)
    assert status == 200 and body['data']['content_b64'] == base64.b64encode(b'he').decode(), body
    assert body['data']['sha256'] == digest and body['data']['truncated'] is True
    status, body = v13_call(native_w5, 'skills_pkg.files.read', {'name': 'sample', 'path': 'references/note.txt'},
                           user='business-bob')
    assert status == 404 and body['error']['code'] == 'RESOURCE_NOT_FOUND', body
    status, body = v13_call(native_w5, 'skills_pkg.files.write', params, user=user,
                           idempotency_key='http-w5-conflict-001')
    assert status == 409 and body['error']['code'] == 'REVISION_CONFLICT', body
    status, body = v13_call(native_w5, 'custom_tools.create', {'name': 'sample', 'description': 'test',
        'language': 'python', 'entry_script': 'print(1)', 'input_schema': {'type': 'object'}}, user=user,
        idempotency_key='http-w5-disabled-001')
    assert status == 503 and body['error']['code'] == 'HOST_NOT_READY', body
    status, body = v13_call(native_w5, 'mcp_servers.delete', {'name': 'sample'}, user=user,
                           idempotency_key='http-w5-no-admin-001')
    assert status == 403 and body['error']['code'] == 'BUSINESS_ACCESS_DENIED', body














def test_real_http_python_detection_and_disabled_actions_are_not_advertised(native_w5):
    import sys
    from pathlib import Path

    from agent_py_agent.tests.test_v13_w0_harness import v13_call

    status, body = v13_call(native_w5, 'custom_tools.python_detect', {}, user='business-alice')
    assert status == 200, body
    interpreters = body['data']['interpreters']
    assert any(row['path'] == str(Path(sys.executable).resolve()) for row in interpreters), body
    assert all(type(row['free_threaded']) is bool and row['version'] for row in interpreters)
    status, body = v13_call(native_w5, 'system.capabilities.extensions', {}, user='business-alice')
    assert status == 200, body
    supported = set(body['data']['supported_actions'])
    assert {'skills_pkg.upload_zip', 'custom_tools.python_detect'} <= supported
    assert not ({'custom_tools.create', 'custom_tools.update', 'custom_tools.delete', 'custom_tools.test',
                 'mcp_servers.create', 'mcp_servers.delete', 'mcp_servers.refresh'} & supported)
