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
from functools import partial
from itertools import islice
from typing import TypeVar
from uuid import uuid4

from ..backends import provider_availability as availability
from ..backends.errors import (
    ModelNotConfiguredError,
    ProviderQueueTimeoutError,
    ProviderTimeoutError,
    is_provider_transient_error,
    is_provider_usage_limit_error,
    provider_error_http_status,
)
from ..common.json_io import read_json_object, write_private_json_file_atomic_unlocked
from ..settings.model_provider_schema import ModelProfileError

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
    else:
        kind = availability.failure_kind(exc)
        return "" if kind == "quota" else kind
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
    return _notice_route(config, profile)


def _notice_route(config, profile):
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
                 store=None, destination=None, agent=None):
        self._agent = agent
        self._pending_notices = set()
        self._provider_threads = OrderedDict()
        self._route_hints = OrderedDict()
        self._base = max(1.0, float(base_seconds))
        self._cap = max(self._base, float(max_seconds))
        self._streaks: OrderedDict[str, _Streak] = OrderedDict()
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

    # 规划和消费都先按原运行绑定核对。只发起异步探针，不拿会话 claim，不触碰原唤醒。
    def should_attempt(self, thread_id: str, now: float, *, task_id="", notify=None, scheduled_wake=None) -> bool:
        streak = self._streaks.get(str(thread_id))
        cooling = streak is not None and now < streak.retry_at
        # 只有真的可能被拦时才核对这条唤醒的调度账。脚本不探测模型、不记断供，也不替同会话解冻。
        if scheduled_wake is not None and (cooling or availability.outages_pending()):
            from ..scheduler.execution import pending_script_step

            service, signal = scheduled_wake
            if (signal.thread_id == thread_id and signal.root_task_id == task_id
                    and pending_script_step(self._agent, service, signal, now)):
                return True
        if cooling:
            return False
        outage = _thread_outage(self, thread_id, task_id, now)
        if not outage:
            if self._provider_threads:
                with self._guard:
                    self._provider_threads.pop(thread_id, None)
            return True
        key, route, row = outage
        self.provider_blocked(key, row, route, thread_id, task_id, notify)
        return False

    def provider_blocked(self, key, row, route, thread, task, notify):
        # 后台断线与探活只保留等待状态，不投递故障或恢复消息；明确的额度事件沿原路。
        if row.kind != "quota":
            notify = None
        with self._guard:
            prior = self._provider_threads.get(thread)
            self._provider_threads[thread] = (key, row.deadline if notify else None)
            self._provider_threads.move_to_end(thread)
            if len(self._provider_threads) > _SUPPLY_CHAT_LIMIT_COUNT:
                self._provider_threads.popitem(last=False)
            episode = self._episodes.get(route)
            if (not notify or not route or prior == (key, row.deadline) or route in self._pending_notices
                    or len(self._pending_notices) >= _SUPPLY_ROUTE_LIMIT_COUNT
                    or episode and any(chat.notice for chat in episode.chats.values())):
                return
            self._pending_notices.add(route)

        def send():
            try:
                active = availability.current(key)
                if active and active.kind == "quota" and active.since == row.since:
                    destination = self._destination(thread) if self._destination else thread
                    if destination:
                        self._record_outage(route, destination, thread, task, row.since, row.kind, row.delay,
                                            notify, immediate=True)
            except Exception as exc:
                _print_supply_event("provider_supply_record_failed", {"error_type": type(exc).__name__})
            finally:
                with self._guard:
                    self._pending_notices.discard(route)

        try:
            if not availability.submit_notice(send, _submit_provider_work):
                with self._guard:
                    self._pending_notices.discard(route)
                    self._provider_threads.pop(thread, None)
        except Exception as exc:
            with self._guard:
                self._pending_notices.discard(route)
                self._provider_threads.pop(thread, None)
            _print_supply_event("provider_supply_submit_failed", {"error_type": type(exc).__name__})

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
        hint = self._provider_threads.get(str(thread_id))
        window = availability.current(hint[0]) if hint else None
        return max(streak.retry_at if streak else 0.0, window.next_check if window else 0.0)

    # LLM: now 是失败时刻；保持原指数、封顶和日志字段，不能改成持久 policy 的失败计数。
    # 函数用途: 增加该会话的内存失败次数并推迟下次尝试，返回供日志使用的事实。
    def record_failure(
        self, thread_id: str, now: float, *, task_id: str = "", error_type: str = "", route_key: str = "",
        binding_key: str = "", notify: _Notify | None = None,
    ) -> dict[str, object]:
        key = str(thread_id)
        from ..backends.provider_backoff import PROVIDER_BACKOFF_MAX_KEYS_COUNT

        with self._guard:
            streak = self._streaks.setdefault(key, _Streak())
            self._streaks.move_to_end(key)
            if len(self._streaks) > PROVIDER_BACKOFF_MAX_KEYS_COUNT:
                self._streaks.popitem(last=False)
            streak.binding_key = binding_key
            streak.failures += 1
            streak.delay = min(streak.delay * 2, self._cap) if streak.delay else self._base
            streak.retry_at = now + streak.delay
        if notify and route_key:
            try:
                chat = self._destination(key) if self._destination else key
                self._record_outage(route_key, chat, key, task_id, now, error_type, streak.delay, notify)
            except Exception as exc:  # noqa: BLE001 - 不能因附加提醒打断原退避。
                _print_supply_event("provider_supply_record_failed", {"error_type": type(exc).__name__})
        return {
            "thread_id": key,
            "consecutive_failures": streak.failures,
            "retry_delay_seconds": streak.delay,
            "next_attempt_at": streak.retry_at,
        }

    def _record_outage(self, route, chat, thread, task, now, error_type, delay, notify, *, immediate=False):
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
            if not immediate and (episode.failures < _SUPPLY_NOTICE_FAILURE_COUNT
                                  or now - episode.first_failure_at < _SUPPLY_NOTICE_AFTER_SECONDS):
                self._save()
                return
            # notice 本身是已尝试标记，投递失败也持久保留。只有送达回执才允许发送恢复行。
            pending = []
            for destination, group in episode.chats.items():
                if group.notice is not None or immediate and destination != chat:
                    continue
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
                    # 没有有效收件人时未尝试投递，允许以后重新收集快照。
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
        with self._guard:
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
    delivery_only: bool = False,
    scheduled_wake=None,
) -> _Report | None:
    if not delivery_only and not backoff.should_attempt(
        thread_id, now, task_id=task_id, notify=notify, scheduled_wake=scheduled_wake,
    ):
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

    from ..backends.retry_diagnostics import trace_attempt

    started = time.monotonic()
    try:
        with collect_background_samples(observe), trace_attempt() as trace:
            try:
                report = run()
            finally:
                for route, episode in accepted.items():
                    backoff.recover_route(route, notify, episode)
    except Exception as exc:
        # 回合内短重试可能持续数分钟；按失败时刻起算，避免沿用 tick 起点导致冷却已过期。
        failed_at = now + (time.monotonic() - started)
        if not _absorb_provider_supply_failure(backoff, thread_id, failed_at, exc, task_id, notify, trace=trace):
            raise
        return None
    if report is not None:
        # 报告只结算该线程的调度冷却；不证明有任何模型响应。
        _clear_supply_cooldown(backoff, thread_id)
    return report


# LLM: 只对已核实的模型连接合并冷却；未绑定的额度错误、配置和程序异常保留原分路。
# 函数用途: 为临时供应失败登记内存退避并打印结构化日志，返回是否已处理该异常。
def _absorb_provider_supply_failure(
    backoff: ProviderSupplyBackoff, thread_id: str, now: float, exc: BaseException,
    task_id: str, notify: _Notify | None, *, trace=None,
) -> bool:
    from ..backends.retry_diagnostics import retry_facts
    from .compact_guard import is_provider_quota_failure

    route = getattr(exc, "_retry_route", trace.route if trace else ("-", "-"))
    key_hash = getattr(exc, "_retry_key_hash", trace.key_hash if trace else None)
    key = getattr(exc, "supply_provider_key", "")
    kind = "quota" if key and is_provider_quota_failure(exc) else _outage_kind(exc)
    if key and kind:
        row, changed = availability.record_failure_transition(key, kind, exc, now)
        backoff.provider_blocked(key, row, exc.supply_route_key, thread_id, task_id, notify)
        if changed:
            _print_supply_event("provider_route_backoff", retry_facts(
                route, exc, 1, max(0.0, row.next_check - now), key_hash=key_hash,
            ))
        return True
    if not kind and not is_provider_transient_error(exc):
        return False
    payload = backoff.record_failure(thread_id, now, task_id=task_id, error_type=kind,
                                     notify=notify if kind and getattr(exc, "supply_route_key", "") else None,
                                     binding_key=getattr(exc, "supply_binding_key", ""),
                                     route_key=getattr(exc, "supply_route_key", ""))
    payload.update(retry_facts(route, exc, payload["consecutive_failures"], payload["retry_delay_seconds"],
                               key_hash=key_hash))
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


def _thread_choice(agent, thread_id, task_id):
    from types import SimpleNamespace

    from ..scheduler.execution import execution_run
    from ..scheduler.execution_policy import normalize_execution
    from ..settings.thread_model_selection import _require_owner

    run = None
    if str(task_id or "").startswith("srun_"):
        run = execution_run(agent, SimpleNamespace(thread_id=thread_id, task_id=task_id))
    origin = (run.get("origin_thread_id") or thread_id) if run else thread_id
    thread = agent.conversation_store.threads.load(origin)
    if thread is None:
        return None
    _require_owner(agent, thread)
    profile = thread.model_profile_id
    if run:
        policy = normalize_execution(run.get("execution"), allow_legacy_cwd=True)
        if policy["model_policy"] == "fixed":
            profile = policy["profile_id"]
    return profile, bool(run)


def _thread_config(agent, choice):
    from ..settings.model_profiles import selected_model_config

    if choice is None:
        return None
    profile, scheduled = choice
    if scheduled:
        try:
            return selected_model_config(agent, profile_id=profile)
        except (ModelProfileError, ModelNotConfiguredError):
            # Same authorized default fallback as scheduler.execution._scheduled_dependencies.
            return selected_model_config(agent)
    return selected_model_config(agent, profile_id=profile or None)


def _submit_provider_work(callback):
    from contextvars import copy_context

    from ..concurrency.work_item_pool import MODEL_CALL_POOL
    from .background_shutdown import start_background_model_work_item

    start_background_model_work_item(MODEL_CALL_POOL.prepare(callback, context=copy_context()))


def _probe(agent, resolve, key):
    from .auxiliary_model_call import probe_background_provider

    return probe_background_provider(agent, resolve, key)


def _quota_probe(agent, resolve, key):
    from ..backends.gateway_helpers import quota_available
    from ..backends.provider_headers import provider_runtime_scope
    from ..llm_scale.hot_path import global_llm_admission_slot
    from ..settings.model_scope import provider_availability_key
    from .background_shutdown import check_background_admission, check_maintenance_admission

    check_background_admission()
    check_maintenance_admission()
    with provider_runtime_scope(agent, None), global_llm_admission_slot(wait_timeout=1):
        config = resolve()
        if not key or provider_availability_key(agent, config) != key:
            return None
        if quota_available(config) is not True:
            return False
        return provider_availability_key(agent, resolve()) == key


def _check_route(agent, resolve, key, now):
    return availability.check(key, now, partial(_probe, agent, resolve, key), _submit_provider_work,
                              quota_probe=partial(_quota_probe, agent, resolve, key))


@contextmanager
def idle_compact_supply(agent, thread_id, now):
    """闲置维护没有调度器唤醒，借同一模型故障窗口，不占用会话或投递通知。"""
    from ..settings.model_scope import provider_availability_key

    def resolve():
        return _thread_config(agent, _thread_choice(agent, thread_id, ""))

    key = provider_availability_key(agent, getattr(agent, "config", None))
    if key and availability.outages_pending() and _check_route(agent, resolve, key, now):
        yield False
        return
    started = time.monotonic()
    with availability.one_attempt(key):
        try:
            yield True
        except Exception as exc:
            if key and (kind := _outage_kind(exc)):
                availability.record_failure(key, kind, exc, now + (time.monotonic() - started))
            raise


def _thread_outage(backoff, thread_id, task_id, now):
    agent = backoff._agent
    if not availability.outages_pending() or agent is None:
        return None
    from ..settings.model_profiles import model_catalog_generation
    from ..settings.model_scope import provider_availability_key

    def resolve():
        return _thread_config(agent, _thread_choice(agent, thread_id, task_id))

    try:
        # Hints contain digests only. Read the canonical choice every visit. A catalog change
        # invalidates the hint; probes always resolve permissions again, never from this cache.
        choice = _thread_choice(agent, thread_id, task_id)
        slot = (choice, model_catalog_generation(agent.home_paths))
        with backoff._guard:
            hints = backoff._route_hints
            hint = hints.get(slot)
        if not hint:
            config = _thread_config(agent, choice)
            key = provider_availability_key(agent, config)
            if not key:
                return None
            profile = config.config_sources["model_name"]["profile_id"]
            hint = (key, _notice_route(config, profile))
            if not config.model_auth_ref and not config.api_key_env:
                with backoff._guard:
                    hints[slot] = hint
                    if len(hints) > _SUPPLY_ROUTE_LIMIT_COUNT:
                        hints.popitem(last=False)
    except (ModelNotConfiguredError, ModelProfileError, OSError, ValueError, AttributeError):
        return None  # Let the existing admission and configuration error paths adjudicate.
    key, route = hint
    row = _check_route(agent, resolve, key, now)
    return (key, route, row) if row else None


def foreground_outage(agent):
    # A user's new input always tries the route itself; only a quota reset still ahead holds it.
    from ..settings.model_scope import provider_availability_key

    if not availability.outages_pending():
        return None
    now = time.time()
    config = agent.config
    key = provider_availability_key(agent, config)
    row = availability.user_input(key, now)
    if row is None or row.probing or now < row.recheck_at:
        return row

    from ..backends.provider_quota_status import status_origin
    from ..settings.model_profiles import selected_model_config

    if not status_origin(config):
        return row
    profile = config.config_sources["model_name"]["profile_id"]
    resolve = partial(selected_model_config, agent, profile_id=profile)
    # No retained request, direct user input or replay in the probe. An overdue
    # reader checks at most once; any concurrent reader still sees the window.
    availability.check(key, now, None, lambda run: run(), quota_probe=partial(_quota_probe, agent, resolve, key))
    return availability.current(key)


def curator_available(agent, *, now=None):
    from ..settings.model_scope import provider_availability_key

    if not availability.outages_pending():
        return True
    from ..settings.curator_profile import curator_model_config, effective_auxiliary_model_profile

    def resolve():
        return curator_model_config(agent, effective_auxiliary_model_profile(agent.config))

    try:
        key = provider_availability_key(agent, resolve())
    except (ModelNotConfiguredError, ModelProfileError, OSError, ValueError, AttributeError):
        return True
    if not key:
        return True
    observed = time.time() if now is None else now.timestamp()
    return _check_route(agent, resolve, key, observed) is None
