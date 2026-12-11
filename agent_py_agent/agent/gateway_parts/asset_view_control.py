# LLM: 只读视图：清单来自原 Store、授权 skill 快照与监控描述符，一条命令只读一次清单；不写盘、不取写锁、不新增锁。
#   owner 沿 _request_agent_for_scope（与 /schedule 同源），飞书与 TUI 共用同一份数据和渲染，只有飞书收口行数与描述长度。
# 模块用途: /workflow、/script、/skill 的列表与详情；渲染函数可接收 usage（S3 的使用统计）供领域外接线。
from __future__ import annotations

import json
import re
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
_AUTO_DESC_TRAILER = '（这段说明由系统按定义自动生成。）'
_CONDITION_OPERATORS = {'eq': '=', 'neq': '≠', 'ne': '≠', 'gt': '>', 'gte': '≥', 'lt': '<', 'lte': '≤',
                        'in': '∈', 'not_in': '∉', 'regex': '匹配'}


def _flatten_json_value(value, depth: int = 0) -> str:
    if depth > 3:
        return '…'
    if value is None:
        return '空'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return ' '.join(value.split())
    if isinstance(value, (list, tuple)):
        items = [_flatten_json_value(item, depth + 1) for item in value[:6]]
        text = '、'.join(item for item in items if item)
        return f'{text}…' if len(value) > 6 and text else text
    if isinstance(value, dict):
        preferred = [key for key in ('message', 'error', 'detail', 'reason', 'code', 'status') if key in value]
        keys = preferred or list(value)[:6]
        parts = [f'{key}: {_flatten_json_value(value[key], depth + 1)}' for key in keys]
        return ' · '.join(part for part in parts if part)
    return str(value)


_JSON_PAYLOAD_START = re.compile(r'[{\[]\s*["{\[]')


# LLM: 整行或"前缀: {...}"形式的 JSON 先按字段脱敏再展平；截断或残缺的 JSON 载荷不回显。
# 函数用途: 把一行里的原始 JSON 载荷换成脱敏后的可读文本。
def _strip_raw_json(line: str) -> str:
    from ..common.log_redaction import redact_sensitive_value

    stripped = line.strip()
    if stripped[:1] in ('{', '['):
        start = 0
    else:
        match = _JSON_PAYLOAD_START.search(stripped)
        if match is None:
            return line
        start = match.start()
    prefix, body = stripped[:start].rstrip(), stripped[start:]
    try:
        parsed, end = json.JSONDecoder().raw_decode(body)
    except ValueError:
        if _JSON_PAYLOAD_START.match(body) is None:
            return line
        return f'{prefix} （原始详情已省略）'.strip()
    if not isinstance(parsed, (dict, list)):
        return line
    safe = redact_sensitive_value(parsed, redacted_marker='[REDACTED]', redact_assignment_labels=True)
    return ' '.join(part for part in (prefix, _flatten_json_value(safe), body[end:].strip()) if part)


# LLM: 视图输出统一净化凭据、宿主绝对路径与裸 JSON，避免任何只读详情泄漏秘密、主机目录拓扑或原始载荷。
# 函数用途: 净化展示文本；multiline=True 时保留换行，否则压成单行。
def clean_view_text(value, *, multiline: bool = False) -> str:
    from ..common.log_redaction import redact_sensitive_output_text, redact_sensitive_text
    from ..conversation.channels import redact_host_absolute_paths

    if not isinstance(value, str) or not value:
        return ''
    lines = [_strip_raw_json(raw) for raw in value.splitlines()] if multiline else [_strip_raw_json(value)]
    joined = '\n'.join(lines) if multiline else ' '.join(lines)
    redacted = redact_sensitive_output_text(joined, redacted_marker='[REDACTED]', redact_assignment_labels=True)
    cleaned = redact_host_absolute_paths(redact_sensitive_text(redacted))
    if multiline:
        return '\n'.join(cleaned.splitlines()).strip()
    return ' '.join(cleaned.split())


# LLM: 本机完整显示描述；IM 按 max_im_chars 截断并附统一提示，/workflow、/script、/skill 与 /schedule 共用。
# 函数用途: 按通道裁剪资产或监控的完整描述文本。
def trim_description_for_surface(text, *, surface: str = 'local', max_im_chars: int = 1500) -> str:
    cleaned = clean_view_text(text, multiline=True)
    if not cleaned:
        return ''
    if surface == 'im' and len(cleaned) > max_im_chars:
        return cleaned[:max_im_chars] + f'……（共 {len(cleaned)} 字，可在对话中让助手发送完整描述）'
    return cleaned


# LLM: 取第一条有信息量的非空行并截断；若首行仅重复资产名（如自动回填的"【用途】<名称>"），顺延取下一行。
# 函数用途: 生成被调资产或步骤的简短单行描述摘要。
def short_description_first_line(text, *, exclude_name: str = '', limit: int = 40) -> str:
    if not isinstance(text, str) or not text:
        return ''
    clean_name = clean_view_text(exclude_name).rstrip('。.!！') if exclude_name else ''
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped == _AUTO_DESC_TRAILER:
            continue
        line = clean_view_text(stripped)
        if not line:
            continue
        normalized = line.removeprefix('【用途】').strip()
        comparable = normalized.rstrip('。.!！')
        if clean_name and comparable == clean_name:
            continue
        chosen = normalized or line
        return chosen if len(chosen) <= limit else chosen[:limit].rstrip() + '…'
    return ''


# LLM: IM 消息整体兜底收口，按行边界截断在飞书单条消息上限以内，避免极端多规则/多引用溢出。
# 函数用途: 保证 IM 通道渲染文本不超过单条消息长度上限。
def fit_im_message(text: str, *, surface: str = 'local', max_chars: int = 7500) -> str:
    if surface != 'im' or len(text) <= max_chars:
        return text
    suffix = '\n……（内容较长已收口，可在对话中查看完整详情）'
    budget = max(200, max_chars - len(suffix))
    cut = text[:budget]
    boundary = cut.rfind('\n')
    return (cut[:boundary] if boundary > budget // 2 else cut).rstrip() + suffix


def _subworkflow_id(step: dict) -> str:
    from ..assets.workflow_store import normalize_workflow_asset_id

    # 只有子工作流步骤才按 config 里的 workflow_id 调用子流程；通知、模型等步骤的同名配置不是调用关系。
    config = step.get('config') if step.get('mode') == 'subworkflow' and isinstance(step.get('config'), dict) else {}
    for candidate in (step.get('subworkflow_ref'), config.get('workflow_id'),
                      config.get('subworkflow_id'), config.get('subworkflow_ref')):
        if isinstance(candidate, str) and candidate.strip():
            normalized = normalize_workflow_asset_id(candidate.strip())
            if normalized:
                return normalized
    return ''


def step_asset_refs(steps) -> dict[str, list[str]]:
    workflows, scripts, skills = [], [], []
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        script_id = step.get('script_id')
        if isinstance(script_id, str) and script_id.strip():
            scripts.append(script_id.strip())
        for skill_id in step.get('skill_ids') or ():
            if isinstance(skill_id, str) and skill_id.strip():
                skills.append(skill_id.strip())
        sub_wf = _subworkflow_id(step)
        if sub_wf:
            workflows.append(sub_wf)
        tool_spec = step.get('tool_spec') if isinstance(step.get('tool_spec'), dict) else (
            step.get('config') if step.get('mode') == 'tool_call' and isinstance(step.get('config'), dict) else None)
        if isinstance(tool_spec, dict):
            tool_name = str(tool_spec.get('tool_name') or '').strip()
            args = tool_spec.get('arguments') if isinstance(tool_spec.get('arguments'), dict) else {}
            if tool_name == 'scripts' and isinstance(args.get('script_id'), str) and args['script_id'].strip():
                scripts.append(args['script_id'].strip())
            elif tool_name == 'workflows' and isinstance(args.get('workflow_id'), str) and args['workflow_id'].strip():
                from ..assets.workflow_store import normalize_workflow_asset_id

                workflows.append(normalize_workflow_asset_id(args['workflow_id'].strip()))
    return {
        'workflows': list(dict.fromkeys(workflows)),
        'scripts': list(dict.fromkeys(scripts)),
        'skills': list(dict.fromkeys(skills)),
    }


def _plain_scalar(value) -> str:
    if value is None:
        return '空'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        parts = [_plain_scalar(item) for item in value[:4]]
        joined = '/'.join(part for part in parts if part)
        return f'{joined}…' if len(value) > 4 and joined else joined
    text = clean_view_text(str(value))
    return text if len(text) <= 24 else text[:24].rstrip() + '…'


def _plain_condition_text(condition, depth: int = 0, *, limit: int = 48) -> str:
    if depth > 4 or condition in (None, '', {}):
        return ''
    if isinstance(condition, str):
        text = clean_view_text(condition)
        return text if len(text) <= limit else text[:limit].rstrip() + '…'
    if not isinstance(condition, dict):
        return ''
    op = condition.get('op')
    if op in ('and', 'or') and isinstance(condition.get('conditions'), list):
        joiner = ' 且 ' if op == 'and' else ' 或 '
        body = joiner.join(filter(None, (_plain_condition_text(item, depth + 1, limit=limit)
                                         for item in condition['conditions'][:4])))
        return body if len(body) <= limit else body[:limit].rstrip() + '…'
    ref = condition.get('ref') if op else condition
    subject = ''
    if isinstance(ref, dict):
        subject = '.'.join(clean_view_text(str(part)) for part in (ref.get('step_id'), ref.get('key'))
                           if part not in (None, ''))
    elif isinstance(condition.get('left'), str):
        subject = clean_view_text(condition['left'])
    if op in ('exists', 'not_exists'):
        text = f"{subject} {'存在' if op == 'exists' else '不存在'}".strip()
    elif op == 'truthy':
        text = f'{subject} 为真'.strip()
    elif op in _CONDITION_OPERATORS:
        rhs = condition.get('value', condition.get('right'))
        text = f'{subject} {_CONDITION_OPERATORS[op]} {_plain_scalar(rhs)}'.strip()
    elif 'equals' in condition:
        text = f"{subject} = {_plain_scalar(condition.get('equals'))}".strip()
    else:
        return ''
    return text if len(text) <= limit else text[:limit].rstrip() + '…'


def format_used_asset_label(kind: str, asset_id: str, *, asset_lookup=None, include_kind: bool = True) -> str:
    info = asset_lookup(kind, asset_id) if callable(asset_lookup) else None
    fallback_id = asset_id.rpartition(':')[2] if kind == 'skill' and ':' in asset_id else asset_id
    name = (info.get('name') if isinstance(info, dict) else '') or clean_view_text(fallback_id) or fallback_id
    desc = info.get('description_first_line', '') if isinstance(info, dict) else ''
    body = f'{name}（{desc}）' if desc else name
    return f'{_LABELS.get(kind, kind)} {body}' if include_kind else body


def _step_fallback(mode_label: str, step_id: str, step_name: str, step_desc: str) -> str:
    title = step_name if step_name and step_name != step_id else ''
    if title and step_desc and step_desc != title:
        return f'{mode_label} {title}（{step_desc}）'
    if title:
        return f'{mode_label} {title}'
    if step_desc:
        return f'{mode_label}（{step_desc}）'
    return mode_label


def _step_branch_clause(step: dict, next_seq_id: str | None, outgoing_edges: list[tuple[str, str]]) -> str:
    mode = str(step.get('mode') or '')
    cond_raw = step.get('condition')
    if cond_raw in (None, '', {}) and mode in ('condition', 'condition_branch'):
        config = step.get('config') if isinstance(step.get('config'), dict) else {}
        cond_raw = config.get('expression', '')
    cond_text = _plain_condition_text(cond_raw)
    targets, seen = [], {}
    for target_id, label in outgoing_edges:
        if target_id not in seen:
            seen[target_id] = label
            targets.append(target_id)
        elif label and not seen[target_id]:
            seen[target_id] = label
    for target_id in step.get('next_step_ids') or ():
        if isinstance(target_id, str) and target_id.strip() and target_id.strip() not in seen:
            clean_target = clean_view_text(target_id.strip())
            seen[clean_target] = ''
            targets.append(clean_target)
    has_labels = any(seen[target] for target in targets)
    show_targets = bool(targets) and (
        mode in ('condition', 'condition_branch')
        or len(targets) > 1
        or has_labels
        or targets[0] != next_seq_id
    )
    rendered_targets = ''
    if show_targets:
        formatted = [f'{seen[t]}→{t}' if seen[t] else t for t in targets[:4]]
        if len(targets) > 4:
            formatted.append(f'等{len(targets)}支')
        rendered_targets = '、'.join(formatted)
    if cond_text and rendered_targets:
        return f'；当 {cond_text}，分支：{rendered_targets}' if has_labels else f'；当 {cond_text} → {rendered_targets}'
    if cond_text:
        return f'；条件：{cond_text}'
    if rendered_targets:
        return f'；分支：{rendered_targets}' if has_labels else f'；分支 → {rendered_targets}'
    return ''


def _format_single_step(index: int, step: dict, next_seq_id: str | None,
                        outgoing_edges: list[tuple[str, str]], asset_lookup) -> str:
    step_id = clean_view_text(str(step.get('step_id') or f'step{index}')) or f'step{index}'
    step_name = clean_view_text(str(step.get('name') or ''))
    step_desc = short_description_first_line(step.get('description') or '', exclude_name=step_name or step_id)
    mode = str(step.get('mode') or '')
    script_id = str(step.get('script_id') or '').strip()
    skills = [s.strip() for s in (step.get('skill_ids') or ()) if isinstance(s, str) and s.strip()]
    sub_wf = _subworkflow_id(step)

    if mode == 'subworkflow' or sub_wf:
        if sub_wf:
            summary = f"子工作流 {format_used_asset_label('workflow', sub_wf, asset_lookup=asset_lookup, include_kind=False)}"
        else:
            summary = _step_fallback('子工作流', step_id, step_name, step_desc)
    elif mode == 'hybrid':
        parts = []
        if script_id:
            parts.append(f"脚本 {format_used_asset_label('script', script_id, asset_lookup=asset_lookup, include_kind=False)}")
        if skills:
            skill_text = '、'.join(
                format_used_asset_label('skill', sid, asset_lookup=asset_lookup, include_kind=False) for sid in skills[:4])
            if len(skills) > 4:
                skill_text += f'等{len(skills)}个'
            parts.append(f'模型 + skill {skill_text}')
        else:
            parts.append('模型')
        summary = ' + '.join(parts) if (script_id or skills) else _step_fallback('模型', step_id, step_name, step_desc)
    elif mode in ('deterministic_script', 'script') or (mode == 'script_transform' and script_id):
        if script_id:
            summary = f"脚本 {format_used_asset_label('script', script_id, asset_lookup=asset_lookup, include_kind=False)}"
        else:
            summary = _step_fallback('脚本', step_id, step_name, step_desc)
    elif mode in ('llm_skill_analysis', 'llm_prompt', 'agent_task'):
        base_label = '代理任务' if mode == 'agent_task' else '模型'
        if skills:
            skill_text = '、'.join(
                format_used_asset_label('skill', sid, asset_lookup=asset_lookup, include_kind=False) for sid in skills[:4])
            if len(skills) > 4:
                skill_text += f'等{len(skills)}个'
            summary = f'{base_label} + skill {skill_text}'
        else:
            summary = _step_fallback(base_label, step_id, step_name, step_desc)
    elif mode == 'tool_call':
        tool_spec = step.get('tool_spec') if isinstance(step.get('tool_spec'), dict) else (
            step.get('config') if isinstance(step.get('config'), dict) else {})
        tool_name = clean_view_text(str(tool_spec.get('tool_name') or '').strip())
        args = tool_spec.get('arguments') if isinstance(tool_spec.get('arguments'), dict) else {}
        if tool_name == 'scripts' and isinstance(args.get('script_id'), str) and args['script_id'].strip():
            target_id = args['script_id'].strip()
            summary = f"工具 → 脚本 {format_used_asset_label('script', target_id, asset_lookup=asset_lookup, include_kind=False)}"
        elif tool_name == 'workflows' and isinstance(args.get('workflow_id'), str) and args['workflow_id'].strip():
            target_id = args['workflow_id'].strip()
            summary = f"工具 → 工作流 {format_used_asset_label('workflow', target_id, asset_lookup=asset_lookup, include_kind=False)}"
        elif tool_name:
            note = step_desc or (step_name if step_name and step_name not in (step_id, tool_name) else '')
            summary = f'工具 {tool_name}（{note}）' if note else f'工具 {tool_name}'
        else:
            summary = _step_fallback('工具', step_id, step_name, step_desc)
    elif mode in ('condition', 'condition_branch'):
        summary = _step_fallback('条件分支', step_id, step_name, step_desc)
    elif mode == 'script_transform':
        summary = _step_fallback('数据转换', step_id, step_name, step_desc)
    elif mode == 'http_request':
        summary = _step_fallback('HTTP 请求', step_id, step_name, step_desc)
    elif mode == 'approval_wait':
        summary = _step_fallback('等待审批', step_id, step_name, step_desc)
    elif mode == 'notification':
        summary = _step_fallback('通知', step_id, step_name, step_desc)
    else:
        summary = _step_fallback(clean_view_text(mode) or '步骤', step_id, step_name, step_desc)

    return f'{index}. {step_id}：{summary}{_step_branch_clause(step, next_seq_id, outgoing_edges)}'


# LLM: 统一渲染工作流有序步骤（含模式、被调资产名+首行短描述、条件/分支下一跳）；超 max_lines 时末尾收口"…共 N 步"。
# 函数用途: 供 /workflow <id> 与 /schedule <id> 共用同一套步骤行格式。
def format_workflow_step_lines(steps, *, edges=(), asset_lookup=None, max_lines: int | None = None) -> list[str]:
    items = list(steps or ())
    if not items:
        return []
    edge_map: dict[str, list[tuple[str, str]]] = {}
    for edge in edges or ():
        if isinstance(edge, dict) and isinstance(edge.get('from_step_id'), str) and isinstance(edge.get('to_step_id'), str):
            source = clean_view_text(edge['from_step_id'])
            target = clean_view_text(edge['to_step_id'])
            if source and target:
                edge_map.setdefault(source, []).append((target, clean_view_text(edge.get('label') or '')))
    shown = items[:max_lines] if (type(max_lines) is int and max_lines > 0) else items
    lines = []
    for idx, step in enumerate(shown, 1):
        if not isinstance(step, dict):
            lines.append(f'{idx}. {clean_view_text(str(step))}')
            continue
        next_item = items[idx] if idx < len(items) else None
        next_seq_id = clean_view_text(str(next_item.get('step_id') or '')) if isinstance(next_item, dict) else None
        source_id = clean_view_text(str(step.get('step_id') or ''))
        lines.append(_format_single_step(idx, step, next_seq_id or None, edge_map.get(source_id, []), asset_lookup))
    if len(shown) < len(items):
        lines.append(f'…共 {len(items)} 步')
    return lines


def _index_skill_rows(skill_rows) -> tuple[dict[str, dict], dict[tuple[str, str], dict], dict[str, dict]]:
    from ..assets import skill_asset_id
    from ..assets.description_scope import skill_description_fields

    priority = {source: rank for rank, source in enumerate(('workspace', 'owner', 'learned', 'shared', 'builtin'))}
    by_stable, by_scoped, by_bare, bare_ranks = {}, {}, {}, {}
    for raw in skill_rows or ():
        if not isinstance(raw, dict):
            continue
        meta = raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}
        source = str(meta.get('source') or raw.get('source') or '')
        stable_id = str(meta.get('stable_id') or raw.get('stable_id') or '')
        raw_name = str(raw.get('name') or raw.get('id') or '')
        desc_text = raw.get('description') if 'description' in raw else skill_description_fields(raw)['description']
        entry = {
            'kind': 'skill',
            'id': str(raw.get('id') or raw_name),
            'name': clean_view_text(raw_name) or str(raw.get('id') or ''),
            'description_first_line': short_description_first_line(desc_text, exclude_name=raw_name),
        }
        if stable_id:
            by_stable.setdefault(stable_id, entry)
        aliases = {str(raw.get('id') or ''), raw_name}
        try:
            if raw_name:
                aliases.add(skill_asset_id(raw_name))
        except ValueError:
            pass
        rank = priority.get(source, len(priority))
        for alias in aliases:
            if not alias:
                continue
            if source:
                by_scoped.setdefault((source, alias), entry)
            if alias not in by_bare or rank < bare_ranks[alias]:
                by_bare[alias] = entry
                bare_ranks[alias] = rank
    return by_stable, by_scoped, by_bare


# LLM: 按需点查指定 ID 的工作流、脚本与 skill，不扫描无关全量目录，O(引用资产数) 完成解析。
# 函数用途: 为 /schedule <id> 与单工作流详情构造 (kind, ref) -> {name, description_first_line, definition?} 查询闭包。
def resolve_owner_asset_catalog(owner_agent, owner_home, *, workflow_ids=(), script_ids=(), skill_refs=(),
                                preloaded: dict | None = None):
    from ..assets import safe_asset_id, skill_asset_id
    from ..assets.asset_description import description_block_of, description_view
    from ..assets.description_scope import read_description_block
    from ..assets.script_store import ScriptStore
    from ..assets.skill_adapter import list_owner_skill_descriptors
    from ..assets.workflow_store import WorkflowStore, normalize_workflow_asset_id

    home = Path(owner_home).absolute() if owner_home is not None else None
    workspace = getattr(owner_agent, 'effective_workspace_root', None)
    workflows_cache: dict[str, dict] = {}
    scripts_cache: dict[str, dict] = {}
    pre_workflows = {row['id']: row for row in (preloaded or {}).get('workflow', ()) if isinstance(row, dict) and 'id' in row}
    pre_scripts = {row['id']: row for row in (preloaded or {}).get('script', ()) if isinstance(row, dict) and 'id' in row}
    pre_blocks = (preloaded or {}).get('workflow_blocks') or {}

    wstore = None
    for raw_wid in dict.fromkeys(workflow_ids or ()):
        if not isinstance(raw_wid, str) or not raw_wid.strip():
            continue
        wid = normalize_workflow_asset_id(raw_wid.strip())
        try:
            wid = safe_asset_id(wid)
        except ValueError:
            continue
        if wid in pre_workflows:
            raw = pre_workflows[wid]
            raw_name = str(raw.get('name') or wid)
            owned = raw.get('scope_layer', 'owner') == 'owner'
            block = pre_blocks.get(wid) if wid in pre_blocks else (
                read_description_block(home, 'workflow', wid) if (owned and home is not None) else None)
            desc_text = (description_view(block)['text']
                         or description_view(description_block_of(raw.get('metadata')))['text']
                         or str(raw.get('summary') or ''))
            workflows_cache[wid] = {
                'kind': 'workflow', 'id': wid, 'name': clean_view_text(raw_name) or wid,
                'description_first_line': short_description_first_line(desc_text, exclude_name=raw_name),
                'steps': raw.get('steps') or (), 'edges': raw.get('edges') or (),
            }
            continue
        if home is None:
            continue
        try:
            if wstore is None:
                wstore = WorkflowStore(home, workspace_root=workspace)
            defn = wstore.get_workflow(wid)
        except (OSError, ValueError, TypeError, KeyError):
            defn = None
        if defn is not None:
            desc = defn.descriptor
            raw_name = str(desc.name or wid)
            block = read_description_block(home, 'workflow', wid) if desc.scope_layer == 'owner' else None
            desc_text = (description_view(block)['text']
                         or description_view(description_block_of(desc.metadata))['text']
                         or str(desc.summary or ''))
            workflows_cache[wid] = {
                'kind': 'workflow', 'id': wid, 'name': clean_view_text(raw_name) or wid,
                'description_first_line': short_description_first_line(desc_text, exclude_name=raw_name),
                'steps': [step.to_dict() for step in defn.steps], 'edges': list(defn.edges),
            }

    sstore = None
    for raw_sid in dict.fromkeys(script_ids or ()):
        if not isinstance(raw_sid, str) or not raw_sid.strip():
            continue
        try:
            sid = safe_asset_id(raw_sid.strip())
        except ValueError:
            continue
        raw = pre_scripts.get(sid)
        if raw is None and home is not None:
            try:
                if sstore is None:
                    sstore = ScriptStore(home, workspace_root=workspace)
                raw = sstore.get_script(sid)
            except (OSError, ValueError, TypeError, KeyError):
                raw = None
        if isinstance(raw, dict):
            raw_name = str(raw.get('name') or sid)
            owned = raw.get('scope_layer', 'owner') == 'owner'
            block = read_description_block(home, 'script', sid) if (owned and home is not None) else None
            desc_text = (description_view(block)['text']
                         or description_view(description_block_of(raw.get('metadata')))['text']
                         or str(raw.get('summary') or ''))
            scripts_cache[sid] = {
                'kind': 'script', 'id': sid, 'name': clean_view_text(raw_name) or sid,
                'description_first_line': short_description_first_line(desc_text, exclude_name=raw_name),
            }

    skill_rows = (preloaded or {}).get('skill')
    if skill_rows is None and any(isinstance(ref, str) and ref.strip() for ref in (skill_refs or ())):
        skill_rows = []
        if home is not None:
            try:
                skill_rows = _skills(owner_agent, home, workspace, list_owner_skill_descriptors)
            except (OSError, ValueError, TypeError, KeyError):
                skill_rows = []
        if not skill_rows and callable(getattr(owner_agent, 'current_skill_snapshot', None)):
            try:
                entries = owner_agent.current_skill_snapshot().enabled_entries()
            except Exception:
                entries = ()
            for entry in entries or ():
                stable = str(getattr(entry, 'stable_id', '') or '')
                ename = str(getattr(entry, 'name', '') or stable.rpartition(':')[2] or '')
                if ename:
                    skill_rows.append({'id': ename, 'name': ename, 'summary': str(getattr(entry, 'description', '') or ''),
                                       'metadata': {'stable_id': stable, 'source': stable.partition(':')[0] if ':' in stable else ''}})
    by_stable, by_scoped, by_bare = _index_skill_rows(skill_rows)

    def lookup(kind: str, ref: str) -> dict | None:
        if not isinstance(ref, str) or not ref.strip():
            return None
        key = ref.strip()
        if kind == 'workflow':
            from ..assets.workflow_store import normalize_workflow_asset_id

            return workflows_cache.get(normalize_workflow_asset_id(key))
        if kind == 'script':
            return scripts_cache.get(key)
        if kind == 'skill':
            if key in by_stable:
                return by_stable[key]
            if ':' in key:
                req_source, _, bare = key.rpartition(':')
                if (req_source, bare) in by_scoped:
                    return by_scoped[(req_source, bare)]
                try:
                    aid = skill_asset_id(bare)
                    if (req_source, aid) in by_scoped:
                        return by_scoped[(req_source, aid)]
                except ValueError:
                    pass
                return by_bare.get(bare)
            if key in by_bare:
                return by_bare[key]
            try:
                return by_bare.get(skill_asset_id(key))
            except ValueError:
                return None
        return None

    return lookup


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
def _execute(owner_agent, command, *, surface, label, usage_provider, max_im_steps=25):
    kind = command.kind
    if kind not in {'script', 'skill'}:
        return ConversationControlResult(kind, False, '用法：/script 或 /skill', error_code='ASSET_VIEW_USAGE')
    parts = str(command.value or '').split()
    if len(parts) > 1:
        return ConversationControlResult(kind, False, f'用法：/{kind} 或 /{kind} <ID>', error_code='ASSET_VIEW_USAGE')
    wanted = parts[0].removeprefix(f'{kind}:') if parts else ''
    try:
        view = collect_asset_view(owner_agent, kind, used_by=bool(wanted) or kind == 'script', target_id=wanted)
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
        refs = step_asset_refs(item.get('step_specs') or ())
        lookup = resolve_owner_asset_catalog(
            owner_agent, home,
            workflow_ids=refs['workflows'], script_ids=refs['scripts'], skill_refs=refs['skills'],
            preloaded=view.get('_loaded'),
        )
        max_steps = max_im_steps if surface == 'im' else None
        item = {
            **item,
            'draft': _draft_facts(home, item['id']),
            'step_lines': format_workflow_step_lines(
                item.get('step_specs') or (), edges=item.get('edges') or (),
                asset_lookup=lookup, max_lines=max_steps,
            ),
        }
    usage = _usage(usage_provider, home, kind, item['id']) if usage_provider else None
    text = render_asset_detail(kind, item, surface=surface, usage=usage, zone=zone)
    return ConversationControlResult(kind, True, fit_im_message(f'{label}\n{text}{_notice(view)}', surface=surface),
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
def collect_asset_view(owner_agent, kind, *, used_by=True, target_id=''):
    from dataclasses import fields

    from ..assets.description_scope import read_description_blocks
    from ..assets.descriptor import AssetDescriptor
    from ..assets.monitor_adapter import list_monitor_refs
    from ..assets.script_store import ScriptStore
    from ..assets.skill_adapter import list_owner_skill_descriptors
    from ..assets.topology import _connect, _index_nodes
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
        'workflow': lambda: [item.descriptor.to_dict() | {'steps': [step.to_dict() for step in item.steps],
                                                          'edges': list(item.edges)}
                             for item in WorkflowStore(home, workspace_root=workspace).list_workflows(
                                 errors=item_errors['workflow'])],
        'skill': lambda: _skills(owner_agent, home, workspace, list_owner_skill_descriptors,
                                 errors=item_errors['skill']),
        'monitor': lambda: list_monitor_refs(home, errors=item_errors['monitor']),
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
    candidates = loaded[kind]
    if target_id:
        candidates = [
            raw for raw in candidates
            if target_id in (raw['id'], (raw.get('metadata') if isinstance(raw.get('metadata'), dict) else {}).get('stable_id'))
        ]
    if kind in ('script', 'workflow'):
        summary_errors = []
        _project_summaries(home, candidates, summary_errors)
        errors.extend(summary_errors)
        notice_errors.extend(summary_errors)
    names, incoming = {}, {}
    if used_by and candidates:
        known = {field.name for field in fields(AssetDescriptor)} | {'schema_version'}
        nodes = _index_nodes([
            {key: value for key, value in row.items() if key in known and key != 'metadata'}
            | {'metadata': {key: value for key, value in (row.get('metadata') or {}).items() if key != DESCRIPTION_KEY}}
            for name in ('script', 'workflow', 'skill', 'monitor') for row in loaded[name]])
        edges = _connect(nodes, stable_order=False)
        names = nodes
        for edge in edges:
            if edge['from'] != edge['to'] and edge['from'] in names and not names[edge['from']].get('missing'):
                incoming.setdefault(edge['to'], set()).add(edge['from'])
    monitors = _monitors_by_workflow(loaded['monitor'])
    # 列表只读描述预览：一次列目录，只读确有旁路文件的候选 Owner 层资产。
    blocks = read_description_blocks(home, kind, [raw['id'] for raw in candidates
                                                  if raw.get('scope_layer', 'owner') == 'owner'])
    rows = []
    for raw in candidates:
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
            '_loaded': {**loaded, 'workflow_blocks': blocks if kind == 'workflow' else {}},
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
        row['step_specs'] = list(raw.get('steps', ()))
        row['edges'] = list(raw.get('edges', ()))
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
    raw_text = row.get('description') or ''
    text = trim_description_for_surface(raw_text, surface=surface, max_im_chars=max_im_chars)
    if not text:
        return ['描述：暂无描述']
    if row.get('description_origin') == 'skill_md':
        return [f'描述：{text}', '  来自 SKILL.md（未单独写描述）']
    by = row.get('description_updated_by') or {}
    author = clean_view_text(by.get('display') or by.get('kind') or '未知') or '未知'
    source = clean_view_text(row.get('description_source') or '未知') or '未知'
    return [f'描述：{text}', f"  描述版本 r{row.get('description_revision', 0)} · 更新于 "
            f"{_time(row.get('description_updated_at'), zone)} · 作者 {author} · 来源 {source}"]


# LLM: 引用按 refs 四类列出；空类不显示。
# 函数用途: 渲染引用段。
def _refs_line(refs):
    names = {'workflows': '工作流', 'scripts': '脚本', 'skills': 'skill', 'monitors': '监控'}
    parts = [f"{label} {'、'.join(clean_view_text(str(item)) for item in refs[key])}" for key, label in names.items()
             if isinstance(refs.get(key), (list, tuple)) and refs[key]]
    return '引用：' + ('；'.join(parts) if parts else '无')


def _workflow_detail_step_lines(row, surface, *, max_im_steps=25):
    max_steps = max_im_steps if surface == 'im' else None
    if isinstance(row.get('step_lines'), list):
        step_lines = row['step_lines']
    elif row.get('step_specs'):
        step_lines = format_workflow_step_lines(row['step_specs'], edges=row.get('edges') or (), max_lines=max_steps)
    elif row.get('steps'):
        step_lines = format_workflow_step_lines(row['steps'], edges=row.get('edges') or (), max_lines=max_steps)
    else:
        step_lines = []
    return ['步骤：', *step_lines] if step_lines else ['步骤：无']


# LLM: 详情字段固定；usage 只在提供时追加使用统计段。
# 函数用途: 渲染详情；usage 为该资产的使用统计或 None。
def render_asset_detail(kind, row, *, surface='local', usage=None, zone=None, max_im_chars=1500):
    zone = zone or ZoneInfo('UTC')
    title_name = clean_view_text(row.get('name') or row['id']) or row['id']
    lines = [f"{_LABELS[kind]}：{title_name}（{row['id']}）",
             *_description_lines(row, surface, zone, max_im_chars)]
    state = '启用' if row['enabled'] else '停用'
    if kind == 'skill':
        source_text = clean_view_text(row.get('source') or '未知') or '未知'
        lines.append(f"版本：{_version(row)} · 生命周期：{_lifecycle(row, usage)} · 来源 {source_text}")
        if row.get('when_to_use'):
            lines.append(f"适用场景：{clean_view_text(row['when_to_use'])}")
    else:
        lines.append(f"版本：{_version(row)} · 状态：{state} · 层：{row['scope_layer']}")
    if kind == 'workflow':
        lines.extend(_workflow_detail_step_lines(row, surface))
    lines.append(_refs_line(row['refs']))
    used = [f"{_LABELS.get(item['kind'], item['kind'])} {clean_view_text(item['name']) or item['id']}（{item['id']}）"
            for item in row['used_by'] if item['kind'] != 'monitor']
    monitors = row.get('monitors') or {item['id']: item['name'] for item in row['used_by'] if item['kind'] == 'monitor'}
    used.extend(f'监控 {clean_view_text(name) or identifier}（{identifier}）'
                for identifier, name in sorted(monitors.items()))
    if surface == 'im' and len(used) > 20:
        used_text = '、'.join(used[:20]) + f'……（共 {len(used)} 处）'
    else:
        used_text = '、'.join(used) if used else '暂无'
    lines.append('被使用：' + used_text)
    if kind != 'skill':
        summary = row['runtime_summary']
        lines.append(f"运行摘要：共 {summary.get('run_count', 0)} 次 · 最近 {_last_run(row, zone)} · "
                     f"连续失败 {summary.get('consecutive_failures', 0)} 次")
        if summary.get('last_error'):
            cleaned_error = clean_view_text(str(summary['last_error']))[:200]
            if cleaned_error:
                lines.append(f'  最近错误：{cleaned_error}')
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
            lines.append(f"质量：{clean_view_text(usage['quality'])}")
    return fit_im_message('\n'.join(lines), surface=surface)
