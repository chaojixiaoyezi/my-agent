# LLM: 本模块只计算首事件预算和缓存疑似观测，不发送请求、不裁剪输出，也不决定任务终态。
# 模块用途: 根据输入量、探针和显式排队设置规划慢模型等待，流式存活仍由传输层负责。
from __future__ import annotations

from dataclasses import dataclass, replace

from ...contracts.model_call_ledger import ModelCallLedger, ModelCallRecord


# LLM: 首事件估计和显式排队预算均为请求级参数；排队预算不能变成健康流的总时限。参数减量第 3 批 D 组（2026-09-27）起
#   estimated_prefill_tokens_per_second 与 probe_* 的字段默认值就是生产值（原配置项已删除），call_runtime 不再传入。
#   预填充先验 2000 token/s（2026-12-07 起，原 200）：200 在 31.6 万 token 上推出 3168 秒首包等待，真机快模型首包卡死近 53 分钟；
#   同模型实测更慢时由 _estimate_from_observed_ttft 按实测速度上调，不靠压低先验兜底。
# 类用途: 保存首 token 预算所需的吞吐、上下限与 probe 采样策略。
@dataclass(frozen=True)
class FirstTokenTimeoutOptions:
    estimated_prefill_tokens_per_second: float = 2000.0
    base_first_token_seconds: float = 3.0
    safety_margin: float = 1.5
    min_timeout_seconds: float = 5.0
    max_timeout_seconds: float = 120.0
    queue_wait_seconds: float = 0.0
    cache_suspected_min_input_tokens: int = 5000
    cache_suspected_max_ratio: float = 0.25
    cache_suspected_max_latency_seconds: float = 2.0
    # 每个探针点样本不足时回退固定速率估计。窗口至少有三条时，去掉最大和最小值再取均值。
    probe_min_samples: int = 2
    probe_window_samples: int = 5


@dataclass(frozen=True)
class FirstTokenTimeoutContext:
    required_probe_tokens: tuple[int, int] = (5000, 10000)


@dataclass(frozen=True)
class FirstTokenTimeoutParams:
    input_tokens: int
    ledger: ModelCallLedger
    options: FirstTokenTimeoutOptions = FirstTokenTimeoutOptions()
    context: FirstTokenTimeoutContext = FirstTokenTimeoutContext()
    # 本次调用的模型名（与账本 record.model 同口径）；空串表示不按同模型实测首包估计。
    model: str = ""


# LLM: 估计值只描述首事件窗口，排队时间单列，不可用它当作模型健康流的总执行时限。
# 类用途: 记录一次首事件预期等待及预算来源，供账本与请求监视使用。
@dataclass(frozen=True)
class FirstTokenTimeoutEstimate:
    timeout_seconds: float
    prefill_seconds: float
    first_token_seconds: float
    source: str
    cache_suspected: bool = False
    queue_wait_seconds: float = 0.0

    # LLM: 仅投影数值和来源，不携带模型正文或账号凭据，不参与权限或费用判断。
    # 函数用途: 将首事件等待组成写到调用诊断。
    def to_dict(self) -> dict[str, float | str | bool]:
        return {
            "timeout_seconds": self.timeout_seconds,
            "prefill_seconds": self.prefill_seconds,
            "first_token_seconds": self.first_token_seconds,
            "source": self.source,
            "cache_suspected": self.cache_suspected,
            "queue_wait_seconds": self.queue_wait_seconds,
        }


# LLM: 排队是用户配置的额外首事件预算，不从静默推断上游状态；不更改 prefill 估计或流式 idle。
#   来源优先级：① 5k/10k 合成探针回归；② 同模型近期真实首包实测（params.model 非空且样本够）；③ 固定先验速率。
#   同模型最近一次结局是首事件超时（之后没有任何首包）时，本次预算至少为那次首包预算 × 安全边际（仍受上下限夹取）：
#   慢模型尚无成功样本时不会每次重试都按同一个偏短预算超时。
# 函数用途: 计算排队加预填充的等待窗口，供主代理、子代理共用同一取消和超时通道。
def estimate_first_token_timeout(params: FirstTokenTimeoutParams) -> FirstTokenTimeoutEstimate:
    input_tokens = max(0, int(params.input_tokens))
    estimate = _estimate_from_required_probes(
        input_tokens=input_tokens,
        ledger=params.ledger,
        options=params.options,
        context=params.context,
    )
    if estimate is None:
        estimate = _estimate_from_observed_ttft(
            input_tokens=input_tokens,
            model=str(params.model or ""),
            ledger=params.ledger,
            options=params.options,
        )
    if estimate is None:
        estimate = _estimate_from_estimated_rate(input_tokens=input_tokens, options=params.options)
    estimate = _escalate_after_first_event_timeout(estimate, model=str(params.model or ""), ledger=params.ledger,
                                                   options=params.options)
    queue = max(0.0, min(86400.0, float(params.options.queue_wait_seconds)))
    return replace(estimate, timeout_seconds=estimate.timeout_seconds + queue, queue_wait_seconds=queue)


def is_cache_suspected(
    *,
    input_tokens: int,
    first_token_latency_seconds: float,
    estimate: FirstTokenTimeoutEstimate,
    options: FirstTokenTimeoutOptions | None = None,
) -> bool:
    options = options or FirstTokenTimeoutOptions()
    if input_tokens < options.cache_suspected_min_input_tokens:
        return False
    observed = max(0.0, float(first_token_latency_seconds))
    expected = max(0.0, estimate.prefill_seconds + estimate.first_token_seconds)
    if observed <= max(0.0, options.cache_suspected_max_latency_seconds):
        return True
    return expected > 0 and observed <= expected * max(0.0, options.cache_suspected_max_ratio)


def _estimate_from_required_probes(
    *,
    input_tokens: int,
    ledger: ModelCallLedger,
    options: FirstTokenTimeoutOptions,
    context: FirstTokenTimeoutContext,
) -> FirstTokenTimeoutEstimate | None:
    low_tokens, high_tokens = _ordered_probe_tokens(context.required_probe_tokens)
    # 门槛4: 滑窗内取样本(每点最多最近 window_samples 条), 任一点不足
    # min_samples 即回退 fixed-rate(最小样本数防线, 防单样本噪声主导)。
    low_records = _probe_window_records(
        ledger.records(),
        low_tokens,
        int(options.probe_window_samples),
    )
    high_records = _probe_window_records(
        ledger.records(),
        high_tokens,
        int(options.probe_window_samples),
    )
    min_samples = max(1, int(options.probe_min_samples))
    if len(low_records) < min_samples or len(high_records) < min_samples:
        return None

    low_latency = _window_latency_seconds(low_records)
    high_latency = _window_latency_seconds(high_records)
    slope = max(0.0, (high_latency - low_latency) / max(1, high_tokens - low_tokens))
    first_token_seconds = max(0.0, low_latency - (slope * low_tokens))
    prefill_seconds = slope * input_tokens
    timeout_seconds = _clamp_timeout(
        (prefill_seconds + first_token_seconds) * _positive_or_default(options.safety_margin, 1.0),
        options,
    )
    return FirstTokenTimeoutEstimate(
        timeout_seconds=timeout_seconds,
        prefill_seconds=prefill_seconds,
        first_token_seconds=first_token_seconds,
        source=(
            f"probe_{low_tokens // 1000}k_{high_tokens // 1000}k_"
            f"n{min(len(low_records), len(high_records))}"
        ),
    )


# LLM: 同模型实测首包只按结构化账本事实（输入量、供应商报告的缓存命中量、首包延迟）估计，不读正文。风险不对称：
#   实测更慢只会上调（慢自建模型按实测未命中速度外推到整段冷预填充）；实测更快也只把安全边际从"冷预填充先验"上
#   拿掉，冷预填充先验本身（全部输入按先验速率重算 + 实测首包）始终是下限，防止缓存突然失效被提前掐断。
#   没有足够长的未命中输入可测速时不下调，结果不低于固定先验估计。
# 函数用途: 用同模型近期真实首包延迟估计本次首事件预算；样本不足返回 None 交给固定先验。
def _estimate_from_observed_ttft(
    *,
    input_tokens: int,
    model: str,
    ledger: ModelCallLedger,
    options: FirstTokenTimeoutOptions,
) -> FirstTokenTimeoutEstimate | None:
    if not model:
        return None
    records = _observed_window_records(ledger.records(), model, int(options.probe_window_samples))
    if len(records) < max(1, int(options.probe_min_samples)):
        return None
    margin = _positive_or_default(options.safety_margin, 1.0)
    prior_rate = _positive_or_default(options.estimated_prefill_tokens_per_second, 1.0)
    base_seconds = max(0.0, float(options.base_first_token_seconds))
    rate_min_tokens = max(1, int(options.cache_suspected_min_input_tokens))
    warm_seconds = _trimmed_mean([float(record.first_token_latency_seconds or 0.0) for record in records])
    # 每条样本只测未命中部分：扣掉先验固定开销后的"秒/未命中 token"；未命中量太少（开销主导）或
    # 供应商没报缓存却被判疑似缓存命中的样本不能代表冷预填充速度，只参与实测首包均值。
    seconds_per_token = [
        max(0.0, float(record.first_token_latency_seconds or 0.0) - base_seconds) / uncached
        for record in records
        if (uncached := _uncached_input_tokens(record)) >= rate_min_tokens
        and not (record.cache_suspected and record.cached_input_tokens <= 0)
    ]
    if seconds_per_token:
        observed_seconds_per_token = _trimmed_mean(seconds_per_token)
        prefill_seconds = input_tokens * observed_seconds_per_token
        proven_faster_than_prior = observed_seconds_per_token * prior_rate <= 1.0
    else:
        prefill_seconds = input_tokens / prior_rate
        proven_faster_than_prior = False
    expected_seconds = max(prefill_seconds + base_seconds, warm_seconds)
    cold_floor_seconds = input_tokens / prior_rate + max(base_seconds, warm_seconds)
    if not proven_faster_than_prior:
        cold_floor_seconds *= margin
    timeout_seconds = _clamp_timeout(max(expected_seconds * margin, cold_floor_seconds), options)
    return FirstTokenTimeoutEstimate(
        timeout_seconds=timeout_seconds,
        prefill_seconds=prefill_seconds,
        first_token_seconds=expected_seconds - prefill_seconds,
        source=f"observed_ttft_n{len(records)}",
    )


# LLM: 只认同模型账本里的结构化终态：最近一条已有结局的同模型调用是 first_event 超时才上调；其它任何结局
#   （已到首包、完成——含纯工具调用/结构化/非流式这类不经可见文本首包回调的完成、失败、非 first_event 超时）
#   都清掉上调，只跳过还在等首包的在途调用。上调量取那次实际用的首包预算（不含排队），
#   连续超时时逐次翻倍直到上限；结果仍按 [min, max] 夹取，不越过 model_first_event_timeout_max_seconds。
# 函数用途: 同模型刚发生首事件超时时把本次首包预算抬到上次预算 × 安全边际。
def _escalate_after_first_event_timeout(
    estimate: FirstTokenTimeoutEstimate,
    *,
    model: str,
    ledger: ModelCallLedger,
    options: FirstTokenTimeoutOptions,
) -> FirstTokenTimeoutEstimate:
    if not model:
        return estimate
    expired_budget = _last_first_event_timeout_budget(ledger.records(), model)
    if expired_budget <= 0:
        return estimate
    escalated = _clamp_timeout(expired_budget * _positive_or_default(options.safety_margin, 1.0), options)
    if escalated <= estimate.timeout_seconds:
        return estimate
    return replace(estimate, timeout_seconds=escalated, source=f"{estimate.source}_after_first_event_timeout")


def _last_first_event_timeout_budget(records: tuple[ModelCallRecord, ...], model: str) -> float:
    """同模型最近一条有结局的调用若是首事件超时，返回它当时的首包预算（不含排队）；否则返回 0。"""
    for record in reversed(records):
        if record.model != model or record.is_probe or record.status == "started":
            continue
        if (record.status != "timed_out" or record.timeout_stage != "first_event"
                or record.first_token_latency_seconds is not None):
            return 0.0
        planned = record.metadata.get("first_token_timeout_estimate")
        if isinstance(planned, dict):
            try:
                return max(0.0, float(planned.get("timeout_seconds") or 0.0)
                           - float(planned.get("queue_wait_seconds") or 0.0))
            except (TypeError, ValueError):
                pass
        return max(0.0, float(record.elapsed_seconds or 0.0) - float(record.backend_dispatch_wait_seconds or 0.0))
    return 0.0


def _estimate_from_estimated_rate(
    *,
    input_tokens: int,
    options: FirstTokenTimeoutOptions,
) -> FirstTokenTimeoutEstimate:
    rate = _positive_or_default(options.estimated_prefill_tokens_per_second, 1.0)
    prefill_seconds = input_tokens / rate
    first_token_seconds = max(0.0, float(options.base_first_token_seconds))
    timeout_seconds = _clamp_timeout(
        (prefill_seconds + first_token_seconds) * _positive_or_default(options.safety_margin, 1.0),
        options,
    )
    return FirstTokenTimeoutEstimate(
        timeout_seconds=timeout_seconds,
        prefill_seconds=prefill_seconds,
        first_token_seconds=first_token_seconds,
        source="estimated_rate",
    )


def _probe_window_records(
    records: tuple[ModelCallRecord, ...],
    input_tokens: int,
    window: int,
) -> list[ModelCallRecord]:
    """门槛4: 某 probe token 点的最近 window 条有效样本(时间倒序取窗口)。

    有效样本: is_probe + input_tokens 精确匹配 + 有 first_token_latency +
    first_token/finished + 非 cache_suspected(与旧 _latest_probe_sample 同判据,
    从单条扩展为滑窗)。
    """
    matched = [
        record
        for record in reversed(records)
        if (
            record.is_probe
            and record.input_tokens == input_tokens
            and record.first_token_latency_seconds is not None
            and record.status in {"first_token", "finished"}
            and not record.cache_suspected
        )
    ]
    return matched[: max(1, int(window))]


def _window_latency_seconds(records: list[ModelCallRecord]) -> float:
    """至少三条样本时去掉最大和最小值，一两条样本直接取均值。"""
    return _trimmed_mean([float(record.first_token_latency_seconds or 0.0) for record in records])


def _trimmed_mean(values: list[float]) -> float:
    """至少三个值时去掉最大和最小值再取均值，一两个值直接取均值，空列表为 0。"""
    ordered = sorted(values)
    if len(ordered) >= 3:
        ordered = ordered[1:-1]
    return sum(ordered) / max(1, len(ordered))


def _observed_window_records(
    records: tuple[ModelCallRecord, ...],
    model: str,
    window: int,
) -> list[ModelCallRecord]:
    """同模型最近 window 条真实首包样本（时间倒序）：非探针、已到首包或完成、有首包延迟且输入量为正。"""
    matched = [
        record
        for record in reversed(records)
        if (
            not record.is_probe
            and record.model == model
            and record.status in {"first_token", "finished"}
            and record.first_token_latency_seconds is not None
            and record.input_tokens > 0
        )
    ]
    return matched[: max(1, int(window))]


def _uncached_input_tokens(record: ModelCallRecord) -> float:
    """按供应商报告的缓存命中比例折算本条估算输入里未命中的部分；未报告缓存时整段算未命中。"""
    reported = max(0, int(record.accounted_input_tokens or 0))
    basis = reported if reported > 0 else max(0, int(record.input_tokens))
    cached = max(0, int(record.cached_input_tokens or 0))
    if basis <= 0 or cached <= 0:
        return float(max(0, int(record.input_tokens)))
    return max(0, int(record.input_tokens)) * (1.0 - min(1.0, cached / basis))


def _ordered_probe_tokens(probe_tokens: tuple[int, int]) -> tuple[int, int]:
    first, second = probe_tokens
    low_tokens = max(0, int(min(first, second)))
    high_tokens = max(low_tokens + 1, int(max(first, second)))
    return low_tokens, high_tokens


def _clamp_timeout(value: float, options: FirstTokenTimeoutOptions) -> float:
    minimum = max(0.0, float(options.min_timeout_seconds))
    maximum = max(minimum, float(options.max_timeout_seconds))
    return max(minimum, min(maximum, float(value)))


def _positive_or_default(value: float, default: float) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return default
    return numeric if numeric > 0 else default


__all__ = [
    "FirstTokenTimeoutContext",
    "FirstTokenTimeoutEstimate",
    "FirstTokenTimeoutOptions",
    "FirstTokenTimeoutParams",
    "estimate_first_token_timeout",
    "is_cache_suspected",
]
