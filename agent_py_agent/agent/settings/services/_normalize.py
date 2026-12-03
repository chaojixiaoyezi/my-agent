# LLM: 各配置域共用默认和校验；人格线程冻结同其它home开关归一为布尔，字符串false不能误开；须同步加载测试。
#   IM 心跳秒数统一归一为有限数字，后台回执和群引用附件开关不能因字符串 false 而意外开启。
#   飞书原生图片开关与解码像素预算在此统一校验，实际读取方沿原owner输入入口消费。
#   Responses连接池TTL/容量沿现有整数归一；零关闭复用，非法配置不留到网络请求时崩溃。
# 模块用途: 将 YAML/覆盖配置转成运行字段，避免字符串 false 意外启用工具反馈、回查提示或决策记录。
"""Domain-specific normalize services for config fields.

Was split across _normalize_core_fields / _normalize_home_fields /
_normalize_identity_fields / _normalize_operational_fields /
_normalize_runtime_fields / _normalize_timeout_fields — now merged.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import fields
from functools import cache

from ...backends.model_request_capabilities import THINKING_REQUIREMENTS
from ...backends.reasoning_control import (
    REASONING_CONTROLS,
    REASONING_LEVELS,
    REASONING_UPDATE_ITEM_MODES,
)
from ...backends.sampling import validate_top_p
from ...backends.structured_output_mode import STRUCTURED_OUTPUT_MODES
from ...path_access_policy import normalize_path_access_mode
from ..defaults import default_agent_config
from ..model_provider_schema import ModelProfileError, parse_temperature
from ..netns_egress_config import (
    NETNS_AGENT_FIELDS,
    NetnsEgressConfig,
    NetnsEgressConfigError,
    netns_config_record,
    parse_netns_setting_text,
    validate_netns_setting,
)
from ..user_config_capability import FEISHU_LOGIN_USERNAME_POLICIES, is_credential_key
from ._coercion import CoercionService
from .runtime_tool_field_specs import TOOL_INT_FIELDS

# ---------------------------------------------------------------------------
# shared coercion helpers (canonical versions, was duplicated across files)
# ---------------------------------------------------------------------------

def _append_warning(warnings: list[str], warn: str | None) -> None:
    if warn:
        warnings.append(warn)


# LLM: 告警会经 /settings 显示给用户（TUI 与飞书），原样回显配置值会泄露凭据；键在生成告警时本来就知道，
#   所以在这里判类型而不是在展示层解析文字。凭据键不回显值，其他键截短。
# 函数用途: 把要写进告警的配置值转成可安全展示的文字。
_MAX_WARNING_VALUE_CHARS = 80


def describe_raw_value(key: object, value: object) -> str:
    if is_credential_key(key):
        return "已隐藏（凭据不显示原值）"
    text = repr(value)
    if len(text) <= _MAX_WARNING_VALUE_CHARS:
        return text
    return text[:_MAX_WARNING_VALUE_CHARS] + "…（已截断）"


# LLM: 旧跨线规格表可能尚含已退役字段；只归一当前 schema 的整数，不重新生成已经删除的平铺入口。
# 函数用途: 按当前字段定义应用整数校验，产生规范值及有界警告。
def _apply_int_fields(
    out: dict[str, object],
    defaults: object,
    specs: tuple[tuple[str, int | None, int | None], ...],
) -> list[str]:
    warnings: list[str] = []
    for key, min_val, max_val in specs:
        if not hasattr(defaults, key):
            continue
        value, warn = CoercionService.coerce_int(
            key, out.get(key), getattr(defaults, key),
            min_val=min_val, max_val=max_val,
        )
        out[key] = value
        _append_warning(warnings, warn)
    return warnings


def _apply_bool_fields(
    out: dict[str, object],
    defaults: object,
    keys: tuple[str, ...],
) -> list[str]:
    warnings: list[str] = []
    for key in keys:
        value, warn = CoercionService.coerce_bool(key, out.get(key), getattr(defaults, key))
        out[key] = value
        _append_warning(warnings, warn)
    return warnings


def _apply_float_fields(
    out: dict[str, object],
    defaults: object,
    specs: tuple[tuple[str, float | None, float | None], ...],
) -> list[str]:
    warnings: list[str] = []
    for key, min_val, max_val in specs:
        value, warn = CoercionService.coerce_float(
            key, out.get(key), getattr(defaults, key),
            min_val=min_val, max_val=max_val,
        )
        out[key] = value
        _append_warning(warnings, warn)
    return warnings


def _apply_choice_field(
    out: dict[str, object],
    defaults: object,
    key: str,
    choices: tuple[str, ...],
) -> list[str]:
    value, warn = CoercionService.coerce_choice(key, out.get(key), getattr(defaults, key), choices)
    out[key] = value
    return [warn] if warn else []


def _string_config_value(value: object) -> str:
    if isinstance(value, str):
        return value
    # 纯数字配置(QQ 号/手机号/账号)即便没加引号被推断成 int,也按字符串还原而不是丢空。
    # 排除 bool(它是 int 子类):feishu_app_id: true 不该变成 "True"。
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return ""


# LLM: 名单只从配置类声明推出：键名是凭据（is_credential_key）且声明为 str 的字段；新增凭据字段自动纳入，
#   别处不得复制这份名单。结果只依赖类定义，按类缓存；只读，不读配置值。
# 函数用途: 列出配置类里所有声明为字符串的凭据字段，供统一的类型校验使用。
@cache
def credential_string_fields(config_cls: type) -> tuple[str, ...]:
    return tuple(
        item.name for item in fields(config_cls)
        if is_credential_key(item.name) and item.type in ("str", str)
    )


# LLM: 返回（归一后的值, 告警或 None）。字符串原样；整数沿用“纯数字没加引号也按字符串还原”的旧口径（bool 除外）；
#   None 与 YAML 留空读成的 [] 按“没填”取默认值、不告警；其它类型告警并回落默认值。告警只经 describe_raw_value
#   描述原值，凭据键一律写“已隐藏”，不回显。纯函数，不写日志。
# 函数用途: 按统一口径把一个凭据字段的原始配置值转成字符串，类型不符时给出不泄露原值的告警。
def _credential_string_value(key: str, raw: object, default: object) -> tuple[object, str | None]:
    if isinstance(raw, str):
        return raw, None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw), None
    if raw is None or raw == []:
        return default, None
    return default, f"{key}: expected a string, got {describe_raw_value(key, raw)}; using default"


# LLM: 必须排在归一服务最前面：之后的服务（例如飞书/QQ 字段的字符串还原）只会看到字符串，不会再把错误类型静默改成
#   空串，也不会让列表等原样进入运行配置。只处理用户配置里真的写了的键；缺省键保持 dataclass 默认值。
# 类用途: 统一校验凭据类字符串配置的类型，类型写错时告警（不回显原值）并回落默认值。
class CredentialFieldsService:
    # LLM: 输入是正在归一的配置字典与默认配置对象；返回新字典与告警列表，不修改入参。
    # 函数用途: 对所有凭据字符串字段逐个做类型校验并收集告警。
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings: list[str] = []
        for key in credential_string_fields(type(defaults)):
            if key in out:
                out[key], warn = _credential_string_value(key, out[key], getattr(defaults, key))
                _append_warning(warnings, warn)
        return out, warnings


def _normalize_string_list(value: object) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple)):
        raw_items = value
    else:
        return []
    return [str(item).strip() for item in raw_items if item is not None and str(item).strip()]


# ---------------------------------------------------------------------------
# temperature
# ---------------------------------------------------------------------------

# LLM: temperature 是唯一采样温度旋钮（原 model_temperature_explicit 已并入）：空 = None = 不发送，0.0-2.0 的数字按
#   字符串保存并发送；乱填告警后回到默认（空，不发送），绝不悄悄换成某个软件温度。只改 out，不发请求。
# 函数用途: 校验并规范化采样温度配置。
def _normalize_temperature(out: dict[str, object], defaults: object) -> list[str]:
    raw_temp = out.get("temperature", defaults.temperature)
    # YAML 里 `temperature:` 留空会读成 []，与空串、None 一样表示不发送。
    if raw_temp is None or raw_temp == [] or (isinstance(raw_temp, str) and not raw_temp.strip()):
        out["temperature"] = None
        return []
    try:
        temp_val = parse_temperature(raw_temp)
    except ModelProfileError:
        out["temperature"] = defaults.temperature
        return [f"temperature: expected a number in 0.0-2.0 or blank, got {raw_temp!r}; not sending temperature"]
    out["temperature"] = raw_temp.strip() if isinstance(raw_temp, str) else str(temp_val)
    return []


# ---------------------------------------------------------------------------
# Model / Gateway / Daemon (was _normalize_core_fields.py)
# ---------------------------------------------------------------------------

# LLM: 规范化显式协议选择；空值保持未配置，非法协议也不能回退到可生成回复的模型。
# 类用途: 检查模型连接、容量和请求选项的配置值。
class ModelFieldsService:
    # LLM: 不发模型请求或改持久配置；top_p 与模型表单共用范围校验，智能程度档位/控制方式按枚举校验，非法 YAML 告警回默认。
    #   上下文窗口和温度留空都是 None：窗口交给服务商元数据/探测，温度不发送。
    #   Responses闲置TTL最小零，池容量0..256，越界/坏类型告警并回默认；主HTTP池越界夹取，坏类型仍回默认。
    # 函数用途: 统一模型字段的类型和范围，供 YAML/overlay 共用；None 保留为不覆盖供应商采样。
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _apply_choice_field(
            out, defaults, "model_backend",
            ("", "echo", "anthropic_compatible", "openai_compatible", "openai_responses"),
        )
        # 主模型池按部署字段元数据夹取；不改变已有整数旋钮的越界回默认语义。
        key = "model_http_max_idle_connections"
        capacity, warning = CoercionService.coerce_int(key, out.get(key), getattr(defaults, key))
        bounds = next(item.metadata["bounds"] for item in fields(defaults) if item.name == key)
        out[key] = max(bounds[0], min(capacity, bounds[1]))
        _append_warning(warnings, warning)
        if out[key] != capacity:
            warnings.append(f"{key}: expected {bounds[0]}..{bounds[1]}, got {capacity}; clamped to {out[key]}")
        warnings.extend(_apply_int_fields(
            out, defaults,
            (
                ("request_timeout", 1, 600),
                ("max_tokens", 1, None),
                ("provider_max_concurrent_requests", 0, None),
                ("gateway_llm_inflight_limit", 0, 4096),
                ("responses_ws_idle_ttl_seconds", 0, None),
                ("responses_ws_max_idle_connections", 0, 256),
                ("model_http_max_idle_connections", 0, 256),  # bounds：与字段元数据一致。
                ("model_context_window_tokens", 1, None),
            ),
        ))
        warnings.extend(_apply_bool_fields(out, defaults, ("reasoning_control_auto_probe",)))
        # 智能程度档位与控制方式取值与 backends/reasoning_control 一致；非法值告警并回默认。
        warnings.extend(_apply_choice_field(out, defaults, "model_reasoning_effort", REASONING_LEVELS))
        warnings.extend(_apply_choice_field(out, defaults, "model_reasoning_control", REASONING_CONTROLS))
        warnings.extend(_apply_choice_field(out, defaults, "model_thinking_requirement", THINKING_REQUIREMENTS))
        warnings.extend(_apply_choice_field(out, defaults, "model_reasoning_update_items", REASONING_UPDATE_ITEM_MODES))
        # 结构化输出方式取值与 backends/structured_output_mode 一致；非法值告警并回默认。
        warnings.extend(_apply_choice_field(out, defaults, "model_structured_output", STRUCTURED_OUTPUT_MODES))
        warnings.extend(_normalize_temperature(out, defaults))
        try:
            out["top_p"] = validate_top_p(out.get("top_p", defaults.top_p))
        except ValueError as exc:
            out["top_p"] = defaults.top_p
            warnings.append(str(exc))
        return out, warnings


# LLM: 仅声明clamp元数据的字段采用夹取；类型错误/非有限数回默认，范围仍取唯一schema，不改变旧旋钮的越界回默认语义。
# 函数用途: 在原Gateway归一链内规范有界数值并保留明确告警，不读写文件。
def _normalize_clamped_numeric_fields(out: dict[str, object], defaults: object) -> list[str]:
    warnings: list[str] = []
    for item in _central_numeric_fields(type(defaults)):
        if not item.metadata.get("clamp"):
            continue
        key, default = item.name, getattr(defaults, item.name)
        coerce = CoercionService.coerce_int if item.type in (int, "int") else CoercionService.coerce_float
        try:
            value, warning = coerce(key, out.get(key), default)
            if isinstance(value, float) and not math.isfinite(value):
                raise ValueError("non-finite number")
            lower, upper = item.metadata["bounds"]
            bounded = max(lower, value) if lower is not None else value
            bounded = min(upper, bounded) if upper is not None else bounded
            if bounded != value:
                warning = f"{key}: 超出允许范围{lower}..{upper}；夹取为{bounded}"
            out[key] = bounded
        except (TypeError, ValueError, OverflowError):
            out[key], warning = default, f"{key}: 非法类型或非有限数；使用默认值"
        _append_warning(warnings, warning)
    return warnings


class GatewayFieldsService:
    _INT_FIELD_SPECS = (
        ("gateway_stop_timeout", 1, None),
        ("gateway_request_timeout", 1, None),
        ("gateway_user_inflight_limit", 1, None),
        ("gateway_global_inflight_limit", 1, None),
        ("gateway_http_control_lane_workers", 0, 128),
        ("gateway_native_stream_max", 0, 16384),
        ("gateway_event_hub_ring_events", 0, 65536),
        ("conversation_actor_workers", 0, 64),
        ("background_owner_wake_rescan_seconds", 30, 86400),
        ("gateway_processing_timeout_seconds", 30, None),
        ("gateway_request_max_attempts", 0, None),
        ("gateway_port", 0, 65535),
        # 三项并发容量共用正整数范围，参数中心元数据也从此表推导。
        ("background_owner_workers", 1, None),
        ("background_threads_per_owner", 1, None),
        ("background_admin_threads_per_owner", 1, None),
        ("input_media_max_bytes", 1, None),
        ("input_media_max_files", 1, None),
        ("input_image_max_pixels", 1, None),
    )
    _FLOAT_FIELD_SPECS = (
        ("gateway_event_fallback_poll_seconds", 0.0, 60.0),
        ("owner_agent_idle_seconds", 0.0, None),
        ("background_idle_owner_max_backoff_seconds", 0.0, None),
    )

    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _normalize_clamped_numeric_fields(out, defaults)
        warnings.extend(_apply_int_fields(out, defaults, GatewayFieldsService._INT_FIELD_SPECS))
        warnings.extend(_apply_float_fields(out, defaults, GatewayFieldsService._FLOAT_FIELD_SPECS))
        return out, warnings


# LLM: 参数减量第 3 批 B 组（2026-09-27）起 daemon 只剩两个布尔安全边界项要归一（数字项与 planner/probe 已降级为 cli/daemon 常量）。
# 类用途: 归一前台 daemon 仍保留的配置开关。
class DaemonFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _apply_bool_fields(out, defaults, ("daemon_mutate_state", "daemon_start_runners"))
        return out, warnings


# ---------------------------------------------------------------------------
# Home layout (was _normalize_home_fields.py)
# ---------------------------------------------------------------------------

# 参数减量第 1 批（2026-09-27）：external_knowledge_* 与 home_lesson_auto_read_limit 没有读取方，已连同字段删除。
_HOME_STRING_FIELDS = (
    "my_agent_home", "my_agent_owner_provider", "my_agent_owner_kind",
    "my_agent_owner_id", "workspace_task_path_template",
)
_HOME_RUNTIME_BOOL_FIELDS = (
    "home_context_enabled", "run_task_workspace_enabled",
    "business_spaces_enabled", "prompt_runtime_snapshots_enabled",
    # 来源开关同样走真实布尔归一，带引号false不能按非空字符串误开启本地或网络读取。
    "agents_source_enabled", "agents_source_network_enabled",
)
def _normalize_home_strings(out: dict[str, object], defaults: object) -> list[str]:
    warnings: list[str] = []
    for key in _HOME_STRING_FIELDS:
        explicit = key in out
        raw = out.get(key, getattr(defaults, key))
        if isinstance(raw, str) and raw.strip():
            out[key] = raw.strip()
            continue
        out[key] = getattr(defaults, key)
        if not explicit and str(raw or "").strip() == "":
            continue
        warnings.append(f"{key}: expected a non-empty string, got {describe_raw_value(key, raw)}; using default")
    return warnings


class HomeLayoutFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _normalize_home_strings(out, defaults)
        warnings.extend(_apply_bool_fields(out, defaults, _HOME_RUNTIME_BOOL_FIELDS))
        return out, warnings


# ---------------------------------------------------------------------------
# Adapter / User identity (was _normalize_identity_fields.py)
# ---------------------------------------------------------------------------

# LLM: 通道字段与进度间隔共用配置加载入口；保留凭据净化，心跳归一不触发网络或创建任务。
# 类用途: 校验通道连接和 IM 展示参数，避免带引号的数值进入运行配置。
class AdapterFieldsService:
    # LLM: 仅返回归一配置与告警；不改变用户通道身份、通知策略或凭据内容。
    # 函数用途: 将适配器端口和心跳间隔转成实际数值，并保留已有账号字段语义。
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        warnings: list[str] = []
        out = dict(data)

        def apply(key: str, coerced: object, warn: str | None) -> None:
            out[key] = coerced
            if warn:
                warnings.append(warn)

        for key in ("feishu_app_id", "feishu_app_secret", "feishu_verification_token", "feishu_encrypt_key"):
            out[key] = _string_config_value(out.get(key, defaults.feishu_app_id if key == "feishu_app_id" else ""))

        v, w = CoercionService.coerce_int(
            "feishu_callback_port", out.get("feishu_callback_port"),
            defaults.feishu_callback_port, min_val=1024, max_val=65535,
        )
        apply("feishu_callback_port", v, w)
        v, w = CoercionService.coerce_int(
            "feishu_webhook_max_body_bytes", out.get("feishu_webhook_max_body_bytes"),
            defaults.feishu_webhook_max_body_bytes, min_val=1,
        )
        apply("feishu_webhook_max_body_bytes", v, w)
        warnings.extend(_apply_float_fields(out, defaults, (("im_stream_heartbeat_seconds", 0.0, 120.0),)))

        for key in ("qq_app_id", "qq_app_secret"):
            env_key = key.upper()
            env_val = os.environ.get(env_key, "")
            if env_val:
                out[key] = env_val
            else:
                out[key] = _string_config_value(out.get(key, defaults.qq_app_id if key == "qq_app_id" else ""))

        return out, warnings


def _normalize_user_id(out: dict[str, object], defaults: object, warnings: list[str]) -> None:
    raw_user_id = out.get("user_id", defaults.user_id)
    if isinstance(raw_user_id, str) and raw_user_id.strip():
        out["user_id"] = raw_user_id.strip()
        return
    out["user_id"] = defaults.user_id
    warnings.append(f"user_id: expected a non-empty string, got {describe_raw_value('user_id', raw_user_id)}; using default")


def _normalize_user_auth(out: dict[str, object], defaults: object, warnings: list[str]) -> None:
    value, warn = CoercionService.coerce_bool("auth_enabled", out.get("auth_enabled"), defaults.auth_enabled)
    out["auth_enabled"] = value
    if warn:
        warnings.append(warn)


def _normalize_admin_user(out: dict[str, object], defaults: object) -> None:
    raw_admin = out.get("admin_user_id", defaults.admin_user_id)
    out["admin_user_id"] = raw_admin.strip() if isinstance(raw_admin, str) and raw_admin.strip() else defaults.admin_user_id


class UserFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        warnings: list[str] = []
        out = dict(data)
        _normalize_user_id(out, defaults, warnings)
        _normalize_user_auth(out, defaults, warnings)
        _normalize_admin_user(out, defaults)
        return out, warnings


# ---------------------------------------------------------------------------
# Runtime bool switches (was _normalize_operational_fields.py)
# ---------------------------------------------------------------------------

# 带引号的 "false" 必须转成真实布尔值，避免误开自学习等运行时开关。
_RUNTIME_BOOL_FIELDS = (
    "auto_save_memory",
    "enable_file_syntax_diagnostics", "decision_skip_records_enabled",
    "conversation_terminal_tool_fold_enabled", "compact_recall_hint_enabled",
    "enable_subagents", "enable_self_learning", "enable_self_map", "self_learning_include_background",
    "audit_enabled", "gateway_edge_identity_required", "owner_epoch_fence_enabled",
    "gateway_receipt_monthly_partitions",
    "owner_heap_trim_full_gc",
)


def _normalize_runtime_bools(out: dict[str, object], defaults: object) -> list[str]:
    warnings: list[str] = []
    for key in _RUNTIME_BOOL_FIELDS:
        value, warn = CoercionService.coerce_bool(key, out.get(key), getattr(defaults, key))
        out[key] = value
        _append_warning(warnings, warn)
    return warnings


# LLM: 运行策略只读显式枚举，维护缺省observe、快照缺省full，非法值告警且不推进部署迁移。
# 函数用途: 规范日志级别、自学维护和owner快照策略，返回可追踪的配置告警。
def _normalize_runtime_choices(out: dict[str, object], defaults: object) -> list[str]:
    maintenance_warnings = _apply_choice_field(out, defaults, "self_learning_maintenance_mode", ("observe","autonomous"))
    maintenance_warnings.extend(_apply_choice_field(out, defaults, "scale_owner_snapshot_mode", ("full", "delta_compat", "delta")))
    maintenance_warnings.extend(_apply_choice_field(out, defaults, "gateway_restart_mode", ("fast", "graceful")))
    maintenance_warnings.extend(_apply_choice_field(
        out, defaults, "feishu_login_username_policy", FEISHU_LOGIN_USERNAME_POLICIES,
    ))
    value, warn = CoercionService.coerce_choice(
        "log_level", out.get("log_level"), defaults.log_level,
        choices=("debug", "info", "warning", "error", "critical"),
    )
    out["log_level"] = value
    return maintenance_warnings + ([warn] if warn else [])


class RuntimeBoolFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _normalize_runtime_bools(out, defaults)
        warnings.extend(_normalize_runtime_choices(out, defaults))
        return out, warnings


# ---------------------------------------------------------------------------
# Tool / Subagent (was _normalize_runtime_fields.py)
# ---------------------------------------------------------------------------

def _normalize_tool_int_fields(out: dict[str, object], defaults: object) -> list[str]:
    return _apply_int_fields(out, defaults, TOOL_INT_FIELDS)


# LLM: 工具、插件、显式后台回执和群引用附件共用布尔转换与默认；新增开关同时检查 YAML、原启动入口和配置回归，不在加载时取资源。
# 函数用途: 把配置中的开关转成真实布尔值，避免带引号的 false 在权限判断中变成真。
def _normalize_tool_bool_fields(out: dict[str, object], defaults: object) -> list[str]:
    return _apply_bool_fields(
        out, defaults,
        (
            "enable_plugins",
            "plugin_process_sandbox",
            "plugin_legacy_sandbox_default",
            "shell_sandbox_hide_user_home",
            "shell_sandbox_boundary_facts",
            "stream_enabled",
            "tool_discovery_cache_pin_enabled",
            "tool_vector_search_enabled",
            "enable_memory_search_tool",
            "computer_use_enabled",
            "computer_use_observation_enabled",
            "background_public_receipt_contract_enabled",
            "feishu_quoted_media_enabled",
            "feishu_image_input_enabled",
            "feishu_quoted_text_enabled",
        ),
    )


def _normalize_tool_catalog_fields(out: dict[str, object], defaults: object) -> list[str]:
    warnings: list[str] = []
    mode, warn = CoercionService.coerce_choice(
        "tool_catalog_mode", out.get("tool_catalog_mode"), defaults.tool_catalog_mode,
        choices=("compact", "full", "retrieval_only", "off"),
    )
    out["tool_catalog_mode"] = mode
    _append_warning(warnings, warn)
    out["tool_catalog_categories"] = _normalize_string_list(
        out.get("tool_catalog_categories", defaults.tool_catalog_categories)
    )
    return warnings


def _normalize_background_tool_fields(out: dict[str, object], defaults: object) -> list[str]:
    out["background_main_agent_allowed_tools"] = _normalize_string_list(
        out.get("background_main_agent_allowed_tools", defaults.background_main_agent_allowed_tools)
    )
    raw_hosts = out.get("allowed_private_hosts", getattr(defaults, "allowed_private_hosts", ()))
    out["allowed_private_hosts"] = (
        [item.strip() for item in raw_hosts if isinstance(item, str) and item.strip()]
        if isinstance(raw_hosts, (list, tuple, set, frozenset))
        else []
    )
    return []


# LLM: 仅接受声明枚举；归一不授予owner跨墙权限，非法其他owner视图告警后回安全默认。
# 函数用途: 归一路径模式、危险根和Full Access下其他owner的只读/隐藏策略。
def _normalize_path_access_fields(out: dict[str, object], defaults: object) -> list[str]:
    raw_mode = out.get("path_access_mode", defaults.path_access_mode)
    mode = normalize_path_access_mode(raw_mode)
    warnings: list[str] = []
    normalized_raw = str(raw_mode or "").strip().lower().replace("_", "-")
    known_values = {"normal", "full", ""}
    if normalized_raw not in known_values:
        warnings.append(f"path_access_mode: unknown value {describe_raw_value('path_access_mode', raw_mode)}; using {mode!r}")
    out["path_access_mode"] = mode
    roots = _normalize_string_list(out.get("path_dangerous_roots", defaults.path_dangerous_roots))
    out["path_dangerous_roots"] = roots or list(defaults.path_dangerous_roots)
    warnings.extend(_apply_choice_field(
        out, defaults, "sandbox_full_access_other_owner_homes", ("read_only", "isolate")))
    return warnings


def _normalize_command_access_mode(out: dict[str, object], defaults: object) -> list[str]:
    warnings: list[str] = []
    raw = out.get("access_mode", defaults.access_mode)
    normalized_raw = str(raw).strip().lower().replace("_", "-") if raw is not None else ""
    mode, warn = CoercionService.coerce_choice(
        "access_mode", normalized_raw, defaults.access_mode,
        choices=("restricted", "workspace-write", "full-access"),
    )
    out["access_mode"] = mode
    _append_warning(warnings, warn)
    return warnings


def _normalize_runner_timeout_by_role(value: object) -> tuple[dict[str, object], str | None]:
    if value in ({}, None, ""):
        return {}, None
    if isinstance(value, dict):
        return _normalize_runner_timeout_mapping(value), None
    if isinstance(value, list):
        parsed = _timeout_mapping_from_list(value)
        if parsed is not None:
            return parsed, None
    return {}, f"runner_timeout_by_role: expected dict or key=value list, got {describe_raw_value('runner_timeout_by_role', value)}; using default"


def _normalize_runner_timeout_mapping(value: dict[object, object]) -> dict[str, object]:
    normalized: dict[str, object] = {}
    for raw_key, raw_value in value.items():
        key = str(raw_key or "").strip().lower()
        if key:
            normalized[key] = raw_value
    return normalized


def _timeout_mapping_from_list(value: list[object]) -> dict[str, object] | None:
    parsed: dict[object, object] = {}
    for item in value:
        text = str(item or "").strip()
        if not text or "=" not in text:
            return None
        key, raw_value = text.split("=", 1)
        parsed[key.strip()] = raw_value.strip()
    return _normalize_runner_timeout_mapping(parsed)


class ToolFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _normalize_tool_int_fields(out, defaults)
        warnings.extend(_normalize_tool_bool_fields(out, defaults))
        warnings.extend(_normalize_tool_catalog_fields(out, defaults))
        warnings.extend(_normalize_path_access_fields(out, defaults))
        warnings.extend(_normalize_command_access_mode(out, defaults))
        warnings.extend(_normalize_background_tool_fields(out, defaults))
        return out, warnings


class SubagentBasicFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _apply_int_fields(
            out, defaults,
            (
                ("memory_top_k", 0, None),
                ("max_subagents", 0, None),
                ("subagent_hierarchy_max_children_per_tool_call", 0, None),
                ("subagent_takeover_chain_max_depth", 0, None),
            ),
        )
        out["subagent_allowed_tools"] = _normalize_string_list(
            out.get("subagent_allowed_tools", defaults.subagent_allowed_tools)
        )
        out["subagent_role_template_dirs"] = _normalize_string_list(
            out.get("subagent_role_template_dirs", defaults.subagent_role_template_dirs)
        )
        return out, warnings


class SubagentAdvancedFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = _apply_int_fields(
            out, defaults,
            (
                ("subagent_debug_trace_level", 0, 5),
                ("dynamic_timeout_min", 10, None),
                ("dynamic_timeout_max", 60, None),
            ),
        )
        for name in ("estimated_output_tokens_per_second",):
            value, warn = CoercionService.coerce_float(
                name,
                out.get(name),
                getattr(defaults, name),
                min_val=1.0,
            )
            out[name] = value
            _append_warning(warnings, warn)
        timeouts, warn = _normalize_runner_timeout_by_role(
            out.get("runner_timeout_by_role", defaults.runner_timeout_by_role)
        )
        out["runner_timeout_by_role"] = timeouts
        _append_warning(warnings, warn)
        return out, warnings


# ---------------------------------------------------------------------------
# Timeout (was _normalize_timeout_fields.py)
# ---------------------------------------------------------------------------

_TIMEOUT_INT_FIELDS = (
    ("lease_stale_without_heartbeat_seconds", 30, None),
    ("scheduler_cancel_retry_max_seconds", 1, None),
    ("gateway_ready_timeout_seconds", 1, None),
    ("gateway_restart_turn_wait_seconds", 0, None),
    ("gateway_restart_drain_timeout_seconds", 0, None),
    ("gateway_restart_cooldown_seconds", 0, None),
    ("self_learning_min_tool_rounds", 1, None),
    ("self_learning_daily_limit", 0, None),
    ("self_learning_global_daily_limit", 0, None),
    ("self_learning_max_skills", 0, None),
    ("self_learning_recommended_limit", 0, None),
    ("self_learning_recommended_explore_percent", 0, 100),
    ("self_learning_merge_similarity_percent", 0, 100),
    ("self_learning_cool_seconds", 0, None),
    ("self_learning_archive_seconds", 0, None),
    ("self_learning_evict_seconds", 0, None),
    ("self_learning_keep_versions", 0, None),
    ("self_learning_timeout_seconds", 10, None),
    ("runner_failure_retry_limit", 0, None),
    ("background_context_max_total_tokens", 0, None),
    ("background_claim_ttl_seconds", 1, None),
    ("skill_guard_max_files", 0, None),
    ("skill_guard_max_size_kb", 0, None),
    ("collaboration_auto_dispatch_max_runners", 0, None),
    ("background_process_settled_ttl_seconds", 0, None),
)


def _normalize_runner_timeout_seconds(value: object, default: object) -> tuple[str, str | None]:
    key = "runner_timeout_seconds"
    if value is None:
        return str(default), None
    if isinstance(value, bool):
        return str(default), f"{key}: expected 'off', 'auto', or a non-negative number, got boolean; using default {default!r}"
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)) and value >= 0:
            return _format_timeout_number(value), None
        return str(default), f"{key}: expected >= 0, got {describe_raw_value(key, value)}; using default {default!r}"
    if isinstance(value, str):
        stripped = value.strip().lower()
        if stripped in {"off", "auto"}:
            return stripped, None
        parsed = _timeout_float(stripped)
        if parsed is not None and math.isfinite(parsed) and parsed >= 0:
            return _format_timeout_number(parsed), None
    return str(default), f"{key}: expected 'off', 'auto', or a non-negative number, got {describe_raw_value(key, value)}; using default {default!r}"


def _timeout_float(value: str) -> float | None:
    try:
        parsed = float(value)
    except ValueError:
        return None
    return parsed


def _format_timeout_number(value: int | float) -> str:
    parsed = float(value)
    if parsed == int(parsed):
        return str(int(parsed))
    return str(parsed)


class TimeoutFieldsService:
    @staticmethod
    def normalize(data: dict[str, object], defaults: object) -> tuple[dict[str, object], list[str]]:
        out = dict(data)
        warnings = []
        for key, min_val, max_val in _TIMEOUT_INT_FIELDS:
            value, warn = CoercionService.coerce_int(
                key, out.get(key), getattr(defaults, key),
                min_val=min_val, max_val=max_val,
            )
            out[key] = value
            if warn:
                warnings.append(warn)
        value, warn = _normalize_runner_timeout_seconds(
            out.get("runner_timeout_seconds"),
            defaults.runner_timeout_seconds,
        )
        out["runner_timeout_seconds"] = value
        if warn:
            warnings.append(warn)
        return out, warnings


# ---------------------------------------------------------------------------
# top-level normalizer (was original _normalize.py)
# ---------------------------------------------------------------------------

# LLM: 只缓存schema字段，边界取AgentConfig元数据；不读取配置值、文件或环境，不构造第二份配置默认。
# 函数用途: 列出集中声明且需要范围校验的数值参数。
@cache
def _central_numeric_fields(config_cls: type) -> tuple:
    return tuple(item for item in fields(config_cls) if "bounds" in item.metadata)


# LLM: 直接构造和YAML归一共用纯数值判据，拒绝bool/非有限float，不为开放上限另设隐藏天花板。
# 函数用途: 按字段注解和范围元数据校验一个数值，非法时给出准确键名。
def _validate_central_number(item: object, value: object) -> None:
    key = item.name
    if item.type in (int, "int"):
        valid = type(value) is int
    else:
        try:
            valid = type(value) in (int, float) and math.isfinite(value)
        except (ValueError, OverflowError):
            valid = False
    if not valid:
        raise ValueError(f"{key}: 必须是非布尔的有限{item.type}数值")
    lower, upper = item.metadata["bounds"]
    if lower is not None and (value < lower or item.metadata.get("exclusive_minimum") and value == lower):
        raise ValueError(f"{key}: 小于允许下界或未满足严格正数约束")
    if upper is not None and value > upper:
        raise ValueError(f"{key}: 超过允许上界")


# LLM: runner_role_limits只限制本批次接纳量；与期限writer相同的角色键归一，值严格非负int且拒绝bool/碰撞。
# 函数用途: 校验并复制角色数量映射，失败不修改入参、不丢掉部分非法条目。
def validate_runner_role_limits(value: object) -> dict[str, int]:
    if not isinstance(value, dict):
        raise ValueError("runner_role_limits: 必须是角色到非负整数的映射")
    normalized: dict[str, int] = {}
    for role, limit in value.items():
        if not isinstance(role, str) or not re.fullmatch(r"[A-Za-z0-9_.*-]+", role.strip()):
            raise ValueError("runner_role_limits: 角色键无效")
        key = role.strip().lower()
        if key in normalized:
            raise ValueError("runner_role_limits: 角色键归一后碰撞")
        if type(limit) is not int or limit < 0:
            raise ValueError("runner_role_limits: 数量必须是非负整数，不能是bool")
        normalized[key] = limit
    return normalized


# LLM: __post_init__/replace使用严格校验，不用YAML的错误回默认掩盖编程错误；仅归一float类型和复制角色映射。
#   S5-A：先把 §2.2 容量键的 auto 归一为整数（唯一归一点，解析记录挂在 _capacity_resolution 供 /status 与参数中心），
#   再对归一后的值做同一严格校验；显式整数只被物理上限截断。
# 函数用途: 归一容量 auto 后拒绝非法构造和请求容量联合约束。
def validate_central_parameters(config: object) -> None:
    from ...common.capacity_profile import resolve_config_capacity

    config._capacity_resolution = resolve_config_capacity(config)
    for item in _central_numeric_fields(type(config)):
        value = getattr(config, item.name)
        _validate_central_number(item, value)
        if item.type in (float, "float"):
            setattr(config, item.name, float(value))
    config.runner_role_limits = validate_runner_role_limits(config.runner_role_limits)
    NetnsEgressConfig(**netns_config_record(config))
    if config.gateway_http_max_outstanding_requests < config.gateway_http_max_request_workers:
        raise ValueError("gateway_http_max_outstanding_requests: 必须不小于gateway_http_max_request_workers")


# LLM: YAML沿既有coercion归一，非法值告警回默认；联合回落后仍必须满足请求容量关系，不接线消费者。
#   S5-A：任一方是 auto（B5A：含输入里省略、取 schema 默认 auto 的键）时联合约束留给构造期的 auto 解析
#   （auto 的停泊容量自动不小于请求线程数），这里不回落也不告警。
# 函数用途: 将集中参数的原始配置归一为可安全构造的有效值。
def _normalize_central_parameters(data: dict[str, object], defaults: object,
                                  auto_keys: frozenset[str] = frozenset()) -> tuple[dict[str, object], list[str]]:
    out, warnings = dict(data), []
    for item in _central_numeric_fields(type(defaults)):
        key, default = item.name, getattr(defaults, item.name)
        coerce = CoercionService.coerce_int if item.type in (int, "int") else CoercionService.coerce_float
        lower, upper = item.metadata["bounds"]
        try:
            value, warn = coerce(key, out.get(key), default, min_val=lower, max_val=upper)
            _validate_central_number(item, value)
        except (TypeError, ValueError, OverflowError):
            value, warn = default, f"{key}: 非法类型、非有限数或超出范围；使用默认值"
        out[key] = value
        _append_warning(warnings, warn)
    try:
        out["runner_role_limits"] = validate_runner_role_limits(out.get("runner_role_limits", defaults.runner_role_limits))
    except ValueError as error:
        out["runner_role_limits"] = dict(defaults.runner_role_limits)
        warnings.append(str(error) + "；使用默认值")
    workers, outstanding = "gateway_http_max_request_workers", "gateway_http_max_outstanding_requests"
    if not {workers, outstanding} & auto_keys and out[outstanding] < out[workers]:
        out[outstanding] = max(getattr(defaults, outstanding), out[workers])
        warnings.append(f"{outstanding}: 小于{workers}；回落到满足联合约束的容量")
    return out, warnings


def _normalize_netns_parameters(out: dict[str, object]) -> list[str]:
    warnings = []
    ipv6 = out.get("netns_ipv6_enabled", NETNS_AGENT_FIELDS["ipv6_enabled"])
    enabled = ipv6 if type(ipv6) is bool else NETNS_AGENT_FIELDS["ipv6_enabled"]
    for name, default in NETNS_AGENT_FIELDS.items():
        key = f"netns_{name}"
        value = out.get(key, default)
        try:
            if name == "command_timeout_seconds" and isinstance(value, str):
                value = parse_netns_setting_text(name, key, value)
            validate_netns_setting(name, value, ipv6_enabled=enabled)
        except NetnsEgressConfigError as error:
            value = default
            warnings.append(f"{key}: {error}；使用随包默认值")
        out[key] = value
    return warnings


_NORMALIZE_SERVICES = (
    CredentialFieldsService,
    ModelFieldsService,
    GatewayFieldsService,
    DaemonFieldsService,
    ToolFieldsService,
    SubagentBasicFieldsService,
    AdapterFieldsService,
    HomeLayoutFieldsService,
    UserFieldsService,
    RuntimeBoolFieldsService,
    TimeoutFieldsService,
    SubagentAdvancedFieldsService,
)


class AgentConfigNormalizer:
    """Service for normalizing all non-memory AgentConfig fields."""

    # LLM: 原服务顺序不变，最后按字段元数据归一集中参数；仅返回候选和告警，不写盘或调用消费者。
    #   S5-A：§2.2 容量键写 auto 时先取出、全部归一后原样放回（整数校验链不见 auto，不告警），由构造期统一解析；
    #   显式值仍走原 coercion：非法/越界照旧告警并回落到现值默认。
    # 函数用途: 统一原配置和集中字段的类型、范围及联合约束。
    @staticmethod
    def normalize(data: dict[str, object]) -> tuple[dict[str, object], list[str]]:
        """Validate and coerce all non-memory AgentConfig fields with safe defaults."""
        from ...common.capacity_profile import AUTO_CAPACITY_KEYS, CAPACITY_AUTO, is_capacity_auto

        warnings: list[str] = []
        out: dict[str, object] = dict(data)
        defaults = default_agent_config()
        auto_keys = frozenset(key for key in AUTO_CAPACITY_KEYS if is_capacity_auto(out.get(key)))
        for key in auto_keys:
            del out[key]

        for service in _NORMALIZE_SERVICES:
            out, service_warnings = service.normalize(out, defaults)
            warnings.extend(service_warnings)

        # B5A：省略的容量键取 schema 默认（auto），联合约束同样留给构造期解析，不回落、不告警。
        omitted = frozenset(AUTO_CAPACITY_KEYS) - frozenset(data)
        out, central_warnings = _normalize_central_parameters(out, defaults, auto_keys | omitted)
        warnings.extend(central_warnings)
        warnings.extend(_normalize_netns_parameters(out))
        out.update(dict.fromkeys(auto_keys, CAPACITY_AUTO))
        return out, warnings
