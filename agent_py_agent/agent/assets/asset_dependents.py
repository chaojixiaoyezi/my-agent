"""资产清单的只读依赖和L1投影；不执行资产或授予权限。"""
from __future__ import annotations

from dataclasses import fields

from .asset_metadata import (
    normalize_member_of,
    normalize_trigger_matchers,
    strip_host_managed_metadata,
)
from .descriptor import AssetDescriptor
from .monitor_adapter import list_monitor_descriptors, list_monitor_refs
from .pitfalls import read_known_pitfalls
from .revision_history import get_draft, latest_version, list_versions
from .script_store import ScriptStore
from .skill_adapter import list_owner_skill_descriptors
from .topology import build_asset_topology
from .workflow_store import WorkflowStore


class AssetActionError(ValueError):
    """携带结构化错误与恢复所需的字段，不按展示文案分支。"""

    # LLM: 错误码属于工具合同，不把普通说明当状态。
    # 函数用途: 保存机器可读动作失败。
    def __init__(self, code, data=None):
        self.code, self.data = code, {'error_code': code, **(data or {})}
        super().__init__(code)


# LLM: 模型元数据不含宿主字段；归属和匹配提示只归一化，不授权。
# 函数用途: 清理并规范保存请求的metadata。
def model_metadata(value):
    clean, stripped = strip_host_managed_metadata(value)
    if 'member_of' in clean:
        clean['member_of'] = normalize_member_of(clean['member_of'])
    if 'trigger_matchers' in clean:
        clean['trigger_matchers'] = normalize_trigger_matchers(clean['trigger_matchers'])
    return clean, stripped


# LLM: 列表投影的代码、路径等不是描述符字段，不能送进严格拓扑codec。
# 函数用途: 取得独立的标准描述符字典。
def _descriptor(value):
    names = {field.name for field in fields(AssetDescriptor)} | {'schema_version'}
    return {key: item for key, item in value.items() if key in names}


# LLM: 每类清单读取一次，不扫历史或实例化重型Agent；所有根来自工具绑定。
# 函数用途: 生成拓扑使用的当前资产清单。
def inventory(owner_home, *, workspace_root=None, skill_snapshot=None):
    scripts = ScriptStore(owner_home, workspace_root=workspace_root).list_scripts()
    workflows = [item.descriptor.to_dict() for item in WorkflowStore(owner_home, workspace_root=workspace_root).list_workflows()]
    skills = list_owner_skill_descriptors(owner_home, workspace_root=workspace_root, skill_snapshot=skill_snapshot)
    monitors = list_monitor_descriptors(owner_home)
    return [_descriptor(row) for row in [*scripts, *workflows, *skills, *monitors]]


# LLM: 只沿结构化拓扑边反向查询；未来拓扑新增关系不要求维护另一份关系枚举。
# 函数用途: 返回真正引用目标的资产，而非模型自报used_by。
def dependents(owner_home, kind, asset_id, *, workspace_root=None, skill_snapshot=None, descriptors=None):
    rows = inventory(owner_home, workspace_root=workspace_root, skill_snapshot=skill_snapshot) if descriptors is None else descriptors
    graph = build_asset_topology(rows)
    nodes = {node['key']: node for node in graph['nodes']}
    target = f'{kind}:{asset_id}'
    sources = {edge['from'] for edge in graph['edges'] if edge['to'] == target and edge['from'] != target}
    return [{'kind': nodes[key]['kind'], 'id': nodes[key]['id'], 'name': nodes[key]['name']}
            for key in sorted(sources) if key in nodes and not nodes[key].get('missing')]


# LLM: 原Store仍负责锁内CAS，这个预检只要求共享资产必须显式带revision。
# 函数用途: 对有依赖资产的无CAS更新返回结构化拒绝。
def require_revision(owner_home, kind, asset_id, current_revision, expected_revision, *, workspace_root=None, skill_snapshot=None):
    if expected_revision is not None:
        return
    used = dependents(owner_home, kind, asset_id, workspace_root=workspace_root, skill_snapshot=skill_snapshot)
    if used:
        raise AssetActionError('ASSET_REVISION_REQUIRED', {'current_revision': current_revision,
            'dependents': [{key: row[key] for key in ('kind', 'id')} for row in used]})


# LLM: 版本只加载五条元信息，count取无删号发布序列的最新编号；不加载全量blob。
# 函数用途: 生成两个get共用的L1字段。
def asset_projection(owner_home, kind, asset_id, metadata, *, workspace_root=None, skill_snapshot=None):
    latest = latest_version(owner_home, kind, asset_id)
    return {'used_by': dependents(owner_home, kind, asset_id, workspace_root=workspace_root, skill_snapshot=skill_snapshot),
            'known_pitfalls': read_known_pitfalls(owner_home, kind, asset_id, limit=5),
            'versions': {'latest': latest['version'] if latest else 0, 'count': latest['version'] if latest else 0,
                         'recent': list_versions(owner_home, kind, asset_id, limit=5)},
            'trigger_matchers': normalize_trigger_matchers(metadata.get('trigger_matchers')),
            'member_of': normalize_member_of(metadata.get('member_of')), 'source_system': metadata.get('source_system', '')}


# LLM: 沿唯一描述符适配公开列表refs；只认准确workflow身份，不写绑定或升级。
#   轻量投影与完整描述符的refs和绑定字段相同（真实数据与10倍监控逐个核对过），workflow get/impact/保存共用。
# 函数用途: 为基础工作流及隐藏组合返回真实监控绑定。
def bound_monitors(owner_home, workflow_id):
    result = []
    for row in list_monitor_refs(owner_home):
        metadata = row.get('metadata') if isinstance(row.get('metadata'), dict) else {}
        binding = metadata.get('workflow_binding')
        binding = binding if isinstance(binding, dict) else {}
        workflows = set(metadata['asset_refs'].get('workflows', []))
        if isinstance(binding.get('workflow_id'), str):
            workflows.add(binding['workflow_id'])
        for key in ('base_target', 'execution_target'):
            target = metadata.get(key)
            if isinstance(target, dict) and target.get('kind') == 'workflow':
                workflows.add(target.get('asset_id'))
        composition = metadata.get('composition')
        if isinstance(composition, dict):
            workflows.add(composition.get('base_workflow_id'))
        if workflow_id not in workflows:
            continue
        item = {'monitor_id': row['id']}
        alias = binding.get('alias', metadata.get('alias', row.get('alias')))
        if isinstance(alias, str):
            item['alias'] = alias
        result.append(item)
    return result


# LLM: 只读W1草稿元信息和当前方法清单，历史正文不注入稳定提示。
# 函数用途: 给workflow get补充绑定方法、草稿和监控投影。
def workflow_projection(owner_home, definition, *, workspace_root=None, skill_snapshot=None):
    asset_id = definition.descriptor.id
    result = asset_projection(owner_home, 'workflow', asset_id, definition.descriptor.metadata,
                              workspace_root=workspace_root, skill_snapshot=skill_snapshot)
    rows = inventory(owner_home, workspace_root=workspace_root, skill_snapshot=skill_snapshot)
    refs = definition.descriptor.refs.to_dict()
    result['bound_methods'] = [{key: row[key] for key in ('kind', 'id', 'name', 'summary')}
        for row in rows if row['kind'] in ('script', 'skill', 'workflow') and row['id'] in refs.get(row['kind'] + 's', [])]
    draft = get_draft(owner_home, 'workflow', asset_id)
    result['draft'] = {'exists': draft is not None}
    if draft is not None:
        result['draft'].update({key: draft.get(key) for key in ('updated_at', 'base_version')})
    result['monitors'] = bound_monitors(owner_home, asset_id)
    return result


# ---------------------------------------------------------------------------------------------------------------------
# P1-4（用户 12-09 决定）：已有固定脚本/工作流的逻辑改动、删除、回滚、改 skill 绑定默认要用户批准；监控级"允许自修"
#   (job 顶层 allow_self_repair=true) 覆盖到的资产可由 agent 自己修。描述同步、新建资产、临时脚本提升不受此门限制。
#   批准只认两种事实：本轮是用户消息轮且 change_basis 逐字出现在用户本轮消息里；或用到该资产的每个监控都开了自修。
#   宿主无法判断语义，前台轮里引用是否真表示同意由模型按工具说明负责；无人值守轮（监控、后台、修复唤醒）没有用户消息，
#   一律过不了第一条，这是硬保证。判定只读资产目录与调度账本，在任何存储锁之外算好，再交给写路径。
# ---------------------------------------------------------------------------------------------------------------------

# 没有用户本轮消息的运行来源：这些运行里的 root_user_prompt 是监控提示词或宿主事件，不能当作用户批准。
UNATTENDED_RUN_SOURCES = frozenset({'background', 'background_main_agent', 'scheduler', 'scheduler_tool',
                                    'scheduler_precheck', 'system', 'plugin', 'subagent'})
# change_basis（用户同意这次修改的原话）最多的字符数，与 new_monitor_basis 同一上限。
CHANGE_BASIS_MAX_SIZE = 500
_KIND_LABELS = {'script': '固定脚本', 'workflow': '工作流'}


# LLM: 只认宿主冻结的运行参数：唤醒触发、调度/后台/系统/插件/子代理来源、任务内或控制面作用域都没有用户在场。
# 函数用途: 判断本轮是不是无人值守运行。
def unattended_run(params) -> bool:
    return (getattr(params, 'turn_trigger', None) is not None
            or str(getattr(params, 'source', '') or '') in UNATTENDED_RUN_SOURCES
            or str(getattr(params, 'context_scope', '') or 'default') not in {'default', 'conversation'})


# LLM: 用户触发的普通轮才返回用户原话；无人值守运行或没有绑定运行时返回空串。
# 函数用途: 取本轮用户消息原文，不是用户消息轮时返回空串。
def user_turn_message(params) -> str:
    if params is None or unattended_run(params):
        return ''
    return str(getattr(params, 'root_user_prompt', '') or '')


# LLM: 空白差异不算改写（模型常把换行压成空格）；其余必须逐字一致。
# 函数用途: 判断 basis 是否逐字出现在用户本轮消息里。
def basis_in_message(basis: str, message: str) -> bool:
    squash = ' '.join(str(basis).split())
    return bool(squash) and squash in ' '.join(str(message).split())


# LLM: 沿结构化拓扑反向边走到监控，脚本经工作流间接被监控使用也算；只读一次清单，不扫历史。
# 函数用途: 返回会受这次改动影响的监控 ID（升序）。
def monitors_affected(owner_home, kind, asset_id, *, descriptors=None) -> list[str]:
    graph = build_asset_topology(inventory(owner_home) if descriptors is None else descriptors)
    nodes = {node['key']: node for node in graph['nodes']}
    reverse: dict[str, set] = {}
    for edge in graph['edges']:
        reverse.setdefault(edge['to'], set()).add(edge['from'])
    seen, pending, monitors = set(), [f'{kind}:{asset_id}'], set()
    while pending:
        for source in reverse.get(pending.pop(), ()):
            node = nodes.get(source)
            if source in seen or node is None or node.get('missing'):
                continue
            seen.add(source)
            if node['kind'] == 'monitor':
                monitors.add(node['id'])
            elif node['kind'] in ('workflow', 'script'):
                pending.append(source)
    return sorted(monitors)


def monitor_content_update_note(owner_home, kind, asset_id) -> str:
    """用既有的直接和间接依赖生成保存回执。"""
    rows = inventory(owner_home)
    monitors = {row['id']: row['name'] or row['id'] for row in rows if row['kind'] == 'monitor'}
    identifiers = monitors_affected(owner_home, kind, asset_id, descriptors=rows)
    if not identifiers:
        return ''
    return '用它的监控：' + '、'.join(monitors[identifier] for identifier in identifiers) + '，下一轮起使用新内容'


# LLM: 用户批准优先；否则只在至少一个监控用到它、且这些监控全部开了 allow_self_repair 时放行。拒绝时说清楚缺什么、
#   该怎么做（前台：带 change_basis；无人值守：把方案告诉用户、或请用户对这些监控打开自修），不写入任何东西。
# 函数用途: 返回 None 表示放行，否则返回要抛出的 AssetActionError（ASSET_CHANGE_APPROVAL_REQUIRED 或参数错误）。
def change_approval_error(owner_home, kind, asset_id, *, basis, params, action):
    if params is None:
        # 没有绑定运行：宿主自身的内部调用（生产里模型的工具调用都在已绑定的运行里），不是模型的决定。
        return None
    unattended = unattended_run(params)
    message = user_turn_message(params)
    if basis is not None:
        if not isinstance(basis, str) or not basis.strip() or len(basis.strip()) > CHANGE_BASIS_MAX_SIZE:
            return AssetActionError('TOOL_INVALID_ARGUMENTS', {
                'field': 'change_basis', 'expected': f'1～{CHANGE_BASIS_MAX_SIZE} 字的字符串',
                'error': 'change_basis 必须是用户本轮消息里同意这次修改的原话（逐字摘录）'})
        if message and basis_in_message(basis, message):
            return None
    from .monitor_adapter import _jobs

    monitors = monitors_affected(owner_home, kind, asset_id)
    jobs = {str(row.get('job_id')): row for row in _jobs(owner_home) if isinstance(row, dict)}
    allowed = [job_id for job_id in monitors if jobs.get(job_id, {}).get('allow_self_repair') is True]
    if monitors and len(allowed) == len(monitors):
        return None
    label = _KIND_LABELS.get(kind, kind)
    missing = [job_id for job_id in monitors if job_id not in allowed]
    self_repair = (f"如果用户希望这些监控以后出错时自己修，请用户本人同意后对监控 {', '.join(missing)} 打开 allow_self_repair"
                   "（schedule update，带 change_basis 引用用户同意的原话）。" if monitors else
                   '这个资产没有被监控使用，只能在用户同意后修改。')
    if unattended:
        error = f'这是无人值守轮次（监控轮次、后台任务或修复唤醒），默认不能对已有{label} {asset_id} 做{action}，未写入。'
        next_action = ('把诊断和修改方案（改哪里、为什么、改后效果）写进本轮结果告诉用户，等用户在会话里同意后再改；'
                       '不要另建绕过用的新资产，也不要删除、改绑用户的资产或给用户的监控加探针规则。' + self_repair)
    elif basis is None:
        error = f'对已有{label} {asset_id} 做{action}默认需要用户批准；本次调用没带 change_basis，未写入。'
        next_action = ('用户本轮消息已明确要求或同意这次修改时，把那句话原样放进 change_basis（1～500 字，逐字摘自用户本轮消息）'
                       '后重试；愿望、设想或提问（如"要是也能…就好了"）不是同意，用户只让你排查原因时也一样：'
                       '先把诊断和修改方案告诉用户，问要不要改，等用户明确同意。' + self_repair)
    else:
        error = 'change_basis 不是用户本轮消息里的原话（需逐字摘录，空白不计），未写入。'
        next_action = '从用户本轮消息里逐字摘出同意这次修改的那句话放进 change_basis 后重试；用户没有同意就先问用户。'
    return AssetActionError('ASSET_CHANGE_APPROVAL_REQUIRED', {
        'kind': kind, 'asset_id': asset_id, 'action': action, 'monitors': monitors,
        'monitors_without_self_repair': missing, 'unattended': unattended, 'error': error, 'next_action': next_action})
