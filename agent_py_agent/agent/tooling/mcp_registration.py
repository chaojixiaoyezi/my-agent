
# LLM: MCP 代理冻结连接并逐次复查权限；完整业务失败与传输未知分开落原账，联测操作结算、共享视图和激活撤销。
# 模块用途: 将远端工具接到原执行链，保留完整失败回执，阻止旧代理追随重连，未知清理不改报成功。
from __future__ import annotations

"""把 MCP server 发现的工具动态注册进 my-agent 的 ToolRegistry。

职责（对接 ``mcp_client.MCPStdioClient`` 与 ``registry.ToolRegistry``）：
1. 读 config 的 ``mcp_servers`` 段，逐个连接 server（起子进程 + 握手 + tools/list）。
2. 把每个发现的 MCP 工具包成一个 ``BaseTool``，名字加 ``mcp__<server>__<tool>`` 前缀防冲突，
   并把 MCP ``inputSchema`` 规范化为唯一 ``ToolModelSpec.input_schema``。
3. 模型调用该工具时，handler 把 arguments 转发给 server 的 ``tools/call``，结果转成
   ``ToolHandlerOutcome``。

严格约束落地：
- 惰性/可选：``mcp_servers`` 为空（默认）时 ``register_mcp_servers`` 直接返回，不起任何子进程。
- 不破坏现有工具：只新增 ``mcp__*`` 前缀工具；某 server 连不上只记日志跳过，不影响其他工具。
- server 异常不崩主流程：连接异常被捕获转日志；调用异常转结构化 ``ToolHandlerOutcome`` 错误。
- 凭证脱敏：复用 ``mcp_client.sanitize_credentials``。

effect 边界：MCP 工具属于外部执行边界，未声明 effect 时一律按 ``dangerous`` 进入统一
Tool Gateway。部署者只能通过 ``mcp_servers.<server>.tool_effects`` 逐工具显式声明
``read_only``/``mutating``/``dangerous``；MCP server 自报 metadata 不具授权效力。这样未知
工具不会再伪装成只读绕过幂等与审批绑定。

目录披露边界：普通 MCP 默认使用 ``catalog_category=mcp``，继续经 ``tool_search`` 渐进披露；
部署者可为需要首轮直接可见的受控服务声明独立分类。分类只影响模型目录，不改变 owner、effect、审批或执行权限。
"""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from ..common.log_redaction import redact_sensitive_value
from ..plugin_observation import OBSERVATION_CANDIDATE_UNKNOWN, OBSERVATION_STALE
from .input_schema import canonicalize_tool_input_schema
from .mcp_client import (
    HOST_IDENTITY_OWNER_READONLY,
    MCPError,
    MCPServerConfig,
    MCPStdioClient,
    MCPToolInfo,
    sanitize_credentials,
    stop_owned_mcp_client,
)
from .mcp_declarations import (
    MCPDeclarationError,
    MCPPublication,
    ResolvedServerDeclarations,
    resolve_server_declarations,
)
from .mcp_transport import MCPTransport
from .models import (
    ApprovalPolicy,
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolInvocationContext,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
    tool_effect_for_runtime_policy,
)
from .observation_binding import ObservationBinding
from .process_session_cleanup import ProcessSessionCleanupError

logger = logging.getLogger(__name__)

# 只由可信宿主装配；协议客户端继续负责原有连接、发布与清理合同。
MCPClientFactory = Callable[[MCPServerConfig], MCPStdioClient]

# 工具名前缀：mcp__<server>__<tool>。双下划线分隔，server/tool 各自做字符清洗，
# 避免与内置工具名冲突，也避免 server 名含特殊字符破坏渲染/解析。
_NAME_PREFIX = "mcp"
_NAME_SEP = "__"

# 工具名只允许 [a-z0-9_]（与内置工具命名风格一致，对齐 native tool_use 名校验）。
_NAME_SANITIZE = re.compile(r"[^a-z0-9_]+")

def sanitize_name_component(text: str) -> str:
    """把 server / tool 名清洗成 ``[a-z0-9_]`` 片段，供拼工具名用。"""
    lowered = str(text or "").strip().lower()
    cleaned = _NAME_SANITIZE.sub("_", lowered).strip("_")
    return cleaned or "x"


def mcp_tool_name(server_name: str, tool_name: str) -> str:
    """拼出带前缀的 my-agent 工具名：``mcp__<server>__<tool>``。"""
    return _NAME_SEP.join(
        (_NAME_PREFIX, sanitize_name_component(server_name), sanitize_name_component(tool_name))
    )


# LLM: 目录参数只是完整 MCP Schema 的展示投影，不能再成为执行或 provider 校验事实源。
# 函数用途: 从 MCP properties 提取字段说明，供普通工具目录显示。
def mcp_schema_parameters(input_schema: dict[str, Any]) -> dict[str, str]:
    parameters: dict[str, str] = {}
    if not isinstance(input_schema, dict):
        return parameters
    properties = input_schema.get("properties")
    if not isinstance(properties, dict):
        return parameters
    for raw_name, prop in properties.items():
        name = str(raw_name)
        if isinstance(prop, dict):
            description = str(prop.get("description") or "")
        else:
            description = ""
        parameters[name] = description
    return parameters


# LLM: Schema 只在固定连接存活时暴露，执行走统一 effect/approval 门；完整 isError 只证明本次失败，不证明外部变更回滚。
# 类用途: 把远端工具映射为受控代理，分别报告业务失败和无法确认结果的通信异常。
class MCPProxyTool(BaseTool):
    """一个把调用转发给某 MCP server ``tools/call`` 的代理工具。

    ``execute`` 把模型传来的 dict 参数（去掉内部 ``tool`` 字段）转发给 server，
    再把结果归一化成 ``ToolHandlerOutcome``。server 自报的工具错（isError=true）
    映射成非自动重试的 ``error_code=TOOL_RUNTIME_ERROR``（保留 ``reported_error_code=MCP_REMOTE_ERROR``）
    与确定失败事实；客户端层异常按其 ``MCPError.code`` 保留具体 ``reported_error_code``。
    """

    # LLM: 可选 transport 是发现时的原实例，不能执行时重取新连接；本次调用权限不能保存在共享 proxy 上。
    # 函数用途: 绑定工具声明、策略与原服务连接，不发请求或启动进程。
    def __init__(
        self,
        client: MCPStdioClient,
        remote_tool: str,
        model_spec: ToolModelSpec,
        runtime_policy: ToolRuntimePolicy,
        *,
        transport: MCPTransport | None = None,
    ):
        self.client = client
        self.remote_tool = remote_tool
        self.model_spec = model_spec
        self.runtime_policy = runtime_policy
        self.transport = transport
        # 观察绑定：插件子类按安装描述在构造时算出；普通 MCP 工具由注册层在发布前按逐工具声明设置一次；None 表示执行链完全不变
        self.observation_binding: ObservationBinding | None = self._initial_observation_binding()

    # LLM: 构造钩子：普通 MCP 代理的声明来自注册层的逐工具表（_declared_proxy 发布前赋值），构造时没有来源，返回 None；
    #   插件代理重写它按 manifest 构造。决策点的自动执行规划只读公开属性 observation_binding，两种代理同一属性。
    # 函数用途: 构造时的初始观察绑定。
    def _initial_observation_binding(self) -> ObservationBinding | None:
        return None

    # LLM: 只读原连接，不自动重启或跟随新的 current；目录可见不代替真正发送前的激活和任务权限检查。
    # 函数用途: 隐藏已断开的原代理，防止新连接让旧工具声明重新可用。
    def availability(self) -> ToolAvailability:
        if self.client.is_running():
            try:
                if self.transport is None or self.client.connection() is self.transport:
                    return ToolAvailability.ready()
            except MCPError:
                pass
        return ToolAvailability.unavailable("MCP stdio server 当前未运行")

    # LLM: 只读原连接的内存状态（is_running 与连接身份），不启动进程、不建连接；不可用时用具体码 MCP_CONNECTION_CLOSED 供执行器放进 reported_error_code。
    # 函数用途: 审批前/批准后执行前复核原 MCP 连接是否还在。
    def precheck_availability(self) -> ToolAvailability:
        availability = self.availability()
        if availability.available:
            return availability
        return ToolAvailability.unavailable(availability.reason, error_code="MCP_CONNECTION_CLOSED")

    # LLM: 无上下文入口保留原 BaseTool 接口；正式执行应由 executor 使用 execute_scoped 注入本次权限。
    # 函数用途: 执行直接调用，复用同一结果处理链，不生成权限或任务身份。
    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        return self._execute(params, None)

    # LLM: 原执行权限按调用传到排队后发送处；保留 canonical 块和托管清理异常事实，不能存入共享实例或改写为清理成功。
    # 函数用途: 沿原 executor 上下文调用固定工具连接，返回内容或结构化失败。
    def execute_scoped(self, params: dict[str, Any], context: ToolInvocationContext) -> ToolHandlerOutcome:
        return self._execute(params, context)

    # LLM: 普通 MCP 不因服务自述能力获得宿主路径；只有受控插件子类可投影已声明支持的逐次上下文。
    # 函数用途: 保持普通外部 MCP 的请求不携带宿主元数据。
    def _request_meta(self, context: ToolInvocationContext | None) -> dict[str, object] | None:
        return None

    # LLM: 两入口共用执行链；完整 CallToolResult 的 isError 按失败结算，不声称未执行；传输与清理异常仍保留未知。有观察绑定时
    #   走 ObservationBinding.execute（发送前复核、成功结果铸 ID、提供方拒绝提升为结构化码），没有绑定就原样发送。
    # 函数用途: 向固定连接发送本次参数和权限，保留可读失败回执，使原操作可查询且不阻塞后续独立调用。
    def _execute(self, params: dict[str, Any], context: ToolInvocationContext | None) -> ToolHandlerOutcome:
        if self.observation_binding is None:
            return self._execute_with_meta(params, context, None)
        outcome = self.observation_binding.execute(params, context, self._execute_with_meta)
        return self._finalize_observation_outcome(outcome)

    # 函数用途: 读取宿主策略解析出的副作用等级（仅取宿主配置/安装声明，绝不读取远端返回文本）。
    def _resolved_effect(self) -> str:
        resolver = getattr(self.runtime_policy, "effect_resolver", None)
        effect = str(getattr(resolver, "default_effect", "") or "").strip()
        if effect in {"read_only", "mutating", "dangerous"}:
            return effect
        declared = getattr(self, "_declared_effect", None)
        if callable(declared):
            candidate = str(declared() or "").strip()
            if candidate in {"read_only", "mutating", "dangerous"}:
                return candidate
        return "dangerous"

    # 函数用途: 为候选过期或不存在（发送前拦截或提供方按代次拒绝）补齐统一的零副作用说明与重新观察建议。
    def _finalize_observation_outcome(self, outcome: ToolHandlerOutcome) -> ToolHandlerOutcome:
        if outcome.ok or outcome.reported_error_code not in {OBSERVATION_STALE, OBSERVATION_CANDIDATE_UNKNOWN}:
            return outcome
        envelope = dict(outcome.result_envelope)
        envelope["error_details"] = {
            "stage": "observation_recheck",
            "reported_cause": outcome.reported_error_code,
            "resolved_effect": self._resolved_effect(),
            "side_effect_state": "not_started",
        }
        return replace(
            outcome,
            result_envelope=envelope,
            next_action=(
                "候选快照已过期或不存在（effect_outcome=not_started，未触发点击或输入副作用）；"
                "请先调用观察工具（如 observe_window）重新采样当前窗口并改用新生成的 candidate_id，禁止原样重试旧候选。"
            ),
        )

    # 函数用途: 按宿主确认的副作用等级为远端 isError=true 生成下一步建议（远端返回正文仅作外部数据，不作无副作用证明）。
    def _remote_error_next_action(self, resolved_effect: str) -> str:
        if resolved_effect == "read_only":
            return (
                "远端只读 MCP 工具返回错误（MCP_REMOTE_ERROR，effect_outcome=failed）；"
                "请根据错误回执核对查询参数与目标窗口/资源状态后再调整调用，不要原样盲目重复请求。"
            )
        return (
            "远端 MCP 工具返回错误（MCP_REMOTE_ERROR，effect_outcome=failed；远端错误文本不证明外部或桌面状态未改变）。"
            "禁止原样盲目重试；请先调用观察或只读工具（如 observe_window、list_windows 或对应查询接口）核对当前状态并修正参数后再决定下一步。"
        )

    # 函数用途: 按传输层结构化 effect_outcome 区分“未发送拒绝”与“已发送/结果未知”，给出明确的下一步核实动作。
    def _mcp_exception_next_action(self, code: str, effect_outcome: str, resolved_effect: str) -> str:
        if effect_outcome == "not_started":
            return (
                f"本次 MCP 调用在发送前未执行（{code}，effect_outcome=not_started，未产生远端副作用）；"
                "请先核对参数、连接就绪或授权状态并修正后再操作，不要原样盲目重试。"
            )
        if effect_outcome == "unknown" or resolved_effect in {"mutating", "dangerous"}:
            return (
                f"MCP 通信或协议结果未确认（{code}，副作用状态未知）；请求可能已发出，"
                "请先通过观察工具或只读查询核实当前外部/桌面状态与原操作回执，禁止原样盲目重发副作用调用。"
            )
        return (
            f"只读 MCP 调用因通信或协议异常失败（{code}）；"
            "请检查服务连接状态或参数边界后再决定是否重新查询，不要无上限循环重试。"
        )

    # LLM: 唯一的发送主体：过滤 "__" 宿主参数、合并子类逐次 _meta（extra_meta 只能来自宿主复核过的结构化事实，不能来自 arguments），
    #   再走原客户端调用；远端返回文本与 structuredContent 始终视为外部数据，绝不覆盖宿主 effect_outcome 或授予权限。
    # 函数用途: 发出一次 MCP 工具调用并把结果转成结构化三段式工具输出。
    def _execute_with_meta(self, params: dict[str, Any], context: ToolInvocationContext | None,
                           extra_meta: dict[str, object] | None) -> ToolHandlerOutcome:
        arguments = {
            key: value
            for key, value in (params or {}).items()
            if key != "tool" and not key.startswith("__")
        }
        resolved_effect = self._resolved_effect()
        try:
            options = {}
            if self.transport is not None:
                options["transport"] = self.transport
            if context is not None and context.execution_authority_check is not None:
                options["authority_check"] = context.execution_authority_check
            if isinstance(self.client, MCPStdioClient):
                options["parallel_safe"] = (
                    self.runtime_policy.concurrency_policy.mode == "parallel_safe"
                    and tool_effect_for_runtime_policy(self.runtime_policy, arguments) == "read_only"
                )
            request_meta = self._request_meta(context)
            if extra_meta:
                request_meta = {**(request_meta or {}), **extra_meta}
            if request_meta is not None:
                options["request_meta"] = request_meta
            result = self.client.call_tool(self.remote_tool, arguments, **options)
        except ProcessSessionCleanupError as exc:
            return self._error_result(
                "插件原进程清理尚未确认",
                "PROCESS_SESSION_CLEANUP_UNCONFIRMED",
                reported_error_code="PROCESS_SESSION_CLEANUP_UNCONFIRMED",
                effect_outcome="unknown",
                details={"process_cleanup": exc.report},
                error_details={
                    "stage": "cleanup",
                    "reported_cause": "PROCESS_SESSION_CLEANUP_UNCONFIRMED",
                    "resolved_effect": resolved_effect,
                    "side_effect_state": "unknown",
                },
                next_action=(
                    "MCP 关联进程清理尚未确认（effect_outcome=unknown，可能已产生外部副作用）；"
                    "请先核对原操作回执与目标状态，禁止原样重放或重复启动。"
                ),
            )
        except MCPError as exc:
            side_effect_state = exc.effect_outcome or (
                "not_started" if resolved_effect == "read_only" else "unknown"
            )
            stage = "pre_call" if exc.effect_outcome == "not_started" else "transport"
            mapped_code = self._mapped_mcp_error_code(exc.code)
            safe_summary = sanitize_credentials(str(exc or "").strip() or exc.code or type(exc).__name__)[:400]
            return self._error_result(
                str(exc),
                mapped_code,
                reported_error_code=exc.code,
                effect_outcome=exc.effect_outcome,
                details=exc.diagnostic_projection(),
                error_details={
                    "stage": stage,
                    "exception_type": type(exc).__name__,
                    "summary": safe_summary,
                    "reported_cause": exc.code,
                    "resolved_effect": resolved_effect,
                    "side_effect_state": side_effect_state,
                },
                next_action=self._mcp_exception_next_action(
                    exc.code, exc.effect_outcome, resolved_effect
                ),
            )
        except Exception as exc:  # 兜底：任何意外异常都转结构化错误，绝不向上崩主循环。
            logger.exception("MCP 工具 %s 调用出现未预期异常", self.model_spec.name)
            summary = sanitize_credentials(f"{type(exc).__name__}: {str(exc)[:240]}")
            return self._error_result(
                f"MCP 工具调用异常：{summary}",
                "TOOL_RUNTIME_ERROR",
                reported_error_code="TOOL_RUNTIME_ERROR",
                effect_outcome="unknown",
                error_details={
                    "stage": "execution",
                    "exception_type": type(exc).__name__,
                    "resolved_effect": resolved_effect,
                    "side_effect_state": "unknown",
                },
                next_action=(
                    f"MCP 代理调用出现未预期异常（{type(exc).__name__}，effect_outcome=unknown，无法排除已产生副作用）；"
                    "请先通过观察或只读工具核实当前目标状态，禁止原样盲目重试。"
                ),
            )

        content = sanitize_credentials(str(result.get("content") or ""))
        response_data: dict[str, Any] = {"result": content}
        failed = bool(result.get("isError"))
        if failed:
            response_data["error"] = content or "MCP 工具返回错误"
        if isinstance(result.get("content_blocks"), list):
            response_data["content"] = redact_sensitive_value(result["content_blocks"])
        if result.get("structuredContent") is not None:
            response_data["structuredContent"] = redact_sensitive_value(
                result["structuredContent"]
            )
        if not failed:
            return ToolHandlerOutcome(
                self.model_spec.name,
                True,
                json.dumps(response_data, ensure_ascii=False),
            )
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            json.dumps(response_data, ensure_ascii=False),
            error_code="TOOL_RUNTIME_ERROR",
            reported_error_code="MCP_REMOTE_ERROR",
            effect_outcome="failed",
            result_envelope={
                "error_details": {
                    "stage": "remote_is_error",
                    "reported_cause": "MCP_REMOTE_ERROR",
                    "resolved_effect": resolved_effect,
                    "side_effect_state": "failed",
                }
            },
            next_action=self._remote_error_next_action(resolved_effect),
        )

    def _mapped_mcp_error_code(self, mcp_code: str) -> str:
        if mcp_code == "MCP_CONNECTION_CLOSED":
            revoked_fn = getattr(self, "_activation_revoked", None)
            is_closed_fn = getattr(self.client, "is_closed", None)
            permanently_closed = (
                (callable(revoked_fn) and bool(revoked_fn()))
                or (callable(is_closed_fn) and bool(is_closed_fn()))
                or getattr(self.client, "deactivated", False) is True
            )
            return "TOOL_UNAVAILABLE" if permanently_closed else "TOOL_EXECUTION_FAILED"
        return _ERROR_CODE_MAP.get(mcp_code, "TOOL_RUNTIME_ERROR")

    # LLM: 发送事实只接受 transport 的结构化结论；未发送拒绝不得记 UNKNOWN，已启动 writer 和清理异常不能改成未发生。
    # 函数用途: 返回 MCP 失败、精确清理信息与原操作账所需的执行边界，不暴露配置或完整进程记录。
    def _error_result(
        self,
        message: str,
        error_code: str,
        *,
        details: dict | None = None,
        effect_outcome: str = "",
        reported_error_code: str = "",
        error_details: dict[str, Any] | None = None,
        next_action: str = "",
    ) -> ToolHandlerOutcome:
        envelope: dict[str, Any] = {
            key: details[key]
            for key in ("diagnostic", "mcp_error", "details_truncated")
            if details is not None and key in details
        }
        if error_details:
            envelope["error_details"] = dict(error_details)
        return ToolHandlerOutcome(
            self.model_spec.name,
            False,
            json.dumps({"error": message, **(details or {})}, ensure_ascii=False),
            error_code=error_code,
            reported_error_code=reported_error_code,
            effect_outcome=effect_outcome,
            result_envelope=envelope,
            next_action=next_action,
        )


# MCPError.code → my-agent 错误码。让模型拿到正确的可重试/恢复语义：
# 超时/断连可重试；配置/协议错不应原样空转重试。
_ERROR_CODE_MAP = {
    "MCP_CANCELLED": "CANCELLED",
    "MCP_TIMEOUT": "TOOL_TIMEOUT",
    "MCP_CONNECTION_CLOSED": "TOOL_EXECUTION_FAILED",
    "MCP_PROTOCOL_ERROR": "TOOL_RUNTIME_ERROR",
    "MCP_REMOTE_ERROR": "TOOL_RUNTIME_ERROR",
    "MCP_SERVER_START_FAILED": "TOOL_UNAVAILABLE",
    "MCP_CONFIG_INVALID": "TOOL_UNAVAILABLE",
    "PLUGIN_ACTIVATION_UNAVAILABLE": "TOOL_UNAVAILABLE",
    "MCP_ERROR": "TOOL_RUNTIME_ERROR",
}


# LLM: Schema 先编译，effect 来自宿主声明，transport 固定发现实例；非法声明不能降级透传或改绑新连接。
# 函数用途: 构造进入统一权限和工具执行链的代理，参数与效果继续以原 canonical 声明为准。
def build_proxy_tool(
    client: MCPStdioClient,
    server_name: str,
    info: MCPToolInfo,
    *,
    effect: str = "dangerous",
    catalog_category: str = "mcp",
    transport: MCPTransport | None = None,
) -> MCPProxyTool:
    raw_schema = info.input_schema if isinstance(info.input_schema, dict) else {}
    canonical_schema = canonicalize_tool_input_schema(raw_schema)
    upstream_description = info.description or f"工具 {info.name}"
    description = (
        f"管理员配置的外部 MCP 服务 '{server_name}' 提供的 '{info.name}' 能力。"
        f"{upstream_description}"
    )
    model_spec = ToolModelSpec(
        name=mcp_tool_name(server_name, info.name),
        description=sanitize_credentials(description),
        input_schema=canonical_schema,
        hints=ToolModelHints(
            category=catalog_category,
            use_cases=tuple(_mcp_use_cases(server_name, info.name, effect)),
            avoid_when=("该外部能力与当前任务无关时不要调用",),
            keywords=tuple(_mcp_keywords(server_name, info.name, effect)),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy(effect),
        idempotency_policy=IdempotencyPolicy(
            "operation" if effect in {"mutating", "dangerous"} else ""
        ),
        concurrency_policy=ConcurrencyPolicy(
            "parallel_safe" if effect == "read_only" else "serial"
        ),
        resource_scopes=ResourceScopePolicy(
            mode="declared",
            static_scopes=(f"mcp:{server_name}:{info.name}",),
        ),
        output_policy=OutputPolicy(trust="external_data"),
    )
    return MCPProxyTool(client, info.name, model_spec, runtime_policy, transport=transport)


def _mcp_use_cases(server_name: str, tool_name: str, effect: str) -> list[str]:
    cases = [f"调用管理员已接入的外部 MCP 服务 '{server_name}' 提供的 {tool_name} 能力"]
    if effect == "read_only":
        cases.append("通过已接入的外部服务读取或查询信息，不产生修改")
    elif effect == "mutating":
        cases.append("通过已接入的外部服务执行明确授权的修改")
    return cases


def _mcp_keywords(server_name: str, tool_name: str, effect: str) -> list[str]:
    keywords = ["mcp", "外部工具", "外部服务", "已接入", server_name, tool_name]
    if effect == "read_only":
        keywords.extend(["读取", "查询", "只读"])
    elif effect == "mutating":
        keywords.extend(["修改", "写入"])
    return keywords


def parse_mcp_servers(raw: object, *, default_timeout: float | None = None) -> list[MCPServerConfig]:
    """从 config 的 ``mcp_servers`` 值解析出 server 配置列表。

    接受 ``{name: {command,args,env,...}}`` 映射；非法条目记日志跳过（不影响其他 server）。
    返回空列表表示「没有要连的 server」（惰性零开销路径）。
    """
    if not raw or not isinstance(raw, dict):
        return []
    configs: list[MCPServerConfig] = []
    for name, cfg in raw.items():
        try:
            configs.append(MCPServerConfig.from_mapping(str(name), cfg, default_timeout=default_timeout))
        except MCPError as exc:
            logger.warning("跳过非法 MCP server 配置 '%s'：%s", name, exc)
    return configs


# LLM: 身份owner只取宿主构造注册表时冻结的规范owner（core 按本 Agent 配置解析的 plugin_owner），不读 raw 配置、插件、
#   模型或子代理参数；条目未显式 owner_readonly 时不绑定，客户端也就不发放任何凭据；取不到规范owner即不发放（失败关闭）。
# 函数用途: 为显式开启身份模式的全局 MCP 条目取得本注册表的规范 owner。
def _host_identity_owner(registry: Any, config: MCPServerConfig) -> Any:
    from ..user_space.owner_resolver import OwnerHomeResult

    if config.host_identity_mode != HOST_IDENTITY_OWNER_READONLY:
        return None
    owner = getattr(registry, "_plugin_owner", None)
    return owner if type(owner) is OwnerHomeResult else None


# LLM: Issue #213：只读身份同样只取宿主构造注册表时冻结的规范 owner（core 按本 Agent 配置解析的 plugin_owner），
#   且其规范 owner_id 必须等于本注册表计数与隔离所用的 operation_owner_id；取不到或不一致即不绑定（失败关闭），
#   不读 raw 配置、插件、模型或子代理参数。与 host_identity_mode 无关：所有普通全局条目都按本 owner 注入。
# 函数用途: 为普通全局 MCP 条目取得本注册表核实过的调用者规范身份。
def _host_owner_identity(registry: Any) -> Any:
    from ..user_space.owner_resolver import OwnerHomeResult, OwnerIdentity

    owner = getattr(registry, "_plugin_owner", None)
    if type(owner) is not OwnerHomeResult or type(owner.identity) is not OwnerIdentity:
        return None
    return owner.identity if owner.owner_id == getattr(registry, "operation_owner_id", None) else None


# LLM: 初次发现/恢复共用原 transport；工厂只由可信宿主注入，raw server 配置不能伪造内部字段或绕过权限链。
# 函数用途: 用宿主工厂启动声明的 MCP 服务并注册工具，保留暂时失败的客户端供后续运行恢复。
def register_mcp_servers(
    registry: Any,
    mcp_servers: object,
    *,
    host_credential_env_names: frozenset[str] = frozenset(),
    mcp_client_factory: MCPClientFactory | None = None,
    default_timeout: float | None = None,
) -> list[MCPStdioClient]:
    """连接所有配置的 MCP server，把已发现的工具注册进 ``registry``。

    返回每个合法配置对应的 ``MCPStdioClient``，包括本次启动失败的 client。失败连接没有
    工具可见，但必须保留同一个结构化配置，供后续 run 边界按退避策略重新连接；否则一次
    短暂启动故障会永久删掉该 server，直到整个 Agent 进程重启。调用方负责统一 ``stop()``。
    若 ``mcp_servers`` 为空则直接返回空列表，**不启动任何子进程**（零开销）。
    可选工厂只替换客户端构造，不进入 MCP 配置或模型 Schema，也不替代原生命周期合同。
    """
    clients = build_mcp_clients(
        registry, mcp_servers, host_credential_env_names=host_credential_env_names,
        mcp_client_factory=mcp_client_factory, default_timeout=default_timeout,
    )
    try:
        for client in clients:
            transport = None
            try:
                transport = client.start()
                registered = refresh_registered_mcp_client(registry, client, transport=transport)
            except MCPError as exc:
                _note_unavailable(client, exc)
                logger.warning(
                    "MCP server '%s' 连接失败，跳过：%s", client.config.name, exc,
                )
                if transport is not None:
                    disconnect_failed_mcp_transport(client, transport)
                continue
            except Exception:
                logger.exception("MCP server '%s' 连接出现未预期异常，跳过", client.config.name)
                if transport is not None:
                    disconnect_failed_mcp_transport(client, transport)
                continue
            logger.info("MCP server '%s' 已连接，注册 %d 个工具", client.config.name, registered)
    except BaseException:
        from .registry import _unregister_registry_mcp_proxies

        _unregister_registry_mcp_proxies(registry, clients)
        for client in clients:
            stop_owned_mcp_client(client)
        raise
    return clients


def build_mcp_clients(
    registry: Any,
    mcp_servers: object,
    *,
    host_credential_env_names: frozenset[str] = frozenset(),
    mcp_client_factory: MCPClientFactory | None = None,
    default_timeout: float | None = None,
) -> list[MCPStdioClient]:
    """只构造客户端，宿主先认领连接代次再启动进程。"""
    configs = parse_mcp_servers(mcp_servers, default_timeout=default_timeout)
    if not configs:
        return []

    factory = MCPStdioClient if mcp_client_factory is None else mcp_client_factory
    owner_identity = _host_owner_identity(registry)
    clients: list[MCPStdioClient] = []
    try:
        for config in configs:
            config = replace(config, host_credential_env_names=frozenset(host_credential_env_names),
                             host_identity_owner=_host_identity_owner(registry, config),
                             host_owner_identity=owner_identity,
                             runtime_owner_id=getattr(registry, "operation_owner_id", ""))
            try:
                clients.append(factory(config))
            except Exception as exc:
                if mcp_client_factory is None:
                    raise
                logger.warning("MCP server '%s' 客户端工厂构造失败，跳过（error_type=%s）",
                               config.name, type(exc).__name__)
    except BaseException:
        for client in clients:
            stop_owned_mcp_client(client)
        raise
    return clients


# LLM: 错误收尾只能清理原 transport；异常不能中断其他服务装配，未知仍由原客户端保留，不新建替代连接。
# 函数用途: 隔离单个 MCP 服务的清理失败，保持核心和其他服务可用。
def disconnect_failed_mcp_transport(client: MCPStdioClient, transport: MCPTransport) -> None:
    try:
        receipt = client.disconnect(transport=transport)
        if not receipt.confirmed:
            logger.warning("MCP server '%s' 原连接清理未确认", client.config.name)
    except Exception as exc:
        logger.warning("MCP server '%s' 原连接清理异常：%s", client.config.name, type(exc).__name__)


# LLM: 所有分页来自固定连接；发布在客户端生命周期锁内复核该连接，纯目录替换不能反向获取 prepare 锁。
# 函数用途: 刷新一个 MCP 服务的工具目录；停用或重连已使候选失效时拒绝发布。
def refresh_registered_mcp_client(
    registry: Any,
    client: MCPStdioClient,
    *,
    transport: MCPTransport,
    publish: Callable[[dict[str, MCPProxyTool]], tuple[int, tuple[str, ...]] | None] | None = None,
) -> int:
    tools = client.list_tools(transport=transport)
    try:
        declarations = resolve_server_declarations(client.config, tools)
    except MCPDeclarationError as exc:
        client.publication = MCPPublication("rejected", code=exc.code, reasons=exc.reasons)
        raise
    source = _binding_source(registry, client, transport)
    replacement: dict[str, MCPProxyTool] = {}
    duplicates: list[str] = []
    for info in tools:
        try:
            proxy = build_proxy_tool(
                client,
                client.config.name,
                info,
                effect=client.config.effect_for_tool(info.name),
                catalog_category=client.config.catalog_category,
                transport=transport,
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "MCP 工具 Schema 无法安全执行，跳过 server '%s' 的 '%s'：%s",
                client.config.name,
                info.name,
                exc,
            )
            continue
        proxy = _declared_proxy(proxy, declarations, source)
        name = proxy.model_spec.name
        if name in replacement:
            duplicates.append(name)
        else:
            replacement[name] = proxy

    def commit() -> int:
        from .registry import _replace_registry_mcp_shard

        result = (_replace_registry_mcp_shard(registry, client, replacement)
                  if publish is None else publish(replacement))
        if result is None:
            return 0
        registered, conflicts = result
        duplicates.extend(conflicts)
        client.publication = MCPPublication("published", tool_count=registered, notices=declarations.notices)
        return registered

    registered = client.publish_tools(transport, commit)
    for name in duplicates:
        logger.warning("MCP server '%s' 工具名冲突，跳过 '%s'", client.config.name, name)
    return registered


# 类用途: 本次发布里所有观察绑定共用的来源事实：服务名、provider_id、连接代次与复核库。
@dataclass(frozen=True)
class _BindingSource:
    server_name: str
    provider_id: str
    activation_id: str
    repo: object | None


# LLM: MCP 的 activation_id 取本次固定连接的宿主随机串（MCPTransport.connection_id，构造时 uuid4）前 16 位：子进程重启或重连就
#   换代，旧观察自然 stale。不用 ps 出生身份（macOS 只精确到秒、取不到时为空，同一秒重启会撞车），也不做"取不到再退回"的兜底。
#   复核库与插件同源（registry 构造参数 runtime_repo），不新建存储。
# 函数用途: 汇集本次发布的观察绑定来源事实。
def _binding_source(registry: Any, client: MCPStdioClient, transport: MCPTransport) -> _BindingSource:
    connection_id = str(transport.connection_id)
    return _BindingSource(
        server_name=client.config.name, provider_id="mcp:" + client.config.name,
        activation_id=f"mcp:{client.config.name}:{connection_id[:16]}",
        repo=getattr(getattr(registry, "_construction_params", None), "runtime_repo", None),
    )


# LLM: 审批与观察绑定只按核对过的声明设置；没有声明（审批仍是默认 dangerous 且无观察）时原代理原样返回，行为逐字节不变。
#   有绑定的代理要宣告 __operation_id / __run_scope 宿主参数，执行器才会注入身份；绑定在发布前设置一次，不随请求变化。
# 函数用途: 按逐工具声明给代理套上审批模式与观察绑定。
def _declared_proxy(proxy: MCPProxyTool, declarations: ResolvedServerDeclarations, source: _BindingSource) -> MCPProxyTool:
    declared = declarations.tools.get(proxy.remote_tool)
    observes = declared is not None and (declared.observation is not None or declared.observation_ref is not None)
    if declared is None or (declared.approval == "dangerous" and not observes):
        return proxy
    policy = replace(proxy.runtime_policy, approval_policy=ApprovalPolicy(declared.approval))
    binding = None
    if observes:
        kind = (declared.observation or declared.observation_ref).target_kind
        binding = ObservationBinding(
            provider_id=source.provider_id, activation_id=source.activation_id, tool_name=proxy.model_spec.name,
            observation=declared.observation, observation_ref=declared.observation_ref,
            action_tools=declarations.action_tools(kind, lambda name: mcp_tool_name(source.server_name, name)),
            repo=source.repo,
        )
        # 观察工具（observe 类）额外声明截图意愿内部参数：执行器按它把宿主的结构化决定注入 __observation_screenshot，
        # 绑定再转成 _meta 扩展字段；动作工具不需要（只发候选复核上下文）。
        screenshot_param = ("__observation_screenshot",) if declared.observation is not None else ()
        policy = replace(policy, input_policy=ToolInputPolicy(internal_parameters=tuple(dict.fromkeys(
            (*policy.input_policy.internal_parameters, "__operation_id", "__run_scope", *screenshot_param)))))
    declared_proxy = MCPProxyTool(proxy.client, proxy.remote_tool, proxy.model_spec, policy, transport=proxy.transport)
    declared_proxy.observation_binding = binding
    return declared_proxy


# 函数用途: 启动/发现失败时记一条 unavailable 发布事实；声明拒绝已在发布前记成 rejected，不覆盖。
def _note_unavailable(client: MCPStdioClient, exc: MCPError) -> None:
    if getattr(client, "publication", None) is None or client.publication.status != "rejected":
        client.publication = MCPPublication("unavailable", code=str(exc.code))


# LLM: 只读投影：每个 MCP 客户端的服务名、是否在跑、最近一次发布结果（published / rejected / unavailable 与原因码、提醒）。
#   不含命令、环境或路径；插件客户端也在列表里（没经这条发布链的 publication 为 None）。
# 函数用途: 给状态面板和测试一个结构化的 MCP 服务状态清单。
def mcp_server_facts(registry: Any) -> list[dict[str, Any]]:
    facts = []
    for client in tuple(getattr(registry, "_mcp_clients", ()) or ()):
        publication = getattr(client, "publication", None)
        facts.append({"server": client.config.name, "running": bool(client.is_running()),
                      "publication": publication.as_dict() if publication is not None else None})
    return facts
