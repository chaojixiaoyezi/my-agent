from __future__ import annotations

"""Let the main agent read and change its own user-tunable configuration, with honest provenance."""

# LLM: 守卫来源统一说明宿主部署策略，运行值只从绑定的冻结快照读取，持久事实不冒充当前运行事实。
#   这个工具解决的真机问题是"用户问能不能改 compact 阈值，模型直接答'我没有权限'"——模型既不知道
#   用户配置在哪，也没有任何入口，于是凭空断言。这里给出结构化事实：生效值、来源（用户配置 vs 随包默认）、
#   白名单可改项、安全边界不可改项及原因、保存位置与生效时机。
#   决策覆盖沿原设置服务；模型只读/撤销实验许可，建立许可必须是宿主显式用户控制，身份不取模型参数。
# 模块用途: 给获授权主代理提供紧凑的配置事实和写后回读，决策模型权限与失败事实保持原合同。
import json

from ..settings.parameter_changes import (
    ChangeOrigin,
    WritePaths,
    applied_after_change,
    displayed_change,
    parameter_history,
    reset_parameter,
    revert_change,
    set_parameter,
)
from ..settings.parameter_registry import (
    RUNTIME_GUARD_SOURCE_TEXT,
    applied_value,
    parameter_registry,
    running_value,
    search_parameters,
)
from ..settings.user_config_capability import (
    capability_summary,
    mask_value,
    packaged_config_path,
    read_config_fact,
    user_config_path,
)
from ..user_space.group_authorization import GroupAuthorizationError
from ..user_space.owner_access import is_complete_local_admin_owner
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

_DECISION_POINT_LABELS = {
    "model_selection": "主会话选模型",
    "subagent_model": "子代理选模型",
    "skill_tool": "技能与工具裁剪",
    "pre_recall": "预召回查询规划",
    "recall": "召回筛选",
    "curator": "后台记忆整理",
    "curator_relation": "后台记忆关联",
    "external_material_order": "外部材料排序",
    "planning": "计划编排",
    "delivery_quality": "交付质量把关",
    "action_candidate": "动作候选评估",
}
_DECISION_GENERAL_DESCRIPTIONS = {
    "enabled": "是否启用当前范围的 Jev 决策模型总开关。",
    "observe_sampling_enabled": "是否开启决策模型 observe 观察采样。",
    "observe_nonblocking_enabled": "observe 模式是否采用后台非阻塞执行。",
    "timeout_seconds": "前台单次决策模型调用等待超时秒数（正数，须在 agent_timeout_bounds 范围内）。",
    "stage_timeout_seconds": "单阶段决策流程累计等待超时秒数（正数，须在 agent_timeout_bounds 范围内）。",
    "background_timeout_seconds": "后台整理类决策调用超时秒数（正数，仅 scope=owner 支持，须在 agent_timeout_bounds 范围内）。",
}
_DECISION_EXTRA_DESCRIPTIONS = {
    "points.model_selection.cadence": "主会话选模型询问节奏（every_turn 每轮询问，structure_change 仅结构变化时询问）。",
    "points.subagent_model.candidate_profile_ids": "子代理选模型可用的档案编号。先 decision_read 看本层 overrides，模型只能缩减为已有授权的非空子集；新增或恢复继承需用户在 /model 决策设置中操作。",
    "points.skill_tool.context_policy": "技能与工具裁剪接入点的上下文披露策略（metadata 仅摘要，progressive 渐进展开）。",
    "points.skill_tool.optional_categories": "技能与工具裁剪接入点默认按需收起的可选工具类别名称列表。",
    "points.pre_recall.fragment_material": "预召回接入点交给决策模型的片段材料模式（query_text 仅查询文本，with_new_facts 附预检新增事实）。",
}
_PRE_WRITE_PERMISSION_CODES = frozenset({"PARAMETER_BOUNDARY", "PARAMETER_SOURCE_READ_ONLY"})
_PRE_WRITE_REVISION_CODES = frozenset({"CONFIG_REVISION_CONFLICT"})
_PRE_WRITE_INVALID_CODES = frozenset(
    {
        "PARAMETER_UNKNOWN",
        "PARAMETER_STRUCTURED",
        "PARAMETER_INVALID",
        "PARAMETER_NOT_OVERRIDDEN",
        "USER_CONFIG_MISSING",
        "USER_CONFIG_IS_PACKAGED",
        "CAPABILITY_IS_PACKAGED",
        "CONFIG_PATH_INVALID",
        "CONFIG_INVALID",
        "CHANGE_NOT_FOUND",
        "CHANGE_AMBIGUOUS",
        "CHANGE_MASKED",
    }
)


# LLM: schema 字段来自同一决策登记表，不通过任意属性路径扩大可修改范围；运行时仍由服务严格校验。
#   各接入点的 points.<点>.profile_id 与 changes.profile_id 同义，只写“同 profile_id”指回去，不重复同一句说明；类型不变。
# 函数用途: 构造模型可见的字段 patch 描述，使用数值秒数和明确布尔开关。
def _decision_change_properties() -> dict:
    from ..settings.decision_settings_schema import decision_field_schema, decision_field_scopes

    properties = {path: decision_field_schema(path) for path in decision_field_scopes()}
    for path, shape in properties.items():
        if path.startswith("points.") and path.endswith(".profile_id") and "description" in shape:
            shape["description"] = "同 profile_id，只作用于本接入点。"
            continue
        if "description" in shape:
            continue
        if path in _DECISION_GENERAL_DESCRIPTIONS:
            shape["description"] = _DECISION_GENERAL_DESCRIPTIONS[path]
        elif path in _DECISION_EXTRA_DESCRIPTIONS:
            shape["description"] = _DECISION_EXTRA_DESCRIPTIONS[path]
        elif path.startswith("points."):
            _, point, field = path.split(".")
            label = _DECISION_POINT_LABELS.get(point, point)
            if field == "mode":
                shape["description"] = f"{label}接入点的决策运行模式（off 关闭、observe 仅观察、apply 实际采用）。"
            elif field == "timeout_seconds":
                shape["description"] = f"{label}接入点的单次决策等待超时秒数（正数，须在 agent_timeout_bounds 范围内）。"
    return properties


# LLM: 全局配置要求主会话上下文与完整管理员身份；共享 home 不授予子任务全局配置权限。身份规则统一在
#   owner_access.is_complete_local_admin_owner（与 /settings、插件管理、记忆向量重建同一条），这里不另写一份。
# 函数用途: 决定全局配置是否能展示和执行，其余上下文只保留自己的决策设置。
def _is_main_owner(agent: object | None) -> bool:
    from ..runtime_context import current_subagent_run_id

    if current_subagent_run_id(agent):
        return False
    current = getattr(agent, "_current_run_params", None)
    if str(getattr(current, "context_scope", "") or "") in {"task_local", "control_plane", "isolated"}:
        return False
    attrs = getattr(current, "task_attributes", None)
    if isinstance(attrs, dict) and attrs.get("agent_run_id"):
        return False
    return is_complete_local_admin_owner(getattr(agent, "home_paths", None))


# LLM: 普通 owner 的模型 schema 只保留决策字段，action 必填；运行时仍须二次拒绝 legacy，不能只依赖展示。
# 函数用途: 从原工具声明裁剪出同名 decision-only 视图，不复制设置服务或模型目录逻辑。
def _decision_only_spec(full_spec: ToolModelSpec) -> ToolModelSpec:
    properties = {key: value for key, value in full_spec.input_schema["properties"].items()
                  if key not in {"key", "value", "include_constants", "include_full_config"}}
    properties["action"] = {**properties["action"],
        "enum": ["decision_read", "decision_patch", "decision_reset", "decision_models", "decision_probe"],
        "description": "仅管理当前可信 owner 的决策设置；读取后携完整 revision 修改。连接测试须用户明确要求。"}
    return ToolModelSpec(
        name=full_spec.name,
        description=("读取或修改当前用户自己的决策设置。先 decision_read 获取 owner/thread revision，"
                     "再用 decision_patch 或 decision_reset 修改并读回生效值；scope=thread 只用于当前可信会话。"
                     "decision_patch 只填 scope、expected_revision、changes，decision_reset 只填 scope、expected_revision、fields，"
                     "另可带 reason（见参数说明），多带的字段会被拒绝并在回执 unknown_fields 里列出。"
                     "等待时间只能在 decision_read 返回的 agent_timeout_bounds 范围内调整，越界会被拒绝。"
                     "decision_models 只读脱敏目录；decision_probe 仅在用户明确要求测试连接时使用，会联网并产生用量。"
                     "本工具不开放本机全局配置、凭据或其他用户设置。"),
        input_schema={"type": "object", "properties": properties, "required": ["action"], "additionalProperties": False},
        hints=ToolModelHints(
            category="system",
            use_cases=(
                "用户要求开启、关闭或调整自己的决策模型等待时间与接入点",
                "用户要求查看自己的决策模型设置、已保存模型",
                "用户明确要求测试已保存决策模型连接",
            ),
            avoid_when=("需要本机全局配置、凭据或其他用户设置时",),
            keywords=("user_config", "配置项", "配置参数", "决策设置", "决策模型"),
            examples=(
                '{"action":"decision_read"}',
                '{"action":"decision_patch","scope":"owner","expected_revision":{"owner":0,"thread":0},"changes":{"enabled":true,"timeout_seconds":6}}',
                '{"action":"decision_models"}',
            ),
            default_deferred=True,
            deferred_summary="查看或修改自己的决策模型设置",
        ),
    )


# LLM: 上下限只来自能力配置 decision_agent_timeout_min/max_seconds（经 capability_config_for_agent 唯一入口，读不到用默认值），
#   0 表示该侧不限制；只约束本工具（模型自调）的 decision_patch，用户在 /model 决策设置菜单里修改不受限。
# 函数用途: 取得 my-agent 自调决策等待时间的允许范围（秒）。
def _agent_timeout_bounds(agent: object) -> dict:
    from ..capability.config import CapabilityConfig
    from ..capability.runtime_config_reload import capability_config_for_agent

    config = capability_config_for_agent(agent) or CapabilityConfig()
    return {"min_seconds": max(0, int(config.decision_agent_timeout_min_seconds)),
            "max_seconds": max(0, int(config.decision_agent_timeout_max_seconds))}


# LLM: 只看 changes 里以 timeout_seconds 结尾的字段（通用前台/阶段/后台与各接入点）；非数值留给设置服务原校验。
#   越界只报告，不夹取也不取整——模型必须按范围重新提交，避免悄悄保存成另一个值。
# 函数用途: 找出本次 patch 中超出 my-agent 自调范围的等待时间字段。
def _out_of_bounds_timeouts(changes: object, bounds: dict) -> list[dict]:
    if not isinstance(changes, dict):
        return []
    low, high = bounds["min_seconds"], bounds["max_seconds"]
    return [{"field": path, "value": value} for path, value in changes.items()
            if str(path).endswith("timeout_seconds") and type(value) in (int, float)
            and ((low and value < low) or (high and value > high))]


# LLM: 只对 patch 检查；越界时在进设置服务之前拒绝（not_started），回执带允许范围与越界字段，错误码 DECISION_TIMEOUT_OUT_OF_BOUNDS。
# 函数用途: 返回自调等待时间越界的拒绝回执，没有越界返回 None。
def _timeout_refusal(agent: object, operation: str, changes: object) -> ToolHandlerOutcome | None:
    bounds = _agent_timeout_bounds(agent)
    violations = _out_of_bounds_timeouts(changes, bounds) if operation == "patch" else []
    if not violations:
        return None
    refusal = {"reason": "timeout_out_of_bounds", "agent_timeout_bounds": bounds, "fields": violations}
    return ToolHandlerOutcome("user_config", False, json.dumps(refusal, ensure_ascii=False),
                              error_code="DECISION_TIMEOUT_OUT_OF_BOUNDS", effect_outcome="not_started",
                              result_envelope={"decision_timeout_bounds": refusal})


# LLM: 设置服务按操作拒收多余顶层字段时调用；回执与 handler_details 同写 unknown_fields/allowed_fields（字段名，不含值），
#   效果 not_started。不替模型删字段、不重试，模型按回执去掉字段后自己重提。
# 函数用途: 把 DecisionSettingsUnknownFields 转成指名道姓的工具拒绝回执。
def _unknown_fields_refusal(exc: object) -> ToolHandlerOutcome:
    refusal = {"reason": "unknown_request_fields", "message": str(exc),
               "unknown_fields": list(exc.fields), "allowed_fields": list(exc.allowed)}
    return ToolHandlerOutcome("user_config", False, json.dumps(refusal, ensure_ascii=False), error_code="TOOL_INVALID_ARGUMENTS",
                              effect_outcome="not_started", result_envelope={"decision_request_fields": refusal})


# LLM: 读回附加两项只读事实：模型可自调的等待时间范围，以及管理员是否允许本用户使用 Jev（关了则各点都不会调用）；
#   放在回执最前，保证有界预览里先看到。模型改不了这两项。
# 函数用途: 生成 decision_read 回执最前面的附加事实。
def _read_facts(agent: object) -> dict:
    from ..user_space.owner_admin_controls import owner_decision_model_allowed

    return {"agent_timeout_bounds": _agent_timeout_bounds(agent),
            "admin_decision_model_allowed": owner_decision_model_allowed(getattr(agent, "home_paths", None))}


# LLM: 子代理自己的 thread 优先；仅非子代理主回合可从线程本地 RunParams 读取 Gateway 绑定，绝不接受模型参数或父线程回退。
# 函数用途: 统一决策覆盖与模型目录所需的当前可信会话，保留身份来源给原工具回执。
def _decision_thread_scope(agent: object) -> tuple[str, str]:
    from ..runtime_context import current_subagent_run_id, current_task_attributes

    attrs = current_task_attributes(agent) or {}
    value = attrs.get("agent_thread_id") or attrs.get("conversation_thread_id")
    if type(value) is str and value.strip():
        return value.strip(), "current_runner_context"
    if current_subagent_run_id(agent):
        return "", "current_runner_context"
    current = getattr(agent, "_current_run_params", None)
    run_attrs = getattr(current, "task_attributes", None)
    if isinstance(run_attrs, dict):
        value = run_attrs.get("agent_thread_id") or run_attrs.get("conversation_thread_id")
        if type(value) is str and value.strip():
            return value.strip(), "current_run_params"
    return "", "current_runner_context"


# LLM: main_agent 保留完整配置能力，普通 owner 仅得 decision-only 视图；目录只读，探测只接受已存引用和显式预算。
# 类用途: 按可信owner展示配置工具，单键回执优先展示结果，读取和修改仍复用原服务。
class UserConfigTool(BaseTool):
    model_spec = ToolModelSpec(
        name="user_config",
        description=(
            "读取或修改本机用户级配置（参数中心：输出上限、超时、历史轮数、各类预算与开关等两百多项）。"
            "用户问'这个参数能不能改/现在是多少/配置在哪'时必须先用本工具查结构化事实，"
            "不要凭感觉回答'我没有权限'，也不要把随包默认 YAML 当成用户配置。"
            "action=search 按关键词（query）找参数名与中文说明，结果里 common=true 的是常用参数（聊天 /settings 默认列出的那些），"
            "给用户推荐调哪个参数时优先从常用参数里选；action=view 返回单个参数的说明、默认值、当前值、来源与能否修改；"
            "action=set 修改非安全参数：按类型校验、写入当前加载的用户配置、用正式加载回读核对并记入修改记录；"
            "action=reset 删除覆盖恢复默认；action=history 查看修改记录；action=revert 按记录编号（change_id）回滚。"
            "生效时机以单项回执中的 effect_text 为准；支持热更新的参数无需重启 Gateway。安全边界（凭据、权限、身份、路径、外部地址、会运行代码的设置）永远不可写。"
            "decision_read/decision_patch/decision_reset 读取、字段修改或恢复决策设置继承；"
            "decision_patch 只填 scope/expected_revision/changes，decision_reset 只填 scope/expected_revision/fields，"
            "另可带 reason（见参数说明），多带的字段会被拒并在回执 unknown_fields 列出；"
            "先读 revision 再作为 expected_revision 提交。scope=owner 为长期设置，thread 仅当前可信会话；"
            "时间使用有限正秒数，且须在 decision_read 返回的 agent_timeout_bounds 范围内（越界拒绝、不自动夹取）；"
            "总开关关闭保留各点模式，observe 也会产生用量；"
            "保存不联网，时间只用于后续请求且不重置正在进行的阶段预算。"
            "decision_models 只读当前用户已保存或获共享授权的脱敏 Decision 目录，可用返回的编号绑定配置。"
            "decision_probe 仅在用户要求测试连接时使用；"
            "它会联网并产生用量，不能在读取目录或保存配置后自动测试，也不能据测试通过声称判断质量可靠。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["view", "search", "set", "reset", "history", "revert", "decision_read", "decision_patch", "decision_reset", "decision_models", "decision_probe"],
                    "description": "view/search/set/reset/history/revert 管理本机配置；decision_read/patch/reset 管理覆盖，decision_models 只读目录，decision_probe 显式测试连接。",
                },
                "key": {
                    "type": "string",
                    "description": "配置键名，例如 conversation_history_max_turns。",
                },
                "value": {
                    "type": "string",
                    "description": "action=set 时的目标值（数字、布尔也用字符串传，服务端按类型校验）。",
                },
                "query": {"type": "string", "description": "action=search 的关键词，匹配参数名与中文说明。"},
                "include_constants": {"type": "boolean", "description": "search时显式附加只读源码常数；默认仅参数命中少于5项时附加。"},
                "include_full_config": {"type": "boolean", "description": "set/reset/revert成功时显式附完整脱敏配置；默认仅回显修改键。"},
                "change_id": {"type": "string", "description": "action=revert 要回滚的修改记录编号（history 返回的 id，至少 6 位）。"},
                "reason": {"type": "string", "description": "set/reset/revert 可选：这次修改的原因，记入修改记录；decision_patch/decision_reset 也可带，记入决策设置修改记录并展示（截断 200 字）。"},
                "scope": {"type": "string", "enum": ["owner", "thread"], "description": "决策设置范围，默认 owner；thread 只指当前可信运行会话。"},
                "expected_revision": {
                    "type": "object",
                    "description": "decision_patch / decision_reset 必填的并发校验修订号对象，取自最近一次 decision_read 返回的 revision。",
                    "properties": {
                        "owner": {"type": "integer", "minimum": 0, "description": "当前用户长期决策设置的非负整数 revision。"},
                        "thread": {"type": "integer", "minimum": 0, "description": "当前可信会话临时决策覆盖的非负整数 revision。"},
                    },
                    "required": ["owner", "thread"],
                    "additionalProperties": False,
                },
                "changes": {
                    "type": "object",
                    "description": "decision_patch 必填：要修改的决策设置字段键值字典（至少一项；等待秒数须在 agent_timeout_bounds 范围内）。",
                    "properties": _decision_change_properties(),
                    "additionalProperties": False,
                    "minProperties": 1,
                },
                "fields": {"type": "array", "items": {"type": "string", "enum": list(_decision_change_properties())}, "minItems": 1, "description": "decision_reset 删除这些覆盖字段以恢复继承。"},
                "profile_id": {"type": "string", "description": "decision_probe 必填：decision_models 返回的已保存 Decision 编号或 shared:编号，不能传模型名称、地址或凭据。"},
                "timeout_seconds": {"type": "number", "exclusiveMinimum": 0, "description": "decision_probe 必填：用户明确要求的有限正测试预算秒数，包含准备与完整请求。"},
            },
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="system",
            use_cases=(
                "用户问某个运行参数现在是多少、存在哪个文件里",
                "用户要求修改历史轮数 conversation_history_max_turns 等配置默认值",
                "需要说明某项配置为什么不能由模型自行修改",
                "用户要求开启、关闭或调整决策模型等待时间及接入点，并指定长期或本会话范围",
                "用户要求选择已保存的决策配置，或明确要求测试其连接",
            ),
            avoid_when=(
                "需要调整当前会话或当前用户的上下文压缩触发比例时：请改用 compact_policy（set_thread / set_user）；此处的 memory_compact_trigger_percent 仅代表管理员层默认配置，会被会话/用户策略覆盖且通常需重启 Gateway 后生效",
                "需要改权限模式、危险路径或凭据时",
            ),
            keywords=("user_config", "配置项", "配置参数", "决策设置", "决策模型"),
            examples=(
                '{"action":"search","query":"conversation_history"}',
                '{"action":"view","key":"conversation_history_max_turns"}',
                '{"action":"decision_read"}',
                '{"action":"decision_patch","scope":"owner","expected_revision":{"owner":0,"thread":0},"changes":{"enabled":true,"timeout_seconds":6}}',
            ),
            default_deferred=True,
            deferred_summary="查看或修改配置参数（参数中心，等同 /settings；含决策模型设置）",
        ),
    )
    # LLM: view/目录只读，set 改配置，显式 probe 会联网并记用量；保持原 mutating 中央门、串行策略和操作审计。
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        sandbox_policy=SandboxPolicy("none"),
        concurrency_policy=ConcurrencyPolicy("serial"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(
            mode="declared",
            static_scopes=("user_config:current",),
        ),
        output_policy=OutputPolicy(trust="runtime"),
        promotes_task=False,
        mutates_workspace=False,
    )

    # LLM: 缺主 owner 身份时生成 decision-only 模型声明；后续执行再复核身份，不能依赖模型 schema 当权限门。
    # 函数用途: 接受原工具注册上下文，并按当前可信 owner 缩窄普通用户可见动作。
    def __init__(self, agent: object | None = None) -> None:
        self._agent = agent
        if not _is_main_owner(agent):
            self.model_spec = _decision_only_spec(type(self).model_spec)

    # LLM: decision-only 的非决策动作在 handler 内再次拒绝，即使绕开模型 schema 也不能触及进程级 MY_AGENT_CONFIG。
    # 函数用途: 按结构化 action 分派原设置服务，并对普通 owner 阻断 legacy view/set。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        action = str(params.get("action") or "view").strip().lower()
        if action in {"decision_read", "decision_patch", "decision_reset"}:
            return _decision(self._agent, action.removeprefix("decision_"), params)
        if action in {"decision_models", "decision_probe"}:
            return _decision_model_operation(self._agent, action, params)
        if not _is_main_owner(self._agent):
            return ToolHandlerOutcome("user_config", False, "当前用户不能访问本机全局配置。",
                error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
        key = str(params.get("key") or "").strip()
        if action == "view":
            return self._view(key)
        if action in {"search", "set", "reset", "history", "revert"}:
            return _outcome(_parameter_action(self._agent, params))
        return ToolHandlerOutcome(
            "user_config",
            False,
            "不支持的配置 action。",
            error_code="TOOL_INVALID_ARGUMENTS",
            effect_outcome="not_started",
            failure_stage="validation",
        )

    # LLM: 用户配置路径取当前进程实际加载的配置文件（见 user_config_path）；参数事实来自参数中心登记表。
    #   capability 键的读取（read_config_fact）与运行值（_spec_view）都按运行时实际路径走，不拿用户配置同目录猜。
    #   守卫 fact 单列为持久部署策略，parameter.running_value 才是冻结运行值，无快照明确未知。
    # 函数用途: 单键先给事实与参数，只有无键读取才附全量能力目录，避免有界预览丢失结果。
    def _view(self, key: str) -> ToolHandlerOutcome:
        user_path = user_config_path(getattr(self._agent, "config", None))
        packaged = packaged_config_path()
        capability_path = _capability_path(self._agent)
        payload: dict[str, object] = {
            "user_config_path": str(user_path) if user_path is not None else "",
            "user_config_configured": user_path is not None,
            "packaged_config_path": str(packaged),
        }
        if key:
            payload["fact"] = read_config_fact(key, user_path=user_path, default_path=packaged,
                                               capability_path=capability_path, config=getattr(self._agent, "config", None))
            spec = parameter_registry().get(key)
            if spec is not None:
                payload["parameter"] = _spec_view(spec, getattr(self._agent, "config", None),
                                                  capability_path=capability_path)
                if spec.source == "runtime_guard":
                    payload["fact"].update({"value_basis": "persistent_deployment_policy",
                                             "effect_note": "持久部署策略值；待重载生效，当前运行值见 parameter。"})
        else:
            payload["capability"] = capability_summary()
        payload = {**{name: payload[name] for name in ("fact", "parameter") if name in payload}, **payload}
        return ToolHandlerOutcome(
            "user_config", True, json.dumps(payload, ensure_ascii=False, sort_keys=False, default=str)
        )


# LLM: 主会话可读取宿主线程本地 RunParams，子代理只读自身 runner 身份。
#   patch 的等待时间先按能力配置上下限检查，越界直接拒绝（DECISION_TIMEOUT_OUT_OF_BOUNDS），不进设置服务；
#   read 回显该范围与管理员是否允许本用户使用 Jev（admin_decision_model_allowed，只读，模型改不了）。
#   本工具各动作共用一份扁平 schema，reason/key/value 等别的动作的字段也能过 schema；这里不替模型删字段，
#   服务拒绝时回执写明 unknown_fields 与 allowed_fields（2026-09-28 生产上连续被拒三次，旧回执看不出是哪个字段）。
#   与类状态无关，抽成模块级函数给 execute 调用，避免 UserConfigTool 类超行数软上限。
# 函数用途: 调用原决策设置服务；群配置拒绝返回固定码，原身份/CAS 与等待上限不变。
def _decision(agent: object | None, operation: str, params: dict) -> ToolHandlerOutcome:
    from ..conversation.model_execution_scope import manage_decision_settings
    from ..settings.decision_settings_schema import (
        DecisionSettingsAccessError,
        DecisionSettingsConflict,
        DecisionSettingsUnknownFields,
    )
    from ..settings.model_provider_schema import ModelProfileError

    if agent is None:
        return ToolHandlerOutcome("user_config", False, "缺少可信用户配置上下文。", error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
    thread_id, source = _decision_thread_scope(agent)
    payload = {key: value for key, value in params.items() if key != "action"}
    if payload.get("scope") == "thread" and not thread_id:
        return ToolHandlerOutcome("user_config", False, "当前运行没有可信会话，不能写入临时覆盖。", error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
    refusal = _timeout_refusal(agent, operation, payload.get("changes"))
    if refusal is not None:
        return refusal
    try:
        report = manage_decision_settings(agent, operation, payload, thread_id=thread_id, model_origin=True)
    except GroupAuthorizationError as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code=exc.error_code, effect_outcome="not_started")
    except DecisionSettingsConflict as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code="STALE_VERSION", reported_error_code="DECISION_SETTINGS_CONFLICT", effect_outcome="not_started")
    except DecisionSettingsAccessError as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
    except DecisionSettingsUnknownFields as exc:
        return _unknown_fields_refusal(exc)
    except ModelProfileError as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started")
    except OSError:
        return ToolHandlerOutcome("user_config", False, "配置存储读写失败，请重新读取核对是否保存。", error_code="TOOL_PERSISTENCE_FAILED", effect_outcome="unknown")
    report["scope_resolution"] = {"source": source, "effective": {"thread_id": thread_id, "scope": report["scope"]}}
    if operation == "read":
        report = {**_read_facts(agent), **report}
    # 原投影先列 revision，再列大段字段目录；排序会把 CAS 版本挤出有界模型预览。
    return ToolHandlerOutcome("user_config", True, json.dumps(report, ensure_ascii=False))


# LLM: 目录与探测复用同一可信 thread 裁决；不重建后端或配置器，拒绝显式身份和秘密，取消原样传播。
#   与类状态无关，抽成模块级函数给 execute 调用，避免 UserConfigTool 类超行数软上限。
# 函数用途: 按当前可信会话列出决策配置或发起一次用户要求的测试；真实测试失败保持工具失败及结构化报告。
def _decision_model_operation(agent: object | None, operation: str, params: dict) -> ToolHandlerOutcome:
    from ..conversation.model_execution_scope import execute_conversation_model_operation
    from ..settings.decision_settings_schema import (
        DecisionSettingsAccessError,
        positive_seconds,
        profile_reference,
    )
    from ..settings.model_provider_schema import ModelProfileError

    if agent is None:
        return ToolHandlerOutcome("user_config", False, "缺少可信用户配置上下文。", error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
    thread_id, source = _decision_thread_scope(agent)
    try:
        required = {"action", "profile_id", "timeout_seconds"} if operation == "decision_probe" else {"action"}
        if set(params) != required:
            raise ModelProfileError("决策目录仅接受 action；连接测试必须且只能填写 action、profile_id、timeout_seconds，不能指定身份或连接凭据。")
        payload = {}
        if operation == "decision_probe":
            payload = {"profile_id": profile_reference(params["profile_id"]), "timeout_seconds": positive_seconds(params["timeout_seconds"])}
            if not payload["profile_id"]:
                raise ModelProfileError("连接测试需要明确选择已保存的决策模型编号。")
            if not thread_id:
                raise DecisionSettingsAccessError("当前运行没有可信会话，不能发起决策连接测试。")
        report = execute_conversation_model_operation(agent, operation, payload, thread_id=thread_id)
    except InterruptedError:
        raise
    except DecisionSettingsAccessError as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code="TOOL_PERMISSION_DENIED", effect_outcome="not_started")
    except ModelProfileError as exc:
        return ToolHandlerOutcome("user_config", False, str(exc), error_code="TOOL_INVALID_ARGUMENTS", effect_outcome="not_started")
    except OSError:
        return ToolHandlerOutcome("user_config", False, "决策配置读取或测试记录保存失败，请重新读取核对。", error_code="TOOL_PERSISTENCE_FAILED", effect_outcome="unknown")
    scope = "thread" if operation == "decision_probe" else "owner"
    report = {**report, "scope_resolution": {"source": source, "effective": {"thread_id": thread_id, "scope": scope}}}
    output = json.dumps(report, ensure_ascii=False, sort_keys=True)
    if report.get("ok") is not True:
        advice = "请使用 user_config(action='decision_catalog') 核对决策模型档案配置与服务可用性后重新测试。"
        return ToolHandlerOutcome(
            "user_config",
            False,
            output,
            result_envelope={"decision_report": report},
            error_code="DECISION_PROBE_FAILED",
            effect_outcome="unknown",
            next_action=advice,
        )
    return ToolHandlerOutcome("user_config", True, output, result_envelope={"decision_report": report})


# LLM: 只有主 owner 能走到这里（execute 已拦普通 owner）；写入统一交给参数中心，actor 记为 model。有写文件副作用。
#   set/reset/revert 回执对登记了派生规则的参数附上新值在本片会话模型上的实际效果（_with_applied_effect）。
#   capability 键写入目标=运行时实际读取的那份文件（capability_path），runtime_guard 会被写入口拒绝。
# 函数用途: 执行参数中心动作；完整回执传入当前配置，缺主配置路径时仍能诚实回读已保存的能力设置。
def _parameter_action(agent: object, params: dict) -> dict[str, object]:
    action = str(params.get("action") or "").strip().lower()
    key = str(params.get("key") or "").strip()
    user_path = user_config_path(getattr(agent, "config", None))
    paths = WritePaths(user_path=user_path, capability_path=_capability_path(agent))
    origin = ChangeOrigin("model", str(params.get("reason") or ""))
    if action == "search":
        config = getattr(agent, "config", None)
        found = search_parameters(str(params.get("query") or key), limit=20)
        report = {"ok": True, "parameters": [_spec_view(spec, config, brief=True, capability_path=paths.capability_path)
                                             for spec in found]}
        from ..settings.constants_catalog import entry_with_line, search_constants

        constants = ([entry_with_line(entry) for entry in search_constants(str(params.get("query") or key), limit=10)]
                     if params.get("include_constants") is True or len(found) < 5 else [])
        if constants:
            report["constants"] = [{"name": entry["name"], "file": entry["file"], "line": entry.get("line"),
                                    "value": entry.get("value"), "unit": entry.get("unit", ""),
                                    "category": entry.get("category", "其它"),
                                    "description": str(entry.get("description") or "")[:160]}
                                   for entry in constants]
            report["constants_note"] = "以下为代码里的常数（模块级数值），只读，改动需改代码（按文件:行修改源码，行号为运行时定位，定位不到只有文件）；不是用户配置。"
        return report
    if action == "history":
        changes = parameter_history(user_path=user_path, key=key, limit=20)
        return {"ok": True, "changes": [displayed_change(item) for item in changes]}
    if action == "revert":
        report = revert_change(str(params.get("change_id") or ""), paths=paths, origin=origin)
    elif action == "reset":
        report = reset_parameter(key, paths=paths, origin=origin)
    else:
        report = set_parameter(key, params.get("value"), paths=paths, origin=origin)
    report = _with_applied_effect(report, getattr(agent, "config", None))
    if report.get("ok"):
        changed_key = str(report.get("key") or key)
        fact = read_config_fact(changed_key, user_path=user_path, default_path=packaged_config_path(),
                                capability_path=paths.capability_path, config=getattr(agent, "config", None))
        report = {"ok": True, "action": action, "config_scope": "current_user", "changed_keys": [changed_key],
                  "applied_values": {changed_key: report.get("applied_value", fact.get("effective"))},
                  "config_path": str(report.get("saved_to") or user_path or ""), **report, "fact": fact,
                  "config": _full_config_receipt(user_path, paths.capability_path, agent_config=getattr(agent, "config", None)) if params.get("include_full_config") is True
                  else {changed_key: fact.get("effective")}}
    return report


# LLM: 完整回执有路径才正式加载磁盘；守卫始终显式传原运行配置的冻结快照，不把磁盘重新加载的配置对象冒充运行快照。
#   无路径取当前运行配置或AgentConfig默认值，仍沿原running_value/mask_value，缺快照如实未知。
# 函数用途: 构造完整脱敏配置，不在能力配置已保存后因load_config(None)抛出错误。
def _full_config_receipt(user_path, capability_path, *, agent_config=None):
    from ..settings.config import AgentConfig, load_config

    config = load_config(user_path) if user_path is not None else (agent_config if agent_config is not None else AgentConfig())
    return {key: mask_value(key, running_value(spec, config, capability_path=capability_path,
                                               policy=getattr(agent_config, "runtime_guard_policy", None)))
            for key, spec in parameter_registry().items()}


# LLM: 只在写入成功且该参数登记了派生规则时附加（parameter_changes.applied_after_change）；按新值与本片会话模型计算
#   （同 view 的 applied_value 口径），让模型当下就知道改了在当前模型上是否起作用（例如推理强度在不支持调节的模型上
#   不改变请求）。只读，不改回执其它字段。
# 函数用途: 给 set/reset/revert 回执附上新值在当前模型上的实际效果。
def _with_applied_effect(report: dict[str, object], config: object) -> dict[str, object]:
    applied = applied_after_change(report, config)
    if applied is None:
        return report
    return {**report, "applied_value": applied[0], "applied_rule": applied[1],
            "applied_basis": "按新值与当前会话模型计算；什么时候开始生效见 effect_text"}


# LLM: 元数据（单位/范围/归属模块/读取方）只在有值时给模型看，避免空字段噪音；字段来自 parameter_metadata 自动推导。只读。
# 函数用途: 取出一条参数登记里非空的四项元数据。
def _spec_metadata(spec: object) -> dict[str, object]:
    return {field: value for field in ("unit", "range", "owner_module", "reader") if (value := getattr(spec, field, ""))}


# LLM: 值一律经 mask_value 脱敏；brief 用于搜索列表，说明截到 160 字。common 标出参数中心的常用层级（COMMON_KEYS），
#   只用于推荐，不影响能否修改。登记了派生规则的参数另给 applied_value/applied_rule
#   （按传入 config 即本片会话模型计算，等于后端实际发送值的同一公式）。capability 键运行值按运行时路径读；
#   runtime_guard 只取冻结快照并标 source_readonly；缺快照必须给 unknown 和结构化状态，不把持久文件值冒充运行值。
#   部署字段标明唯一宿主来源与只读边界，运行值不读取 owner capability_path，也不因展示授予修改权限。
# 函数用途: 投影参数事实，搜索列表只带派生值，单键查看再给完整派生规则。
def _spec_view(spec: object, config: object, *, brief: bool = False,
               capability_path: object | None = None) -> dict[str, object]:
    from ..capability.runtime_config_reload import DEPLOYMENT_CAPABILITY_KEYS
    deployment = spec.key in DEPLOYMENT_CAPABILITY_KEYS
    description = str(spec.description)
    readonly = spec.source == "runtime_guard"
    running = running_value(spec, config, capability_path=capability_path)
    view = {
        "key": spec.key, "category": spec.category, "writable": spec.writable, "common": spec.common,
        "value_type": spec.value_type, "source": "deployment_capability" if deployment else spec.source,
        "running_value": mask_value(spec.key, running) if config is not None or readonly else "",
        "default": mask_value(spec.key, spec.default),
        "description": description[:160] + ("…" if brief and len(description) > 160 else "") if brief else description,
    }
    if deployment:
        view["source_scope"] = "deployment"
        view["source_readonly"] = "宿主部署配置，只读；owner 局部配置不能覆盖，模型和 /settings 不修改此字段。"
    if readonly:
        view["source_readonly"] = RUNTIME_GUARD_SOURCE_TEXT
        view["running_value_status"] = "unknown" if running == "unknown" else "frozen_snapshot"
        view["running_value_note"] = ("缺少冻结运行快照；持久部署策略值待重载生效，不能据此确认当前运行值。"
                                       if running == "unknown" else "当前冻结运行快照；磁盘持久策略变化需重载后生效。")
    if not brief:
        view.update({"safety": spec.safety, "effect_when": spec.effect, **_spec_metadata(spec)})
    applied = applied_value(spec.key, config)
    if applied is not None:
        view["applied_value"] = applied[0]
        if not brief:
            view["applied_rule"] = applied[1]
    return view


# LLM: 参数中心展示与写入口要的 capability 文件路径 = 运行时实际读取的那份（agent.capability_config_path 或
#   root 默认），与 agent_config 用户文件同目录没有关系（2026-10-01 评审抓出旧实现写错目录）。
# 函数用途: 从 agent 对象解析 capability 配置的运行时路径。
def _capability_path(agent: object) -> object | None:
    from ..capability.runtime_config_reload import capability_config_path_for

    if agent is None:
        return None
    try:
        return capability_config_path_for(agent)
    except (AttributeError, TypeError):
        return None


# LLM: 按参数中心结构化错误码精确区分写前拒绝（not_started）与持久化/回读不确定失败（unknown），绝不凭错误文本猜测。
# 函数用途: 将参数中心结果映射为带副作用证明与原始 reported_error_code 的工具回执。
def _outcome(report: dict[str, object]) -> ToolHandlerOutcome:
    if report.get("ok"):
        return ToolHandlerOutcome("user_config", True, json.dumps(report, ensure_ascii=False, sort_keys=False, default=str))
    raw_code = str(report.get("code") or "").strip()
    message = str(report.get("error") or "配置修改被拒绝")
    if raw_code and raw_code not in message:
        message = f"{raw_code}: {message}"
    if raw_code in _PRE_WRITE_PERMISSION_CODES:
        return ToolHandlerOutcome(
            "user_config",
            False,
            message,
            error_code="TOOL_PERMISSION_DENIED",
            reported_error_code=raw_code,
            effect_outcome="not_started",
            failure_stage="validation",
        )
    if raw_code in _PRE_WRITE_REVISION_CODES:
        return ToolHandlerOutcome(
            "user_config",
            False,
            message,
            error_code="STALE_VERSION",
            reported_error_code=raw_code,
            effect_outcome="not_started",
            failure_stage="validation",
        )
    if raw_code in _PRE_WRITE_INVALID_CODES:
        return ToolHandlerOutcome(
            "user_config",
            False,
            message,
            error_code="TOOL_INVALID_ARGUMENTS",
            reported_error_code=raw_code,
            effect_outcome="not_started",
            failure_stage="validation",
        )
    return ToolHandlerOutcome(
        "user_config",
        False,
        message,
        error_code="TOOL_PERSISTENCE_FAILED",
        reported_error_code=raw_code or "TOOL_PERSISTENCE_FAILED",
        effect_outcome="unknown",
        failure_stage="persistence",
        next_action=(
            "请先用 user_config(action='view') 或 user_config(action='history') 核对目标配置是否已写入，"
            "确认状态后再决定后续操作，不要原样盲目重放。"
        ),
    )


__all__ = ["UserConfigTool"]
