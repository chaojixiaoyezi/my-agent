"""资产图只读视图：插件宿主资产图动作（assets.get/flow）与 R3 描述回填共用的监控、工作流、固定脚本、skill 读取。

只读：不建锁、不写盘。监控直接读一次 data/scheduler/store.json（不走 monitor_adapter 的逐条运行记录查询），
描述块读各自旁路文件；工作流、固定脚本、skill 走原存储的只读入口。快照字段按 W1 description_generator 的约定组装。
"""
from __future__ import annotations

import json
from pathlib import Path

from ..common.nofollow_fs import read_bytes_beneath
from .asset_description import description_view

ASSET_KINDS = ('monitor', 'workflow', 'script', 'skill')
# 调度账本 store.json 读取的字节上限（x10 放大夹具约 350 KB）。
_STORE_MAX_BYTES = 64 * 1024 * 1024
_QUIET_DELIVERY_MODES = frozenset({'', 'none', 'silent'})


# LLM: 纯函数；非文本返回空串，只压掉多余空白并截断。
# 函数用途: 生成有界单行文本。
def _line(value, limit: int = 200) -> str:
    return ' '.join(value.split())[:limit] if isinstance(value, str) else ''


# LLM: 只认 job_ 前缀的原调度 job，已删除的不返回；账本缺失返回空，损坏抛 ValueError 交调用方按"读不到"处理。
# 函数用途: 一次读出 owner 调度账本里全部未删除的 job {job_id: job}。
def scheduler_jobs(owner_home) -> dict[str, dict]:
    raw = read_bytes_beneath(Path(owner_home), ('data', 'scheduler', 'store.json'), max_bytes=_STORE_MAX_BYTES)
    store = json.loads(raw) if raw else {}
    jobs = store.get('jobs') if isinstance(store, dict) else None
    if not isinstance(jobs, dict):
        return {}
    return {job_id: job for job_id, job in sorted(jobs.items())
            if isinstance(job_id, str) and job_id.startswith('job_') and isinstance(job, dict)
            and job.get('status') != 'deleted'}


# LLM: 纯函数；只读 kind/表达式/间隔/时间点，未知形状返回空串。
# 函数用途: 把调度计划渲染成一句短文本。
def _schedule_text(schedule) -> str:
    if not isinstance(schedule, dict):
        return ''
    kind = schedule.get('kind')
    every = schedule.get('every_seconds')
    if kind == 'every' and type(every) in (int, float) and every > 0:
        return f'每 {int(every) // 60} 分钟' if int(every) % 60 == 0 else f'每 {int(every)} 秒'
    if kind == 'cron':
        return _line(f"cron {schedule.get('expression', '')}", 80)
    if kind == 'at':
        return _line(f"定时 {schedule.get('at', '')}", 80)
    return _line(str(kind or ''), 80)


# LLM: 纯函数；执行目标优先，其次规则 tool 的 workflows/scripts 显式参数；不解释提示词。
# 函数用途: 读出一条规则（或单任务监控）的结构化执行目标 {kind, id, version}。
def _target(entry: dict) -> dict | None:
    target = entry.get('execution_target')
    if isinstance(target, dict) and target.get('kind') in ('workflow', 'script'):
        identifier = target.get('asset_id') or target.get('id')
        if isinstance(identifier, str) and identifier:
            version = target.get('version')
            return {'kind': target['kind'], 'id': identifier, 'version': version if isinstance(version, (int, str)) else None}
    tool = entry.get('tool')
    name = tool.get('name', tool.get('tool_name')) if isinstance(tool, dict) else None
    arguments = tool.get('arguments') if isinstance(tool, dict) else None
    if name in ('workflows', 'scripts') and isinstance(arguments, dict):
        kind = name[:-1]
        identifier = arguments.get(kind + '_id')
        if isinstance(identifier, str) and identifier:
            return {'kind': kind, 'id': identifier, 'version': None}
    return None


# LLM: 规则自己的 delivery 优先，否则沿监控级；none/silent/缺失都视为不通知。
# 函数用途: 返回一条规则的通知方式。
def _delivery_mode(entry: dict, job: dict) -> str:
    delivery = entry.get('delivery') if isinstance(entry.get('delivery'), dict) else job.get('delivery')
    mode = delivery.get('mode') if isinstance(delivery, dict) else ''
    mode = mode if isinstance(mode, str) else ''
    return 'none' if mode in _QUIET_DELIVERY_MODES else mode


# LLM: 单任务监控只有一条 id 为空串的规则；规则级 uses 只经 S1 declared_rule_uses 读取。
# 函数用途: 生成监控每条规则的结构化视图。
def _rule_rows(job: dict) -> list[dict]:
    from ..scheduler.monitor_state import declared_rule_uses

    rules = job.get('rules') if isinstance(job.get('rules'), list) and job.get('rules') else None
    rule_uses = declared_rule_uses(job)
    rows = []
    for rule in rules or [job]:
        if not isinstance(rule, dict):
            continue
        identifier = str(rule.get('id') or '') if rules else ''
        rows.append({'id': identifier, 'name': _line(rule.get('name'), 120) if rules else '',
                     'enabled': rule.get('enabled') is not False if rules else job.get('status') == 'active',
                     'schedule_text': _schedule_text(rule.get('schedule')), 'use_llm': rule.get('use_llm') is not False,
                     'prompt': rule.get('prompt') if isinstance(rule.get('prompt'), str) else '',
                     'target': _target(rule), 'uses': rule_uses.get(identifier, []),
                     'delivery_mode': _delivery_mode(rule, job)})
    return rows


# LLM: 描述块由调用方读好传入（批量或单读）；version 是 S1 逻辑版本的字符串，不是随运行上涨的记录 version。
# 函数用途: 生成资产流程图与描述回填共用的监控视图。
def monitor_view(job_id: str, job: dict, block) -> dict:
    from ..scheduler.monitor_state import declared_uses, monitor_logic_version
    from .monitor_adapter import monitor_asset_refs

    return {'id': job_id, 'name': _line(job.get('name'), 120) or job_id, 'alias': _line(job.get('alias'), 32),
            'version': str(monitor_logic_version(job)), 'status': job.get('status', ''),
            'description': description_view(block)['text'], 'rules': _rule_rows(job), 'uses': declared_uses(job),
            'refs': monitor_asset_refs(job), 'creation_basis': _line(job.get('creation_basis'), 500)}


# LLM: 只带结构化检查的工具名，不带参数值；W1 会再脱敏、截断。
# 函数用途: 生成 W1 监控快照。
def monitor_snapshot(view: dict, job: dict) -> dict:
    checks = [f"{key}: {_line(str(value.get('name', value.get('tool_name', ''))), 80)}"
              for key in ('precheck', 'postcheck') if isinstance(value := job.get(key), dict)]
    single = next((row for row in view['rules'] if row['id'] == ''), None)
    delivery = job.get('delivery') if isinstance(job.get('delivery'), dict) else {}
    return {'name': view['name'], 'alias': view['alias'], 'prompt': job.get('prompt') if isinstance(job.get('prompt'), str) else '',
            'rules': [{'id': row['id'], 'name': row['name'], 'schedule_text': row['schedule_text'], 'use_llm': row['use_llm'],
                       'prompt': row['prompt'], 'uses': row['uses']} for row in view['rules'] if row['id']],
            'execution_target': single['target'] if single and single['target'] else {},
            'uses': view['uses'], 'checks': checks, 'delivery': delivery.get('mode', '')}


# LLM: 发布版本号优先（revision_history 无锁只读），没有发布记录时用描述符 version。
# 函数用途: 返回工作流、固定脚本当前展示用的版本号文本。
def published_version(owner_home, kind: str, asset_id: str, fallback='') -> str:
    from .revision_history import peek_latest_version

    try:
        latest = peek_latest_version(owner_home, kind, asset_id)
    except (OSError, ValueError):
        latest = None
    return str(latest['version']) if latest else str(fallback or '')


# LLM: 只读原存储；不存在、隐藏或非 owner 层返回 None。
# 函数用途: 读取一个 owner 层工作流定义。
def owner_workflow(owner_home, workflow_id: str):
    from .workflow_store import WorkflowStore

    try:
        definition = WorkflowStore(Path(owner_home)).get_workflow(workflow_id)
    except (OSError, ValueError, KeyError):
        return None
    if definition is None or getattr(definition.descriptor, 'scope_layer', 'owner') != 'owner':
        return None
    return definition


# LLM: 步骤用原 to_dict 形状，画布连线原样；描述块由调用方传入。
# 函数用途: 生成流程图用的工作流视图。
def workflow_view(owner_home, definition, block) -> dict:
    descriptor = definition.descriptor
    return {'id': descriptor.id, 'name': descriptor.name or descriptor.id,
            'version': published_version(owner_home, 'workflow', descriptor.id, descriptor.version),
            'description': description_view(block)['text'], 'steps': [step.to_dict() for step in definition.steps],
            'edges': [dict(edge) for edge in definition.edges]}


# LLM: 只带 W1 约定的步骤字段。
# 函数用途: 生成 W1 工作流快照。
def workflow_snapshot(view: dict, summary: str) -> dict:
    keys = ('step_id', 'name', 'mode', 'script_id', 'skill_ids', 'condition', 'next_step_ids', 'description')
    return {'id': view['id'], 'name': view['name'], 'version': view['version'], 'summary': summary,
            'steps': [{key: step.get(key) for key in keys if step.get(key) not in (None, '', [], ())}
                      for step in view['steps']]}


# LLM: 只读原存储；不存在或非 owner 层（全局、工作区）返回 None。记录含代码，供模型理解逻辑。
# 函数用途: 读取一个 owner 层固定脚本记录。
def owner_script(owner_home, script_id: str) -> dict | None:
    from .script_store import ScriptStore

    try:
        record = ScriptStore(Path(owner_home)).get_script(script_id)
    except (OSError, ValueError, KeyError):
        return None
    return record if isinstance(record, dict) and record.get('scope_layer', 'owner') == 'owner' else None


# LLM: 只带 W1 约定的字段。
# 函数用途: 生成 W1 固定脚本快照。
def script_snapshot(record: dict) -> dict:
    return {'id': record['id'], 'name': record.get('name') or record['id'], 'path': record.get('entrypoint', ''),
            'interpreter': record.get('interpreter', ''), 'summary': record.get('summary', ''),
            'content': record.get('code') if isinstance(record.get('code'), str) else ''}


# LLM: 只认 owner 自建或学习来的 skill（内置、共享等只读来源返回 None）；正文走原适配器的 include_body。
# 函数用途: 读取一个 owner 可写 skill 的描述符。
def owner_skill(owner_home, skill_id: str, *, include_body=False) -> dict | None:
    from .skill_adapter import get_owner_skill_descriptor

    try:
        descriptor = get_owner_skill_descriptor(Path(owner_home).absolute(), skill_id, include_body=include_body)
    except (OSError, ValueError, KeyError):
        return None
    return descriptor if descriptor['metadata'].get('source') in ('owner', 'learned') else None


# LLM: 只带 W1 约定的字段。
# 函数用途: 生成 W1 skill 快照。
def skill_snapshot(descriptor: dict) -> dict:
    body = descriptor.get('body_markdown', '')
    return {'id': descriptor['id'], 'name': descriptor.get('name') or descriptor['id'],
            'frontmatter_description': descriptor.get('summary', ''), 'body': body if isinstance(body, str) else ''}


# LLM: R3 选择用：每类一次列举，监控与工作流/脚本描述块按目录批量读；token 是"资产被改过"的比较值
#   （监控为逻辑版本，其余为存储 revision）。只返回 owner 可写的资产：调度监控、owner 层工作流（不含隐藏）
#   与脚本、owner/learned skill。任一类读失败只跳过该类。
# 函数用途: 列出一个 owner 全部可回填资产的描述状态 [{kind, id, source, description_revision, token}]。
def description_states(owner_home) -> list[dict]:
    from ..scheduler.monitor_state import monitor_logic_version, read_description_blocks
    from .description_scope import read_description_blocks as read_asset_blocks
    from .description_scope import skill_description_fields
    from .script_store import ScriptStore
    from .skill_adapter import list_owner_skill_descriptors
    from .workflow_store import WorkflowStore

    home = Path(owner_home).absolute()
    rows = []

    def add(kind, asset_id, block, token):
        view = description_view(block)
        rows.append({'kind': kind, 'id': asset_id, 'source': view['source'],
                     'description_revision': view['revision'], 'token': token})

    try:
        jobs = scheduler_jobs(home)
        blocks = read_description_blocks(home / 'data' / 'scheduler', list(jobs))
        for job_id, job in jobs.items():
            add('monitor', job_id, blocks.get(job_id), monitor_logic_version(job))
    except (OSError, ValueError):
        pass
    try:
        workflows = [item.descriptor for item in WorkflowStore(home).list_workflows()
                     if item.descriptor.scope_layer == 'owner' and item.descriptor.metadata.get('hidden') is not True]
        blocks = read_asset_blocks(home, 'workflow', [item.id for item in workflows])
        for descriptor in workflows:
            add('workflow', descriptor.id, blocks.get(descriptor.id), descriptor.revision)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        scripts = [row for row in ScriptStore(home).list_scripts() if row.get('scope_layer', 'owner') == 'owner']
        blocks = read_asset_blocks(home, 'script', [row['id'] for row in scripts])
        for row in scripts:
            add('script', row['id'], blocks.get(row['id']), row.get('revision', 0))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        for descriptor in list_owner_skill_descriptors(home):
            if descriptor['metadata'].get('source') in ('owner', 'learned'):
                fields = skill_description_fields(descriptor)
                rows.append({'kind': 'skill', 'id': descriptor['id'], 'source': fields['description_source'],
                             'description_revision': fields['description_revision'], 'token': descriptor.get('revision', 0)})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return rows
