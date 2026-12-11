"""资产清单的只读依赖和L1投影；不执行资产或授予权限。"""
from __future__ import annotations

import time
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
# 12-11 用户决定（取代 12-09 P1-4 的"逐字引用用户原话"）：用户当小学生看，不要求引用原话，改为告知。
#   - 前台轮（用户在场）改已有固定脚本/工作流（逻辑改动、回滚、改 skill 绑定）直接放行；保存回执的 monitor_usage_note
#     已列出用到它的监控，由模型转告用户。
#   - 前台轮删除：没有别的资产用它就直接删；有工作流或监控在用时，第一次删除先不删，把谁在用、删了会怎样交给模型，
#     模型告诉用户，用户回答后（同一会话的下一轮）再删。这只是删之前先让用户知道：不拒绝、不连带删除、不锁版本。
#   - 无人值守轮（监控轮次、后台任务、修复唤醒）没有用户在场：照旧只在用到它的监控全部开了 allow_self_repair 时放行。
#   判定只读资产目录与调度账本，在任何存储锁之外算好，再交给写路径。
# ---------------------------------------------------------------------------------------------------------------------

# 没有用户本轮消息的运行来源：这些运行里的 root_user_prompt 是监控提示词或宿主事件，不是用户在场。
UNATTENDED_RUN_SOURCES = frozenset({'background', 'background_main_agent', 'scheduler', 'scheduler_tool',
                                    'scheduler_precheck', 'system', 'plugin', 'subagent'})
_KIND_LABELS = {'script': '固定脚本', 'workflow': '工作流', 'monitor': '监控', 'skill': 'skill'}
# 已把"删了会影响谁"交给模型的删除：(owner_home, 会话, kind, asset_id) -> (那次提示所在的运行, monotonic 时间)。
#   只在本进程内存：网关重启或满额清空后丢失只会让模型再问一次用户（安全方向）。单个 dict 操作是原子的，不加锁。
_DELETE_ANNOUNCED: dict[tuple[str, str, str, str], tuple[str, float]] = {}
# 删除提示最多记这么多条，满了整表清空（只会让模型再问一次用户）。
_DELETE_ANNOUNCED_ENTRIES = 256
# 删除提示的有效期秒数：超过后再删按第一次处理，重新提示。
_DELETE_ANNOUNCED_TTL_SECONDS = 3600.0


# LLM: 只认宿主冻结的运行参数：唤醒触发、调度/后台/系统/插件/子代理来源、任务内或控制面作用域都没有用户在场。
# 函数用途: 判断本轮是不是无人值守运行。
def unattended_run(params) -> bool:
    return (getattr(params, 'turn_trigger', None) is not None
            or str(getattr(params, 'source', '') or '') in UNATTENDED_RUN_SOURCES
            or str(getattr(params, 'context_scope', '') or 'default') not in {'default', 'conversation'})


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


# LLM: 前台轮改动放行、删除按 _delete_in_use_error；无人值守轮只在用到它的监控全部开了 allow_self_repair 时放行。
#   拒绝时说清楚缺什么、该怎么做，不写入任何东西。
# 函数用途: 返回 None 表示放行，否则返回要抛出的 AssetActionError。
def change_approval_error(owner_home, kind, asset_id, *, params, action):
    if params is None:
        # 没有绑定运行：宿主自身的内部调用（生产里模型的工具调用都在已绑定的运行里），不是模型的决定。
        return None
    if not unattended_run(params):
        return _delete_in_use_error(owner_home, kind, asset_id, params) if action == '删除' else None
    from .monitor_adapter import _jobs

    monitors = monitors_affected(owner_home, kind, asset_id)
    jobs = {str(row.get('job_id')): row for row in _jobs(owner_home) if isinstance(row, dict)}
    allowed = [job_id for job_id in monitors if jobs.get(job_id, {}).get('allow_self_repair') is True]
    if monitors and len(allowed) == len(monitors):
        return None
    label = _KIND_LABELS.get(kind, kind)
    missing = [job_id for job_id in monitors if job_id not in allowed]
    self_repair = (f"如果用户希望这些监控以后出错时自己修，请用户在会话里同意后，对监控 {', '.join(missing)} 打开 "
                   "allow_self_repair（schedule update）。" if monitors else '这个资产没有被监控使用，只能在用户在场时修改。')
    return AssetActionError('ASSET_CHANGE_APPROVAL_REQUIRED', {
        'kind': kind, 'asset_id': asset_id, 'action': action, 'monitors': monitors,
        'monitors_without_self_repair': missing, 'unattended': True,
        'error': f'这是无人值守轮次（监控轮次、后台任务或修复唤醒），默认不能对已有{label} {asset_id} 做{action}，未写入。',
        'next_action': ('把诊断和修改方案（改哪里、为什么、改后效果）写进本轮结果告诉用户，等用户在会话里同意后再改；'
                        '不要另建绕过用的新资产，也不要删除、改绑用户的资产或给用户的监控加探针规则。' + self_repair)})


# LLM: 没有工作流或监控用它就放行；有的话同一会话里第一次删除只提示、不删，下一轮（用户已回答）再删就放行。
#   轮次按每条用户消息的 request_id 分：同一会话任务的后续轮沿用同一 run_id（runtime_mixin 按 task 续挂），
#   不能用 run_id 分轮。分不出轮次时放行，不能把删除永远卡住；同一轮里重试仍然提示，逼模型先问用户。
# 函数用途: 返回 None 表示可以删，否则返回 ASSET_IN_USE_ASK_USER（未删除）。
def _delete_in_use_error(owner_home, kind, asset_id, params):
    rows = inventory(owner_home)
    users = dependents(owner_home, kind, asset_id, descriptors=rows)
    monitors = monitors_affected(owner_home, kind, asset_id, descriptors=rows)
    run = str(getattr(params, 'request_id', '') or getattr(params, 'run_id', '') or '')
    if not (users or monitors) or not run:
        return None
    attributes = getattr(params, 'task_attributes', None)
    thread = str(attributes.get('conversation_thread_id') or '') if isinstance(attributes, dict) else ''
    key, now = (str(owner_home), thread, kind, asset_id), time.monotonic()
    announced = _DELETE_ANNOUNCED.get(key)
    fresh = announced is not None and now - announced[1] < _DELETE_ANNOUNCED_TTL_SECONDS
    if fresh and announced[0] != run:
        _DELETE_ANNOUNCED.pop(key, None)
        return None
    if not fresh:
        if len(_DELETE_ANNOUNCED) >= _DELETE_ANNOUNCED_ENTRIES:
            _DELETE_ANNOUNCED.clear()  # 清空只会让模型再问一次用户
        _DELETE_ANNOUNCED[key] = (run, now)
    names = {row['id']: row.get('name') or row['id'] for row in rows if row.get('kind') == 'monitor'}
    who = [f"{_KIND_LABELS.get(row['kind'], row['kind'])}「{row.get('name') or row['id']}」" for row in users
           if row['kind'] != 'monitor']
    who += [f"监控「{names.get(job_id, job_id)}」" for job_id in monitors]
    label = _KIND_LABELS.get(kind, kind)
    return AssetActionError('ASSET_IN_USE_ASK_USER', {
        'kind': kind, 'asset_id': asset_id, 'action': '删除', 'used_by': users, 'monitors': monitors,
        'error': f"{label} {asset_id} 正被{'、'.join(who)}使用，这次没有删除。",
        'next_action': ('先用大白话告诉用户：删掉以后，用它的这些东西下次运行会失败（监控每一轮都会失败告警）；'
                        '问用户还要不要删，用它的监控要不要一起删掉或先暂停。用户回答后，在下一轮再调用 delete；'
                        '用户没让删的东西不要删。')})


def workflow_definition_from_flat(payload: dict):
    """从平铺工作流快照恢复严格 WorkflowDefinition。"""
    from dataclasses import fields as dataclass_fields

    from .descriptor import AssetDescriptor
    from .workflow_store import WorkflowDefinition

    names = {item.name for item in dataclass_fields(AssetDescriptor)} | {'schema_version'}
    return WorkflowDefinition.from_any({
        'descriptor': {key: value for key, value in payload.items() if key in names},
        **{key: value for key, value in payload.items() if key not in names},
    })


def lenient_workflow_draft_payload(value: dict, workflow_id: str, *, owner_id: str = '') -> tuple[dict, list[str]]:
    """规范草稿定义为可存的平铺 payload，并返回被剥离的宿主 metadata 键。"""
    from .descriptor import clean_json
    from .workflow_store import WORKFLOW_STEP_MODES

    def invalid(path, reason):
        return ValueError(f'ASSET_DEFINITION_INVALID: {path}: {reason}')

    if not isinstance(value, dict) or not isinstance(value.get('descriptor', {}), dict):
        raise invalid('definition', '草稿定义和描述符必须是对象')
    descriptor = dict(value.get('descriptor', {}))
    for key, target in (('id', workflow_id), ('kind', 'workflow')):
        if descriptor.get(key, target) != target:
            raise invalid(f'definition.descriptor.{key}', f'必须与当前目标一致：{target}')
        descriptor[key] = target
    for key in ('access_targets', 'data_sources', 'credential_refs'):
        descriptor.setdefault(key, [])
    descriptor.setdefault('io_contract', {})
    if not isinstance(descriptor.get('name'), str) or not descriptor['name'].strip():
        descriptor['name'] = workflow_id
    descriptor['metadata'], stripped = model_metadata(descriptor.get('metadata', {}))
    if descriptor.get('owner_id'):
        stripped = [*stripped, 'descriptor.owner_id']
    descriptor['owner_id'] = owner_id
    steps = value.get('steps', [])
    if not isinstance(steps, list):
        raise invalid('definition.steps', '步骤必须是数组')
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise invalid(f'definition.steps[{index}]', '步骤必须是对象')
        for key in ('step_id', 'name', 'mode'):
            if not isinstance(step.get(key), str) or not step[key].strip():
                raise invalid(f'definition.steps[{index}].{key}', '草稿步骤至少要有 step_id、name、mode')
        if step['mode'] not in WORKFLOW_STEP_MODES:
            raise invalid(f'definition.steps[{index}].mode', '未知步骤 mode')
    extra = {
        key: value[key]
        for key in ('body_markdown', 'enabled', 'edges', 'schedule_ids', 'datasource_ids')
        if key in value
    }
    try:
        payload = clean_json({**descriptor, 'steps': steps, **extra})
        workflow_definition_from_flat(payload)
    except (ValueError, TypeError, KeyError) as exc:
        raise invalid(getattr(exc, 'field', 'definition'), str(exc)[:300]) from None
    return payload, stripped


def save_lenient_workflow_draft(owner_home, value: dict, workflow_id: str, *, owner_id: str = '') -> dict:
    """保存工作流草稿（不写入正式工作流目录）。"""
    from pathlib import Path

    from .revision_history import latest_version, save_draft

    home = Path(owner_home)
    payload, stripped = lenient_workflow_draft_payload(value, workflow_id, owner_id=owner_id)
    latest = latest_version(home, 'workflow', workflow_id)
    draft = save_draft(
        home, 'workflow', workflow_id,
        payload=payload,
        side_files={'WORKFLOW.md': payload.get('body_markdown') or None},
        base_version=latest['version'] if latest else None,
    )
    return {'draft': draft, 'published': False, 'stripped_metadata_keys': stripped}


def save_workflow_definition(
    owner_home,
    value: dict,
    workflow_id: str,
    expected_revision: int | None,
    *,
    owner_id: str = '',
) -> dict:
    """校验并正式保存工作流定义（供 plugin_host 资产图等共享入口复用）。"""
    from dataclasses import replace
    from pathlib import Path

    from .descriptor import asset_descriptor_from_definition, clean_json
    from .script_store import ScriptStore
    from .workflow_package_template import WorkflowTemplateError
    from .workflow_store import (
        WorkflowDefinition,
        WorkflowStore,
        with_workflow_step_refs,
        workflow_content_changed,
    )

    home = Path(owner_home)
    store = WorkflowStore(home)
    previous = store.get_workflow(workflow_id)
    if previous is not None:
        require_revision(home, 'workflow', workflow_id, previous.descriptor.revision, expected_revision)
    plain = clean_json(value.to_dict() if hasattr(value, 'to_dict') else value)
    descriptor_raw = plain.get('descriptor') if isinstance(plain, dict) else None
    if isinstance(plain, dict) and ('description' in plain or isinstance(descriptor_raw, dict) and 'description' in descriptor_raw):
        where = 'definition.description' if 'description' in plain else 'definition.descriptor.description'
        raise ValueError(f'ASSET_DESCRIPTOR_INVALID: {where} 不是工作流定义的字段。')
    plain['descriptor'] = clean_json(asset_descriptor_from_definition(plain['descriptor'], workflow_id, 'workflow'))
    definition = with_workflow_step_refs(WorkflowDefinition.from_any(plain))
    if (previous is not None and previous.descriptor.owner_id and owner_id
            and previous.descriptor.owner_id != owner_id):
        raise PermissionError('WORKFLOW_OWNER_MISMATCH')
    source = definition.descriptor.metadata.get('derived_from')
    if isinstance(source, dict):
        if previous is None or previous.descriptor.metadata.get('derived_from') != source:
            raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_HOST_ONLY')
    metadata, stripped = model_metadata(definition.descriptor.metadata)
    if definition.descriptor.owner_id:
        stripped = [*stripped, 'descriptor.owner_id']
    definition = replace(
        definition,
        descriptor=replace(definition.descriptor, metadata=metadata, owner_id=owner_id),
    )
    script_store = ScriptStore(home)
    bindings = {}
    for step in definition.steps:
        if step.script_id:
            script = script_store.get_script(step.script_id)
            if script is not None:
                bindings[step.script_id] = script.get('descriptor', {}).get('data_sources', ())
    definition = with_workflow_step_refs(definition, script_datasources=bindings or None)
    note = (
        monitor_content_update_note(home, 'workflow', workflow_id)
        if previous is not None and workflow_content_changed(definition, previous)
        else ''
    )
    saved = store.save_workflow(definition, expected_revision=expected_revision)
    result = clean_json(saved.to_dict()) | {'stripped_metadata_keys': stripped}
    if note:
        result['monitor_usage_note'] = note
    return result


def preview_workflow_analysis_skills(owner_home, definition) -> dict:
    """静态解析工作流分析步骤引用的 skill，不执行脚本/模型、不建运行账本。"""
    from pathlib import Path

    from .skill_adapter import get_owner_skill_descriptor, list_owner_skill_descriptors
    from .workflow_store import WorkflowDefinition

    home = Path(owner_home)
    defn = WorkflowDefinition.from_any(definition)
    steps = []
    for step in defn.steps:
        if step.mode in ('llm_skill_analysis', 'hybrid'):
            found = []
            for reference in getattr(step, 'skill_ids', ()):
                get_owner_skill_descriptor(home, reference)
                found.append(reference)
            tags = getattr(step, 'skill_tags', ())
            if tags:
                for desc in list_owner_skill_descriptors(home):
                    parts = []
                    for key in ('name', 'summary', 'refs', 'tags'):
                        val = desc.get(key)
                        if isinstance(val, str):
                            parts.append(val)
                        elif isinstance(val, (list, tuple)):
                            parts.extend(str(x) for x in val if isinstance(x, str))
                    text = ' '.join(parts)
                    if any(tag in text for tag in tags):
                        ref = desc.get('metadata', {}).get('stable_id') or desc['id']
                        if ref not in found:
                            found.append(ref)
            steps.append({'step_id': step.step_id, 'resolved_skills': list(dict.fromkeys(found))})
    return {'status': 'previewed', 'llm_involved': False, 'steps': steps}
