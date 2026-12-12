# LLM: 只拥有按 thread_id 隔离的进程内供应退避；调度器决定实例寿命、配置读取和持久来源消费。
# 修改须联测供应错误分路、失败时间锚点、就绪筛选及恢复，不接收完整 Agent/Store 或持久化第二份状态。
# 模块用途: 临时模型供应故障时暂停该会话的后台尝试，让其他会话继续运行；恢复后清除内存退避。
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TypeVar
from uuid import uuid4

from ..backends.errors import (
    ProviderQueueTimeoutError,
    is_provider_transient_error,
    is_provider_usage_limit_error,
)
from ..runtime_errors import compact_error_message

_Report = TypeVar("_Report")
QUOTA_NOTICE_REPORT_REASON = "provider_quota_exhausted"
# 提醒前同一会话至少连续遇到多少次临时供应故障。
_SUPPLY_NOTICE_FAILURE_COUNT = 6
# 从本轮首次失败起，达到连续失败次数且满半小时才提醒。
_SUPPLY_NOTICE_AFTER_SECONDS = 30 * 60


def is_supply_outage(exc):
    # 本地排队、撤销重试资格和账号用量限制不证明模型线路断供。
    return (is_provider_transient_error(exc) and not is_provider_usage_limit_error(exc)
            and not isinstance(exc, ProviderQueueTimeoutError)
            and getattr(exc, "provider_retry_eligible", True) is not False)


def supply_route_key(agent):
    from ..settings.connection_revision import connection_revision
    from ..settings.model_scope import current_model_selection
    from ..settings.thread_model_selection import _FINGERPRINT_CONNECTION_FIELDS

    selection = current_model_selection(agent)
    if not selection or selection.selection_source != "thread":
        return ""
    config = agent.config
    return connection_revision({"profile": selection.resolved_profile_id, "revision": selection.revision,
                                "connection": {key: getattr(config, key, None) for key in _FINGERPRINT_CONNECTION_FIELDS}})


def alternate_supply_routes(view, current):
    # 管理员初始模型同时以 default 和共享编号展示，两行不等于两条路线。
    initial = view.get("initial_profile") if not view.get("can_share") else None
    same_route = {"default", initial} if initial and current in {"default", initial} else {current}
    rows = (row for row in view["profiles"] if row.get("available") and row["id"] not in same_route)
    return sorted(rows, key=lambda row: row["id"] != view.get("default_selected"))


@dataclass(frozen=True)
class SupplyNotice:
    """仅携带宿主事实；不把异常正文、回调或模型配置留在退避表里。"""

    thread_id: str
    task_id: str
    first_failure_at: float
    error_type: str
    retry_seconds: float
    outage_id: str
    recovered_label: str = ""

    @property
    def recovered(self) -> bool:
        return bool(self.recovered_label)


# 仅送达后返回公开任务名；恢复时原运行可能已经结案，不能重新猜名字。
_Notify = Callable[[SupplyNotice], str]


@dataclass
class _Streak:
    first_failure_at: float
    outage: tuple[str, float] = ("", 0.0)
    failures: int = 0
    delay: float = 0.0
    retry_at: float = 0.0
    notice: SupplyNotice | None = None
    notified_label: str = ""


# LLM: 每个 scheduler 持有一个实例，就绪扫描与三条消费路径必须共享它；只接收数值配置，不查询持久状态。
# 类用途: 按会话记录连续供应失败和下次允许尝试的时间；实例销毁即丢弃冷却，不改变任务或唤醒状态。
class ProviderSupplyBackoff:
    # LLM: 构造时固定 base/cap，保留 base 至少一秒和 cap 不小于 base；调用方负责配置读取时机。
    # 函数用途: 初始化本调度器的会话冷却表，不启动计时器或后台任务。
    def __init__(self, *, base_seconds: float = 30.0, max_seconds: float = 900.0):
        self._base = max(1.0, float(base_seconds))
        self._cap = max(self._base, float(max_seconds))
        self._streaks: dict[str, _Streak] = {}

    # LLM: 只读本实例的 deadline；恰好到期即可尝试，就绪扫描与实际消费使用同一判据。
    # 函数用途: 判断某会话是否已结束供应冷却，不读取时钟、不领取或消费任务。
    def should_attempt(self, thread_id: str, now: float) -> bool:
        return now >= self.next_attempt_at(thread_id)

    def active_outage_since(self, thread_id, agent, now):
        streak = self._streaks.get(thread_id)
        if streak is None or now >= streak.retry_at:
            return 0.0
        key, since = streak.outage
        return since if key and key == supply_route_key(agent) else 0.0

    def next_attempt_at(self, thread_id: str) -> float:
        streak = self._streaks.get(str(thread_id))
        return streak.retry_at if streak else 0.0

    # LLM: now 是失败时刻；保持原指数、封顶和日志字段，不能改成持久 policy 的失败计数。
    # 函数用途: 增加该会话的内存失败次数并推迟下次尝试，返回供日志使用的事实。
    def record_failure(
        self, thread_id: str, now: float, *, task_id: str = "", error_type: str = "", route_key: str = "", notify: _Notify | None = None,
    ) -> dict[str, object]:
        key = str(thread_id)
        streak = self._streaks.setdefault(key, _Streak(now))
        if streak.outage[0] != route_key:
            streak.outage = (route_key, now)
        streak.failures += 1
        # 只翻倍上次等待，封顶后不再计算不断增长的 2**n（长期断供也不能溢出）。
        streak.delay = min(streak.delay * 2, self._cap) if streak.delay else self._base
        streak.retry_at = now + streak.delay
        if (notify and not streak.notified_label and streak.failures >= _SUPPLY_NOTICE_FAILURE_COUNT
                and now - streak.first_failure_at >= _SUPPLY_NOTICE_AFTER_SECONDS):
            if streak.notice is None:
                streak.notice = SupplyNotice(key, task_id, streak.first_failure_at, error_type, streak.delay, uuid4().hex)
            # 同会话由原调度车道串行消费。发送失败的下一次尝试复用同一幂等键。
            streak.notified_label = _send_notice(notify, streak.notice)
        return {
            "thread_id": key,
            "consecutive_failures": streak.failures,
            "retry_delay_seconds": streak.delay,
            "next_attempt_at": streak.retry_at,
        }

    def record_success(self, thread_id: str, *, notify: _Notify | None = None) -> int:
        streak = self._streaks.pop(str(thread_id), None)
        if streak is None:
            return 0
        if notify and streak.notified_label and streak.notice:
            _send_notice(notify, replace(streak.notice, recovered_label=streak.notified_label))
        return streak.failures


def _send_notice(notify: _Notify, notice: SupplyNotice) -> str:
    try:
        if label := notify(notice):
            return label
        error = "not_delivered"
    except Exception as exc:  # noqa: BLE001 - 提醒不可打断原退避、唤醒结算或其它会话。
        error = type(exc).__name__
    _print_supply_event("provider_supply_notice_failed", {
        "thread_id": notice.thread_id, "recovered": notice.recovered, "error_type": error,
    })
    return ""


# LLM: 冷却先于回调；只吸收 typed transient，None 保留状态，任意非 None 报告清账，修改联测三条消费路径。
# 函数用途: 执行一次后台消费并处理供应冷却；会调用传入函数、读取单调时钟、更新内存及打印事件。
def consume_with_supply_guard(
    backoff: ProviderSupplyBackoff,
    thread_id: str,
    now: float,
    run: Callable[[], _Report | None],
    *,
    task_id: str = "",
    notify: _Notify | None = None,
) -> _Report | None:
    if not backoff.should_attempt(thread_id, now):
        return None
    started = time.monotonic()
    try:
        report = run()
    except Exception as exc:
        # 回合内短重试可能持续数分钟；按失败时刻起算，避免沿用 tick 起点导致冷却已过期。
        failed_at = now + (time.monotonic() - started)
        if not _absorb_provider_supply_failure(backoff, thread_id, failed_at, exc, task_id, notify):
            raise
        return None
    if report is not None:
        # 额度耗尽的系统提示也会返回报告，结束退避但不是服务恢复。
        quota_wall = getattr(report, "reason", "") == QUOTA_NOTICE_REPORT_REASON
        _note_supply_recovery(backoff, thread_id, None if quota_wall else notify)
    return report


# LLM: 仅按 is_provider_transient_error 分路；额度耗尽、配置错误和程序异常交回原调度链，不解析错误文字。
# 函数用途: 为临时供应失败登记内存退避并打印结构化日志，返回是否已处理该异常。
def _absorb_provider_supply_failure(
    backoff: ProviderSupplyBackoff, thread_id: str, now: float, exc: BaseException,
    task_id: str, notify: _Notify | None,
) -> bool:
    if not is_provider_transient_error(exc):
        return False
    payload = backoff.record_failure(thread_id, now, task_id=task_id, error_type=type(exc).__name__, notify=notify,
                                     route_key=getattr(exc, "supply_route_key", ""))
    payload["error_type"] = exc.__class__.__name__
    payload["error"] = compact_error_message(exc)
    _print_supply_event("provider_supply_backoff", payload)
    return True


# LLM: 非 None 报告清供应退避，不证明业务交付成功；只有此前确有失败时输出恢复事件。
# 函数用途: 清除当前会话的冷却记录，并按原次数打印一次恢复日志。
def _note_supply_recovery(backoff: ProviderSupplyBackoff, thread_id: str, notify: _Notify | None) -> None:
    failed_attempts = backoff.record_success(thread_id, notify=notify)
    if failed_attempts:
        _print_supply_event(
            "provider_supply_resumed",
            {"thread_id": thread_id, "failed_attempts": failed_attempts},
        )


# LLM: 维持原事件前缀、字段顺序、中文 JSON、排序与 flush；运维日志和回归依赖这些事实。
# 函数用途: 将一次供应退避或恢复事件写到标准输出，不另写持久账本。
def _print_supply_event(event: str, payload: dict[str, object]) -> None:
    body = json.dumps({"event": event, **payload}, ensure_ascii=False, sort_keys=True)
    print(f"[gateway-supply-backoff] {body}", flush=True)
