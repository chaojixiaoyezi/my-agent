"""W7 #78/#104：原生 HTTP 工作流主链与冷读/预检/外发幂等回归。"""
from __future__ import annotations

import copy
import json
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.business_spaces import v13_w7_playbooks as playbooks
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.tests import test_v13_w0_harness as harness
from agent_py_agent.tests.test_v13_w0_harness import (
    v13_call,
    v13_seed,
    v13_space,
)

v13_host = harness.v13_host
v13_native = harness.v13_native


# LLM: 测试永不落到开发者真实 HOME；fixture 和业务 Store 都在 pytest 临时目录。
# 函数用途: 隔离环境变量并禁止原生脚本或模型作为预检副作用。
@pytest.fixture(autouse=True)
def isolated_environment(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path / 'os-home'))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'agent-home'))


# LLM: 请求调用对象沿原已签发 context；假外部 provider 只用于测试其协议。
# 函数用途: 构造当前 owner 的可信直接调用对象。
def _call(host, action, params, *, key=None):
    from agent_py_agent.agent.gateway_parts import business_api as api
    from agent_py_agent.agent.gateway_parts.business_api_v13 import V13Call
    from agent_py_agent.agent.user_space.owner_resolver import (
        OwnerIdentity,
        home_paths_with_owner,
        resolve_owner_home,
    )
    if not host.home_paths.owner_id:
        host.home_paths = home_paths_with_owner(host.home_paths,
            resolve_owner_home(host.home_paths.root, OwnerIdentity.local_main()))
    context = api.bind_business_context(host, subject_id='playbooks-tester',
                                        authorize=lambda action, facts: True)
    services = api.BusinessServices(host)
    return V13Call(action, params, 'playbooks-' + uuid.uuid4().hex, services.owner_id,
                   'playbooks-tester', context, services, services.owner_home,
                   key or 'playbooks-' + uuid.uuid4().hex, None, lambda: 1793664000.0)


# LLM: 已冻结的错误名字不能在扩展目录复活，跨片路由只保留明确映射。
# 函数用途: 验证旧误名和泛 GraphQL 动作被原 HTTP 闭合入口拒绝。
def test_native_http_frozen_names_graphql_and_route_map(v13_native):
    for action in ('workflows.delete', 'workflows.scope.preview', 'workflows.scope.apply', 'graphql'):
        status, body = v13_call(v13_native, action, {}, user='business-alice')
        assert status == 400 and body['error']['code'] == 'UNSUPPORTED_ACTION', (action, body)
    assert playbooks.ROUTE_MAP['POST /api/v1/business-context/preview'].startswith('business_context.rules.preview')
    assert 'W11 #74' in playbooks.ROUTE_MAP['POST /api/v1/marketplace/install']


# LLM: 原脚本只是目录数据，源代码主动抛错证明发现与预检未执行它。
# 函数用途: 在原 ScriptStore 中创建一个有能力声明的固定脚本。
def _script(call, identity='isolate-endpoint', *, space_id=None, capability='isolate_host', vendor='NativeVendor', targets=()):
    from agent_py_agent.agent.assets.descriptor import AssetDescriptor
    from agent_py_agent.agent.assets.script_store import ScriptStore
    metadata = {'capabilities': capability if isinstance(capability, list) else [capability],
                'vendor_id': vendor, 'vendor_name': 'Native vendor',
                'input_schema': {'type': 'object', 'properties': {'host_id': {'type': 'string'}},
                                 'required': ['host_id'], 'additionalProperties': False},
                'risk_level': 'high', 'requires_approval': True}
    if space_id:
        metadata['space_id'] = space_id
    store = ScriptStore(call.owner_home)
    return store.save_script(AssetDescriptor.from_dict({'id': identity, 'kind': 'script', 'name': '隔离目标预检',
        'owner_id': call.owner_id, 'metadata': metadata, 'access_targets': list(targets)}), code="raise RuntimeError('must not execute')\n")


# LLM: 当前 owner 目录是原生来源；厂商字段大小写比较不能改变原声明。
# 函数用途: 覆盖脚本发现、能力/厂商筛选、分页和输入预检。
def test_live_script_discovery_and_schema_precheck(v13_host):
    call = _call(v13_host, 'live_actions.discover', {})
    _script(call)
    _script(call, 'another-script', capability='block_ip', vendor='AnotherVendor')
    page = playbooks.discover_live_actions(replace(call, params={'limit': 1}))
    assert page['next_cursor'] is not None and page['coverage'] == 'partial'
    second = playbooks.discover_live_actions(replace(call, params={'limit': 1, 'cursor': page['next_cursor']}))
    assert second['items'][0]['action_ref'] != page['items'][0]['action_ref']
    with pytest.raises(BusinessError) as invalid_cursor:
        playbooks.discover_live_actions(replace(call, params={'limit': 1, 'cursor': page['next_cursor'],
                                                              'vendor_id': 'NativeVendor'}))
    assert invalid_cursor.value.code == 'CURSOR_EXPIRED'
    by_vendor = playbooks.live_actions_by_vendor(replace(call, action='live_actions.by_vendor',
                                               params={'vendor_id': 'nativevendor'}))
    assert [row['source_ref'] for row in by_vendor['items']] == ['isolate-endpoint']
    by_cap = playbooks.live_actions_by_capability(replace(call, action='live_actions.by_capability',
                                                params={'capability': 'isolate_host'}))
    assert by_cap['items'] == by_vendor['items']
    good = replace(call, action='live_actions.dry_run', params={'action_ref': 'script:isolate-endpoint',
                                                              'inputs': {'host_id': 'host-1'}})
    result = playbooks.dry_run_live_action(good)
    assert result['valid'] and result['side_effects'] == 'none' and result['would_require_approval']
    bad = playbooks.dry_run_live_action(replace(good, params={**good.params, 'inputs': {}}))
    assert not bad['valid'] and bad['errors'][0]['code'] == 'INVALID_SCHEMA'
    bad = playbooks.dry_run_live_action(replace(good, params={**good.params, 'target': {'endpoint': 'unbound'}}))
    assert not bad['valid'] and not bad['scope_check']['in_scope']


def _prepare(call):
    from agent_py_agent.agent.gateway_parts.business_api_v13 import v13_call_frozen
    space = v13_call_frozen(call, 'spaces.create', {'name': '社区测试空间'},
                           idempotency_key='playbooks-community-space')
    return space['space_id']


# LLM: 目标由空间内固定脚本声明，额外 endpoint/url 不能跟着合法 ID 混入。
# 函数用途: 验证范围命中、未绑定空间、目标越界与附加字段逃逸。
def test_live_action_scope_checks_native_script_targets(v13_host):
    call = _call(v13_host, 'live_actions.dry_run', {})
    space_id = _prepare(call)
    _script(call, space_id=space_id, targets=[{'target_id': 'edr-api', 'type': 'http',
                                               'endpoint': 'https://declared.invalid/api'}])
    params = {'space_id': space_id, 'action_ref': 'script:isolate-endpoint',
              'inputs': {'host_id': 'h-1'}, 'target': {'target_id': 'edr-api'}}
    good = playbooks.dry_run_live_action(replace(call, params=params))
    assert good['valid'] and good['scope_check'] == {'in_scope': True, 'reasons': []}
    for target in ({'target_id': 'outside'}, {'target_id': 'edr-api', 'endpoint': 'https://outside.invalid/'},
                   {'target_id': 'edr-api', 'url': 'https://outside.invalid/'}):
        bad = playbooks.dry_run_live_action(replace(call, params={**params, 'target': target}))
        assert not bad['valid'] and not bad['scope_check']['in_scope']


# LLM: 真正插件安装表/manifest/目录参与读取，但不启用、不运行插件 wheel。
# 函数用途: 验证插件声明来源与停用可用性，不通过伪造 provider 给产品补目录。
def test_live_plugin_declarations_are_cold_read_from_native_catalog(v13_host):
    from agent_py_agent.agent.capability.package_provider import _owner_from_home
    from agent_py_agent.agent.plugin_install_store import PluginInstallStore
    from agent_py_agent.agent.plugin_installation import PluginInstallRequest
    from agent_py_agent.agent.plugin_package import inspect_plugin_package
    from agent_py_agent.tests.test_plugin_package import _bundle
    call = _call(v13_host, 'live_actions.discover', {})

    # LLM: 仅修改合成包声明，包内模块保留主动抛错的导入陷阱。
    # 函数用途: 将已有测试工具声明为有副作用动作。
    def declare(manifest):
        manifest['actions'][0]['name'] = 'isolate_host'
        manifest['default_action'] = 'isolate_host'
        manifest['tools'][0]['requested_effect'] = 'mutating'

    owner = _owner_from_home(call.owner_home)
    store = PluginInstallStore(owner)
    store.install(PluginInstallRequest(inspect_plugin_package(_bundle(change=declare)), 'plugin-test', 0))
    page = playbooks.discover_live_actions(call)
    rows = [row for row in page['items'] if row['source'] == 'plugin']
    assert len(rows) == 1 and rows[0]['capability'] == 'isolate_host'
    assert rows[0]['source_ref'] == 'sample-peek:read'
    assert not rows[0]['available'] and rows[0]['unavailable_reason'] == 'plugin_unavailable'
    assert not (owner.plugins_dir / 'environments').exists()


# LLM: 使用原 MCP 配置编译和原代理；现存目录容器只提供已发布事实，不连接服务。
# 函数用途: 验证 MCP 声明投影和跨 owner 快照拒用。
def test_live_mcp_uses_already_published_native_proxy(v13_host):
    from agent_py_agent.agent.tooling.mcp_client import MCPServerConfig, MCPToolInfo
    from agent_py_agent.agent.tooling.mcp_registration import build_proxy_tool
    call = _call(v13_host, 'live_actions.discover', {})
    config = MCPServerConfig.from_mapping('nativevendor', {'command': 'must-not-launch',
        'tool_effects': {'isolate_host': 'dangerous'}})
    client = SimpleNamespace(config=config)
    tool = build_proxy_tool(client, 'nativevendor', MCPToolInfo('isolate_host', '隔离声明',
        {'type': 'object', 'properties': {'host_id': {'type': 'string'}}, 'required': ['host_id']}))
    runtime = SimpleNamespace(model_spec=tool.model_spec, exposure=SimpleNamespace(model_visible=True),
                              availability=SimpleNamespace(available=True))
    v13_host.tools = SimpleNamespace(operation_owner_id=call.owner_id, tools={tool.model_spec.name: tool},
        runtime_snapshot=lambda: SimpleNamespace(runtimes=(runtime,)))
    page = playbooks.discover_live_actions(call)
    assert len(page['items']) == 1 and page['items'][0]['source'] == 'mcp'
    assert page['items'][0]['capability'] == 'isolate_host' and page['coverage'] == 'complete'
    v13_host.tools.operation_owner_id = 'local/user/other'
    page = playbooks.discover_live_actions(call)
    assert page['items'] == [] and page['coverage'] == 'partial'


# LLM: 此测试必须穿过实际通用终结口，不能手动调用 guard 代替接线。
# 函数用途: 证明合法 JSON 但跨目录的引用被终结为 JOB_RESULT_INVALID。


# LLM: 脏声明单列为覆盖不足；重复能力不应污染分页或看起来像多条真实动作。
# 函数用途: 验证坏能力过滤与重复结构声明去重。
def test_live_catalog_bad_declarations_are_partial_not_false_complete(v13_host):
    call = _call(v13_host, 'live_actions.discover', {})
    _script(call, capability=['isolate_host', 'isolate_host', 'bad capability'])
    v13_host.tools = SimpleNamespace(operation_owner_id=call.owner_id, tools={},
                                     runtime_snapshot=lambda: SimpleNamespace(runtimes=()))
    page = playbooks.discover_live_actions(call)
    assert len(page['items']) == 1 and page['coverage'] == 'partial'
    assert page['items'][0]['capability'] == 'isolate_host'
