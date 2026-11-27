# LLM: 四层比例和闲置参数来自共享设置/会话解析，冻结进原不可变运行策略；不在Gateway复制第二套算法。
# 模块用途: 统一窗口、触发点、尾部、恢复目标和冷却参数。
from __future__ import annotations

from dataclasses import dataclass

from ...backends.request_budget import compact_trigger_limit
from ...conversation.authority import conversation_transcript_is_authoritative
from ...memory_archive.compact_circuit_breaker import (
    DEFAULT_COMPACT_COOLDOWN_SECONDS,
    DEFAULT_COMPACT_FAILURE_THRESHOLD_COUNT,
)
from ...settings.config_layers import compact_idle_parameters
from ...settings.defaults import default_config_int
from ..model.context_window import resolve_model_context_window_tokens

# LLM: 四层比例及闲置参数冻结进不可变策略；默认只读同owner治理，root与child共用且不授执行权。
# LLM: 根代理与子代理共用这些供应商无关的运行时压缩默认值，配置百分比只保留一个权威来源。
# 模块用途: 统一计算模型窗口、精确触发点、近期尾部预算和连续失败冷却参数。
# 旧数值辅助API维持90%缺省；会话四层默认80%由config_layers解析，不从这个兼容常量重建。
DEFAULT_COMPACT_TRIGGER_PERCENT = 90
# 触发线绝对上限的默认值：与 AgentConfig/MemorySettings/随包 YAML 的默认一致；0 只在显式配置时表示不封顶。
DEFAULT_COMPACT_TRIGGER_MAX_TOKENS = default_config_int("memory_compact_auto_trigger_max_tokens")
# compact 后目标上下文占用百分比，达到即停止压缩。
DEFAULT_COMPACT_RECOVERY_TARGET_PERCENT = default_config_int("memory_compact_recovery_target_percent")
# compact 保留的最近对话轮数。
DEFAULT_COMPACT_RECENT_TAIL_MAX_TURNS = 4
# compact 尾部保留的 token 上限。
DEFAULT_COMPACT_RECENT_TAIL_MAX_TOKENS = 20_000
# compact 尾部占窗口的百分比，决定保留多少最近内容。
DEFAULT_COMPACT_RECENT_TAIL_PERCENT = 10


# LLM: 所有压缩调用方都消费这个已解析的不可变快照，不各自重新计算上限。
# 类用途: 保存一次运行实际使用的窗口、触发点、近期尾部和熔断参数。
@dataclass(frozen=True)
class RuntimeCompactPolicy:
    context_window_tokens: int
    trigger_percent: int
    trigger_tokens: int
    recovery_target_percent: int
    recovery_target_tokens: int
    allow_persistent_apply: bool
    recent_tail_max_turns: int
    recent_tail_tokens: int
    failure_threshold: int
    failure_cooldown_seconds: float
    # memory_compact_auto_trigger_max_tokens 规范化后的绝对上限；0 表示不封顶。trigger_tokens 已按它取小。
    trigger_max_tokens: int = 0
    effective_source: str = "admin_default"
    force_locked: bool = False
    user_default_percent: int | None = None
    thread_override_percent: int | None = None
    admin_default_percent: int = 80
    idle_trigger_percent: int = 60
    idle_seconds: int = 7200
    trigger_limit_reason: str = "percent"
    compact_output_reserve_tokens: int = 0

    # LLM: 只由结构化字段推出：上限严格小于「窗口 × 百分比」才算封顶；上限正好等于它时触发线与不封顶相同，
    #   finalization 仍按百分比判定。finalization 的 token 触发线、/context 展示和 recovery 的等比推导都据此切换；
    #   不开上限时恒为 False，原有行为不变。与 runtime_compact_policy 共用 _trigger_is_capped。
    # 函数用途: 判断这次的触发线是不是被绝对上限压下来的。
    @property
    def trigger_capped(self) -> bool:
        return 0 < self.trigger_tokens < compact_trigger_tokens(self.context_window_tokens, self.trigger_percent)


# LLM: 触发线不能高于本请求的物理输入上限（model_request_input_ceiling：显式窗口减去实际发送的输出上限，与发送前
#   预检同一口径），再扣与 compact_trigger_limit 共享窗口分支相同的工程余量与压缩尾缀预留，保证到线时那次压缩请求
#   本身还装得下。只有输出预留可证（显式窗口 + HTTP 后端）时才收紧；无法证明时保持原触发线，不制造新错误。
#   触发线同时是压缩候选的接受上限：收紧后候选也须留出同样余量，避免压完立刻又顶到物理上限。
#   2026-11-27 60 路压测：Chat 后端窗口 200k、输出上限 50k，物理上限 150k，触发线却是 80% = 160k；一次大工具结果把
#   上下文推到 158k，压缩只能走不复用缓存的分段路径。默认 80% 触发线与窗口 1/4 输出上限下，所有显式窗口的 Chat
#   后端都落在这一情形（触发线 80% > 物理上限 75%）。
# 函数用途: 把非共享窗口（Chat/Messages）后端的触发线夹到物理输入上限减去余量以内；Responses 共享窗口由
#   compact_trigger_limit 按输出可收缩的规划处理，不经过这里。
def _physical_ceiling_trigger(agent: object, window: int, trigger_tokens: int) -> int:
    from ...backends.request_budget import (
        COMPACT_SUFFIX_ALLOWANCE_TOKENS,
        REQUEST_INPUT_SAFETY_TOKENS,
    )
    from ..model.context_pressure import compact_continuation_fit_limit, model_request_input_ceiling

    if window <= 0 or trigger_tokens <= 0:
        return trigger_tokens
    ceiling = model_request_input_ceiling(agent, window)
    if not 0 < ceiling < window:
        return trigger_tokens
    # 固定 token 余量只对大窗口合适：小窗口（如 10k）减去 6k 余量会把触发线压到窗口的两成以下，改用
    #   compact_continuation_fits 的同口径比例余量兜底，取两者中较宽松的一个。
    bound = max(ceiling - REQUEST_INPUT_SAFETY_TOKENS - COMPACT_SUFFIX_ALLOWANCE_TOKENS,
                compact_continuation_fit_limit(ceiling))
    return min(trigger_tokens, bound) if bound > 0 else trigger_tokens


# LLM: 比例仅由compact_threshold_policy消费配置并解析，禁止为元数据归属加入占位读取；不可变快照不随之后设置变化而变。
# LLM: 每次调用只从模型与配置快照解析一次持久压缩上限；save=False 仅禁用旧记忆及最终回复写入时，
# 规范会话权威仍可允许真正的会话压缩；辅助的不保存调用仍不得持久化。
# 触发线 = 窗口 × 百分比；memory_compact_auto_trigger_max_tokens 大于 0 时再与它取小（1M 窗口的长期后台线程靠它把压缩提前），
# 近期尾部与 recovery 目标都从封顶后的触发线推出：封顶时 recovery 按触发线 × recovery% ÷ 触发% 等比推导（_capped_recovery_target_tokens），
# 不封顶时仍是 compact_recovery_target_tokens 的原公式。所有自动压缩入口只读这里，不要在调用方另算一条触发线。
# 函数用途: 为主代理或子代理生成同一口径的压缩策略；会话权威回合即使由别处负责保存回复，也能提交真实压缩。
def runtime_compact_policy(
    agent: object,
    *,
    save: bool = True,
    context_scope: str = "default",
    task_attributes: object = None,
    thread: object = None,
) -> RuntimeCompactPolicy:
    from ...conversation.compact_threshold_policy import resolve_thread_compact_policy
    from ..model.call_runtime import (
        compact_summary_output_reserve_tokens,
        request_budget_shared_window,
    )

    window = resolve_model_context_window_tokens(agent)
    config = getattr(agent, "config", None)
    resolution = resolve_thread_compact_policy(agent, thread)
    idle_threshold, idle_seconds = compact_idle_parameters(config)
    percent = resolution["effective_trigger_percent"]
    recovery_percent = compact_recovery_target_percent(getattr(config, "memory_compact_recovery_target_percent", None))
    trigger_max_tokens = compact_trigger_max_tokens(getattr(config, "memory_compact_auto_trigger_max_tokens", None))
    reserve = compact_summary_output_reserve_tokens(agent)
    # 没有可估算输出的旧本地后端保留原策略；HTTP 的非法正窗口配置不能静默回退。
    trigger_tokens = (compact_trigger_limit(window=window, percent=percent, absolute_cap=trigger_max_tokens,
        compact_reserve=reserve, shared_window=request_budget_shared_window(agent))
        if reserve > 0 else _capped_trigger_tokens(window, percent, trigger_max_tokens))
    if not request_budget_shared_window(agent):
        trigger_tokens = _physical_ceiling_trigger(agent, window, trigger_tokens)
    percentage_trigger = compact_trigger_tokens(window, percent)
    absolute_trigger = _capped_trigger_tokens(window, percent, trigger_max_tokens)
    reason = ("capacity" if trigger_tokens < absolute_trigger else
              "absolute_cap" if trigger_tokens < percentage_trigger else "percent")
    recent_tail_tokens = min(
        DEFAULT_COMPACT_RECENT_TAIL_MAX_TOKENS,
        max(
            1,
            int(trigger_tokens * (DEFAULT_COMPACT_RECENT_TAIL_PERCENT / 100.0)),
        ),
    )
    if trigger_tokens < percentage_trigger:
        recovery_target_tokens = _capped_recovery_target_tokens(trigger_tokens, percent, recovery_percent, recent_tail_tokens)
    else:
        recovery_target_tokens = compact_recovery_target_tokens(window, trigger_tokens, recent_tail_tokens, recovery_percent)
    return RuntimeCompactPolicy(
        context_window_tokens=window,
        trigger_percent=percent,
        trigger_tokens=trigger_tokens,
        recovery_target_percent=recovery_percent,
        recovery_target_tokens=recovery_target_tokens,
        allow_persistent_apply=(
            bool(save) or conversation_transcript_is_authoritative(task_attributes)
        ),
        recent_tail_max_turns=DEFAULT_COMPACT_RECENT_TAIL_MAX_TURNS,
        recent_tail_tokens=recent_tail_tokens,
        failure_threshold=DEFAULT_COMPACT_FAILURE_THRESHOLD_COUNT,
        failure_cooldown_seconds=DEFAULT_COMPACT_COOLDOWN_SECONDS,
        trigger_max_tokens=trigger_max_tokens,
        effective_source=resolution["effective_source"],
        force_locked=resolution["force_locked"],
        user_default_percent=resolution["user_default_percent"],
        thread_override_percent=resolution["thread_override_percent"],
        admin_default_percent=resolution["admin_default_percent"],
        idle_trigger_percent=idle_threshold,
        idle_seconds=idle_seconds,
        trigger_limit_reason=reason,
        compact_output_reserve_tokens=reserve,
    )


# LLM: 触发线 = 窗口 × 百分比；上限大于 0 时再与它取小。窗口未知（触发线为 0）时不因上限凭空造出触发线。
# 函数用途: 按窗口、百分比和绝对上限算出自动压缩触发线。
def _capped_trigger_tokens(window: int, percent: int, trigger_max_tokens: int) -> int:
    trigger_tokens = compact_trigger_tokens(window, percent)
    if trigger_max_tokens > 0 and trigger_tokens > 0:
        return min(trigger_tokens, trigger_max_tokens)
    return trigger_tokens


# LLM: 上限大于 0 且严格小于「窗口 × 百分比」才算封顶；上限等于或高于它时触发线与不封顶相同，各处按原百分比口径处理。
#   窗口未知（窗口 × 百分比为 0）时恒为 False。RuntimeCompactPolicy.trigger_capped 与 runtime_compact_policy 共用这一处。
# 函数用途: 判断绝对上限是否真的把触发线压低了。
def _trigger_is_capped(window: int, percent: int, trigger_max_tokens: int) -> bool:
    return 0 < trigger_max_tokens < compact_trigger_tokens(window, percent)


# LLM: 封顶时 recovery 的百分比部分按封顶后的触发线等比推导：触发线 × recovery% ÷ 触发%（上限 30 万、60%、90% 时是 20 万），
#   保持「恢复目标与触发线之比 = recovery% ÷ 触发%」；再与 compact_recovery_target_tokens 同口径，不超过「触发线 − 近期尾部」。
#   两个百分比都先经各自的规范化函数；先乘后整除，全程整数：浮点比值在部分百分比组合下会少 1（上限 10 万、80%、41% 应是 51,250）。
#   不封顶时不调用，原公式（窗口 × recovery%）不变。
# 函数用途: 算封顶触发线下压缩后的优选健康目标。
def _capped_recovery_target_tokens(trigger_tokens: int, percent: int, recovery_percent: int, recent_tail_tokens: int) -> int:
    proportional = int(trigger_tokens) * compact_recovery_target_percent(recovery_percent) // compact_trigger_percent(percent)
    tail_ceiling = int(trigger_tokens) - max(1, int(recent_tail_tokens or 0))
    return max(1, min(proportional, tail_ceiling))


# LLM: 与配置解析（_memory_coercion 的 int 字段，下限 0、无上限，非法回默认）同一口径：非整数、布尔、负数、缺失都回到
#   DEFAULT_COMPACT_TRIGGER_MAX_TOKENS；只有显式 0 表示不封顶。runtime_compact_policy 只在结果大于 0 时对触发线取小，
#   所以前台、后台和 finalization 自动压缩共用这一处。改默认值须同步 AgentConfig、MemorySettings、随包 YAML。
# 函数用途: 规范化自动压缩触发线的绝对 token 上限；0 表示不封顶，填错时回到安全默认值。
def compact_trigger_max_tokens(value: object) -> int:
    if isinstance(value, bool):
        return DEFAULT_COMPACT_TRIGGER_MAX_TOKENS
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_TRIGGER_MAX_TOKENS
    return parsed if parsed >= 0 else DEFAULT_COMPACT_TRIGGER_MAX_TOKENS


# LLM: 压缩运行时的纯比例换算；旧关闭语义与调用方预算测试必须同步，不能授予执行权。
# 函数用途: 规范化输入压缩百分比，保留旧接口非正值关闭和上下界行为。
def compact_trigger_percent(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_TRIGGER_PERCENT
    if parsed <= 0:
        return 100
    if parsed < 50:
        return 50
    if parsed > 100:
        return 100
    return parsed


# LLM: 压缩运行时的纯比例换算；旧关闭语义与调用方预算测试必须同步，不能授予执行权。
# 函数用途: 按当前上下文容量把百分比换算成压缩触发token数。
def compact_trigger_tokens(context_window_tokens: int, trigger_percent: int) -> int:
    if context_window_tokens <= 0:
        return 0
    return max(1, int(context_window_tokens * (compact_trigger_percent(trigger_percent) / 100.0)))


# LLM: 恢复目标刻意低于触发线，只是压缩器的优选目标，不是第二条有效性门槛；会话运行时和终端交互
# 只要成功候选低于真实触发线就保留，不丢掉它再重复发起相同摘要请求。
# 函数用途: 规范化压缩后的目标百分比；非法值回到 60%，过小或过大值限制在 25%--80%。
def compact_recovery_target_percent(value: object) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_COMPACT_RECOVERY_TARGET_PERCENT
    if parsed < 25:
        return 25
    if parsed > 80:
        return 80
    return parsed


# LLM: 活动工具及会话压缩的目标同时低于配置恢复比例和扣除尾部后的触发上限；固定提示或工具开销
# 使理想目标无法达到时，调用方仍可提交低于真实触发线的有效候选。
# 函数用途: 同时按模型窗口恢复比例和触发线尾部余量计算压缩后的统一优选健康目标。
def compact_recovery_target_tokens(
    context_window_tokens: int,
    trigger_tokens: int,
    recent_tail_tokens: int,
    recovery_target_percent: int,
) -> int:
    if context_window_tokens <= 0 or trigger_tokens <= 0:
        return 0
    percentage_target = max(
        1,
        int(
            int(context_window_tokens)
            * (compact_recovery_target_percent(recovery_target_percent) / 100.0)
        ),
    )
    tail_ceiling = max(
        1,
        int(trigger_tokens) - max(1, int(recent_tail_tokens or 0)),
    )
    return min(percentage_target, tail_ceiling)


__all__ = [
    "DEFAULT_COMPACT_TRIGGER_PERCENT",
    "DEFAULT_COMPACT_RECOVERY_TARGET_PERCENT",
    "DEFAULT_COMPACT_RECENT_TAIL_MAX_TURNS",
    "DEFAULT_COMPACT_RECENT_TAIL_PERCENT",
    "DEFAULT_COMPACT_RECENT_TAIL_MAX_TOKENS",
    "RuntimeCompactPolicy",
    "compact_recovery_target_percent",
    "compact_recovery_target_tokens",
    "compact_trigger_max_tokens",
    "compact_trigger_percent",
    "compact_trigger_tokens",
    "runtime_compact_policy",
]
