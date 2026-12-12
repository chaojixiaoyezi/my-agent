# LLM: 所有步骤mode只由WORKFLOW_STEP_MODES校验；存储支持调试别名/控制节点，不授正式DAG新执行权。
# 模块用途: 分层保存工作流、节点配置、Skill绑定和摘要，保留原scope/CAS及执行权限边界。
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from ..plugin_host.errors import HostAPIError
from . import (
    _AssetStore,
    canonical_skill_name,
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

    # LLM: 项目冷读只用readonly视图，坏记录不回退；返回值不能决定后续更新写根。
    # 函数用途: 依项目、Owner、全局优先级读取工作流定义。
    # LLM: 规范化ID以支持workflow:前缀寻址；工作区覆盖优先，读回完整定义或全局候选 (BIZ-005)。
    # 函数用途: 读取指定工作流定义，支持 workflow:<id> 与裸 <id>。
    def get_workflow(self, workflow_id):
        workflow_id = normalize_workflow_asset_id(workflow_id)
        safe_asset_id(workflow_id)
        if self.workspace_root is not None:
            return next(iter(self._overlay_definitions(workflow_id)), None)
        with self._locked():
            definition = self._get(workflow_id)
        return definition if definition is not None else self._global_get(workflow_id)

    # LLM: 有workspace复用只读覆盖入口，不创建.agent；同ID只读取首个实际来源，单条损坏按项隔离。
    # 函数用途: 合并项目、Owner及全局工作流，按ID稳定返回定义。
    def list_workflows(self, *, errors=None):
        if self.workspace_root is not None:
            return self._overlay_definitions(errors=errors)
        failed_ids = set()
        with self._locked():
            records = self._local_records(errors=errors, failed_ids=failed_ids)
        return self._merge_globals(records, errors=errors, failed_ids=failed_ids)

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
