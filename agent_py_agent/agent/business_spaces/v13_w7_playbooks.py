"""W7 剧本模板、空间草案、零执行预检与社区交换。

模型只生成未保存定义；预检只消费冻结 preview 与现有声明，不创建 Agent、
启动服务、调用工具或直连网络。社区外发沿宿主 provider，重放不重复外发。
"""
from __future__ import annotations

import hashlib
import re

from ..assets.script_store import ScriptStore
from ..plugin_host.contracts import DomainResult
from ..plugin_host.errors import HostAPIError
from ..plugin_host.schemas import canonical_json, thaw, validate_object
from ..tooling.input_schema import validate_tool_input
from .v13_store import _page_rows, v13_store_for

ROUTE_MAP = {
    'POST /api/v1/business-context/preview': 'business_context.rules.preview (W11 #100)',
    'GET /api/v1/live-actions': 'live_actions.discover',
    'GET /api/v1/live-actions/by-capability/{capability}': 'live_actions.by_capability',
    'GET /api/v1/live-actions/by-vendor/{vendorId}': 'live_actions.by_vendor',
    'POST /api/v1/live-actions/dry-run': 'live_actions.dry_run',
    'POST /graphql': 'unsupported: closed ActionSpec; use specific actions',
    'GET /api/v1/marketplace/installed': 'spaces.packages.catalog / spaces.packages.list',
    'POST /api/v1/marketplace/install': 'unsupported: retired (W11 #74)',
}


# LLM: 摘要绑定 JSON 意图，不是权限或执行证据。
# 函数用途: 生成稳定的操作和快照标识。
def _digest(value):
    return hashlib.sha256(canonical_json(value).encode('utf-8')).hexdigest()


# LLM: 冻结动作可能返回 DomainResult，不把领域数据误当信封。
# 函数用途: 取得领域返回的独立 JSON 数据。
def _data(value):
    return thaw(value.data if isinstance(value, DomainResult) else value)


# LLM: 空间只来自原领域，不从输入 ID 自授范围。
# 函数用途: 解析本次明确或默认空间。
def _space(call):
    from .v13_w7_simulation_sessions import resolve_space
    return _data(resolve_space(call))


# LLM: 分页绑定主体、空间、筛选与完整投影，不写集合或回执。
# 函数用途: 为只读目录生成防篡改快照游标。
def _page(call, rows, *, partial=False):
    filters = {key: value for key, value in call.params.items() if key not in ('cursor', 'limit')}
    result = _page_rows(rows, [str(call.owner_home), call.owner_id, call.subject_id, call.action, filters, rows],
                        cursor=call.params.get('cursor'), limit=call.params.get('limit', 50))
    if partial:
        result['coverage'] = 'partial'
    return result


# LLM: 没有输入 schema 的老脚本只接受原 io_contract 所声明的输入名。
# 函数用途: 读取或合成固定脚本的闭合输入 schema。
def _script_schema(row):
    schema = row.get('metadata', {}).get('input_schema')
    if isinstance(schema, dict) and schema.get('type') == 'object':
        return schema
    names = row.get('io_contract', {}).get('inputs', [])
    return {'type': 'object', 'properties': {name: {} for name in names},
            'required': list(names), 'additionalProperties': False}


# LLM: 能力名必须是原声明的结构标识，不从描述文本或固定厂商词表推断。
# 函数用途: 将一条来源声明投影为可发现的实时动作。
def _live_row(source, source_ref, capability, name, schema, *, vendor_id=None,
              vendor_name=None, risk='high', approval=True, available=True, reason=None):
    from ..gateway_parts.business_api_v13 import v13_schema
    if not isinstance(capability, str) or re.fullmatch(r'[a-z][a-z0-9_]{0,31}', capability) is None:
        return None
    if risk not in ('low', 'medium', 'high', 'critical'):
        risk = 'high'
    row = {'action_ref': source + ':' + source_ref, 'capability': capability,
           'vendor_id': vendor_id, 'vendor_name': vendor_name, 'display_name': name,
           'source': source, 'source_ref': source_ref, 'input_schema': schema, 'risk_level': risk,
           'requires_approval': approval, 'available': available, 'unavailable_reason': reason}
    try:
        return validate_object(row, v13_schema({'$ref': '#/$defs/V13LiveAction'}))
    except HostAPIError:
        return None


# LLM: 插件目录只冷读本人和原公共安装，不初始化插件进程或取得执行权。
# 函数用途: 用原 PluginManagement 读取公开动作和对应工具声明。
def _plugin_rows(call):
    from ..capability.package_provider import _owner_from_home
    from ..path_access_policy import PathAccessPolicy
    from ..plugin_install_store import PluginInstallStore
    from ..plugin_management import PluginManagement, PluginManagementContext
    from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home
    owner = _owner_from_home(call.owner_home)
    context = PluginManagementContext(owner, call.subject_id, 'business', '', None, owner.home_dir,
        PathAccessPolicy.from_values(mode='normal', owner_scope_root=owner.home_dir),
        False, bool(getattr(call.context.host.config, 'enable_plugins', False)))
    manager = PluginManagement(context)
    catalog = manager.catalog()
    own = manager.installations.snapshot()
    public = (() if owner.identity == OwnerIdentity.local_main() else
              PluginInstallStore(resolve_owner_home(owner.root, OwnerIdentity.local_main())).snapshot())
    entries = {(row.manifest.plugin_id, row.installation_ref): row
               for row in (*own, *(row for row in public if row.installation_scope == 'public'))}
    rows, partial = [], False
    for plugin in catalog.plugins:
        entry = entries.get((plugin.plugin_id, plugin.installation_ref))
        if entry is None:
            continue
        tools = {tool.name: tool for tool in entry.manifest.tools}
        for action in plugin.actions:
            tool = tools.get(action.target) if action.kind == 'tool' else None
            if tool is None or tool.requested_effect == 'read_only':
                continue
            available = plugin.enabled and context.enabled and action.available
            row = _live_row('plugin', plugin.plugin_id + ':' + tool.name, action.name, action.summary,
                            tool.input_schema, vendor_id=plugin.plugin_id, vendor_name=plugin.plugin_id,
                            available=available, reason=None if available else 'plugin_unavailable')
            if row is not None:
                rows.append(row)
            else:
                partial = True
    return rows, partial


# LLM: 只读取现存授权快照和原代理，不连服务、不从名称前缀猜来源。
# 函数用途: 投影已发布 MCP 工具的原声明与可用性。
def _mcp_rows(call):
    from ..tooling.mcp_registration import MCPProxyTool
    registry = getattr(call.context.host, 'tools', None)
    if registry is None or registry.operation_owner_id != call.owner_id:
        return [], True
    snapshot = registry.runtime_snapshot()
    rows, partial = [], False
    for runtime in snapshot.runtimes:
        spec = runtime.model_spec
        tool = registry.tools.get(spec.name)
        if (not isinstance(tool, MCPProxyTool) or spec.hints.provider_id.startswith(('plugin:', 'package:'))
                or not runtime.exposure.model_visible):
            continue
        effect = tool.client.config.effect_for_tool(tool.remote_tool)
        if effect == 'read_only':
            continue
        available = runtime.availability.available
        row = _live_row('mcp', spec.name, tool.remote_tool, tool.remote_tool, spec.input_schema,
                        vendor_id=tool.client.config.name, vendor_name=tool.client.config.name,
                        available=available, reason=None if available else 'mcp_unavailable')
        if row is not None:
            rows.append(row)
        else:
            partial = True
    return rows, partial


# LLM: 来源失败不能变成空目录的完整成功；错误由运输层按只读失败处理。
# 函数用途: 汇总固定脚本、插件和既有 MCP 真实声明。
def _live_actions(call):
    from ..gateway_parts.business_api_v13 import v13_require_access
    v13_require_access(call)
    if call.params.get('space_id'):
        _space(call)
    rows, partial = [], False
    for script in ScriptStore(call.owner_home).list_scripts():
        if script.get('owner_id') not in ('', call.owner_id, None):
            continue
        meta = script.get('metadata', {})
        capabilities = meta.get('capabilities', [])
        if not isinstance(capabilities, list):
            partial = True
            continue
        risk = meta.get('risk_level', 'high' if script.get('access_targets') or script.get('credential_refs') else 'low')
        approval = meta.get('requires_approval')
        approval = approval if type(approval) is bool else risk in ('high', 'critical')
        for capability in capabilities:
            enabled = script.get('enabled', True)
            row = _live_row('script', script['id'], capability, script['name'], _script_schema(script),
                            vendor_id=meta.get('vendor_id'), vendor_name=meta.get('vendor_name'),
                            risk=risk, approval=approval, available=enabled,
                            reason=None if enabled else 'script_disabled')
            if row is not None:
                rows.append(row)
            else:
                partial = True
    plugins, plugins_partial = _plugin_rows(call)
    rows.extend(plugins)
    mcp, mcp_partial = _mcp_rows(call)
    rows.extend(mcp)
    unique = {(row['action_ref'], row['capability']): row for row in rows}
    return [unique[key] for key in sorted(unique)], partial or plugins_partial or mcp_partial


# LLM: 两个专用筛选动作共用原声明投影，筛选只读取结构字段。
# 函数用途: 按 capability 与不区分大小写的 vendor_id 分页发现动作。
def discover_live_actions(call):
    rows, partial = _live_actions(call)
    rows = [row for row in rows
            if (not call.params.get('capability') or row['capability'] == call.params['capability'])
            and (not call.params.get('vendor_id') or (row['vendor_id'] or '').casefold() == call.params['vendor_id'].casefold())]
    return _page(call, rows, partial=partial)


# LLM: 仅精确筛选声明能力，不改变就绪性或授权。
# 函数用途: 提供按能力发现的冻结命名处理器。
def live_actions_by_capability(call):
    return discover_live_actions(call)


# LLM: 厂商比较仅规范大小写，不扩展别名或猜厂商。
# 函数用途: 提供按厂商发现的冻结命名处理器。
def live_actions_by_vendor(call):
    return discover_live_actions(call)


def _scoped_targets(call, space_id):
    result = []
    linked = {row.get('script_id') for row in v13_store_for(call).list('monitor_rules')
              if row.get('owner_id') == call.owner_id and row.get('space_id') == space_id}
    for script in ScriptStore(call.owner_home).list_scripts():
        meta = script.get('metadata', {})
        if script.get('owner_id') not in ('', call.owner_id, None) or not script.get('enabled', True):
            continue
        if (meta.get('space_id') == space_id or space_id in meta.get('space_ids', [])
                or script['id'] in linked):
            result.extend(script.get('access_targets', []))
            result.extend(script.get('data_sources', []))
    return result


# LLM: 目标必须精确命中原空间绑定；任意 endpoint 或空 ID 不能扩大范围。
# 函数用途: 在不联系目标系统的前提下检查实时动作目标范围。
def _scope_check(call, selected):
    target = call.params.get('target')
    if target is None:
        return {'in_scope': True, 'reasons': []}
    if not target:
        return {'in_scope': False, 'reasons': ['目标缺少可核验的范围标识']}
    if not call.params.get('space_id'):
        return {'in_scope': False, 'reasons': ['目标检查需要明确业务空间']}
    space = _space(call)
    allowed = _scoped_targets(call, space['space_id'])
    keys = ('target_id', 'datasource_id', 'source_id', 'endpoint', 'host_id', 'host', 'ip', 'url')
    matches = []
    for row in allowed:
        fields = {**row.get('extra', {}), **row.get('query_scope', {}), **row}
        if 'source_id' in fields:
            fields['datasource_id'] = fields['source_id']
        if (any(key in target and target[key] == fields.get(key) for key in keys)
                and all(key in fields and value == fields[key] for key, value in target.items())):
            matches.append(row)
    return {'in_scope': bool(matches), 'reasons': [] if matches else ['目标不在该空间已声明的数据源或访问范围']}


# LLM: Schema 和范围只做纯预检；目录可见不签发执行或审批许可。
# 函数用途: 返回逐字段输入错误、范围结论及原审批要求。
def dry_run_live_action(call):
    rows, partial = _live_actions(call)
    selected = next((row for row in rows if row['action_ref'] == call.params['action_ref']), None)
    if selected is None:
        raise HostAPIError('RESOURCE_NOT_FOUND', 404)
    validation = validate_tool_input(call.params['inputs'], selected['input_schema'])
    errors = [{'path': issue.path[:256], 'code': 'INVALID_SCHEMA',
               'message': ('输入不符合 ' + issue.keyword)[:512]} for issue in validation.issues[:100]]
    if not selected['available']:
        errors.append({'path': '$', 'code': 'HOST_NOT_READY', 'message': '原动作当前不可用'})
    scope = _scope_check(call, selected)
    return {'action_ref': selected['action_ref'], 'valid': not errors and scope['in_scope'],
            'errors': errors[:100], 'scope_check': scope,
            'would_require_approval': selected['requires_approval'], 'side_effects': 'none'}
