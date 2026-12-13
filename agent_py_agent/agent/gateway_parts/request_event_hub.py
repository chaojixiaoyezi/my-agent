"""Bounded, metadata-only request notifications; no request-content I/O."""

from __future__ import annotations

import hashlib
import importlib
import math
import os
import re
import sys
import threading
import time
import weakref
from collections import OrderedDict, deque
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from ..common.fast_dataclass import fast_frozen, slot_setter

# 事件元数据里安全标识符、以及游标字段额外允许的版本化游标的完整匹配式。模块级预编译：模块级 re.fullmatch(str, ...)
#   每次都按 (type, pattern, flags) 元组键查 re 的共享缓存，3.14t 关闭 GIL 时 128 线程吞吐只剩 16 线程时的约 0.11 倍。
_SAFE_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]+")
# 请求事件中心分段存放会话订阅的锁数。
_SCOPE_LOCK_COUNT = 16
_SAFE_CURSOR_PATTERN = re.compile(r"[A-Za-z0-9_-]+|v1(?:[.:][A-Za-z0-9_-]+)+")


# LLM: Normalize numeric configuration without propagating conversion errors.
# 函数用途: 将配置转换为整数，转换失败时使用默认值。
def _integer(value: object, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


# LLM: Return finite, nonnegative seconds without introducing a timing policy.
# 函数用途: 清理等待时间，拒绝负数、无穷值和无效输入。
def _seconds(value: object) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) and result >= 0 else 0.0
    except Exception:
        return 0.0


# LLM: Accept exact strings containing tokens or explicitly versioned cursors.
#   The patterns are compiled once at import; fullmatch semantics equal re.fullmatch(pattern, value).
# 函数用途: 只允许安全标识符，以及游标字段使用的版本化游标格式。
def _safe_string(value: object, *, cursor: bool = False) -> bool:
    if type(value) is not str:
        return False
    return (_SAFE_CURSOR_PATTERN if cursor else _SAFE_TOKEN_PATTERN).fullmatch(value) is not None


# LLM: Copy only allowlisted scalar metadata; invoke input mapping code here.
#   Exact dict/mappingproxy inputs (every hub caller and RequestEvent replace) are Mappings by definition, so they
#   skip the ABC isinstance, which takes a weak reference to the type per call and convoys under GIL=0.
# 函数用途: 丢弃正文、路径和未知字段，只保留允许的标量元数据。
def _safe_ref(ref: object) -> dict[str, object]:
    result: dict[str, object] = {}
    ref_type = type(ref)
    if ref_type is not dict and ref_type is not MappingProxyType and not isinstance(ref, Mapping):
        return result
    for key in ("cursor", "offset", "version", "attempt_id", "kind", "notice_source"):
        try:
            value = ref.get(key)
        except Exception:
            continue
        if (
            type(value) in (bool, int)
            or (type(value) is float and math.isfinite(value))
            or _safe_string(value, cursor=key == "cursor")
        ):
            result[key] = value
    return result


# LLM: Canonicalize topics before locking; never retain caller-defined objects.
# 函数用途: 将主题转换为仅包含安全字符串的不可变元组。
def _topic_key(topic: object) -> tuple[str, ...] | None:
    parts = (topic,) if type(topic) is str else topic
    if type(parts) is not tuple or not parts:
        return None
    return parts if all(type(part) is str and part and part.isprintable() for part in parts) else None


# LLM: Lazily reuse worker polling, with configured/interpreter fallbacks.
# 函数用途: 为停止信号选择轮询间隔，不新增业务时间常量。
def _wait_quantum(fallback: float) -> float:
    try:
        name = f"{__package__}.request_worker" if __package__ else "request_worker"
        worker = importlib.import_module(name)
        quantum = _seconds(worker._WAIT_POLL_STEPS_SECONDS[0])
        if quantum > 0:
            return quantum
    except Exception:
        pass
    return fallback if fallback > 0 else sys.getswitchinterval()


# 本模块用到 weakref，转换前的 slots 兼容检查要求类保留 __weakref__ 槽位，所以加 weakref_slot=True（C3 A1）。
@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class RequestEvent:
    seq: int
    kind: str
    request_id: str
    ref: Mapping[str, object]

    # LLM: Freeze a sanitized copy; retain no reference to caller-owned mappings.
    # 函数用途: 为通知创建只读元数据副本，避免外部修改通知内容。
    def __post_init__(self) -> None:
        _set_ref(self, MappingProxyType(_safe_ref(self.ref)))


# RequestEvent.ref 的槽位写入函数（C3 A1）：__post_init__ 直接写槽位，不经 object.__setattr__ 做类型查找。
_set_ref = slot_setter(RequestEvent, "ref")


@fast_frozen
@dataclass(frozen=True, slots=True, weakref_slot=True)
class Gap:
    seq: int = 0
    reset_required: bool = True
    reason: str = "reset"


@dataclass(slots=True)
class _Topic:
    ring: deque[RequestEvent]
    last_seq: int = 0
    dropped_through: int = 0
    subscribers: tuple[weakref.ReferenceType[Subscription], ...] = ()
    reserved: bool = False


class Subscription:
    # LLM: Allocate an initially detached subscription; the hub attaches it.
    # 函数用途: 创建订阅状态和唤醒事件，随后由事件中心完成绑定。
    def __init__(self, hub: RequestEventHub, key: tuple[str, ...] | None) -> None:
        self._hub = hub
        self._key = key
        self._lock = hub._scope_lock(key)
        self._membership: weakref.ReferenceType[Subscription] | None = None
        self._state: _Topic | None = None
        self._cursor = 0
        self._gap: Gap | None = None
        self._closed = True
        self._event = threading.Event()

    # LLM: Expose the integration event; read() owns acknowledgement/clearing.
    # 函数用途: 提供传输层等待用的事件，调用方不应自行清除该事件。
    @property
    def event(self) -> threading.Event:
        return self._event

    # LLM: Atomically drain metadata or acknowledge a reset; never perform I/O.
    # 函数用途: 读取尚未消费的通知，历史缺失时返回需要重置的标记。
    def read(self) -> tuple[RequestEvent | Gap, ...]:
        with self._lock:
            state = self._state
            if self._gap is not None:
                gap, self._gap = self._gap, None
                if state is not None:
                    self._cursor = state.last_seq
                    gap = Gap(seq=state.last_seq, reason=gap.reason)
                self._event.clear()
                return (gap,)
            if self._closed or state is None:
                return ()
            if self._cursor < state.dropped_through:
                result = (Gap(seq=state.last_seq, reason="overflow"),)
            else:
                result = tuple(event for event in state.ring
                               if event.seq > self._cursor)
            self._cursor = state.last_seq
            self._event.clear()
            return result

    # LLM: Wait outside hub locks; stop checks and lazy imports are also unlocked.
    #   S5-2a：停止事件可订阅唤醒（subscribe_wake，如 WakeableEvent、宿主停机事件）时，等待期间把本订阅的唤醒事件挂到
    #   停止上，停止置位即唤醒、按整段剩余时间等待，不再每 20 ms 轮询一次；返回前退订。普通 threading.Event 仍按原
    #   轮询间隔复查停止。停止的唤醒只置位本订阅事件，循环顶部先判停止，因此仍返回 False。
    # 函数用途: 等待通知或超时，并在收到停止信号时及时退出。
    def wait(self, timeout: float | None, stop=None) -> bool:
        deadline = None if timeout is None else time.monotonic() + _seconds(timeout)
        subscribe = getattr(stop, "subscribe_wake", None) if stop is not None else None
        unsubscribe = subscribe(self._event.set) if callable(subscribe) else None
        try:
            quantum = (_wait_quantum(self._hub.fallback_poll_seconds)
                       if stop is not None and unsubscribe is None else None)
            while True:
                if stop is not None and stop.is_set():
                    return False
                with self._lock:
                    if self._closed and self._gap is None:
                        return False
                    if (self._gap is not None or self._event.is_set()
                            or (self._state is not None and self._cursor < self._state.last_seq)):
                        return True
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                interval = remaining
                if quantum is not None:
                    interval = quantum if remaining is None else min(quantum, remaining)
                self._event.wait(interval)
        finally:
            if unsubscribe is not None:
                unsubscribe()

    # LLM: Detach idempotently and wake waiters without invoking consumers.
    # 函数用途: 关闭订阅、释放主题名额，并唤醒正在等待的线程。
    def close(self) -> None:
        with self._lock:
            if self._state is not None:
                self._hub._detach(self._key, self._state, self._membership)
            self._state = None
            self._membership = None
            self._gap = None
            self._closed = True
        self._event.set()


class SignalView:
    # LLM: Retain one persistent subscription rather than subscribe per wait.
    # 函数用途: 持有长期订阅，为传输层提供合并后的唤醒信号。
    def __init__(self, subscription: Subscription) -> None:
        self._subscription = subscription

    # LLM: Consume a successful wake atomically through the subscription.
    # 函数用途: 等待并消费一次唤醒，避免历史通知导致持续空转。
    def wait(self, timeout: float | None, stop=None) -> bool:
        subscription = self._subscription
        with subscription._lock:
            detached = subscription._closed and subscription._gap is None
        if detached:
            (stop if stop is not None else threading.Event()).wait(timeout)
            return False
        if not self._subscription.wait(timeout, stop):
            return False
        self._subscription.read()
        return True

    # LLM: Wake transport waiters without publishing or calling consumer code.
    # 函数用途: 主动唤醒传输线程，供停止流程使用。
    def wake(self) -> None:
        self._subscription._event.set()

    # LLM: Release the underlying subscription idempotently.
    # 函数用途: 关闭信号视图并释放其订阅名额。
    def close(self) -> None:
        self._subscription.close()


class RequestEventHub:
    # LLM: Configure bounded in-memory storage; start no background threads.
    # 函数用途: 初始化有界事件中心，不创建后台线程或读取请求文件。
    def __init__(self, *, ring_events: int, topic_capacity: int,
                 subscribers_per_topic: int, idle_seconds: float,
                 fallback_poll_seconds: float = 0) -> None:
        self.ring_events = max(1, _integer(ring_events))
        self.topic_capacity = max(1, _integer(topic_capacity))
        self.subscribers_per_topic = max(1, _integer(subscribers_per_topic))
        self.idle_seconds = _seconds(idle_seconds)
        self.fallback_poll_seconds = _seconds(fallback_poll_seconds)
        self._lock = threading.RLock()
        self._scope_locks = tuple(threading.Lock() for _ in range(_SCOPE_LOCK_COUNT))
        self._topics: dict[tuple[str, ...], _Topic] = {}
        self._idle: OrderedDict[tuple[str, ...], float] = OrderedDict()
        self._owner_hints: dict[str, str] = {}
        self._queue_changes = {}
        self._queue_gap = False
        self._closed = False

    def take_queue_changes(self):
        """Independent, lossy heartbeat cursor; never attaches a dispatch subscriber."""
        with self._lock:
            changes, self._queue_changes = self._queue_changes, {}
            gap, self._queue_gap = self._queue_gap, False
        return changes, gap

    def _scope_lock(self, key: tuple[str, ...] | None):
        return self._scope_locks[hash(key) % len(self._scope_locks)]

    def _topic_locked(self, key: tuple[str, ...]) -> _Topic | None:
        """调用方先持 scope 锁，再短持目录锁。正在提交的主题脱离到期队列。"""
        state = self._topics.get(key)
        if state is not None:
            self._idle.pop(key, None)
            state.reserved = True
            return state
        if len(self._topics) >= self.topic_capacity:
            if not self._idle:
                return None
            oldest = next(iter(self._idle))
            if time.monotonic() - self._idle[oldest] < self.idle_seconds:
                return None
            self._idle.popitem(last=False)
            del self._topics[oldest]
        state = _Topic(deque(maxlen=self.ring_events), reserved=True)
        self._topics[key] = state
        return state

    def _idle_if_empty_locked(self, key, state) -> None:
        if not state.subscribers and not state.reserved and self._topics.get(key) is state:
            self._idle[key] = time.monotonic()
            self._idle.move_to_end(key)

    def _release_topic(self, key, state) -> None:
        with self._lock:
            state.reserved = False
            self._idle_if_empty_locked(key, state)

    def _detach(self, key, state, membership) -> None:
        with self._lock:
            while True:
                previous = state.subscribers
                remaining = tuple(item for item in previous if item is not membership)
                if state.subscribers is previous:
                    break
            if len(remaining) != len(previous):
                state.subscribers = remaining
                self._idle_if_empty_locked(key, state)

    def _attach(self, key, state, subscription) -> None:
        hub_ref = weakref.ref(self)

        def forgotten(membership):
            # GC 可打断另一个 scope，同步回调只能拿短目录锁。
            hub = hub_ref()
            if hub is not None:
                hub._detach(key, state, membership)

        membership = weakref.ref(subscription, forgotten)
        with self._lock:
            # 元组分配期间可能同步执行另一订阅的弱引用回调，不能写回旧快照。
            while True:
                previous = state.subscribers
                attached = (*previous, membership)
                if state.subscribers is previous:
                    state.subscribers = attached
                    break
        subscription._membership = membership

    # LLM: Sanitize before locking; append metadata and signal without callbacks/I/O.
    # 函数用途: 非阻塞地发布安全元数据；关闭、容量不足或输入无效时返回零。
    def publish(self, topic, kind, request_id, ref) -> int:
        try:
            key = _topic_key(topic)
            if key is None or not _safe_string(kind):
                return 0
            if request_id != "" and not _safe_string(request_id):
                return 0
            if type(request_id) is not str:
                return 0
            metadata = _safe_ref(ref)
            with self._scope_lock(key):
                with self._lock:
                    if (not self._closed and key[0] == "request" and request_id
                            and kind in ("written", "claimed", "released", "terminal")):
                        if len(self._queue_changes) < min(self.topic_capacity, 4096):
                            self._queue_changes[request_id] = None
                        else:
                            self._queue_gap = True
                    state = None if self._closed else self._topic_locked(key)
                    memberships = state.subscribers if state is not None else ()
                if state is None:
                    return 0
                try:
                    sequence = state.last_seq + 1
                    event = RequestEvent(sequence, kind, request_id, metadata)
                    if len(state.ring) == self.ring_events:
                        state.dropped_through = state.ring[0].seq
                    state.ring.append(event)
                    state.last_seq = sequence
                    wake = tuple(subscription._event for ref in memberships
                                 if (subscription := ref()) is not None)
                finally:
                    self._release_topic(key, state)
        except Exception:
            return 0
        _wake_events(wake)
        return sequence

    def subscribe(self, topic, after_seq: int | None = None, *, wake_event=None) -> Subscription:
        """附着有界订阅并校验游标；拒绝以原 Gap 回执通知。"""
        key = _topic_key(topic)
        valid_cursor = after_seq is None or (type(after_seq) is int and after_seq >= 0)
        subscription = Subscription(self, key)
        if type(wake_event) is threading.Event:
            subscription._event = wake_event
        with subscription._lock:
            with self._lock:
                reason = "closed" if self._closed else ""
                if not reason and (key is None or not valid_cursor):
                    reason = "invalid"
                fresh = key not in self._topics
                state = None if reason else self._topic_locked(key)
                memberships = state.subscribers if state is not None else ()
            if not reason and state is None:
                reason = "topic_capacity"
            if len(memberships) >= self.subscribers_per_topic:
                reason = "subscriber_capacity"
            if reason:
                subscription._gap = Gap(reason=reason)
                wake = True
            else:
                subscription._state = state
                subscription._closed = False
                subscription._cursor = state.last_seq if after_seq is None else after_seq
                cursor = subscription._cursor
                if cursor and (fresh or cursor > state.last_seq):
                    subscription._gap = Gap(seq=state.last_seq, reason="restarted")
                elif cursor < state.dropped_through:
                    subscription._gap = Gap(seq=state.last_seq, reason="overflow")
                wake = subscription._gap is not None or cursor < state.last_seq
                self._attach(key, state, subscription)
            if state is not None:
                self._release_topic(key, state)
        if wake:
            subscription._event.set()
        return subscription

    # LLM: T5A-04：只读查主题是否存在且有订阅者；不建主题、不动到期队列。读到的是瞬时值，调用方只拿它省掉无人等待的发布。
    # 函数用途: 返回主题当前是否有订阅者。
    def has_subscribers(self, topic) -> bool:
        key = _topic_key(topic)
        if key is None:
            return False
        with self._lock:
            state = self._topics.get(key)
            return not self._closed and state is not None and bool(state.subscribers)

    # LLM: Return a persistent, independently closeable subscription-backed view.
    # 函数用途: 为传输层创建可长期等待并主动唤醒的信号视图。
    def signal(self, topic) -> SignalView:
        return SignalView(self.subscribe(topic))

    # LLM: Close all subscriptions and release rings without callbacks or I/O.
    # 函数用途: 关闭事件中心并唤醒全部订阅，后续发布直接返回零。
    def close(self) -> None:
        with self._lock:
            self._closed = True
            topics = tuple(self._topics.items())
            self._topics.clear()
            self._idle.clear()
            self._owner_hints.clear()
        wake = []
        for key, state in topics:
            with self._scope_lock(key):
                with self._lock:
                    memberships, state.subscribers = state.subscribers, ()
                for membership in memberships:
                    if (subscription := membership()) is not None:
                        subscription._closed = True
                        subscription._state = None
                        subscription._membership = None
                        subscription._gap = None
                        wake.append(subscription._event)
        _wake_events(wake)


def _wake_events(events) -> None:
    for event in events:
        try:
            event.set()
        except Exception:
            # 通知是提示；已提交序号和其他订阅不能因单个唤醒失败而回滚。
            continue


# LLM: Build only when enabled; derive capacities exclusively from existing config.
# 函数用途: 根据已有配置创建事件中心，未启用环形缓冲时返回空值。
def hub_from_config(config) -> RequestEventHub | None:
    ring = _integer(getattr(config, "gateway_event_hub_ring_events", 0))
    if ring == 0:
        return None
    return RequestEventHub(
        ring_events=ring,
        # T5A-04：停泊通知长轮询每个 owner 订阅一个 ("notice", owner) 主题，停泊容量一并计入主题预算，
        #   不挤占请求与 owner 主题。
        topic_capacity=(
            _integer(getattr(config, "gateway_global_inflight_limit", 0))
            + 3 * _integer(getattr(config, "owner_agent_pool_max_agents", 0))
            + _integer(getattr(config, "gateway_http_max_outstanding_requests", 0))
        ),
        subscribers_per_topic=_integer(getattr(config, "gateway_user_inflight_limit", 0)),
        idle_seconds=getattr(config, "owner_agent_idle_seconds", 0),
        fallback_poll_seconds=getattr(config, "gateway_event_fallback_poll_seconds", 0),
    )


_registry: weakref.WeakValueDictionary[str, RequestEventHub] = weakref.WeakValueDictionary()
_registry_lock = threading.Lock()


# LLM: Compute lexical absolute keys outside registry locks; never resolve/stat.
# 函数用途: 从网关路径对象、根目录或分块文件路径推导词法绝对根目录。
def _root_key(paths_or_path) -> str | None:
    try:
        value = paths_or_path
        if not isinstance(value, (str, bytes, os.PathLike)):
            value = value.root
        path = Path(os.path.abspath(os.fspath(value)))
        if (
            path.name.endswith(".chunks.jsonl")
            and path.parent.name in ("processing", "done", "failed")
            and path.parent.parent.name == "requests"
        ):
            path = path.parent.parent.parent
        return str(path)
    except Exception:
        return None


# LLM: Register a weak hub reference after all path normalization is complete.
# 函数用途: 将网关根目录绑定到事件中心，不延长事件中心的存活时间。
def bind_hub(paths, hub: RequestEventHub) -> None:
    key = _root_key(paths)
    if key is not None:
        with _registry_lock:
            _registry[key] = hub


# LLM: Look up a hub using lexical keys without filesystem inspection.
# 函数用途: 按网关路径或分块路径查询已绑定的事件中心。
def hub_for_paths(paths_or_path) -> RequestEventHub | None:
    key = _root_key(paths_or_path)
    if key is None:
        return None
    with _registry_lock:
        return _registry.get(key)


# LLM: Remove only the specified binding, preserving any replacement hub.
# 函数用途: 仅解除仍指向指定事件中心的绑定，避免删除后续替换的实例。
def unbind_hub(paths, hub: RequestEventHub) -> None:
    key = _root_key(paths)
    if key is not None:
        with _registry_lock:
            if _registry.get(key) is hub:
                del _registry[key]


# S5-4b：通知提示目标登记的上限（个）。按会话存储根登记停泊过通知长轮询的 owner，满了淘汰最早登记的；淘汰只少发提示，分桶补查兜底。
#   T5A-04：与读视图 owner 标记表一样取 16384，容得下 5,000 owner 的目标规模。
NOTICE_HINT_TARGETS_MAX_COUNT = 16384
# 会话存储根（str）-> (事件中心弱引用, owner_id)。只在锁内写；读不加锁（dict 单次取值线程安全），读到旧值只影响一次提示。
_notice_targets: dict[str, tuple[weakref.ReferenceType, str]] = {}
_notice_targets_lock = threading.Lock()


# LLM: S5-4b：通知长轮询停泊前调用。键与 _NoticeWatch.source_key[0] 相同，都是 str(会话存储根)；同一个根重复登记时移到最新；只保存事件中心弱引用。
#   登记早于 reactor 订阅 ("notice", owner_id)。两者之间发生的写入，由停泊准入时“先订阅、再复核”兜住。
# 函数用途: 登记一个会话存储根对应的通知提示目标（事件中心与 owner）。
def bind_notice_target(storage_root, hub: RequestEventHub | None, owner_id: str) -> None:
    if hub is None or type(owner_id) is not str or not owner_id:
        return
    key = str(storage_root)
    target = (weakref.ref(hub), owner_id)
    with _notice_targets_lock:
        _notice_targets.pop(key, None)
        _notice_targets[key] = target
        while len(_notice_targets) > NOTICE_HINT_TARGETS_MAX_COUNT:
            del _notice_targets[next(iter(_notice_targets))]


def notice_hint_source(storage_root, thread_id: str) -> str:
    """用规范会话来源生成提示键，事件中只保留摘要。"""
    root = os.fsencode(storage_root)
    return hashlib.blake2b(root + b"\0" + os.fsencode(thread_id), digest_size=16).hexdigest()


def publish_notice_hint(storage_root, kind: str, *, thread_id: str = "") -> None:
    """放开写锁后发提示，等待者仍以正本水位复核。

    只有已订阅的主题会收到提示。断开、超限、外部写入由原分桶补查覆盖。
    """
    try:
        target = _notice_targets.get(str(storage_root))
        if target is None:
            return
        hub = target[0]()
        topic = ("notice", target[1])
        if hub is not None and hub.has_subscribers(topic):
            metadata = {"notice_source": notice_hint_source(storage_root, thread_id)} if thread_id else {}
            hub.publish(topic, kind, "", metadata)
    except Exception:
        return


# 只登记活跃的等待者。事件回放环关闭时，本地单次唤醒仍可工作。
_request_wakes = tuple({} for _ in range(_SCOPE_LOCK_COUNT))
_request_wake_locks = tuple(threading.Lock() for _ in _request_wakes)


def _request_wake_key(paths, request_id):
    key = (_root_key(paths), request_id)
    index = hash(key) % _SCOPE_LOCK_COUNT
    return key, _request_wakes[index], _request_wake_locks[index]


def subscribe_request_wake(paths, request_id, wake, *, kinds):
    """登记纯提示回调并返回幂等撤销。调用方负责重读原持久事务。"""
    key, subscribers, lock = _request_wake_key(paths, request_id)
    registration = object()
    subscription = (frozenset(kinds), wake)
    with lock:
        subscribers.setdefault(key, {})[registration] = subscription

    def unsubscribe():
        # 每次从现有条带取短锁，fork 继承的撤销只会看到子进程的新表。
        index = hash(key) % _SCOPE_LOCK_COUNT
        with _request_wake_locks[index]:
            table = _request_wakes[index]
            current = table.get(key)
            if current is not None:
                current.pop(registration, None)
                if not current:
                    del table[key]

    return unsubscribe


def publish_request_wake(paths, request_id, kind):
    """发表原事务已提交的提示，回调失败不影响原事务或其余消费者。"""
    try:
        key, subscribers, lock = _request_wake_key(paths, request_id)
        with lock:
            callbacks = tuple(wake for kinds, wake in subscribers.get(key, {}).values() if kind in kinds)
        for wake in callbacks:
            try:
                wake()
            except Exception:
                continue
        if kind == "input" and (hub := hub_for_paths(paths)) is not None:
            hub.publish(("input",), kind, request_id, {})
    except Exception:
        return


def subscribe_dispatch_ready(paths, wake):
    """登记本进程同一 Gateway 根的派发提示，不启用事件回放环。"""
    return subscribe_request_wake(paths, "", wake, kinds=("ready",))


def notify_dispatch_ready(paths):
    """已提交的就绪变化只提示原派发器重读，不携带请求或正文。"""
    publish_request_wake(paths, "", "ready")


def _reset_request_wakes_after_fork():
    global _request_wakes, _request_wake_locks
    _request_wakes = tuple({} for _ in range(_SCOPE_LOCK_COUNT))
    _request_wake_locks = tuple(threading.Lock() for _ in _request_wakes)


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_request_wakes_after_fork)


# LLM: Publish post-write hints only; never inspect request contents.
# 函数用途: 请求写入成功后，通知该请求的订阅者和调度订阅者。
def notify_request_written(paths, request_path) -> None:
    hub = hub_for_paths(paths)
    if hub is None:
        return
    try:
        request_id = Path(request_path).stem
    except Exception:
        return
    hub.publish(("request", request_id), "written", request_id, {})
    hub.publish(("dispatch",), "written", "", {})


# LLM: Only trusted post-commit callers pass frozen payloads; owner hints are bounded, non-authoritative and never expose paths/content in events.
# 函数用途: 持久提交后按请求和冻结owner唤醒读者；缺失提示仍由磁盘兜底，不决定完成或投递。
def notify_committed(paths, request_id: str, kind: str, *, payload=None, ref=None) -> None:
    if kind in {"input", "cancel"}:
        publish_request_wake(paths, request_id, kind)
    hub = hub_for_paths(paths)
    if hub is None:
        return
    try:
        owner_id = ""
        if isinstance(payload, dict):
            from .request_owner_binding import frozen_request_owner
            if frozen_request_owner(payload) is not None:
                owner_id = str(payload.get("owner_id") or "")
        with hub._lock:
            if hub._closed:
                return
            if owner_id:
                if request_id not in hub._owner_hints and len(hub._owner_hints) >= hub.topic_capacity:
                    del hub._owner_hints[next(iter(hub._owner_hints))]
                hub._owner_hints[request_id] = owner_id
            owner_id = hub._owner_hints.get(request_id, "")
        hub.publish(("request", request_id), kind, request_id, ref or {})
        if owner_id:
            hub.publish(("owner", owner_id), kind, request_id, ref or {})
        if kind in {"written", "claimed", "terminal", "released"}:
            hub.publish(("dispatch",), kind, request_id, {})
        if kind == "terminal":
            hub.publish(("terminal",), kind, request_id, {})
    except Exception:
        # 唤醒是可丢的提示，异常绝不能回滚已提交事实。
        return


# LLM: Publish chunk metadata using lexical path information only.
# 函数用途: 分块写入后发布偏移量和尝试标识，不打开或读取分块文件。
def notify_chunk_written(chunk_path, *, offset: int, attempt_id: str = "") -> None:
    hub = hub_for_paths(chunk_path)
    if hub is None:
        return
    try:
        name = Path(chunk_path).name
        if not name.endswith(".chunks.jsonl"):
            return
        request_id = name.removesuffix(".chunks.jsonl")
    except Exception:
        return
    notify_committed(chunk_path, request_id, "chunk",
                     ref={"offset": offset, "attempt_id": attempt_id})
