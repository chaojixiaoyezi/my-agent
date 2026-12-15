# LLM: 显式配置到后端实例只有此工厂；缺配置判据供调度共用，不读取凭据、不探测网络、不选择替代模型。
# 模块用途: 构造用户指定的后端并透传物理并发配置；修改时核对会话模型选择、排队与认证测试。
from __future__ import annotations

import os
from typing import Any
from uuid import UUID

from ..common.configured_home import configured_home_root
from ..settings.defaults import (
    DEFAULT_MODEL_HTTP_MAX_IDLE_CONNECTION_COUNT,
    config_value_or_default,
    configured_context_window_tokens,
    configured_max_output_tokens,
    effective_max_output_tokens,
)
from .anthropic import AnthropicCompatibleBackend
from .base import BackendOptions, BaseBackend, EchoBackend, UnconfiguredBackend
from .http import _capability_probe_transport_identity
from .openai_chat import OpenAICompatibleBackend
from .probe_attestation import ProbeProfile, SharedProbeScope
from .provider_backoff import provider_backoff_digest, provider_backoff_route_identity
from .reasoning_control import resolved_reasoning_control
from .structured_output_mode import resolved_structured_output

# 只允许原生 Chat/Messages 传输复用持久证明；运行期注入和自定义适配器只走原进程内缓存。
_probe_transports = {
    adapter: _capability_probe_transport_identity(object.__new__(adapter))
    for adapter in (OpenAICompatibleBackend, AnthropicCompatibleBackend)
}


def _probe_profile_for(config, source) -> ProbeProfile | SharedProbeScope | None:
    """绑定既有档案解析器的结果。这里只分隔能力证据，不能替代原路由的授权/撤销判定。"""
    if source.get("source") != "owner_model_profile" or os.name != "posix":
        return None
    from ..user_space.owner_resolver import owner_identity_from_config, resolve_owner_home_location

    try:
        identity = source.get("profile_id")
        if not isinstance(identity, str) or str(UUID(identity.removeprefix("shared:"))) != identity.removeprefix("shared:"):
            return None
        root = configured_home_root(config)
        if not root:
            return None
        location = resolve_owner_home_location(root, owner_identity_from_config(config))
        generations = (str(source.get("catalog_generation") or ""), str(source.get("shared_generation") or ""))
        if identity.startswith("shared:"):
            # 原目录解析已核对发布与来源。完整 RAM 键还绑定端点、模型、静态头、凭据、传输及探针形态。
            return SharedProbeScope(location.root, identity, generations)
        return ProbeProfile(location.root, location.owner_home_dir.relative_to(location.root).parts, identity, generations)
    except (OSError, ValueError, OverflowError, TypeError, RecursionError):
        return None


# LLM: 后端构造与后台调度共用本地缺配置判据；不探测网络、密钥权益或模型能力，未知协议仍由工厂拒绝。
# 函数用途: 检查是否缺少明确的模型连接信息，避免把尚未设置模型当成临时网络故障。
def model_configuration_missing(name: str, config: Any | None = None) -> bool:
    if not str(name or "").strip():
        return True
    return config is not None and name in {
        "openai_compatible", "openai_responses", "anthropic_compatible",
    } and not (str(config.model_name or "").strip() and str(config.api_base or "").strip())


# LLM: temperature 是唯一采样温度旋钮（原 model_temperature_explicit 已并入）：空 = 不带温度字段，后端沿用供应商默认；
#   填了数字 = 发送。后端内部的 temperature_explicit 只在这里按“是否填写”推导，不再有第二个配置来源。
# 函数用途: 把配置里的温度换成后端构造参数，没填就返回空字典。
def _temperature_options(config: Any) -> dict[str, Any]:
    raw = getattr(config, "temperature", None)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    return {"temperature": float(raw), "temperature_explicit": True}


# LLM: 只按显式协议构造后端；缺配置判据与后台准入共用，OAuth 引用附加认证层，不因失败换接口。
# 函数用途: 创建用户指定的适配器，透传媒体预算与物理并发上限；缺配置时真实调用明确拒绝。
def get_backend(name: str, config: Any | None = None) -> BaseBackend:
    """Resolve a configured backend name to a backend adapter instance."""

    if name == "echo":
        return EchoBackend()
    if model_configuration_missing(name, config):
        return UnconfiguredBackend()
    if config is None:
        raise ValueError("真实模型后端需要传入 config。")

    common = BackendOptions(
        api_base=config.api_base,
        api_key=config.api_key,
        model_name=config.model_name,
        input_media_max_bytes=getattr(config, "input_media_max_bytes", 16 * 1024 * 1024),
        request_timeout=config.request_timeout,
        provider_max_concurrent_requests=getattr(config, "provider_max_concurrent_requests", 0),
        responses_ws_idle_ttl_seconds=getattr(config, "responses_ws_idle_ttl_seconds", 300),
        responses_ws_max_idle_connections=getattr(config, "responses_ws_max_idle_connections", 32),
        model_http_max_idle_connections=getattr(
            config, "model_http_max_idle_connections", DEFAULT_MODEL_HTTP_MAX_IDLE_CONNECTION_COUNT,
        ),
        # 输出上限按已知窗口统一夹取（唯一权威见 effective_max_output_tokens），默认模型与模型档案走同一规则。
        max_tokens=effective_max_output_tokens(config),
        configured_output_ceiling=configured_max_output_tokens(config),
        context_window_tokens=configured_context_window_tokens(config),
        **_temperature_options(config),
        top_p=getattr(config, "top_p", None),
        prompt_cache_enabled=getattr(config, "anthropic_prompt_cache_enabled", True),
        custom_headers=getattr(config, "model_custom_headers", {}),
        session_header=getattr(config, "model_session_header", ""),
        reasoning_control=resolved_reasoning_control(
            getattr(config, "model_reasoning_control", "auto"), config.api_base, name,
        ),
        thinking_requirement=getattr(config, "model_thinking_requirement", "auto"),
        reasoning_levels=tuple(config_value_or_default(config, "model_reasoning_levels") or ()),
        reasoning_update_items=str(getattr(config, "model_reasoning_update_items", "auto") or "auto"),
        structured_output=resolved_structured_output(
            getattr(config, "model_structured_output", "auto"), config.api_base, name,
        ),
    )

    auth_ref = getattr(config, "model_auth_ref", {})
    if auth_ref:
        from .oauth import OAuthChatBackend, OAuthMessagesBackend, OAuthResponsesBackend

        adapters = {"openai_compatible": OAuthChatBackend, "openai_responses": OAuthResponsesBackend,
                    "anthropic_compatible": OAuthMessagesBackend}
        if name not in adapters or (auth_ref.get("mode") == "chatgpt" and name != "openai_responses"):
            raise ValueError("登录类型与模型接口不匹配。")
        backend = adapters[name](common, auth_ref=auth_ref)
    elif name == "openai_compatible":
        backend = OpenAICompatibleBackend(common)
    elif name == "openai_responses":
        from .responses import OpenAIResponsesBackend

        backend = OpenAIResponsesBackend(common)
    elif name == "anthropic_compatible":
        backend = AnthropicCompatibleBackend(common)
    else:
        raise ValueError(
            "未知模型后端: %s。当前内置 echo / openai_compatible / openai_responses / anthropic_compatible。" % name
        )
    # 连接、认证和采样仍用冻结options；只有已声明的live开关按请求读取同一个config。
    backend.config = config
    sources = config_value_or_default(config, "config_sources") or {}
    source = sources.get("model_name", {})
    profile_id = str(source.get("profile_id") or "")
    if not auth_ref and type(backend) in _probe_transports:
        backend._probe_profile = _probe_profile_for(config, source)
        backend._builtin_probe_transport = _probe_transports[type(backend)]
    # 继承同一部署或共享档案的 owner 共用真实线路；只有本人目录的档案带本人发行者。
    issuer = ()
    if source.get("source") == "owner_model_profile" and profile_id and not profile_id.startswith("shared:"):
        issuer = (getattr(config, "my_agent_owner_provider", ""), getattr(config, "my_agent_owner_id", ""))
    backend._provider_backoff_profile = provider_backoff_digest((
        issuer, profile_id, source.get("catalog_generation"), source.get("shared_generation"),
        name, common.model_name, provider_backoff_route_identity(common.api_base),
        sorted((key.lower(), value) for key, value in common.custom_headers.items()), auth_ref or common.api_key,
    ))
    return backend
