"""资产描述生成：给四类一等公民资产写一段"人看了就明白完整逻辑"的中文说明。

用于存量回填（R3）、自动固化登记和影子运行切换。只读调用方给的资产快照，不读写存储。
模型调用走辅助模型账（purpose=asset_description）；模型不可用或返回不合格时，用确定性模板兜底。
发给模型的快照和模型返回的正文都先脱敏。

快照字段（调用方按种类组装，缺的字段直接省略）：
- monitor: name, alias, prompt, rules[{id, name, schedule_text, use_llm, prompt, uses}], execution_target{kind, id, version},
  uses[{kind, id}], checks[str], delivery
- workflow: id, name, version, summary, steps[{step_id, name, mode, script_id, skill_ids, condition, next_step_ids, description}]
- script: id, name, path, interpreter, summary, content
- skill: id, name, frontmatter_description, body
"""
from __future__ import annotations

import json
from concurrent.futures import CancelledError

from ..common.cancellation import ToolCancelled
from ..common.log_redaction import redact_sensitive_text
from .asset_description import DESCRIPTION_MAX_SIZE

KIND_LABELS = {'monitor': '监控', 'workflow': '工作流', 'script': '固定脚本', 'skill': 'skill'}
DESCRIPTION_PURPOSES: tuple[str, ...] = ('backfill', 'promotion', 'switch', 'repair')
# 快照里单个长文本字段（提示词、代码、正文）最多带给模型的字符数。
SNAPSHOT_TEXT_MAX_SIZE = 6000
# 兜底描述里摘录提示词或正文开头的字符数。
FALLBACK_EXCERPT_SIZE = 300
_PURPOSE_HINTS = {
    'backfill': '这是存量资产，之前没有说明。',
    'promotion': '这是系统刚从监控的重复操作中自动登记的资产。',
    'switch': '这是影子运行达标后、监控即将切换到的新定义。',
    'repair': '这是修复后的新版本。',
}


# LLM: 纯函数；长文本先脱敏再截断，结构字段原样保留，嵌套和条数都有上限，不可序列化的值转成短文本。
# 函数用途: 生成发给模型的有界、脱敏快照副本。
def _bounded_snapshot(value, depth: int = 0):
    if depth > 6:
        return '…'
    if isinstance(value, str):
        text = redact_sensitive_text(value)
        return text if len(text) <= SNAPSHOT_TEXT_MAX_SIZE else text[:SNAPSHOT_TEXT_MAX_SIZE] + '…（已截断）'
    if isinstance(value, dict):
        return {str(key): _bounded_snapshot(item, depth + 1) for key, item in list(value.items())[:64]}
    if isinstance(value, (list, tuple)):
        return [_bounded_snapshot(item, depth + 1) for item in list(value)[:64]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:200]


# LLM: 纯函数；按种类拼中文提示词，要求只写定义里有依据的内容、写出资产 ID、不输出凭据、限制字数。
# 函数用途: 生成"写资产描述"这次辅助模型调用的提示词。
def build_description_prompt(kind: str, snapshot, *, purpose: str = 'backfill') -> str:
    label = KIND_LABELS.get(kind, '资产')
    body = json.dumps(_bounded_snapshot(snapshot if isinstance(snapshot, dict) else {}),
                      ensure_ascii=False, indent=1, sort_keys=True)
    sections = ('用途；触发方式和频率；每一轮按顺序做哪些步骤（包括条件分支和失败时怎么办）；'
                '用到了哪些固定脚本、skill、工作流（写出它们的 ID）；结果写到哪里、通知发给谁'
                if kind == 'monitor' else
                '用途；按顺序的步骤（包括条件分支和失败处理）；输入和输出；用到了哪些固定脚本、skill、子工作流（写出 ID）'
                if kind == 'workflow' else
                '用途；怎么运行（入口、参数）；读什么、写什么、连接哪些外部系统；退出码或输出的含义'
                if kind == 'script' else '用途；适用场景；核心做法和注意事项')
    return (f'请为下面这个{label}写一段中文说明，让完全不了解它的人读完就明白它的完整逻辑。'
            f'{_PURPOSE_HINTS.get(purpose, "")}\n'
            f'要求：\n1. 依次写清：{sections}。\n'
            '2. 只写定义里有依据的内容，不要猜测或编造；定义里没有的就不写。\n'
            '3. 绝对不要写出任何密钥、token、密码、cookie 或其它凭据的值。\n'
            f'4. 总长度不超过 {DESCRIPTION_MAX_SIZE} 字，分段清楚，可以用简短的编号列表。\n'
            '5. 直接输出说明正文，不要前言、不要代码块。\n\n'
            f'{label}定义（JSON）：\n{body}')


# LLM: 纯函数，绝不抛错；压成单行、脱敏后截断。
# 函数用途: 生成兜底描述里的短摘录。
def _excerpt(value, limit: int = FALLBACK_EXCERPT_SIZE) -> str:
    if not isinstance(value, str):
        return ''
    text = ' '.join(redact_sensitive_text(value).split())
    return text if len(text) <= limit else text[:limit] + '…'


# LLM: 纯函数；只接受 {kind, id} 形状的引用，其它丢弃。
# 函数用途: 把引用列表写成"固定脚本 judge、skill rules"这样的短文本。
def _refs_text(refs) -> str:
    parts = []
    for ref in refs if isinstance(refs, (list, tuple)) else ():
        if isinstance(ref, dict) and isinstance(ref.get('id'), str) and ref.get('id'):
            parts.append(f"{KIND_LABELS.get(ref.get('kind'), '资产')} {ref['id']}")
    return '、'.join(dict.fromkeys(parts))


# LLM: 纯函数，绝不抛错；缺字段就跳过对应段落。
# 函数用途: 生成监控的兜底描述行。
def _monitor_lines(snapshot: dict) -> list[str]:
    name = _excerpt(snapshot.get('name'), 120) or '未命名监控'
    alias = _excerpt(snapshot.get('alias'), 40)
    lines = [f"【用途】{name}{f'（{alias}）' if alias else ''}。"]
    for rule in snapshot.get('rules') if isinstance(snapshot.get('rules'), list) else ():
        if not isinstance(rule, dict):
            continue
        title = _excerpt(rule.get('name'), 60) or _excerpt(rule.get('id'), 60) or '规则'
        when = _excerpt(rule.get('schedule_text'), 120) or '按计划'
        llm = '调用模型执行' if rule.get('use_llm') else '不调用模型'
        uses = _refs_text(rule.get('uses'))
        lines.append(f"【触发】{title}：{when}，{llm}{f'，用到 {uses}' if uses else ''}。")
    target = snapshot.get('execution_target')
    if isinstance(target, dict) and isinstance(target.get('id'), str) and target.get('id'):
        version = f" v{target['version']}" if target.get('version') not in (None, '') else ''
        lines.append(f"【执行】执行{KIND_LABELS.get(target.get('kind'), '资产')} {target['id']}{version}。")
    elif _excerpt(snapshot.get('prompt')):
        lines.append(f"【执行】由模型按提示词执行。提示词开头：{_excerpt(snapshot.get('prompt'))}")
    checks = [text for text in map(_excerpt, snapshot.get('checks') or ()) if text] if isinstance(
        snapshot.get('checks'), list) else []
    if checks:
        lines.append('【检查】' + '；'.join(checks[:8]) + '。')
    uses = _refs_text(snapshot.get('uses'))
    if uses:
        lines.append(f'【用到的资产】{uses}。')
    delivery = _excerpt(snapshot.get('delivery'), 120)
    if delivery:
        lines.append(f'【通知】{delivery}。')
    return lines


# LLM: 纯函数，绝不抛错；步骤按定义顺序列出，最多 40 步。
# 函数用途: 生成工作流的兜底描述行。
def _workflow_lines(snapshot: dict) -> list[str]:
    lines = [f"【用途】{_excerpt(snapshot.get('summary')) or _excerpt(snapshot.get('name'), 120) or '未命名工作流'}"]
    steps = [step for step in snapshot.get('steps') or () if isinstance(step, dict)] if isinstance(
        snapshot.get('steps'), list) else []
    names = {step.get('step_id'): _excerpt(step.get('name'), 60) or step.get('step_id') for step in steps}
    if steps:
        lines.append('【步骤】')
    for index, step in enumerate(steps[:40], 1):
        detail = [_excerpt(step.get('mode'), 40)]
        if isinstance(step.get('script_id'), str) and step.get('script_id'):
            detail.append(f"固定脚本 {step['script_id']}")
        skills = [value for value in step.get('skill_ids') or () if isinstance(value, str)] if isinstance(
            step.get('skill_ids'), list) else []
        if skills:
            detail.append('skill ' + '、'.join(skills[:8]))
        text = f"{index}. {names.get(step.get('step_id')) or '步骤'}（{'，'.join(part for part in detail if part)}）"
        condition = step.get('condition')
        if condition not in (None, '', {}):
            text += f"；条件：{_excerpt(condition if isinstance(condition, str) else json.dumps(condition, ensure_ascii=False), 120)}"
        following = [names.get(value) or value for value in step.get('next_step_ids') or ()
                     if isinstance(value, str)] if isinstance(step.get('next_step_ids'), list) else []
        if following:
            text += f"；下一步：{'、'.join(str(value) for value in following[:6])}"
        if _excerpt(step.get('description'), 160):
            text += f"。{_excerpt(step.get('description'), 160)}"
        lines.append(text)
    return lines


# LLM: 纯函数，绝不抛错；没有简介时取代码里第一行注释或文档字符串。
# 函数用途: 生成固定脚本的兜底描述行。
def _script_lines(snapshot: dict) -> list[str]:
    summary = _excerpt(snapshot.get('summary'))
    if not summary and isinstance(snapshot.get('content'), str):
        for raw in snapshot['content'].splitlines()[:40]:
            line = raw.strip().lstrip('#').strip().strip('"\'').strip()
            if line and not line.startswith('!') and not line.startswith('-*-'):
                summary = _excerpt(line, 200)
                break
    lines = [f"【用途】{summary or _excerpt(snapshot.get('name'), 120) or '未命名固定脚本'}"]
    if _excerpt(snapshot.get('path'), 200):
        interpreter = _excerpt(snapshot.get('interpreter'), 40)
        lines.append(f"【文件】{_excerpt(snapshot.get('path'), 200)}{f'（{interpreter}）' if interpreter else ''}")
    return lines


# LLM: 纯函数，绝不抛错；优先用 SKILL.md 头部描述，没有时取正文第一段。
# 函数用途: 生成 skill 的兜底描述行。
def _skill_lines(snapshot: dict) -> list[str]:
    text = _excerpt(snapshot.get('frontmatter_description'), 600)
    if not text and isinstance(snapshot.get('body'), str):
        paragraphs = [part.strip() for part in snapshot['body'].split('\n\n') if part.strip()
                      and not part.strip().startswith('#')]
        text = _excerpt(paragraphs[0], 600) if paragraphs else ''
    return [f"【用途】{text or _excerpt(snapshot.get('name'), 120) or '未命名 skill'}"]


# LLM: 纯函数，绝不抛错；只用快照里的结构字段拼模板，结果不超过描述上限，末尾注明是自动生成。
# 函数用途: 生成模型不可用时的兜底描述。
def deterministic_description(kind: str, snapshot) -> str:
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    builders = {'monitor': _monitor_lines, 'workflow': _workflow_lines, 'script': _script_lines, 'skill': _skill_lines}
    try:
        lines = builders.get(kind, _skill_lines)(snapshot)
    except Exception:  # 兜底路径不能失败：任何意外都退回到只写名字。
        lines = [f"【用途】{_excerpt(snapshot.get('name'), 120) or KIND_LABELS.get(kind, '资产')}"]
    lines.append('（这段说明由系统按定义自动生成。）')
    return _fit('\n'.join(lines))


# LLM: 纯函数；超长时尽量在换行或句号处截断，保证不超过描述上限。
# 函数用途: 把描述正文收进长度上限。
def _fit(text: str) -> str:
    text = text.strip()
    if len(text) <= DESCRIPTION_MAX_SIZE:
        return text
    cut = text[:DESCRIPTION_MAX_SIZE - 1]
    boundary = max(cut.rfind('\n'), cut.rfind('。'))
    return (cut[:boundary + 1] if boundary > DESCRIPTION_MAX_SIZE // 2 else cut).rstrip() + '…'


# LLM: 只接受完整的纯文本回复；截断、工具调用、运行状态异常都视为不合格。去掉包裹的代码块标记后再脱敏、收进上限。
# 函数用途: 从辅助模型回复里取出可用的描述正文，不合格返回空串。
def _model_text(response) -> str:
    if (getattr(response, 'truncated', False) or getattr(response, 'tool_use_blocks', None)
            or getattr(response, 'runtime_status', 'ok') not in {'', 'ok'}):
        return ''
    text = getattr(response, 'text', None)
    if not isinstance(text, str):
        return ''
    text = text.strip()
    if text.startswith('```'):
        text = text.strip('`').split('\n', 1)[-1] if '\n' in text else ''
        text = text.rsplit('```', 1)[0].strip()
    text = redact_sensitive_text(text).strip()
    return _fit(text) if text else ''


# LLM: 取消和中断原样传播；没有 agent、调用失败、回复不合格都回落到确定性模板，其它情况不抛错。
# 函数用途: 生成一段资产描述，返回 (正文, 'model' 或 'fallback')。
def generate_description(agent, kind: str, snapshot, *, purpose: str = 'backfill', request_id: str = '',
                         run_id: str = '', task_id: str = '', thread_id: str = '') -> tuple[str, str]:
    if agent is None or kind not in KIND_LABELS:
        return deterministic_description(kind, snapshot), 'fallback'
    from ..conversation.auxiliary_model_call import (
        AuxiliaryModelCallRequest,
        generate_auxiliary_model_response,
    )

    try:
        response = generate_auxiliary_model_response(AuxiliaryModelCallRequest(
            agent, build_description_prompt(kind, snapshot, purpose=purpose), request_id=request_id,
            run_id=run_id, task_id=task_id, thread_id=thread_id, purpose='asset_description'))
    except (InterruptedError, CancelledError, ToolCancelled):
        raise
    except Exception:  # 辅助模型任何失败都不能挡住描述写入，回落到确定性模板。
        return deterministic_description(kind, snapshot), 'fallback'
    text = _model_text(response)
    return (text, 'model') if text else (deterministic_description(kind, snapshot), 'fallback')
