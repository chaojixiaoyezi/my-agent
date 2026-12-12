"""隔离的 W2 judge 行为探针；所有模型均为显式内存替身。"""
from __future__ import annotations

import json
import multiprocessing
import socket
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.contracts.tool_approval import build_tool_approval_request
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.tooling.runtime_contracts import ToolCall
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store

CONFIG = {'enabled': True, 'max_calls_per_hour': 20, 'timeout_seconds': 2}






def current(h, row):
    return V13Store(h.home).get('policy_pending_index', row['approval_id'])


def response(decision='escalate', **usage):
    return ModelResponse(json.dumps({'decision': decision, 'reason': 'probe'}), 'probe', usage=usage)


def join(thread):
    assert isinstance(thread, threading.Thread)
    thread.join(10)
    assert not thread.is_alive()


def delegate_same(call, entry):
    return {'approval': {'approval_id': entry['approval_id'], 'state': call.params['decision']},
        'state': call.params['decision']}


































# 以下用真实 ActionPolicy、V13 CRUD、分段历史和原审批 binding 做组合回归。
def policy_request(h, arguments, *, command=False, boundary=None, approval='never', mode='auto'):
    from agent_py_agent.agent.tooling.action_policy import ActionPolicyRequest
    from agent_py_agent.agent.tooling.models import (
        ApprovalPolicy,
        EffectResolverPolicy,
        IdempotencyPolicy,
        ToolModelSpec,
        ToolRuntime,
        ToolRuntimePolicy,
        ToolRuntimeSnapshot,
    )
    name = 'run_command' if command else 'read_file'
    spec = ToolModelSpec(name, '隔离策略回归', {'type': 'object', 'properties': {
        'command': {'type': 'string'}, 'path': {'type': 'string'}, 'url': {'type': 'string'},
        'working_dir': {'type': 'string'}}, 'additionalProperties': False})
    effect = EffectResolverPolicy(strategy='command', command_parameter='command') if command else EffectResolverPolicy()
    runtime = ToolRuntime(spec, ToolRuntimePolicy(effect, approval_policy=ApprovalPolicy(mode=approval),
        idempotency_policy=IdempotencyPolicy(scope='operation')), SimpleNamespace(agent=h.host))
    snapshot = ToolRuntimeSnapshot('policy-run', (runtime,), frozenset({name}), (), None)
    call = ToolCall('policy-call', name, arguments, 'native', spec.schema_hash,
        'policy-run', 'policy-turn', 'policy-attempt', operation_id='policy-operation',
        idempotency_key='policy-call-key')
    return ActionPolicyRequest(call, snapshot, h.host.workspace_root, owner_scope_root=str(h.home),
        write_boundary=boundary or {}, approval_mode=mode, now=h.host.business_v13_clock())


def configured(h, **values):
    from agent_py_agent.agent.capability.runtime_config_reload import default_capability_config_path

    path = default_capability_config_path(h.host.home_paths.root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(f'{key}: {json.dumps(value)}\n' for key, value in values.items()), encoding='utf-8')
    return path






@pytest.mark.parametrize(('value', 'enabled'), [
    ('true', True), ('FALSE', False), ('Yes', True), ('no', False),
    ('" On "', True), ("'oFf'", False), ('1', True), ('0', False),
    ('"1"', True), ("'0'", False), (None, False),
])
def test_deployment_policy_switch_accepts_boolean_aliases_and_absence(tmp_path, value, enabled):
    from agent_py_agent.agent.capability.runtime_config_reload import (
        default_capability_config_path,
        deployment_capability_config,
    )

    path = default_capability_config_path(tmp_path)
    path.parent.mkdir()
    keys = ('command_approval_filter_enabled', 'target_scope_policy_enabled')
    content = ''.join(f'{key}: {value}\n' for key in keys) if value is not None else '# 默认值\n'
    path.write_text(content, encoding='utf-8')
    policy = deployment_capability_config(SimpleNamespace(root=tmp_path))
    assert all(getattr(policy, key) is enabled for key in keys)
