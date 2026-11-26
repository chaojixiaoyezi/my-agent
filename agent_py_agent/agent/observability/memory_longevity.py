# LLM: S6-4 平台感知长稳内存采样与判定辅助模块。仅依赖标准库与 common.memory_headroom，按需调用，
#   绝不进入请求热路径、不注册健康 provider、不在自由线程（GIL=0）或任何路径下调用 tracemalloc，
#   也不扫描 gc.get_objects()。macOS 上仅评估 phys_footprint 趋势与换出增量（非权威泄漏结论），
#   Linux 上以 PSS（回退 RSS）尾波平台期、排空回落与时间斜率给出权威判定。
# 模块用途: 按需采集跨平台内存快照并按 macOS/Linux 各自判据评估多波次长稳内存趋势。
from __future__ import annotations

import gc
import math
import statistics
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..common import memory_headroom

# 平台长稳内存判据默认尾波起始波次（前 3 波允许冷启动预热，第 4 波起视为稳态尾部）。
MEMORY_LONGEVITY_TAIL_START_WAVE_COUNT = 4
# macOS 平台尾波物理足迹相对中位数及首尾步进允许的最大偏差百分比（±10%，仅作趋势观测）。
DARWIN_FOOTPRINT_MAX_DEVIATION_PERCENT = 10.0
# macOS 平台尾波物理足迹极差（最大相对最小）允许的上限百分比（20%）。
DARWIN_FOOTPRINT_MAX_SPREAD_PERCENT = 20.0
# Linux 平台尾波 PSS/RSS 相对中位数允许的最大偏差百分比（±5%，权威长稳平台期）。
LINUX_MEMORY_MAX_DEVIATION_PERCENT = 5.0
# Linux 平台长稳线性斜率每小时允许的绝对字节容忍下限（1 MiB/h，吸收小基线噪声）。
LINUX_MEMORY_SLOPE_ABS_TOLERANCE_BYTES = 1024 * 1024
# Linux 平台长稳线性斜率相对基准内存每小时允许的最大正向漂移百分比（2%/h）。
LINUX_MEMORY_SLOPE_MAX_PERCENT = 2.0
# Linux 平台将线性回归斜率换算为每小时字节数的基准时间窗秒数（3600 秒）。
MEMORY_LONGEVITY_SLOPE_WINDOW_SECONDS = 3600.0
# Linux 平台按小时外推线性斜率所需的最短观测时间跨度（60 秒，短窗口改按观测窗总漂移校验）。
MEMORY_LONGEVITY_SLOPE_MIN_SPAN_SECONDS = 60.0

_DARWIN_CRITERIA_MODE = "macos_footprint_trend_only"
_LINUX_CRITERIA_MODE = "linux_rss_pss_authoritative"
_UNSUPPORTED_CRITERIA_MODE = "unsupported_platform"


# LLM: 不可变单波次内存样本载体，供长稳压测与 mimalloc 基准序列化；仅存结构化数字与平台标识。
# 类用途: 表示单次波次采样得到的跨平台进程内存指标快照。
@dataclass(frozen=True)
class MemoryWaveSample:
    wave: int
    platform: str
    footprint_bytes: int | None
    rss_bytes: int | None
    pss_bytes: int | None
    swapouts: int | None
    allocated_blocks: int | None
    timestamp: float

    # 函数用途: 将不可变样本转为纯 JSON 可序列化字典。
    def to_dict(self) -> dict[str, Any]:
        return {
            "wave": self.wave,
            "platform": self.platform,
            "footprint_bytes": self.footprint_bytes,
            "rss_bytes": self.rss_bytes,
            "pss_bytes": self.pss_bytes,
            "swapouts": self.swapouts,
            "allocated_blocks": self.allocated_blocks,
            "timestamp": self.timestamp,
        }


# 函数用途: 根据平台名返回对应的长稳判据模式与是否具备权威泄漏判定资格。
def platform_criteria_mode(platform: str | None = None) -> tuple[str, bool]:
    target = str(platform or sys.platform).strip().lower()
    if target == "darwin":
        return _DARWIN_CRITERIA_MODE, False
    if target.startswith("linux"):
        return _LINUX_CRITERIA_MODE, True
    return _UNSUPPORTED_CRITERIA_MODE, False


# 函数用途: 安全读取当前解释器已分配内存块计数，不支持时返回 None。
def _allocated_blocks() -> int | None:
    reader = getattr(sys, "getallocatedblocks", None)
    if not callable(reader):
        return None
    try:
        return int(reader())
    except Exception:  # noqa: BLE001 - 非关键统计失败不阻断诊断快照
        return None


# LLM: 按需合并 1Hz 余量样本与诊断专用进程内存明细；不调用 tracemalloc、不扫 gc.get_objects()，
#   自由线程（GIL=0）安全；任一读口报错均折入错误字段，不抛异常。
# 函数用途: 采集当前进程的平台感知内存快照，供诊断与多波次长稳评估使用。
def collect_platform_memory_snapshot(*, wave: int = 0) -> dict[str, Any]:
    platform_name = sys.platform
    criteria_mode, authoritative = platform_criteria_mode(platform_name)
    try:
        sample = memory_headroom.read_memory_sample()
    except Exception as exc:  # noqa: BLE001 - 诊断采样失败降级为结构化错误
        sample = {
            "available_bytes": None,
            "total_bytes": None,
            "footprint_bytes": None,
            "swapouts": None,
            "source": "",
            "error": f"reader_error:{type(exc).__name__}",
        }
    try:
        detail = memory_headroom.read_process_memory_detail()
    except Exception as exc:  # noqa: BLE001 - 诊断采样失败降级为结构化错误
        detail = {
            "rss_bytes": None,
            "pss_bytes": None,
            "footprint_bytes": None,
            "source": "",
            "error": f"reader_error:{type(exc).__name__}",
        }
    detail_footprint = detail.get("footprint_bytes")
    footprint_bytes = detail_footprint if detail_footprint is not None else sample.get("footprint_bytes")
    return {
        "wave": int(wave),
        "platform": platform_name,
        "criteria_mode": criteria_mode,
        "leak_verdict_authoritative": authoritative,
        "available_bytes": sample.get("available_bytes"),
        "total_bytes": sample.get("total_bytes"),
        "footprint_bytes": footprint_bytes,
        "rss_bytes": detail.get("rss_bytes"),
        "pss_bytes": detail.get("pss_bytes"),
        "swapouts": sample.get("swapouts"),
        "allocated_blocks": _allocated_blocks(),
        "gc_counts": list(gc.get_count()),
        "timestamp": time.time(),
        "sample_source": str(sample.get("source") or ""),
        "detail_source": str(detail.get("source") or ""),
        "sample_error": str(sample.get("error") or ""),
        "detail_error": str(detail.get("error") or ""),
    }


# 函数用途: 安全提取非负整数指标，布尔或非有限值视为缺失。
def _optional_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return None


# 函数用途: 安全提取有限浮点时间戳。
def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        parsed = float(value)
        return parsed if math.isfinite(parsed) else None
    return None


# 函数用途: 将字典或 MemoryWaveSample 归一化为评估内部使用的统一字典结构。
def _coerce_sample(raw: Mapping[str, Any] | MemoryWaveSample, *, fallback_wave: int) -> dict[str, Any]:
    data = raw.to_dict() if isinstance(raw, MemoryWaveSample) else dict(raw)
    wave_raw = data.get("wave")
    wave = wave_raw if isinstance(wave_raw, int) and not isinstance(wave_raw, bool) else fallback_wave
    return {
        "wave": wave,
        "platform": str(data.get("platform") or ""),
        "footprint_bytes": _optional_nonnegative_int(data.get("footprint_bytes")),
        "rss_bytes": _optional_nonnegative_int(data.get("rss_bytes")),
        "pss_bytes": _optional_nonnegative_int(data.get("pss_bytes")),
        "swapouts": _optional_nonnegative_int(data.get("swapouts")),
        "allocated_blocks": _optional_nonnegative_int(data.get("allocated_blocks")),
        "timestamp": _optional_float(data.get("timestamp")),
    }


# 函数用途: 选出用于稳态评估的尾波切片（波次号 >= 4 或样本总数 >= 4 时的第 4 条起，否则全部波次）。
def _select_tail_waves(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
    explicit_tail = [item for item in samples if item["wave"] >= MEMORY_LONGEVITY_TAIL_START_WAVE_COUNT]
    if explicit_tail:
        return explicit_tail
    if len(samples) >= MEMORY_LONGEVITY_TAIL_START_WAVE_COUNT:
        return samples[MEMORY_LONGEVITY_TAIL_START_WAVE_COUNT - 1 :]
    return list(samples)


# 函数用途: 对 (时间戳, 字节值) 序列计算最小二乘线性回归斜率（字节/秒）及时间跨度。
def _linear_slope_bytes_per_second(points: list[tuple[float, int]]) -> tuple[float | None, float]:
    if len(points) < 2:
        return None, 0.0
    ts = [point[0] for point in points]
    ys = [float(point[1]) for point in points]
    span = max(ts) - min(ts)
    if span <= 0.0:
        return None, 0.0
    t_mean = sum(ts) / len(ts)
    y_mean = sum(ys) / len(ys)
    denom = sum((t - t_mean) ** 2 for t in ts)
    if denom <= 0.0:
        return None, span
    numer = sum((t - t_mean) * (y - y_mean) for t, y in zip(ts, ys))
    return numer / denom, span


# LLM: macOS 下 MADV_FREE 不会立刻拉低 phys_footprint，因此仅校尾波步进、极差波幅（±10%）
#   与换出增量为 0；结论明确标明 leak_verdict_authoritative=False，权威结论必须在 Linux 验证。
# 函数用途: 按 macOS 判据评估多波次物理足迹趋势与 swapouts 增量。
def _evaluate_darwin(
    samples: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    post_drain: dict[str, Any] | None,
    baseline: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], list[str]]:
    reasons: list[str] = []
    checks: dict[str, Any] = {
        "metric": "footprint_bytes",
        "wave_count": len(samples),
        "tail_wave_count": len(tail),
        "tail_waves": [item["wave"] for item in tail],
        "note": "macOS phys_footprint does not drop on MADV_FREE; authoritative leak verdicts must run on Linux.",
    }
    if len(tail) < 2:
        reasons.append("insufficient_tail_waves")
    tail_values = [item["footprint_bytes"] for item in tail]
    if not tail_values or any(value is None or value <= 0 for value in tail_values):
        reasons.append("missing_footprint_bytes")
        checks["footprint_ok"] = False
    else:
        ints = [int(value) for value in tail_values if value is not None]
        first_tail = ints[0]
        last_tail = ints[-1]
        min_tail = min(ints)
        max_tail = max(ints)
        median_tail = float(statistics.median(ints))
        max_dev_limit = DARWIN_FOOTPRINT_MAX_DEVIATION_PERCENT / 100.0
        max_spread_limit = DARWIN_FOOTPRINT_MAX_SPREAD_PERCENT / 100.0
        step_rise_ratio = (last_tail - first_tail) / first_tail
        max_deviation_ratio = max(abs(value - median_tail) / median_tail for value in ints)
        spread_ratio = (max_tail - min_tail) / min_tail
        step_trend_ok = step_rise_ratio <= max_dev_limit
        peak_spread_ok = max_deviation_ratio <= max_dev_limit or spread_ratio <= max_spread_limit
        if not step_trend_ok:
            reasons.append("darwin_footprint_step_rise")
        if not peak_spread_ok:
            reasons.append("darwin_footprint_peak_spread")
        checks.update(
            {
                "first_tail_bytes": first_tail,
                "last_tail_bytes": last_tail,
                "min_tail_bytes": min_tail,
                "max_tail_bytes": max_tail,
                "median_tail_bytes": median_tail,
                "step_rise_ratio": round(step_rise_ratio, 6),
                "max_deviation_ratio": round(max_deviation_ratio, 6),
                "spread_ratio": round(spread_ratio, 6),
                "step_trend_ok": step_trend_ok,
                "peak_spread_ok": peak_spread_ok,
                "footprint_ok": step_trend_ok and peak_spread_ok,
            }
        )

    # T6-07：swapouts 是全机计数（别的进程换出也计入）；基线与排空样本都算进序列，至少两点才能说"没有增量"。
    checks["swapouts_scope"] = "host"
    swapout_series = [baseline["swapouts"]] if baseline is not None and baseline["swapouts"] is not None else []
    swapout_series.extend(item["swapouts"] for item in samples if item["swapouts"] is not None)
    if post_drain is not None and post_drain["swapouts"] is not None:
        swapout_series.append(post_drain["swapouts"])
    if len(swapout_series) < 2:
        checks["swapouts_delta"] = None
        checks["swapouts_ok"] = False
        reasons.append("darwin_swapouts_unavailable")
    else:
        swapouts_delta = swapout_series[-1] - swapout_series[0]
        swapouts_spread = max(swapout_series) - min(swapout_series)
        swapouts_ok = swapouts_delta == 0 and swapouts_spread == 0
        checks["swapouts_first"] = swapout_series[0]
        checks["swapouts_last"] = swapout_series[-1]
        checks["swapouts_delta"] = swapouts_delta
        checks["swapouts_ok"] = swapouts_ok
        if not swapouts_ok:
            reasons.append("darwin_swapouts_increased")

    return not reasons, checks, reasons


# LLM: Linux 权威判据优先使用 PSS（全尾波及 post_drain 齐备时），否则一致回退 RSS，绝不混用口径；
#   同时检查尾波 ±5% 平台期、排空后低于峰值回落，以及时间斜率接近零。T6-06：权威 PASS 必须证据齐备——尾波至少
#   两点、有排空样本、斜率可算；缺任何一项都判失败并写明原因，不能把"证据不足"当成"没有泄漏"。T6-13：基线优先
#   取带类型的基线样本里与本次口径相同的值，口径缺失就不用基线（退回尾波中位数），不拿 PSS 去比 RSS。
# 函数用途: 按 Linux 权威判据评估尾波平台期、排空回落与每小时漂移斜率。
def _evaluate_linux(
    samples: list[dict[str, Any]],
    tail: list[dict[str, Any]],
    post_drain: dict[str, Any] | None,
    baseline_bytes: int | None,
    baseline: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any], list[str]]:
    reasons: list[str] = []
    if len(tail) < 2:
        reasons.append("insufficient_tail_waves")
    pss_ready = all(item["pss_bytes"] is not None and item["pss_bytes"] > 0 for item in tail) and (
        post_drain is None or (post_drain["pss_bytes"] is not None and post_drain["pss_bytes"] > 0)
    )
    metric = "pss_bytes" if pss_ready else "rss_bytes"
    checks: dict[str, Any] = {
        "metric": metric,
        "wave_count": len(samples),
        "tail_wave_count": len(tail),
        "tail_waves": [item["wave"] for item in tail],
    }
    tail_values = [item[metric] for item in tail]
    if not tail_values or any(value is None or value <= 0 for value in tail_values):
        reasons.append("missing_linux_memory_metric")
        checks["plateau_ok"] = False
        return False, checks, reasons
    if baseline is not None:
        typed = baseline[metric]
        baseline_bytes = typed if typed is not None and typed > 0 else None
        checks["baseline_metric"] = metric if baseline_bytes is not None else None
    elif baseline_bytes is not None:
        checks["baseline_metric"] = "untyped"

    ints = [int(value) for value in tail_values if value is not None]
    all_ints = [int(item[metric]) for item in samples if item[metric] is not None and item[metric] > 0]
    peak_bytes = max(all_ints) if all_ints else max(ints)
    min_tail = min(ints)
    max_tail = max(ints)
    median_tail = float(statistics.median(ints))
    deviation_limit = LINUX_MEMORY_MAX_DEVIATION_PERCENT / 100.0
    max_deviation_ratio = max(abs(value - median_tail) / median_tail for value in ints)
    plateau_ok = max_deviation_ratio <= deviation_limit
    if not plateau_ok:
        reasons.append("linux_tail_plateau_exceeded")

    checks.update(
        {
            "peak_bytes": peak_bytes,
            "min_tail_bytes": min_tail,
            "max_tail_bytes": max_tail,
            "median_tail_bytes": median_tail,
            "max_deviation_ratio": round(max_deviation_ratio, 6),
            "plateau_limit_ratio": deviation_limit,
            "plateau_ok": plateau_ok,
        }
    )

    if post_drain is not None:
        post_drain_value = post_drain[metric]
        checks["post_drain_checked"] = True
        if post_drain_value is None or post_drain_value <= 0:
            checks["post_drain_bytes"] = None
            checks["post_drain_ok"] = False
            reasons.append("missing_post_drain_metric")
        else:
            drop_bytes = peak_bytes - post_drain_value
            drop_ratio = drop_bytes / peak_bytes if peak_bytes > 0 else 0.0
            post_drain_ok = post_drain_value < peak_bytes
            checks["post_drain_bytes"] = post_drain_value
            checks["post_drain_drop_bytes"] = drop_bytes
            checks["post_drain_drop_ratio"] = round(drop_ratio, 6)
            checks["post_drain_ok"] = post_drain_ok
            if baseline_bytes is not None and baseline_bytes > 0:
                checks["baseline_bytes"] = int(baseline_bytes)
                checks["distance_above_baseline_bytes"] = post_drain_value - int(baseline_bytes)
            if not post_drain_ok:
                reasons.append("linux_post_drain_did_not_drop")
    else:
        checks["post_drain_checked"] = False
        checks["post_drain_ok"] = False
        reasons.append("missing_post_drain_sample")

    timed_points = [
        (item["timestamp"], int(item[metric]))
        for item in tail
        if item["timestamp"] is not None and item[metric] is not None
    ]
    slope_per_sec, span_seconds = _linear_slope_bytes_per_second(timed_points)
    ref_bytes = float(baseline_bytes) if baseline_bytes is not None and baseline_bytes > 0 else median_tail
    hourly_tolerance = max(
        float(LINUX_MEMORY_SLOPE_ABS_TOLERANCE_BYTES),
        ref_bytes * (LINUX_MEMORY_SLOPE_MAX_PERCENT / 100.0),
    )
    if slope_per_sec is None:
        checks["slope_bytes_per_hour"] = None
        checks["slope_span_seconds"] = round(span_seconds, 6)
        checks["slope_ok"] = False
        reasons.append("linux_slope_unavailable")
    else:
        bytes_per_hour = slope_per_sec * MEMORY_LONGEVITY_SLOPE_WINDOW_SECONDS
        predicted_window_delta = slope_per_sec * span_seconds
        checks["slope_bytes_per_hour"] = round(bytes_per_hour, 2)
        checks["slope_span_seconds"] = round(span_seconds, 6)
        checks["slope_tolerance_bytes_per_hour"] = round(hourly_tolerance, 2)
        if span_seconds >= MEMORY_LONGEVITY_SLOPE_MIN_SPAN_SECONDS:
            slope_ok = bytes_per_hour <= hourly_tolerance
            checks["slope_window_short"] = False
        else:
            short_window_tolerance = max(
                float(LINUX_MEMORY_SLOPE_ABS_TOLERANCE_BYTES),
                ref_bytes * deviation_limit,
            )
            slope_ok = predicted_window_delta <= short_window_tolerance
            checks["slope_window_short"] = True
            checks["slope_window_delta_bytes"] = round(predicted_window_delta, 2)
            checks["slope_window_tolerance_bytes"] = round(short_window_tolerance, 2)
        checks["slope_ok"] = slope_ok
        if not slope_ok:
            reasons.append("linux_positive_memory_slope")

    return not reasons, checks, reasons


# LLM: 按目标平台分发长稳内存判定；macOS 明确返回非权威趋势模式，Linux 返回权威泄漏判定。
# 函数用途: 评估一组多波次内存样本与可选排空样本是否满足平台长稳判据。
def evaluate_memory_longevity(
    waves: Sequence[Mapping[str, Any] | MemoryWaveSample],
    *,
    post_drain_sample: Mapping[str, Any] | MemoryWaveSample | None = None,
    platform: str | None = None,
    baseline_bytes: int | None = None,
    baseline_sample: Mapping[str, Any] | MemoryWaveSample | None = None,
) -> dict[str, Any]:
    target_platform = str(platform or sys.platform).strip().lower()
    criteria_mode, authoritative = platform_criteria_mode(target_platform)
    if not waves:
        return {
            "passed": False,
            "platform": target_platform,
            "criteria_mode": criteria_mode,
            "leak_verdict_authoritative": authoritative,
            "checks": {"wave_count": 0, "tail_wave_count": 0, "tail_waves": []},
            "reasons": ["no_wave_samples"],
        }

    normalized = [
        _coerce_sample(item, fallback_wave=index + 1)
        for index, item in enumerate(waves)
    ]
    post_drain = (
        _coerce_sample(post_drain_sample, fallback_wave=len(normalized) + 1)
        if post_drain_sample is not None
        else None
    )
    baseline = _coerce_sample(baseline_sample, fallback_wave=0) if baseline_sample is not None else None
    tail = _select_tail_waves(normalized)

    if target_platform == "darwin":
        passed, checks, reasons = _evaluate_darwin(normalized, tail, post_drain, baseline)
    elif target_platform.startswith("linux"):
        passed, checks, reasons = _evaluate_linux(normalized, tail, post_drain, baseline_bytes, baseline)
        # T6-06：观测窗短于外推下限时斜率只按窗内总漂移校验，不足以给出"没有泄漏"的权威结论。
        if checks.get("slope_window_short"):
            authoritative = False
            checks["authoritative_downgrade"] = "slope_window_short"
    else:
        passed = False
        checks = {
            "wave_count": len(normalized),
            "tail_wave_count": len(tail),
            "tail_waves": [item["wave"] for item in tail],
        }
        reasons = ["unsupported_platform"]

    return {
        "passed": passed,
        "platform": target_platform,
        "criteria_mode": criteria_mode,
        "leak_verdict_authoritative": authoritative,
        "checks": checks,
        "reasons": reasons,
    }


__all__ = [
    "DARWIN_FOOTPRINT_MAX_DEVIATION_PERCENT",
    "DARWIN_FOOTPRINT_MAX_SPREAD_PERCENT",
    "LINUX_MEMORY_MAX_DEVIATION_PERCENT",
    "LINUX_MEMORY_SLOPE_ABS_TOLERANCE_BYTES",
    "LINUX_MEMORY_SLOPE_MAX_PERCENT",
    "MEMORY_LONGEVITY_SLOPE_MIN_SPAN_SECONDS",
    "MEMORY_LONGEVITY_SLOPE_WINDOW_SECONDS",
    "MEMORY_LONGEVITY_TAIL_START_WAVE_COUNT",
    "MemoryWaveSample",
    "collect_platform_memory_snapshot",
    "evaluate_memory_longevity",
    "platform_criteria_mode",
]
