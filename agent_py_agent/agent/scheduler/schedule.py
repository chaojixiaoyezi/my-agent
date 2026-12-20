from __future__ import annotations

"""Typed scheduler expressions and timezone-aware next-run calculation.

The persisted contract intentionally mirrors the three durable time shapes used
by 通道运行时 and 长期助手: one absolute instant, a fixed interval with an anchor,
or a five-field cron expression in an IANA timezone.  Parsing is structural;
runtime authority never depends on words in the scheduled prompt.
"""

import calendar
import hashlib
import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

RETIRED_WORKFLOW_CODE = 'SCHEDULER_WORKFLOW_RETIRED'
RETIRED_WORKFLOW_MESSAGE = '旧工作流引擎已退役，未执行。可以帮你用固定脚本和一段说明重建监控。'
# 业务空间已移除：绑定旧空间的监控首轮即被拒并暂停，只提醒一次，不再每轮静默失败。
RETIRED_SPACE_CODE = 'SCHEDULER_SPACE_RETIRED'
RETIRED_SPACE_MESSAGE = '原监控绑定的业务空间已移除，本轮未执行，监控已暂停。如果还需要，告诉我要监控什么，我会重新安排。'


_UTC = timezone.utc
# cron 表达式固定 5 段（分 时 日 月 周）：与标准 cron 语法一致，少一段多一段都按格式错误拒绝。
_CRON_PARTS_COUNT = 5
# 一次性 cron 最多向前搜索 8 年（366*8 天）：覆盖常见“每月/每年”需求又避免无界循环。
_MAX_CRON_SEARCH_DAYS = 366 * 8
# 定时任务最小间隔 60 秒：太密的周期会拖垮调度对账，需要更密的用常驻服务而非定时任务。
_MIN_INTERVAL_SECONDS = 60
# 定时任务最大间隔 1 年：超过一年的周期用一次性任务表达更合理。
_MAX_INTERVAL_SECONDS = 366 * 24 * 60 * 60
_MONTH_NAMES = {name.lower(): index for index, name in enumerate(calendar.month_abbr) if name}
_DOW_NAMES = {
    "sun": 0,
    "mon": 1,
    "tue": 2,
    "wed": 3,
    "thu": 4,
    "fri": 5,
    "sat": 6,
}
_FIELD_LIMITS = (
    (0, 59, {}),
    (0, 23, {}),
    (1, 31, {}),
    (1, 12, _MONTH_NAMES),
    (0, 7, _DOW_NAMES),
)


class ScheduleValidationError(ValueError):
    """A typed schedule cannot be parsed or has no future occurrence."""


@dataclass(frozen=True)
class CronFields:
    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days_of_month: frozenset[int]
    months: frozenset[int]
    days_of_week: frozenset[int]
    day_of_month_wildcard: bool
    day_of_week_wildcard: bool

    def date_matches(self, candidate: date) -> bool:
        if candidate.month not in self.months:
            return False
        dom_matches = candidate.day in self.days_of_month
        cron_dow = (candidate.weekday() + 1) % 7
        dow_matches = cron_dow in self.days_of_week
        # Vixie Cron 对以星号起始的字段取交集，阶梯星号也要校验展开后的值。
        if self.day_of_month_wildcard or self.day_of_week_wildcard:
            return dom_matches and dow_matches
        return dom_matches or dow_matches


# LLM: 时间表达式由这里构造，事件来源使用同模块校验及专门的纯结构 normalize_event_schedule；不把正文当触发器。
# 函数用途: 构造可持久化时间计划，新增形态须同步校验与下一次运行计算。
def build_schedule(
    *,
    kind: object,
    at: object = None,
    every_seconds: object = None,
    anchor_at: object = None,
    cron: object = None,
    timezone_name: object = None,
    default_timezone: str = "",
    now: float,
) -> dict[str, object]:
    normalized_kind = str(kind or "").strip().lower()
    zone_name = _canonical_zone_name(str(timezone_name or default_timezone or "").strip())
    if normalized_kind == "at":
        instant = parse_instant(at, timezone_name=zone_name)
        return {
            "kind": "at",
            "at": _utc_iso(instant),
            "timezone": zone_name,
        }
    if normalized_kind == "every":
        interval = _integer(every_seconds, field="every_seconds")
        if not _MIN_INTERVAL_SECONDS <= interval <= _MAX_INTERVAL_SECONDS:
            raise ScheduleValidationError(
                f"every_seconds must be between {_MIN_INTERVAL_SECONDS} and {_MAX_INTERVAL_SECONDS}"
            )
        anchor = (
            float(now)
            if anchor_at in (None, "")
            else parse_instant(
                anchor_at,
                timezone_name=zone_name,
            ).timestamp()
        )
        return {
            "kind": "every",
            "every_seconds": interval,
            "anchor_at": anchor,
            "timezone": zone_name,
        }
    if normalized_kind == "cron":
        expression = " ".join(str(cron or "").split())
        if not expression:
            raise ScheduleValidationError("cron expression is required")
        parse_cron(expression)
        _zone(zone_name)
        return {
            "kind": "cron",
            "expression": expression,
            "timezone": zone_name,
        }
    raise ScheduleValidationError("schedule_kind must be at, every, cron, or event_source")


# LLM: 持久计划只认显式 kind，event_source 不生成定时到期时间。
# 函数用途: 校验原调度器所有计划形态，不产生副作用。
def validate_schedule(schedule: object) -> dict[str, object]:
    if not isinstance(schedule, dict):
        raise ScheduleValidationError("schedule must be an object")
    kind = str(schedule.get("kind") or "").strip().lower()
    if kind == 'event_source':
        from .event_sources import normalize_event_schedule
        return normalize_event_schedule(schedule)
    if kind == "at":
        instant = parse_instant(
            schedule.get("at"), timezone_name=str(schedule.get("timezone") or "UTC")
        )
        return {
            "kind": "at",
            "at": _utc_iso(instant),
            "timezone": _canonical_zone_name(str(schedule.get("timezone") or "UTC")),
        }
    if kind == "every":
        interval = _integer(schedule.get("every_seconds"), field="every_seconds")
        if not _MIN_INTERVAL_SECONDS <= interval <= _MAX_INTERVAL_SECONDS:
            raise ScheduleValidationError("stored every_seconds is out of range")
        anchor = _finite_float(schedule.get("anchor_at"), field="anchor_at")
        return {
            "kind": "every",
            "every_seconds": interval,
            "anchor_at": anchor,
            "timezone": _canonical_zone_name(str(schedule.get("timezone") or "UTC")),
        }
    if kind == "cron":
        expression = " ".join(str(schedule.get("expression") or "").split())
        parse_cron(expression)
        zone_name = _canonical_zone_name(str(schedule.get("timezone") or "UTC"))
        _zone(zone_name)
        return {"kind": "cron", "expression": expression, "timezone": zone_name}
    raise ScheduleValidationError("stored schedule kind is invalid")


# LLM: 事件只由准确入站预留，不允许计算出历史轮询时间；原时间表达式保持旧算法。
# 函数用途: 返回下次时间到期，事件来源返回 None。
def compute_next_run(schedule: dict[str, object], *, after: float, owner_id: str = '', monitor_id: str = '',
                     window_seconds: int = 30) -> float | None:
    if owner_id and monitor_id:
        offset = monitor_jitter_seconds(owner_id, monitor_id, window_seconds=window_seconds)
        base = compute_next_run(schedule, after=after - offset)
        return base + offset if base is not None else None
    normalized = validate_schedule(schedule)
    kind = str(normalized["kind"])
    if kind == 'event_source':
        return None
    if kind == "at":
        instant = parse_instant(normalized["at"], timezone_name=str(normalized["timezone"]))
        timestamp = instant.timestamp()
        return timestamp if timestamp > float(after) else None
    if kind == "every":
        interval = int(normalized["every_seconds"])
        anchor = float(normalized["anchor_at"])
        if after < anchor:
            return anchor
        steps = int((float(after) - anchor) // interval) + 1
        return anchor + steps * interval
    return next_cron_timestamp(
        str(normalized["expression"]),
        timezone_name=str(normalized["timezone"]),
        after=float(after),
    )


# LLM: 抖动只由准确owner/monitor和显式窗口决定，重启后不变，不读随机数或当前时间。
# 函数用途: 计算监控到期的稳定错峰偏移秒数。
def monitor_jitter_seconds(owner_id, monitor_id, *, window_seconds=30):
    if type(window_seconds) is not int or window_seconds < 0:
        raise ScheduleValidationError('jitter window_seconds must be nonnegative')
    if not window_seconds:
        return 0
    return int(hashlib.sha256(f'{owner_id}:{monitor_id}'.encode()).hexdigest(), 16) % window_seconds


# LLM: 原scheduled_for仍是周期身份；偏移只改变可派发时刻，不重复推进或延后重投。
# 函数用途: 返回一个结构化资产监控的有效派发时间。
def monitor_dispatch_after(run, *, owner_id, window_seconds=30):
    return max(float(run.get('dispatch_after') or 0),
               monitor_pickup_at(run, owner_id=owner_id, window_seconds=window_seconds))


def monitor_pickup_at(run, *, owner_id, window_seconds=30):
    """只扣除计划内错峰。dispatch_after 可能已经包含真实的预留延迟。"""
    scheduled = float(run.get('scheduled_for') or 0)
    if not isinstance(run.get('execution_target'), Mapping) or run.get('trigger') != 'due':
        return scheduled
    return scheduled + monitor_jitter_seconds(owner_id, run.get('job_id', ''), window_seconds=window_seconds)


def scheduler_slow_seconds(config=None) -> float:
    from ..settings.defaults import config_value_or_default

    return float(config_value_or_default(config, "gateway_submission_timeout_cap_seconds"))


def scheduler_due_owner_key(owner) -> tuple[str, str, str]:
    """统一 owner 到期索引与调度事务的脱敏关联键。"""
    return str(owner["provider"]), str(owner["kind"]), str(owner["id"])


def log_scheduler_latency(
    *, stage, outcome, age, threshold, owner, run=None, due_index=False, elapsed=None, phase_wait=None,
) -> None:
    if max(age, elapsed or 0.0, phase_wait or 0.0) < threshold:
        return

    def reference(value):
        return hashlib.sha256(str(value).encode()).hexdigest()[:16] if value else "-"

    run = run or {}
    logging.getLogger("agent.scheduler.latency").warning(
        "SCHEDULER_STAGE_SLOW stage=%s outcome=%s owner_ref=%s job_ref=%s run_ref=%s "
        "age_ms=%d elapsed_ms=%d phase_wait_ms=%d due_index=%s wake_bound=%s",
        stage, outcome, reference(owner), reference(run.get("job_id")), reference(run.get("run_id")),
        round(max(0.0, age) * 1000), round((elapsed or 0.0) * 1000), round((phase_wait or 0.0) * 1000),
        due_index, bool(run.get("wake_signal_id")),
    )


def schedule_timestamp(schedule: dict[str, object]) -> float:
    normalized = validate_schedule(schedule)
    if normalized["kind"] != "at":
        raise ScheduleValidationError("schedule is not an absolute instant")
    return parse_instant(
        normalized["at"],
        timezone_name=str(normalized["timezone"]),
    ).timestamp()


def default_misfire_grace_seconds(schedule: dict[str, object]) -> int:
    normalized = validate_schedule(schedule)
    if normalized["kind"] == "at":
        return 300
    if normalized["kind"] == "every":
        return max(60, min(int(normalized["every_seconds"]) // 2, 7200))
    return 3600


def next_cron_timestamp(expression: str, *, timezone_name: str, after: float) -> float:
    fields = parse_cron(expression)
    zone = _zone(timezone_name)
    local_after = datetime.fromtimestamp(float(after), zone)
    candidate_date = local_after.date()
    for _ in range(_MAX_CRON_SEARCH_DAYS):
        if fields.date_matches(candidate_date):
            timestamps = _candidate_timestamps(candidate_date, fields, zone)
            future = [timestamp for timestamp in timestamps if timestamp > after]
            if future:
                return min(future)
        candidate_date = date.fromordinal(candidate_date.toordinal() + 1)
    raise ScheduleValidationError("cron expression has no occurrence in the next eight years")


@lru_cache(maxsize=512)
def parse_cron(expression: str) -> CronFields:
    parts = str(expression or "").strip().split()
    if len(parts) != _CRON_PARTS_COUNT:
        raise ScheduleValidationError("cron must contain exactly five fields")
    minutes, hours, days_of_month, months, days_of_week = (
        _expand_field(part, minimum=minimum, maximum=maximum, names=names)
        for part, (minimum, maximum, names) in zip(parts, _FIELD_LIMITS, strict=True)
    )
    return CronFields(
        minutes=tuple(sorted(minutes)),
        hours=tuple(sorted(hours)),
        days_of_month=days_of_month,
        months=months,
        days_of_week=frozenset(0 if value == 7 else value for value in days_of_week),
        day_of_month_wildcard=parts[2].startswith("*"),
        day_of_week_wildcard=parts[4].startswith("*"),
    )


def parse_instant(value: object, *, timezone_name: str = "") -> datetime:
    if isinstance(value, bool) or value in (None, ""):
        raise ScheduleValidationError("absolute time is required")
    if isinstance(value, int | float):
        timestamp = _finite_float(value, field="absolute time")
        try:
            return datetime.fromtimestamp(timestamp, _UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ScheduleValidationError("absolute time is outside the supported range") from exc
    text = str(value).strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ScheduleValidationError("absolute time must be ISO-8601 or a Unix timestamp") from exc
    if parsed.tzinfo is None:
        zone = _zone(_canonical_zone_name(timezone_name))
        localized = parsed.replace(tzinfo=zone)
        roundtrip = datetime.fromtimestamp(localized.timestamp(), zone)
        if roundtrip.replace(tzinfo=None) != parsed:
            raise ScheduleValidationError("absolute time does not exist in the selected timezone")
        parsed = localized
    return parsed.astimezone(_UTC)


def iso_from_timestamp(value: object) -> str:
    try:
        timestamp = float(value or 0.0)
    except (TypeError, ValueError):
        return ""
    return _utc_iso(datetime.fromtimestamp(timestamp, _UTC)) if timestamp > 0 else ""


def _expand_field(
    text: str,
    *,
    minimum: int,
    maximum: int,
    names: dict[str, int],
) -> frozenset[int]:
    source = str(text or "").strip().lower()
    if not source or re.search(r"[^a-z0-9*/,-]", source):
        raise ScheduleValidationError(f"invalid cron field: {text}")
    values: set[int] = set()
    for token in source.split(","):
        base, step = _split_step(token)
        if base == "*":
            start, end = minimum, maximum
        elif "-" in base:
            left, right = base.split("-", 1)
            start = _field_value(left, names)
            end = _field_value(right, names)
        else:
            start = _field_value(base, names)
            end = maximum if "/" in token else start
        if not minimum <= start <= maximum or not minimum <= end <= maximum or start > end:
            raise ScheduleValidationError(f"cron field value out of range: {token}")
        values.update(range(start, end + 1, step))
    if not values:
        raise ScheduleValidationError(f"empty cron field: {text}")
    return frozenset(values)


def _split_step(token: str) -> tuple[str, int]:
    if token.count("/") > 1:
        raise ScheduleValidationError(f"invalid cron step: {token}")
    if "/" not in token:
        return token, 1
    base, raw_step = token.split("/", 1)
    step = _integer(raw_step, field="cron step")
    if step <= 0:
        raise ScheduleValidationError("cron step must be positive")
    return base, step


def _field_value(raw: str, names: dict[str, int]) -> int:
    if raw in names:
        return names[raw]
    if not raw.isdigit():
        raise ScheduleValidationError(f"invalid cron value: {raw}")
    return int(raw)


def _candidate_timestamps(candidate_date: date, fields: CronFields, zone: ZoneInfo) -> list[float]:
    timestamps: set[float] = set()
    for hour in fields.hours:
        for minute in fields.minutes:
            for fold in (0, 1):
                local = datetime(
                    candidate_date.year,
                    candidate_date.month,
                    candidate_date.day,
                    hour,
                    minute,
                    tzinfo=zone,
                    fold=fold,
                )
                timestamp = local.timestamp()
                roundtrip = datetime.fromtimestamp(timestamp, zone)
                if (
                    roundtrip.date() == candidate_date
                    and roundtrip.hour == hour
                    and roundtrip.minute == minute
                    and roundtrip.fold == fold
                ):
                    timestamps.add(timestamp)
    return sorted(timestamps)


# LLM: 显式 IANA 配置是唯一优先来源；为空时复用宿主本地时区解析，调度与每日偏好不能各造一个零点。
# 函数用途: 返回部署的规范时区名称，不改进程时区或用户设置。
def _canonical_zone_name(value: str) -> str:
    return str(value or "").strip() or _local_zone_name()


# LLM: datetime 的固定偏移通常没有 key，Linux/macOS 读系统时区事实；仅接受 ZoneInfo 可打开的名称，无可读来源才 UTC。
# 函数用途: 确定服务器本地 IANA 时区，避免把非 UTC 服务器的每日零点算错。
def _local_zone_name() -> str:
    local = datetime.now().astimezone().tzinfo
    key = str(getattr(local, "key", "") or "").strip()
    candidates = [str(os.environ.get("TZ", "")).removeprefix(":"), key]
    try:
        path = str(Path("/etc/localtime").resolve())
        if "/zoneinfo/" in path:
            candidates.append(path.split("/zoneinfo/", 1)[1])
        candidates.append(Path("/etc/timezone").read_text().strip())
    except OSError:
        pass
    for name in candidates:
        if name:
            try:
                ZoneInfo(name)
                return name
            except (ValueError, ZoneInfoNotFoundError):
                continue
    return "UTC"


@lru_cache(maxsize=128)
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC"))
    except ZoneInfoNotFoundError as exc:
        raise ScheduleValidationError(f"unknown IANA timezone: {name}") from exc


def _integer(value: object, *, field: str) -> int:
    if isinstance(value, bool):
        raise ScheduleValidationError(f"{field} must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ScheduleValidationError(f"{field} must be an integer：{field} 要写成 JSON 整数（不加引号），"
                                      f"收到 {type(value).__name__} {str(value)[:40]!r}；例: \"{field}\": 180") from exc
    if isinstance(value, float) and value != parsed:
        raise ScheduleValidationError(f"{field} must be an integer")
    return parsed


def _finite_float(value: object, *, field: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        received = f"缺少 {field}" if value is None else f"收到 {type(value).__name__} {str(value)[:40]!r}"
        raise ScheduleValidationError(f"{field} must be a number：{field} 要写成 JSON 数字（不加引号），{received}；"
                                      f"例: \"{field}\": 1796833400（anchor_at 是 Unix 秒的周期起点）") from exc
    if parsed != parsed or parsed in {float("inf"), float("-inf")}:
        raise ScheduleValidationError(f"{field} must be finite")
    return parsed


def _utc_iso(value: datetime) -> str:
    return value.astimezone(_UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "ScheduleValidationError",
    "build_schedule",
    "compute_next_run",
    "default_misfire_grace_seconds",
    "iso_from_timestamp",
    "next_cron_timestamp",
    "parse_cron",
    "parse_instant",
    "schedule_timestamp",
    "validate_schedule",
]
