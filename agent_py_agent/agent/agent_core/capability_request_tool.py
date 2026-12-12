
# LLM: 子代理能力申请只负责记录结构化缺口与安全范围；常规自动授权一旦改变
# 可用工具集合，必须结束当前不可变工具快照，并在下一耐久工作片重建运行上下文。
# 包申请通过 requested_skills 的保留命名域交给原父级 resolve，不从裸包名或资源路径推断授权。
# 模块用途: 提供 child-only capability_request 工具，把常规沙箱内能力自动授权、
# 外部能力交给直属父级裁决，并保证授权不会在旧工具快照中被误用。
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ..common import hot_json
from ..common.value_parsing import TOOL_TEXT_LIST_OPTIONS, string_list
from ..contracts.tool_input_schema import tool_input_correction, validate_tool_input
from ..runtime_context import current_subagent_run_id
from ..subagents.capability_scope import (
    canonical_capability_tool_request_fields,
    capability_request_declares_target,
    direct_parent_tool_authority,
    requested_capability_tool_names,
)
from ..subagents.role_templates import is_self_authorized_root_task
from ..subagents.services.lifecycle import RecordCapabilityRequestParams
from ..tooling.models import (
    BaseTool,
    EffectResolverPolicy,
    IdempotencyPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)
from .orchestration.scope_resolution import (
    ScopeResolution,
    identity_scope_resolution,
    scope_resolution_payload,
)

if TYPE_CHECKING:
    from ..core import SimpleAgent


_TOOL_NAME = "capability_request"
_SCHEMA_ERROR_CODE = "CAPABILITY_REQUEST_INVALID"


@dataclass(frozen=True)
class CapabilityRequestToolInput:
    run_id: str
    params: RecordCapabilityRequestParams
    scope_resolution: ScopeResolution


class CapabilityRequestTool(BaseTool):

    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("capability_requests",)),
        input_policy=ToolInputPolicy(
            internal_parameters=("run_id", "from_run_id", "agent_id"),
            schema_error_code=_SCHEMA_ERROR_CODE,
        ),
    )

    def __init__(self, agent: SimpleAgent):
        self.agent = agent
        self.model_spec = build_capability_request_model_spec()

    # LLM: 自动授权成功后必须返回 context_refresh runtime transition；OPEN 请求的 wake
    # 必须携带直属父级真实 ToolRuntimeSnapshot 权限事实，不能让模型从 child prose 猜可授予性。
    # 函数用途: 记录当前子代理的能力缺口；安全自动批则切片续跑，外部能力则带父级权限快照上报。
    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        schema = self.model_spec.input_schema
        internal = self.runtime_policy.input_policy.internal_parameters
        validation = validate_tool_input({key: value for key, value in params.items() if key not in internal}, schema)
        if not validation.ok:
            facts = tool_input_correction(validation, schema, code=_SCHEMA_ERROR_CODE,
                                          example_text=self.model_spec.hints.examples[0])
            return ToolHandlerOutcome(_TOOL_NAME, False,
                hot_json.dumps(facts, ensure_ascii=False), error_code=_SCHEMA_ERROR_CODE,
                effect_outcome="not_started", result_envelope={"error_details": facts})
        request = _capability_request_input(self.agent, params)
        if isinstance(request, ToolHandlerOutcome):
            return request
        try:
            record = self.agent.subagents.lifecycle.record_capability_request(request.run_id, request.params)
        except FileNotFoundError:
            return _capability_error(
                f"run_id 不存在: {request.run_id}",
                error_code="TOOL_INVALID_ARGUMENTS",
            )
        from ..subagents.capability_auto_grant import settle_capability_request

        settlement = settle_capability_request(
            self.agent.subagents, request.run_id, record.id, registry=getattr(self.agent, "tools", None),
        )
        from ..common.owner_memory import CHILD_MEMORY_WRITE_DENIED

        if settlement.reason_code == CHILD_MEMORY_WRITE_DENIED:
            return _capability_error(settlement.message, error_code=settlement.reason_code)
        if record.status == "GRANTED" and settlement.grant is None:
            renewed = renew_inherited_requests(self.agent, request.run_id, {record.id})
            if renewed:
                record, settlement = renewed[0]
                payload = self._request_payload(request.run_id, record, settlement)
                payload.update(scope_resolution_payload(request.scope_resolution))
                return _capability_ok(payload, refresh_runtime=False)
        auto_grant = settlement.grant
        if auto_grant is not None and record.status == "OPEN":
            # S-C2 修复：auto_grant 直接批的路径不走 dispatch/capability_route，
            # 不会触发 capability_followup 的 grant wake；若子代理模型未按
            # next_action 收尾 BLOCKED，将无人唤醒它续跑（真机实测卡死→CANCELLED）。
            # 这里补发与 dispatch 路径同款 wake（reason=subagent_capability_granted，
            # dedupe_key=capability-granted:{run_id} 天然去重，双路径不会双发）。
            from .orchestration.dispatch.capability_followup import (
                _raise_grant_wake_signal_for_run,
            )

            try:
                _raise_grant_wake_signal_for_run(self.agent, self.agent.conversation_store, request.run_id)
            except Exception:
                # wake 失败只记日志：grant 账本已落盘，sweep/父级裁决仍能兜底续跑。
                logging.getLogger(__name__).warning(
                    "capability auto-grant wake failed (run_id=%s)", request.run_id, exc_info=True
                )
        if auto_grant is None and record.status == "OPEN":
            settlement = _notify_parent(self.agent, self.agent.subagents.load(request.run_id), record, settlement)
        payload = self._request_payload(request.run_id, record, settlement)
        payload.update(scope_resolution_payload(request.scope_resolution))
        return _capability_ok(payload, refresh_runtime=auto_grant is not None)

    # LLM: 响应字段是能力申请状态的结构化事实；自动授权分支只说明宿主将刷新
    # 上下文，不能再要求模型伪装 BLOCKED 或自行调度一个恢复流程。
    # 函数用途: 按“自动批成/待父级裁决”两种结局构造工具响应，供模型和宿主共同消费。
    def _request_payload(self, run_id: str, record: object, settlement: object) -> dict[str, object]:
        auto_grant = settlement.grant
        if auto_grant is None and record.status != "OPEN":
            return {
                "request_id": record.id, "run_id": run_id, "status": record.status,
                "effective": False, "reason_code": settlement.reason_code,
                "next_action": "review_grant_scope",
                "message": settlement.message + " 历史记录没有重新排队，请核对当前范围后调整申请。",
            }
        if auto_grant is None:
            return {
                "request_id": record.id,
                "run_id": run_id,
                "status": record.status,
                "next_action": "route_capability_request",
                "reason_code": settlement.reason_code,
                "message": settlement.message + " 本次未执行工具，请在结果块写 status=BLOCKED。",
                "escalation_target": settlement.escalation_target,
            }
        return {
            "request_id": record.id,
            "run_id": run_id,
            "status": "GRANTED",
            "auto_granted": True,
            "granted_tools": list(getattr(auto_grant, "tools", []) or []),
            "granted_path_scope": list(getattr(auto_grant, "path_scope", []) or []),
            "next_action": "runtime_context_refresh",
            "message": (
                "已授权所列工具和路径，具体调用仍须通过执行检查。"
                "宿主会在当前工具边界结束这份不可变工具快照，并自动从下一工作片带新权限"
                "继续同一任务；不要伪造能力结果、不要在当前工作片原地重试。"
            ),
        }


def renew_inherited_requests(agent, run_id, request_ids, *, attempt_id=None):
    """在刷新锁外重读，只有原执行轮和原申请可以触发一次新通知。"""
    from ..concurrency.exceptions import ConcurrencyConflictError
    from ..subagents.capability_auto_grant import current_context_grants, requeue_revoked_grants

    manager = agent.subagents
    for _ in range(2):
        task = manager.load(run_id)
        if attempt_id is not None and (task.runner_active_attempt_id != attempt_id or task.status != "RUNNING"):
            return []
        denied = {}
        list(current_context_grants(manager, task, denials=denied, registry=agent.tools))
        selected = {key: denied[key] for key in request_ids if key in denied}
        if not selected:
            return []
        try:
            renewed = requeue_revoked_grants(manager, task, selected)
        except ConcurrencyConflictError:
            continue
        return [(record, _notify_parent(agent, child, record, denial)) for child, record, denial in renewed]
    logging.getLogger(__name__).warning("任务版本连续变化，未重排授权申请，请核对当前任务的未决申请。")
    return []


def _notify_parent(agent, child, record, settlement):
    # R4 子项②：提交即推送父级（observation + wake），主代理不再对未决请求失明。
    from ..subagents.runner_completion_wake import (
        has_persisted_subagent_parent,
        notify_parent_on_capability_request,
    )

    manager = agent.subagents
    authority = direct_parent_tool_authority(agent, child, requested_capability_tool_names(record))
    nested = has_persisted_subagent_parent(manager.load, child)
    if (authority.unavailable_tools or settlement.escalation_target == "parent_of_parent"
            or settlement.reason_code in {"PARENT_TOOL_UNAVAILABLE", "OWNER_CONFIRMATION_REQUIRED"}):
        onward = nested and settlement.reason_code != "OWNER_CONFIRMATION_REQUIRED"
        target = "parent_of_parent" if onward else "owner"
        step = ("请直属父级先用 capability_request 向上级申请缺少的范围，获批后再裁决。"
                if onward else "请主代理改用已有权限，确需扩大范围时请用户在会话中决定。")
        names = "、".join(authority.unavailable_tools)
        message = settlement.message + (f" 缺少工具 {names}。" if names else "") + step
        settlement = replace(settlement, message=message, escalation_target=target)
    notify_parent_on_capability_request(
        manager, child, record,
        parent_tool_authority={**authority.to_dict(), "deferred_reason_code": settlement.reason_code,
                               "escalation_target": settlement.escalation_target, "next_action": settlement.message},
    )
    if nested:
        # 申请已经耐久记录：沿原直属等待CAS与执行轮栅栏接续父级，不给根会话越级广播。
        from .runner.worker import _resume_direct_parent_after_session

        _resume_direct_parent_after_session(agent, child.id)
    return settlement


def build_capability_request_model_spec() -> ToolModelSpec:
    schema = _capability_request_input_schema()
    example = {"problem": "需要将已核验的报告写入分配的任务目录",
               "requested_tools": ["write_file"], "constraints": {"delivery": "assigned_root"}}
    if not validate_tool_input(example, schema).ok:
        raise ValueError("能力申请示例必须符合输入合同")
    return ToolModelSpec(
        name=_TOOL_NAME,
        description=(
            "为当前子代理申请能力。父级权限内的常规命令和文件操作可由宿主直接授权；"
            "外部能力、越界路径和高风险申请由父级处理。本工具不执行所申请的操作。"
        ),
        input_schema=schema,
        hints=ToolModelHints(
            category="orchestration",
            use_cases=(
                "runner 需要当前工具目录之外的网络、MCP、skill 或新工具才能继续",
                "runner 需要父级扩大运行权限或代为处理当前权限下做不了的动作",
                "当前工具集无法产出真实证据，需要父级授权后重跑",
            ),
            avoid_when=(
                "只是推荐父级运行测试命令，可以写 tests/next_actions，不需要申请能力",
                "当前已有 run_command、write_file、apply_patch 等普通工具能完成任务",
            ),
            keywords=("capability", "request", "grant", "tool", "skill", "shell", "MCP", "能力申请", "授权"),
            examples=(hot_json.dumps(example, ensure_ascii=False),),
        ),
    )


def _capability_request_input(agent: object, params: dict[str, object]) -> CapabilityRequestToolInput | ToolHandlerOutcome:
    normalized = _capability_params(params)
    resolution = identity_scope_resolution(
        agent,
        normalized,
        explicit_keys=("run_id", "from_run_id", "agent_id"),
    )
    run_id = str(resolution.effective.get("agent_id") or current_subagent_run_id(agent)).strip()
    if not run_id:
        return _capability_error(
            "缺少 run_id；runner 内会自动使用当前 run id。",
            error_code="TOOL_PARAMETER_REQUIRED",
        )
    manager = getattr(agent, "subagents", None)
    try:
        task = manager.load(run_id)
    except (AttributeError, FileNotFoundError):
        return _capability_error(
            f"run_id 不存在: {run_id}",
            error_code="TOOL_INVALID_ARGUMENTS",
        )
    if is_self_authorized_root_task(task):
        return _capability_error(
            "root run 不走 capability_request；root 当前不应缺能力，请使用现有工具、调度下级或说明暂不支持。",
            error_code="TOOL_NOT_ALLOWED",
        )
    requested_tools, requested_mcp_tools = canonical_capability_tool_request_fields(
        agent,
        task,
        string_list(normalized.get("requested_tools"), TOOL_TEXT_LIST_OPTIONS),
        string_list(normalized.get("requested_mcp_tools"), TOOL_TEXT_LIST_OPTIONS),
    )
    normalized["requested_tools"] = requested_tools
    normalized["requested_mcp_tools"] = requested_mcp_tools
    problem = str(normalized.get("problem") or "").strip()
    if not problem:
        return _capability_error(
            "缺少 problem；必须说明当前被什么能力缺口阻塞。",
            error_code="TOOL_PARAMETER_REQUIRED",
        )
    if not capability_request_declares_target(record_params := _record_params(normalized, problem)):
        return _missing_capability_target_error()
    from ..common.owner_memory import CHILD_MEMORY_REFUSAL, CHILD_MEMORY_WRITE_DENIED
    from ..subagents.capability_scope import child_memory_request_denied

    if child_memory_request_denied(manager, task, record_params):
        return _capability_error(CHILD_MEMORY_REFUSAL, error_code=CHILD_MEMORY_WRITE_DENIED)
    return CapabilityRequestToolInput(
        run_id=run_id,
        params=record_params,
        scope_resolution=resolution,
    )


# LLM: Keep the corrective schema hint at the input boundary; callers and
# auto-grant must not duplicate or parse this user-facing prose.
# 函数用途: 返回空授权目标的统一参数错误，并告诉模型应填写哪些结构化字段。
def _missing_capability_target_error() -> ToolHandlerOutcome:
    return _capability_error(
        "能力申请没有结构化授权目标；请在 requested_tools、requested_mcp_tools、"
        "requested_skills、requested_commands、path_scope、cwd_scope 或 network_scope "
        "中至少填写一项。工具名必须使用当前目录中的精确名称，不能只在 problem 或 "
        "needed_capability 里描述。",
        error_code="TOOL_PARAMETER_REQUIRED",
    )


def _record_params(params: dict[str, object], problem: str) -> RecordCapabilityRequestParams:
    requested_commands = string_list(params.get("requested_commands"), TOOL_TEXT_LIST_OPTIONS)
    requested_tools = string_list(params.get("requested_tools"), TOOL_TEXT_LIST_OPTIONS)
    needed = _needed_capability(params, requested_tools, requested_commands)
    return RecordCapabilityRequestParams(
        problem=problem,
        needed_capability=needed,
        expected_output=str(params.get("expected_output") or ""),
        capability_type=_capability_type(params, requested_tools, requested_commands),
        tried=string_list(params.get("tried"), TOOL_TEXT_LIST_OPTIONS),
        evidence=string_list(params.get("evidence"), TOOL_TEXT_LIST_OPTIONS),
        constraints=_string_dict(params.get("constraints")),
        requested_tools=requested_tools,
        requested_skills=string_list(params.get("requested_skills"), TOOL_TEXT_LIST_OPTIONS),
        requested_mcp_tools=string_list(params.get("requested_mcp_tools"), TOOL_TEXT_LIST_OPTIONS),
        requested_commands=requested_commands,
        cwd_scope=string_list(params.get("cwd_scope"), TOOL_TEXT_LIST_OPTIONS),
        path_scope=string_list(params.get("path_scope"), TOOL_TEXT_LIST_OPTIONS),
        network_scope=string_list(params.get("network_scope"), TOOL_TEXT_LIST_OPTIONS),
        output_budget=_object_dict(params.get("output_budget")),
        risk_level=str(params.get("risk_level") or ""),
        alternatives_attempted=string_list(params.get("alternatives_attempted"), TOOL_TEXT_LIST_OPTIONS),
        escalation_target=str(params.get("escalation_target") or "parent"),
    )


def _capability_params(params: dict[str, object]) -> dict[str, object]:
    return dict(params)


def _needed_capability(params: dict[str, object], tools: list[str], commands: list[str]) -> str:
    explicit = str(params.get("needed_capability") or "").strip()
    if explicit:
        return explicit
    if "controlled_exec" in tools:
        return "controlled_exec"
    if commands:
        return "shell"
    return "capability"


def _capability_type(params: dict[str, object], tools: list[str], commands: list[str]) -> str:
    explicit = str(params.get("capability_type") or "").strip()
    if explicit:
        return explicit
    if commands or "controlled_exec" in tools:
        return "shell"
    return "generic"


def _string_dict(value: object) -> dict[str, str]:
    parsed = _object_dict(value)
    return {key: str(item) for key, item in parsed.items() if str(item).strip()}


def _object_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


# LLM: schema 只声明现有申请字段；包引用与 Skill 共用 requested_skills，解析和授权仍由父级快照负责。
# 函数用途: 返回模型可见的能力申请参数说明，不创建授权、不写任务或安装状态。
def _capability_request_input_schema() -> dict[str, object]:
    string_list_schema = {"type": "array", "items": {"type": "string"}}
    properties: dict[str, object] = {
        "problem": {"type": "string", "description": "写清楚为什么现有工具不能继续；不要只写需要工具。"},
        "needed_capability": {"type": "string", "description": "具体能力名，如 network_api、browser_login、skill:xxx 或 internal_tool。"},
        "capability_type": {
            "type": "string",
            "enum": ["shell", "tool", "skill", "mcp", "network", "generic"],
            "description": "能力分类，用于父级路由。",
        },
        "requested_tools": {
            **string_list_schema,
            "description": (
                "真正需要父级授权的工具名。若填写的是父级快照中唯一命中的 MCP 短名，"
                "宿主会把它规范到 requested_mcp_tools；重名或未知时不会猜。"
            ),
        },
        "requested_skills": {
            **string_list_schema,
            "description": (
                "任务确实需要的 Skill 名或 stable_id；能力包须填写 capability:<package_id>。"
                "裸包名和包内资源路径不能替代包 stable_id。"
            ),
        },
        "requested_mcp_tools": {
            **string_list_schema,
            "description": (
                "需要父级接入的 MCP 工具名。可填写完整 mcp__server__tool 名；若只知道 tool 短名，"
                "宿主仅在直属父级快照中存在唯一精确同名项时规范化，重名或未知时不会猜。"
            ),
        },
        "requested_commands": {**string_list_schema, "description": "需要授权的命令或命令前缀。"},
        "cwd_scope": {**string_list_schema, "description": "命令工作目录范围。"},
        "path_scope": {**string_list_schema, "description": "需要读写的路径范围。"},
        "network_scope": {**string_list_schema, "description": "需要访问的网络主机或域范围。"},
        "expected_output": {"type": "string", "description": "父级处理后应返回的结果、证据、审批或失败原因。"},
        "tried": {**string_list_schema, "description": "已经尝试过的安全方案。"},
        "evidence": {**string_list_schema, "description": "证明能力缺口的证据引用。"},
        "constraints": {"type": "object", "additionalProperties": {"type": "string"}, "description": "授权需要遵守的约束。"},
        "output_budget": {"type": "object", "description": "输出预算的结构化要求。"},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"], "description": "风险等级；删除、网络写入或越界访问至少 medium。"},
        "alternatives_attempted": {**string_list_schema, "description": "已经尝试的替代路径。"},
        "escalation_target": {"type": "string", "description": "升级目标，默认 parent。"},
    }
    return {
        "type": "object",
        "properties": properties,
        "required": ["problem"],
        "additionalProperties": False,
    }


# LLM: runtime transition 是工具宿主的结构化控制事实；只有自动授权真的改变了
# canonical grant 时才发布。普通 OPEN 申请不能伪造一个会立即续跑的刷新边界。
# 函数用途: 生成能力申请成功回执，并在授权已生效时要求下一工作片重建工具快照。
def _capability_ok(
    payload: dict[str, object],
    *,
    refresh_runtime: bool = False,
) -> ToolHandlerOutcome:
    result_envelope: dict[str, object] = {}
    if refresh_runtime:
        result_envelope["runtime_transition"] = {
            "kind": "context_refresh",
            "reason": "capability_grant_applied",
            "resume": "next_durable_slice",
        }
    return ToolHandlerOutcome(
        _TOOL_NAME,
        True,
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
        result_envelope=result_envelope,
    )


# LLM: 本工具所有失败回执的唯一出口，都在 record_capability_request 写账之前；固定 effect_outcome=not_started，
#   让工具操作账落 failed、不进 UNKNOWN 收口。以后若新增写账后的失败，不能复用本函数。
# 函数用途: 生成带精确错误码的能力申请拒绝回执，模型可按错误码改参数后重新申请。
def _capability_error(message: str, *, error_code: str) -> ToolHandlerOutcome:
    # A missing classification falls back to UNKNOWN_ERROR and tells the model to
    # give up.  Capability failures are all typed parameter, scope, or lookup facts.
    # 这些拒绝都发生在写申请账之前，声明 not_started，操作账才会落 failed 而不是“结果未知”（C1 实测）。
    return ToolHandlerOutcome(_TOOL_NAME, False, message, error_code=error_code, effect_outcome="not_started")
