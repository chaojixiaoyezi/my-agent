# LLM: Gateway 进程数属于部署边界；用户并发额度留高级层，仅认证管理员控制入口可写，actor 字符串不授权。
# LLM: 本模块是"哪些配置项模型/用户可以自助改"的**唯一权威**，CLI(`my-agent config set`)与模型工具都从这里取名单、
#   校验和生效语义，不得各自维护第二份。安全边界（权限模式、危险根、凭据、模型密钥、宿主控制面路径）
#   永不进白名单：不是"暂时没开放"，而是结构上不允许模型自行改变。
#   生效语义必须如实报告：当前进程持有启动时加载的 AgentConfig，写盘后要等下一轮/下一次会话/网关重启，
#   不能声称"已经生效"。
# 模块用途: 给用户与模型提供受控、可校验、能报告来源与生效时机的配置读写能力。
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ._memory_coercion import COMPACT_RECOVERY_PERCENT_RANGE
from .config_io import load_simple_yaml
from .netns_egress_config import (
    NETNS_DEPLOYMENT_KEYS,
    NetnsEgressConfig,
    NetnsEgressConfigError,
    netns_env_source,
)

# 生效时机（如实报告，不夸大）
EFFECT_NEXT_SESSION = "next_session"
EFFECT_GATEWAY_RESTART = "restart_gateway"
# 用到时按文件现读的项（如 learnpack 两个自动装开关）：保存即生效。
EFFECT_IMMEDIATE = "immediate"
EFFECT_AUTH_PIPELINE = "auth_pipeline"
FEISHU_LOGIN_USERNAME_POLICIES = ("required", "on_unlock", "optional")

_EFFECT_TEXT = {
    EFFECT_NEXT_SESSION: "保存后对**下一次新建会话**生效；当前正在跑的会话仍用已加载的值。",
    EFFECT_IMMEDIATE: "保存后马上生效：用到这个开关时会按文件重新读取，不用重启 Gateway。",
    EFFECT_AUTH_PIPELINE: ("运行中的 Gateway 已装配鉴权中间件时，通过认证组合校验的新值可热更新。"
                           "尚未装配鉴权中间件时，需重启 Gateway 才能应用。"),
    EFFECT_GATEWAY_RESTART: ("保存后需要重启 Gateway 才生效（命令行会话下次启动时读取）；当前进程不会热加载。"
                             "管理员可以发 /restart 或让 my-agent 安全重启 Gateway。"),
}


# LLM: 参数中心校验/展示辅助；不越过专用写入与授权，修改须同步参数工具测试。
# 函数用途: 返回某个生效时机给人看的说明文字。
def effect_text(effect: str) -> str:
    return _EFFECT_TEXT.get(effect, "")


# LLM: 一个可自助修改项＝键名 + 人类说明 + 纯函数校验 + 生效时机。校验只做区间/枚举等客观判断，
#   不解析自然语言，也不接受空值含糊放行。
# 类用途: 描述一个用户可自助修改的配置项及其合法取值。
@dataclass(frozen=True)
class TunableSpec:
    key: str
    describe: str
    validate: Callable[[object], tuple[bool, str, object]]
    effect: str = EFFECT_NEXT_SESSION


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


# LLM: 白名单宁窄勿宽：新池只调整已存在执行器的有界容量，不扩大认证、路径或模型路由权限。
# 常量用途: 声明可自助修改的配置项。
TUNABLE_KEYS: dict[str, TunableSpec] = {
    "background_agent_idle_retire_hours": TunableSpec(
        key="background_agent_idle_retire_hours",
        describe="无未决义务的后台代理的空闲自动退役时限（小时，0 关闭）",
        validate=_int_within(0, None, message="必须是 0 或正整数小时（0 表示关闭自动退役）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "enable_self_learning": TunableSpec(
        key="enable_self_learning",
        describe="自学习与后台生命周期维护总开关（默认 true）；关闭后暂停后台自动总结与自动维护，人工显式操作仍可用",
        validate=lambda value: (True, "", value),
        effect=EFFECT_IMMEDIATE,
    ),
    "feishu_login_username_policy": TunableSpec(
        key="feishu_login_username_policy",
        describe="飞书私聊已设密码的用户补设登录账号名的时机",
        validate=_choice(FEISHU_LOGIN_USERNAME_POLICIES),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_maintenance_mode": TunableSpec(
        key="self_learning_maintenance_mode",
        describe="自学习托管维护模式（observe=只观察，autonomous=自动合并/退场/冷藏/归档/清理，默认 autonomous）",
        validate=_choice(("observe", "autonomous")),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_max_skills": TunableSpec(
        key="self_learning_max_skills",
        describe="活跃非豁免自学技能槽位上限（默认 50，0 表示不限；已固定、待确认、在途及明确引用豁免）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_recommended_limit": TunableSpec(
        key="self_learning_recommended_limit",
        describe="默认常用目录最多展示的自学技能数（默认 50，0 表示不限；不影响完整搜索与显式读取）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_recommended_explore_percent": TunableSpec(
        key="self_learning_recommended_explore_percent",
        describe="常用推荐目录预留给探索自学技能的比例（0~100 整数百分比，默认 20；0 关闭探索名额）",
        validate=_percent_within((0, 100)),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_merge_similarity_percent": TunableSpec(
        key="self_learning_merge_similarity_percent",
        describe="候选技能或同源方法自动去重合并的相似度阈值（0~100 整数百分比，默认 70；0 关闭自动合并）",
        validate=_percent_within((0, 100)),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_keep_versions": TunableSpec(
        key="self_learning_keep_versions",
        describe="自治维护下未引用技能保留的最近修订数（默认 5，0 表示不裁剪；当前激活与受保护修订永保留）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_cool_seconds": TunableSpec(
        key="self_learning_cool_seconds",
        describe="自学技能闲置多少秒后进入冷藏（默认 604800=7 天，0 表示关闭冷藏）",
        validate=_int_within(0, None, message="必须是 0 或正整数（秒，0 表示关闭冷藏）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_archive_seconds": TunableSpec(
        key="self_learning_archive_seconds",
        describe="自学技能连续闲置多少秒后进入归档（默认 1296000=15 天，0 表示关闭闲置归档）",
        validate=_int_within(0, None, message="必须是 0 或正整数（秒，0 表示关闭闲置归档）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "self_learning_evict_seconds": TunableSpec(
        key="self_learning_evict_seconds",
        describe="已归档自学技能从 archived_at 起算的保留宽限与清理秒数（默认 1296000=15 天，0 表示永久归档不过期）",
        validate=_int_within(0, None, message="必须是 0 或正整数（秒，0 表示永久归档不过期）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "memory_lesson_archive_days": TunableSpec(
        key="memory_lesson_archive_days",
        describe="已接受教训连续未被引用多少天后自动归档（0~3650 整数天，默认 15；0 表示关闭教训自动归档）",
        validate=_int_within(0, 3650, message="必须是 0~3650 之间的整数（天，0 表示关闭教训自动归档）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "user_profile_dream_entry_threshold": TunableSpec(
        key="user_profile_dream_entry_threshold",
        describe="USER.md 周期性做梦整合的条目数触发阈值（0~10000 整数条，默认 70；0 表示关闭条目数触发）",
        validate=_int_within(0, 10_000, message="必须是 0~10000 之间的整数（条，0 表示关闭条目数触发）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "user_profile_dream_token_threshold": TunableSpec(
        key="user_profile_dream_token_threshold",
        describe="USER.md 周期性做梦整合的 token 估算触发阈值（0~200000 整数，默认 5000；0 表示关闭 token 触发）",
        validate=_int_within(0, 200_000, message="必须是 0~200000 之间的整数（tokens，0 表示关闭 token 触发）"),
        effect=EFFECT_IMMEDIATE,
    ),
    "memory_runtime_fact_recent_tests": TunableSpec(
        key="memory_runtime_fact_recent_tests",
        describe="运行中每轮实时事实进度最多扫描的近期测试调用条数（默认 20；0 = 跳过实时测试提取）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "memory_compact_auto_continue_max_depth": TunableSpec(
        key="memory_compact_auto_continue_max_depth",
        describe="单次 run 内自动 compact 后允许续跑的最大深度硬顶（默认 50；0 = 不限制）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "task_progress_auto_continue_max_retries": TunableSpec(
        key="task_progress_auto_continue_max_retries",
        describe="普通回合清单仍有可执行项时的轮内自动续跑次数（默认 3，0 关闭）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "technical_cutoff_continuation_max_count": TunableSpec(
        key="technical_cutoff_continuation_max_count",
        describe="宿主技术截断后单次任务最多允许的续跑片数（默认 3；0 = 不限制）",
        validate=_non_negative_int,
        effect=EFFECT_IMMEDIATE,
    ),
    "tool_discovery_cache_pin_enabled": TunableSpec(
        key="tool_discovery_cache_pin_enabled",
        describe="工具发现默认保留当前缓存段的原生工具表，支持按名调用的协议可在下次压缩前使用工具结果中的定义",
        # 布尔解析与拒绝仍交给 parameter_changes 的统一标量校验，不复制另一份合法取值表。
        validate=lambda value: (True, "", value),
        effect=EFFECT_IMMEDIATE,
    ),
    "tui_agent_view_cache_max_count": TunableSpec(
        key="tui_agent_view_cache_max_count",
        describe="TUI子代理详情页缓存的展示runtime上限，超出按最近最少使用回收不在当前导航路径上的页（默认32，最小1）",
        validate=_positive_int,
        effect=EFFECT_NEXT_SESSION,
    ),
    "model_retry_backoff_seconds": TunableSpec(
        key="model_retry_backoff_seconds",
        describe="可重试模型HTTP错误的退避秒数列表，默认[2.0, 5.0, 15.0]，空列表不增加退避",
        validate=_non_negative_numbers,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "model_call_max_seconds": TunableSpec(
        key="model_call_max_seconds",
        describe="单次流式模型调用首包到达（TTFT）后的最长持续生成秒数（默认 900，0 表示不限制；到期按可恢复 length 截断收口）",
        validate=_non_negative_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "gateway_http_control_lane_workers": TunableSpec(
        key="gateway_http_control_lane_workers",
        describe="控制请求VIP车道的独立线程数，0关闭独立车道（默认 auto=Gateway 按宿主派生、至少10，范围0~128）",
        validate=_pool_capacity_within(128),
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "gateway_native_stream_max": TunableSpec(
        key="gateway_native_stream_max",
        describe="Web/SSE独立流池容量，飞书不占用，0关闭独立池（默认 auto=Gateway 按宿主派生、至少128，范围0~16384）",
        validate=_pool_capacity_within(16384),
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "memory_compact_trigger_percent": TunableSpec(
        key="memory_compact_trigger_percent",
        describe="会话压缩的管理员默认比例（50~95，默认80；管理员强制、会话和用户策略另行解析）",
        validate=_percent_within((50, 95)),
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "memory_compact_recovery_target_percent": TunableSpec(
        key="memory_compact_recovery_target_percent",
        describe="compact 之后的健康目标百分比（25~80，默认 60）",
        validate=_percent_within(COMPACT_RECOVERY_PERCENT_RANGE),
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "memory_compact_auto_trigger_max_tokens": TunableSpec(
        key="memory_compact_auto_trigger_max_tokens",
        describe="自动 compact 触发线的绝对 token 上限（0 表示不封顶，默认 0；大于 0 时触发线取「窗口 × 百分比」和它的较小值）",
        validate=_non_negative_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "tool_read_max_chars": TunableSpec(
        key="tool_read_max_chars",
        describe="单次读文件返回的最大字符数",
        validate=_positive_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_app_id": TunableSpec(
        key="feishu_app_id",
        describe="飞书应用 App ID（接入飞书通道用）",
        validate=_non_empty_text,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_app_secret": TunableSpec(
        key="feishu_app_secret",
        describe="飞书应用 App Secret（写入时不回显明文）",
        validate=_non_empty_text,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_verification_token": TunableSpec(
        key="feishu_verification_token",
        describe="飞书事件订阅 Verification Token",
        validate=_non_empty_text,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_encrypt_key": TunableSpec(
        key="feishu_encrypt_key",
        describe="飞书事件订阅 Encrypt Key",
        validate=_non_empty_text,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_callback_port": TunableSpec(
        key="feishu_callback_port",
        describe="飞书回调监听端口",
        validate=_positive_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "feishu_webhook_max_body_bytes": TunableSpec(
        key="feishu_webhook_max_body_bytes",
        describe="飞书 webhook 单次请求最大正文字节数",
        validate=_positive_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
    "background_process_settled_ttl_seconds": TunableSpec(
        key="background_process_settled_ttl_seconds",
        describe="宿主冷启动自动回收已终态遗留后台进程的最小保留秒数（0 关闭；只回收已证实终态且超过此秒数的进程，活跃与未知状态保留）",
        validate=_non_negative_int,
        effect=EFFECT_GATEWAY_RESTART,
    ),
}

# LLM: 拒绝名单是**结构性**的：这些项要么决定谁能读写什么（权限/路径），要么是宿主或供应商凭据，
#   要么属于宿主控制面。模型永远不能自行改；用户要改就走宿主入口或人工编辑。
# 常量用途: 声明模型不可自行修改的配置项与原因。
BOUNDARY_KEYS: dict[str, str] = {
    **dict.fromkeys(NETNS_DEPLOYMENT_KEYS, "宿主出站部署项；由部署者编辑实际启动配置后重启，不能从会话覆盖"),
    "force_compact_trigger_percent": "管理员压缩强制策略；模型不能自助解除或伪造管理员锁，须走宿主管理入口",
    "im_group_authorization_required": "群能力显式授权的部署安全边界；模型不能关闭或绕过",
    "feishu_bot_subscriptions_enabled": "群机器人消息订阅的部署安全边界；模型不能自行扩大接收范围",
    "feishu_user_subscriptions_enabled": "群成员消息订阅的部署安全边界；模型不能自行扩大接收范围",
    "owner_default_permission_mode": "部署默认确认策略；仅部署者修改，模型不能扩大自身执行策略",
    "command_approval_filter_enabled": "共享部署的命令审批过滤开关；仅部署者修改",
    "target_scope_policy_enabled": "共享部署的目标范围约束开关；仅部署者修改",
    "tool_approval_timeout_seconds": "工具确认绝对截止；模型不能延长或关闭保护",
    "feishu_cli_backend_enabled": "决定宿主飞书请求后端；模型不能自行切换执行后端",
    "feishu_user_oauth_enabled": "本人OAuth功能的部署开关，模型不能自行启用",
    "feishu_oauth_redirect_uri": "OAuth准确回调地址，模型不能修改认证去向",
    "feishu_oauth_scopes": "部署允许申请的本人飞书授权范围，模型不能扩权",
    "skill_transfers_enabled": "跨owner内容导出/接收控制面开关；模型不能自行启用或代替双端本人确认",
    "im_model_cards_enabled": "私人模型配置卡的部署开关；模型不能自行启用密钥输入控制面",
    "feishu_cloud_verify_sheet_writes_enabled": "云表格写后核验的部署策略；模型不能关闭核验后声称已验证",
    "access_mode": "决定工具/命令的权限档位，属于安全边界",
    "path_access_mode": "决定路径访问模式（normal/full），属于安全边界",
    "path_dangerous_roots": "决定危险目录清单，属于安全边界",
    "shell_sandbox_hide_user_home": "决定 Shell 沙箱能否读用户家目录，属于安全边界",
    "plugin_legacy_sandbox_default": "决定老插件以后授权的收紧默认；仅管理员/settings可改，模型不能改或降级固定激活",
    "api_key": "供应商凭据，不能由模型改写",
    "api_key_env": "供应商凭据来源，不能由模型改写",
    "memory_curator_model_profile": "后台辅助模型（统一用于记忆整理与技能自学习）档案编号；留空关闭后台自动整理与自学习，仅用户经 /model 或 /settings 修改，模型不能改",
    "embedding_model_profile": ("决定把记忆内容发给哪个嵌入服务商；用户经 /settings 或 /model → 选择模型 → 向量模型 修改。"
                                "模型只在本机管理员下、目标是本人目录里的嵌入档案且端点主机与默认对话模型相同时，经 manage_models "
                                "代为设置（用户 10-02 拍板；比对的是启动时的默认对话模型）；主机不同要用户自己在 /model 里选。"
                                "设好后模型也不能经 manage_models 改地址、挪服务商或删除把它换到别的主机，其余情况模型不能改"),
    "enable_capability_package_selection": "决定模型能否在新任务里一次选择能力包（C16：开不开由用户决定）；仅用户经 /settings 修改，模型不能改",
    "conversation_method_carry_enabled": "决定是否往模型提示里带本会话在用的方法（用户决定）",
    "enable_memory_search_tool": "决定主模型是否多一个读取本人长期记忆的工具（J9：开不开由用户决定）；仅用户经 /settings 修改，模型不能改",
    "capability_pack_host_verification_enabled": "决定宿主是否自动运行能力包里的检查程序（执行包内代码，属于安全边界）；仅用户经 /settings 修改，模型不能改",
    "capability_pack_self_install_enabled": "决定她能否不经确认自己装上她做的能力包（learnpack，装不装由用户决定）；仅用户经 /settings 修改，模型不能改",
    "plugin_self_install_enabled": "决定她能否不经确认自己装上并启用她造的插件（插件会运行程序，装不装由用户决定）；仅用户经 /settings 修改，模型不能改",
    "my_agent_home": "宿主数据根，属于宿主控制面",
    "my_agent_owner_provider": "owner 身份解析，属于宿主控制面",
    "my_agent_owner_kind": "owner 身份解析，属于宿主控制面",
    "my_agent_owner_id": "owner 身份解析，属于宿主控制面",
    **dict.fromkeys(("new_owner_network_template_external", "new_owner_network_template_external_group",
                     "new_owner_network_template_local"),
                    "新 owner 首次网络权限模板；只由完整宿主管理员经 GET/POST /admin/network-policies/defaults 维护，"
                    "模型、/settings 与配置文件都不能修改"),
}

# LLM: 边界项仍对模型不可写；只有已认证管理员 /settings 的短生命周期授权能写这些项，不以 actor 标签授权。
#   收的是“会改变模型看到的内容、要用户显式开关”的功能开关：subagent_takeover_hint_enabled（C4 接替提示，
#   capability 配置）、subagent_input_media_enabled（第 14 条子代理带图，capability 配置）、action_candidate_auto_execute_enabled
#   （J16 宿主自动点击，capability 配置）与 enable_memory_search_tool 同类，管理员要能用 /settings 打开和关闭，不能只剩手改文件一条路。
#   computer_use_observation_enabled（J16 屏幕观察“只看档”，capability 配置）同属这一类：它只交出只读的 observe_window，
#   不改上游执行权威；正式档 computer_use_enabled（能点击、能输入，交出上游鼠标键盘）**刻意不收**，继续只能手改配置文件。
# 常量用途: 列出用户设置命令可以修改、模型工具始终不能修改的边界参数。
USER_SETTINGS_BOUNDARY_KEYS = frozenset(
    {"memory_curator_model_profile", "embedding_model_profile", "enable_capability_package_selection", "conversation_method_carry_enabled",
     "enable_memory_search_tool", "subagent_takeover_hint_enabled", "subagent_input_media_enabled",
     "capability_pack_host_verification_enabled", "action_candidate_auto_execute_enabled",
     "computer_use_observation_enabled", "plugin_events_enabled",
     # 包内 MCP 服务的启用安全边界，只允许用户在 /settings 修改。
     "capability_pack_mcp_enabled",
     # 包服务驻留期限是资源安全边界，模型不能取消空闲回收。
     "capability_pack_mcp_idle_stop_seconds",
     # learnpack：能力包、插件两个"自动装"开关；打开等于让她不经确认安装，开关只给管理员。
     "capability_pack_self_install_enabled", "plugin_self_install_enabled",
     # B5：收紧征询的等待预算。它登记成边界是为了防模型放大预算（模型 set/reset/revert 一律拒），
     # 但管理员本就该能调：调大只会多等，超时仍收紧成 ask，不会变松。
     # 老插件权限：老格式新授权默认收紧是安全边界，模型不能改或降级已收紧的固定激活。
     "plugin_tool_gate_timeout_ms",
     "plugin_legacy_sandbox_default",
     # 规则来源开关只允许现有可信用户/settings修改；不授予额外路径/网络许可。
     "agents_source_enabled", "agents_source_network_enabled", "gateway_user_inflight_limit"})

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


# 映射里“值一律遮住、只留键名”的容器：请求头与环境变量。按容器名的最后一个片段认（model_custom_headers、env），
# 不按请求头名或变量名写死名单——名字是开放的，容器的角色才是结构事实。
_SECRET_CONTAINERS = frozenset({"headers", "header", "env", "environ", "environment"})
_MASK = "***"
# 值本身形如密钥的通用格式前缀（跨服务商：OpenAI/Anthropic/GitHub/Slack/JWT/AWS 等令牌都以这些开头）。
# 只认格式标识，不写死某家服务商；命中即把“名=值”里的值遮住。
_TOKEN_PREFIXES = ("sk-", "sk_", "ghp_", "gho_", "xoxb-", "xoxp-", "xoxa-", "eyj", "akia", "aiza",
                   "ya29.", "glpat-", "github_pat_", "hf_", "rpk_", "nvapi-")
# 列表里一项的“请求头行”或“名字=值”形状：名字由 HTTP token 字符组成，后接 = 或 :（: 后紧跟 // 的是网址，交给网址规则）
_ENTRY_SHAPE = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+(?:=|:(?!//))")
# 文本里空白分隔的“名字=值”：名字在开头、空白或引号之后（网址查询串里的 ?token= 交给网址规则）；
# 值到下一个空白为止，引号开头的值到配对引号为止（libpq 的 password='a b'）
_TEXT_PAIR = re.compile(r"""(?<![^\s"'])(-*[A-Za-z_][\w.-]*)=('[^']*'?|"[^"]*"?|\S+)""")
# 文本里的网址：scheme:// 起，到下一个空白为止（修改记录外层的 YAML 引号已先剥掉）
_URL_IN_TEXT = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")


# LLM: 小写、连字符与点当下划线、去掉开头的下划线，让 X-Api-Key、--api-key、db.password 与 api_key、password 走同一条凭据判定。
# 函数用途: 把键名、请求头名、命令行参数名规范成凭据判定用的形式。
def _plain_name(value: object) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(".", "_").lstrip("_")


# LLM: 空值不算泄露，原样返回；文本保留前 3 个字符便于认出是哪个凭据（与原顶层凭据回显一致）；映射（如 auth: {type, token}）
#   保留键名、值逐个遮住，结构仍看得见；其它类型整体换成 ***。
# 函数用途: 把一个凭据位置上的值遮住。
def _masked_leaf(value: object) -> object:
    if value is None or value == "":
        return value
    if isinstance(value, Mapping):
        return {key: _masked_leaf(item) for key, item in value.items()}
    if isinstance(value, str):
        return f"{value[:3]}{_MASK}" if len(value) > 3 else _MASK
    return _MASK


# LLM: 只看查询参数名（规范化后按 is_credential_key 认），名字不是凭据或值为空时原样返回；由 _masked_url 逐对调用。
# 函数用途: 查询参数名是凭据时（如 ?token=、&api_key=）遮住它的值。
def _masked_query_pair(pair: str) -> str:
    name, separator, value = pair.partition("=")
    return f"{name}={_masked_leaf(value)}" if separator and value and is_credential_key(_plain_name(name)) else pair


# LLM: 只由 _masked_text 对文本里找出的每个网址调用。只动“scheme://用户:密码@主机”里的密码和名字是凭据的查询参数值；
#   没有要遮的内容时原文返回（不重新拼接网址），解析失败也原文返回，不猜。
# 函数用途: 遮住网址里夹带的密码与令牌（如带密码的代理地址、带 ?token= 的回调地址）。
def _masked_url(text: str) -> str:
    try:
        parts = urlsplit(text)
        password = parts.password
    except ValueError:
        return text
    pairs = parts.query.split("&") if parts.query else []
    masked_pairs = [_masked_query_pair(pair) for pair in pairs]
    if not password and masked_pairs == pairs:
        return text
    netloc = parts.netloc.replace(f":{password}@", f":{_MASK}@", 1) if password else parts.netloc
    return urlunsplit(parts._replace(netloc=netloc, query="&".join(masked_pairs)))


# LLM: 名字是凭据时遮住整个值；否则值本身再按自由文本处理——引号括起的值里还可能有 password=…，值也可能是网址。
#   值自身形如密钥（长随机串、常见 token 前缀）也遮，规则只看结构（长度、字符集、前缀），不写死服务商。
# 函数用途: 处理文本里的一处“名字=值”。
def _masked_text_pair(match: re.Match) -> str:
    name, value = match.group(1), match.group(2)
    if is_credential_key(_plain_name(name)) or _looks_like_secret(value):
        return f"{name}={_masked_leaf(value)}"
    return f"{name}={_masked_text(value)}"


# LLM: 不跟在开关后面、名字也不像凭据的“名=值”里，值如果是密钥形态也要遮：长随机串（>=24 字符、无空白、
#   无路径/网址特征、字符集限于字母数字和常见 token 符号、且混用字母与数字或大小写）或常见 token 前缀。
#   规则只看结构，普通值（主机名、纯数字、路径、网址、带空格句子）不遮。
# 函数用途: 判断一段“名=值”的值是不是形如密钥，需要整体遮住。
def _looks_like_secret(text: object) -> bool:
    if not isinstance(text, str) or not text:
        return False
    low = text.lower()
    if any(low.startswith(prefix) for prefix in _TOKEN_PREFIXES):
        return True
    if len(text) < 24 or any(char.isspace() for char in text) or "://" in text:
        return False
    if "/" in text or "\\" in text or "@" in text:
        return False
    if not re.fullmatch(r"[A-Za-z0-9._~+=\-]+", text):
        return False
    has_alpha = any(char.isalpha() for char in text)
    has_digit = any(char.isdigit() for char in text)
    has_mixed_case = any(char.isupper() for char in text) and any(char.islower() for char in text)
    return has_alpha and (has_digit or has_mixed_case)


# LLM: 顶层文本、映射里的文本和列表项最后都走这里：先按空白拆出“名字=值”，名字是凭据的遮值（libpq 的 password=…），
#   再找出每个网址遮密码与凭据查询参数。修改记录里的文本值带 YAML 引号，先剥掉外层引号再处理。没有要遮的内容时原文返回。
# 函数用途: 对一段自由文本脱敏。
def _masked_text(text: str) -> str:
    if len(text) > 1 and text[0] == text[-1] and text[0] in "\"'":
        return text[0] + _masked_text(text[1:-1]) + text[0]
    paired = _TEXT_PAIR.sub(_masked_text_pair, text)
    return _URL_IN_TEXT.sub(lambda match: _masked_url(match.group(0)), paired)


# LLM: 按规范化名字的最后一段认（headers/header/env/environ/environment），不按请求头名或变量名写死名单；映射与开关共用。
# 函数用途: 判断一个键名或开关名是不是请求头/环境变量容器（model_custom_headers、env、--header、--env）。
def _is_secret_container(name: object) -> bool:
    return _plain_name(name).split("_")[-1] in _SECRET_CONTAINERS


# LLM: 请求头、环境变量容器里的值一律遮住只留键名；其它映射里键名命中 is_credential_key 的值遮住，其余按键名递归。
# 函数用途: 返回脱敏后的映射副本。
def _masked_mapping(name: str, value: Mapping) -> dict:
    hide_all = _is_secret_container(name)
    return {key: _masked_leaf(item) if hide_all or is_credential_key(_plain_name(key)) else _masked_node(str(key), item)
            for key, item in value.items()}


# LLM: 请求头或环境变量写成一项文本（"Authorization: Bearer …"、"GITHUB_TOKEN=…"）时，从最早的 : 或 = 切开只留名字；
#   没有分隔符说明这一项本身就是名字（docker 的 --env NAME 从宿主继承值），原样返回。
# 函数用途: 把一条文本形式的请求头或环境变量遮到只剩名字。
def _masked_entry(text: str) -> str:
    cut = min((index for index in (text.find(":"), text.find("=")) if index > 0), default=-1)
    return text if cut < 0 else f"{text[:cut + 1]}{_masked_leaf(text[cut + 1:])}"


# LLM: 按开关名或“名字=值”里名字的角色遮值：凭据名（--api-key、GITHUB_TOKEN）遮整个值，请求头/环境变量容器（--header、--env）
#   只留值里的名字；没有特殊角色返回 None，由调用方继续按形状和自由文本处理。
# 函数用途: 按名字的角色遮住它带的值。
def _masked_by_role(name: str, value: str) -> str | None:
    if is_credential_key(name):
        return str(_masked_leaf(value))
    return _masked_entry(value) if _is_secret_container(name) else None


# LLM: 带 = 的开关（--token=…）规范化后是 token=…，既不是凭据名也不是容器名，不会误把下一项当值遮住。
# 函数用途: 前一项是开关（以 - 开头）时返回规范化的开关名，否则返回空串。
def _flag_name(value: object) -> str:
    return _plain_name(value) if isinstance(value, str) and value.startswith("-") else ""


# LLM: 一项自身是“名字=值”且名字有角色时整项都是值（--token=…、docker 的 GITHUB_TOKEN=…、--env=NAME=…、--header=名字: 值，
#   值里的空格属于同一个参数）；名字没有角色时整项按自由文本处理（空白分隔的“名字=值”、网址）。
# 函数用途: 按列表里一项文本自身的内容脱敏。
def _masked_argument(item: str) -> str:
    name, separator, rest = item.partition("=")
    by_role = _masked_by_role(_plain_name(name), rest) if separator else None
    return _masked_text(item) if by_role is None else f"{name}={by_role}"


# LLM: 开关后面的一项先看开关：凭据开关（--api-key、--pass）整项遮住，请求头/环境变量开关（--header、--env）只留名字；
#   任意开关（含单字母 -H、-e）后面形状是“名字: 值”或“名字=值”的一项也只留名字——形状是结构事实，不需要知道开关在
#   各个程序里的含义，宁可多遮（-e LOG_LEVEL=debug、--addr host:8080 也会遮值）。其余交给 _masked_argument，非文本项按结构递归。
# 函数用途: 按前一个参数和这一项的形状决定列表里这一项怎么脱敏。
def _masked_item(item: object, previous: object) -> object:
    if not isinstance(item, str):
        return _masked_node("", item)
    flag = "" if item.startswith("-") else _flag_name(previous)
    by_flag = _masked_by_role(flag, item)
    if by_flag is None and flag and _ENTRY_SHAPE.match(item):
        by_flag = _masked_entry(item)
    return _masked_argument(item) if by_flag is None else by_flag


# LLM: 列表按项脱敏（开关后一项、“名字=值”、自由文本、网址、嵌套映射），保持原来是列表还是元组；
#   请求头/环境变量容器开关（--headers/--header/--env）后“名字 值”分两项写时两项都遮（名字可能是 Authorization/x-api-key 这类
#   敏感请求头名）；凭据名开关（--api-key、--pass）仍是单值写法，只遮值，不能把后面的参数误当“值”。
# 函数用途: 返回脱敏后的列表副本（如 mcp_servers 的 args）。
def _masked_sequence(items: Sequence) -> list | tuple:
    masked: list[object] = []
    index = 0
    while index < len(items):
        item = items[index]
        previous = items[index - 1] if index else None
        if (_is_secret_container(previous)
                and isinstance(item, str) and not item.startswith("-")
                and not _ENTRY_SHAPE.match(item)
                and index + 1 < len(items)
                and not (isinstance(items[index + 1], str) and items[index + 1].startswith("-"))):
            masked.append(_masked_leaf(item))
            masked.append(_masked_leaf(items[index + 1]))
            index += 2
        else:
            masked.append(_masked_item(item, previous))
            index += 1
    return tuple(masked) if isinstance(items, tuple) else masked


# LLM: 映射、列表递归，文本按自由文本处理（名字是凭据的“名字=值”、网址），其它标量原样返回；
#   name 是这个值所在的键名，用来认出请求头/环境变量容器。
# 函数用途: 对一个非凭据位置的值做结构脱敏。
def _masked_node(name: str, value: object) -> object:
    if isinstance(value, Mapping):
        return _masked_mapping(name, value)
    if isinstance(value, (list, tuple)):
        return _masked_sequence(value)
    return _masked_text(value) if isinstance(value, str) else value


# LLM: 所有回显与记账出口的唯一脱敏入口：顶层键是凭据就整值遮住；否则按结构递归——请求头/环境变量映射只留键名，
#   嵌套键名是凭据的遮值，命令行里凭据开关的值遮住，--header/--env 以及任意开关后形状是“名字: 值”“名字=值”的一项只留名字，
#   文本里空白分隔的“名字=值”名字是凭据的遮值（libpq 的 password=…），网址里的密码与凭据查询参数遮值。返回同形副本，不改原值。
#   调用方必须传原始值（dict/list），先 str() 再传就看不见结构。改规则须同步 test_structured_masking。
# 函数用途: 返回某个配置值脱敏后的同形副本。
def masked_structure(key: object, value: object) -> object:
    return _masked_leaf(value) if is_credential_key(_plain_name(key)) else _masked_node(str(key or ""), value)


# LLM: 文本回显出口：结构脱敏后再转文本。user_config 的查看/搜索/改参回执、聊天 /settings、config get 共用这一处口径：
#   非凭据的布尔按配置文件写法显示 true/false，数字照实显示（False、0 不是空值）；None、空串、空列表、空映射显示空串；
#   凭据键整值遮住。原先 `str(x or "")` 把 False、0 也给成空串，模型读到的运行值与配置不符。
#   原先只看顶层键名、再把整个值 str()，model_custom_headers、mcp_servers 的 env 会整段明文回显。
#   改口径须同步 test_value_display_parity 与 test_structured_masking。
# 函数用途: 回显时对凭据脱敏，并把配置值排成各出口一致的文字，不把明文写回终端、日志或模型上下文。
def mask_value(key: str, value: object) -> str:
    masked = masked_structure(key, value)
    if isinstance(masked, bool):
        return "true" if masked else "false"
    if isinstance(masked, (int, float)):
        return str(masked)
    return str(masked or "")


# LLM: 非 agent 来源的读取文件路径按 source 解析：capability 的用户文件是运行时实际读取的那份（capability_path，
#   调用方按 capability_config_for_agent 同一路径解析）；runtime_guard 没有用户覆盖层，只有随包默认。
#   早返回压平嵌套：主配置/未知来源直接回原路径。
# 函数用途: 按参数来源给出读取用户值与随包默认值要用的两个文件路径。
def _fact_paths(
    spec: object, *, user_path: Path | None, default_path: Path, capability_path: Path | None
) -> tuple[Path | None, Path]:
    if spec is None or getattr(spec, "source", "agent") == "agent":
        return user_path, default_path
    source = spec.source
    base = Path(default_path).parent
    packaged = base / f"{source}_config.yaml"
    if source == "capability":
        return capability_path, packaged
    if user_path is not None:
        return Path(user_path).with_name(f"{source}_config.yaml"), packaged
    return None, packaged


# LLM: 生效值＝用户配置文件里的值优先；没写才回落到随包默认 YAML。报告必须同时给出两者与来源，
#   否则模型会把随包默认当成"用户配置"（真机：模型去读安装目录里的 agent_config.yaml 当答案）。
#   能不能改只由参数中心登记表的 writable 回答；这里不再给旧白名单的 tunable 字段（09-27 模型见 writable=true、
#   tunable=false 两个口径，误以为 max_tokens 改不了）。P17 起按登记表的 source 选文件：主配置用传入的
#   user_path/default_path；capability 的用户文件是运行时实际读取的那份（capability_path，调用方按
#   capability_config_for_agent 同一路径解析）；runtime_guard 没有用户覆盖层，只有随包默认。
# LLM: 宿主部署字段忽略 owner capability_path，必须显式提供运行 config；无准确来源时只返回 unknown。
# 函数用途: 读取某个键的用户值与随包默认值，并给出当前生效值与来源。
def read_config_fact(
    key: str, *, user_path: Path | None, default_path: Path, capability_path: Path | None = None,
    config: object | None = None,
) -> dict[str, object]:
    name = str(key or "").strip()
    source = "agent"
    from .parameter_registry import parameter_registry

    spec = parameter_registry().get(name)
    if spec is not None and name in NETNS_DEPLOYMENT_KEYS:
        return _netns_config_fact(spec, config, default_path=default_path)
    from ..capability.runtime_config_reload import DEPLOYMENT_CAPABILITY_KEYS
    if spec is not None and spec.source == "runtime_guard":
        return _guard_config_fact(spec, config)
    if spec is not None and name in DEPLOYMENT_CAPABILITY_KEYS:
        return _deployment_config_fact(spec, config)
    if spec is not None and spec.key in ("new_owner_network_template_external", "new_owner_network_template_external_group",
                                         "new_owner_network_template_local"):
        return _network_template_config_fact(spec, config)
    user_path, default_path = _fact_paths(spec, user_path=user_path, default_path=default_path,
                                          capability_path=capability_path)
    if spec is not None and getattr(spec, "source", "agent") != "agent":
        source = spec.source
    user_values = load_simple_yaml(user_path) if user_path is not None and user_path.exists() else {}
    default_values = load_simple_yaml(default_path) if default_path.exists() else {}
    user_value = user_values.get(name)
    default_value = default_values.get(name)
    if user_value is not None:
        source = "user_config"
        effective = user_value
    elif default_value is not None:
        source = "packaged_default"
        effective = default_value
    else:
        source = "missing"
        effective = ""
    return {
        "key": name,
        "effective": mask_value(name, effective),
        "source": source,
        "user_config_path": str(user_path) if user_path is not None else "",
        "user_value": mask_value(name, user_value) if user_value is not None else None,
        "packaged_default": mask_value(name, default_value) if default_value is not None else None,
        "boundary_reason": BOUNDARY_KEYS.get(name, ""),
    }


def _netns_config_fact(spec: object, config: object | None, *, default_path: Path) -> dict[str, object]:
    name = spec.key
    field = name.removeprefix("netns_")
    data = {"key": name, "source_scope": "deployment", "source_readonly": True,
            "user_config_path": "", "effective": "unknown", "source": "unknown",
            "user_value": None, "packaged_default": spec.default,
            "boundary_reason": BOUNDARY_KEYS[name]}
    if config is None:
        return data
    configured = getattr(config, name, spec.default)
    source = getattr(config, "config_sources", {}).get(name, {}).get("source", "")
    packaged = source in ("schema_default", str(default_path))
    data["user_value"] = configured if source and not packaged else None
    try:
        effective = NetnsEgressConfig.from_agent_config(config)
    except NetnsEgressConfigError as error:
        data.update(error_code="NETNS_CONFIG_INVALID", field=error.field)
        return data
    data.update(effective=getattr(effective, field), source=netns_env_source(field) or (
        "packaged_default" if packaged else "deployment_config"))
    return data


# LLM: 只认实际运行配置中的宿主根；无可信来源报 unknown，不查 owner 同名 YAML，不把缺省说成显式 JSON。
# 函数用途: 生成 typed 守卫的来源、显式值及默认值事实。
def _guard_config_fact(spec: object, config: object | None) -> dict[str, object]:
    from ..user_space.home_layout import home_paths
    from ..user_space.home_root import configured_home_root
    from .deployment_policy import DeploymentPolicyError
    from .runtime_guard_config import runtime_guard_policy

    value, source, configured = "unknown", "unknown", False
    root = configured_home_root(config) if config is not None else None
    if root and Path(root).expanduser().is_absolute():
        try:
            policy = runtime_guard_policy(trusted_host_paths=home_paths(root))
            value = getattr(policy, spec.key)
            configured = spec.key in policy._configured_fields
            source = "deployment_policy" if configured else "python_default"
        except (OSError, DeploymentPolicyError):
            pass
    return {"key": spec.key, "effective": mask_value(spec.key, value), "source": source,
            "source_scope": "deployment", "source_readonly": True, "user_config_path": "",
            "deployment_config_path": "<my_agent_home>/config/deployment_policy.json",
            "user_value": mask_value(spec.key, value) if configured else None,
            "packaged_default": mask_value(spec.key, spec.default), "boundary_reason": BOUNDARY_KEYS.get(spec.key, "")}


# LLM: 部署事实与 running_value 共用 configured_home_root 和唯一加载器，环境覆盖后来源仍须指向实际宿主；
#   未知来源不得回落 owner 局部值，展示路径用模板，不向普通用户泄露宿主私有位置。
# 函数用途: 投影宿主部署字段的实际生效值与只读来源，区分 unknown 和随包默认。
def _deployment_config_fact(spec: object, config: object | None) -> dict[str, object]:
    from ..user_space.home_root import configured_home_root
    from .parameter_registry import running_value
    effective = running_value(spec, config)
    known = effective != "unknown"
    configured = False
    if known:
        root = configured_home_root(config)
        configured = bool(root) and (Path(root).expanduser() / "config/capability_config.yaml").exists()
    return {"key": spec.key, "effective": mask_value(spec.key, effective),
            "source": "deployment_config" if configured else "packaged_default" if known else "unknown",
            "source_scope": "deployment", "source_readonly": True, "user_config_path": "",
            "deployment_config_path": "<my_agent_home>/config/capability_config.yaml",
            "user_value": mask_value(spec.key, effective) if configured else None,
            "packaged_default": mask_value(spec.key, spec.default), "boundary_reason": BOUNDARY_KEYS.get(spec.key, "")}


# LLM: 新 owner 网络模板只认宿主根下管理员文档；文档缺失即随包默认，读取失败报 unknown，不回落用户 YAML（写了也不生效）。
#   值按 #195 network 块的 JSON 写法展示（与管理接口、agent_config.yaml 同一写法）；展示路径用模板，不暴露宿主私有位置。
# 函数用途: 投影新 owner 网络默认模板的生效值、来源和唯一写入口。
def _network_template_config_fact(spec: object, config: object | None) -> dict[str, object]:
    from ..user_space.new_owner_network_defaults import (
        NETWORK_DEFAULTS_DOCUMENT,
        template_config_value,
    )

    effective, source = template_config_value(config, spec.key)

    def shown(value: object) -> str:
        return mask_value(spec.key, json.dumps(value, ensure_ascii=False, sort_keys=True) if type(value) is dict else value)

    return {"key": spec.key, "effective": shown(effective), "source": source,
            "source_scope": "deployment", "source_readonly": True, "user_config_path": "",
            "deployment_config_path": NETWORK_DEFAULTS_DOCUMENT,
            "user_value": shown(effective) if source == "admin_document" else None,
            "packaged_default": shown(spec.default), "boundary_reason": BOUNDARY_KEYS.get(spec.key, "")}


# LLM: 用户配置＝当前进程实际加载的配置文件（config.config_path；Gateway 由 --config 指定，本机是
#   ~/.my-agent/config/desktop.yaml）；没有或加载的就是随包默认 YAML 时才看进程级 MY_AGENT_CONFIG。
#   原来只看环境变量，而 Gateway 从不设置它，模型因此误报“没有用户级配置”。两者的区别必须如实报告。
# 函数用途: 返回用户配置文件路径；没有用户配置时返回 None。
def user_config_path(config: object | None = None) -> Path | None:
    import os

    loaded = str(getattr(config, "config_path", "") or "").strip()
    if loaded and Path(loaded).expanduser().resolve() != packaged_config_path().resolve():
        return Path(loaded).expanduser()
    configured = str(os.environ.get("MY_AGENT_CONFIG") or "").strip()
    return Path(configured).expanduser() if configured else None


# LLM: 参数中心校验/展示辅助；不越过专用写入与授权，修改须同步参数工具测试。
# 函数用途: 返回随包发布的默认配置路径。
def packaged_config_path() -> Path:
    return Path(__file__).resolve().parents[2] / "config" / "agent_config.yaml"


# LLM: 兼容入口：写入统一走参数中心 parameter_changes.set_parameter（登记表判定可写、按类型渲染、正式 load_config 回读、
#   写账本），这里不再维护第二套白名单写法。actor 固定为 model（只有模型工具调用它）。capability 等非主配置来源
#   需要调用方给 capability 运行时路径（capability_path），本入口没有 agent 就拿不到，只用于主配置键。
#   副作用：写用户配置与账本。
# 函数用途: 校验并写入一个模型可修改的配置项，返回结构化回执。
def set_tunable_value(
    key: object,
    value: object,
    *,
    user_path: Path | None = None,
) -> dict[str, object]:
    from .parameter_changes import ChangeOrigin, WritePaths, set_parameter

    path = user_path if user_path is not None else user_config_path()
    return set_parameter(key, value, paths=WritePaths(user_path=path), origin=ChangeOrigin("model"))


# LLM: 可写范围以参数中心登记表为准（两百多项，不整表塞进模型上下文）：给数量、查找方法、生效时机和永不可写的显式清单。
#   数量与 /settings 同口径，只算 listed_parameters（不含加载器元数据）。
# 函数用途: 生成给模型看的可改范围与安全边界摘要，让“能不能改”变成结构化事实而不是模型凭感觉断言。
def capability_summary() -> dict[str, Any]:
    from .parameter_registry import listed_parameters

    registry = listed_parameters()
    return {
        "writable_count": sum(spec.writable for spec in registry.values()),
        "boundary_count": sum(not spec.writable for spec in registry.values()),
        "how_to_find": "action=search 加 query 按关键词查参数；action=view 加 key 看单个参数的说明、默认值、当前值与能否修改。",
        "effect_when": EFFECT_GATEWAY_RESTART,
        "not_model_writable": [
            {"key": key, "reason": reason} for key, reason in sorted(BOUNDARY_KEYS.items())
        ],
    }


__all__ = [
    "BOUNDARY_KEYS",
    "EFFECT_GATEWAY_RESTART",
    "EFFECT_AUTH_PIPELINE",
    "EFFECT_IMMEDIATE",
    "EFFECT_NEXT_SESSION",
    "TUNABLE_KEYS",
    "TunableSpec",
    "capability_summary",
    "effect_text",
    "packaged_config_path",
    "user_config_path",
    "mask_value",
    "read_config_fact",
    "set_tunable_value",
]
