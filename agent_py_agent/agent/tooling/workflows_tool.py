# LLM: 工作流只由可信Owner的领域Store和Engine执行；工具不自建运行账本，不从正文猜断点或授权。
# 模块用途: 提供工作流CRUD、绑定与运行；直接使用纯schema及资产完整定义构造，不接管执行协议。
from __future__ import annotations

import copy
import json
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import fields, replace
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

_PINNED_WORKFLOW_RUN_ID: ContextVar[str | None] = ContextVar(
    'scheduled_pinned_workflow_run_id',
    default=None,
)


@contextmanager
def pinned_workflow_run_id(workflow_run_id: str | None):
    token = _PINNED_WORKFLOW_RUN_ID.set(str(workflow_run_id or '').strip() or None)
    try:
        yield
    finally:
        _PINNED_WORKFLOW_RUN_ID.reset(token)
from ..assets import AssetPostCommitReadbackError
from ..assets.asset_dependents import (
    AssetActionError,
    bound_monitors,
    change_approval_error,
    dependents,
    model_metadata,
    monitor_content_update_note,
    require_revision,
    workflow_projection,
)
from ..assets.asset_description import AssetDescriptionError
from ..assets.description_scope import description_scope
from ..assets.descriptor import AssetDescriptor, asset_descriptor_from_definition, clean_json
from ..assets.revision_history import (
    blob_get,
    delete_draft,
    draft_ids,
    get_draft,
    latest_version,
    list_versions,
    save_draft,
)
from ..assets.skill_adapter import get_owner_skill_descriptor, list_owner_skill_descriptors
from ..assets.version_diff import diff_versions, field_changes, load_snapshot
from ..assets.version_hook import _VERSION_OPERATION
from ..assets.workflow_package_template import (
    WorkflowTemplateError,
    decode_package_workflow,
    issue_package_workflow_source,
)
from ..assets.workflow_store import (
    WORKFLOW_STEP_MODES,
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
    validate_definition_eligibility,
    with_workflow_step_refs,
    workflow_content_changed,
)
from ..capability.skills import split_skill_frontmatter
from ..contracts.error_taxonomy import error_contract
from ..plugin_host.errors import HostAPIError
from ..workflows.business_scope import (
    WORKFLOW_ACTION_FIELDS,
    WORKFLOW_READ_ACTIONS,
    WorkflowPolicyRefusal,
    validate_business_request,
    workflow_list_matches,
)
from ..workflows.models import redact_bearer_values
from ..workflows.review_receipts import pending_review_error
from ..workflows.run_store import WorkflowExecutionError
from .models import ApprovalPolicy, BaseTool, ToolParameterCondition
from .scripts_tool import (
    _annotate_schema_properties,
    _annotate_shared_asset_defs,
    _description_refusal,
    _dispatch,
    _get_description_fields,
    _outcome,
    _owner,
    _plain,
    _policy,
    _post_commit_failure,
    _validate,
    _with_list_descriptions,
    search_owned_assets,
)
from .tool_spec import _spec


# LLM: 兼容当前组合标记与历史快照保留的基础 pin；只判定身份，不读取或修改 Store。
# 函数用途: 识别不能通过公开工作流回滚写入的宿主组合。
def _host_managed_composition(metadata):
    return isinstance(metadata, dict) and (isinstance(metadata.get('composition'), dict) or 'base_workflow_pin' in metadata)


# LLM: 完整定义的目标id/kind与标准Key交资产领域统一校验，引用派生沿原合同，不改变_plain顺序。
# 函数用途: 规范工具保存请求，不另维护模式或错误策略副本。
def _definition(value, workflow_id):
    value = _plain(value)
    descriptor = value.get('descriptor') if isinstance(value, dict) else None
    if isinstance(value, dict) and ('description' in value or isinstance(descriptor, dict) and 'description' in descriptor):
        # 模型常把工作流说明写进 definition 或 descriptor；说清它该放哪，不替它挪。
        where = 'definition.description' if 'description' in value else 'definition.descriptor.description'
        raise ValueError(f'ASSET_DESCRIPTOR_INVALID: {where} 不是工作流定义的字段。工作流说明用这次调用'
                         '顶层的 description 参数传（和 workflow_id 同级），并从 definition 里删掉；未产生写入')
    value['descriptor'] = _plain(asset_descriptor_from_definition(value['descriptor'], workflow_id, 'workflow'))
    return with_workflow_step_refs(WorkflowDefinition.from_any(value))


# LLM: 仅字符串叶子是匹配值，映射的键和序列化标点不构成技能标签。
# 函数用途: 展开技能描述字段的实际文本值。
def _skill_text(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, (list, tuple)):
        return []
    return [text for item in value for text in _skill_text(item)]


# LLM: 必需引用逐项经同一目录精确读取，快照存在时不能补扫；标签仅用于附加发现，缺引用绝不退回原ID伪成功。
# 函数用途: 解析当前Owner与受限快照中真实存在的Skill引用。
def _resolve_owner_skills(owner_home, step, context, *, workspace_root=None, skill_snapshot=None):
    ids, tags = getattr(step, 'skill_ids', ()), getattr(step, 'skill_tags', ())
    options = {'workspace_root': workspace_root, 'skill_snapshot': skill_snapshot}
    found = []
    for reference in ids:
        get_owner_skill_descriptor(owner_home, reference, **options)
        found.append(reference)
    if not tags:
        return list(dict.fromkeys(found))
    for descriptor in list_owner_skill_descriptors(owner_home, **options):
        text = ' '.join(text for key in ('name', 'summary', 'refs', 'tags') for text in _skill_text(descriptor.get(key)))
        if any(tag in text for tag in tags):
            reference = descriptor.get('metadata', {}).get('stable_id') or descriptor['id']
            if reference not in found:
                found.append(reference)
    return list(dict.fromkeys(found))


# LLM: 固定getter协议，正文/来源/hash均由同一个授权目录核验，不猜未来参数或重新拼路径读取。
# 函数用途: 读取一项受权Skill的完整详情。
def _skill_descriptor(owner_home, skill_id, *, workspace_root=None, skill_snapshot=None):
    return get_owner_skill_descriptor(owner_home, skill_id, include_body=True,
                                     workspace_root=workspace_root, skill_snapshot=skill_snapshot)


# LLM: 只用于只读preview，显式传递workspace_root与skill_snapshot范围；正文先脱敏再截断，缺Skill仍抛错。
# 函数用途: 为一个分析步骤生成200字以内的静态技能预览。
def _analysis_summary(step, resolved_skills, context, *, owner_home, workspace_root=None, skill_snapshot=None):
    summaries = []
    for skill_id in resolved_skills:
        descriptor = _skill_descriptor(owner_home, skill_id,
                                       workspace_root=workspace_root, skill_snapshot=skill_snapshot)
        safe = redact_bearer_values(descriptor)
        _, body = split_skill_frontmatter(safe.get('body_markdown', ''))
        summaries.append({key: safe.get(key, '') for key in ('id', 'name', 'summary')} | {
            'procedure_preview': body.strip()[:200]})
    return {'step_id': step.step_id, 'mode': step.mode, 'resolved_skills': list(resolved_skills),
            'analyzed_keys': sorted((context or {}).keys()), 'status': 'previewed',
            'llm_involved': False, 'skill_summaries': summaries}


_WORKFLOW_DEFINITION_DESCRIPTIONS: dict[str, str] = {
    'descriptor': (
        '工作流标准资产描述符对象（含 name、access_targets、data_sources、credential_refs、io_contract 等；'
        '运行输入参数与 inputs 契约通过 descriptor.io_contract.inputs 声明）。'
    ),
    'steps': '工作流步骤定义数组。',
    'body_markdown': '工作流业务背景与操作说明 Markdown 正文。',
    'enabled': '工作流定义是否启用。',
    'edges': '可选显式步骤有向边数组。',
    'schedule_ids': '关联的定时计划 ID 列表。',
    'datasource_ids': '工作流级关联的数据源代号列表。',
}

_WORKFLOW_EDGE_DESCRIPTIONS: dict[str, str] = {
    'from_step_id': '有向边起点步骤 ID。',
    'to_step_id': '有向边终点步骤 ID。',
    'label': '有向边分支条件或展示说明标签。',
}

_WORKFLOW_STEP_DESCRIPTIONS: dict[str, str] = {
    'step_id': '工作流内唯一步骤标识。',
    'name': '步骤显示名称。',
    'description': ('步骤用途与执行要求说明；mode=llm_prompt 等模型步骤要模型做的事就写在这里'
                    '（运行时整个步骤定义连同 inputs_map 取到的值一起交给模型）。'),
    'profile': 'agent_task 步骤的执行配置名称，与步骤配置内的 profile 同时填写时须一致。',
    'script_id': '脚本模式绑定的固化脚本资产 ID。',
    'skill_ids': '分析或混合模式精确绑定的 Skill 稳定引用数组。',
    'skill_tags': '按标签匹配当前 owner 可用 Skill 的补充标签数组。',
    'on_error': '步骤失败策略（如 fail、skip、escalate_to_agent）。',
    'inputs_map': '步骤入参映射字典（引用前序 step_id 或 $inputs 的输出字段）。',
    'timeout_seconds': '单步运行超时秒数。',
    'next_step_ids': '显式下游步骤 ID 数组。',
    'depends_on': '前置依赖步骤 ID 数组。',
    'ui_position': '可视化画布节点位置坐标对象。',
    'foreach': '数组分批迭代执行配置对象。',
    'retry_policy': '步骤瞬态错误重试策略对象。',
    'tool_spec': 'tool_call 模式调用的原生工具名称与参数规格对象。',
    'notification_spec': '步骤结构化通知投递规格对象。',
}

_WORKFLOW_STEP_NESTED_DESCRIPTIONS: dict[str, dict[str, str]] = {
    'ui_position': {
        'x': '画布节点横坐标数值。',
        'y': '画布节点纵坐标数值。',
    },
    'foreach': {
        'from': '待遍历集合来源引用或字段路径。',
        'batch_size': '每批处理的记录数量。',
        'max_parallel': '最大并行批次上限。',
        'concurrency': '批次并发数，与 max_parallel 同时填写时必须相同。',
        'as': '当前元素或批次注入步骤输入的键名。',
        'max_batch_tokens': '单批估算最大 Token 预算上限。',
        'on_batch_error': ('单批失败时的策略。fail_fast（默认）：停止派发并让步骤失败；continue / collect_errors：记下失败批的原因，'
                           '其余批与后续步骤继续，结束时步骤报 WORKFLOW_BATCH_PARTIAL_FAILURE 并列出失败项，运行状态为 failed（不算成功）。'),
        'on_item_error': '与 on_batch_error 同取值；只写它时也决定批失败策略。',
        'mode': '集合分批执行模式：map 按批列出输出，aggregate 合并各批输出。',
        'item_id_key': '每项里作为标识的键名（如 host）；部分失败时按它列出失败项。',
    },
    'retry_policy': {
        'max_attempts': '最大尝试总次数。',
        'delay_seconds': '首次重试间隔秒数。',
        'backoff_factor': '连续重试退避乘数。',
        'retryable_codes': '允许触发自动重试的错误码数组。',
    },
    'tool_spec': {
        'tool_name': '要调用的目标原生工具名。',
        'arguments': '传给目标工具的静态 JSON 参数对象。',
        'arguments_map': '从上游步骤或 $inputs 映射的工具参数字典。',
        'idempotent': '该工具调用是否声明为幂等操作。',
    },
    'notification_spec': {
        'channel': '通知目标通道标识。',
        'target': '已授权通知目标引用标识。',
        'template': '通知消息模板标识或格式说明。',
    },
}

# 模型最常写到步骤根上的字段（取自 deepseek/MiniMax E2E 被拒与猜错的 schema 路径）：被拒时直接说该写到哪。
_STEP_PROMPT_HINT = ('模型步骤要做的事写在这个步骤的 description 里（mode 用 llm_prompt；运行时整个步骤定义连同 '
                     'inputs_map 取到的值一起交给模型），步骤没有这个字段')
_STEP_IO_HINT = ('工作流的输入输出写在 definition.descriptor.io_contract（inputs、outputs 都是字段名数组），步骤里不写；'
                 '步骤要用上游输出或工作流输入时写 inputs_map，如 {"log":{"step_id":"上游步骤","key":"stdout"},'
                 '"day":{"step_id":"$inputs","key":"day"}}')
_STEP_COMMAND_HINT = ('跑命令用 mode=tool_call，命令、目录和正常退出码写进 tool_spec：{"tool_name":"run_command",'
                      '"arguments":{"command":"…","working_dir":"…"},"ok_exit_codes":[0]}')
_STEP_MISPLACED_FIELD_HINTS: dict[str, str] = {
    **dict.fromkeys(('prompt', 'prompt_template', 'instruction', 'instructions', 'system_prompt', 'user_prompt',
                     'agent_prompt', 'llm_prompt'), _STEP_PROMPT_HINT),
    **dict.fromkeys(('io_contract', 'inputs', 'outputs', 'input', 'output', 'output_schema', 'output_fields',
                     'output_key'), _STEP_IO_HINT),
    **dict.fromkeys(('command', 'cmd', 'working_dir', 'working_directory', 'cwd', 'args', 'arguments', 'tool_name',
                     'ok_exit_codes'), _STEP_COMMAND_HINT),
}
# 压缩展示只给模型工具说明和顶层字段类型，嵌套字段说明要翻页才能看到；保存要填的东西必须写在说明里。
_SAVE_GUIDE = (
    '保存工作流怎么填（字段都要自己写全，宿主不替你补默认值）：顶层传 action="save"、workflow_id、'
    'description（给人看的完整逻辑描述；新建或改了步骤、输入输出时必填）和 definition（JSON 对象，不要写成字符串）。'
    'definition={"descriptor":{…},"steps":[…]}；descriptor 必须写 name、access_targets、data_sources、credential_refs、'
    'io_contract，没有内容就写 [] 或 {}。access_targets 是要访问的网络目标、data_sources 是要查询的数据源、'
    'credential_refs 是用到的凭据，只跑本机命令、读本机文件时这三项都写 []；要写时每项是对象不是字符串：'
    'access_targets 每项 {"target_id","type","endpoint"}，data_sources 每项 {"source_id","system","query_scope"}，'
    'credential_refs 每项 {"credential_ref"}。不要写 schema_version、id、kind、description。'
    '工作流的输入输出写在 descriptor.io_contract，如 {"inputs":["day"],"outputs":["summary"]}。'
    '每个步骤写 step_id、name、mode，步骤里没有 prompt、command、inputs、outputs、io_contract 字段：'
    '已登记的固定脚本用 mode="deterministic_script" 加 "script_id":"<脚本ID>" 调用（脚本要的输入用 inputs_map 传，'
    '脚本 stdout 那行 JSON 的键就是这一步的输出），这样脚本改了、停用了，工作流都会跟着；不要用命令按文件路径去跑固定脚本。'
    '跑临时命令才用 mode="tool_call"，"tool_spec":{"tool_name":"run_command","arguments":{"command":"python3 check.py",'
    '"working_dir":"<目录>"},"ok_exit_codes":[0,10]}，输出有 return_code、stdout、stderr；'
    '让模型判断或总结用 mode="llm_prompt"，要它做什么写在该步骤的 description；它返回一个 JSON 对象，键名由它自己起：'
    '下游 inputs_map 要取的键、io_contract.outputs 声明的键，都在它的 description 里写明（如"返回键 conclusion：一句结论"），'
    '运行时宿主也会要求它返回这些键；'
    '用上游输出或工作流输入写 inputs_map，如 {"log":{"step_id":"上游步骤","key":"stdout"},'
    '"day":{"step_id":"$inputs","key":"day"}}。'
    '用户要改已有工作流时直接改，不用引用用户原话；改完把回执里「用它的监控」告诉用户。用户只是许愿、提问或让你排查原因时，'
    '先把诊断和修改方案告诉用户，问要不要改。监控轮次、后台任务、修复唤醒这类无人值守轮次里不要改，把诊断和修改方案告诉用户，用到它的监控都开了 '
    'allow_self_repair 时才可自修。自己为测试或排查新建的工作流用完删掉；不要删除或改绑用户的工作流。'
    '删除时没人用就直接删；有监控在用它时，宿主第一次不删并告诉你谁在用：先用大白话告诉用户删了会怎样（监控每一轮都会失败告警），'
    '用户回答后在下一轮再删；用户只让删工作流时，不要顺手删用它的监控；'
    '用户点名要删的找不到时，告诉用户没找到、列出相近的问是哪个，不要改删名字相近的别的东西。'
    '完整例子：{"action":"save","workflow_id":"order_check","description":"运行 check.py 查新订单，再由模型判断并写一句结论",'
    '"definition":{"descriptor":{"name":"新订单检查","access_targets":[],"data_sources":[],"credential_refs":[],'
    '"io_contract":{}},"steps":[{"step_id":"run","name":"运行检查","mode":"tool_call","tool_spec":{"tool_name":'
    '"run_command","arguments":{"command":"python3 check.py","working_dir":"<目录>"},"ok_exit_codes":[0,10]}},'
    '{"step_id":"judge","name":"判断","mode":"llm_prompt","description":"读 run 的输出，判断有没有新订单，返回键 conclusion：一句结论",'
    '"inputs_map":{"result":{"step_id":"run","key":"stdout"}}}]}}'
)


def _resolve_local_def(definitions: dict, node: object) -> dict | None:
    if not isinstance(node, dict):
        return None
    ref = node.get('$ref')
    if isinstance(ref, str) and ref.startswith('#/$defs/'):
        target = definitions.get(ref[len('#/$defs/'):])
        if isinstance(target, dict):
            return target
    return node


def _typed_definition_spec(spec):
    """复用公开定义字段向模型说明真实 JSON 类型；Owner 旧字段仍由原构造器裁决。"""
    from ..plugin_host.business_action_specs import standalone_schema
    from .business_spaces_tool import _model_projection

    schema = copy.deepcopy(spec.input_schema)
    schema['properties']['action']['description'] = (
        '工作流动作：不带点号的是宿主本地工作流动作（使用 workflow_id / workflow_run_id；'
        'list/get/inspect_run/preview/versions/diff/impact/status 为只读查询，'
        'save/draft/publish/rollback/bind_skill/unbind_skill 维护定义与版本，run/resume/delete 执行、恢复或删除；'
        'save 带 draft=true 存宽松草稿（不发布、不能被监控引用或运行），complete_draft 只读生成草稿补全建议，'
        'preview 带 draft=true 预览草稿）；'
        '带点号 workflows.*/workflow_runs.* 属于业务空间受控动作（使用 workflow_ref/space_id，写动作需传 idempotency_key）。'
        '未启用业务空间或操作个人工作流时请使用不带点号动作。'
    )
    public = _model_projection(standalone_schema({'$ref': '#/$defs/WorkflowDefinition'}))
    definitions = public.pop('$defs')
    _annotate_shared_asset_defs(definitions)
    definition = definitions['WorkflowDefinition']
    descriptor = definitions['WorkflowDescriptorInput']
    # 原生 save 的 id/kind 来自 workflow_id；不能把业务创建入口的必填条件扩大到旧入口。
    descriptor['required'] = [key for key in descriptor['required'] if key not in ('id', 'kind')]
    descriptor['additionalProperties'] = True
    definition['additionalProperties'] = True
    _annotate_schema_properties(definition, _WORKFLOW_DEFINITION_DESCRIPTIONS)
    descriptor_extra = descriptor.get('description')
    if isinstance(descriptor_extra, str) and descriptor_extra.strip():
        base_desc = definition['properties']['descriptor'].get('description', '')
        extra_text = descriptor_extra.strip()
        if extra_text not in base_desc:
            definition['properties']['descriptor']['description'] = (
                f'{base_desc} {extra_text}'.strip() if base_desc else extra_text
            )
    edges_prop = definition.get('properties', {}).get('edges')
    if isinstance(edges_prop, dict):
        edge_item = _resolve_local_def(definitions, edges_prop.get('items'))
        if edge_item is not None:
            _annotate_schema_properties(edge_item, _WORKFLOW_EDGE_DESCRIPTIONS)
    _annotate_schema_properties(definitions['WorkflowStepDefinition'], _WORKFLOW_STEP_DESCRIPTIONS)
    step_fields = definitions['WorkflowStepDefinition']['properties']
    from ..contracts.tool_input_schema import MISPLACED_FIELD_HINTS_KEY

    definitions['WorkflowStepDefinition'][MISPLACED_FIELD_HINTS_KEY] = dict(_STEP_MISPLACED_FIELD_HINTS)
    from ..workflows.batching import foreach_input_schema

    # foreach 形状只认引擎同源定义，避免工具拒收引擎接受的 on_item_error/collect_errors/item_id_key。
    foreach_node = _resolve_local_def(definitions, step_fields['foreach'])
    foreach_node.clear()
    foreach_node.update(foreach_input_schema())
    for nested_key, nested_map in _WORKFLOW_STEP_NESTED_DESCRIPTIONS.items():
        nested_prop = step_fields.get(nested_key)
        target_node = _resolve_local_def(definitions, nested_prop)
        if target_node is not None:
            _annotate_schema_properties(target_node, nested_map)
    _resolve_local_def(definitions, step_fields['tool_spec'])['properties']['ok_exit_codes'] = {
        'type': 'array', 'items': {'type': 'integer', 'minimum': 0, 'maximum': 255}, 'minItems': 1, 'maxItems': 16,
        'description': ('只用于 run_command：按成功记录的命令退出码（0 总是成功）。固定命令在原目录跑：'
                        '{"tool_name":"run_command","arguments":{"command":"python3 -m checker --round",'
                        '"working_dir":"<原目录>"},"ok_exit_codes":[0,10]}；步骤输出带 return_code、stdout、stderr'
                        '（过长时保留头尾），io_contract.outputs 只写这些真有的键；后续步骤用 condition '
                        '{"op":"eq","ref":{"step_id":"该步骤","key":"return_code"},"value":10} 分支。')}
    definitions['WorkflowStepDefinition']['properties']['condition']['description'] = (
        '结构化条件优先：{"op":"gte","ref":{"step_id":"$inputs","key":"count"},"value":2}；'
        '支持eq/neq/gt/gte/lt/lte/in/not_in/exists/not_exists/regex，数值须传JSON数值。'
        '组合使用{"op":"and","conditions":[条件对象,...]}或op=or；'
        'regex的value是正则文本。兼容旧{step_id,key,equals}对象；不要猜字符串表达式语法。')
    step_fields['mode']['description'] = ('save成功只证明定义可保存，不保证宿主有该mode的正式执行器。'
        'condition/condition_branch/script_transform/script/approval_wait默认仅供debug_step，'
        '除非宿主明确安装对应正式执行器。条件分支正式运行时，把结构化condition直接放到已有正式步骤'
        '（如tool_call、deterministic_script、llm_skill_analysis）上；不要创建独立condition节点再run。'
        '无文件写入的正式例：{"step_id":"check","name":"条件读取当前代理状态","mode":"tool_call",'
        '"condition":{"op":"gt","ref":{"step_id":"$inputs","key":"n"},"value":3},'
        '"tool_spec":{"tool_name":"list_agents","arguments":{}}}；须先核当前工具权限。'
        '纯节点演练用debug_step并明确allow_side_effects=false。subworkflow调用已保存子流程。')
    step_fields['subworkflow_ref']['description'] = (
        '子流程稳定 ID，如 item-amount 或 workflow:item-amount。新运行使用子流程的当前定义。')
    schema['properties']['definition'] = {'$ref': '#/$defs/WorkflowDefinition',
        'description': '真实JSON对象；steps/access_targets/data_sources/credential_refs必须是数组，'
                       'io_contract/inputs_map/config/tool_spec必须是对象，不能填字符串或序列化JSON。'
                       '例如 {"descriptor":{"name":"巡检","access_targets":[],"data_sources":[], '
                       '"credential_refs":[],"io_contract":{}},"steps":[]}。'
                       '步骤字段和类型沿公开工作流定义；扩展配置由原运行时校验。'}
    schema['$defs'] = definitions
    from .input_schema import inline_local_schema_refs

    schema['properties']['definition'] = inline_local_schema_refs(schema, schema['properties']['definition'])
    hints = replace(
        spec.hints,
        use_cases=(
            '定义、保存、预览与执行包含确定性脚本、原生工具调用或 Skill 分析的多步骤可恢复工作流',
            '按 workflow_run_id 只读检查运行轨迹与产物（inspect_run），并在暂停或人工修复后用 resume 断点续跑',
            '管理工作流草稿发布（draft/publish）、历史版本对比与影响评估（versions/diff/impact）及安全回滚（rollback）',
        ),
        avoid_when=(
            '仅注册或单次运行单个确定性提取脚本、无需多步编排与断点恢复时用 scripts',
            '仅在当前回合把几个常规工具按固定依赖串联成一次性短流水线、无需持久化工作流资产时用 tool_program',
            '需要按未来时间点、固定间隔、cron 或飞书群事件建立持久周期触发计划时用 schedule',
        ),
        examples=(
            '{"action":"list"}',
            '{"action":"inspect_run","workflow_run_id":"run_001"}',
            '{"action":"save","workflow_id":"daily_check","description":"每天在原目录运行 check.py 巡检",'
            '"definition":{"descriptor":{"name":"日常巡检","access_targets":[],"data_sources":[],"credential_refs":[],'
            '"io_contract":{}},"steps":[{"step_id":"run","name":"运行巡检","mode":"tool_call","tool_spec":{"tool_name":'
            '"run_command","arguments":{"command":"python3 check.py","working_dir":"<目录>"}}}]}}',
        ),
    )
    return replace(spec, input_schema=schema, hints=hints, schema_hash='')


def _schema_save_source(spec):
    from ..capability.package_resources import package_resource_reference_schema
    from ..contracts.tool_input_schema import EXCLUSIVE_ARGUMENT_GROUPS_KEY

    schema = copy.deepcopy(spec.input_schema)
    schema['properties']['source_ref'] = package_resource_reference_schema()
    schema[EXCLUSIVE_ARGUMENT_GROUPS_KEY] = [['definition', 'source_ref']]
    schema['oneOf'] = [
        {'properties': {'action': {'const': 'save'}}, 'required': ['workflow_id'],
         'oneOf': [{'required': ['definition']}, {'required': ['source_ref']}]},
        {'properties': {'action': {'enum': [action for action in schema['properties']['action']['enum']
                                          if action != 'save']}}}]
    schema['properties']['source_ref']['description'] = (
        '仅action=save：从已授权包的严格JSON工作流模板派生到独立新Owner workflow_id；'
        '与definition互斥。原样使用skill_search的完整九字段source_ref。'
        '不覆盖现有工作流、不安装、不执行包脚本；来源及成员摘要由宿主固定，不能手填metadata伪造。')
    return replace(spec, input_schema=schema, schema_hash='')


def _extract_workflow_run_id(public_run: dict[str, Any]) -> str:
    nested = public_run.get('run') if isinstance(public_run.get('run'), dict) else {}
    for candidate in (
        public_run.get('workflow_run_id'),
        nested.get('workflow_run_id'),
        public_run.get('operation_id'),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return ''


def _load_business_run_snapshot(owner_home: Any, data: dict[str, Any]) -> dict[str, Any] | None:
    run_id = _extract_workflow_run_id(data)
    if not run_id or owner_home is None:
        return None
    from ..workflows.run_store import WorkflowRunStore

    try:
        record = WorkflowRunStore(owner_home).load_run(run_id)
    except (FileNotFoundError, OSError, ValueError, TypeError):
        return None
    loaded = _plain(record)
    return loaded if isinstance(loaded, dict) else None


def _extract_step_detail(
    failed_step: dict[str, Any] | None,
    public_run: dict[str, Any],
    failed_step_id: str,
    step_error_code: str,
    status: str,
) -> str:
    if failed_step is not None:
        err_obj = failed_step.get('error') if isinstance(failed_step.get('error'), dict) else {}
        for candidate in (
            failed_step.get('error_message'),
            err_obj.get('message'),
            failed_step.get('error') if isinstance(failed_step.get('error'), str) else '',
        ):
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        escalation = failed_step.get('escalation_result')
        if isinstance(escalation, dict):
            for candidate in (
                escalation.get('error_message'),
                escalation.get('reason'),
                escalation.get('error'),
                escalation.get('stderr'),
            ):
                if isinstance(candidate, str) and candidate.strip():
                    return candidate
            script_exec = escalation.get('script_execution')
            if isinstance(script_exec, dict):
                stderr = script_exec.get('stderr') or script_exec.get('error')
                if isinstance(stderr, str) and stderr.strip():
                    return stderr
                exit_code = script_exec.get('exit_code')
                if exit_code not in (None, 0):
                    return f'script exited with code {exit_code}'
    for candidate in (
        public_run.get('error_message'),
        public_run.get('reason_code'),
        public_run.get('error') if isinstance(public_run.get('error'), str) else '',
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate
    step_status = str((failed_step.get('status') if failed_step else '') or status).strip() or 'failed'
    return f'step {failed_step_id} {step_status} with {step_error_code}'


# LLM: 各步都成功、只是汇总输出缺了声明的键时，失败信息在断点的 output_contract_validation 里，步骤本身没有错误。
# 函数用途: 说清缺哪些声明输出、最后一步实际返回了哪些键、该怎么改；不是输出合同失败时返回 None。
def _output_contract_failure(public_run, failed_step, failed_step_id):
    nested = public_run.get('run') if isinstance(public_run.get('run'), dict) else {}
    breakpoint = next((value for value in (public_run.get('breakpoint'), nested.get('breakpoint')) if isinstance(value, dict)), {})
    validation = breakpoint.get('output_contract_validation')
    if not isinstance(validation, dict):
        return None
    missing = [str(key)[:60] for key in validation.get('missing_keys') or ()][:12]
    nulls = [str(key)[:60] for key in validation.get('null_keys') or ()][:12]
    if not missing and not nulls:
        error = str(validation.get('validation_error') or '').strip()
        return ('WORKFLOW_OUTPUT_CONTRACT_VIOLATION', f'工作流输出不满足 io_contract：{error[:160]}') if error else None
    output = (failed_step or {}).get('output_snapshot')
    returned = ', '.join(str(key)[:40] for key in list(output)[:12]) if isinstance(output, dict) and output else '（空）'
    lacking = '、'.join(missing) if missing else ''
    nulled = f'（为 null：{"、".join(nulls)}）' if nulls else ''
    return ('WORKFLOW_OUTPUT_CONTRACT_VIOLATION',
            f'各步都跑完了，但工作流输出缺少 io_contract.outputs 声明的 {lacking}{nulled}；最后一步 {failed_step_id} 返回的键是: '
            f'{returned}。改法：在产出它的模型步骤 description 里写明要返回这些键，或把 io_contract.outputs 改成实际返回的键。')


# LLM: 把非成功工作流运行提炼为带首失败步骤、副作用边界和可执行下一步的结构化回执，禁止笼统报错或诱导原样重试。
# 函数用途: 提取失败工作流首个异常步骤、脱敏单行摘要、副作用状态及恢复引导文本。
def _summarize_failed_workflow_run(
    public_run: dict[str, Any],
    *,
    error_code: str = 'WORKFLOW_FAILED',
) -> tuple[str, dict[str, Any], str]:
    from ..common.log_redaction import redact_sensitive_text

    nested = public_run.get('run') if isinstance(public_run.get('run'), dict) else {}
    workflow_id = str(public_run.get('workflow_id') or nested.get('workflow_ref') or '').strip()
    run_id = _extract_workflow_run_id(public_run)
    status = str(public_run.get('status') or nested.get('status') or public_run.get('state') or 'failed').strip() or 'failed'

    raw_steps = public_run.get('steps') or public_run.get('step_results') or []
    steps = [item for item in raw_steps if isinstance(item, dict)] if isinstance(raw_steps, list) else []

    failed_step: dict[str, Any] | None = None
    for step in steps:
        if str(step.get('status') or '').strip().lower() in ('failed', 'blocked', 'cancelled'):
            failed_step = step
            break
    if failed_step is None and public_run.get('failed_step_id'):
        target_id = str(public_run['failed_step_id']).strip()
        for step in steps:
            if str(step.get('step_id') or '').strip() == target_id:
                failed_step = step
                break
    if failed_step is None:
        for step in steps:
            if step.get('error_code') or step.get('error_message') or isinstance(step.get('error'), dict):
                failed_step = step
                break

    failed_step_id = str(
        (failed_step.get('step_id') if failed_step else '')
        or public_run.get('failed_step_id')
        or public_run.get('current_step_id')
        or ''
    ).strip() or '(pre_step)'
    step_err_obj = failed_step.get('error') if (failed_step and isinstance(failed_step.get('error'), dict)) else {}
    step_error_code = str(
        (failed_step.get('error_code') if failed_step else '')
        or step_err_obj.get('code')
        or public_run.get('error_code')
        or error_code
    ).strip() or 'WORKFLOW_FAILED'

    raw_detail = _extract_step_detail(failed_step, public_run, failed_step_id, step_error_code, status)
    contract = _output_contract_failure(public_run, failed_step, failed_step_id)
    if contract is not None:
        step_error_code, raw_detail = contract
    cleaned_detail = ' '.join(redact_sensitive_text(str(raw_detail)).split())
    if not cleaned_detail:
        cleaned_detail = f'step {failed_step_id} failed with {step_error_code}'
    if len(cleaned_detail) > 240:
        step_error_summary = cleaned_detail[:237].rstrip() + '...'
    else:
        step_error_summary = cleaned_detail

    any_step_executed = any(
        str(step.get('status') or '').strip().lower() in ('succeeded', 'completed')
        or (
            isinstance(step.get('escalation_result'), dict)
            and bool(step['escalation_result'].get('effect_started'))
        )
        for step in steps
    )
    has_confirmed = bool(public_run.get('confirmed_step_refs') or nested.get('confirmed_step_refs'))
    raw_effect_outcome = str(public_run.get('effect_outcome') or nested.get('effect_outcome') or '').strip().lower()
    has_unknown_step_effect = any(
        isinstance(step.get('escalation_result'), dict)
        and str(step['escalation_result'].get('effect_outcome') or '').strip().lower() == 'unknown'
        for step in steps
    )
    has_step_effect_outcome = any(
        isinstance(step.get('escalation_result'), dict)
        and str(step['escalation_result'].get('effect_outcome') or '').strip().lower()
        not in ('', 'not_started', 'failed')
        for step in steps
    )
    has_partial_effects = (
        any_step_executed
        or has_confirmed
        or raw_effect_outcome not in ('', 'not_started', 'failed')
        or has_unknown_step_effect
        or has_step_effect_outcome
    )
    side_effect_state = 'partial_steps_executed' if has_partial_effects else 'not_started'
    unknown_effect = raw_effect_outcome == 'unknown' or has_unknown_step_effect

    if unknown_effect:
        # 未知副作用阶段必须交给 execute_scoped 的 recovery_query 仅引导只读 inspect_run，不能误导模型直接 resume。
        next_action = ''
        next_hint = (
            f"仅允许调用 workflows(action='inspect_run', workflow_run_id='{run_id}') 只读核查，不要直接 resume 或原样重试 run。"
            if run_id
            else '请只读检查运行状态，不要直接 resume 或原样重试 run。'
        )
    elif contract is not None and run_id:
        next_action = (
            '不要原样重试 run：定义不改，每次运行都会缺这些输出。先用 save 修定义，再 run；只补本次结果时用 '
            f"workflows(action='resume', workflow_run_id='{run_id}', from_step_id='{failed_step_id}', "
            'patched_step_output={含缺少的键的完整输出})。'
        )
        next_hint = next_action
    elif run_id:
        next_action = (
            f"不要直接原样重试 run；请先调用 workflows(action='inspect_run', workflow_run_id='{run_id}') "
            f"检查步骤 {failed_step_id} 详情并修复输入参数或依赖配置，再调用 "
            f"workflows(action='resume', workflow_run_id='{run_id}') 续跑。"
        )
        next_hint = next_action
    else:
        next_action = (
            f"不要直接原样重试 run；请先核实工作流 {workflow_id or '定义'} 与步骤 {failed_step_id} 的输入参数或配置，"
            '修复后通过 inspect_run / resume 核验恢复。'
        )
        next_hint = next_action

    failed_step_info = {
        'failed_step_id': failed_step_id,
        'step_error_code': step_error_code,
        'step_error_summary': step_error_summary,
        'side_effect_state': side_effect_state,
    }
    summary_raw = (
        f'{error_code} (workflow={workflow_id or "unnamed"}, workflow_run_id={run_id or "none"}, '
        f'status={status}, failed_step={failed_step_id}, step_error_code={step_error_code}, '
        f'side_effects={side_effect_state}): {step_error_summary} Next: {next_hint}'
    )
    summary_error = ' '.join(redact_sensitive_text(summary_raw).split())[:800]
    return summary_error, failed_step_info, next_action


# LLM: 路径由构造器Owner固定；纯schema沿tool_spec，运行/恢复/删除仍保持原危险动作分类。
# 类用途: 对Agent暴露可管理和恢复的工作流工具。
_WORKFLOW_BUSINESS_NEXT_ACTIONS = {
    'workflows.list': '当前未接入业务空间宿主；请改用不带点号的 workflows(action="list") 查询自有工作流。',
    'workflows.get': '当前未接入业务空间宿主；请改用 workflows(action="get", workflow_id=...) 读取自有工作流详情。',
    'workflows.run': '当前未接入业务空间宿主；请改用 workflows(action="run", workflow_id=...) 运行自有工作流。',
    'workflows.preview': '当前未接入业务空间宿主；请改用 workflows(action="preview", workflow_id=...) 预览自有工作流。',
    'workflow_runs.get': '当前未接入业务空间宿主；请改用 workflows(action="inspect_run", workflow_run_id=...) 查看自有工作流运行状态。',
    'workflow_runs.resume': '当前未接入业务空间宿主；请改用 workflows(action="resume", workflow_run_id=...) 恢复自有工作流运行。',
}

# 这些轮次来源都不是用户本人当场发起。
_BACKGROUND_TURN_SOURCES = frozenset({'background', 'background_main_agent', 'scheduler', 'scheduler_tool', 'system',
                                      'plugin', 'subagent'})
_SETTLE_DECISION_MEANINGS = {
    'confirm_done': '效果已经发生（例如消息已发出），只记录事实，不再执行。',
    'confirm_not_done': '效果没有发生，或接受"不确定"，只记录事实，不再执行。',
    'redo': '按原输入另起一次新运行重做，须取得本人对这次重做的明确答复。',
}
_SETTLE_NEXT_ACTIONS = {
    'WORKFLOW_SETTLE_DECISION_INVALID': error_contract('WORKFLOW_SETTLE_DECISION_INVALID').recovery_hint,
    'WORKFLOW_SETTLE_DECISION_NOT_PERMITTED': '先核对原运行的 revision 和待裁决步骤 ID。本人选择重做后，带 expected_revision 和完整 step_ids 发起本次确认。',
    'WORKFLOW_RUN_NOT_UNSETTLED': '该运行没有待裁决的未确认结果；用 inspect_run 查看即可，不需要收口。',
    'WORKFLOW_SETTLE_RUN_EXECUTING': '原运行仍在执行；等它结束后再收口。',
    'WORKFLOW_RUN_REVISION_CONFLICT': error_contract('WORKFLOW_RUN_REVISION_CONFLICT').recovery_hint,
    'WORKFLOW_OWNER_MISMATCH': '只能收口本人名下的运行；请在原 owner 的会话里操作。',
}


# 不会产生外部效果的步骤模式：纯分析/条件/无脚本的变换；模型步骤在调用模型前失败（如 MODEL_NOT_CONFIGURED）也属此类。
_NO_EFFECT_STEP_MODES = frozenset({'llm_skill_analysis', 'llm_prompt', 'condition', 'condition_branch'})
_SCRIPT_STEP_MODES = frozenset({'deterministic_script', 'script', 'script_transform'})


def workflow_recovery_query(run_id: str) -> dict:
    """首轮与重领使用同一原运行的只读查询和对话裁决。"""
    return {
        'requires_new_user_message': True,
        'read_only': True,
        'tool': 'workflows',
        'parameters': {'action': 'inspect_run', 'workflow_run_id': run_id},
        'resume_permitted': False,
        'settle_options': dict(_SETTLE_DECISION_MEANINGS),
        'instruction': (
            f'本轮 {run_id} 已停止，可能已经产生外部效果。系统不会自动重做，后续轮次照常执行。'
            '先核对原运行，向用户说明运行 ID、步骤 ID 和可能已发生的效果。请本人另发一条消息，'
            '回复「重做一次」「标记完成（已发生）」或「放弃（未发生或接受不确定）」，也可回复「查看详情」。'
            '只有本人明确选择这次重做才可重做；选择分支或说「继续」不构成重做授权。'
        ),
    }


# 结果未确认的暂停运行没有顶层失败说明；异常通常写在错误信息末尾，只取首个出错步骤的错误码与末尾一段。
# 函数用途: 给结果未确认的工作流回执生成一行原错误说明；没有出错步骤时返回空串。
def _is_workflow_admission_decision(value: object) -> bool:
    return (
        isinstance(value, dict)
        and 'event' not in value
        and value.get('status') in ('queued', 'skipped', 'blocked')
    )


def _unknown_step_error_tail(steps) -> str:
    for step in steps if isinstance(steps, list) else ():
        if isinstance(step, dict) and step.get('error_code') and isinstance(step.get('error_message'), str):
            text = ' '.join(step['error_message'].split())
            if text:
                return f"{step.get('step_id') or ''} {step['error_code']}: {text[-400:]}".strip()
    return ''


def _run_receipt_facts(data, owner_home):
    from ..scheduler.monitor_attention import STOP_INTERRUPTED_CODE
    from ..workflows.run_store import _INTERRUPTED_PAUSE_TYPES, SETTLE_DECISIONS, _awaiting_decision

    # 步骤裁决可能晚于运行摘要，首轮与重领都以最新的结构化步骤事实为准。
    settlement = None
    awaiting = False
    steps = data.get('steps')
    for step in steps if isinstance(steps, (tuple, list)) else ():
        facts = step.get('escalation_result') if isinstance(step, dict) else None
        if not isinstance(facts, dict):
            continue
        prior = facts.get('effect_settlement')
        decision = prior.get('decision') if isinstance(prior, dict) else None
        if decision == 'closed_unknown':
            data = {**data, 'effect_outcome': 'unknown'}
            break
        awaiting |= _awaiting_decision(facts)
        if settlement is None and decision in SETTLE_DECISIONS:
            settlement = decision
    else:
        # 只读处理器启动过不等于有外部效果待裁决，沿用工具对确定失败的既有判定。
        if awaiting and not definite_run_failure_effect(owner_home, data):
            data = {**data, 'effect_outcome': 'unknown'}
        elif not awaiting and settlement and data.get('effect_outcome') == 'unknown':
            data = {**data, 'effect_outcome': 'confirmed' if settlement == 'confirm_done' else 'failed'}
    bp = data.get('breakpoint') or {}
    if (not data.get('error_code') and isinstance(bp, dict) and bp.get('error_code') == 'WORKFLOW_PAUSED'
            and bp.get('error_type') in _INTERRUPTED_PAUSE_TYPES):
        code = 'WORKFLOW_EXECUTION_FAILED' if bp['error_type'] == 'HolderProcessExited' else STOP_INTERRUPTED_CODE
        data = {**data, 'error_code': code}
    return data


# 运行确定失败（非暂停、无未确认步骤）且此前执行过的步骤都不产生外部效果（分析类、声明 read_only/idempotent 的脚本、
#   断网沙箱）时，整次运行是确定失败；否则不给效果结论，交由宿主操作账本按"结果未确认"处理（防重做不变）。
# 函数用途: 给失败运行的工具结果补 effect_outcome='failed'；不能确定时返回空串。
def definite_run_failure_effect(owner_home, run: dict) -> str:
    from ..assets.script_effects import script_effects
    from ..assets.script_store import ScriptStore

    steps = run.get('steps') if isinstance(run.get('steps'), list) else None
    if run.get('status') != 'failed' or not steps or run.get('effect_outcome') in ('unknown', 'partial'):
        return ''
    store = None
    for step in steps:
        facts = step.get('escalation_result') if isinstance(step, dict) and isinstance(step.get('escalation_result'), dict) else {}
        if (facts.get('effect_outcome') in ('unknown', 'partial') or facts.get('effect_state') in ('reserved', 'unknown')
                or facts.get('cleanup_error') or facts.get('outstanding_refs') or isinstance(facts.get('pending_review'), dict)):
            return ''
        if not (facts.get('effect_started') or facts.get('effect_outcome') == 'confirmed'):
            continue
        mode = str(step.get('mode') or '')
        if mode in _NO_EFFECT_STEP_MODES or (mode == 'script_transform' and not step.get('script_id')):
            continue
        execution = facts.get('script_execution') if isinstance(facts.get('script_execution'), dict) else {}
        if mode in _SCRIPT_STEP_MODES and execution.get('effect_basis') in ('sandbox_no_network', 'declared_read_only',
                                                                          'declared_idempotent'):
            continue
        script_id = str(step.get('script_id') or facts.get('script_id') or '')
        if mode in _SCRIPT_STEP_MODES and script_id:
            store = store or ScriptStore(owner_home)
            try:
                record = store.get_script(script_id)
            except Exception:
                return ''
            if record and script_effects(record) in ('read_only', 'idempotent'):
                continue
        return ''
    return 'failed'


class WorkflowsTool(BaseTool):
    ACTIONS = ('list', 'search', 'get', 'save', 'delete', 'bind_skill', 'unbind_skill', 'run', 'resume', 'settle_run', 'inspect_run', 'preview',
               'versions', 'diff', 'impact', 'rollback', 'draft', 'publish', 'status', 'complete_draft',
               *WORKFLOW_ACTION_FIELDS)
    READ_ONLY_ACTIONS = ('list', 'search', 'get', 'inspect_run', 'preview', 'versions', 'diff', 'impact', 'status', 'complete_draft',
                         *WORKFLOW_READ_ACTIONS)
    model_spec = _spec('workflows', '管理工作流、草稿发布、脚本与Skill引用、运行、断点续跑和回滚；步骤输出_pause_for_resume=true可暂停，再用resume+patched_step_output续跑。'
        'list 另列出未发布的草稿 drafts（监控自动生成的带 source_monitor），草稿用 publish 加 description 发布后才能运行或被监控引用。'
        '不带点号动作（使用 workflow_id/workflow_run_id）操作宿主本地工作流；带点号 workflows.*/workflow_runs.* 仅用于已启用业务空间（使用 workflow_ref/space_id，写动作需传 idempotency_key）。'
        '找现成的工作流用 search（query 写一句话，中文即可），只返回最相关的几个；不要用 list 翻全部。'
        '用户说「那个工作流」却看不出是哪个时，先 search 找候选：只有一个就用它，多个就问用户选哪个，没有就问要不要新建，不要直接新建。'
        '本人要「改回去」时，自行用 versions 找上一次记录，get 取当前 revision，再用 rollback 提交 to_version 和 expected_revision，无需本人提供编号。'
        '业务任务的脚本将交付文件写入环境变量MY_AGENT_RUN_OUT指向的目录；从inspect_run的steps[].output_artifacts取得artifact_id和sha256，按原版本交付。'
        + _SAVE_GUIDE,
        list(ACTIONS), {
            'expected_revision': {'type': ['integer', 'null'], 'minimum': 0,
                'description': '乐观锁期望整数 revision（更新、发布、回滚或业务写动作传精确整数版本防覆盖）。'},
            'from_version': {'type': ['integer', 'null'], 'minimum': 1,
                'description': 'diff 对比的起始整数版本号（>= 1，diff 必填）。'},
            'to_version': {'type': ['integer', 'null'], 'minimum': 1,
                'description': 'diff 对比的目标整数版本号或 rollback 要恢复到的历史版本号（>= 1）。'},
            'summary_line': {'type': 'string', 'maxLength': 120,
                'description': '版本变更简短摘要说明（最长 120 字符）。'},
            'description': {'type': 'string', 'maxLength': 4000,
                'description': ('工作流给人看的完整逻辑描述（最多 4000 字）。save/publish 新建或改了步骤、输入输出、引用、'
                                '凭据等逻辑时必填，否则返回 ASSET_DESCRIPTION_STALE；只改描述时定义原样传回并给新描述，'
                                '不产生新逻辑版本。不要写进 metadata。')},
            'draft': {'type': 'boolean',
                'description': ('save 时为 true 存成草稿：步骤只需 step_id/name/mode，不发布、不能被监控引用、不会运行；'
                                'preview 时为 true 预览已存草稿。')},
            'include_monitors': {'type': 'boolean',
                'description': 'impact/status 查询时是否一并包含关联监控引用。'},
            'status_cursor': {'type': 'array', 'minItems': 2, 'maxItems': 2,
                'items': {'type': ['number', 'string']},
                'description': 'status 续页时原样传入上一页返回的 next_cursor 两元素数组。'},
            'idempotency_key': {'type': 'string', 'minLength': 1, 'maxLength': 256,
                'description': '业务写动作或触发调用的客户端幂等键（1 至 256 字符）。'},
            'workflow_ref': {'type': 'string', 'minLength': 1, 'maxLength': 128,
                'description': '业务工作流动作指定的工作流稳定引用（1 至 128 字符）。'},
            'space_id': {'type': 'string', 'minLength': 1, 'maxLength': 128,
                'description': '关联或筛选的业务空间稳定 ID（1 至 128 字符）。'},
            'project_ref': {'type': 'string', 'minLength': 1, 'maxLength': 128,
                'description': '关联或筛选的业务项目引用标识（1 至 128 字符）。'},
            'resolution_ref': {'type': 'string', 'minLength': 1, 'maxLength': 128,
                'description': '人工裁决或异常恢复关联引用 ID（1 至 128 字符）。'},
            'cursor': {'type': 'string', 'minLength': 1, 'maxLength': 2048,
                'description': '列表查询续读的不透明分页游标字符串。'},
            'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100,
                'description': '列表或历史版本单次最多返回条数（1 至 100）。'},
            'query': {'type': 'string', 'maxLength': 256, 'description': ('search 必填：一句话写要找的工作流做什么，中文即可，按名称和描述排序；'
                                                                       'list 时按工作流显示名或ID做区分大小写的包含匹配，空串不过滤')},
            'scope_mode': {'type': 'string', 'enum': ['owner_global', 'spaces', 'unassigned', 'all'], 'description': '列表范围过滤；省略或all不过滤'},
            'lifecycle': {'type': 'string', 'enum': ['active', 'recycled', 'all'], 'description': '显式过滤工作流生命周期；原生list省略时全部，业务workflows.list省略时active'},
            'protected': {'type': 'boolean',
                'description': 'workflows.protection.set 设置是否保护工作流免于自动回收清理。'},
            'policy': {'type': 'object',
                'description': 'workflows.cleanup.policy.set 更新的工作流清理治理策略对象。'},
            'concurrency_policy': {'type': 'string', 'enum': ['allow', 'skip_if_running', 'queue'],
                'description': 'run/resume并发策略，默认allow；skip_if_running跳过重叠，queue有界FIFO等待当前执行释放'},
            'scope': {
                'type': 'object',
                'description': 'workflows.scope.set 设置的工作流可见与归属空间范围对象。',
                'properties': {
                    'scope_mode': {
                        'type': 'string',
                        'enum': ['owner_global', 'spaces', 'unassigned'],
                        'description': '工作流范围模式：owner_global（全局）、spaces（指定业务空间）或 unassigned（未分配）。',
                    },
                    'space_ids': {
                        'type': 'array',
                        'items': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                        'description': '当 scope_mode="spaces" 时绑定的业务空间 ID 列表（其它模式传 []）。',
                    },
                },
                'required': ['scope_mode', 'space_ids'],
                'additionalProperties': False,
            },
            'allow_script_drift': {'type': 'boolean', 'description': '显式确认恢复采用当前脚本版本'},
            'workflow_id': {'type': ['string', 'null'],
                'description': '原生工作流资产唯一稳定 ID（除 list/status/resume/inspect_run 外必填）。'},
            'step_id': {'type': 'string',
                'description': '工作流内目标步骤唯一 ID（bind_skill/unbind_skill 等动作使用）。'},
            'step_ids': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                'description': '重做必填：inspect_run 中这次运行待裁决的全部步骤 ID，同时传该运行的 expected_revision。'},
            'skill_id': {'type': 'string',
                'description': 'bind_skill/unbind_skill 针对的 Skill 稳定引用 ID。'},
            'workflow_run_id': {'type': 'string',
                'description': '工作流运行实例唯一 ID（resume/inspect_run 必填）。'},
            'from_step_id': {'type': 'string',
                'description': 'resume 断点续跑时可选指定的起始重跑步骤 ID。'},
            'definition': {'type': 'object', 'description': (
                '工作流定义对象：{descriptor: {name, access_targets:[], data_sources:[], credential_refs:[], io_contract:{}}, '
                'body_markdown: 说明文本, steps: [{step_id, name, mode(deterministic_script|llm_skill_analysis|hybrid), '
                'script_id(可选), skill_ids(可选列表), condition(可选:{"step_id":"前步ID或$inputs","key":"字段","equals":值}), '
                'inputs_map(可选:{"入参":{"step_id":"前步ID或$inputs","key":"字段"}}), on_error(escalate_to_agent|fail|skip)}]}')},
            'patched_step_output': {'type': 'object', 'description': '断点续跑时注入并经脚本IO契约校验的步骤输出（用于人工确认或故障修复）'},
            'decision': {'type': 'string', 'enum': ['confirm_done', 'confirm_not_done', 'redo'],
                'description': ('settle_run 必填：对结果未确认（或因出错暂停、已被后续轮次关闭）的运行做裁决。confirm_done=效果已发生；'
                                'confirm_not_done=未发生或接受不确定；redo=本人确认这次运行和步骤后，按原输入另起一次新运行。'
                                '裁决不会就地续跑原运行。')},
            'reason': {'type': 'string', 'maxLength': 500, 'description': 'settle_run 可选：裁决理由，写入审计记录（不要写密钥）。'},
            'resolution_origin': {'type': 'string', 'enum': ['user', 'agent', 'system'],
                'description': '断点恢复或人工修复裁决来源标识（user、agent 或 system）。'},
            'updated_data_sources': {'type': ['object', 'array'], 'description': '断点续跑时更新的数据源配置'},
            'inputs': {'type': 'object', 'description': '工作流运行输入参数字典（可在step的condition或inputs_map中用step_id="$inputs"引用）'}})
    model_spec = _schema_save_source(_typed_definition_spec(model_spec))
    runtime_policy = replace(_policy('workflows', READ_ONLY_ACTIONS, ('run', 'resume', 'settle_run', 'delete', 'workflows.run',
        'workflow_runs.resume', 'workflow_runs.cancel', 'workflows.recycle', 'workflows.cleanup.run')),
        approval_policy=ApprovalPolicy('dangerous', require_human_when=(
            ToolParameterCondition('action', 'equals', 'settle_run'), ToolParameterCondition('decision', 'equals', 'redo'))))

    def human_approval_summary(self, arguments):
        if self.runtime_policy.approval_policy.matches_human_confirmation(arguments):
            steps = '、'.join(arguments.get('step_ids') or ())
            return f"重做运行 {arguments.get('workflow_run_id', '')}。原操作可能已经生效。允许后会按原输入另起一次运行。涉及步骤：{steps}。"
        return ''

    # LLM: Owner与项目/快照/模型提供者仅由可信宿主注入，模型实参不能替换；无分析器不注入假实现。
    # 函数用途: 固定当前Owner及运行时依赖，构造阶段不执行资产。
    def __init__(self, owner_home: Path, *, store=None, engine=None, analysis_handler=None,
                 workspace_root_provider=None, skill_snapshot_provider=None, workspace_root=None, im_notifier=None,
                 runner_options_provider=None, business_service=None, business_actor_provider=None,
                 business_binding_provider=None,
                 run_params_provider=None, schedule_ids_provider=None, runtime_ports_provider=None,
                 execution_scope_provider=None, review_dispatch=None, review_governance_provider=None,
                 package_resource_resolver=None, owner_id=''):
        self.owner_home = Path(owner_home).absolute()
        _owner(self.owner_home, store)
        _owner(self.owner_home, engine)
        self.store, self.engine, self.im_notifier = store, engine, im_notifier
        self.analysis_handler = analysis_handler
        self.owner_id = owner_id
        self.workspace_root_provider = workspace_root_provider
        self.skill_snapshot_provider = skill_snapshot_provider
        self.workspace_root = workspace_root
        self.runner_options_provider = runner_options_provider
        self.business_service, self.business_actor_provider = business_service, business_actor_provider
        self.business_binding_provider = business_binding_provider
        self.run_params_provider, self.schedule_ids_provider = run_params_provider, schedule_ids_provider
        self.runtime_ports_provider = runtime_ports_provider
        self.execution_scope_provider = execution_scope_provider
        self.review_dispatch = review_dispatch
        self.review_governance_provider = review_governance_provider
        self.package_resource_resolver = package_resource_resolver
        _owner(self.owner_home, getattr(business_service, 'store', None))

    # LLM: 每次run/resume冻结当前宿主上下文到本次浅拷贝engine，整次调用只用它；缓存engine仅共享RunStore/回调/解析器，
    #   不承载任一调用的runner，等待中的运行不会改用后启动运行的身份或路径范围；显式注入执行器保持原样。
    # 函数用途: 给本次默认执行器配置可信脚本范围和宿主来源屏蔽。
    def _execution_engine(self):
        if self.engine is not None:
            return self.engine
        options = self._skill_options()
        engine = copy.copy(self._engine(_options=options))
        params = self.run_params_provider() if self.run_params_provider is not None else None
        if options != self._lazy_engine_options:
            # 同范围复用已冻结的解析器；快照变化只影响本次副本，不能改写等待中的执行器。
            engine.skill_resolver = lambda step, context: _resolve_owner_skills(self.owner_home, step, context, **options)
            engine.skill_details_resolver = lambda ids: [_skill_descriptor(self.owner_home, reference, **options) for reference in ids]
        if self.run_params_provider is not None:
            on_chunk = getattr(params, 'on_chunk', None)
            sink = getattr(on_chunk, 'write_workflow_step_progress', None)
            engine.step_observer = sink if callable(sink) else None
            bind = getattr(engine.analysis_handler, 'bind_run_params', None)
            if callable(bind):
                engine.analysis_handler = bind(params)
        if self.runner_options_provider is not None:
            from ..workflows.script_runner import ScriptRunner
            engine.runner = ScriptRunner(self.owner_home, workspace_root=options['workspace_root'],
                                         **self.runner_options_provider())
        if self.runtime_ports_provider is not None:
            dispatcher, invoke = self.runtime_ports_provider()
            engine.tool_dispatcher = dispatcher
            engine.invoke_host_context = invoke
            handler = engine.analysis_handler
            if callable(handler) and callable(getattr(handler, 'bind_run_params', None)) and params is not None:
                engine.analysis_handler = wraps(handler)(lambda *args: invoke(lambda: handler(*args)))
        if self.execution_scope_provider is not None:
            engine.execution_scope = self.execution_scope_provider(params)
        return engine

    # LLM: P1-4 只管模型经 agent 注册的工具（有 run_params_provider）；宿主/页面构造的实例代表用户或宿主本身，不设此门。
    # 函数用途: 返回本次改动的批准拒绝（None 为放行），在任何存储锁之外计算。
    def _change_approval(self, params, workflow_id, action):
        if not callable(self.run_params_provider):
            return None
        return change_approval_error(self.owner_home, 'workflow', workflow_id, params=self.run_params_provider(),
                                     action=action)

    # LLM: None表示无快照，空受限快照仍原样传递；项目只来自宿主且每次读取，不缓存其它Owner权限。
    # 函数用途: 取得可信宿主当前的技能发现范围。
    def _skill_options(self):
        return {
            'workspace_root': self.workspace_root_provider() if self.workspace_root_provider else self.workspace_root,
            'skill_snapshot': self.skill_snapshot_provider() if self.skill_snapshot_provider else None,
        }

    # LLM: 细化工作流资源锁粒度 (WF-06)；只读动作与run/resume等执行不持定义写锁，定义变更动作仅锁当前工作流身份 workflow:<workflow_id>。
    # 函数用途: 动态声明 claim 前要锁定的资源范围，避免 owner 级静态锁阻塞无关工作流的保存与编辑。
    def effective_resource_scopes(
        self,
        arguments: dict[str, object],
        write_boundary: dict | None,
        workspace_root: object,
    ) -> tuple[str, ...]:
        action = str(arguments.get("action") or "").strip().lower()
        if not action or action in self.READ_ONLY_ACTIONS:
            return ()
        if action in (
            "run",
            "resume",
            "cancel",
            "debug_step",
            "workflows.run",
            "workflow_runs.resume",
            "workflow_runs.cancel",
        ):
            return ()

        target = ""
        for key in ("workflow_id", "workflow_ref"):
            val = arguments.get(key)
            if isinstance(val, str) and val.strip():
                target = val.strip()
                break
        if not target:
            definition = arguments.get("definition")
            if isinstance(definition, dict):
                target = str(
                    definition.get("id")
                    or (definition.get("descriptor") or {}).get("id")
                    or ""
                ).strip()
        if target:
            clean_id = target.removeprefix("workflow:").strip()
            return (f"workflow:{clean_id}",)
        if "cleanup" in action:
            return ("workflow:cleanup",)
        return ("workflow:create",)

    # LLM: 与直接execute共用无副作用预检，避免缺参动作先进入写操作账。
    # 函数用途: 按动作验证条件必填和参数Schema。
    def validate_invocation(self, params, context):
        if isinstance(params, dict) and params.get('action') == 'run' and 'version' in params:
            version = params['version']
            if version is not None and (type(version) is not int or version < 1):
                return _outcome('workflows', {'error': 'version 必须是正整数。'},
                                False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
            params = {key: value for key, value in params.items() if key != 'version'}
        if isinstance(params, dict) and self.runtime_policy.approval_policy.matches_human_confirmation(params):
            steps = params.get('step_ids')
            if (not isinstance(params.get('workflow_run_id'), str) or not params['workflow_run_id'].strip()
                    or type(params.get('expected_revision')) is not int or not isinstance(steps, list) or not steps
                    or not all(isinstance(step, str) and step.strip() for step in steps) or len(set(steps)) != len(steps)):
                code = 'WORKFLOW_SETTLE_DECISION_NOT_PERMITTED'
                details = {'workflow_run_id': params.get('workflow_run_id'), 'fields': ['workflow_run_id', 'expected_revision', 'step_ids'],
                           'allowed_decisions': dict(_SETTLE_DECISION_MEANINGS), 'next_action': _SETTLE_NEXT_ACTIONS[code]}
                return _outcome('workflows', {'error_code': code, 'details': details}, False, code,
                                effect_outcome='not_started', next_action=details['next_action'])
        if isinstance(params, dict) and 'source_ref' in params and params.get('action') != 'save':
            return _outcome('workflows', {'error_code': 'WORKFLOW_TEMPLATE_SAVE_ONLY',
                'effect_outcome': 'not_started', 'next_action': 'source_ref仅用于save；其它动作删除该字段。'},
                False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
        if isinstance(params, dict) and 'concurrency_policy' in params and params['concurrency_policy'] not in (
                'allow', 'skip_if_running', 'queue'):
            return _outcome('workflows', {'error_code': 'INVALID_CONCURRENCY_POLICY',
                'error': '并发策略无效，本次未执行。',
                'next_action': 'concurrency_policy 只接受 allow、skip_if_running 或 queue；省略时使用 allow。'},
                False, 'TOOL_INVALID_ARGUMENTS')
        if isinstance(params, dict) and params.get('action') in WORKFLOW_ACTION_FIELDS:
            from ..conversation.business_access import BusinessError
            from .input_schema import validate_tool_input
            validation = validate_tool_input(params, self.model_spec.input_schema)
            if not validation.ok:
                return _outcome('workflows', {'error_code': 'WORKFLOW_SCHEMA_INVALID',
                    'error': '参数不符合当前action的Schema；工具尚未执行。按issues中的字段路径与类型修正，不要把JSON对象或数组发送为字符串。',
                    'issues': [issue.to_dict() for issue in validation.issues[:8]],
                    'effect_outcome': 'not_started'}, False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
            try:
                validate_business_request(params['action'], self._business_request(params),
                    expected_revision=params.get('expected_revision'), idempotency_key=params.get('idempotency_key', ''))
            except BusinessError as exc:
                return _outcome('workflows', {'error_code': exc.code, 'details': exc.details,
                    'effect_outcome': 'not_started'}, False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
            except (ValueError, TypeError) as exc:
                return _outcome('workflows', {'error_code': str(exc), 'error': str(exc),
                    'details': getattr(exc, 'details', {}), 'effect_outcome': 'not_started'},
                    False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
            return None
        return _validate(self, params)

    # LLM: 并发策略属于宿主执行装配，不把它混入业务身份或越过业务请求校验。
    # 函数用途: 从工具参数中提取原业务服务可接受的请求正文。
    @staticmethod
    def _business_request(params):
        return {key: value for key, value in params.items()
                if key not in ('action', 'expected_revision', 'idempotency_key', 'concurrency_policy')}

    def _execution_business_binding(self):
        if callable(self.business_binding_provider):
            return self.business_binding_provider()
        if self.business_service is not None and callable(self.business_actor_provider):
            return self.business_service, self.business_actor_provider()
        raise PermissionError('WORKFLOW_BUSINESS_AUTHORIZATION_UNAVAILABLE')

    def _authorized_execution_engine(self, *, definition=None, record=None, business_binding=None):
        """固定定义仍用原执行器，只从当前业务服务复用授权闭包，不重新挑选版本。"""
        from ..assets.workflow_store import BUSINESS_WORKFLOW_METADATA
        from ..workflows.native_governance import validated_workflow_review_policy
        business_required = business_binding is not None or (bool(record.scope_snapshot or record.business_context)
            if record is not None else bool(definition.descriptor.metadata.get(BUSINESS_WORKFLOW_METADATA)))
        metadata = (self._engine().store.load_workflow_snapshot(record.workflow_run_id)['descriptor'].get('metadata', {})
                    if record is not None else definition.descriptor.metadata)
        # 审核策略属于冻结工作流，与是否选择业务空间无关；复用原宿主治理，不走裸执行器。
        policy = validated_workflow_review_policy(metadata)
        review_required = bool(policy and policy['steps'])
        engine = self._execution_engine()
        if not business_required and not review_required and record is None:
            return engine
        recovery_without_store = False
        if business_required:
            service, actor = business_binding if business_binding is not None else self._execution_business_binding()
            _owner(self.owner_home, service.store)
            authorize = service.execution_authorizer(actor)
        else:
            # 原无空间入口只需要原宿主审核器，不借业务功能开关签出或剥夺Owner执行身份。
            governance = self.review_governance_provider() if callable(self.review_governance_provider) else None
            authorize = getattr(governance, 'require_effect', None)
            if not callable(authorize):
                if record is not None:
                    from ..workflows.governance import WorkflowOperationRecovery
                    # 缺审核依赖不授予重做未知写入的权利；原恢复服务只读核验、缺证明明确拒绝。
                    governance = WorkflowOperationRecovery(None)
                    authorize = governance.require_effect
                    recovery_without_store = True
                if review_required:
                    raise WorkflowPolicyRefusal('WORKFLOW_REVIEW_SERVICE_UNAVAILABLE', details={
                        'effect_outcome': 'not_started', 'reason': 'declared_review_policy_without_host_governance',
                        'recommended_action': 'change_strategy',
                        'recovery_hint': '未执行；请在原Owner和任务中恢复原审核服务，不要启用无关空间功能、移除策略或重做副作用。'})
            _owner(self.owner_home, governance)
        bound = copy.copy(engine)
        previous = engine.run_authorizer

        def check(current, phase):
            prior = previous(current, phase) if callable(previous) else None
            if recovery_without_store:
                from ..workflows.governance import WorkflowEffectPhase
                from ..workflows.release_gate import WorkflowEffectAdmission
                if (not isinstance(phase, WorkflowEffectPhase) and phase == 'resume'
                        and isinstance(prior, WorkflowEffectAdmission) and prior.reconciled_output is not None):
                    return prior
            result = authorize(current, phase)
            return prior if result is None else result

        invoke = getattr(engine, 'invoke_host_context', None)
        bound.run_authorizer = (lambda current, phase: invoke(lambda: check(current, phase))) if callable(invoke) else check
        return bound

    def _raw_run_business_options(self, params, definition):
        """已有任务只沿宿主冻结DTO；无DTO的显式选择复用业务服务原解析器。"""
        from ..workflows.business_scope import workflow_state

        current = self.run_params_provider() if callable(self.run_params_provider) else None
        context = getattr(current, 'business_context', None)
        requested = {key: params[key] for key in ('space_id', 'project_ref') if key in params}
        # 定时轮次由宿主固定运行编号（工具副本属性或宿主执行栈 ContextVar），模型参数不能指定。
        pinned = getattr(self, '_pinned_workflow_run_id', None) or _PINNED_WORKFLOW_RUN_ID.get()
        if context is None and not requested:
            return ({'owner_id': self.owner_id} if self.owner_id else {}) | ({'workflow_run_id': pinned} if pinned else {}), None
        binding = self._execution_business_binding()
        service, actor = binding
        import uuid
        identity = pinned or uuid.uuid4().hex
        context, origin = service.resolve_run_context(actor, requested, workflow_run_id=identity,
            scope=workflow_state(definition)['scope'], inherited_context=context)
        options = {'workflow_run_id': identity, 'business_context': context, 'owner_id': service.owner_id}
        if origin is not None:
            options['business_context_origin'] = origin
        return options, binding

    def _business_engine(self, owner_home, *, run_authorizer, agent_steps):
        if Path(owner_home).absolute() != self.owner_home:
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        engine = copy.copy(self._execution_engine())
        original_authorizer = engine.run_authorizer

        def authorize(record, phase):
            previous = original_authorizer(record, phase) if callable(original_authorizer) else None
            current = run_authorizer(record, phase)
            return previous if current is None else current

        invoke = getattr(engine, 'invoke_host_context', None)
        engine.run_authorizer = (lambda record, phase: invoke(lambda: authorize(record, phase))) if callable(invoke) else authorize
        if agent_steps is not None:
            engine.agent_steps = agent_steps
        return engine

    # LLM: 原业务服务负责身份/幂等校验，本次engine只绑定宿主端口；持久准入回执不替代执行事实。
    # 函数用途: 调用原业务入口并保持并发准入在首次调用和同键重试中的返回语义。
    def _dispatch_business(self, params):
        if callable(self.business_binding_provider):
            service, actor = self.business_binding_provider()
        else:
            if self.business_service is None or not callable(self.business_actor_provider):
                raise PermissionError('WORKFLOW_BUSINESS_HOST_UNAVAILABLE')
            service, actor = self.business_service, self.business_actor_provider()
        _owner(self.owner_home, service.store)
        backend = copy.copy(service)
        current = self.run_params_provider() if callable(self.run_params_provider) else None
        frozen_context = getattr(current, 'business_context', None)
        if params['action'] == 'workflows.run' and frozen_context is not None:
            # qualified模型入口也继承原任务；仅本次服务副本绑定DTO，原HTTP调用方/provider不受影响。
            backend._inherited_run_context = frozen_context
        factory = backend.engine_factory or self._business_engine
        admission = None

        is_run_decision = _is_workflow_admission_decision

        # LLM: 运行策略只冻结到本次可信engine，不增加身份字段，不更改调度器payload协议。
        # 函数用途: 为业务执行器装配本次并发策略，避免第二次准入。
        def make_engine(owner_home, *, run_authorizer, agent_steps):
            engine = copy.copy(factory(owner_home, run_authorizer=run_authorizer, agent_steps=agent_steps))
            engine.default_concurrency_policy = params.get('concurrency_policy', 'allow')
            observer = getattr(engine, 'concurrency_admission_observer', None)

            def observe(event):
                nonlocal admission
                if is_run_decision(event):
                    admission = event
                if callable(observer):
                    observer(event)

            engine.concurrency_admission_observer = observe
            return engine
        backend.engine_factory = make_engine
        from ..workflows.datasource_runtime import bind_asset_im_notifier
        with bind_asset_im_notifier(self.owner_home, self.im_notifier) if callable(self.im_notifier) else nullcontext():
            result = backend.execute(params['action'], self._business_request(params), actor=actor,
                expected_revision=params.get('expected_revision'), idempotency_key=params.get('idempotency_key', ''))
        run_id = result.get('workflow_run_id') or params.get('workflow_run_id')
        if admission is not None and admission.get('workflow_run_id') != run_id:
            admission = None
        if admission is None and params['action'] == 'workflows.run' and result.get('state') == 'blocked':
            from ..workflows.run_store import WorkflowRunStore
            runs = WorkflowRunStore(self.owner_home)
            current = runs.load_run(result['workflow_run_id'])
            if current.status in ('queued', 'skipped'):
                cached = runs.load_admission_receipt(current.workflow_run_id)
                if is_run_decision(cached):
                    admission = cached
                elif current.status == 'queued':
                    # 创建原run到准入回执发表之间仍属pending，不能伪造queue_position或报blocked。
                    return {**result, 'state': 'pending'}
        if admission is not None:
            state = ('pending' if admission['status'] == 'queued' else 'completed'
                     if admission.get('error_code') == 'WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING' else 'blocked')
            return {**result, **admission, 'state': state}
        return result

    # LLM: 正式Store优先，默认每次绑定当前项目，模块损坏不回退；写入仍由Store显式scope裁决。
    # 函数用途: 延迟取得当前Owner工作流存储。
    def _store(self):
        return self.store if self.store is not None else WorkflowStore(self.owner_home, workspace_root=self._skill_options()['workspace_root'])

    # LLM: 默认缓存只绑定已冻结范围，不承载本次runner；_options仅由执行入口传入可信宿主快照，项目变化时重建。
    # 函数用途: 延迟取得Owner绑定的正式工作流执行器，避免等待中的解析器读取后来范围。
    def _engine(self, *, _options=None):
        if self.engine is not None:
            return self.engine
        options = self._skill_options() if _options is None else _options
        ws = options['workspace_root']
        cached = getattr(self, '_lazy_engine', None)
        if cached is None or getattr(self, '_lazy_engine_ws', None) != ws:
            from ..workflows.engine import WorkflowEngine
            cached = WorkflowEngine(self.owner_home, workspace_root=ws, owner_id=self.owner_id,
                skill_resolver=lambda step, context: _resolve_owner_skills(
                    self.owner_home, step, context, **options),
                skill_details_resolver=lambda references: [
                    _skill_descriptor(self.owner_home, reference, **options)
                    for reference in references],
                analysis_handler=self.analysis_handler)
            self._lazy_engine = cached
            self._lazy_engine_ws = ws
            self._lazy_engine_options = options
        return cached

    # LLM: inspect失败是成功读取；运行失败保留断点机器码，CAS在Store原锁拒绝，不冒称写入已发生。
    # 函数用途: 统一工具结果与结构化错误，不吞中断。
    def execute(self, params):
        return self.execute_scoped(params, None)

    def execute_scoped(self, params, context):
        from ..capability.method_usage import method_usage_scope, record_workflow_receipts
        usage_params = self.run_params_provider() if callable(self.run_params_provider) else None
        with method_usage_scope(usage_params):
            if (context is not None and isinstance(params, dict)
                    and self.runtime_policy.approval_policy.matches_human_confirmation(params)):
                outcome = self._execute(params, context=context)
            else:
                outcome = self._execute(params)
            record_workflow_receipts(self, params, outcome)
        return self._finalize_scoped_outcome(params, outcome, context=context)

    def _finalize_scoped_outcome(self, params, outcome, *, context=None):
        from .result_display import workflow_result_display
        data = outcome.result_envelope
        steps = data.get('steps', [])
        # 消费原执行器的结构化效果事实；未知副作用不能被通用错误回执诱导重放。
        unknown_step = any(
            isinstance(step, dict) and isinstance(step.get('escalation_result'), dict)
            and step['escalation_result'].get('effect_outcome') == 'unknown'
            for step in steps) if isinstance(steps, list) else False
        if not outcome.ok and (data.get('effect_outcome') == 'unknown' or unknown_step):
            reported_code = outcome.reported_error_code or outcome.error_code
            prior_next = outcome.next_action
            data = {**data, 'effect_outcome': 'unknown',
                'reported_error_code': reported_code}
            if not (data.get('error') or data.get('error_message')) and (detail := _unknown_step_error_tail(steps)):
                # 有界回执预览先保留顶层错误字段；没有它时原错误会随 recovery_query 变长被挤出预览。
                data['error_message'] = detail
            original_run_id = data.get('workflow_run_id')
            if isinstance(original_run_id, str) and original_run_id:
                data['recovery_query'] = workflow_recovery_query(original_run_id)
                if not prior_next or reported_code == 'WORKFLOW_PAUSED':
                    prior_next = data['recovery_query']['instruction']
            outcome = _outcome('workflows', data, False,
                'WORKFLOW_RECONCILIATION_REQUIRED', effect_outcome='unknown',
                failure_stage='effect_reconciliation', next_action=prior_next)
            outcome.reported_error_code = reported_code
        if (outcome.error_code != 'WORKFLOW_RECONCILIATION_REQUIRED' and self.review_dispatch and context is not None and not outcome.ok and isinstance(params, dict)
                and params.get('action') in ('run', 'resume', 'workflows.run', 'workflow_runs.resume')
                and outcome.result_envelope.get('workflow_run_id')
                and (outcome.error_code == 'WORKFLOW_REVIEW_REQUIRED'
                     or outcome.result_envelope.get('state') == 'failed')):
            receipt = self.review_dispatch(outcome.result_envelope['workflow_run_id'], context)
            if receipt is not None:
                data = {**outcome.result_envelope, 'review_dispatch': receipt}
                outcome = _outcome('workflows', data, False, 'WORKFLOW_REVIEW_REQUIRED',
                                   effect_outcome=outcome.effect_outcome)
        outcome.result_envelope = {**outcome.result_envelope, 'display': workflow_result_display(
            params.get('action', '') if isinstance(params, dict) else '',
            outcome.result_envelope, ok=outcome.ok, error_code=outcome.error_code)}
        return outcome

    def _outcome_from_action_data(self, params: dict[str, Any], data: dict[str, Any], *, business: bool = False):
        from ..scheduler.monitor_attention import STOP_INTERRUPTED_CODE

        ok = (params['action'] not in ('run', 'resume')
              or data.get('status') in ('succeeded', 'queued')
              or data.get('status') == 'skipped' and data.get('error_code') == 'WORKFLOW_RUN_SKIPPED_ALREADY_RUNNING'
              or (data.get('status') == 'paused_for_resume' and not data.get('needs_repair')))
        if business:
            ok = data.get('state') not in ('failed', 'blocked')
        if params['action'] == 'publish' and data.get('publish_complete') is False:
            ok = False
        code = ''
        next_action = ''
        if not ok:
            if params['action'] in ('run', 'resume', 'workflows.run', 'workflow_runs.resume'):
                data = _run_receipt_facts(data, self.owner_home)
            if data.get('status') == 'paused_for_resume' and data.get('error_code') not in (STOP_INTERRUPTED_CODE, 'WORKFLOW_EXECUTION_FAILED'):
                code = 'WORKFLOW_PAUSED'
                run_id = _extract_workflow_run_id(data)
                next_action = (f'工作流已暂停。先调 workflows(action="inspect_run", workflow_run_id="{run_id}") '
                               '查看断点和所需输入，按恢复选项处理；需要本人决定时先询问。')
                data = {**data, 'next_action': next_action}
            else:
                code, data, next_action = self._build_failure_outcome_fields(
                    params['action'], data, business=business
                )
        effect = definite_run_failure_effect(self.owner_home, data) if not ok and code != 'WORKFLOW_PAUSED' else ''
        return _outcome('workflows', data, ok, code, next_action=next_action,
                        **({'effect_outcome': effect} if effect else {}))

    def project_persisted_run_outcome(self, store, record):
        """复用与首轮 workflows(action='run') 完全同源的回执投影（含 skipped 的 admission.json）。"""
        if getattr(record, 'status', '') == 'skipped':
            admission = store.load_admission_receipt(record.workflow_run_id)
            if not _is_workflow_admission_decision(admission) or admission.get('status') != 'skipped':
                raise ValueError('WORKFLOW_SKIPPED_ADMISSION_RECEIPT_MISSING')
            data = {**_plain(admission), 'workflow_run_id': record.workflow_run_id}
        else:
            data = _plain(record)
            if data.get('status') == 'cancelled':
                data = {
                    **data,
                    'needs_repair': False,
                    'error_code': str(data.get('error_code') or '').strip() or 'WORKFLOW_CANCELLED',
                }
        params = {'action': 'run', 'workflow_id': getattr(record, 'workflow_id', '')}
        return self._finalize_scoped_outcome(
            params,
            self._outcome_from_action_data(params, data, business=False),
        )

    def _execute(self, params, *, context=None):
        invalid = self.validate_invocation(params, None)
        if invalid is not None:
            return invalid
        try:
            business = params['action'] in WORKFLOW_ACTION_FIELDS
            data = self._dispatch_business(params) if business else _dispatch(self, params, context=context)
            return self._outcome_from_action_data(params, data, business=business)
        except WorkflowTemplateError as exc:
            return _outcome('workflows', exc.details, False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
        except AssetPostCommitReadbackError as exc:
            return _post_commit_failure('workflows', exc, params=params)
        except AssetActionError as exc:
            return _outcome('workflows', exc.data, False, exc.code, effect_outcome='not_started')
        except AssetDescriptionError as exc:
            return _description_refusal('workflows', exc)
        except WorkflowExecutionError as exc:
            outcome = _outcome('workflows', exc.receipt, False, 'WORKFLOW_EXECUTION_FAILED',
                            effect_outcome=exc.receipt['effect_outcome'], failure_stage=(
                                'effect_reconciliation' if exc.failure_stage == 'completion_clock' else 'execution'))
            # 提交后异常的精确宿主码只作原因展示，不能把原unknown控制改成未执行或重新开始。
            outcome.reported_error_code = exc.error_code
            return outcome
        except HostAPIError as exc:
            # 只认宿主类型的结构化码和未执行证明；未知/已提交结果仍沿原保守控制，不解析正文猜状态。
            # HTTP 状态与执行结局相互独立（400 是构造默认值）：不能据状态码猜“参数错误/CAS 未写入”，
            # 否则 unknown/committed 结果会带上“修参后重试”的提示而诱发重复副作用。
            code = (exc.code if exc.outcome == 'not_started' and error_contract(exc.code).code == exc.code
                    else 'TOOL_PERMISSION_DENIED' if exc.status == 403 else 'TOOL_EXECUTION_FAILED')
            outcome = _outcome('workflows', {'error_code': exc.code, 'error': exc.message,
                            'host_error': exc.to_payload()}, False,
                            code,
                            effect_outcome='not_started' if exc.outcome == 'not_started' else 'unknown')
            outcome.reported_error_code = exc.code
            return outcome
        except WorkflowPolicyRefusal as exc:
            next_action = exc.details.get('next_action') or error_contract(exc.code).recovery_hint
            return _outcome('workflows', {'error_code': exc.code, 'error': str(exc),
                'details': exc.details}, False, exc.code, effect_outcome='not_started', next_action=next_action)
        except PermissionError as exc:
            raw_code = str(exc)
            if raw_code == 'WORKFLOW_BUSINESS_HOST_UNAVAILABLE':
                action = str(params.get('action') or '') if isinstance(params, dict) else ''
                next_action = _WORKFLOW_BUSINESS_NEXT_ACTIONS.get(
                    action,
                    '当前未接入业务空间宿主，无法执行业务空间动作；请改用不带点号的自有工作流动作，或调用 self_map(section="business") 核实业务空间状态。',
                )
                return _outcome(
                    'workflows',
                    {
                        'ok': False,
                        'error': next_action,
                        'error_code': 'WORKFLOW_BUSINESS_HOST_UNAVAILABLE',
                        'effect_outcome': 'not_started',
                        'retryable': False,
                        'next_action': next_action,
                    },
                    False,
                    'WORKFLOW_BUSINESS_HOST_UNAVAILABLE',
                    effect_outcome='not_started',
                    next_action=next_action,
                )
            return _outcome('workflows', {'error': raw_code}, False, 'TOOL_PERMISSION_DENIED', effect_outcome='not_started')
        except (ValueError, KeyError, TypeError) as exc:
            if str(exc).startswith('ASSET_REVISION_CONFLICT:'):
                return _outcome('workflows', {'error_code': 'ASSET_REVISION_CONFLICT', 'error': str(exc)},
                                False, 'TOOL_INVALID_ARGUMENTS', effect_outcome='not_started')
            return _outcome('workflows', {'error': str(exc)}, False, 'TOOL_INVALID_ARGUMENTS')
        except (OSError, RuntimeError, ImportError) as exc:
            from ..runtime_errors import compact_error_message, structured_exception_summary

            err_code = 'TOOL_UNAVAILABLE' if isinstance(exc, ImportError) else 'TOOL_RUNTIME_ERROR'
            return _outcome(
                'workflows',
                {'error': compact_error_message(exc), 'error_details': structured_exception_summary(exc, stage='execute')},
                False,
                err_code,
            )

    def _build_failure_outcome_fields(
        self,
        action: str,
        data: dict[str, Any],
        *,
        business: bool,
    ) -> tuple[str, dict[str, Any], str]:
        review_code = pending_review_error(data)
        raw_code = str(data.get('error_code') or '').strip() if not review_code else ''
        is_run_action = action in ('run', 'resume', 'workflows.run', 'workflow_runs.resume')
        if review_code:
            code = review_code
        elif raw_code:
            from ..contracts.error_taxonomy import error_contract

            code = raw_code if error_contract(raw_code).code == raw_code else ('WORKFLOW_FAILED' if is_run_action else 'TOOL_RUNTIME_ERROR')
        elif is_run_action:
            code = 'WORKFLOW_FAILED'
        else:
            code = 'TOOL_RUNTIME_ERROR'

        if not is_run_action:
            next_action = str(data.get('next_action') or '').strip()
            return code, data, next_action

        run_snapshot = data
        if business and not data.get('steps') and not data.get('step_results'):
            loaded = _load_business_run_snapshot(self.owner_home, data)
            if loaded is not None:
                run_snapshot = loaded
        summary_error, failed_step_info, next_action = _summarize_failed_workflow_run(
            run_snapshot, error_code=code
        )
        enriched = {
            'error': summary_error,
            'error_code': code,
            'failed_step': failed_step_info,
            'side_effect_state': failed_step_info['side_effect_state'],
        }
        if next_action:
            enriched['next_action'] = next_action
        return code, {**data, **enriched}, next_action

    # 只读当前宿主轮次事实：用户消息直接触发、非后台/调度/子代理轮次才算用户本人前台；模型参数不能声明自己是用户。
    # 函数用途: 判断本次调用是否来自用户本人前台对话（redo 只接受这种来源或 /schedule settle 命令）。
    def _foreground_user_turn(self):
        params = self.run_params_provider() if callable(self.run_params_provider) else None
        return bool(params is not None and getattr(params, 'turn_trigger', None) is None
                    and getattr(params, 'source', '') not in _BACKGROUND_TURN_SOURCES)

    # 裁决与 redo 分两步：先在原运行锁内记录裁决并释放准入，再按原输入另起新运行（skip_if_running，不就地续跑）。
    # 函数用途: 执行 settle_run，拒绝时给出字段、允许值与下一步。
    def _settle_run(self, params, *, foreground_user=None, channel='', redo_decision=None):
        from ..workflows.business_scope import WorkflowPolicyRefusal
        from ..workflows.run_store import SETTLE_DECISIONS

        run_id = params.get('workflow_run_id')
        decision = params.get('decision')
        foreground = self._foreground_user_turn() if foreground_user is None else foreground_user
        actor = {'actor_kind': 'user' if foreground else 'agent', 'channel': channel or ('conversation' if foreground else 'background'),
                 'resolution_origin': params.get('resolution_origin') or ('user' if foreground else 'agent'),
                 'foreground_user': foreground}
        engine = self._engine()
        try:
            if decision not in SETTLE_DECISIONS:
                raise ValueError('WORKFLOW_SETTLE_DECISION_INVALID')
            receipt = engine.settle_workflow_run(run_id, decision, expected_revision=params.get('expected_revision'),
                                                 actor=actor, reason=str(params.get('reason') or ''), redo_decision=redo_decision)
        except (ValueError, PermissionError, RuntimeError) as exc:
            code = str(exc)
            if code not in _SETTLE_NEXT_ACTIONS:
                raise
            raise WorkflowPolicyRefusal(code, details={
                'workflow_run_id': run_id, 'effect_outcome': 'not_started', 'field': 'decision',
                'allowed_decisions': {} if code == 'WORKFLOW_RUN_NOT_UNSETTLED' else dict(_SETTLE_DECISION_MEANINGS),
                'next_action': _SETTLE_NEXT_ACTIONS[code]}) from None
        if decision == 'redo':
            prior = (receipt.get('settlement') or {}).get('redo_run_id') if receipt.get('replayed') else ''
            if receipt.get('replayed'):
                receipt['redo'] = {'workflow_run_id': prior or '', 'replayed': True}
                if not prior:
                    receipt['redo'].update(status='unknown', message='已记录重做决定，新运行的启动回执尚未确认。')
            else:
                started = self._dispatch({'action': 'run', 'workflow_id': receipt['workflow_id'],
                                          'inputs': receipt.get('inputs') or {}, 'concurrency_policy': 'skip_if_running'})
                redo_id = str(started.get('workflow_run_id') or '') if isinstance(started, dict) else ''
                if redo_id:
                    engine.record_redo_run(run_id, redo_id)
                receipt['redo'] = {'workflow_run_id': redo_id,
                                   'status': started.get('status') if isinstance(started, dict) else ''}
        receipt.pop('inputs', None)
        return receipt

    # LLM: 恢复默认拒绝依赖漂移；宿主组合在恢复上下文及写回前拒绝，普通保存CAS仍由原Store核验。
    # 函数用途: 分派CRUD、绑定、运行、补丁恢复或快照检查。
    def _dispatch(self, params, *, context=None):
        action = params['action']
        if params.get('draft') is True and action not in ('save', 'preview', 'complete_draft', 'draft'):
            # 草稿不能被运行或改写正式版本；不能静默落到已发布版本上。
            raise ValueError('ASSET_DRAFT_ACTION_UNSUPPORTED: draft=true 只用于 save 与 preview；'
                             '补全用 complete_draft，运行或调试请先发布')
        if action == 'status':
            return self._status(params)
        if action == 'resume':
            options = {'concurrency_policy': params.get('concurrency_policy', 'allow')}
            if 'allow_script_drift' in params:
                options['allow_script_drift'] = params['allow_script_drift']
            record = self._engine().store.load_run(params['workflow_run_id'])
            return _plain(self._authorized_execution_engine(record=record).resume_workflow_run(params['workflow_run_id'], params.get('from_step_id'),
                patched_step_output=params.get('patched_step_output'), updated_data_sources=params.get('updated_data_sources'),
                resolution_origin=params.get('resolution_origin'), **options))
        if action == 'settle_run':
            from ..workflows.run_store import WorkflowRedoDecision
            bound = None
            proof = getattr(context, 'human_approval_check', None)
            if (params.get('decision') == 'redo' and callable(proof) and self._foreground_user_turn()
                    and type(params.get('expected_revision')) is int and params.get('step_ids')):
                try:
                    proof()
                except PermissionError:
                    pass
                else:
                    bound = WorkflowRedoDecision(self.owner_id, params['workflow_run_id'], params['expected_revision'],
                                                 tuple(sorted(params['step_ids'])))
            return self._settle_run(params, redo_decision=bound)
        if action == 'inspect_run':
            return _plain(self._engine().store.load_run(params['workflow_run_id']))
        store = self._store()
        if action == 'list':
            # 一条坏记录不能让整个列表或搜索失败：可读的照常给出，坏的单独列 ID 和原因。
            errors = []
            listed = {'workflows': _with_list_descriptions(self.owner_home, 'workflow', [
                _plain(item) for item in store.list_workflows(errors=errors)
                if item.descriptor.metadata.get('hidden') is not True
                and workflow_list_matches(item, params, default_lifecycle='all')], lambda row: row['descriptor'])}
            drafts = self._list_drafts(params)
            listed = {**listed, 'drafts': drafts} if drafts else listed
            if errors:
                listed['unreadable'] = [{'workflow_id': entry['id'], 'reason': entry['reason']} for entry in errors]
            return listed
        if action == 'search':
            errors = []
            rows = [_plain(item) for item in store.list_workflows(errors=errors)
                    if item.descriptor.metadata.get('hidden') is not True
                    and workflow_list_matches(item, {}, default_lifecycle='active')]
            found = {'workflows': search_owned_assets(self.owner_home, 'workflow', rows, params['query'],
                                                      limit=params.get('limit', 8), descriptor_of=lambda row: row['descriptor'],
                                                      id_key='workflow_id')}
            if errors:
                found['unreadable'] = [{'workflow_id': entry['id'], 'reason': entry['reason']} for entry in errors]
            return found
        workflow_id = params['workflow_id']
        if action == 'versions':
            return {'versions': list_versions(self.owner_home, 'workflow', workflow_id, limit=params.get('limit', 20))}
        if action == 'diff':
            return diff_versions(self.owner_home, 'workflow', workflow_id, params['from_version'], params.get('to_version'))
        if action == 'impact':
            return self._impact(params)
        if action == 'draft':
            definition, stripped = self._clean_definition(params['definition'], workflow_id)
            latest = latest_version(self.owner_home, 'workflow', workflow_id)
            draft = save_draft(self.owner_home, 'workflow', workflow_id, payload=self._flat_definition(definition),
                side_files={'WORKFLOW.md': definition.body_markdown or None}, base_version=latest['version'] if latest else None)
            return {'draft': draft, 'stripped_metadata_keys': stripped}
        if action == 'complete_draft':
            return self._complete_draft(workflow_id)
        if action == 'publish':
            draft = get_draft(self.owner_home, 'workflow', workflow_id)
            if draft is None:
                raise AssetActionError('ASSET_DRAFT_NOT_FOUND', {'workflow_id': workflow_id, 'error': (
                    '这个工作流没有草稿可发布。不带 draft=true 的 save 是正式保存，保存成功就已生效，不需要再 publish；'
                    '只有 save draft=true 存下的草稿才用 publish 发布。用 workflows get 看当前版本。')})
            raw = blob_get(self.owner_home, draft['payload_blob'])
            if raw is None:
                raise AssetActionError('ASSET_HISTORY_BLOB_MISSING')
            definition = self._from_flat(json.loads(raw))
            # 发布=完整校验+R2：逻辑相对已发布版本（或新建）有变化时必须同时给出 description。
            with description_scope(self.owner_home, 'workflow', workflow_id, params.get('description'),
                                   approval_error=self._change_approval(params, workflow_id, '逻辑修改')):
                data = self._save_definition(definition.to_dict(), workflow_id, params.get('expected_revision'))
            recording = (_VERSION_OPERATION.get() or {}).get('recording', {})
            if recording.get('recorded') is not True:
                return {**data, 'publish_complete': False, 'committed': True, 'effect_outcome': 'unknown'}
            delete_draft(self.owner_home, 'workflow', workflow_id)
            return {**data, 'publish_complete': True}
        if action == 'rollback':
            from ..assets.version_hook import restoring_snapshot
            if (refusal := self._change_approval(params, workflow_id, '回滚')) is not None:
                raise refusal
            record, payload, _, _ = load_snapshot(self.owner_home, 'workflow', workflow_id, params['to_version'])
            selected = self._from_flat(payload).descriptor.metadata
            # 历史身份已命中时直接拒绝，不必读取当前资产或进入其存储恢复流程。
            if _host_managed_composition(selected):
                raise AssetActionError('ASSET_STORE_DIRECT_WRITE_DENIED',
                    {'workflow_id': workflow_id, 'reason': 'monitor_composition_host_managed'})
            current = self._store().get_workflow(workflow_id)
            if current is not None and _host_managed_composition(current.descriptor.metadata):
                raise AssetActionError('ASSET_STORE_DIRECT_WRITE_DENIED',
                    {'workflow_id': workflow_id, 'reason': 'monitor_composition_host_managed'})
            with restoring_snapshot(self.owner_home, record):
                return self._save_definition(self._from_flat(payload).to_dict(), workflow_id, params['expected_revision'])
        if action == 'save':
            if 'source_ref' in params:
                # 从包模板派生同样是创建，描述必填。
                with description_scope(self.owner_home, 'workflow', workflow_id, params.get('description')):
                    return self._save_package_template(params['source_ref'], workflow_id,
                                                       params.get('expected_revision'))
            if params.get('draft') is True:
                return self._save_lenient_draft(params['definition'], workflow_id)
            with description_scope(self.owner_home, 'workflow', workflow_id, params.get('description'),
                                   approval_error=self._change_approval(params, workflow_id, '逻辑修改')):
                return self._save_definition(params['definition'], workflow_id, params.get('expected_revision'))
        if action == 'preview' and params.get('draft') is True:
            return {**self._preview(self._from_flat(self._read_draft(workflow_id)[1]), params.get('inputs', {})),
                    'draft': True}
        definition = store.get_workflow(workflow_id)
        if definition is None:
            raise ValueError('工作流不存在')
        if action == 'get':
            return (_plain(definition) | workflow_projection(self.owner_home, definition, **self._skill_options())
                    | _get_description_fields(self.owner_home, 'workflow', definition.descriptor.to_dict()))
        if action in ('delete', 'bind_skill', 'unbind_skill'):
            label = '删除' if action == 'delete' else 'skill 绑定修改'
            if (refusal := self._change_approval(params, workflow_id, label)) is not None:
                raise refusal
        if action == 'delete':
            return {'deleted': store.delete_workflow(workflow_id)}
        if action in ('bind_skill', 'unbind_skill'):
            method = store.attach_skill_to_step if action == 'bind_skill' else store.detach_skill_from_step
            return _plain(method(workflow_id, params['step_id'], params['skill_id']))
        if action == 'preview':
            return self._preview(definition, params.get('inputs', {}))
        if action == 'run':
            version = params.get('version')
            options, binding = self._raw_run_business_options(params, definition)
            if version is not None:
                options['definition_version'] = version
            return _plain(self._authorized_execution_engine(definition=definition, business_binding=binding).run_workflow(_plain(definition), params.get('inputs', {}),
                          concurrency_policy=params.get('concurrency_policy', 'allow'), **options))
        raise ValueError('未知工作流action')

    # LLM: 宽松草稿沿原草稿叶与内容寻址 blob，不写正式工作流目录，调度和 run 都读不到；owner 由宿主固定。
    # 函数用途: 保存 save(draft=true) 的草稿，基准版本取当前最新发布版本。
    def _save_lenient_draft(self, value, workflow_id):
        payload, stripped = self._lenient_draft_payload(value, workflow_id)
        latest = latest_version(self.owner_home, 'workflow', workflow_id)
        draft = save_draft(self.owner_home, 'workflow', workflow_id, payload=payload,
            side_files={'WORKFLOW.md': payload.get('body_markdown') or None},
            base_version=latest['version'] if latest else None)
        return {'draft': draft, 'published': False, 'stripped_metadata_keys': stripped}

    # LLM: 只读草稿与当前 owner 的脚本/skill 清单，确定性计算，不调用模型、不写盘、不发布。
    # 函数用途: 为 complete_draft 收集候选并返回逐步建议与差异。
    def _complete_draft(self, workflow_id):
        from ..assets.asset_description import DESCRIPTION_KEY
        from ..assets.description_scope import read_description_blocks, skill_roots
        from ..assets.script_store import ScriptStore
        from ..assets.workflow_draft import complete_draft

        draft, payload = self._read_draft(workflow_id)
        options = self._skill_options()
        scripts = ScriptStore(self.owner_home, workspace_root=options['workspace_root']).list_scripts()
        # 脚本描述在旁路文件：只为匹配打分临时放回行内 metadata，建议输出不带描述正文。
        blocks = read_description_blocks(self.owner_home, 'script', [row['id'] for row in scripts
                                                                     if row.get('scope_layer', 'owner') == 'owner'])
        scripts = [{**row, 'metadata': {**(row.get('metadata') or {}), DESCRIPTION_KEY: blocks[row['id']]}}
                   if row['id'] in blocks and row.get('scope_layer', 'owner') == 'owner' else row for row in scripts]
        skills = list_owner_skill_descriptors(self.owner_home, skill_roots(self.owner_home), **options)
        defaults = {item.name: item.default for item in fields(WorkflowStepSpec)
                    if item.name in ('timeout_seconds', 'on_error')}
        keys = {item.name for item in fields(AssetDescriptor)} | {'schema_version'}
        return complete_draft(workflow_id, draft, payload, scripts=scripts, skills=skills, step_defaults=defaults,
                              descriptor_keys=keys)

    # LLM: 只读草稿叶与内容寻址 blob（按更新时间取最近 50 个），不读正式目录、不发布；草稿没有生命周期与范围，带这两类过滤时
    #   不列，query 与正式列表同一包含匹配。自动生成的草稿带来源监控，agent 由此知道哪个监控已经有工作流可用。
    # 函数用途: 列出本 owner 的工作流草稿摘要。
    def _list_drafts(self, params):
        from ..assets.asset_candidates import workflow_source_monitors

        if params.get('lifecycle', 'all') != 'all' or params.get('scope_mode', 'all') != 'all' or params.get('space_id'):
            return []
        records = []
        for workflow_id in draft_ids(self.owner_home, 'workflow'):
            try:
                draft = get_draft(self.owner_home, 'workflow', workflow_id)
            except (OSError, ValueError):
                continue
            if draft is not None:
                records.append(draft)
        records.sort(key=lambda draft: str(draft.get('updated_at') or ''), reverse=True)
        query, rows = params.get('query', ''), []
        for draft in records:
            try:
                raw = blob_get(self.owner_home, draft['payload_blob'])
                payload = json.loads(raw) if raw is not None else {}
            except (OSError, ValueError, KeyError):
                payload = {}
            payload = payload if isinstance(payload, dict) else {}
            workflow_id, name = draft['asset_id'], str(payload.get('name') or draft['asset_id'])
            if query and query not in name and query not in workflow_id:
                continue
            rows.append({'workflow_id': workflow_id, 'name': name, 'summary': str(payload.get('summary') or ''),
                         'draft': True, 'base_version': draft.get('base_version'), 'updated_at': draft.get('updated_at')})
            if len(rows) >= 50:
                break
        sources = workflow_source_monitors(self.owner_home) if rows else {}
        return [row | ({'source_monitor': sources[row['workflow_id']]} if row['workflow_id'] in sources else {})
                for row in rows]

    # LLM: 草稿叶及其内容寻址 blob 必须都在；缺失返回结构化错误，不拿正式定义冒充草稿。
    # 函数用途: 读取当前 owner 一个工作流草稿的记录和平铺 payload。
    def _read_draft(self, workflow_id):
        draft = get_draft(self.owner_home, 'workflow', workflow_id)
        if draft is None:
            raise AssetActionError('ASSET_DRAFT_NOT_FOUND', {'workflow_id': workflow_id})
        raw = blob_get(self.owner_home, draft['payload_blob'])
        if raw is None:
            raise AssetActionError('ASSET_HISTORY_BLOB_MISSING', {'workflow_id': workflow_id})
        return draft, json.loads(raw)

    # LLM: 宽松只指"可缺省"：步骤必须有 step_id/name/mode，其余缺省；给出的字段仍过同一严格 codec，保证日后可发布。
    #   描述符缺的列表/对象键补空值、缺名用 workflow_id；模型 metadata 去掉宿主字段；owner 由宿主固定；
    #   错误沿工具参数错误出口（ValueError），文本以 ASSET_DEFINITION_INVALID 和字段路径开头。
    # 函数用途: 把画布或 agent 给的草稿定义规范成可存的平铺 payload，并返回被剥离的宿主 metadata 键。
    def _lenient_draft_payload(self, value, workflow_id):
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
        descriptor['owner_id'] = self.owner_id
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
        extra = {key: value[key] for key in ('body_markdown', 'enabled', 'edges', 'schedule_ids', 'datasource_ids')
                 if key in value}
        try:
            payload = clean_json({**descriptor, 'steps': steps, **extra})
            self._from_flat(payload)
        except (ValueError, TypeError, KeyError) as exc:
            raise invalid(getattr(exc, 'field', 'definition'), str(exc)[:300]) from None
        return payload, stripped

    # LLM: 仅清理模型传入metadata；保留原定义codec、步骤refs和数据源绑定规则。
    # 函数用途: 规范工作流保存请求并记录剥离键。
    def _clean_definition(self, value, workflow_id):
        definition = _definition(value, workflow_id)
        previous = self._store().get_workflow(workflow_id)
        if (previous is not None and previous.descriptor.owner_id and self.owner_id
                and previous.descriptor.owner_id != self.owner_id):
            raise PermissionError('WORKFLOW_OWNER_MISMATCH')
        source = definition.descriptor.metadata.get('derived_from')
        if isinstance(source, dict):
            if previous is None or previous.descriptor.metadata.get('derived_from') != source:
                raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_HOST_ONLY')
        metadata, stripped = model_metadata(definition.descriptor.metadata)
        if definition.descriptor.owner_id:
            stripped = [*stripped, 'descriptor.owner_id']
        # owner由注册工具的宿主提供，不信模型即使填写同值；旧记录仍由Store锁内保留原凭据。
        return replace(definition, descriptor=replace(definition.descriptor, metadata=metadata,
            owner_id=self.owner_id)), stripped

    # LLM: G1只预检是否显式提供CAS，具体revision匹配仍在原Store的同一锁内判断。
    #   在保存前读取已有依赖，避免已提交后才报告查询失败。
    # 函数用途: 统一save、publish和rollback的正式保存路径。
    def _save_definition(self, value, workflow_id, expected_revision):
        store = self._store()
        previous = store.get_workflow(workflow_id)
        if previous is not None:
            require_revision(self.owner_home, 'workflow', workflow_id, previous.descriptor.revision,
                             expected_revision, **self._skill_options())
        definition, stripped = self._clean_definition(value, workflow_id)
        definition = self._topology_refs(definition)
        note = (monitor_content_update_note(self.owner_home, 'workflow', workflow_id)
                if previous is not None and workflow_content_changed(definition, previous) else '')
        saved = store.save_workflow(definition, expected_revision=expected_revision)
        result = _plain(saved) | {'stripped_metadata_keys': stripped}
        if note:
            result['monitor_usage_note'] = note
        return result

    def _save_package_template(self, source_ref, workflow_id, expected_revision):
        store = self._store()
        if store.get_workflow(workflow_id) is not None:
            raise WorkflowTemplateError('WORKFLOW_TEMPLATE_TARGET_EXISTS',
                next_action='目标工作流已存在，未覆盖；请使用独立的新workflow_id。')
        if not callable(self.package_resource_resolver):
            raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_UNAVAILABLE',
                next_action='当前宿主未绑定原包资源读取器；请在已授权Owner会话使用此入口，不要手抄来源冒充验证。')
        try:
            content = self.package_resource_resolver(source_ref)
        except (OSError, ValueError, TypeError) as error:
            from ..runtime_errors import is_structured_error_code

            reason = getattr(error, 'error_code', '') or getattr(error.__cause__, 'error_code', '')
            raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_UNAVAILABLE', field_path='$.source_ref',
                details={'source_exception_type': type(error).__name__,
                         'source_error_code': reason if is_structured_error_code(reason) else 'SOURCE_REFERENCE_INVALID'},
                next_action='原包来源已过期、不可用或摘要不符；用skill_search从当前已授权快照重取完整source_ref，核对版本后再派生，勿盲重试。') from error
        value = decode_package_workflow(content, source_ref, workflow_id)
        try:
            definition, stripped = self._clean_definition(value, workflow_id)
            definition = self._topology_refs(definition)
            validate_definition_eligibility(definition)
        except (ValueError, TypeError, KeyError) as error:
            from ..common.log_redaction import redact_sensitive_text

            raise WorkflowTemplateError('WORKFLOW_TEMPLATE_DEFINITION_INVALID',
                field_path=getattr(error, 'field', '$.steps'), details={
                    'validation_exception_type': type(error).__name__,
                    'validation_reason': redact_sensitive_text(str(error))[:256]}) from error
        proof = issue_package_workflow_source(self.owner_home, definition, dict(content.source_ref))
        saved = store.save_workflow(definition, expected_revision=expected_revision, package_template_source=proof)
        from ..capability.method_usage import record_template_selection
        record_template_selection(self, saved, dict(content.source_ref), chars=len(content.data.decode("utf-8")))
        return _plain(saved) | {'stripped_metadata_keys': stripped}

    # LLM: W1历史payload使用与原Store相同的平铺格式，不保存工具展示字段。
    # 函数用途: 把工作流定义转为历史快照格式。
    @staticmethod
    def _flat_definition(definition):
        value = definition.to_dict()
        return {**value['descriptor'], **{key: item for key, item in value.items() if key != 'descriptor'}}

    # LLM: 历史字段通过同一严格codec恢复，描述符与步骤字段不相互混入。
    # 函数用途: 从W1快照恢复完整工作流。
    @staticmethod
    def _from_flat(payload):
        names = {item.name for item in fields(AssetDescriptor)} | {'schema_version'}
        return WorkflowDefinition.from_any({'descriptor': {key: value for key, value in payload.items() if key in names},
            **{key: value for key, value in payload.items() if key not in names}})

    # LLM: 影响报告只读描述符与历史，不执行或升级监控；缺失W8字段不会报错。
    # 函数用途: 报告目标版本的依赖、监控、组合及IO变更。
    def _impact(self, params):
        workflow_id = params['workflow_id']
        current = self._store().get_workflow(workflow_id)
        if current is None:
            raise AssetActionError('ASSET_VERSION_NOT_FOUND')
        _, target, _, _ = load_snapshot(self.owner_home, 'workflow', workflow_id, params.get('to_version'))
        compositions = []
        for definition in self._store().list_workflows():
            metadata = definition.descriptor.metadata
            composition = metadata.get('composition')
            if metadata.get('hidden') is not True or not isinstance(composition, dict):
                continue
            if composition.get('base_workflow_id') != workflow_id:
                continue
            ids = composition.get('appended_step_ids')
            compositions.append({'workflow_id': definition.descriptor.id,
                'appended_step_ids': [item for item in ids if isinstance(item, str)] if isinstance(ids, list) else []})
        return {'dependents': dependents(self.owner_home, 'workflow', workflow_id, **self._skill_options()),
                'monitors': bound_monitors(self.owner_home, workflow_id), 'compositions': compositions,
                'io_contract_changes': field_changes(current.descriptor.to_dict()['io_contract'], target.get('io_contract', {}))}

    # LLM: 查询固定活动状态的有界页，不因最新历史挤占页面而漏掉旧运行；不实例化Engine或Agent。
    # 函数用途: 返回当前步骤、版本、监控来源和可选Batch进度。
    def _status(self, params):
        from ..workflows.run_store import WorkflowRunStore

        runs = self.engine.store if self.engine is not None else WorkflowRunStore(self.owner_home)
        limit = params.get('limit', 50)
        workflow_id = params.get('workflow_id')
        page = runs.status_page(workflow_id, statuses=('running', 'queued', 'paused_for_resume'),
                                limit=limit, after=params.get('status_cursor'))
        result = []
        for data in page['runs']:
            context = data.get('trigger_context')
            context = context if isinstance(context, dict) else {}
            trigger = data.get('trigger_kind', context.get('trigger_kind', 'manual'))
            if params.get('include_monitors', True) is False and trigger == 'monitor':
                continue
            steps = data.get('steps')
            step = next((item for item in steps if isinstance(item, dict) and item.get('status') == 'running'), None) if isinstance(steps, list) else None
            if step is None and isinstance(steps, list):
                step = next((item for item in steps if isinstance(item, dict) and item.get('status') in ('pending', 'paused_for_resume')), None)
            started = data.get('started_at')
            epoch = started if type(started) in (int, float) else None
            if isinstance(started, str):
                try:
                    instant = datetime.fromisoformat(started.replace('Z', '+00:00'))
                    epoch = instant.replace(tzinfo=timezone.utc).timestamp() if instant.tzinfo is None else instant.timestamp()
                except ValueError:
                    pass
            row = {'workflow_run_id': data['workflow_run_id'], 'workflow_id': data['workflow_id'],
                   'trigger_kind': trigger, 'current_step': step.get('step_id') if step else None,
                   'started_at': started, 'duration': max(0, time.time() - epoch) if epoch is not None else None}
            if type(data.get('definition_version')) is int:
                row['definition_version'] = data['definition_version']
            summary = step.get('batches_summary') if step else None
            if isinstance(summary, dict) and type(summary.get('total')) is int and summary['total'] > 0:
                completed = summary.get('completed') if type(summary.get('completed')) is int else 0
                row['batch_progress'] = f"Batch {min(completed + 1, summary['total'])}/{summary['total']}"
            result.append(row)
        if page['coverage'] == 'partial':
            page['next_action'] = '待原索引恢复后重查；需继续浏览已知记录时，原样传入 next_cursor。'
        return {**page, 'runs': result, 'limit': limit}

    # LLM: 数据源只读当前授权脚本；监控引用来自只读列表，不启动调度或改共享AssetRefs。
    # 函数用途: 保存时补齐画布关联的数据源和监控编号。
    def _topology_refs(self, definition):
        from ..assets.script_store import ScriptStore
        scripts = ScriptStore(self.owner_home, workspace_root=self._skill_options()['workspace_root'])
        bindings = {}
        for step in definition.steps:
            if step.script_id and step.script_id not in bindings:
                record = scripts.get_script(step.script_id)
                if record is not None:
                    bindings[step.script_id] = tuple(source['source_id'] for source in record.get('data_sources', ()))
        if callable(self.schedule_ids_provider):
            schedules = self.schedule_ids_provider(definition.descriptor.id)
        else:
            from ..assets.monitor_adapter import _jobs
            schedules = tuple(job['job_id'] for job in _jobs(self.owner_home)
                if job.get('status') != 'deleted' and (job.get('execution_target') or {}).get('kind') == 'workflow'
                and job['execution_target'].get('asset_id') == definition.descriptor.id)
        return with_workflow_step_refs(definition, script_datasources=bindings or None, schedule_ids=schedules)

    # LLM: 只读定义与已授权Skill，不执行脚本/模型、不创建run账本；每项正文经脱敏后最多200字。
    # 函数用途: 显式预览分析步骤，区别于需要真实分析器的run/resume。
    def _preview(self, definition, inputs):
        definition = WorkflowDefinition.from_any(definition)
        options = self._skill_options()
        steps = []
        for step in definition.steps:
            if step.mode in ('llm_skill_analysis', 'hybrid'):
                resolved = _resolve_owner_skills(self.owner_home, step, inputs, **options)
                steps.append(_analysis_summary(step, resolved, inputs, owner_home=self.owner_home, **options))
        return {'status': 'previewed', 'llm_involved': False, 'steps': steps,
                'skill_summaries': [summary for step in steps for summary in step['skill_summaries']]}
