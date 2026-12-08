# LLM: 纯函数叶子模块（只依赖 W0 描述块纯函数与标准库，不导入存储，避免导入环）：草稿读写与宽松校验在工作流工具里，
#   本模块只做确定性补全建议，不调用模型、不执行脚本、不写盘、不发布。
# 模块用途: 页面画图生成工作流（F）的 complete_draft：为每个草稿步骤匹配已有固定脚本或 skill，补安全默认值，
#   返回逐步前后差异和建议；应用补全仍由 agent 再做一次普通草稿保存。
from __future__ import annotations

import copy
import re

from .asset_description import description_block_of, description_view

# 需要固定脚本引用的步骤模式。
_SCRIPT_MODES = frozenset({'deterministic_script', 'hybrid', 'script', 'script_transform'})
# 需要 skill 引用的步骤模式。
_SKILL_MODES = frozenset({'llm_skill_analysis', 'hybrid'})


# LLM: ASCII 词按字母数字切分，中文按单字连续串取二元组；只用于确定性排序，不做语义猜测。
# 函数用途: 把一组名称和描述文本切成可比较的词集合。
def _tokens(texts):
    found = set()
    for text in texts:
        if not isinstance(text, str):
            continue
        text = text.casefold()
        found.update(re.findall(r'[a-z0-9]+', text))
        for run in re.findall(r'[一-鿿]+', text):
            found.update([run] if len(run) == 1 else (run[index:index + 2] for index in range(len(run) - 1)))
    return found


# LLM: 候选只取 id、名称、简介和描述正文；不读脚本代码或 skill 正文。
# 函数用途: 生成一条匹配候选的展示字段和词集合。
def _candidate(kind, row):
    metadata = row.get('metadata') if isinstance(row.get('metadata'), dict) else {}
    text = description_view(description_block_of(metadata))['text']
    reference = (metadata.get('stable_id') or row['id']) if kind == 'skill' else row['id']
    return {'kind': kind, 'id': row['id'], 'reference': reference, 'name': row.get('name', ''),
            'summary': row.get('summary', ''),
            'tokens': _tokens((row['id'].replace('_', ' ').replace('-', ' '), row.get('name'), row.get('summary'), text))}


# LLM: 得分=步骤词被候选覆盖的比例，同分按共同词数和 id 排序，结果完全确定；低于门槛不算匹配。
# 函数用途: 为一个步骤排出最多三个已有资产建议。
def _rank(step_tokens, candidates, *, limit=3, min_score=0.2):
    if not step_tokens:
        return []
    scored = []
    for item in candidates:
        common = len(step_tokens & item['tokens'])
        score = round(common / len(step_tokens), 3)
        if common and score >= min_score:
            scored.append((-score, -common, item['id'], item))
    return [{key: item[key] for key in ('kind', 'id', 'reference', 'name', 'summary')} | {'score': -score}
            for score, _common, _id, item in sorted(scored, key=lambda row: row[:3])[:limit]]


# LLM: 建议 id 沿步骤 id（已是安全 ID），与同类已有 id 冲突时加序号；只给建议，不创建资产。
# 函数用途: 生成需要新建资产时的建议 id、名称和描述草稿。
def _new_asset(kind, step, workflow, taken):
    base = step['step_id'][:120]
    suggested = base
    index = 2
    while suggested in taken:
        suggested = f'{base}-{index}'
        index += 1
    label = '固定脚本' if kind == 'script' else 'skill'
    text = step.get('description') if isinstance(step.get('description'), str) else ''
    return {'kind': kind, 'suggested_id': suggested, 'name': step['name'],
            'description_draft': (f"{step['name']}：工作流{workflow['name']}（{workflow['id']}）步骤 {step['step_id']} "
                                  f"使用的{label}。" + (text.strip() if text.strip() else ''))}


# LLM: 上游取画布下一跳反查与 depends_on；输出键只来自已绑定固定脚本的 io_contract.outputs，未知不猜。
# 函数用途: 为缺 inputs_map 的步骤生成从上游输出（或工作流输入）映射的骨架。
def _inputs_skeleton(step, upstream, steps_by_id, outputs_by_script, workflow_inputs):
    mapping = {}
    for source in upstream:
        script_id = steps_by_id[source].get('script_id')
        for key in outputs_by_script.get(script_id, ()):
            mapping.setdefault(key, {'step_id': source, 'key': key})
    if not upstream:
        for key in workflow_inputs:
            mapping.setdefault(key, {'step_id': '$inputs', 'key': key})
    return mapping


# LLM: 纯函数：只读传入的草稿和候选清单，不调用模型、不写盘；step_defaults 由调用方取 WorkflowStepSpec 字段默认
#   （发布时口径一致），descriptor_keys 是描述符字段名集合。返回的 definition 是补全默认值后的草稿，不自动采纳建议。
# 函数用途: 对一个草稿生成逐步建议、needs_new_asset 和前后差异。
def complete_draft(workflow_id, draft, payload, *, scripts, skills, step_defaults, descriptor_keys):
    defaults = dict(step_defaults)
    steps = [step for step in payload.get('steps', []) if isinstance(step, dict)]
    steps_by_id = {step['step_id']: step for step in steps}
    upstream = {step['step_id']: [] for step in steps}
    for step in steps:
        for target in step.get('next_step_ids') or ():
            if target in upstream and step['step_id'] not in upstream[target]:
                upstream[target].append(step['step_id'])
        for source in step.get('depends_on') or ():
            if source in steps_by_id and source not in upstream[step['step_id']]:
                upstream[step['step_id']].append(source)
    downstream = {step['step_id']: [target for target in step.get('next_step_ids') or () if target in steps_by_id]
                  for step in steps}
    script_rows = [_candidate('script', row) for row in scripts]
    skill_rows = [_candidate('skill', row) for row in skills]
    outputs_by_script = {row['id']: [key for key in (row.get('io_contract') or {}).get('outputs', ())
                                     if isinstance(key, str)] for row in scripts}
    io_contract = payload.get('io_contract') if isinstance(payload.get('io_contract'), dict) else {}
    workflow_inputs = [key for key in io_contract.get('inputs', ()) if isinstance(key, str)]
    workflow = {'id': workflow_id, 'name': payload.get('name') or workflow_id}
    results, completed = [], []
    for step in steps:
        after = copy.deepcopy(step)
        for key, value in defaults.items():
            after.setdefault(key, value)
        if not after.get('inputs_map'):
            skeleton = _inputs_skeleton(step, upstream[step['step_id']], steps_by_id, outputs_by_script, workflow_inputs)
            if skeleton:
                after['inputs_map'] = skeleton
        if not (isinstance(step.get('description'), str) and step['description'].strip()):
            ups = '、'.join(upstream[step['step_id']]) or '无'
            downs = '、'.join(downstream[step['step_id']]) or '无'
            after['description'] = f"{step['name']}。上一步：{ups}；下一步：{downs}。"
        words = _tokens((step['name'], step.get('description')))
        proposals, needs = [], []
        for kind, modes, present, rows in (('script', _SCRIPT_MODES, step.get('script_id'), script_rows),
                                           ('skill', _SKILL_MODES, step.get('skill_ids'), skill_rows)):
            if step['mode'] not in modes or present:
                continue
            ranked = _rank(words, rows)
            proposals.extend(ranked)
            if not ranked:
                needs.append(_new_asset(kind, step, workflow, {row['id'] for row in rows}))
        changes = sorted(key for key in set(step) | set(after) if step.get(key) != after.get(key))
        results.append({'step_id': step['step_id'], 'mode': step['mode'], 'before': step, 'after': after,
                        'changed_fields': changes, 'proposals': proposals, 'needs_new_asset': needs})
        completed.append(after)
    definition = {key: value for key, value in payload.items() if key != 'steps'}
    return {'workflow_id': workflow_id, 'published': False, 'base_version': draft.get('base_version'),
            'draft_updated_at': draft.get('updated_at'), 'steps': results,
            'definition': {'descriptor': {key: value for key, value in definition.items()
                                          if key in descriptor_keys and key != 'owner_id'},
                           'steps': completed,
                           **{key: value for key, value in definition.items() if key not in descriptor_keys}},
            'next_action': ('确定性建议，未发布、未保存。采纳后用 workflows(action="save", draft=true, definition=...) '
                            '保存草稿；需要新建的脚本或 skill 先建好再引用；发布用 publish 或不带 draft 的 save，并给出 description。')}
