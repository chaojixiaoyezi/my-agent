# LLM: 所有步骤mode只由WORKFLOW_STEP_MODES校验；存储支持调试别名/控制节点，不授正式DAG新执行权。
# 模块用途: 分层保存工作流、节点配置、Skill绑定和摘要，保留原scope/CAS及执行权限边界。
from __future__ import annotations

import hashlib
import json
import math
import time
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace

from ..common.nofollow_fs import _supports_dir_fd, read_bytes_beneath
from ..plugin_host.errors import HostAPIError
from . import (
    MAX_ASSET_BYTES,
    _AssetStore,
    canonical_skill_name,
    next_asset_revision,
    positive_timeout,
    safe_asset_id,
    valid_skill_reference,
)
from .descriptor import (
    WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY,
    AssetDescriptor,
    _Record,
    workflow_output_contract_version,
)
from .descriptor import execution_definition_ref as _asset_execution_definition_ref
from .workflow_package_template import (
    PackageWorkflowSource,
    WorkflowTemplateError,
)

WORKFLOW_STEP_MODES = ("deterministic_script", "llm_skill_analysis", "hybrid",
                       "http_request", "script_transform", "condition", "tool_call", "llm_prompt", "subworkflow",
                       "condition_branch", "approval_wait", "notification", "script", "agent_task")
WORKFLOW_ON_ERROR_POLICIES = ("escalate_to_agent", "fail", "skip")
BUSINESS_WORKFLOW_METADATA = 'business_workflow'


# LLM: 只用于 run_command 的 tool_call 步骤；没写时只认 0，与原工具成败一致；0 总是成功。
# 函数用途: 校验并返回按成功记录的命令退出码（1–16 个 0–255 的整数），供保存校验和步骤执行共用。
def run_command_ok_exit_codes(tool_spec) -> frozenset[int]:
    if not isinstance(tool_spec, Mapping) or 'ok_exit_codes' not in tool_spec:
        return frozenset({0})
    if str(tool_spec.get('tool_name') or '').strip() != 'run_command':
        raise ValueError('tool_spec.ok_exit_codes 只用于 run_command')
    codes = tool_spec['ok_exit_codes']
    if (not isinstance(codes, (list, tuple)) or not 1 <= len(codes) <= 16
            or any(type(code) is not int or not 0 <= code <= 255 for code in codes)):
        raise ValueError('tool_spec.ok_exit_codes 必须是 1–16 个 0–255 的整数')
    return frozenset({0, *codes})


# LLM: 纯验证错误复用原宿主信封；not_started只表示本次拒绝，不否定旧运行的既有任务责任。
# 类用途: 为不支持的异步批处理提供稳定错误码和安全步骤定位。
class WorkflowForeachAgentTaskUnsupported(HostAPIError):
    # LLM: 只保存结构化step_id，不读取存储或修改原执行状态。
    # 函数用途: 构造提交或执行前的资格拒绝。
    def __init__(self, step_id):
        super().__init__('WORKFLOW_FOREACH_AGENT_TASK_UNSUPPORTED', message='agent_task暂不支持foreach批处理')
        self.error_code = self.code
        self.details = {'step_id': step_id, 'mode': 'agent_task'}


# LLM: 锁内、写入前确定的冲突；保留原 ValueError 类型与文案，只另带机器码供业务边界给出 not_started。
# 类用途: 业务操作的幂等/版本冲突。
class WorkflowOperationConflict(ValueError):
    def __init__(self, code, message=None):
        super().__init__(message or code)
        self.error_code = self.code = code


# LLM: 规范化工作流引用；支持 workflow:<id> 与裸 <id>，确保统一安全寻址 (BIZ-005)。
# 函数用途: 剥离可选的 workflow: 前缀，返回标准化工作流资产 ID。
def normalize_workflow_asset_id(ref: str) -> str:
    if not isinstance(ref, str):
        return ref
    ref = ref.strip()
    if ref.startswith("workflow:"):
        return ref[len("workflow:"):].strip()
    return ref


# LLM: 只检查当前步骤的模式组合，不改变共享codec，历史定义及取消/对账身份仍可解码。
# 函数用途: 在写入或执行前拒绝尚无异步完成语义的批节点。
def validate_step_eligibility(step):
    spec = step.to_dict() if isinstance(step, WorkflowStepSpec) else step
    if spec.get('mode') == 'agent_task' and spec.get('foreach') is not None:
        try:
            from ..workflows import batching
            if getattr(batching, 'SUPPORTS_FOREACH_AGENT_TASK', False):
                return
        except ImportError:
            pass
        raise WorkflowForeachAgentTaskUnsupported(spec['step_id'])
    if spec.get('foreach') is not None:
        from ..workflows.batching import validate_foreach

        validate_foreach(spec['foreach'])


# LLM: 遍历仅限本次冻结定义，不查任务历史，不写状态；控制操作不调用新内容资格门。
# 函数用途: 为定义写入口与引擎提供同一套有界准入校验。
def validate_definition_eligibility(definition):
    steps = definition.steps if isinstance(definition, WorkflowDefinition) else definition['steps']
    for step in steps:
        validate_step_eligibility(step)


# LLM: 只在工作流本地投影排除画布展示字段；不修改共享描述符，不改变任何执行字段或旧hash。
# 函数用途: 计算不受节点说明、坐标及展示连线影响的冻结执行身份。
def execution_definition_ref(value, *, kind=None):
    projected = dict(value)
    projected['steps'] = [{key: item for key, item in step.items()
                          if key not in ('description', 'ui_position', 'next_step_ids')}
                         for step in value.get('steps', ())]
    return _asset_execution_definition_ref(projected, kind=kind)


# LLM: 逻辑身份沿执行引用（已排除步骤展示字段）；启停开关和 owner 归属不算逻辑，供描述 R2 判定。
# 函数用途: 计算工作流定义字典（to_dict 形状）的逻辑身份。
def _logic_ref(value):
    descriptor = {**value['descriptor'], 'enabled': True, 'owner_id': ''}
    return execution_definition_ref({**value, 'descriptor': descriptor, 'enabled': True})


def workflow_content_changed(definition, previous):
    """内容计时忽略启停门；执行指纹本身仍保留 enabled，继续约束冻结和恢复。"""
    content = replace(definition, enabled=previous.enabled,
        descriptor=replace(definition.descriptor, enabled=previous.descriptor.enabled))
    return (content.execution_definition_ref != previous.execution_definition_ref
            or definition.body_markdown != previous.body_markdown
            or definition.descriptor.name != previous.descriptor.name)


def register_workflow_output_contract(definition, previous=None):
    """只在正式登记/正文修订调用；输入不能降级已发表或本次显式必填的合同。"""
    metadata = dict(definition.descriptor.metadata)
    metadata.pop(WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY, None)
    if (definition.descriptor.io_contract.outputs
            or previous is not None and workflow_output_contract_version(previous.descriptor.metadata) == 2):
        metadata[WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY] = 2
    return replace(definition, descriptor=replace(definition.descriptor, metadata=metadata))


# LLM: 旧模式及调试别名/控制节点共用原值对象；config仅有限JSON，不承载回调、审批或执行授权。
# 类用途: 定义一步的模式、脚本、配置、结构化条件及预算，不在保存时执行节点。
@dataclass(frozen=True)
class WorkflowStepSpec(_Record):
    step_id: str
    name: str
    mode: str
    script_id: str = ""
    skill_ids: tuple[str, ...] = ()
    skill_tags: tuple[str, ...] = ()
    condition: str | dict[str, object] = ""
    on_error: str = "escalate_to_agent"
    inputs_map: dict[str, object] = field(default_factory=dict)
    timeout_seconds: float = 120
    config: dict[str, object] = field(default_factory=dict)
    description: str = field(default='', kw_only=True)
    next_step_ids: tuple[str, ...] = field(default=(), kw_only=True)
    ui_position: dict[str, float] = field(default_factory=dict, kw_only=True)
    foreach: dict | None = field(default=None, kw_only=True)
    retry_policy: dict[str, object] | None = field(default=None, kw_only=True)
    depends_on: tuple[str, ...] = field(default=(), kw_only=True)
    tool_spec: dict[str, object] | None = field(default=None, kw_only=True)
    subworkflow_ref: str = field(default="", kw_only=True)
    notification_spec: dict[str, object] | None = field(default=None, kw_only=True)
    profile: str | None = field(default=None, kw_only=True)

    # LLM: 资产层唯一校验步骤；Skill引用允许来源前缀，脚本目录ID仍严格，模式/策略/超时不静默修正。
    # 函数用途: 在构造或JSON恢复时拒绝非法工作流步骤。
    def __post_init__(self):
        if self.profile is not None:
            from ..workflows.analysis_isolation import READ_ONLY_AGENT_TASK_PROFILE

            if self.mode != 'agent_task' or self.profile != READ_ONLY_AGENT_TASK_PROFILE:
                raise ValueError("profile 仅支持 agent_task 的 read_only 取值")
        if self.foreach is not None:
            from ..workflows.batching import validate_foreach
            validate_foreach(self.foreach)
        if isinstance(self.condition, dict) and 'op' in self.condition:
            # WF-04：类型化条件在保存/恢复时严格校验（含正则安全子集）；旧 equals 形状保持原行为。
            from ..workflows.conditions import validate_condition
            validate_condition(self.condition)
        if (not isinstance(self.ui_position, dict) or set(self.ui_position) - {'x', 'y'}
                or any(type(number) not in (int, float) or not math.isfinite(number)
                       for number in self.ui_position.values())):
            raise ValueError('画布坐标只接受有限x/y数值')
        if self.retry_policy is not None:
            if not isinstance(self.retry_policy, dict):
                raise ValueError("retry_policy 必须是字典")
            if 'max_attempts' in self.retry_policy:
                max_att = self.retry_policy['max_attempts']
                if not isinstance(max_att, int) or isinstance(max_att, bool) or max_att < 1:
                    raise ValueError("retry_policy.max_attempts 必须为 >= 1 的整数")
            if 'delay_seconds' in self.retry_policy:
                delay = self.retry_policy['delay_seconds']
                if not isinstance(delay, (int, float)) or isinstance(delay, bool) or delay < 0 or not math.isfinite(delay):
                    raise ValueError("retry_policy.delay_seconds 必须为 >= 0 的有限数值")
            if 'backoff_factor' in self.retry_policy:
                backoff = self.retry_policy['backoff_factor']
                if not isinstance(backoff, (int, float)) or isinstance(backoff, bool) or backoff < 1.0 or not math.isfinite(backoff):
                    raise ValueError("retry_policy.backoff_factor 必须为 >= 1.0 的有限数值")
            if 'retryable_codes' in self.retry_policy:
                codes = self.retry_policy['retryable_codes']
                if not isinstance(codes, (list, tuple)) or any(not isinstance(c, str) for c in codes):
                    raise ValueError("retry_policy.retryable_codes 必须是字符串序列")
        if self.tool_spec is not None and not isinstance(self.tool_spec, dict):
            raise ValueError("tool_spec 必须是字典")
        run_command_ok_exit_codes(self.tool_spec)
        if self.notification_spec is not None and not isinstance(self.notification_spec, dict):
            raise ValueError("notification_spec 必须是字典")
        super().__post_init__()
        if self.mode not in WORKFLOW_STEP_MODES:
            raise ValueError("未知工作流步骤mode")
        if self.on_error not in WORKFLOW_ON_ERROR_POLICIES:
            raise ValueError(f"Unsupported on_error policy: {self.on_error}")
        positive_timeout(self.timeout_seconds)
        for skill_id in self.skill_ids:
            valid_skill_reference(skill_id)
        if self.script_id:
            safe_asset_id(self.script_id)
        for step_id in self.next_step_ids:
            safe_asset_id(step_id)
        for dep_id in self.depends_on:
            safe_asset_id(dep_id)
        if self.step_id in self.depends_on:
            raise ValueError(f"工作流步骤 {self.step_id} 不能依赖自身")
        if self.subworkflow_ref:
            if not isinstance(self.subworkflow_ref, str):
                raise ValueError("subworkflow_ref 必须是字符串")
            safe_asset_id(normalize_workflow_asset_id(self.subworkflow_ref))

    # LLM: 默认画布字段不进入旧传输字节；非默认字段仍由严格值对象校验并脱敏复制。
    # 函数用途: 在兼容旧记录的同时输出节点说明、坐标和下一跳。
    def to_dict(self):
        value = super().to_dict()
        for key in ('description', 'next_step_ids', 'ui_position', 'depends_on'):
            if not value.get(key):
                value.pop(key, None)
        for key in ('foreach', 'retry_policy', 'tool_spec', 'notification_spec', 'profile'):
            if value.get(key) is None:
                value.pop(key, None)
        if not value.get('subworkflow_ref'):
            value.pop('subworkflow_ref', None)
        return value


# LLM: 定义是纯值对象，steps保持唯一；enabled与原descriptor同步，任一False均拒绝隐式复活，旧记录默认True。
# 类用途: 组合工作流描述符、步骤序列与可选Markdown说明。
@dataclass(frozen=True)
class WorkflowDefinition(_Record):
    _FIELD_PATH = 'definition'
    # 模型常把描述符字段和输入输出写到 definition 根上（E2E 被拒样本）。
    _FIELD_MOVES = {
        **dict.fromkeys(('inputs', 'outputs', 'io_contract', 'input', 'output', 'output_map'),
                        '工作流的输入输出写在 definition.descriptor.io_contract 里（inputs、outputs 都是字段名数组）'),
        **dict.fromkeys(('name', 'summary', 'tags', 'access_targets', 'data_sources', 'credential_refs', 'version'),
                        '这个字段属于 definition.descriptor，写到 descriptor 里'),
        'schema_version': 'schema_version 不用写；要写只能写在 definition.descriptor 里',
        'id': 'id 不用写，工作流 ID 用这次调用最外层的 workflow_id',
        'workflow_id': 'workflow_id 是这次调用最外层的参数（和 definition 同级），不写在 definition 里',
    }
    descriptor: AssetDescriptor
    steps: tuple[WorkflowStepSpec, ...]
    body_markdown: str = ""
    enabled: bool = True
    edges: tuple[dict, ...] = field(default=(), kw_only=True)
    schedule_ids: tuple[str, ...] = field(default=(), kw_only=True)
    datasource_ids: tuple[str, ...] = field(default=(), kw_only=True)

    # LLM: 严格类型后同步定义/描述符运行闸；显式set_enabled须同时替换两字段，不允许缺省True覆盖已禁用描述符。
    # 函数用途: 校验工作流定义，不读写Owner状态。
    def __post_init__(self):
        super().__post_init__()
        enabled = self.enabled and self.descriptor.enabled
        workflow_output_contract_version(self.descriptor.metadata)
        object.__setattr__(self, 'enabled', enabled)
        object.__setattr__(self, 'descriptor', replace(self.descriptor, enabled=enabled))
        if self.descriptor.kind != "workflow" or len({step.step_id for step in self.steps}) != len(self.steps):
            raise ValueError("工作流kind错误或step_id重复")
        ids = {step.step_id for step in self.steps}
        for step in self.steps:
            if set(step.next_step_ids) - ids:
                raise ValueError('画布下一跳引用未知步骤')
            if set(step.depends_on) - ids:
                raise ValueError(f"工作流步骤 {step.step_id} 依赖未知步骤: {set(step.depends_on) - ids}")
        graph = {step.step_id: step.depends_on for step in self.steps}
        visited = {}
        def _has_cycle(node):
            state = visited.get(node, 0)
            if state == 1:
                return True
            if state == 2:
                return False
            visited[node] = 1
            for dep in graph.get(node, ()):
                if _has_cycle(dep):
                    return True
            visited[node] = 2
            return False

        for step in self.steps:
            if step.step_id not in visited and _has_cycle(step.step_id):
                raise ValueError(f"工作流步骤依赖存在环路: {step.step_id}")
        for edge in self.edges:
            if (set(edge) - {'from_step_id', 'to_step_id', 'label'}
                    or not {'from_step_id', 'to_step_id'} <= set(edge)
                    or 'label' in edge and not isinstance(edge['label'], str)):
                raise ValueError('画布连线字段无效')
            for key in ('from_step_id', 'to_step_id'):
                safe_asset_id(edge[key])
                if edge[key] not in ids:
                    raise ValueError('画布连线引用未知步骤')
        for value in (*self.schedule_ids, *self.datasource_ids):
            safe_asset_id(value)
        from ..workflows.rework import validate_rework_policy
        validate_rework_policy({'descriptor': self.descriptor.to_dict(), 'steps': [step.to_dict() for step in self.steps]})

    # LLM: 嵌套descriptor保留自身schema_version；外层enabled与描述符值一致，不创建第二份运行状态。
    # 函数用途: 提供完整工作流的JSON传输结构。
    def to_dict(self):
        value = {"descriptor": self.descriptor.to_dict(), "steps": [step.to_dict() for step in self.steps],
                 "body_markdown": self.body_markdown, "enabled": self.enabled}
        # 存储内部幂等凭据不属于公开定义，不能污染调度器既有的整对象固定引用。
        value['descriptor']['metadata'].pop('_run_summary_spool', None)
        value['descriptor']['metadata'].pop('_run_summary_generation', None)
        for key in ('edges', 'schedule_ids', 'datasource_ids'):
            if getattr(self, key):
                value[key] = super().to_dict()[key]
        return value

    # LLM: 所有执行/工具入口共用严格from_dict，不另猜字段或模式；值对象也复制，阻止嵌套可变值污染。
    # 函数用途: 从原生JSON或已验证定义恢复同一工作流合同。
    @classmethod
    def from_any(cls, value):
        return cls.from_dict(value.to_dict() if isinstance(value, WorkflowDefinition) else value)

    # LLM: 每次从权威定义重新计算，统计及显示字段不能污染内容身份；不保存第二份可写版本。
    # 函数用途: 提供工作流的稳定执行引用。
    @property
    def execution_definition_ref(self):
        return execution_definition_ref(self.to_dict())


# LLM: steps保留来源精确引用，AssetRefs.skills只放规范裸名称；陈旧派生值不沿用且不授予权限。
# 函数用途: 保存前去重汇总脚本和Skill引用。
def with_workflow_step_refs(definition, *, script_datasources: Mapping[str, tuple[str, ...]] | None = None,
                            schedule_ids: tuple[str, ...] | None = None):
    scripts = tuple(dict.fromkeys(step.script_id for step in definition.steps if step.script_id))
    skills = tuple(dict.fromkeys(canonical_skill_name(skill) for step in definition.steps for skill in step.skill_ids))
    subworkflows = tuple(dict.fromkeys(normalize_workflow_asset_id(step.subworkflow_ref) for step in definition.steps if step.subworkflow_ref))
    workflows = tuple(dict.fromkeys((*definition.descriptor.refs.workflows, *subworkflows))) if subworkflows else definition.descriptor.refs.workflows
    refs = replace(definition.descriptor.refs, scripts=scripts, skills=skills, workflows=workflows)
    additions = {}
    if script_datasources is not None:
        additions['datasource_ids'] = tuple(dict.fromkeys(source for script_id in scripts
            for source in script_datasources.get(script_id, ())))
    if schedule_ids is not None:
        additions['schedule_ids'] = tuple(dict.fromkeys(schedule_ids))
    return replace(definition, descriptor=replace(definition.descriptor, refs=refs), **additions)


# LLM: 所有写共用根锁及集合锁，来源投影不授写权；WORKFLOW.md只是JSON正文的同步展示副本，不执行步骤。
# 类用途: 为工具、执行引擎与Broker提供工作流唯一存储入口。
class WorkflowStore(_AssetStore):
    # LLM: workspace只登记读取来源，构造时不创建.agent；extra仍只读且不执行任何工作流。
    # 函数用途: 绑定工作流Owner根、项目读取覆盖及全局只读候选。
    def __init__(self, owner_home, *, extra_roots=(), is_admin: bool = False, workspace_root=None):
        super().__init__(owner_home, "workflows", "workflow.json", extra_roots=extra_roots, is_admin=is_admin,
                         workspace_root=workspace_root)

    # LLM: 描述符经冻结值对象复制；全局作用域只加在返回投影，不持久化或改变步骤引用。
    # 函数用途: 标记只读全局工作流的来源。
    def _mark_global(self, definition):
        descriptor = definition.descriptor
        return replace(definition, descriptor=replace(descriptor, scope_layer='global', source_scope='builtin',
            workspace_root='', metadata={**descriptor.metadata, 'asset_scope': 'global'}))

    # LLM: 平铺资产Key经唯一from_any恢复；不吞掉损坏JSON或未知字段。
    # 函数用途: 锁内读取完整定义，缺失返回None。
    def _get(self, workflow_id):
        payload = self._read(workflow_id)
        if payload is None:
            return None
        return self._decode_definition(payload)

    # LLM: 锁内读与摘要无锁来源选择共用严格解码，展示字段不能丢给描述符或影响执行身份。
    # 函数用途: 从原平铺JSON恢复完整工作流定义。
    @staticmethod
    def _decode_definition(payload):
        values = dict(payload)
        steps, body = values.pop("steps"), values.pop("body_markdown", "")
        canvas = {key: values.pop(key) for key in ('edges', 'schedule_ids', 'datasource_ids') if key in values}
        return WorkflowDefinition.from_any({"descriptor": values, "steps": steps, "body_markdown": body, **canvas})

    # LLM: 更新不隐式创建记录；缺失由调用方处理，不回退到其它Owner。
    # 函数用途: 为挂载和摘要更新取得现有定义。
    def _required(self, workflow_id):
        definition = self._get(workflow_id)
        if definition is None:
            raise KeyError(workflow_id)
        return definition

    # LLM: 同锁提交refs/steps/正文后读回权威记录；提交后读失败按独立阶段抛出，不能报告未开始。
    # 函数用途: 写入已经校验的工作流，供多个写入口共用。
    def _save(self, definition):
        previous = self._get(definition.descriptor.id)
        if previous is not None:
            owner = previous.descriptor.owner_id
            if owner and definition.descriptor.owner_id and definition.descriptor.owner_id != owner:
                raise PermissionError('WORKFLOW_OWNER_MISMATCH')
            # 更新、回滚、绑定和完成计时共用此锁内写口；空旧凭据也不能被一次正文保存冒领。
            definition = replace(definition, descriptor=replace(definition.descriptor, owner_id=owner))
        metadata = dict(definition.descriptor.metadata)
        # 创建时的派生出处不是可编辑正文；所有写入口都沿锁内原记录保留它。
        if previous is not None and 'derived_from' in previous.descriptor.metadata:
            metadata['derived_from'] = previous.descriptor.metadata['derived_from']
        if previous is None:
            metadata['_run_summary_generation'] = uuid.uuid4().hex
        elif '_run_summary_generation' in previous.descriptor.metadata:
            metadata['_run_summary_generation'] = previous.descriptor.metadata['_run_summary_generation']
        else:
            metadata.pop('_run_summary_generation', None)
        # 描述块不进 metadata，只由描述作用域写旁路文件；R2 在锁内对照旧定义判定，旁路文件在定义落盘前提交。
        from .description_scope import merge_description
        metadata, write_description = merge_description(
            self.owner_home, 'workflow', definition.descriptor.id, metadata, created=previous is None,
            logic_changed=lambda: _logic_ref(definition.to_dict()) != _logic_ref(previous.to_dict()),
            owner_id=definition.descriptor.owner_id)
        definition = replace(definition, descriptor=replace(definition.descriptor, metadata=metadata))
        definition = with_workflow_step_refs(definition)
        business = definition.descriptor.metadata.get(BUSINESS_WORKFLOW_METADATA)
        if business is not None:
            from ..workflows.orphan_maintenance import update_due_index
            if previous is not None:
                old_state = previous.descriptor.metadata.get(BUSINESS_WORKFLOW_METADATA, {})
                if (business.get('last_content_edit_at') == old_state.get('last_content_edit_at')
                        and workflow_content_changed(definition, previous)):
                    business = json.loads(json.dumps(business))
                    business['last_content_edit_at'] = time.time()
                    if business['scope']['scope_mode'] == 'unassigned':
                        business['orphan_since'] = business['last_content_edit_at']
                    definition = replace(definition, descriptor=replace(definition.descriptor,
                        metadata={**definition.descriptor.metadata, BUSINESS_WORKFLOW_METADATA: business}))
            update_due_index(self, definition)
        payload = definition.descriptor.to_dict() | {"steps": [step.to_dict() for step in definition.steps],
                                                    "body_markdown": definition.body_markdown}
        payload.update({key: value for key, value in definition.to_dict().items()
                        if key in ('edges', 'schedule_ids', 'datasource_ids')})
        from ..workflows.reference_index import mark_pending, publish_committed
        if write_description is not None:
            write_description()
        mark_pending(self, definition.descriptor.id)
        self._write(payload, {"WORKFLOW.md": definition.body_markdown or None})
        saved = self._readback_after_commit(definition.descriptor.id)
        publish_committed(self, definition.descriptor.id, saved)
        if business is not None:
            update_due_index(self, saved, committed=True)
        return saved

    # LLM: 输入共用严格from_any，显式scope选写根；锁内CAS及宿主归属保护，普通metadata不能认领或撤销隐藏组合。
    # 函数用途: 创建或替换Owner/项目工作流，汇总引用并返回递增revision。
    def save_workflow(self, definition, *, target_scope='owner', expected_revision=None, package_template_source=None):
        definition = WorkflowDefinition.from_any(definition)
        target = self._target_store(target_scope)
        if package_template_source is not None:
            if target_scope != 'owner' or type(package_template_source) is not PackageWorkflowSource:
                raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_HOST_ONLY')
            package_template_source.require(self.owner_home, definition)
        with target._locked():
            old = target._get(definition.descriptor.id)
            if package_template_source is not None and old is not None:
                raise WorkflowTemplateError('WORKFLOW_TEMPLATE_TARGET_EXISTS',
                    next_action='目标Owner工作流已存在，未覆盖；选择独立的新workflow_id后重新派生。')
            derived = definition.descriptor.metadata.get('derived_from')
            if isinstance(derived, dict) and package_template_source is None and (
                    old is None or old.descriptor.metadata.get('derived_from') != derived):
                raise WorkflowTemplateError('WORKFLOW_TEMPLATE_SOURCE_HOST_ONLY')
            if package_template_source is not None:
                definition = replace(definition, descriptor=replace(definition.descriptor, metadata={
                    **definition.descriptor.metadata, 'derived_from': package_template_source.provenance()}))
            next_asset_revision(old.descriptor.to_dict() if old else None, expected_revision)
            validate_definition_eligibility(definition)
            definition = register_workflow_output_contract(definition, old)
            # 普通正文编辑不能借 metadata 改宿主范围、治理或操作回执。
            metadata = dict(definition.descriptor.metadata)
            for key in ('hidden', 'composition'):
                metadata.pop(key, None)
                if old and key in old.descriptor.metadata:
                    metadata[key] = old.descriptor.metadata[key]
            if old and 'composition' in old.descriptor.metadata:
                metadata.pop('base_workflow_pin', None)
                if 'base_workflow_pin' in old.descriptor.metadata:
                    metadata['base_workflow_pin'] = old.descriptor.metadata['base_workflow_pin']
            if old and '_run_summary_spool' in old.descriptor.metadata:
                metadata['_run_summary_spool'] = old.descriptor.metadata['_run_summary_spool']
                if definition.descriptor.runtime_summary == type(old.descriptor.runtime_summary)():
                    definition = replace(definition, descriptor=replace(definition.descriptor,
                        runtime_summary=old.descriptor.runtime_summary))
            metadata.pop(BUSINESS_WORKFLOW_METADATA, None)
            if old and BUSINESS_WORKFLOW_METADATA in old.descriptor.metadata:
                state = json.loads(json.dumps(old.descriptor.metadata[BUSINESS_WORKFLOW_METADATA]))
                if workflow_content_changed(definition, old):
                    state['last_content_edit_at'] = time.time()
                    if state['scope']['scope_mode'] == 'unassigned':
                        state['orphan_since'] = state['last_content_edit_at']
                metadata[BUSINESS_WORKFLOW_METADATA] = state
            definition = replace(definition, descriptor=replace(definition.descriptor, metadata=metadata))
            return target._save(definition)

    def apply_business_operation(self, workflow_id, *, action, intent, idempotency_key,
                                 expected_revision, revision_target, transform):
        """宿主领域命令复用原资产事务；范围、正文和重放回执在同一 canonical JSON。"""
        safe_asset_id(workflow_id)
        if not isinstance(idempotency_key, str) or not 0 < len(idempotency_key.encode('utf-8')) <= 256:
            raise ValueError('IDEMPOTENCY_KEY_REQUIRED')
        identity = hashlib.sha256(idempotency_key.encode('utf-8')).hexdigest()
        raw = json.dumps({'action': action, 'intent': intent, 'expected_revision': expected_revision},
                         sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        fingerprint = hashlib.sha256(raw.encode('utf-8')).hexdigest()
        with self._locked():
            previous = self._get(workflow_id)
            state = (previous.descriptor.metadata.get(BUSINESS_WORKFLOW_METADATA, {}) if previous else {})
            operations = dict(state.get('operations', {}))
            if receipt := operations.get(identity):
                if receipt['fingerprint'] != fingerprint:
                    raise WorkflowOperationConflict('IDEMPOTENCY_CONFLICT')
                return json.loads(json.dumps(receipt['result']))
            if revision_target is not None:
                if previous is None:
                    raise KeyError(workflow_id)
                actual = (state.get('scope', {}).get('scope_revision', 0) if revision_target == 'scope'
                          else previous.descriptor.revision)
                if type(expected_revision) is not int or expected_revision != actual:
                    raise WorkflowOperationConflict(
                        'REVISION_CONFLICT', f'REVISION_CONFLICT: expected={expected_revision}, actual={actual}')
            updated, result = transform(previous)
            if action in ('workflows.create', 'workflows.update'):
                validate_definition_eligibility(updated)
            next_revision = next_asset_revision(previous.descriptor.to_dict() if previous else None)
            # transform 用下个正式 revision 形成回执；读回 ACK 失败仍沿同键重放，不重复正文写。
            result = json.loads(json.dumps(result, allow_nan=False))
            state = json.loads(json.dumps(updated.descriptor.metadata[BUSINESS_WORKFLOW_METADATA]))
            operations[identity] = {'fingerprint': fingerprint, 'result': result, 'revision': next_revision}
            state['operations'] = operations
            updated = replace(updated, descriptor=replace(updated.descriptor,
                metadata={**updated.descriptor.metadata, BUSINESS_WORKFLOW_METADATA: state}))
            self._save(updated)
            return result

    def register_run_locked(self, workflow_id, callback, *, guard=None):
        """在资产锁内重读工作流当前状态与范围并完成首个运行登记，返回前立即释放资产锁。"""
        from . import asset_root_lock_held

        norm_id = normalize_workflow_asset_id(workflow_id)
        safe_asset_id(norm_id)
        scope = nullcontext() if asset_root_lock_held(self.owner_home) else self._locked()
        with scope:
            current = self._get(norm_id)
            if callable(guard):
                guard(current)
            return callback(current)

    # LLM: 项目冷读只用readonly视图，坏记录不回退；返回值不能决定后续更新写根。
    # 函数用途: 依项目、Owner、全局优先级读取工作流定义。
    # LLM: 规范化ID以支持workflow:前缀寻址；工作区覆盖优先，读回完整定义或全局候选 (BIZ-005)。
    # 函数用途: 读取指定工作流定义，支持 workflow:<id> 与裸 <id>。
    def get_workflow(self, workflow_id):
        workflow_id = normalize_workflow_asset_id(workflow_id)
        safe_asset_id(workflow_id)
        if self.workspace_root is not None:
            return self._summary_projection(next(iter(self._overlay_definitions(workflow_id)), None))
        with self._locked():
            definition = self._get(workflow_id)
        return self._summary_projection(definition if definition is not None else self._global_get(workflow_id))

    # LLM: 有workspace复用只读覆盖入口，不创建.agent；同ID只读取首个实际来源，单条损坏按项隔离。
    # 函数用途: 合并项目、Owner及全局工作流，按ID稳定返回定义。
    def list_workflows(self, *, errors=None):
        if self.workspace_root is not None:
            return self._overlay_definitions(errors=errors)
        failed_ids = set()
        with self._locked():
            records = self._local_records(errors=errors, failed_ids=failed_ids)
        return self._merge_globals(records, errors=errors, failed_ids=failed_ids)

    # LLM: 先验证权威定义再受控删除；不跟随目录或文件链接。
    # 函数用途: 删除单个工作流目录，缺失返回False。
    def delete_workflow(self, workflow_id):
        safe_asset_id(workflow_id)
        with self._locked():
            definition = self._get(workflow_id)
            if definition is None:
                return False
            if BUSINESS_WORKFLOW_METADATA in definition.descriptor.metadata:
                raise PermissionError('WORKFLOW_BUSINESS_RECYCLE_REQUIRED')
            return self._delete(workflow_id)

    def _delete(self, workflow_id):
        from ..workflows.reference_index import mark_pending, publish_committed

        mark_pending(self, workflow_id)
        deleted = super()._delete(workflow_id)
        publish_committed(self, workflow_id, None)
        if deleted:
            from .description_scope import remove_description_block
            # 同锁内尽力清掉描述旁路文件；定义已删，清理失败不改删除结果，同 ID 重建时 merge_description 会把残留当过期处理。
            try:
                remove_description_block(self.owner_home, 'workflow', workflow_id)
            except (OSError, ValueError):
                pass
        return deleted

    # LLM: 仅本Owner原根锁/集合锁内改变运行闸；两层enabled同步，不修改步骤、凭据或运行快照。
    # 函数用途: 显式开启或停用已存在工作流，返回正式存储读回值。
    def set_enabled(self, workflow_id: str, enabled: bool) -> WorkflowDefinition:
        if type(enabled) is not bool:
            raise ValueError('enabled必须是布尔值')
        with self._locked():
            definition = self._required(workflow_id)
            return self._save(replace(definition, enabled=enabled,
                descriptor=replace(definition.descriptor, enabled=enabled)))

    # LLM: attach/detach同用锁内命令，模式检查不可只留在工具wrapper；精确引用不去前缀。
    # 函数用途: 动态给现有工作流步骤挂载一个Skill。
    def attach_skill_to_step(self, workflow_id, step_id, skill_id):
        return self._change_skill_binding(workflow_id, step_id, skill_id, remove=False)

    # LLM: 与attach共享原子读改写，不在工具层重建定义或覆盖其它步骤。
    # 函数用途: 从指定分析或混合步骤解绑一个精确Skill引用。
    def detach_skill_from_step(self, workflow_id, step_id, skill_id):
        return self._change_skill_binding(workflow_id, step_id, skill_id, remove=True)

    # LLM: 在原根/集合锁内查模式、只替目标步重算refs；完全相同的绑定不写盘或推进revision，不接受裸路径。
    # 函数用途: 幂等执行Skill挂载或解绑，避免两个存储权威和丢更新。
    def _change_skill_binding(self, workflow_id, step_id, skill_id, *, remove):
        valid_skill_reference(skill_id)
        safe_asset_id(step_id)
        with self._locked():
            definition = self._required(workflow_id)
            target = next((step for step in definition.steps if step.step_id == step_id), None)
            if target is None:
                raise KeyError(step_id)
            if target.mode not in ("llm_skill_analysis", "hybrid"):
                raise ValueError("目标必须是现有分析或混合步骤")
            skills = (tuple(value for value in target.skill_ids if value != skill_id) if remove
                      else tuple(dict.fromkeys((*target.skill_ids, skill_id))))
            if skills == target.skill_ids:
                return definition
            steps = tuple(replace(step, skill_ids=skills)
                          if step.step_id == step_id else step for step in definition.steps)
            return self._save(register_workflow_output_contract(replace(definition, steps=steps), definition))

    # LLM: 覆盖读取复用原来源顺序、批量检查和只读锁，不经会丢画布字段的描述符清单投影；高优先级坏项同样遮蔽低层。
    # 函数用途: 在不改共享overlay格式的前提下返回完整工作流值对象。
    def _overlay_definitions(self, requested=None, *, errors=None):
        from .workspace_assets import WorkspaceAssetOverlay, _read_lock, _store_view
        overlay = WorkspaceAssetOverlay(self.workspace_root, owner_home=self.owner_home, builtin_roots=self._global_roots)
        found = {}
        claimed = set()
        for root, layer in overlay._layers():
            with _read_lock(root, ('.asset-batch.lock',)):
                overlay._check_batch(root)
                view = _store_view(root, 'workflow')
                with view._locked():
                    if requested:
                        values = {requested: view._get(requested)}
                    else:
                        layer_errors = [] if errors is not None else None
                        layer_failed = set()
                        values = view._local_records(claimed, errors=layer_errors, failed_ids=layer_failed)
                        if errors is not None and layer_errors:
                            errors.extend({**item, 'source': layer} for item in layer_errors)
                        claimed.update(layer_failed)
                    for identifier, value in values.items():
                        if value is not None and identifier not in claimed:
                            found[identifier] = replace(value, descriptor=replace(value.descriptor,
                                scope_layer='global' if layer == 'builtin' else layer, source_scope=layer,
                                workspace_root=str(self.workspace_root) if layer == 'workspace' else ''))
                            claimed.add(identifier)
            if requested and found:
                break
        return [found[key] for key in sorted(found)]

    # LLM: 只为摘要选择来源，无锁快照不能供执行；实际fold仍须锁内重读权威定义。
    # 函数用途: 不取资产根锁读取工作流原子元数据。
    def _summary_snapshot(self, workflow_id):
        try:
            raw = read_bytes_beneath(self.owner_home, (self.collection, workflow_id, self.filename),
                                     max_bytes=MAX_ASSET_BYTES, snapshot_retries=2 if _supports_dir_fd() else 0)
        except FileNotFoundError:
            return None
        if raw is None:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get('id') != workflow_id:
            raise ValueError('资产元数据ID与目录不匹配')
        return self._decode_definition(data)

    # LLM: 公开读直取一个聚合，不遍历运行历史、不ACK、不把私有迁移凭据当定义内容。
    # 函数用途: 兼容执行后立即读取最新事务摘要的旧调用方。
    def _summary_projection(self, definition):
        if definition is None or definition.descriptor.scope_layer != 'owner':
            return definition
        from ..workflows.run_summary_spool import project
        descriptor = definition.descriptor
        summary = project(self.owner_home, 'workflow', descriptor.id, descriptor.runtime_summary, descriptor.metadata)
        return replace(definition, descriptor=replace(descriptor, runtime_summary=summary))

    # LLM: 项目/全局命中绝不向同名Owner资产追加，不把来源选择变成事务恢复。
    # 函数用途: 返回摘要目标快照及其是否允许在Owner落盘。
    def _summary_source(self, workflow_id):
        safe_asset_id(workflow_id)
        if self.workspace_root is not None:
            from . import workspace_asset_home
            selected = self._global_view(workspace_asset_home(self.workspace_root))._summary_snapshot(workflow_id)
            if selected is not None:
                return selected, False
        selected = self._summary_snapshot(workflow_id)
        if selected is not None:
            return selected, not self._read_only
        for root in self._global_roots:
            selected = self._global_view(root)._summary_snapshot(workflow_id)
            if selected is not None:
                return self._mark_global(selected), False
        raise KeyError(workflow_id)

    # LLM: 非阻塞事务不取资产根锁；摘要不影响执行事实，run_id用于持久幂等。
    # 函数用途: 提交本Owner工作流摘要，可同步保存固定大小定义快照。
    def record_run_summary(self, workflow_id, status, duration_ms, run_at=None, *, last_error='', blocking=True, run_id=''):
        from ..workflows import run_summary_spool
        if type(blocking) is not bool:
            raise ValueError('blocking必须是布尔值')
        selected, writable = self._summary_source(workflow_id)
        if not writable:
            return selected
        run_summary_spool.record(self.owner_home, 'workflow', workflow_id,
            dict(run_id=run_id, status=status, duration_ms=duration_ms, run_at=run_at, last_error=last_error),
            selected.descriptor.runtime_summary, selected.descriptor.metadata)
        return self.fold_run_summaries(workflow_id) if blocking else selected

    # LLM: SQLite同事务保存摘要和凭据，定义写回与ACK可重放，业务metadata仍沿原写口。
    # 函数用途: 显式迁移旧输入并保存一个工作流摘要快照，不写项目和全局来源。
    def fold_run_summaries(self, workflow_id):
        from ..workflows import run_summary_spool
        selected, writable = self._summary_source(workflow_id)
        if not writable:
            return selected
        with self._locked():
            definition = self._required(workflow_id)
            descriptor = definition.descriptor
            # LLM: 摘要与去重凭据同一资产事务发表，治理时间戳仍写回原业务metadata。
            # 函数用途: 提交本次合并结果，成功后才允许spool清理。
            def commit(summary, metadata):
                self._save(replace(definition, descriptor=replace(descriptor, runtime_summary=summary, metadata=metadata)))
            run_summary_spool.fold(self.owner_home, 'workflow', workflow_id, descriptor.runtime_summary, descriptor.metadata, commit)
            return self._readback_after_commit(workflow_id)

    def _record_completed_run(self, record, workflow_snapshot):
        """仅消费已发表的运行终态；锁内重读，只推进业务计时，不回写冻结正文或归属。"""
        from ..workflows.run_store import _concurrency_settled
        source = (workflow_snapshot or {}).get('descriptor', {})
        if (record.status not in ('succeeded', 'failed', 'cancelled')
                or not _concurrency_settled(record)
                or source.get('scope_layer', 'owner') != 'owner'
                or source.get('source_scope', 'owner') != 'owner'
                or source.get('owner_id') != record.owner_id
                or BUSINESS_WORKFLOW_METADATA not in source.get('metadata', {})
                or type(record.ended_at) not in (int, float)
                or not math.isfinite(record.ended_at) or record.ended_at <= 0):
            return
        with self._locked():
            current = self._get(record.workflow_id)
            if (current is None or current.descriptor.owner_id != record.owner_id
                    or BUSINESS_WORKFLOW_METADATA not in current.descriptor.metadata):
                return
            state = json.loads(json.dumps(current.descriptor.metadata[BUSINESS_WORKFLOW_METADATA]))
            previous = state.get('last_run_at')
            if previous is not None and previous >= record.ended_at:
                return
            state['last_run_at'] = record.ended_at
            if state['scope']['scope_mode'] == 'unassigned':
                state['orphan_since'] = max(state.get('orphan_since') or record.ended_at, record.ended_at)
            self._save(replace(current, descriptor=replace(current.descriptor,
                metadata={**current.descriptor.metadata, BUSINESS_WORKFLOW_METADATA: state})))
