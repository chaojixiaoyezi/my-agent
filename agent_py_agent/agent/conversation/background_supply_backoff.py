"""线程冷却与按 owner、模型路线隔离的断供事件。冷却不影响持久唤醒。"""
from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from itertools import islice
from typing import TypeVar
from uuid import uuid4

from ..backends.errors import (
    ProviderQueueTimeoutError,
    ProviderTimeoutError,
    is_provider_transient_error,
    is_provider_usage_limit_error,
    provider_error_http_status,
)
from ..common.json_io import read_json_object, write_private_json_file_atomic_unlocked

_Report = TypeVar("_Report")
QUOTA_NOTICE_REPORT_REASON = "provider_quota_exhausted"
# 提醒前同一线路至少连续遇到多少次临时供应故障。
_SUPPLY_NOTICE_FAILURE_COUNT = 6
# 从本轮首次失败起，达到连续失败次数且满半小时才提醒。
_SUPPLY_NOTICE_AFTER_SECONDS = 30 * 60
# 每位用户按最近失败顺序保留的模型线路数。
_SUPPLY_ROUTE_LIMIT_COUNT = 32
# 单条线路保留的最近受影响聊天数。
_SUPPLY_CHAT_LIMIT_COUNT = 64
# 单个聊天在提醒快照中保留的任务数。
_SUPPLY_CHAT_MAX_MEMBERS = 64


_ACCEPTED_ROUTES: ContextVar[object | None] = ContextVar("background_accepted_routes", default=None)


@contextmanager
def collect_background_samples(observe):
    """只接收本次后台消费中被主模型循环实际接受的响应。"""
    token = _ACCEPTED_ROUTES.set(observe)
    try:
        yield
    finally:
        _ACCEPTED_ROUTES.reset(token)


def observe_background_sample(agent):
    observe = _ACCEPTED_ROUTES.get()
    if observe is not None:
        observe(agent)


def _outage_kind(exc):
    from .compact_guard import ConversationCompactError, is_compact_transient_provider_failure

    compact = isinstance(exc, ConversationCompactError)
    if compact:
        if not is_compact_transient_provider_failure(exc):
            return ""
    elif not (is_provider_transient_error(exc) or isinstance(exc, ProviderTimeoutError)):
        return ""
    pending, seen = [exc], set()
    timeout = False
    while pending and len(seen) < 6:
        current = pending.pop(0)
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if (is_provider_usage_limit_error(current) or isinstance(current, ProviderQueueTimeoutError)
                or provider_error_http_status(current) in {409, 429}
                or getattr(current, "provider_retry_eligible", True) is False
                or getattr(current, "error_code", "") in {"PROVIDER_RATE_LIMITED", "COMPACT_PROVIDER_RATE_LIMITED"}):
            return ""
        timeout |= (isinstance(current, (ProviderTimeoutError, TimeoutError))
                    or getattr(current, "error_code", "") in {"PROVIDER_TIMEOUT", "COMPACT_PROVIDER_TIMEOUT"})
        if compact:
            pending.extend((current.__cause__, current.__context__))
    return "timeout" if timeout else "unavailable"


def is_supply_outage(exc):
    return bool(_outage_kind(exc))


def supply_route_key(agent):
    # 持久路线不含线程版本、进程盐、请求头或认证字段。不同线程选择同一档案时共享故障。
    from ..settings.model_scope import current_model_selection

    config = getattr(agent, "config", None)
    if config is None:
        return ""
    selection = current_model_selection(agent)
    profile = selection.resolved_profile_id if selection else "default"
    identity = [profile, *(getattr(config, key, "") for key in ("model_backend", "model_name", "api_base"))]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def supply_binding_key(agent):
    # 前台快速切换仍须匹配原会话的精确、进程内绑定。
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
    from ..settings.shared_model_catalog import shared_profile_key

    # 只比较已授权行的线路身份；实际选模保留目录给出的原编号和默认优先级。
    def identity(key):
        if view.get("can_share"):
            return shared_profile_key(key) or key
        return (view.get("initial_profile") or key) if key == "default" else key

    seen = {identity(current)}
    result = []
    for row in sorted(view["profiles"], key=lambda row: row["id"] != view.get("default_selected")):
        if row.get("available") and (key := identity(row["id"])) not in seen:
            result.append(row)
            seen.add(key)
    return result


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
    chat: str = ""
    members: tuple[tuple[str, str], ...] = ()
    members_truncated: bool = False

    @property
    def recovered(self) -> bool:
        return bool(self.recovered_label)


class SupplyNoticeUnroutable(Exception):
    """原聊天已没有可用快照成员；下次失败时重新收集，不改变收件人。"""


# 仅送达后返回公开任务名；恢复时原运行可能已经结案，不能重新猜名字。
_Notify = Callable[[SupplyNotice], str]


@dataclass
class _Streak:
    binding_key: str = ""
    failures: int = 0
    delay: float = 0.0
    retry_at: float = 0.0


@dataclass
class _Chat:
    members: list[tuple[str, str]] = field(default_factory=list)
    notice: SupplyNotice | None = None
    label: str = ""
    truncated: bool = False


@dataclass
class _Episode:
    first_failure_at: float
    outage_id: str = field(default_factory=lambda: uuid4().hex)
    failures: int = 0
    chats: OrderedDict[str, _Chat] = field(default_factory=OrderedDict)


def _recent_keys(rows, limit):
    return reversed(tuple(islice(reversed(rows), limit)))


def _make_room(rows, limit, pinned):
    # 在途提醒必须保留到回执结算；淘汰不是模型恢复。
    if len(rows) < limit:
        return True
    victim = next((key for key in rows if not pinned(key)), None)
    if victim is None:
        return False
    del rows[victim]
    return True


def _restore_episode(row):
    episode = _Episode(row["first_failure_at"], row["outage_id"], row["failures"])
    trimmed = len(row["chats"]) > _SUPPLY_CHAT_LIMIT_COUNT
    for key in _recent_keys(row["chats"], _SUPPLY_CHAT_LIMIT_COUNT):
        group = row["chats"][key]
        members = [tuple(member) for member in group["members"][:_SUPPLY_CHAT_MAX_MEMBERS]]
        oversized = len(group["members"]) > len(members)
        trimmed |= oversized
        truncated = oversized or group.get("truncated", False)
        notice = group["notice"]
        if notice:
            notice = SupplyNotice(**notice, members=tuple(members), members_truncated=truncated)
        episode.chats[key] = _Chat(members, notice, group["label"], truncated)
    return episode, trimmed


class ProviderSupplyBackoff:
    def __init__(self, *, base_seconds: float = 30.0, max_seconds: float = 900.0,
                 store=None, destination=None):
        self._base = max(1.0, float(base_seconds))
        self._cap = max(self._base, float(max_seconds))
        self._streaks: dict[str, _Streak] = {}
        self._episodes: OrderedDict[str, _Episode] = OrderedDict()
        self._store = store
        self._destination = destination
        self._sending = {}
        # 单 Gateway 内复用 owner 现有同步域。绝不跨路由查询或投递持有。
        self._guard = getattr(getattr(store, "goal_clock", None), "lock", nullcontext())

        self._path = getattr(getattr(store, "storage", None), "supply_episodes_path", None)
        if self._path:
            with self._guard:
                rows = read_json_object(self._path)
                trimmed = len(rows) > _SUPPLY_ROUTE_LIMIT_COUNT
                for route in _recent_keys(rows, _SUPPLY_ROUTE_LIMIT_COUNT):
                    try:
                        self._episodes[route], changed = _restore_episode(rows[route])
                        trimmed |= changed
                    except (KeyError, TypeError, ValueError, AttributeError):
                        _print_supply_event("provider_supply_restore_failed", {"error_type": "invalid_episode"})
                if trimmed:
                    self._save()

    def _save(self):
        # 单 Gateway 的 owner 内串行原子替换；不写入进程内绑定、异常正文或渠道地址。
        if not self._path:
            return
        payload = {}
        for key, episode in self._episodes.items():
            row = asdict(episode)
            for group in row["chats"].values():
                if group["notice"]:
                    del group["notice"]["members"], group["notice"]["members_truncated"]
            payload[key] = row
        try:
            # 保持最近使用顺序，重启后不按摘要字母序淘汰。
            write_private_json_file_atomic_unlocked(self._path, payload, sort_keys=False)
        except OSError as exc:
            _print_supply_event("provider_supply_save_failed", {"error_type": type(exc).__name__})

    # LLM: 只读本实例的 deadline；恰好到期即可尝试，就绪扫描与实际消费使用同一判据。
    # 函数用途: 判断某会话是否已结束供应冷却，不读取时钟、不领取或消费任务。
    def should_attempt(self, thread_id: str, now: float) -> bool:
        return now >= self.next_attempt_at(thread_id)

    def active_outage_since(self, thread_id, agent, now):
        streak = self._streaks.get(thread_id)
        if streak is None or now >= streak.retry_at:
            return 0.0
        key = streak.binding_key
        if not key or key != supply_binding_key(agent):
            return 0.0
        episode = self._episodes.get(supply_route_key(agent))
        return episode.first_failure_at if episode else 0.0

    def next_attempt_at(self, thread_id: str) -> float:
        streak = self._streaks.get(str(thread_id))
        return streak.retry_at if streak else 0.0

    # LLM: now 是失败时刻；保持原指数、封顶和日志字段，不能改成持久 policy 的失败计数。
    # 函数用途: 增加该会话的内存失败次数并推迟下次尝试，返回供日志使用的事实。
    def record_failure(
        self, thread_id: str, now: float, *, task_id: str = "", error_type: str = "", route_key: str = "",
        binding_key: str = "", notify: _Notify | None = None,
    ) -> dict[str, object]:
        key = str(thread_id)
        streak = self._streaks.setdefault(key, _Streak())
        streak.binding_key = binding_key
        streak.failures += 1
        # 只翻倍上次等待，封顶后不再计算不断增长的 2**n（长期断供也不能溢出）。
        streak.delay = min(streak.delay * 2, self._cap) if streak.delay else self._base
        streak.retry_at = now + streak.delay
        if notify:
            try:
                chat = self._destination(key) if self._destination else key
                self._record_outage(route_key or key, chat, key, task_id, now, error_type, streak.delay, notify)
            except Exception as exc:  # noqa: BLE001 - 不能因附加提醒打断原退避。
                _print_supply_event("provider_supply_record_failed", {"error_type": type(exc).__name__})
        return {
            "thread_id": key,
            "consecutive_failures": streak.failures,
            "retry_delay_seconds": streak.delay,
            "next_attempt_at": streak.retry_at,
        }

    def _record_outage(self, route, chat, thread, task, now, error_type, delay, notify):
        with self._guard:
            episode = self._episodes.get(route)
            if episode is None:
                if len(self._episodes) >= _SUPPLY_ROUTE_LIMIT_COUNT:
                    sending = {key for key, _ in self._sending}
                    if not _make_room(self._episodes, _SUPPLY_ROUTE_LIMIT_COUNT,
                                      lambda key: self._episodes[key].outage_id in sending):
                        return
                self._episodes[route] = episode = _Episode(now)
            self._episodes.move_to_end(route)
            episode.first_failure_at = min(episode.first_failure_at, now)
            episode.failures += 1
            if chat and (chat in episode.chats or _make_room(
                    episode.chats, _SUPPLY_CHAT_LIMIT_COUNT, lambda key: (episode.outage_id, key) in self._sending)):
                group = episode.chats.setdefault(chat, _Chat())
                episode.chats.move_to_end(chat)
                member = (thread, task)
                if group.notice is None and member not in group.members:
                    if len(group.members) >= _SUPPLY_CHAT_MAX_MEMBERS:
                        group.truncated = True
                        group.members.pop(0)
                    group.members.append(member)
            if (episode.failures < _SUPPLY_NOTICE_FAILURE_COUNT
                    or now - episode.first_failure_at < _SUPPLY_NOTICE_AFTER_SECONDS):
                self._save()
                return
            # 先登记全部待发送的聊天，再离开同步域逐一送达。重试复用原幂等键及任务快照。
            pending = []
            for destination, group in episode.chats.items():
                if group.label:
                    continue
                if group.notice is None:
                    group.notice = SupplyNotice(*group.members[0], episode.first_failure_at, error_type, delay,
                                                episode.outage_id, chat=destination, members=tuple(group.members),
                                                members_truncated=group.truncated)
                claim = (episode.outage_id, destination)
                token = object()
                if self._sending.setdefault(claim, token) is token:
                    pending.append((claim, group))
            self._save()
        for claim, group in pending:
            with self._guard:
                if self._episodes.get(route) is not episode:
                    self._sending.pop(claim, None)
                    continue
            label = _send_notice(notify, group.notice)
            with self._guard:
                self._sending.pop(claim, None)
                recovered = self._episodes.get(route) is not episode
                if label is None:
                    # 只有原聊天已无有效成员才丢弃快照；普通投递失败仍重试原通知。
                    if not recovered:
                        episode.chats.pop(claim[1], None)
                        self._save()
                    continue
                group.label = label
                if label and not recovered:
                    self._save()
            if recovered and label:  # 模型成功与在途提醒交错时，恢复行紧跟原提醒。
                _send_notice(notify, replace(group.notice, recovered_label=label))

    def clear_cooldown(self, thread_id: str) -> int:
        streak = self._streaks.pop(str(thread_id), None)
        return streak.failures if streak else 0

    def recover_route(self, route_key, notify, expected=None):
        with self._guard:
            if expected is not None and self._episodes.get(route_key) is not expected:
                return
            episode = self._episodes.pop(route_key, None)
            if not episode:
                return
            self._save()
            notices = [replace(group.notice, recovered_label=group.label)
                       for group in episode.chats.values() if group.label]
        if notify:
            for notice in notices:
                _send_notice(notify, notice)

    def record_success(self, thread_id: str, *, notify: _Notify | None = None) -> int:
        self.recover_route(str(thread_id), notify)
        return self.clear_cooldown(thread_id)


def _send_notice(notify: _Notify, notice: SupplyNotice) -> str | None:
    try:
        if label := notify(notice):
            return label
        error = "not_delivered"
    except SupplyNoticeUnroutable:
        return None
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
    accepted = {}

    def observe(agent):
        # 冻结成功时已存在的事件，不能用较早的响应清掉稍后才开始的新一轮故障。
        if backoff._store is not None and getattr(agent, "conversation_store", None) is not backoff._store:
            return
        if backoff._episodes:
            route = supply_route_key(agent)
            if episode := backoff._episodes.get(route):
                accepted[route] = episode

    started = time.monotonic()
    try:
        with collect_background_samples(observe):
            try:
                report = run()
            finally:
                for route, episode in accepted.items():
                    backoff.recover_route(route, notify, episode)
    except Exception as exc:
        # 回合内短重试可能持续数分钟；按失败时刻起算，避免沿用 tick 起点导致冷却已过期。
        failed_at = now + (time.monotonic() - started)
        if not _absorb_provider_supply_failure(backoff, thread_id, failed_at, exc, task_id, notify):
            raise
        return None
    if report is not None:
        # 报告只结算该线程的调度冷却；不证明有任何模型响应。
        _clear_supply_cooldown(backoff, thread_id)
    return report


# LLM: 仅按结构化供应异常分路；额度耗尽、配置错误和程序异常交回原调度链，不解析错误文字。
# 函数用途: 为临时供应失败登记内存退避并打印结构化日志，返回是否已处理该异常。
def _absorb_provider_supply_failure(
    backoff: ProviderSupplyBackoff, thread_id: str, now: float, exc: BaseException,
    task_id: str, notify: _Notify | None,
) -> bool:
    kind = _outage_kind(exc)
    if not kind and not is_provider_transient_error(exc):
        return False
    payload = backoff.record_failure(thread_id, now, task_id=task_id, error_type=kind,
                                     notify=notify if kind and getattr(exc, "supply_route_key", "") else None,
                                     binding_key=getattr(exc, "supply_binding_key", ""),
                                     route_key=getattr(exc, "supply_route_key", ""))
    payload["error_type"] = exc.__class__.__name__
    _print_supply_event("provider_supply_backoff", payload)
    return True


# LLM: 非 None 报告清供应退避，不证明业务交付成功；只有此前确有失败时输出恢复事件。
# 函数用途: 清除当前会话的冷却记录，并按原次数打印一次恢复日志。
def _clear_supply_cooldown(backoff: ProviderSupplyBackoff, thread_id: str) -> None:
    failed_attempts = backoff.clear_cooldown(thread_id)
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
