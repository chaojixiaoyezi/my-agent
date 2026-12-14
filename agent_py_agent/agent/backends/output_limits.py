"""主请求与压缩摘要共用的供应商输出上限。"""

from __future__ import annotations

from ..settings.defaults import (
    configured_context_window_tokens,
    context_window_or_default,
    output_cap_for_window,
)


# LLM: 与实际发送一致：后端上的 max_tokens 就是发送值（工厂已按窗口夹取），原样使用；没有这个属性的后端（测试替身、echo）
#   按同一公式用当前窗口夹取配置值。未配置（0 或无法解析）时返回 0 表示没有估算，调用方据此跳过；compact 预算用
#   “窗口×0.8−本值”，所以回退时不能返回未夹取的配置原值。
#   已加载的结构化 provider 输出上限只能进一步降低旧默认，必须在冻结预算而非 serializer 才应用。
# 函数用途: 返回受已知供应商上限约束的旧输出上限，供 compact、预算和超时共用。
def max_output_tokens(agent: object) -> int:
    backend = getattr(agent, "backend", None)
    config = getattr(agent, "config", None)
    raw = getattr(backend, "max_tokens", None)
    try:
        if raw is not None:
            legacy = max(0, int(raw))
            reader = getattr(backend, "request_output_ceiling", None)
            return min(legacy, max(0, int(reader()))) if callable(reader) else legacy
        configured = max(0, int(getattr(config, "max_tokens", 0) or 0))
        window = int(getattr(backend, "context_window_tokens", 0) or 0) or context_window_or_default(config)
    except (TypeError, ValueError):
        return 0
    return output_cap_for_window(configured, window) if configured else 0


# LLM: 压缩摘要请求专用的输出预留：读 memory_compact_summary_max_output_tokens（0 = 沿用主请求输出上限），与
#   max_output_tokens 取小、绝不放大主请求上限。compact 预算（conversation/compact_request_budget）和辅助调用发出的
#   request_options.max_output_tokens 都只读这里，保证"预算按它算、请求也按它发"。2026-10-08 之前预算按主请求的
#   32000 算，27.2 万窗口的 sol/astra 和 26.2 万窗口的 MiniMax 按 90% 触发时单次缓存面请求永远装不下，每次压缩都退到
#   不复用缓存、不带工具的分段路径（10～33 分钟）。改默认值须同步 AgentConfig、MemorySettings、随包 YAML 与
#   test_compact_request_budget。
#   2026-10-08 生产事故（step17x，mc3 DeepSeek v4-flash max 档）：16384 只对"压缩调用真的降到了低档"成立；DeepSeek/MiniMax
#   的压缩调用仍按线程档位推理，推理 token 算进输出上限，摘要正好在 16384 被截断（COMPACT_SUMMARY_TRUNCATED，回合失败）。
#   只有支持尾部降档或能通过聊天模板关闭思考时才收紧；其它后端继续沿用主请求上限。
# 函数用途: 返回压缩摘要调用的输出 token 上限；allow_tail_downshift=False 时沿用保留原档位的输出预留。
def compact_summary_output_reserve_tokens(
    agent: object,
    *,
    allow_tail_downshift: bool = True,
) -> int:
    legacy = max_output_tokens(agent)
    normal = configured_output_ceiling(agent) if request_budget_shared_window(agent) else legacy
    raw = getattr(getattr(agent, "config", None), "memory_compact_summary_max_output_tokens", 0)
    try:
        configured = int(raw) if not isinstance(raw, bool) else -1
    except (TypeError, ValueError, OverflowError):
        configured = -1
    if configured == 0:
        return normal
    if configured < 0:
        configured = 16384
    if normal <= 0:
        return configured
    if allow_tail_downshift and _compact_reasoning_downshift_available(agent):
        return min(configured, normal)
    return legacy


# LLM: 仅按正式运输能力与配置判断降档，不按模型名称猜测。聊天模板与辅助调用的关思考判定同源。
# 函数用途: 判断这个 agent 的压缩调用能不能被安全地降档（决定能不能用小的输出预留）。
def _compact_reasoning_downshift_available(agent: object) -> bool:
    from .reasoning_control import compact_reasoning_target, normalize_reasoning_level

    backend = getattr(agent, "backend", None)
    supports = getattr(backend, "supports_reasoning_update_items", None)
    level = getattr(getattr(agent, "config", None), "memory_compact_reasoning_level", "")
    if getattr(backend, "reasoning_control", "") == "chat_template":
        target, _reason = compact_reasoning_target(backend, level, configured_output_ceiling(agent))
        return target == "off"
    if not callable(supports) or not supports() or normalize_reasoning_level(level) in {"", "auto", "off"}:
        return False
    # 旧能力投影/auto档案只声明尾项支持；保留其原预留合同，显式控制方式仍验证可表示性。
    declared = getattr(getattr(agent, "config", None), "model_reasoning_control", "")
    if not hasattr(backend, "reasoning_control") or declared == "auto":
        return True
    target, _reason = compact_reasoning_target(backend, level, configured_output_ceiling(agent))
    return bool(target)


# LLM: HTTP传输基类没有实现模型生成，不能只凭传输字段就签发共享预算证明；不读取元数据或发请求。
# 函数用途: 判断是否具备具体HTTP模型生成入口。
def request_budget_supported_backend(agent: object) -> bool:
    from .base import BaseBackend
    from .http import HttpBackend

    backend = getattr(agent, "backend", None)
    generate = getattr(type(backend), "generate", None)
    return isinstance(backend, HttpBackend) and callable(generate) and generate is not BaseBackend.generate


# LLM: 当前配置显式未知时不能借构造时旧值补成已知；只有旧局部配置缺字段才读后端快照，不探测网络。
# 函数用途: 取得本请求仍有效的显式窗口。
def _request_budget_configured_window(agent: object) -> int:
    config = getattr(agent, "config", None)
    if hasattr(config, "model_context_window_tokens"):
        return configured_context_window_tokens(config)
    return int(getattr(getattr(agent, "backend", None), "configured_context_window_tokens", 0) or 0)


# LLM: r4只给Responses启用实测共享规划；其它协议保留工厂输出上限、原水位和本地预留，不把元数据当新协议授权。
# 函数用途: 判定这份请求是否启用Responses共享窗口规划。
def request_budget_shared_window(agent: object) -> bool:
    backend = getattr(agent, "backend", None)
    return (request_budget_supported_backend(agent) and getattr(backend, "name", "") == "openai_responses"
            and _request_budget_configured_window(agent) > 0 and not request_output_server_managed(agent))


# LLM: 只认现有订阅认证事实，与 Responses 去除 max_output_tokens 的线协议一致。
# 函数用途: 标记服务端管理输出的调用，避免把本地预留宣称成线上封顶。
def request_output_server_managed(agent: object) -> bool:
    return _backend_output_server_managed(getattr(agent, "backend", None))


def _backend_output_server_managed(backend: object) -> bool:
    return (getattr(backend, "auth_ref", None) or {}).get("mode") == "chatgpt"


# LLM: 当前配置可进一步收紧构造时天花板；缺失/无效字段不覆盖后端事实，不修改后端或按模型名推断。
# 函数用途: 返回可供已测量请求使用的输出天花板，不修改后端。
def configured_output_ceiling(agent: object) -> int:
    backend = getattr(agent, "backend", None)
    reader = getattr(backend, "request_output_ceiling", None)
    ceiling = max(0, int(reader())) if callable(reader) else max_output_tokens(agent)
    try:
        current = int(getattr(getattr(agent, "config", None), "max_tokens", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        current = 0
    return min(ceiling, current) if current > 0 else ceiling
