# LLM: 工具参数和本轮 ToolChoice 只来自宿主冻结事实；发送与容量共用选择规则，不更改运行时权限。
#   协议只由本模块常量 _NATIVE_PROTOCOL 决定：`tool_protocol` 配置字段已删除（参数减量第 1 批，2026-09-27），
#   不再读取 config，也不再放行 text。
# 模块用途: 固定原生工具协议并渲染模型工具列表，避免工具说明重复堆叠系统提示。
from __future__ import annotations

"""Run-fixed tool protocol capability, selection and provider schema surface."""

from typing import Any

from ..tooling.input_schema import clone_json_value
from ..tooling.runtime_contracts import ProviderToolCapability, ToolChoice, ToolProtocolSnapshot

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


def _effective_catalog_mode(agent: object, registry: object, params: object = None) -> str:
    """Resolve current tool_catalog_mode from live/agent config with registry fallback."""

    for source in (
        getattr(params, "live_config", None),
        getattr(agent, "config", None),
    ):
        raw = getattr(source, "tool_catalog_mode", None) if source is not None else None
        if isinstance(raw, str) and raw.strip():
            return raw.strip().lower()
    raw_reg = getattr(registry, "catalog_mode", None)
    if isinstance(raw_reg, str) and raw_reg.strip():
        return raw_reg.strip().lower()
    return "full"


# LLM: 原生工具只投影同一快照；发现名读取循环有序状态而非set排序，通用授权文字不重复追加，权限仍逐轮过滤。
# 函数用途: 给模型生成本轮可用的原生工具和精确参数，避免每个工具再复制整段系统规则。
def resolve_native_tools(agent: object, params: object) -> list[dict[str, Any]] | None:
    """Render schemas from the immutable runtime snapshot for a native turn."""

    if not native_tool_use_active(params):
        return None
    from ..backends.tool_schema import (
        backend_supports_schema_presentation,
        tool_model_specs_to_anthropic_tools,
    )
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
    catalog_mode = _effective_catalog_mode(agent, registry, params)
    presentation_supported = backend_supports_schema_presentation(
        getattr(agent, "backend", None),
        protocol_snapshot=getattr(params, "tool_protocol_snapshot", None),
    )
    memo = getattr(params, "_native_tools_memo", None)
    cached = memo.get("entry") if isinstance(memo, dict) else None
    # 同一请求每轮要算 6 次（S3）：可见 spec、目录模式与方言能力未变时复用上次转换，返回深拷贝，调用方改动不回写缓存。
    #   spec 冻结、schema 首次转换时已核 hash；快照重建、模式切换或能力刷新换出新 spec 对象时自然重算并重核。
    if (
        isinstance(cached, tuple)
        and len(cached) == 4
        and cached[1] == catalog_mode
        and cached[2] == presentation_supported
        and len(cached[0]) == len(specs)
        and all(left is right for left, right in zip(cached[0], specs, strict=True))
    ):
        return clone_json_value(cached[3]) or None
    if catalog_mode == "compact" and presentation_supported:
        tools = tool_model_specs_to_anthropic_tools(
            specs,
            catalog_mode=catalog_mode,
            presentation_supported=True,
        )
    else:
        tools = tool_model_specs_to_anthropic_tools(specs)
    if isinstance(memo, dict):
        memo["entry"] = (
            tuple(specs),
            catalog_mode,
            presentation_supported,
            clone_json_value(tools),
        )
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
    "native_tool_use_active",
    "resolve_native_tools",
    "select_tool_protocol",
]
