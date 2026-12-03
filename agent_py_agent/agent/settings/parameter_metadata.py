# LLM: 参数登记表的元数据推导（单位、范围、归属模块、读取方），只读、纯函数、进程内缓存一次。
#   单位与范围按结构化规则从键名和现有校验规格推导，读取方用与 test_config_field_readers 同一套
#   属性访问/字符串键正则扫产品代码；恒开兼容布尔项只标注定义来源，其余推不出的一律留空，不抄字段名单或硬猜。改动须同步
#   parameter_registry.py、tooling/user_config_tool.py、gateway_parts/settings_control_service.py
#   与 test_parameter_metadata.py。
#   无源码发行读取构建时由同一 field_readers 扫描生成的展示快照；快照不参与配置裁决。
# 模块用途: 回答“这个参数以什么为单位、合法范围是多少、主要被哪个模块读取”，是登记表元数据的唯一推导来源。
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import fields
from functools import lru_cache
from pathlib import Path

from ._memory_coercion import _FIELDS as MEMORY_FIELDS
from ._memory_coercion import COMPACT_RECOVERY_PERCENT_RANGE, COMPACT_TRIGGER_PERCENT_RANGE
from .netns_egress_config import (
    NETNS_AUDIT_FLUSH_RANGE,
    NETNS_COMMAND_TIMEOUT_RANGE,
    NETNS_DEPLOYMENT_KEYS,
    NETNS_GATEWAY_PORT_DROP_MODES,
)

FEISHU_LOGIN_USERNAME_POLICIES = ("required", "on_unlock", "optional")


def metadata_keys(config_type: type, name: str, value: object = True) -> frozenset[str]:
    """投影同一个字段声明中的标记，不从展示分类推导写权限。"""
    return frozenset(item.name for item in fields(config_type) if item.metadata.get(name) == value)


def field_metadata(config_type: type, key: str) -> Mapping[str, object]:
    return config_type.__dataclass_fields__[key].metadata


@lru_cache(maxsize=32)
def normalized_bounds(config_type: type, group: str) -> tuple[tuple[str, tuple], ...]:
    """字段保留原归一顺序，使并行告警和跨字段规则的先后不漂移。"""
    members = sorted(
        (item for item in fields(config_type) if item.metadata.get("normalize_group", (None,))[0] == group),
        key=lambda item: item.metadata["normalize_group"][1],
    )
    return tuple((item.name, item.metadata["bounds"]) for item in members)


_STRICT_INT = re.compile(r"-?[0-9]+")


def _parse_strict_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    text = str(value).strip() if value is not None else ""
    if not _STRICT_INT.fullmatch(text):
        return None
    return int(text)


# LLM: 与配置解析同一口径校验有界整数（拒绝布尔、小数与下划线字面量），接受即按原值生效。
# 函数用途: 生成闭环策略天/秒/上限等整数参数的范围校验器。
def _int_within(
    low: int,
    high: int | None = None,
    *,
    message: str,
) -> Callable[[object], tuple[bool, str, object]]:
    def validate(value: object) -> tuple[bool, str, object]:
        number = _parse_strict_int(value)
        if number is None or number < low or (high is not None and number > high):
            return False, message, 0
        return True, "", number

    return validate


# LLM: 策略模式等封闭枚举校验，去空白并统一小写，不猜自然语言近似词。
# 函数用途: 生成枚举字符串校验器（如 observe/autonomous）。
def _choice(choices: tuple[str, ...]) -> Callable[[object], tuple[bool, str, object]]:
    allowed = frozenset(choices)
    label = "/".join(choices)

    def validate(value: object) -> tuple[bool, str, object]:
        if not isinstance(value, str):
            return False, f"必须是 {label}", ""
        normalized = value.strip().lower()
        if normalized not in allowed:
            return False, f"必须是 {label}", ""
        return True, "", normalized

    return validate


# LLM: 每个百分比项按自己的有效范围校验，范围取自配置解析的同一常量；接受的值必须原样生效，不能再被运行时夹取成别的值。
# 函数用途: 生成一个只接受 [low, high] 内整数百分比的校验函数，供自助修改白名单使用。
def _percent_within(bounds: tuple[int, int]) -> Callable[[object], tuple[bool, str, object]]:
    low, high = bounds
    return _int_within(low, high, message=f"必须是 {low}~{high} 之间的整数百分比")


# LLM: 参数中心校验/展示辅助；不越过专用写入与授权，修改须同步参数工具测试。
# 函数用途: 校验参数为正整数，不让布尔值冒充数量。
def _positive_int(value: object) -> tuple[bool, str, object]:
    return _int_within(1, None, message="必须是正整数")(value)


# LLM: 与配置解析（_memory_coercion 的 int 字段，下限 0、无上限）和运行时 compact_trigger_max_tokens 同一口径：
#   接受的值必须原样生效，所以只拒非整数和负数，不另设上限；0 表示不封顶。
# 函数用途: 校验一次自助修改提交的非负整数（比如压缩触发线的绝对 token 上限）。
def _non_negative_int(value: object) -> tuple[bool, str, object]:
    return _int_within(0, None, message="必须是 0 或正整数（0 表示不封顶）")(value)


# LLM: 参数中心校验/展示辅助；不越过专用写入与授权，修改须同步参数工具测试。
# 函数用途: 校验参数是非空文字，保留原用户输入的语义。
def _non_empty_text(value: object) -> tuple[bool, str, object]:
    text = str(value or "").strip()
    if not text:
        return False, "不能为空", ""
    return True, "", text


# LLM: 纯整数范围工厂，和AgentConfig同界；0关闭独立池，拒绝布尔/小数，不启动或重配资源；S5-A 起也接受 auto（§2.2 派生）。
# 函数用途: 为控制车道和流池生成保存时的有界容量校验。
def _pool_capacity_within(maximum: int) -> Callable[[object], tuple[bool, str, object]]:
    # LLM: 只返回校验结果，保存后仍须重启；非法输入不被当作零值启用或关闭；auto 原样返回，由配置边界归一。
    # 函数用途: 检查本次提交是 auto 或允许范围内的非负整数。
    def validate(value: object) -> tuple[bool, str, object]:
        if isinstance(value, str) and value.strip().lower() == "auto":
            return True, "", "auto"
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            return False, f"必须是 auto 或 0~{maximum}之间的整数（0关闭独立池）", 0
        if not 0 <= number <= maximum:
            return False, f"必须是 auto 或 0~{maximum}之间的整数（0关闭独立池）", 0
        return True, "", number

    return validate


# LLM: 数字序列仅表示非负有限间隔；拒绝布尔、文本元素及嵌套结构，不把它变成命令或地址配置。
# 函数用途: 归一列表、元组或JSON数字数组；仅正式YAML及原历史回滚可解析旧加载器留下的数字标量文本。
def _non_negative_numbers(value: object, *, yaml_scalars: bool = False) -> tuple[bool, str, object]:
    try:
        if isinstance(value, str):
            value = json.loads(value)
        if yaml_scalars and isinstance(value, (list, tuple)):
            value = [json.loads(number) if isinstance(number, str) else number for number in value]
        if not isinstance(value, (list, tuple)) or any(
            type(number) not in (int, float) or not math.isfinite(number) or number < 0 for number in value
        ):
            raise ValueError
        return True, "", list(value)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return False, "必须是非负有限数字列表，不能含布尔、文本或嵌套结构", []


# 凭据名只按键名最后的完整片段认：input_media_token_reserve 里的 token 是计数单位，max_tokens 是复数，都不是凭据。
# 常见缩写与组合（DB_PASS、MYSQL_PWD、SSH_PRIVATE_KEY、AWS_SECRET_ACCESS_KEY、BASIC_AUTH）同样按完整末尾片段认；
# 2026-09-27 核对登记表：补上这些写法没有新命中任何参数（auth_enabled、access_mode 不以它们结尾），边界分类不变。
_CREDENTIAL_SUFFIXES = (
    "api_key", "secret", "password", "token", "cookie", "cookies", "credential", "credentials", "encrypt_key",
    "pass", "passwd", "pwd", "private_key", "secret_key", "access_key", "auth",
)

# LLM: 参数中心登记表、聊天 /settings、user_config 与命令行 my-agent config get 共用这一条凭据判定，不再各自维护名单；
#   键名等于凭据名或以 `_凭据名` 结尾才算（完整片段，不按子串）；退休字段没有回显例外。改规则须同步 test_parameter_registry 的脱敏用例。
# 函数用途: 判断一个配置键是不是凭据（回显、记账都必须脱敏，也永远是安全边界）。
def is_credential_key(key: object) -> bool:
    text = str(key or "")
    return any(text == name or text.endswith("_" + name) for name in _CREDENTIAL_SUFFIXES)


_PACKAGE = Path(__file__).resolve().parents[2]
_DEFINITION = _PACKAGE / "agent" / "settings" / "config.py"
# 与 test_config_field_readers 同一套“字段名怎么出现在产品代码里”的正则：属性访问或字符串键。
_REFERENCE = re.compile(r"\.([A-Za-z_]\w*)|[\"']([A-Za-z_]\w*)[\"']")
# 定义/规范化/登记类文件（P8 验收后修订，2026-10-02）：这些文件只是声明、校验或登记字段，
#   不是真正消费方——P18 验收发现约 50 个键的“读取方”落在 _memory_coercion、_normalize、
#   user_config_capability、model_provider_schema 上（如 memory_compact_auto_trigger_percent 显示
#   user_config_capability，实际是 context_compactor）。排除后读取方才是实际消费方。
_DEFINITION_EXCLUDED = frozenset({
    _PACKAGE / "agent" / "settings" / "_memory_coercion.py",
    _PACKAGE / "agent" / "settings" / "config_sources.py",
    _PACKAGE / "agent" / "settings" / "runtime_scope_config.py",
    _PACKAGE / "agent" / "settings" / "services" / "_normalize.py",
    _PACKAGE / "agent" / "settings" / "user_config_capability.py",
    _PACKAGE / "agent" / "settings" / "model_provider_schema.py",
    # 离线迁移读取输入字段，不是这些配置的业务消费方。
    _PACKAGE / "agent" / "settings" / "model_credentials.py",
    # 受管owner运行白名单只按字段名登记要复制的运行字段，不是这些配置的消费方。
    _PACKAGE / "agent" / "gateway_parts" / "managed_owner_runtime.py",
    # 实时布尔开关登记表只声明热切换分类与分发规则，不是这些开关的业务消费方。
    _PACKAGE / "agent" / "settings" / "live_switches.py",
})
# 推导模块自身和登记表会以字符串引用所有字段名，扫描时必须排除，否则每个字段都“被 settings 读取”。
_SELF_EXCLUDED = frozenset({_DEFINITION, Path(__file__).resolve(),
                  _PACKAGE / "agent" / "settings" / "parameter_registry.py"}) | _DEFINITION_EXCLUDED

# 单位推导：键名结尾的后缀 → 中文单位；没有匹配的键留空（表示没有单位或不适用）。
_UNIT_SUFFIXES = (
    ("_seconds", "秒"),
    ("_ms", "毫秒"),
    ("_chars", "字符"),
    ("_bytes", "字节"),
    ("_tokens", "tokens"),
    ("_percent", "%"),
    ("_days", "天"),
    ("_hour", "小时"),
    ("_hours", "小时"),
    ("_turns", "轮"),
    ("_files", "个文件"),
    ("_pixels", "像素"),
    ("_requests", "次"),
)


# LLM: 只按键名最后一个完整记号匹配；长后缀优先（_seconds 在 _ms 前），推不出返回空串，不猜别名。
# 函数用途: 从键名后缀推导参数的单位（秒/毫秒/字符/字节/tokens/百分比等）。
def unit_for_key(key: str) -> str:
    name = str(key or "")
    for suffix, unit in _UNIT_SUFFIXES:
        if name.endswith(suffix):
            return unit
    return ""


# ---------------------------------------------------------------------------
# 范围：从现有规范化/校验规格收集（键 → 展示文本），与 normalize 链同一组常量。
# ---------------------------------------------------------------------------

# LLM: memory 的 _FIELDS 自带类型与范围；kind=choice 转枚举，compact_*_percent 用与运行时同源的百分比常量，
#   其余 int 用 min/max。只读，返回一个稳定的展示文本表。
# 函数用途: 把 memory 字段的校验规格转换成参数登记表用的范围文本。
def _memory_range_texts() -> dict[str, str]:
    texts: dict[str, str] = {}
    for spec in MEMORY_FIELDS:
        text = _memory_spec_range_text(spec)
        if text:
            texts[spec.field_name] = text
    return texts


# LLM: 单独一层 if 链，避免过深嵌套；clamped_int按同一规格的上下界展示，不能丢失canonical压缩的50–95范围。
# 函数用途: 按 memory 字段的类型/范围种类生成单个字段的范围展示文本。
def _memory_spec_range_text(spec: object) -> str:
    if spec.kind == "choice":
        return "|".join(sorted(spec.choices or ()))
    if spec.kind == "compact_trigger_percent":
        return _range_text(COMPACT_TRIGGER_PERCENT_RANGE[0], COMPACT_TRIGGER_PERCENT_RANGE[1])
    if spec.kind == "compact_recovery_percent":
        return _range_text(COMPACT_RECOVERY_PERCENT_RANGE[0], COMPACT_RECOVERY_PERCENT_RANGE[1])
    if spec.kind in {"int", "clamped_int"}:
        return _range_text(spec.min_value, spec.max_value)
    return ""


# LLM: 空界用“≥min / ≤max”表示，两端都有就是“min-max”；整数按整数显示，整数值的浮点
#   （如 0.0/1.0）也显示成整数，避免登记表出现“0.0-1.0”这种噪音。
# 函数用途: 把 (min, max) 界对排成给人看的范围文本。
def _range_text(min_value: object, max_value: object) -> str:
    def _fmt(value: object) -> str:
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)

    if min_value is None and max_value is None:
        return ""
    if max_value is None:
        return f"≥{_fmt(min_value)}"
    if min_value is None:
        return f"≤{_fmt(max_value)}"
    return f"{_fmt(min_value)}-{_fmt(max_value)}"


# LLM: 组装全部范围文本：memory 规格、工具整数表、Gateway 整数/浮点表、其余 Service 字面量与枚举；同键不重复。
# 函数用途: 返回参数登记表用的完整范围文本表（键 → 范围/枚举），推不出的键不在表里。
@lru_cache(maxsize=1)
def ranges() -> dict[str, str]:
    from .config import AgentConfig

    merged = {}
    for item in fields(AgentConfig):
        if not item.metadata.get("catalog_range"):
            continue
        if "choices" in item.metadata:
            merged[item.name] = "|".join(item.metadata["choices"])
        else:
            merged[item.name] = _range_text(*item.metadata["bounds"])
    merged.update({
        "netns_audit_flush_max_events": _range_text(*NETNS_AUDIT_FLUSH_RANGE),
        "netns_command_timeout_seconds": _range_text(*NETNS_COMMAND_TIMEOUT_RANGE),
        "netns_gateway_port_drop_mode": "|".join(NETNS_GATEWAY_PORT_DROP_MODES),
    })
    merged.update(_memory_range_texts())
    return {key: text for key, text in merged.items() if text}


# ---------------------------------------------------------------------------
# 读取方与归属模块：与 test_config_field_readers 同一套引用扫描。
# ---------------------------------------------------------------------------


# LLM: 只读规范任务与产品代码；排除自身模块和定义文件，避免字符串键把“登记表”当成读取方。
#   归属模块取引用最多的文件相对 agent_py_agent 的顶层（agent 包内细分到第二段），读取方返回该文件相对名。
#   已迁入目录的决策字段不再归 AgentConfig，不制造读取旧平铺值的虚假消费方。
#   默认True且不属实时开关的兼容布尔项，只展示定义来源并明确不是运行时读取方；不读取配置实例或恢复开关分支。
# 函数用途: 扫描主要读取方，为恒开兼容字段保留诚实标注的定义来源。
@lru_cache(maxsize=1)
def field_readers() -> dict[str, tuple[str, str]]:
    from .config import AgentConfig
    from .live_switches import LIVE_SWITCH_KEYS

    snapshot = _PACKAGE / "config" / "parameter_readers.json"
    if snapshot.is_file():
        payload = json.loads(snapshot.read_text(encoding="utf-8"))
        if payload.get("schema") != "my-agent.parameter-readers.v1":
            raise ValueError("参数读取方快照版本不支持")
        readers = payload["readers"]
        if not isinstance(readers, dict) or any(
            not isinstance(key, str) or not isinstance(value, list)
            or len(value) != 2 or not all(isinstance(item, str) for item in value)
            for key, value in readers.items()
        ):
            raise ValueError("参数读取方快照格式错误")
        return {key: tuple(value) for key, value in readers.items()}
    counts: dict[str, dict[str, int]] = {}
    for path in _PACKAGE.rglob("*.py"):
        _count_references(path, counts)
    mapped = {}
    # log_level 经 apply_log_level 应用（定义在 config.py，已排除），调用点在 runtime_config_env/
    # runtime_config_task，没有直接的属性访问或字符串键引用，补显式映射指向真实消费方。
    mapped["log_level"] = ("settings", "agent/settings/services/runtime_config_env")
    # 实时开关名单是现存布尔策略的权威分类；其余恒开布尔字段仅为配置兼容保留，不复制State-B键名。
    declaration = _DEFINITION.relative_to(_PACKAGE).with_suffix("").as_posix()
    for item in fields(AgentConfig):
        if item.default is True and item.name not in LIVE_SWITCH_KEYS:
            mapped[item.name] = (
                _owner_module(declaration), f"{declaration}（兼容定义，非运行时读取方）")
    picked = {item.name: _reader_for(item.name, counts, mapped) for item in fields(AgentConfig)}
    return {name: reader for name, reader in picked.items() if reader is not None}


# LLM: 跳过测试目录与自身/定义文件；读不出的文件忽略（只影响展示，不影响任何判定）。副作用：只往 counts 累加引用次数。
# 函数用途: 统计一个源码文件里每个属性名/字符串键被引用的次数。
def _count_references(path: Path, counts: dict[str, dict[str, int]]) -> None:
    if "tests" in path.relative_to(_PACKAGE).parts or path.resolve() in _SELF_EXCLUDED:
        return
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    relative = str(path.relative_to(_PACKAGE).with_suffix(""))
    for attribute, key in _REFERENCE.findall(text):
        per_module = counts.setdefault(attribute or key, {})
        per_module[relative] = per_module.get(relative, 0) + 1


# LLM: 引用最多的文件为读取方；次数打平时取相对路径排在最后的那个（只看次数和路径，与文件系统遍历顺序无关——
#   GitHub 的 Linux 与 macOS 遍历顺序不同，api_base 有 6 个文件各引用 5 次，曾让 CI 和本机取到不同文件）。没有直接引用的决策
#   字段用 decision_config_fields 映射补；都没有返回 None。只读。
# 函数用途: 为一个配置字段选出主要读取方与归属模块。
def _reader_for(name: str, counts: dict[str, dict[str, int]], mapped: dict[str, tuple[str, str]]) -> tuple[str, str] | None:
    if name in NETNS_DEPLOYMENT_KEYS:
        return "attempt", "agent/attempt/netns_egress"
    per_module = counts.get(name)
    if per_module:
        reader = max(per_module, key=lambda module: (per_module[module], module))
        return _owner_module(reader), reader
    return mapped.get(name)


# LLM: agent 包内文件多，归属模块细分到 agent/ 的第二段（conversation、agent_core、settings…），
#   其它顶层（cli、scripts、frontend）保持第一段。只读。
# 函数用途: 从一个读取方文件相对名算出它所属的顶层模块名。
def _owner_module(relative: str) -> str:
    parts = relative.split("/")
    if len(parts) >= 2 and parts[0] == "agent":
        return parts[1]
    return parts[0] if parts else ""


__all__ = ["field_readers", "ranges", "unit_for_key"]
