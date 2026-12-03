# LLM: 工具参数和本轮 ToolChoice 只来自宿主冻结事实；发送与容量共用选择规则，不更改运行时权限。
#   协议只由本模块常量 _NATIVE_PROTOCOL 决定：`tool_protocol` 配置字段已删除（参数减量第 1 批，2026-09-27），
#   不再读取 config，也不再放行 text。
# 模块用途: 固定原生工具协议并渲染模型工具列表，避免工具说明重复堆叠系统提示。
from __future__ import annotations

"""Run-fixed tool protocol capability, selection and provider schema surface."""

from contextlib import AbstractContextManager
from copy import deepcopy
from typing import Any

from ..backends.native_schema_presentation import NativeSchemaPresentation, render_presented_tool
from ..tooling.models import ToolRuntimeSnapshot
from ..tooling.runtime_contracts import ProviderToolCapability, ToolChoice, ToolProtocolSnapshot
from ..tooling.schema_detail import (
    schema_detail_can_read,
    schema_detail_page_budget,
    schema_detail_source_available,
    schema_presentation_scope,
)

_NATIVE_PROTOCOL = "native"


class ToolProtocolSelectionError(RuntimeError):
    """The configured run protocol has no explicitly authorized transport."""

    error_code = "TOOL_PROTOCOL_CAPABILITY_UNAVAILABLE"


# LLM: 只探测 backend 的原生能力，不读任何协议配置；enable_tools 关闭时直接给空工具的 native 快照。
#   探测期间绑定探测记账 scope（账本 + 请求身份），让真实探测请求计入 model_usage；缓存命中时不会进入
#   http 探测循环，因此不会虚增记录。request_id 为空时探测只按 run_id 归属，仍能进 run 累计。
# 函数用途: 在 run 开始前冻结一次工具协议快照；模型不支持原生 tool_use 就报错，不做文本降级。
def select_tool_protocol(agent: object, *, run_id: str, request_id: str = "") -> ToolProtocolSnapshot:
    """Probe once before the run; native is the only supported protocol."""

    config = getattr(agent, "config", None)
    backend = getattr(agent, "backend", None)
    if not bool(getattr(config, "enable_tools", False)):
        # 工具整体关闭:协议标记 native(工具列表为空),不再有 text 降级。
        capability = _declared_capability(
            backend,
            native_supported=True,
            evidence="tools_disabled_for_run",
        )
        return ToolProtocolSnapshot(run_id, _NATIVE_PROTOCOL, capability)

    probe = getattr(backend, "probe_tool_capability", None)
    if callable(probe):
        from ..agent_core.model.call_runtime import model_call_ledger
        from ..backends.provider_headers import ProbeAccountingScope, probe_accounting_scope
        from ..settings.reasoning_effort import request_reasoning_options

        params = getattr(agent, '_current_run_params', None)
        if params is not None and str(getattr(params, 'run_id', '') or '') != str(run_id):
            params = None
        disabled, effort = request_reasoning_options(agent, params, backend, forced=False)
        scope = ProbeAccountingScope(model_call_ledger(agent), request_id=str(request_id or ""), run_id=str(run_id or ""),
                                     thinking_disabled=disabled, reasoning_effort=effort)
        freeze = getattr(type(backend), "probe_tool_protocol_snapshot", None)
        with probe_accounting_scope(scope):
            capability = freeze(backend, run_id=run_id) if callable(freeze) else probe()
        if isinstance(capability, ToolProtocolSnapshot):
            return capability
    else:
        capability = _declared_capability(
            backend,
            native_supported=False,
            evidence="backend_has_no_capability_probe",
        )
    if not isinstance(capability, ProviderToolCapability):
        raise TypeError("backend probe_tool_capability must return ProviderToolCapability")
    if capability.native_supported:
        return ToolProtocolSnapshot(run_id, _NATIVE_PROTOCOL, capability)
    # 删除 text 协议后:probe 未证明 native 支持=该模型无法使用工具,
    # 直接报错。
    # 消息带 evidence 帮助区分"模型没调工具/本地失败/协议失败"等真实原因。
    raise ToolProtocolSelectionError(
        "the run-start provider probe did not prove native tool support "
        f"for this model (evidence={capability.evidence}); coding tasks "
        "require a native tool-use capable model"
    )


def native_tool_use_active(params: object) -> bool:
    """Read the immutable run snapshot; never infer capability mid-run."""

    snapshot = getattr(params, "tool_protocol_snapshot", None)
    if not isinstance(snapshot, ToolProtocolSnapshot):
        raise RuntimeError("tool protocol snapshot is missing from this run")
    return snapshot.source_protocol == _NATIVE_PROTOCOL


# LLM: 仅消费结构化 required-action snapshot 或宿主 ToolChoice，不读模型正文或写运行账；生成和容量检查必须共用。
# 函数用途: 取得本轮真实工具选择，供发送、候选投影和预检使用同一份 schema 裁决。
def model_turn_tool_choice(params: object, tools: list[dict] | None) -> ToolChoice:
    from ..contracts.required_actions import tool_choice_for_required_actions

    snapshot = getattr(params, "effective_contract_snapshot", None)
    if snapshot is not None:
        visible_tools = tools
        if visible_tools is None:
            runtime_snapshot = getattr(params, "tool_runtime_snapshot", None)
            visible_tools = [
                {"name": name}
                for name in sorted(getattr(runtime_snapshot, "available_tool_names", ()) or ())
            ]
        return tool_choice_for_required_actions(snapshot, visible_tools)
    state = getattr(params, "live_archive_state", None)
    candidate = state.get("tool_choice") if isinstance(state, dict) else None
    return candidate if isinstance(candidate, ToolChoice) else ToolChoice.auto("ordinary_tool_turn")


def native_schema_presentation(agent: object, params: object) -> NativeSchemaPresentation:
    """基于本次调用的冻结协议与当前授权，选定浅表、详情和脱表内联能力。"""
    protocol = getattr(params, "tool_protocol_snapshot", None)
    if not isinstance(protocol, ToolProtocolSnapshot) or protocol.source_protocol != _NATIVE_PROTOCOL:
        return NativeSchemaPresentation()
    capability = protocol.capability
    dialect = capability.schema_dialect
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    if not isinstance(snapshot, ToolRuntimeSnapshot) or not schema_detail_can_read(
        snapshot, getattr(params, "allowed_tools", None),
    ):
        return NativeSchemaPresentation(dialect, capability.strict_schema)

    registry = getattr(agent, "tools", None)
    config = getattr(agent, "config", None)
    memo = getattr(params, "_native_tools_memo", None)
    configured = memo.get("presentation_config") if isinstance(memo, dict) else None
    if configured is None or configured[0] is not protocol:
        configured = (protocol, getattr(registry, "catalog_mode", ""),
                      getattr(config, "tool_discovery_cache_pin_enabled", False) is True,
                      schema_detail_page_budget(config))
        if isinstance(memo, dict):
            memo["presentation_config"] = configured
    _protocol, mode, pin_enabled, page_bytes = configured
    choice = model_turn_tool_choice(params, None)
    if choice.mode != "auto" and not (choice.mode == "specific" and choice.tool_name == "tool_search"):
        page_bytes = 0
    state = getattr(params, "live_archive_state", None)
    native_reload = isinstance(state, dict) and state.get("native_schema_reload_for_off_list") is True
    backend = getattr(agent, "backend", None)
    shallow = bool(mode == "compact" and page_bytes and dialect in {"messages", "chat"}
                   and dialect == getattr(backend, "native_schema_dialect", "")
                   and not capability.strict_schema and capability.shallow_schema == "supported"
                   and not native_reload)
    current_evidence = getattr(backend, "native_schema_evidence_is_current", None)
    if shallow and callable(current_evidence):
        shallow = current_evidence(capability)
    return NativeSchemaPresentation(dialect, capability.strict_schema, shallow,
                                    shallow and pin_enabled and capability.off_list_calls == "supported", page_bytes)


def native_tool_presentation_scope(agent: object, params: object) -> AbstractContextManager[None]:
    """把发送端选定的展示合同传给当前 scoped tool_search，不更改其授权。"""
    return schema_presentation_scope(getattr(params, "tool_runtime_snapshot", None),
                                     native_schema_presentation(agent, params))


# LLM: 原生工具只投影同一快照；发现名读取循环有序状态而非set排序，通用授权文字不重复追加，权限仍逐轮过滤。
# 函数用途: 给模型生成本轮可用的原生工具和精确参数，避免每个工具再复制整段系统规则。
def resolve_native_tools(agent: object, params: object) -> list[dict[str, Any]] | None:
    """Render schemas from the immutable runtime snapshot for a native turn."""

    if not native_tool_use_active(params):
        return None
    from ..conversation.tool_discovery import seed_loop_discovery_order
    from ..tooling.tool_search_state import ordered_loop_loaded_tool_names

    registry = getattr(agent, "tools", None)
    snapshot = getattr(params, "tool_runtime_snapshot", None)
    if registry is None or snapshot is None:
        return None
    seed_loop_discovery_order(agent, params)
    specs = registry.model_visible_specs(
        allowed_tools=getattr(params, "allowed_tools", None),
        loaded_tool_names=(ordered_loop_loaded_tool_names(params)
                           if hasattr(params, "loaded_tool_names") else None),
        runtime_snapshot=snapshot,
    )
    presentation = native_schema_presentation(agent, params)
    memo = getattr(params, "_native_tools_memo", None)
    cached = memo.get("entry") if isinstance(memo, dict) else None
    # 同一请求每轮要算 6 次（S3）：可见 spec 是同一批对象时复用上次转换，返回深拷贝，调用方改动不回写缓存。
    #   spec 冻结、schema 首次转换时已核 hash；快照重建或能力刷新换出新 spec 对象时自然重算并重核。
    if (isinstance(cached, tuple) and cached[0] == presentation and cached[3] is snapshot
            and len(cached[1]) == len(specs)
            and all(left is right for left, right in zip(cached[1], specs, strict=True))):
        return deepcopy(cached[2]) or None
    can_show_detail = presentation.shallow and any(spec.name == "tool_search" for spec in specs)
    tools = []
    seen = set()
    for spec in specs:
        if spec.name in seen:
            raise ValueError(f"duplicate tool in provider surface: {spec.name}")
        seen.add(spec.name)
        # 发现入口自身必须说明分页请求的确切结构，才能用于读取其余定义。
        detail_available = can_show_detail and spec.name != "tool_search"
        tools.append(render_presented_tool(
            spec, mode="compact", dialect=presentation.schema_dialect, strict=presentation.strict,
            detail_available=detail_available,
            detail_source=lambda: schema_detail_source_available(snapshot, spec.name, page_bytes=presentation.page_bytes),
        ))
    if isinstance(memo, dict):
        memo["entry"] = (presentation, tuple(specs), deepcopy(tools), snapshot)
    return tools or None


def _declared_capability(
    backend: object,
    *,
    native_supported: bool,
    evidence: str,
) -> ProviderToolCapability:
    endpoint_resolver = getattr(backend, "_tool_endpoint", None)
    endpoint = (
        str(endpoint_resolver() or "").strip()
        if callable(endpoint_resolver)
        else f"local://{getattr(backend, 'name', 'unknown')}"
    )
    return ProviderToolCapability(
        provider=str(getattr(backend, "name", "unknown") or "unknown"),
        endpoint=endpoint,
        model=str(getattr(backend, "model_name", "") or ""),
        stream=bool(getattr(backend, "stream_enabled", False)),
        native_supported=native_supported,
        evidence=evidence,
    )


__all__ = [
    "ToolProtocolSelectionError",
    "model_turn_tool_choice",
    "native_schema_presentation",
    "native_tool_presentation_scope",
    "native_tool_use_active",
    "resolve_native_tools",
    "select_tool_protocol",
]
