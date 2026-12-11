# LLM: 只读视图：清单来自原 Store、授权 skill 快照与监控描述符，一条命令只读一次清单；不写盘、不取写锁、不新增锁。
#   owner 沿 _request_agent_for_scope（与 /schedule 同源），飞书与 TUI 共用同一份数据和渲染，只有飞书收口行数与描述长度。
# 模块用途: /workflow、/script、/skill 的列表与详情；渲染函数可接收 usage（S3 的使用统计）供领域外接线。
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from ..assets.asset_description import DESCRIPTION_KEY
from ..conversation.control_commands import ConversationControlResult

# 三类只读查看命令的中文名。
_LABELS = {'workflow': '工作流', 'script': '脚本', 'skill': 'skill'}
# skill 来源到展示的生命周期名；plugin:<包> 统一显示为插件。
_SKILL_SOURCES = {'owner': '自建', 'learned': '学习', 'shared': '共享', 'builtin': '内置', 'workspace': '项目'}
# 运行状态的中文展示；未知状态原样显示。
_STATUS = {'success': '成功', 'succeeded': '成功', 'completed': '成功', 'failed': '失败', 'error': '失败',
           'cancelled': '已取消', 'canceled': '已取消', 'timeout': '超时', 'running': '运行中'}
# 学习 skill 维护状态的中文展示；未知状态原样显示。
_SKILL_STATES = {'trial': '试用', 'active': '启用', 'cooled': '冷却', 'archived': '归档', 'retired': '退役',
                 'user_modified': '用户改过'}
# 学习 skill 质量的中文展示；未知取值原样显示。
_SKILL_QUALITY = {'trial': '试用', 'established': '已转正', 'unreliable': '不可靠'}


# LLM: owner 只取认证 scope 解析的唯一 owner；飞书等非本机通道按 im 收口，其余按本机完整展示。
# 函数用途: Gateway 入口（TUI 经 Gateway 与飞书共用）。
def execute_asset_view_control(agent, command, scope, *, usage_provider=None):
    from ..conversation.channels import supports_transcript_delivery
    from .control_service import _request_agent_for_scope

    owner_agent = _request_agent_for_scope(agent, scope)
    surface = 'local' if supports_transcript_delivery(scope.channel) else 'im'
    return _execute(owner_agent, command, surface=surface, label=_space_label(scope), usage_provider=usage_provider)


# LLM: 直连 TUI 的 agent 就是本机 owner，按本机完整展示。
# 函数用途: TUI 直连入口。
def execute_asset_view_direct(agent, command, *, usage_provider=None):
    return _execute(agent, command, surface='local', label='资产空间：当前助手', usage_provider=usage_provider)


# LLM: 与 /schedule 的空间标签同一判据，只换名词。
# 函数用途: 生成当前资产空间标签。
def _space_label(scope):
    owner = getattr(scope, 'resolved_owner', None)
    if owner is None:
        return '资产空间：当前助手'
    if owner.owner_kind == 'group':
        return f'资产空间：当前群（{owner.provider}:{owner.owner_id}）'
    return '资产空间：本人私人助手'


# LLM: 参数只接受 0 或 1 个 ID（可带 kind: 前缀）；清单读失败如实报错，不当成空清单。
# 函数用途: 解析参数、读取清单并渲染列表或详情。
def _execute(owner_agent, command, *, surface, label, usage_provider):
    kind = command.kind
    parts = str(command.value or '').split()
    if len(parts) > 1:
        return ConversationControlResult(kind, False, f'用法：/{kind} 或 /{kind} <ID>', error_code='ASSET_VIEW_USAGE')
    wanted = parts[0].removeprefix(f'{kind}:') if parts else ''
    try:
        view = collect_asset_view(owner_agent, kind, used_by=bool(wanted) or kind == 'script')
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return ConversationControlResult(
            kind, False, f'{label}\n{_LABELS[kind]}清单读取失败（{type(exc).__name__}），未做任何修改。',
            error_code='ASSET_VIEW_UNAVAILABLE')
    home, rows = view['owner_home'], view[kind]
    item_errors = view.get('item_errors', ())
    zone = _zone(owner_agent)
    if not wanted:
        usage = {row['id']: _usage(usage_provider, home, kind, row['id']) for row in rows} if usage_provider else None
        text = render_asset_list(kind, rows, surface=surface, usage=usage, zone=zone, item_errors=item_errors)
        return ConversationControlResult(kind, True, f'{label}\n{text}{_notice(view)}',
                                         details={'total': len(rows), 'load_error_codes': view['errors']})
    matches = [row for row in rows if wanted in (row['id'], row.get('stable_id'))]
    if len(matches) != 1:
        failed = next((err for err in item_errors if wanted == err['id']), None)
        if failed is not None:
            return ConversationControlResult(
                kind, False, f"{label}\n{_LABELS[kind]} {failed['id']} 读取失败：{failed['reason']}。未做任何修改。{_notice(view)}",
                details={'id': failed['id'], 'load_error_codes': view['errors']}, error_code='ASSET_VIEW_UNAVAILABLE')
        return ConversationControlResult(
            kind, False, f'{label}\n当前空间没有{_LABELS[kind]} {wanted}。输入 /{kind} 查看列表。{_notice(view)}',
            details={'load_error_codes': view['errors']}, error_code='ASSET_NOT_FOUND')
    item = {**matches[0], **_full_description(home, kind, matches[0])}
    if kind == 'workflow':
        item = {**item, 'draft': _draft_facts(home, item['id'])}
    usage = _usage(usage_provider, home, kind, item['id']) if usage_provider else None
    text = render_asset_detail(kind, item, surface=surface, usage=usage, zone=zone)
    return ConversationControlResult(kind, True, f'{label}\n{text}{_notice(view)}',
                                     details={'id': item['id'], 'load_error_codes': view['errors']})


# LLM: 列表行只有预览；详情只读这一个资产的描述：工作流与固定脚本读一个旁路文件，skill 预览被截断时才按目录读
#   skill_meta.json 全文。读不到按行内预览显示，不让只读视图失败。
# 函数用途: 返回详情要覆盖到行上的完整描述字段。
def _full_description(home, kind, row):
    from ..assets.asset_description import public_description_fields
    from ..assets.description_scope import read_description_block
    from ..assets.skill_adapter import read_skill_description_block

    if kind != 'skill':
        owned = row['scope_layer'] == 'owner'
        return public_description_fields(read_description_block(home, kind, row['id']) if owned else None)
    if not row.get('description_truncated'):
        return {}
    block = read_skill_description_block(home, {'id': row['id'], 'metadata': {
        'source': row.get('source', ''), 'stable_id': row.get('stable_id', '')}})
    return public_description_fields(block) if block is not None else {}


# LLM: 使用统计来自领域外钩子（S3），读失败只让这一项显示"-"，不能让只读视图整体失败。
# 函数用途: 调用 usage_provider(owner_home, kind, asset_id, window_days)。
def _usage(provider, home, kind, asset_id, *, window_days=30):
    try:
        value = provider(home, kind, asset_id, window_days)
    except Exception:  # 统计钩子来自领域外，任何失败都只降级为"-"
        return None
    return value if isinstance(value, dict) else None


# LLM: 默认统计来源是 S3 的 asset_usage，这里只做字段换算：skill 用主动使用、不同任务数、学习生命周期和效果；
#   脚本和工作流用运行次数、指纹命中和涉及的监控数。读失败由 _usage 降级为"-"。
# 函数用途: 两个查看命令入口接线用的 usage_provider(owner_home, kind, asset_id, window_days)。
def asset_view_usage(owner_home, kind, asset_id, window_days):
    from ..assets.asset_usage import asset_usage

    usage = asset_usage(owner_home, kind, asset_id, window_days=window_days)
    result = {'window_days': usage.get('window_days', window_days)}
    if kind != 'skill':
        result.update(runs=usage.get('runs'), fingerprint_hits=usage.get('fingerprint_hits'),
                      monitor_count=len(usage.get('by_monitor') or ()))
        return result
    result.update(active_uses=usage.get('active_uses'), task_count=usage.get('distinct_tasks'))
    effect = (f"有帮助 {usage.get('helped', 0)} 次 · 有妨碍 {usage.get('hurt', 0)} 次 · "
              f"自动携带 {usage.get('carried_injections', 0)} 次")
    lifecycle = usage.get('lifecycle')
    if isinstance(lifecycle, dict):
        state, quality = str(lifecycle.get('state') or ''), str(lifecycle.get('quality') or '')
        remaining = lifecycle.get('uses_to_establish')
        label = _SKILL_STATES.get(state, state)
        if type(remaining) is int and remaining > 0:
            label += f'（还差 {remaining} 次转正）'
        result['lifecycle'] = label
        effect = f'{_SKILL_QUALITY.get(quality, quality)} · {effect}'
    result['quality'] = effect
    return result


# LLM: 时区沿 agent 配置；缺失或非法时用 UTC，不猜系统时区。
# 函数用途: 返回展示时区。
def _zone(owner_agent):
    from ..scheduler.schedule import _canonical_zone_name

    try:
        return ZoneInfo(_canonical_zone_name(owner_agent.config.timezone))
    except (AttributeError, ValueError, KeyError, OSError):
        return ZoneInfo('UTC')


# LLM: 部分清单读失败时列出未在行内单独展示的错误类型或关联坏项，不能把缺失数据当成"没有"。
# 函数用途: 生成读失败提示尾注。
def _notice(view):
    notices = view.get('notice_errors', view['errors'])
    return f"\n（部分清单读取失败：{'、'.join(notices)}）" if notices else ''


# LLM: 只读本命令需要的清单：工作流列表加监控，skill 列表只读 skill，要"被谁使用"时才读全部四类并建一次拓扑
#   （拓扑输入去掉描述块，免得反复净化长文本）；运行摘要一条短连接批量读；版本号无锁读索引。
#   skill 取 owner agent 的授权快照（尊重来源开关与停用），没有快照服务时按 owners 布局补共享/内置根。
# 函数用途: 收集指定类资产的展示行，供列表与详情共用。
def collect_asset_view(owner_agent, kind, *, used_by=True):
    from dataclasses import fields

    from ..assets.description_scope import read_description_blocks
    from ..assets.descriptor import AssetDescriptor
    from ..assets.monitor_adapter import list_monitor_descriptors
    from ..assets.script_store import ScriptStore
    from ..assets.skill_adapter import list_owner_skill_descriptors
    from ..assets.topology import build_asset_topology
    from ..assets.workflow_store import WorkflowStore

    home = Path(owner_agent.home_paths.owner_home_dir).absolute()
    workspace = getattr(owner_agent, 'effective_workspace_root', None)
    needed = {'script', 'workflow', 'skill', 'monitor'} if used_by else {kind} | (
        {'monitor'} if kind == 'workflow' else set())
    errors, notice_errors = [], []
    loaded = {name: [] for name in ('script', 'workflow', 'skill', 'monitor')}
    item_errors = {name: [] for name in ('script', 'workflow', 'skill', 'monitor')}
    loaders = {
        'script': lambda: ScriptStore(home, workspace_root=workspace).list_scripts(errors=item_errors['script']),
        'workflow': lambda: [item.descriptor.to_dict() | {'steps': [step.to_dict() for step in item.steps]}
                             for item in WorkflowStore(home, workspace_root=workspace).list_workflows(
                                 errors=item_errors['workflow'])],
        'skill': lambda: _skills(owner_agent, home, workspace, list_owner_skill_descriptors,
                                 errors=item_errors['skill']),
        'monitor': lambda: list_monitor_descriptors(home, errors=item_errors['monitor']),
    }
    for name in sorted(needed):
        try:
            loaded[name] = loaders[name]()
        except (OSError, ValueError, TypeError, KeyError) as exc:
            code = f'{name}:{type(exc).__name__}'
            errors.append(code)
            notice_errors.append(code)
            continue
        seen_ids = set()
        for failed in sorted(item_errors[name], key=lambda entry: entry['id']):
            if failed['id'] in seen_ids:
                continue
            seen_ids.add(failed['id'])
            code = f"{name}:{failed['id']}:{failed['error_type']}"
            errors.append(code)
            if name != kind:
                notice_errors.append(f"{name}:{failed['id']}（{failed['reason']}）")
    if kind in ('script', 'workflow'):
        summary_errors = []
        _project_summaries(home, loaded[kind], summary_errors)
        errors.extend(summary_errors)
        notice_errors.extend(summary_errors)
    names, incoming = {}, {}
    if used_by:
        known = {field.name for field in fields(AssetDescriptor)} | {'schema_version'}
        graph = build_asset_topology([
            {key: value for key, value in row.items() if key in known and key != 'metadata'}
            | {'metadata': {key: value for key, value in (row.get('metadata') or {}).items() if key != DESCRIPTION_KEY}}
            for name in ('script', 'workflow', 'skill', 'monitor') for row in loaded[name]])
        names = {node['key']: node for node in graph['nodes']}
        for edge in graph['edges']:
            if edge['from'] != edge['to'] and edge['from'] in names and not names[edge['from']].get('missing'):
                incoming.setdefault(edge['to'], set()).add(edge['from'])
    monitors = _monitors_by_workflow(loaded['monitor'])
    # 列表只读描述预览：一次列目录，只读确有旁路文件的 Owner 层资产。
    blocks = read_description_blocks(home, kind, [raw['id'] for raw in loaded[kind]
                                                  if raw.get('scope_layer', 'owner') == 'owner'])
    rows = []
    for raw in loaded[kind]:
        metadata = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
        if kind == 'workflow' and metadata.get('hidden') is True:
            continue
        sources = sorted(incoming.get(f"{kind}:{raw['id']}", ()))
        users = [{'kind': names[source]['kind'], 'id': names[source]['id'], 'name': names[source]['name']}
                 for source in sources]
        block = blocks.get(raw['id']) if raw.get('scope_layer', 'owner') == 'owner' else None
        rows.append(_row(home, kind, raw, metadata, users, monitors.get(raw['id'], {}), block))
    dedup_kind_errors, seen_kind_ids = [], set()
    for failed in sorted(item_errors[kind], key=lambda entry: entry['id']):
        if failed['id'] not in seen_kind_ids:
            seen_kind_ids.add(failed['id'])
            dedup_kind_errors.append(failed)
    return {'owner_home': home, 'errors': errors, 'notice_errors': notice_errors, 'item_errors': dedup_kind_errors,
            kind: sorted(rows, key=lambda row: (row['name'].casefold(), row['id']))}


# LLM: 授权快照为准；快照服务缺失时按 owners 布局补共享/内置根，结果仍只读。
# 函数用途: 列出当前 owner 可见的 skill 描述符。
def _skills(owner_agent, home, workspace, list_owner_skill_descriptors, *, errors=None):
    from ..assets.description_scope import skill_roots

    service = getattr(owner_agent, 'skills_service', None)
    if service is not None and workspace is not None:
        return list_owner_skill_descriptors(home, skill_snapshot=service.snapshot_for(workspace), errors=errors)
    return list_owner_skill_descriptors(home, skill_roots(home), workspace_root=workspace, errors=errors)


# LLM: 与 run_summary_spool.project 同一条查询，只是一条短连接批量读；库不存在时不创建，读失败保留定义快照并记错。
# 函数用途: 用 SQLite 聚合覆盖 owner 层脚本与工作流的运行摘要。
def _project_summaries(home, rows, errors):
    import sqlite3

    from ..assets.descriptor import RuntimeSummary
    from ..workflows.models import safe_path
    from ..workflows.run_summary_index import RunSummaryIndex, generation

    selected = [row for row in rows if row.get('scope_layer', 'owner') == 'owner']
    try:
        if not selected or not safe_path(home, 'data', 'asset_run_summary.sqlite3').exists():
            return
        with RunSummaryIndex(home).connection() as conn:
            for row in selected:
                found = conn.execute(
                    'SELECT state FROM summary_assets WHERE kind=? AND asset_id=? AND generation=?',
                    (row['kind'], row['id'], generation(row.get('metadata') or {}))).fetchone()
                if found:
                    row['runtime_summary'] = RuntimeSummary.from_dict(json.loads(found[0])['summary']).to_dict()
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        errors.append(f'run_summary:{type(exc).__name__}')


# LLM: 与 asset_dependents.bound_monitors 同一判据（引用、绑定、基准/执行目标、组合基准），一次遍历批量建表。
# 函数用途: 返回 workflow_id -> {monitor_id: 监控名}。
def _monitors_by_workflow(monitors):
    result = {}
    for row in monitors:
        metadata = row.get('metadata') if isinstance(row.get('metadata'), dict) else {}
        binding = metadata.get('workflow_binding') if isinstance(metadata.get('workflow_binding'), dict) else {}
        refs = metadata.get('asset_refs') if isinstance(metadata.get('asset_refs'), dict) else {}
        workflows = {value for value in refs.get('workflows', ()) if isinstance(value, str)}
        workflows.add(binding.get('workflow_id'))
        for key in ('base_target', 'execution_target'):
            target = metadata.get(key)
            if isinstance(target, dict) and target.get('kind') == 'workflow':
                workflows.add(target.get('asset_id'))
        composition = metadata.get('composition')
        if isinstance(composition, dict):
            workflows.add(composition.get('base_workflow_id'))
        for workflow_id in workflows:
            if isinstance(workflow_id, str):
                result.setdefault(workflow_id, {})[row['id']] = row.get('name') or row['id']
    return result


# LLM: 行里只放描述预览（工作流与固定脚本来自旁路文件，skill 来自目录预览块）；skill 没有显式块时退回 SKILL.md 描述（版本 0）。
# 函数用途: 把一个原始描述符整理成视图行。
def _row(home, kind, raw, metadata, used_by, monitors, block):
    from ..assets.asset_description import DESCRIPTION_KEY, public_description_fields
    from ..assets.description_scope import description_preview_block, skill_description_fields
    from ..assets.revision_history import peek_latest_version

    row = {'kind': kind, 'id': raw['id'], 'name': raw.get('name') or raw['id'], 'enabled': raw.get('enabled', True),
           'scope_layer': raw.get('scope_layer', 'owner'), 'used_by': used_by,
           'runtime_summary': raw.get('runtime_summary') or {}, 'refs': raw.get('refs') or {}}
    if kind == 'skill':
        preview = metadata.get(DESCRIPTION_KEY) if isinstance(metadata.get(DESCRIPTION_KEY), dict) else {}
        row.update(skill_description_fields(raw), version=str(raw.get('version') or ''),
                   source=metadata.get('source', ''), stable_id=metadata.get('stable_id', ''),
                   when_to_use=raw.get('when_to_use', ''), description_truncated=preview.get('truncated') is True)
        return row
    latest = peek_latest_version(home, kind, raw['id']) if row['scope_layer'] == 'owner' else None
    row.update(public_description_fields(description_preview_block(block)), version=latest['version'] if latest else None,
               monitors=monitors)
    if kind == 'workflow':
        row['steps'] = [step.get('step_id', '') for step in raw.get('steps', ())]
    return row


# LLM: 只读草稿叶元信息，不读 blob；坏草稿只显示未知。
# 函数用途: 详情里展示是否有未发布草稿。
def _draft_facts(home, workflow_id):
    from ..assets.revision_history import get_draft

    try:
        draft = get_draft(home, 'workflow', workflow_id)
    except (OSError, ValueError):
        return {'exists': None}
    if draft is None:
        return {'exists': False}
    return {'exists': True, 'updated_at': draft.get('updated_at', ''), 'base_version': draft.get('base_version')}


# LLM: ISO 时间按 owner 时区显示到分钟；缺失显示"暂无"。
# 函数用途: 格式化时间。
def _time(value, zone):
    if not value:
        return '暂无'
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).astimezone(zone).strftime('%m-%d %H:%M')
    except ValueError:
        return str(value)


# LLM: 工作流/脚本版本号来自发布历史，skill 来自 SKILL.md；没有时（旧资产或项目/全局层）显示"v-"。
# 函数用途: 格式化版本号。
def _version(row):
    return f"v{row['version']}" if row['version'] else 'v-'


# LLM: 最近运行来自运行摘要，不读运行历史。
# 函数用途: 格式化最近运行。
def _last_run(row, zone):
    summary = row['runtime_summary']
    if not summary.get('last_run_at'):
        return '未运行'
    status = summary.get('last_status', '')
    return f"{_time(summary['last_run_at'], zone)} {_STATUS.get(status, status or '未知')}"


# LLM: 统计钩子缺失或缺键时显示"-"，不能显示成 0。
# 函数用途: 从 usage 取一个计数字段。
def _count(usage, key):
    value = usage.get(key) if isinstance(usage, dict) else None
    return str(value) if type(value) is int else '-'


# LLM: skill 生命周期优先用统计钩子给的生命周期，其次按来源；停用另标。
# 函数用途: 格式化 skill 生命周期。
def _lifecycle(row, usage):
    lifecycle = usage.get('lifecycle') if isinstance(usage, dict) else None
    if not isinstance(lifecycle, str) or not lifecycle:
        source = row.get('source', '')
        lifecycle = '插件' if source.startswith('plugin:') else _SKILL_SOURCES.get(source, source or '未知')
    return lifecycle if row['enabled'] else f'{lifecycle}·已停用'


# LLM: 一行一个资产，格式固定；飞书最多显示 max_im_rows 行，其余提示用详情命令，坏项按项列出 ID 与简明原因。
# 函数用途: 渲染列表；usage 为 {asset_id: 使用统计} 或 None。
def render_asset_list(kind, rows, *, surface='local', usage=None, zone=None, max_im_rows=50, item_errors=()):
    zone = zone or ZoneInfo('UTC')
    usage = usage or {}
    shown = rows[:max_im_rows] if surface == 'im' else rows
    shown_errors = list(item_errors[:max_im_rows] if surface == 'im' else item_errors)
    if rows:
        header = f'{_LABELS[kind]}（共 {len(rows)} 个' + (
            f'，另有 {len(item_errors)} 个读取失败）：' if item_errors else '）：')
    elif item_errors:
        header = f'暂无可读取的{_LABELS[kind]}（{len(item_errors)} 个读取失败）：'
    else:
        header = f'暂无{_LABELS[kind]}。'
    lines = [header]
    for row in shown:
        head = f"{row['name']}（{row['id']}） {_version(row)}"
        if kind == 'workflow':
            state = '启用' if row['enabled'] else '停用'
            lines.append(f"{head} {state} 被{len(row['monitors'])}个监控使用 最近运行 {_last_run(row, zone)}")
        elif kind == 'script':
            summary = row['runtime_summary']
            status = summary.get('last_status', '')
            lines.append(f"{head} 运行{summary.get('run_count', 0)}次 最近状态 {_STATUS.get(status, status or '未运行')} "
                         f"被{len(row['used_by'])}处引用")
        else:
            item = usage.get(row['id'])
            lines.append(f"{head} {_lifecycle(row, item)} 主动使用 {_count(item, 'active_uses')} "
                         f"涉及任务 {_count(item, 'task_count')}")
    if len(shown) < len(rows):
        lines.append(f'……另有 {len(rows) - len(shown)} 个未显示，用 /{kind} <ID> 查看单个详情。')
    for err in shown_errors:
        lines.append(f"读取失败：{err['id']} — {err['reason']}")
    if len(shown_errors) < len(item_errors):
        lines.append(f'……另有 {len(item_errors) - len(shown_errors)} 个读取失败项未显示。')
    if rows and len(shown) == len(rows):
        lines.append(f'用 /{kind} <ID> 查看描述、版本、引用和被谁使用。')
    return '\n'.join(lines)


# LLM: 描述显示版本、更新时间、作者与来源；没有描述写"暂无描述"。飞书截断超长描述并提示在对话中查看全文。
# 函数用途: 渲染描述段。
def _description_lines(row, surface, zone, max_im_chars):
    text = row.get('description') or ''
    if not text:
        return ['描述：暂无描述']
    if surface == 'im' and len(text) > max_im_chars:
        text = text[:max_im_chars] + f'……（共 {len(row["description"])} 字，可在对话中让助手发送完整描述）'
    if row.get('description_origin') == 'skill_md':
        return [f'描述：{text}', '  来自 SKILL.md（未单独写描述）']
    by = row.get('description_updated_by') or {}
    author = by.get('display') or by.get('kind') or '未知'
    return [f'描述：{text}', f"  描述版本 r{row.get('description_revision', 0)} · 更新于 "
            f"{_time(row.get('description_updated_at'), zone)} · 作者 {author} · 来源 {row.get('description_source') or '未知'}"]


# LLM: 引用按 refs 四类列出；空类不显示。
# 函数用途: 渲染引用段。
def _refs_line(refs):
    names = {'workflows': '工作流', 'scripts': '脚本', 'skills': 'skill', 'monitors': '监控'}
    parts = [f"{label} {'、'.join(refs[key])}" for key, label in names.items()
             if isinstance(refs.get(key), (list, tuple)) and refs[key]]
    return '引用：' + ('；'.join(parts) if parts else '无')


# LLM: 详情字段固定；usage 只在提供时追加使用统计段。
# 函数用途: 渲染详情；usage 为该资产的使用统计或 None。
def render_asset_detail(kind, row, *, surface='local', usage=None, zone=None, max_im_chars=1500):
    zone = zone or ZoneInfo('UTC')
    lines = [f"{_LABELS[kind]}：{row['name']}（{row['id']}）",
             *_description_lines(row, surface, zone, max_im_chars)]
    state = '启用' if row['enabled'] else '停用'
    if kind == 'skill':
        lines.append(f"版本：{_version(row)} · 生命周期：{_lifecycle(row, usage)} · 来源 {row.get('source') or '未知'}")
        if row.get('when_to_use'):
            lines.append(f"适用场景：{row['when_to_use']}")
    else:
        lines.append(f"版本：{_version(row)} · 状态：{state} · 层：{row['scope_layer']}")
    if kind == 'workflow':
        lines.append(f"步骤：{len(row['steps'])} 个（{'、'.join(row['steps'])}）" if row['steps'] else '步骤：无')
    lines.append(_refs_line(row['refs']))
    used = [f"{_LABELS.get(item['kind'], item['kind'])} {item['name']}（{item['id']}）" for item in row['used_by']
            if item['kind'] != 'monitor']
    monitors = row.get('monitors') or {item['id']: item['name'] for item in row['used_by'] if item['kind'] == 'monitor'}
    used.extend(f'监控 {name}（{identifier}）' for identifier, name in sorted(monitors.items()))
    lines.append('被使用：' + ('、'.join(used) if used else '暂无'))
    if kind != 'skill':
        summary = row['runtime_summary']
        lines.append(f"运行摘要：共 {summary.get('run_count', 0)} 次 · 最近 {_last_run(row, zone)} · "
                     f"连续失败 {summary.get('consecutive_failures', 0)} 次")
        if summary.get('last_error'):
            lines.append(f"  最近错误：{str(summary['last_error'])[:200]}")
    draft = row.get('draft')
    if isinstance(draft, dict) and draft.get('exists'):
        base = draft.get('base_version')
        lines.append(f"草稿：有未发布草稿（更新于 {_time(draft.get('updated_at'), zone)}"
                     f"{f'，基于 v{base}' if base else ''}）")
    if isinstance(usage, dict):
        window = usage.get('window_days') if type(usage.get('window_days')) is int else 30
        if kind == 'skill':
            lines.append(f"近 {window} 天：主动使用 {_count(usage, 'active_uses')} 次 · 涉及任务 {_count(usage, 'task_count')} 个")
        else:
            lines.append(f"近 {window} 天：运行 {_count(usage, 'runs')} 次（其中指纹命中 {_count(usage, 'fingerprint_hits')} 次）"
                         f" · 涉及监控 {_count(usage, 'monitor_count')} 个")
        if isinstance(usage.get('quality'), str) and usage['quality']:
            lines.append(f"质量：{usage['quality']}")
    return '\n'.join(lines)
