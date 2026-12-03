"""配置字段的结构化索引和写入校验。此层不依赖配置装载或参数展示。"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import fields
from functools import lru_cache

# 工具读取及凭据扫描可处理的默认字符数上限。
DEFAULT_TOOL_READ_MAX_CHARS = 16_000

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
