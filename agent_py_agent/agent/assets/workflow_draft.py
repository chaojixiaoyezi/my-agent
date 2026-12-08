# LLM: 草稿沿用 revision_history 的 asset_draft.v1 草稿叶（不在 workflows/ 正式目录，调度和 run 都读不到）；
#   本模块只做宽松校验、草稿读取和确定性补全建议，不调用模型、不执行脚本、不发布。
# 模块用途: 页面画图生成工作流（F）的草稿保存与 complete_draft：为每个草稿步骤匹配已有固定脚本或 skill，
#   补安全默认值，返回逐步前后差异和建议；应用补全仍由 agent 再做一次普通草稿保存。
from __future__ import annotations

import copy
import json
import re
from dataclasses import fields

from .asset_dependents import AssetActionError, model_metadata
from .asset_description import description_block_of, description_view
from .descriptor import AssetDescriptor, clean_json
from .revision_history import blob_get, get_draft
from .workflow_store import WORKFLOW_STEP_MODES, WorkflowDefinition, WorkflowStepSpec

# 需要固定脚本引用的步骤模式。
_SCRIPT_MODES = frozenset({'deterministic_script', 'hybrid', 'script', 'script_transform'})
# 需要 skill 引用的步骤模式。
_SKILL_MODES = frozenset({'llm_skill_analysis', 'hybrid'})
# 描述符里草稿缺省时补空数组的键。
_DESCRIPTOR_LIST_KEYS = ('access_targets', 'data_sources', 'credential_refs')


# LLM: 沿工具原参数错误出口（ValueError -> TOOL_INVALID_ARGUMENTS），文本以机器码开头并带字段路径；不回显整段定义。
# 函数用途: 构造草稿校验失败。
def _invalid(path, reason):
    return ValueError(f'ASSET_DEFINITION_INVALID: {path}: {reason}')


# LLM: 宽松只指"可缺省"：步骤必须有 step_id/name/mode，其余缺省；给出的字段仍须过严格 codec，保证日后可发布。
#   描述符缺的列表/对象键补空值、缺名用 workflow_id；模型 metadata 去掉宿主字段；步骤按原样保存，便于补全看出缺什么。
# 函数用途: 把画布或 agent 给的草稿定义规范成可存的平铺 payload，并返回被剥离的宿主 metadata 键。
def lenient_draft_payload(value, workflow_id, *, owner_id=''):
    if not isinstance(value, dict):
        raise _invalid('definition', '草稿定义必须是对象')
    descriptor = value.get('descriptor', {})
    if not isinstance(descriptor, dict):
        raise _invalid('definition.descriptor', '描述符必须是对象')
    descriptor = dict(descriptor)
    for key, target in (('id', workflow_id), ('kind', 'workflow')):
        if descriptor.get(key, target) != target:
            raise _invalid(f'definition.descriptor.{key}', f'必须与当前目标一致：{target}')
        descriptor[key] = target
    for key in _DESCRIPTOR_LIST_KEYS:
        descriptor.setdefault(key, [])
    descriptor.setdefault('io_contract', {})
    if not isinstance(descriptor.get('name'), str) or not descriptor['name'].strip():
        descriptor['name'] = workflow_id
    metadata, stripped = model_metadata(descriptor.get('metadata', {}))
    descriptor['metadata'] = metadata
    if descriptor.get('owner_id'):
        stripped = [*stripped, 'descriptor.owner_id']
    descriptor['owner_id'] = owner_id
    steps = value.get('steps', [])
    if not isinstance(steps, list):
        raise _invalid('definition.steps', '步骤必须是数组')
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise _invalid(f'definition.steps[{index}]', '步骤必须是对象')
        for key in ('step_id', 'name', 'mode'):
            if not isinstance(step.get(key), str) or not step[key].strip():
                raise _invalid(f'definition.steps[{index}].{key}', '草稿步骤至少要有 step_id、name、mode')
        if step['mode'] not in WORKFLOW_STEP_MODES:
            raise _invalid(f'definition.steps[{index}].mode', '未知步骤 mode')
    extra = {key: value[key] for key in ('body_markdown', 'enabled', 'edges', 'schedule_ids', 'datasource_ids')
             if key in value}
    try:
        payload = clean_json({**descriptor, 'steps': steps, **extra})
        definition_from_flat(payload)
    except (ValueError, TypeError, KeyError) as exc:
        raise _invalid(getattr(exc, 'field', 'definition'), str(exc)[:300]) from None
    return payload, stripped


# LLM: 描述符字段与其它字段分开后走唯一严格 from_any；不保存工具展示字段。
# 函数用途: 从平铺草稿 payload 恢复工作流定义值对象。
def definition_from_flat(payload):
    names = {item.name for item in fields(AssetDescriptor)} | {'schema_version'}
    return WorkflowDefinition.from_any({'descriptor': {key: item for key, item in payload.items() if key in names},
                                        **{key: item for key, item in payload.items() if key not in names}})


# LLM: 草稿叶及其内容寻址 blob 必须都在；缺失返回结构化错误，不拿正式定义冒充草稿。
# 函数用途: 读取当前 owner 一个工作流草稿的记录和平铺 payload。
def read_draft(owner_home, workflow_id):
    draft = get_draft(owner_home, 'workflow', workflow_id)
    if draft is None:
        raise AssetActionError('ASSET_DRAFT_NOT_FOUND', {'workflow_id': workflow_id})
    raw = blob_get(owner_home, draft['payload_blob'])
    if raw is None:
        raise AssetActionError('ASSET_HISTORY_BLOB_MISSING', {'workflow_id': workflow_id})
    return draft, json.loads(raw)


# LLM: ASCII 词按字母数字切分，中文按单字连续串取二元组；只用于确定性排序，不做语义猜测。
# 函数用途: 把名称和描述切成可比较的词集合。
def _tokens(*texts):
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
            'tokens': _tokens(row['id'].replace('_', ' ').replace('-', ' '), row.get('name'), row.get('summary'), text)}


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


# LLM: 纯函数：只读传入的草稿和候选清单，不调用模型、不写盘；默认值取 WorkflowStepSpec 字段默认，发布时口径一致。
#   返回的 definition 是补全默认值后的草稿，不自动采纳任何建议；采纳与否由 agent 决定后再做草稿保存。
# 函数用途: 对一个草稿生成逐步建议、needs_new_asset 和前后差异。
def complete_draft(workflow_id, draft, payload, *, scripts, skills):
    defaults = {item.name: item.default for item in fields(WorkflowStepSpec) if item.name in ('timeout_seconds', 'on_error')}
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
        words = _tokens(step['name'], step.get('description'))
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
    names = {item.name for item in fields(AssetDescriptor)} | {'schema_version'}
    return {'workflow_id': workflow_id, 'published': False, 'base_version': draft.get('base_version'),
            'draft_updated_at': draft.get('updated_at'), 'steps': results,
            'definition': {'descriptor': {key: value for key, value in definition.items()
                                          if key in names and key != 'owner_id'},
                           'steps': completed,
                           **{key: value for key, value in definition.items() if key not in names}},
            'next_action': ('确定性建议，未发布、未保存。采纳后用 workflows(action="save", draft=true, definition=...) '
                            '保存草稿；需要新建的脚本或 skill 先建好再引用；发布用 publish 或不带 draft 的 save，并给出 description。')}
