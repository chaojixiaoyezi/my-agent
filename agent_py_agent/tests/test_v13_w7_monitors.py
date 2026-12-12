"""W7 监控规则的真实 HTTP、原生调度、耐久回执与 W8 证据回归。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.script_store_support import delivery_scheduler
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.plugin_host.contracts import DomainResult
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import thaw
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore as V13Store
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests import test_v13_w0_harness as harness

v13_native = harness.v13_native
v13_host = harness.v13_host


# LLM: 每条测试的 HOME 和 MY_AGENT_HOME 都隔离到 pytest 临时目录。
# 函数用途: 阻止测试读取或写入真实用户运行账。
@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'os-home'))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'agent-home'))






# LLM: 测试参数是静态数据，不驱动产品中的专用分支。
# 函数用途: 构造最小真实规则参数。
def _draft(sid=None):
    result = {'name': '固定检测规则', 'severity': 'high', 'query': {'language': 'sql', 'text': 'SELECT 1'}}
    if sid is not None:
        result['space_id'] = sid
    return result




# LLM: HTTP 身份经真实认证头进入，不把身份塞进 params。
# 函数用途: 调用 W0 共享 HTTP harness。
def _wire(server, action, params, *, key=None, revision=None, user='business-alice'):
    return harness.v13_call(server, action, params, user=user,
        idempotency_key=key, expected_revision=revision)


# LLM: W8 冻结字段嵌入测试，CI 不依赖任务目录、外部JSON或未同步的 W8 模块。
# 函数用途: 返回种子必须完整包含的规范记录字段。
def _seed_fields(collection):
    fields = {
        'soc_alerts': 'alert_id space_id title description severity status verdict ai_confidence disposition '
            'rule_id source external_ref entities techniques assignee case_id tags evidence_refs acknowledged_at '
            'resolved_at revision created_at updated_at owner_id',
        'soc_feedback': 'override_id alert_id space_id rule_id original_verdict override_verdict reason analyst '
            'source created_at owner_id revision updated_at',
        'soc_cases': 'case_id space_id title description severity status assignee alert_ids merged_into tags '
            'custom_values closed_at revision created_at updated_at owner_id',
        'detection_baselines': 'baseline_id space_id rule_id metric value window revision created_at updated_at owner_id',
        'assistant_agents': 'space_id owner_id agent_id purpose revision created_at updated_at',
    }
    return set(fields[collection].split())


# LLM: 共享夹具已创建真实用户空间；源记录以该真实 owner 身份写入。
# 函数用途: 取得 HTTP 测试用户的规范 owner home。
def _http_owner(native):
    return resolve_owner_home(native[1].home_paths.root,
        OwnerIdentity.provider_user('feishu', 'business-alice'))




# LLM: 使用原v13 dispatcher和Store写入真实规则，绑定不改闭合HTTP DTO或赋予执行权。
# 函数用途: 验证v13镜像把script_id写为结构化监控依赖。
def test_native_mirror_exposes_structured_script_binding(v13_native):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor
    sid = harness.v13_space(v13_native)
    home = _http_owner(v13_native).home_dir
    ScriptStore(home).save_script(AssetDescriptor(id='collect', kind='script', name='采集'), 'print(1)')
    status, body = _wire(v13_native, 'monitors.rules.create', {**_draft(sid), 'script_id': 'collect',
        'enabled': True, 'schedule': {'kind': 'every', 'every_seconds': 600}}, key='v15-structured-ref')
    assert status == 200, body
    result = get_monitor_descriptor(home, body['data']['rule']['scheduler_job_id'])
    assert result['refs'] == [{'kind': 'script', 'id': 'collect'}]
    assert result['metadata']['alias'] == '固定检测规则'




# LLM: 相同规则版本不能因其它规则写入而冲突，旧记录 CAS 不能更改调度。
# 函数用途: 验证更新、启停、schedule 移除/重建和最终删除的 HTTP 闭环。
def test_update_cas_and_scheduler_job_follows(v13_native):
    sid = harness.v13_space(v13_native)
    params = {**_draft(sid), 'enabled': True, 'schedule': {'kind': 'every', 'every_seconds': 600}}
    status, created = _wire(v13_native, 'monitors.rules.create', params, key='monitor-create-update-key')
    assert status == 200, created
    rule = created['data']['rule']
    other_status, other = _wire(v13_native, 'monitors.rules.create', _draft(sid), key='monitor-unrelated-rule')
    assert other_status == 200, other
    owner = _http_owner(v13_native)
    repo = delivery_scheduler(owner.home_dir, owner.owner_id)
    for patch, expected_status in [({'enabled': False}, 'paused'),
                                   ({'schedule': {'kind': 'cron', 'expression': '*/15 * * * *', 'timezone': 'UTC'}}, 'paused'),
                                   ({'enabled': True, 'name': '更新后规则'}, 'active')]:
        key = 'monitor-update-' + uuid.uuid4().hex
        old_revision = rule['revision']
        status, result = _wire(v13_native, 'monitors.rules.update', {'rule_id': rule['rule_id'], **patch},
                                key=key, revision=old_revision)
        assert status == 200, result
        rule = result['data']['rule']
        assert repo.get_job(rule['scheduler_job_id'])['status'] == expected_status
        status, replay = _wire(v13_native, 'monitors.rules.update', {'rule_id': rule['rule_id'], **patch},
                                key=key, revision=old_revision)
        assert status == 200 and replay['data'] == result['data'], replay
        before = repo.get_job(rule['scheduler_job_id'])
        status, stale = _wire(v13_native, 'monitors.rules.update', {'rule_id': rule['rule_id'], 'enabled': False},
                               key='monitor-stale-' + uuid.uuid4().hex, revision=old_revision)
        assert status == 409 and stale['error']['code'] == 'REVISION_CONFLICT', stale
        assert repo.get_job(rule['scheduler_job_id']) == before
    job = repo.get_job(rule['scheduler_job_id'])
    assert job['schedule']['kind'] == 'cron' and '更新后规则' in job['prompt']
    old_job_id = rule['scheduler_job_id']
    status, removed = _wire(v13_native, 'monitors.rules.update', {'rule_id': rule['rule_id'], 'schedule': None},
                            key='monitor-remove-schedule', revision=rule['revision'])
    assert status == 200 and removed['data']['rule']['scheduler_job_id'] is None, removed
    assert repo.get_job(old_job_id, include_deleted=True)['status'] == 'deleted'
    rule = removed['data']['rule']
    status, rebuilt = _wire(v13_native, 'monitors.rules.update', {'rule_id': rule['rule_id'],
        'schedule': {'kind': 'every', 'every_seconds': 900}}, key='monitor-rebuild-schedule', revision=rule['revision'])
    assert status == 200, rebuilt
    rule = rebuilt['data']['rule']
    assert len(repo.list_jobs()[0]) == 1
    status, deleted = _wire(v13_native, 'monitors.rules.delete', {'rule_id': rule['rule_id']},
                             key='monitor-delete-after-update', revision=rule['revision'])
    assert status == 200 and deleted['data']['deleted'] is True, deleted
    assert repo.list_jobs()[0] == []




# LLM: 原始示例必须成功，分页必须绑定标签筛选与源版本。
# 函数用途: 验证 list 示例参数、所有过滤与游标篡改/过期。
def test_rules_list_example_params_and_filters(v13_native):
    sid = harness.v13_space(v13_native)
    for index in range(3):
        status, body = _wire(v13_native, 'monitors.rules.create', {**_draft(sid), 'name': '规则' + str(index),
            'tags': ['host'], 'mitre_techniques': ['T1059.001'], 'enabled': index == 0},
            key='monitor-list-create-' + str(index))
        assert status == 200, body
    status, example = _wire(v13_native, 'monitors.rules.list', {'space_id': sid, 'limit': 50})
    assert status == 200 and example['error'] is None and len(example['data']['items']) == 3, example
    filtered = {'space_id': sid, 'enabled': True, 'severity': 'high', 'tag': 'host',
                'mitre_technique': 'T1059.001', 'origin': 'manual'}
    status, body = _wire(v13_native, 'monitors.rules.list', filtered)
    assert status == 200 and len(body['data']['items']) == 1, body
    status, page = _wire(v13_native, 'monitors.rules.list', {'space_id': sid, 'limit': 1})
    assert status == 200 and page['data']['next_cursor'], page
    cursor = page['data']['next_cursor']
    for changed in [{'space_id': sid, 'limit': 1, 'tag': 'host', 'cursor': cursor},
                    {'space_id': sid, 'limit': 1, 'cursor': 'invalid'}]:
        status, error = _wire(v13_native, 'monitors.rules.list', changed)
        assert status == 410 and error['error']['code'] == 'CURSOR_EXPIRED', error


# LLM: 其它 owner 的 ID 不泄露存在信息，必须与缺记录一致。
# 函数用途: 真实 HTTP 验证跨 owner 读取为 404。
def test_rule_get_and_cross_owner_404(v13_native):
    sid = harness.v13_space(v13_native)
    status, body = _wire(v13_native, 'monitors.rules.create', _draft(sid), key='monitor-owner-create-key')
    assert status == 200, body
    rule_id = body['data']['rule']['rule_id']
    for user, rid in [('business-bob', rule_id), ('business-alice', 'absent')]:
        status, error = _wire(v13_native, 'monitors.rules.get', {'rule_id': rid}, user=user)
        assert status == 404 and error['error']['code'] == 'RESOURCE_NOT_FOUND', error


























































# LLM: HTTP 错误须保留标准失败信封，参数错误不能进入领域产生副作用。
# 函数用途: 验证 schema、引用缺失、幂等冲突及未知动作的真实运输错误码。
def test_http_error_envelopes(v13_native):
    sid = harness.v13_space(v13_native)
    rows = [('monitors.rules.create', _draft(sid), None, 400, 'INVALID_SCHEMA'),
            ('monitors.rules.create', {**_draft(sid), 'unexpected': True}, 'monitor-closed-schema', 400, 'INVALID_SCHEMA'),
            ('monitors.rules.create', {**_draft(sid), 'script_id': 'absent'}, 'monitor-missing-script', 404, 'RESOURCE_NOT_FOUND'),
            ('monitors.rules.test', {}, 'monitor-exactly-one-key', 400, 'INVALID_SCHEMA'),
            ('monitors.unknown', {}, None, 400, 'UNSUPPORTED_ACTION')]
    for action, params, key, expected_status, code in rows:
        status, body = _wire(v13_native, action, params, key=key)
        assert status == expected_status and body['error']['code'] == code, body
        assert body['state'] == 'failed' and body['data'] == {}
    status, created = _wire(v13_native, 'monitors.rules.create', _draft(sid), key='monitor-http-conflict')
    assert status == 200, created
    status, conflict = _wire(v13_native, 'monitors.rules.create', {**_draft(sid), 'name': '另一个名称'},
                             key='monitor-http-conflict')
    assert status == 409 and conflict['error']['code'] == 'IDEMPOTENCY_CONFLICT', conflict
