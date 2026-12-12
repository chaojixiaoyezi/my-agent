"""角色覆盖沿原加载器生效，能力继承必须显式选择；服务测试使用隔离 owner。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.role_templates import (
    load_role_template_store,
    role_template_detail_text,
    role_template_index_text,
)


def _role_file(directory, payload):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (payload['id'] + '.json')
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path


def test_partial_overlay_inherits_text_but_not_capabilities(tmp_path):
    directory = tmp_path / 'roles'
    _role_file(directory, {'id': 'coordinator', 'prompt_zh': '只改这段说明'})
    base = load_role_template_store().get('coordinator')
    store = load_role_template_store(directory)
    role = store.get('coordinator')
    assert not store.issues
    assert role.prompt_zh == '只改这段说明'
    assert role.output_contract_zh == base.output_contract_zh
    assert role.use_when_zh == base.use_when_zh
    assert role.can_write is False
    assert role.can_spawn_children is False
    assert role.default_tools == []


def test_capability_inheritance_requires_explicit_true(tmp_path):
    directory = tmp_path / 'roles'
    _role_file(directory, {'id': 'coordinator', 'prompt_zh': '继承', 'inherit_capabilities': True})
    role = load_role_template_store(directory).get('coordinator')
    base = load_role_template_store().get('coordinator')
    assert role.can_spawn_children is True
    assert role.can_write is True
    assert role.default_tools == base.default_tools
    _role_file(directory, {'id': 'coordinator', 'inherit_capabilities': True, 'can_write': False})
    assert load_role_template_store(directory).get('coordinator').can_write is False


def test_disabled_role_is_absent_and_explicit_spawn_rejected(tmp_path):
    directory = tmp_path / 'roles'
    _role_file(directory, {'id': 'worker', 'disabled': True})
    store = load_role_template_store(directory)
    assert not store.issues
    assert store.get('worker') is None
    assert 'worker' not in {role.id for role in store.all()}
    assert '- worker:' not in role_template_index_text(directory)
    assert '- worker:' not in role_template_detail_text(directory, roles=['tester'])
    manager = SubAgentManager(tmp_path / 'runs', role_template_dirs=[directory])
    with pytest.raises(ValueError) as caught:
        manager.create_run(goal='不得派发被禁用角色', role='worker')
    assert caught.value.error_code == 'STATE_CONFLICT'
    assert caught.value.template_id == 'worker'


def test_corrupt_owner_json_keeps_builtin_and_reports_issue(tmp_path):
    directory = tmp_path / 'roles'
    directory.mkdir()
    (directory / 'worker.json').write_text('{broken', encoding='utf-8')
    store = load_role_template_store(directory)
    assert store.get('worker').source == 'builtin'
    assert len(store.issues) == 1
    assert store.issues[0].source_path.endswith('worker.json')


def test_legacy_complete_enough_template_keeps_safe_capability_defaults(tmp_path):
    base = load_role_template_store().get('coordinator')
    payload = {key: getattr(base, key) for key in (
        'id', 'name_zh', 'summary_zh', 'scope', 'handles_multiple_targets',
        'use_when_zh', 'output_contract_zh',
    )}
    directory = tmp_path / 'roles'
    _role_file(directory, payload)
    role = load_role_template_store(directory).get('coordinator')
    assert role.can_write is False
    assert role.can_spawn_children is False
    assert role.default_tools == []












































def test_gateway_http_w4_preview_uses_real_route(w4_registry, tmp_path, monkeypatch):
    from agent_py_agent.tests import test_v13_w0_harness as harness

    # 复用真实 fixture 的生成器，不自建运输层或伪造返回值。
    server_fixture = harness.v13_native.__wrapped__(tmp_path, monkeypatch)
    native = next(server_fixture)
    try:
        status, body = harness.v13_call(native, 'agent_prompts.preview', {
            'role': 'worker', 'prompt': 'HTTP真实往返正文', 'wrapup': 'HTTP收尾',
        }, user='business-alice')
        assert status == 200 and body['error'] is None, body
        assert 'HTTP真实往返正文' in body['data']['rendered_detail']
        assert 'HTTP收尾' in body['data']['rendered_detail']
    finally:
        with pytest.raises(StopIteration):
            next(server_fixture)
