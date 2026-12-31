# LLM: 这里只保存有界、进程内的 owner/thread 失败退避；持久唤醒、Goal 与执行权仍由原会话存储管理。
#   失败分流：等模型配置（不靠计时，模型配好即放行）；环境暂停（backends.errors.is_provider_environment_fault 判定的环境级故障，
#   加上只在车道这层显式并入的额度用完，额度用完按会话层唯一判定 is_provider_quota_failure，含压缩调用撞额度的包装；
#   会话模型指纹变了立即放行，否则到探测时刻放行一次真实尝试，间隔 60 秒起翻倍封顶 900 秒）；
#   调度存储拥堵独立短试，连续两分钟后回普通退避；普通失败从调用方给的时长起步，连续失败逐次翻倍，封顶 LANE_ENVIRONMENT_PROBE_MAX_SECONDS。
#   分类只看异常类型和结构化状态码；状态不落盘，重启即清。环境暂停与恢复各打一行 [gateway-lane-retry]。
# 模块用途: 分清等待模型配置、等待环境恢复与普通错误冷却，避免后台对坏掉的环境反复发请求；不新增调度器、模型调用或落盘状态。

from __future__ import annotations

import json
import logging
import math
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from ..agent.backends.errors import (
    ModelNotConfiguredError,
    is_provider_environment_fault,
    provider_error_http_status,
)
from ..agent.conversation.background_execution import BackgroundCompactPreflightDeferred
from ..agent.conversation.compact_guard import (
    ConversationCompactError,
    is_compact_transient_provider_failure,
    is_provider_quota_failure,
)
from ..agent.conversation.wake_poison import is_disabled_model_profile
from ..agent.gateway_parts.loop_health import loop_health
from ..agent.io.projection_read_error import ProjectionReadUnavailableError
from ..agent.runtime_db.operations import RuntimeRecoveryRequiredError
from ..agent.scheduler.due_index import SchedulerDueIndexError
from ..agent.scheduler.repository import SchedulerRepositoryError, SchedulerStoreBusyError
from ..agent.user_space.owner_quota import OwnerQuotaUnavailable

# 环境级故障暂停后的探测间隔：首次 60 秒，每次探测再失败翻倍，封顶 900 秒。安全兜底用内部常量，不进配置。
LANE_ENVIRONMENT_PROBE_BASE_SECONDS = 60.0
# 环境级故障探测间隔封顶 900 秒：翻倍退避到上限后不再增长
LANE_ENVIRONMENT_PROBE_MAX_SECONDS = 900.0
# 后台 headless (thread-bg-*) 车道连续失败自动重试上限（达到后暂停等待新输入/新任务派发）
_MAX_HEADLESS_CONSECUTIVE_RETRY_COUNT = 3
# 同一会话连续遇到调度存储拥堵，经过这段时间后改回普通错误退避。
_STORE_SHORT_RETRY_WINDOW_SECONDS = 120.0
# 调度存储拥堵时，每次短暂等待的上限；不延长投影读预算，也不授予写入重试权。
_STORE_SHORT_RETRY_MAX_SECONDS = 8.0


# LLM: 不保存异常正文、配置或密钥；模型依赖不靠计时解除，普通错误仍按单调时钟冷却。
#   环境暂停时 retry_at 是下一次探测时刻，probe_interval 是本轮间隔（探测再失败据此翻倍），fingerprint 是暂停后
#   第一次就绪检查读到的模型指纹（None 表示还没读到）；指纹是进程盐 HMAC，不可反查凭据。
# 类用途: 描述一条失败后台车道下一次何时、满足什么条件可以再尝试。
@dataclass(frozen=True)
class _LaneFailure:
    retry_at: float
    waiting_for_model: bool
    waiting_for_environment: bool = False
    probe_interval: float = 0.0
    fingerprint: str | None = None
    waiting_for_storage: bool = False
    wait_count: int = 0
    waiting_for_user_input: bool = False
    inbound_marker: str | None = None
    compact_capacity_failures: int = 0
    compact_fingerprint: str | None = None
    waiting_for_compact_change: bool = False
    scheduler_store_since: float | None = None
    scheduler_store_exhausted: bool = False

    @property
    def deadline(self) -> float:
        # 等待变更的记录里 0 或上一次冷却时刻不是恢复许可。
        if self.waiting_for_model or self.waiting_for_user_input or self.waiting_for_compact_change:
            return math.inf
        return self.retry_at


LaneRetrySnapshot = Mapping[str, _LaneFailure]
_EMPTY_SNAPSHOT: LaneRetrySnapshot = MappingProxyType({})


# LLM: worker 写入和 planner 读取共用短锁；配置与指纹读取在锁外，不能堵住其它用户或正在慢流的模型。
# 类用途: 管理后台失败冷却与环境暂停，成功清除、owner 淘汰清除；重启后从原持久队列重新判断。
class BackgroundLaneRetry:
    # LLM: 最多保留 1024 条临时失败记录，容量不影响持久任务及其恢复资格。
    # 函数用途: 初始化单个 Gateway supervisor 的退避记录及并发保护。
    def __init__(self) -> None:
        self._failures: dict[tuple[str, str], _LaneFailure] = {}
        self._owner_threads: dict[str, set[str]] = {}
        self._lock = threading.Lock()

    # LLM: 分类顺序固定：先判等模型配置（ModelNotConfiguredError 也命中环境级判定，必须先走这条），再判环境级故障或额度用完，
    #   其余从 delay 起连续翻倍冷却并封顶；远端 400/413 这类请求问题、临时断线都不是环境故障。环境暂停打一行日志。
    #   may_wait_for_user=False：会话里没有人能说话，或者布置着定时任务，等用户说话等于让它们停掉，改按普通冷却再试。
    # 函数用途: 失败后记住这条车道要等配置、等环境恢复，还是等一段冷却时间。
    def failed(self, owner: str, thread_id: str, exc: Exception, *, delay: float,
               wait_for_inbound_marker: str | None = None, headless: bool = False,
               compact_fingerprint: str | None = None, may_wait_for_user: bool = True) -> None:
        key = (owner, thread_id)
        with self._lock:
            previous = self._failures.get(key)
            row = _next_failure(previous, exc, delay, headless=headless, may_wait_for_user=may_wait_for_user)
            if isinstance(exc, BackgroundCompactPreflightDeferred):
                same = previous is not None and previous.compact_fingerprint == compact_fingerprint
                failures = previous.compact_capacity_failures if same else 0
                # 熔断/供应商冷却不计坏候选次数，仍按原计时探测；只隔离重复容量拒绝。
                failures += int(exc.code == 'COMPACT_CANDIDATE_TOO_LARGE')
                row = replace(row, compact_capacity_failures=failures,
                    compact_fingerprint=compact_fingerprint,
                    waiting_for_compact_change=(exc.code == 'COMPACT_CANDIDATE_TOO_LARGE' and failures >= 3))
            if row.waiting_for_user_input:
                row = replace(row, inbound_marker=wait_for_inbound_marker)
            if key not in self._failures and len(self._failures) >= 1024:
                self._discard_locked(next(iter(self._failures)))
            self._failures[key] = row
            self._owner_threads.setdefault(owner, set()).add(thread_id)
        if row.waiting_for_compact_change and (previous is None or not previous.waiting_for_compact_change):
            _log_lane_event('compact_capacity_wait', key, {
                'reason_code': 'COMPACT_SAME_INPUT_RETRY_EXHAUSTED',
                'wait_count': row.compact_capacity_failures,
                'current_slice_business_request_not_sent': True,
                'next_action': '保留原wake和任务；等待模型、容量配置、输入或原压缩检查点变化后自动继续，不重放旧工具。',
            })
        if row.waiting_for_user_input and (previous is None or not previous.waiting_for_user_input
                                          or previous.inbound_marker != row.inbound_marker):
            if headless:
                err_code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or type(exc).__name__)
                logging.getLogger(__name__).warning(
                    "HEADLESS_BACKGROUND_LANE_RETRY_CAP_REACHED owner=%s thread_id=%s error_code=%s retry_cap=3/3",
                    owner, thread_id, err_code,
                    extra={"failure_class": "headless_retry_cap_reached"},
                )
            else:
                logging.getLogger(__name__).warning(
                    "BACKGROUND_LANE_WAITING_FOR_USER_INPUT owner=%s thread_id=%s error_type=%s error_code=%s",
                    owner, thread_id, type(exc).__name__, exc.error_code,
                    extra={"failure_class": "waiting_for_user_input"},
                )
        if _waits_for_user(exc) and not may_wait_for_user:
            _log_lane_event("schedule_lane_retry", key, {"error_type": type(exc).__name__, "error_code": exc.error_code,
                "wait_count": row.wait_count, "next_check_at": row.retry_at})
        if row.scheduler_store_exhausted and previous is not None and not previous.scheduler_store_exhausted:
            _log_lane_event("scheduler_store_backoff_exhausted", key, {
                "error_type": type(exc).__name__, "short_attempts": previous.wait_count,
                "next_check_at": row.retry_at,
            })
        if row.waiting_for_storage and row.wait_count == 1:
            _log_lane_event("storage_wait", key, {"wait_count": row.wait_count,
                "next_check_at": row.retry_at, "error_type": type(exc).__name__})
        if row.waiting_for_environment:
            _log_lane_event("lane_environment_paused", key, {
                "probe_in_seconds": row.probe_interval,
                "error_type": type(exc).__name__,
                "http_status": provider_error_http_status(exc),
            })

    def snapshot(self, owner: str) -> LaneRetrySnapshot:
        """只复制当前 owner 的不可变行；不读配置、不推进基线、不清除失败。"""
        with self._lock:
            threads = self._owner_threads.get(owner)
            if not threads:
                return _EMPTY_SNAPSHOT
            return MappingProxyType({tid: self._failures[owner, tid] for tid in threads})

    def veto_delay(self, owner: str, snapshot: LaneRetrySnapshot, vetoed: frozenset[str], now: float) -> float:
        """仅校验本批被拒行的期限；指纹/入站基线初次定标不改变期限，失败消失或改期则立即复查。"""
        # 未出现在本页的未来重试也不能越过；过去的计时器不再凭空激活 owner。
        delay = min((row.deadline - now for row in snapshot.values() if row.deadline > now), default=math.inf)
        with self._lock:
            for tid in vetoed:
                row, current = snapshot.get(tid), self._failures.get((owner, tid))
                if row is None or current is None or current.deadline != row.deadline:
                    return 0.0
                # 无定时触发器的条件最多等 30 秒再核实，不因超时强行放行。
                delay = min(delay, 30.0 if row.deadline == math.inf else row.deadline - now)
        return delay

    # LLM: model_ready 与 fingerprint 必须从当前会话的 canonical 模型引用只读计算，不构造后端、不请求网络、不切换默认模型，
    #   两者都在锁外调用；fingerprint 为 None 或读取出错时环境暂停只按探测时刻放行（Gateway 规划必须传入）。
    # 函数用途: 冷却期跳过；缺模型时等用户配置好该会话；环境故障时等模型指纹变化或探测时刻。
    def ready(
        self,
        owner: str,
        thread_id: str,
        *,
        model_ready: Callable[[], bool],
        fingerprint: Callable[[], str] | None = None,
        inbound_marker: Callable[[], str | None] | None = None,
        compact_fingerprint: Callable[[], str | None] | None = None,
        snapshot: LaneRetrySnapshot | None = None,
    ) -> bool:
        with self._lock:
            row = self._failures.get((owner, thread_id))
            if snapshot is not None and snapshot.get(thread_id) is not row:
                return False  # 规划中换代，本拍不提交；旧行也不能推进新基线。
        if row is None:
            return True
        if row.compact_capacity_failures:
            current = _read_fingerprint(compact_fingerprint)
            if current is not None and current != row.compact_fingerprint:
                with self._lock:
                    if self._failures.get((owner, thread_id)) is not row:
                        return False
                    self._discard_locked((owner, thread_id))
                _log_lane_event('compact_capacity_resumed', (owner, thread_id), {'reason_code': 'COMPACT_INPUT_CHANGED'})
                return True
            if row.waiting_for_compact_change:
                return False
        if row.waiting_for_user_input:
            current = _read_fingerprint(inbound_marker)
            if current is None:
                return False
            with self._lock:
                if self._failures.get((owner, thread_id)) is not row:
                    return False
                if row.inbound_marker is None:
                    self._failures[(owner, thread_id)] = replace(row, inbound_marker=current)
                    return False
                if current == row.inbound_marker:
                    return False
                self._discard_locked((owner, thread_id))
            return True
        if row.waiting_for_environment:
            return self._environment_ready((owner, thread_id), row, fingerprint)
        if time.monotonic() < row.retry_at:
            return False
        return not row.waiting_for_model or model_ready()

    # LLM: 指纹在锁外读取，读不到按未知处理（见 _read_fingerprint）；锁内只在记录仍是同一条时推进：第一次检查记下基线；
    #   指纹变了删除暂停、打恢复日志并放行（之后再失败从 60 秒重新计）；到探测时刻放行但保留记录，探测再失败由 failed
    #   翻倍，成功由 succeeded 清除。记录期间被别处改掉时本轮不放行，交给下一次规划重新判断。
    # 函数用途: 判断一条因环境故障暂停的车道现在能不能放行。
    def _environment_ready(
        self,
        key: tuple[str, str],
        row: _LaneFailure,
        fingerprint: Callable[[], str] | None,
    ) -> bool:
        current = _read_fingerprint(fingerprint)
        with self._lock:
            if self._failures.get(key) is not row:
                return False
            changed = current is not None and row.fingerprint is not None and current != row.fingerprint
            if changed:
                self._discard_locked(key)
            if current is not None and row.fingerprint is None:
                self._failures[key] = replace(row, fingerprint=current)
        if changed:
            _log_lane_event("lane_environment_resumed", key, {"reason": "model_fingerprint_changed"})
            return True
        return time.monotonic() >= row.retry_at

    # LLM: 成功只清除精确车道，不影响其它线程的冷却或持久唤醒；清掉的是环境暂停时（只可能是探测那次成功）打一行恢复日志。
    # 函数用途: 后台工作片成功返回后去掉旧失败标记。
    def succeeded(self, owner: str, thread_id: str) -> None:
        with self._lock:
            row = self._discard_locked((owner, thread_id))
        if row is not None and row.waiting_for_environment:
            _log_lane_event("lane_environment_resumed", (owner, thread_id), {"reason": "probe_succeeded"})
        if row is not None and row.waiting_for_storage:
            _log_lane_event("storage_resumed", (owner, thread_id), {"wait_count": row.wait_count})

    # LLM: 只补偿当前 owner 的候选数量，避免被跳过的旧会话遮住健康会话。
    # 函数用途: 给调度规划提供冷却条目数，不泄露错误或配置内容。
    def count(self, owner: str) -> int:
        with self._lock:
            return len(self._owner_threads.get(owner, ()))

    def cooling(self, owner: str) -> frozenset[str]:
        """仅供查询普通计时冷却；规划不能把所有其它失败当作已就绪。"""
        now = time.monotonic()
        return frozenset(
            thread for thread, row in self.snapshot(owner).items()
            if now < row.retry_at and not (row.waiting_for_model or row.waiting_for_environment
                                          or row.waiting_for_storage or row.waiting_for_user_input)
            and (row.scheduler_store_since is None or row.scheduler_store_exhausted)
        )

    def _discard_locked(self, key):
        row = self._failures.pop(key, None)
        if row is not None:
            owner, thread = key
            self._owner_threads[owner].remove(thread)
            if not self._owner_threads[owner]:
                del self._owner_threads[owner]
        return row

    def _discard_owner_locked(self, owner):
        for thread in self._owner_threads.pop(owner, ()):
            del self._failures[owner, thread]

    def discard_owner(self, owner):
        with self._lock:
            self._discard_owner_locked(owner)

    # 摘除只访问退场者的失败车道；主表与反查必须在同一个临界区清空。
    def discard_owners(self, owners: Iterable[str]) -> None:
        with self._lock:
            for owner in owners:
                self._discard_owner_locked(owner)

    def has_failures(self) -> bool:
        with self._lock:
            return bool(self._failures)


def is_scheduler_store_contention(exc: Exception) -> bool:
    """只采信调度器本身的结构化错误，不沿隐式上下文或穿过其它异常找可重试原因。"""
    if not isinstance(exc, (SchedulerRepositoryError, SchedulerDueIndexError)):
        return False
    if is_provider_environment_fault(exc) or is_provider_quota_failure(exc):
        return False
    cause = exc
    for _ in range(8):  # 允许到期索引重复包装，防循环；首条投影读原因决定，不向内猜测。
        details = getattr(cause, "details", {})
        if (getattr(cause, "effect_outcome", "not_started") != "not_started"
                or not isinstance(details, Mapping) or details.get("effect_outcome", "not_started") != "not_started"):
            return False
        if isinstance(cause, SchedulerRepositoryError):
            return cause is exc and (isinstance(cause, SchedulerStoreBusyError)
                                     or cause.error_code == "SCHEDULER_STORE_BUSY")
        if not isinstance(cause, SchedulerDueIndexError):
            return False
        cause = cause.__cause__
        if isinstance(cause, ProjectionReadUnavailableError):
            # 操作名和结果分别验证；query 本身不证明尚未开始。
            if (cause.retryable is not True or cause.effect_scope != "projection_read"
                    or cause.effect_outcome != "not_started" or cause.operation not in ("open", "query")
                    or cause.reason not in ("projection_generation_changed", "projection_read_deadline", "sqlite_read_busy")):
                return False
            code = cause.sqlite_errorcode
            return code is None or (type(code) is int and code >= 0
                                    and code & 0xff in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))
    return False


def _plain_interval(delay: float, count: int) -> float:
    return min(LANE_ENVIRONMENT_PROBE_MAX_SECONDS, max(0.0, delay) * 2.0 ** min(count - 1, 5))


def _store_retry(previous: _LaneFailure | None, now: float, delay: float) -> _LaneFailure:
    since = previous.scheduler_store_since if previous is not None else None
    if since is None:
        since, count = now, 1
    elif now - since >= _STORE_SHORT_RETRY_WINDOW_SECONDS:
        # 保留这段连续拥堵的起点，直到成功或遇到另一类错误，避免反复进入快重试。
        count = previous.wait_count + 1 if previous.scheduler_store_exhausted else 1
        return _LaneFailure(now + _plain_interval(delay, count), False, wait_count=count,
                            scheduler_store_since=since, scheduler_store_exhausted=True)
    else:
        count = previous.wait_count + 1
    ceiling = min(_STORE_SHORT_RETRY_MAX_SECONDS, 0.625 * 2 ** min(count - 1, 4))
    interval = random.uniform(0.8 * ceiling, ceiling)
    return _LaneFailure(now + interval, False, wait_count=count, scheduler_store_since=since)


# 压缩包装的额度错误仍由原环境探测/模型指纹恢复，不能强制等待新消息。
# 函数用途: 判断这次失败照常要停下来等用户说话。
def _waits_for_user(exc: Exception) -> bool:
    return (
        isinstance(exc, (RuntimeRecoveryRequiredError, ConversationCompactError))
        and not isinstance(exc, BackgroundCompactPreflightDeferred)
        and not is_provider_quota_failure(exc)
        and not is_compact_transient_provider_failure(exc)
    )


# LLM: 调用方持锁；只按异常类型和结构化状态码分类，顺序见 BackgroundLaneRetry.failed。额度用完（3a 2026-09-29 裁定）在这里
#   显式并入环境暂停：重试同一额度不会恢复，换模型或额度重置后由指纹或探测放行；is_provider_environment_fault 本身不含额度
#   （毒丸也用它，额度在毒丸那边按瞬时类不计数）。额度用完只读会话层唯一判定 compact_guard.is_provider_quota_failure，
#   大线程压缩调用撞额度的包装也算。持久策略失败账排除同一组（background_claim._counts_as_policy_failure）。
#   环境暂停紧接上一轮环境暂停才翻倍，否则从 60 秒起；普通失败从调用方 delay 起连续翻倍，
#   封顶 LANE_ENVIRONMENT_PROBE_MAX_SECONDS；切换条件类型后重新起步，不读异常正文。
# 函数用途: 根据上一条记录和本次异常算出这条车道新的失败记录。
def _next_failure(
    previous: _LaneFailure | None,
    exc: Exception,
    delay: float,
    *,
    headless: bool = False,
    may_wait_for_user: bool = True,
) -> _LaneFailure:
    now = time.monotonic()
    # 档案停用只等配置恢复，自动后台车道也不消耗连续失败次数。
    if is_disabled_model_profile(exc):
        return _LaneFailure(0.0, True)
    # 资源等待不消耗无人会话的业务失败次数，也不能使下一次业务失败直接封顶。
    if is_scheduler_store_contention(exc):
        return _store_retry(previous, now, delay)
    if previous is not None and previous.scheduler_store_since is not None:
        previous = None
    if isinstance(exc, BackgroundCompactPreflightDeferred) and exc.code == 'COMPACT_CIRCUIT_OPEN':
        remaining = exc.retry_after_seconds
        if type(remaining) in (int, float) and math.isfinite(remaining) and remaining >= 0:
            return _LaneFailure(now + remaining, False,
                wait_count=(previous.wait_count + 1 if previous else 1))
    if headless and not isinstance(exc, BackgroundCompactPreflightDeferred):
        attempt = (previous.wait_count + 1) if previous is not None else 1
        if attempt >= _MAX_HEADLESS_CONSECUTIVE_RETRY_COUNT:
            return _LaneFailure(0.0, False, waiting_for_user_input=True, wait_count=attempt)
        if isinstance(exc, OwnerQuotaUnavailable):
            interval = min(30.0, 2.0 ** min(attempt - 1, 5))
            return _LaneFailure(now + interval, False, waiting_for_storage=True, wait_count=attempt)
        if isinstance(exc, ModelNotConfiguredError):
            return _LaneFailure(0.0, True, wait_count=attempt)
        if not (is_provider_environment_fault(exc) or is_provider_quota_failure(exc)):
            interval = _plain_interval(delay, attempt)
            return _LaneFailure(now + interval, False, wait_count=attempt)
        interval = LANE_ENVIRONMENT_PROBE_BASE_SECONDS
        if previous is not None and previous.waiting_for_environment:
            interval = min(previous.probe_interval * 2, LANE_ENVIRONMENT_PROBE_MAX_SECONDS)
        return _LaneFailure(now + interval, False, waiting_for_environment=True, probe_interval=interval, wait_count=attempt)

    if may_wait_for_user and _waits_for_user(exc):
        return _LaneFailure(0.0, False, waiting_for_user_input=True)
    if isinstance(exc, OwnerQuotaUnavailable):
        count = previous.wait_count + 1 if previous is not None and previous.waiting_for_storage else 1
        interval = min(30.0, 2.0 ** min(count - 1, 5))
        return _LaneFailure(now + interval, False, waiting_for_storage=True, wait_count=count)
    # 尚未选模型等用户配置；删除等其它档案错误仍按普通冷却处理。
    if isinstance(exc, ModelNotConfiguredError):
        return _LaneFailure(0.0, True)
    if not (is_provider_environment_fault(exc) or is_provider_quota_failure(exc)):
        plain = previous is not None and not (previous.waiting_for_model or previous.waiting_for_environment
                                              or previous.waiting_for_storage or previous.waiting_for_user_input)
        count = previous.wait_count + 1 if plain else 1
        interval = _plain_interval(delay, count)
        return _LaneFailure(now + interval, False, wait_count=count)
    interval = LANE_ENVIRONMENT_PROBE_BASE_SECONDS
    if previous is not None and previous.waiting_for_environment:
        interval = min(previous.probe_interval * 2, LANE_ENVIRONMENT_PROBE_MAX_SECONDS)
    return _LaneFailure(now + interval, False, waiting_for_environment=True, probe_interval=interval)


# LLM: 指纹只是"提前放行"的信号：没有读取入口或读取抛任何 Exception（OSError、DataCorruptionError、ModelProfileError 等）都当
#   未知，只按探测时刻放行，暂停和翻倍保持（9a 复审）；否则异常会经 Gateway 记成新失败，把环境暂停冲成普通冷却或等模型配置、
#   翻倍从头算。真实问题会在探测那次真实尝试里按原异常暴露。BaseException 不吞。
# 函数用途: 读取会话模型指纹，读不到时返回 None。
def _read_fingerprint(fingerprint: Callable[[], str] | None) -> str | None:
    if fingerprint is None:
        return None
    try:
        return fingerprint()
    except Exception:
        return None


# LLM: 与供应退避日志同一形态（前缀 + 排序 JSON + flush）；只含 owner 标签、thread_id、原因、间隔、异常类名和状态码，
#   不含异常正文或配置。打印失败（典型是磁盘写满）只记 loop_health，不能改变车道状态或让调用方的循环线程退出。
# 函数用途: 打一行车道环境暂停或恢复日志。
def _log_lane_event(event: str, key: tuple[str, str], facts: dict[str, object]) -> None:
    try:
        body = json.dumps({"event": event, "owner": key[0], "thread_id": key[1], **facts}, ensure_ascii=False, sort_keys=True)
        print(f"[gateway-lane-retry] {body}", flush=True)
    except Exception as exc:
        loop_health.note_print_failure("gateway_lane_retry", exc)
