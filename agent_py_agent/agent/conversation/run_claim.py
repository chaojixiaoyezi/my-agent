# LLM: Share one durable claim lane; host-bound foreground recovery must retain exact task affinity.
# 租约操作统一访问 store.claims；线程存在性、心跳和最终释放仍使用同一原文件及调用顺序。
# 模块用途: 前后台共用执行权、心跳与释放流程，不新增队列或模型重试；另在进程内登记“用户回合在场”，并给每条车道一把闸，
#   让 Goal 熔断的“判定 + 落账”与用户回合登记互斥。
"""One durable execution lane shared by foreground and background turns."""

from __future__ import annotations

import logging
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field

from ..backends.bounded_call import BoundedCallStillRunningError
from ..common.owner_write_errors import ToolWriteContextUnavailable
from ..common.step_looks import step_real_path
from ..concurrency import daemon_executor, lease_scheduler
from ..concurrency.interrupt import (
    interrupt_by_name,
    register_interrupt_wakeup,
    register_interruptible,
)
from ..gateway_parts.request_errors import request_resource_exit_unconfirmed
from ..runtime_errors import runtime_error_report
from .store_claims import claim_release_generation, watch_claim_release

_LOGGER = logging.getLogger("agent.conversation.background_claim_heartbeat")
_default_monotonic = time.monotonic
_monotonic = _default_monotonic


def _monotonic_now() -> float:
    return time.monotonic() if _monotonic is _default_monotonic else _monotonic()
# 进程内登记（键是本会话执行租约文件路径，值是在场的用户回合数）：只供后台 Goal 熔断记账判断“用户消息先处理”，
# 不是执行权、不落盘；进程退出即消失，重启后排队的请求重新等车道时再登记。
_USER_INPUT_TURNS: dict[str, int] = {}
_USER_INPUT_TURNS_LOCK = threading.Lock()
_USER_INPUT_LANE_VIEW: ContextVar[dict | None] = ContextVar("user_input_lane_view", default=None)


@contextmanager
def user_input_lane_view() -> Iterator[dict]:
    """在同一次只读调度规划或唤醒筛选中复用一份核验过的 owner 活动请求视图。"""
    current = _USER_INPUT_LANE_VIEW.get()
    if current is not None:
        yield current
        return
    view: dict = {}
    token = _USER_INPUT_LANE_VIEW.set(view)
    try:
        yield view
    finally:
        _USER_INPUT_LANE_VIEW.reset(token)


@contextmanager
def suspend_user_input_lane_view() -> Iterator[None]:
    """进入真实回合或持久动作前清空并挂起当前视图，避免跨执行期复用旧快照。"""
    current = _USER_INPUT_LANE_VIEW.get()
    if current is None:
        yield
        return
    current.clear()
    token = _USER_INPUT_LANE_VIEW.set(None)
    try:
        yield
    finally:
        current.clear()
        _USER_INPUT_LANE_VIEW.reset(token)


# LLM: threading.Lock 不能被弱引用，包一层才能放进弱值字典；有线程在闸内或在等闸时持有强引用，互斥不会因回收而失效。
# 类用途: 一条车道的“用户回合登记 / 熔断判定落账”闸。
class _LaneGate:
    __slots__ = ("lock", "__weakref__")

    # LLM: 只建锁，不登记；登记进闸表由 _lane_gate 在登记表锁内完成。
    # 函数用途: 建一把新的车道闸。
    def __init__(self) -> None:
        self.lock = threading.Lock()


# 车道闸表（键同 _USER_INPUT_TURNS）：没人持有或等待时自动回收，表只随活跃车道数增长，不随见过的会话数无界增长。
_USER_INPUT_LANE_GATES: weakref.WeakValueDictionary[str, _LaneGate] = weakref.WeakValueDictionary()


# LLM: Callers publish any recoverable task binding before acquiring; this flag carries no authority.
# 类用途: 汇集执行车道参数，允许 Gateway 保留原请求的重启恢复归属。
@dataclass(frozen=True)
class ConversationRunLaneRequest:
    """Inputs for one foreground or background owner of a conversation lane."""

    store: object
    thread_id: str
    claim_task_id: str
    reason: str
    lease_seconds: int
    heartbeat_interval_seconds: float
    interrupt_check: Callable[[], bool]
    retry_seconds: float = 0.25
    runtime_facts: dict[str, object] = field(default_factory=dict)
    recover_same_task_only: bool = False
    acquire_transition: Callable[[str, Callable], dict | None] | None = None
    # 这一回合携带用户消息（网关前台用户回合）：从开始排队到退出车道都登记为“用户回合在场”，见 user_input_turn_on_lane。
    carries_user_input: bool = False
    # 等车道的最长秒数（L01）；0 表示沿原合同一直等到中断。到期抛 ConversationLaneDeferred，调用方归还准入名额后重排。
    wait_seconds: float = 0.0
    # 每次领取被拒后在锁外收到持有者摘要（store_claims._refusal_summary）；可抛 ConversationLaneDeferred 提前让出。
    on_refused: Callable[[dict], None] | None = None
    gateway_execution_identity: dict[str, object] | None = None


# LLM: 只在领取车道之前抛出：此时尚未持有 claim、未调用模型或工具，效果为 not_started；
#   reason 为结构化原因码（claim_wait_expired / conversation_pinned），holder_task_id 只作诊断与钉住提示。
# 类用途: 表示本回合在取得会话执行车道前让出，调用方应把同一请求放回队列而不是记失败。
class ConversationLaneDeferred(RuntimeError):
    error_code = "CONVERSATION_LANE_DEFERRED"
    operation_entered = False

    def __init__(self, reason: str, *, holder_task_id: str = "") -> None:
        self.reason = str(reason or "")
        self.holder_task_id = str(holder_task_id or "")
        super().__init__(f"conversation lane deferred before execution: {self.reason}")


# LLM: 续约间隔默认只由租约 TTL 推导（配置里已没有单独的心跳键，原 background_claim_heartbeat_interval_seconds
#   已并入 background_claim_ttl_seconds）；configured_interval_seconds 只留给构造参数/测试显式覆盖，结果永远小于 TTL。
# 函数用途: 按租约秒数算出执行权心跳续约的间隔。
def claim_heartbeat_interval_seconds(
    *,
    ttl_seconds: int,
    configured_interval_seconds: float | None = None,
) -> float:
    """Normalize an explicit or automatic claim heartbeat interval."""
    ttl = max(1.0, float(ttl_seconds or 1))
    configured = float(configured_interval_seconds or 0.0)
    if configured > 0:
        interval = max(0.05, configured)
    elif ttl >= 90.0:
        interval = max(30.0, ttl / 3.0)
    else:
        interval = max(0.05, ttl / 3.0)
    return min(interval, max(0.05, ttl * 0.8))


def detached_task_claim_scope_id(thread_id: str, task_id: str) -> str:
    """Return one durable execution lane key for detached work inside a thread."""
    selected_thread = str(thread_id or "").strip()
    selected_task = str(task_id or "").strip()
    if not selected_thread or not selected_task:
        return ""
    return f"{selected_thread}.task.{selected_task}"


# 每回合一条续约线程在 3.14t 下随创建次数涨 RSS：到期调度共用一条常驻线程，阻塞的续约写交给守护池，调度线程只投递。
# 1.6：与 Gateway 请求租约合并到进程唯一的租约调度（同一到期堆线程 + 同一有界续约池）。
_CLAIM_TICKS = lease_scheduler.LEASE_TICKS
_CLAIM_RENEWS = lease_scheduler.LEASE_RENEWS


# 类用途: 保留原 start/stop/join/is_alive 用法；同一心跳的续约在 _gate 内串行，stop 拿到 _gate 后不会再续约。
class ConversationRunClaimHeartbeat:
    """Renew the per-thread claim while one model turn owns the lane."""

    def __init__(self, config: dict):
        thread_id = str(config.get("thread_id") or "")
        self.name = f"conversation-claim-heartbeat-{thread_id}"
        self._gate, self._done, self._pending = threading.RLock(), threading.Event(), None
        self.store = config["store"]
        self.thread_id = thread_id
        self.claim_scope_id = str(config.get("claim_scope_id") or "").strip()
        self.claim_id = str(config.get("claim_id") or "")
        self._claim_clock = config.get("claim_clock") or time.time
        self.lease_seconds = max(1, int(config.get("lease_seconds") or 1))
        self.interval_seconds = max(0.05, float(config.get("interval_seconds") or 0.05))
        self.stop_event = threading.Event()
        self._lease_deadline: float | None = None
        self._queued: Future | None = None
        self._retry = lease_scheduler.RenewalRetryBudget()
        storage = getattr(self.store, "storage", None)
        self._owner_key = step_real_path(storage.resolve_compact_root().parent) if storage is not None else id(self.store)

    def start(self) -> None:
        with self._gate:
            if self._queued is not None:
                return
            if self.stop_event.is_set():
                if self._pending is not None:
                    self._pending.cancel()
                    self._pending = None
                self._done.set()
                return
            if self._lease_deadline is None:
                self._lease_deadline = _monotonic_now() + self.lease_seconds
            self._done.clear()
            # 续约后重排程由 _schedule 取消旧等待并一次换上新等待；is_alive() 不持 _gate，
            # 中间不能出现 _pending=None 的空窗，否则存活的心跳会被读成已退出。
            self._schedule(self.interval_seconds)

    def _schedule(self, delay: float) -> None:
        if self._pending is not None:
            self._pending.cancel()
        pending = daemon_executor.DeferredCall(lambda: self._submit(pending))
        self._pending = pending
        _CLAIM_TICKS.start(pending, delay)

    def _submit(self, pending: daemon_executor.DeferredCall) -> None:
        with self._gate:
            if self._pending is not pending:
                return
            if self.stop_event.is_set():
                self._finish()
                return
            try:
                self._queued = lease_scheduler.try_submit_renewal(self._owner_key, self._tick)
            except (RuntimeError, OSError):
                _CLAIM_RENEWS.count("io_error")
                self._finish()
                return
            if self._queued is None:
                self._schedule(self._retry.next_delay(self.interval_seconds))

    def is_alive(self) -> bool:
        return self._pending is not None and not self._done.is_set()

    def join(self, timeout: float | None = None) -> None:
        self._done.wait(timeout)

    def stop(self) -> None:
        self.stop_event.set()
        if self._gate.acquire(timeout=self.interval_seconds + 5.0):
            try:
                self._finish()
            finally:
                self._gate.release()

    def _finish(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None
        if self._queued is not None:
            self._queued.cancel()
            self._queued = None
        self._lease_deadline = None
        self._done.set()

    def _tick(self) -> None:
        with self._gate:
            self._queued = None
            self.run()

    def run(self) -> None:
        with self._gate:
            while not self.stop_event.is_set():
                try:
                    renewed = self.store.claims.renew(
                        {
                            "thread_id": self.thread_id,
                            "claim_scope_id": self.claim_scope_id,
                            "claim_id": self.claim_id,
                            "lease_seconds": self.lease_seconds,
                            "now": self._claim_clock(),
                            "blocking": False,
                        }
                    )
                except (BlockingIOError, InterruptedError):
                    _CLAIM_RENEWS.count("busy_unknown")
                    if not self.stop_event.is_set():
                        self._schedule(self._retry.next_delay(self.interval_seconds))
                        return
                    break
                except OSError as exc:
                    _CLAIM_RENEWS.count("io_error")
                    self._retry.reset()
                    _LOGGER.warning(
                        "conversation claim heartbeat transient renew error thread=%s claim=%s: %s",
                        self.thread_id,
                        self.claim_id,
                        runtime_error_report(exc, context="conversation_claim_heartbeat.renew"),
                    )
                    if not self.stop_event.is_set() and (
                        self._lease_deadline is None or _monotonic_now() < self._lease_deadline
                    ):
                        return self.start()
                    if not self.stop_event.is_set() and self.claim_id:
                        interrupt_by_name(conversation_claim_interrupt_name(self.claim_id))
                    break
                except BaseException as exc:  # noqa: BLE001 - daemon heartbeat must not crash raw
                    _CLAIM_RENEWS.count("io_error")
                    _LOGGER.warning(
                        "conversation claim heartbeat stopped early thread=%s claim=%s: %s",
                        self.thread_id,
                        self.claim_id,
                        runtime_error_report(exc, context="conversation_claim_heartbeat.renew"),
                    )
                    break
                if renewed is None:
                    _CLAIM_RENEWS.count("fenced")
                    if not self.stop_event.is_set() and self.claim_id:
                        interrupt_by_name(conversation_claim_interrupt_name(self.claim_id))
                    break
                _CLAIM_RENEWS.count("renewed")
                self._retry.reset()
                self._lease_deadline = _monotonic_now() + self.lease_seconds
                if self.stop_event.is_set():
                    break
                return self.start()
            self._finish()


# LLM: Acquisition retains cancellation/cadence; a host transition serializes each attempt with
# terminalization, closing the write-ahead-bind/acquire race without holding a lock while waiting.
#   L01：wait_seconds>0 时等待有截止（单调时钟，从开始等车道算起），到期抛 ConversationLaneDeferred；
#   on_refused 在每次被拒后于锁外收到持有者摘要，可据权威事实提前让出（抛同一异常）或在关闭孤儿钉住后立即重试。
# 函数用途: 等待并领取会话执行权，每次领取可与停止原子裁决；等待时不持锁、不调用模型。
def _acquire_conversation_run_claim(request: ConversationRunLaneRequest) -> dict:
    deadline = _monotonic_now() + request.wait_seconds if request.wait_seconds > 0 else None
    refusals: list[dict] = []
    options = {
        "thread_id": request.thread_id,
        "task_id": request.claim_task_id,
        "reason": request.reason,
        "lease_seconds": request.lease_seconds,
        "recover_same_task_only": request.recover_same_task_only,
    }
    if request.gateway_execution_identity is not None:
        options["gateway_execution_identity"] = request.gateway_execution_identity
    if request.on_refused is not None:
        options["refusal_observer"] = refusals.append

    def acquire(*, claim_transfer=None):
        return request.store.claims.acquire(
            options if claim_transfer is None else {**options, "claim_transfer": claim_transfer}
        )

    wake = threading.Event()
    storage = getattr(request.store.claims, "storage", None)
    release_watch = (watch_claim_release(storage.background_claim_path(request.thread_id), wake)
                     if storage is not None else nullcontext())
    with release_watch as release, register_interrupt_wakeup(wake):
        while True:
            wake.clear()
            generation = claim_release_generation(release) if release is not None else None
            if request.interrupt_check():
                raise InterruptedError("conversation turn interrupted while waiting for execution lane")
            refusals.clear()
            claim = (
                request.acquire_transition("claim_conversation", acquire)
                if request.acquire_transition is not None else acquire()
            )
            if claim is not None:
                return claim
            if request.on_refused is not None and refusals and request.on_refused(refusals[-1]) is True:
                continue
            now = _monotonic_now()
            if deadline is not None and now >= deadline:
                holder = str(refusals[-1].get("task_id") or "") if refusals else ""
                raise ConversationLaneDeferred("claim_wait_expired", holder_task_id=holder)
            if release is not None and claim_release_generation(release) != generation:
                continue
            # 其它进程不会发本地通知。固定上界亦覆盖自定义中断谓词。
            timeout = min(0.5, max(0.05, request.retry_seconds))
            wake.wait(timeout if deadline is None else min(timeout, deadline - now))


# LLM: 车道入口：携带用户消息的回合先登记“用户回合在场”，再排队领取执行权，直到退出车道才撤销（覆盖后台片释放车道
#   之后、熔断记账之前的空档）；其余回合（手动 Compact 等）不登记。执行权语义全在 _held_conversation_run_lane，不因登记改变。
#   改动同步 test_goal_fuse_user_turn_first.py。
# 函数用途: 为一个模型回合取得并持有本会话执行车道，必要时让后台 Goal 熔断知道有用户消息在排队或执行。
@contextmanager
def conversation_run_lane(request: ConversationRunLaneRequest) -> Iterator[dict]:
    """Hold the durable per-thread execution claim for one complete model turn."""
    with _user_input_turn_registered(request), _held_conversation_run_lane(request) as claim:
        yield claim


# LLM: 本进程优先读车道计数；S11 调用方可显式提供宿主以核对其他进程已准入的网关请求。
#   只是一次性快照：要依据它落账（Goal 熔断）必须用 user_input_turn_gate，否则查完到落账之间仍可能有用户回合登记进来。
# 函数用途: 回答这个会话的执行车道上此刻有没有携带用户消息的回合（排队中或执行中）。
def user_input_turn_on_lane(store: object, thread_id: str, *, agent: object | None = None) -> bool:
    key = _user_input_lane_key(store, thread_id)
    with _USER_INPUT_TURNS_LOCK:
        if key and key in _USER_INPUT_TURNS:
            return True
    if not key or agent is None:
        return False
    from ..gateway_parts.request_context import admitted_user_input_on_lane

    return admitted_user_input_on_lane(agent, thread_id, lane_view=_USER_INPUT_LANE_VIEW.get())


# LLM: C5 判定时点：后台 Goal 熔断在这把车道闸里读“用户回合在场”并完成落账，用户回合登记（+1）也要过同一把闸，
#   所以登记要么在判定之前（这一空片不计入），要么在落账之后（暂停已先发生，之后按 D4 只清计数、不自动恢复）。
#   锁顺序：车道闸 → GoalStore 迁移锁/文件锁；持闸期间不得等执行租约、不得回调登记，撤销不经过闸。
#   算不出键时不持任何锁、按“不在场”给出。只读登记，不写盘。改动同步 test_goal_fuse_user_turn_first.py。
# 函数用途: 持有本会话车道闸并给出“此刻有没有用户回合在场”，供熔断判定与落账在闸内一次做完。
@contextmanager
def user_input_turn_gate(store: object, thread_id: str) -> Iterator[bool]:
    key = _user_input_lane_key(store, thread_id)
    if not key:
        yield False
        return
    gate = _lane_gate(key)
    with gate.lock:
        with _USER_INPUT_TURNS_LOCK:
            present = key in _USER_INPUT_TURNS
        yield present


# LLM: 登记与撤销成对出现在同一个 with 里，异常、中断、取消都会撤销；不携带用户消息或算不出键时什么都不做。
#   登记经车道闸（与熔断判定落账互斥），撤销不经闸：用户回合离开车道后再记的空片照常计数。
# 函数用途: 在携带用户消息的回合排队和执行期间登记“用户回合在场”，退出车道时撤销。
@contextmanager
def _user_input_turn_registered(request: ConversationRunLaneRequest) -> Iterator[None]:
    key = _user_input_lane_key(request.store, request.thread_id) if request.carries_user_input else ""
    _register_user_input_turn(key)
    try:
        yield
    finally:
        _adjust_user_input_turns(key, -1)


# LLM: 登记必须在车道闸内：熔断正在判定或落账时等它做完再登记，不能插进“查不在场”和“落账暂停”之间。
#   只持闸做一次计数，不在闸内等执行租约。空键不登记。
# 函数用途: 经车道闸登记一个在场的用户回合。
def _register_user_input_turn(key: str) -> None:
    if not key:
        return
    gate = _lane_gate(key)
    with gate.lock:
        _adjust_user_input_turns(key, 1)


# LLM: 取闸与建闸在登记表锁内完成，同一车道并发取到的是同一把闸；调用方持有返回值期间它不会被回收。
# 函数用途: 取得（必要时新建）某条车道的闸。
def _lane_gate(key: str) -> _LaneGate:
    with _USER_INPUT_TURNS_LOCK:
        gate = _USER_INPUT_LANE_GATES.get(key)
        if gate is None:
            gate = _LaneGate()
            _USER_INPUT_LANE_GATES[key] = gate
        return gate


# LLM: 键取本会话执行租约文件路径（store.claims.storage.background_claim_path），与租约同一份 owner 存储；
#   线程号不合法或存储不可用时返回空串，调用方按“没有登记”处理。
# 函数用途: 算出“用户回合在场”登记用的键。
def _user_input_lane_key(store: object, thread_id: str) -> str:
    storage = getattr(getattr(store, "claims", None), "storage", None)
    selected = str(thread_id or "").strip()
    if storage is None or not selected:
        return ""
    try:
        return str(storage.background_claim_path(selected))
    except (AttributeError, TypeError, ValueError):
        return ""


# LLM: 计数到 0 就删除键，查询只看键在不在；空键不登记。
# 函数用途: 在锁内增减某个会话在场的用户回合数。
def _adjust_user_input_turns(key: str, delta: int) -> None:
    if not key:
        return
    with _USER_INPUT_TURNS_LOCK:
        count = _USER_INPUT_TURNS.get(key, 0) + delta
        if count > 0:
            _USER_INPUT_TURNS[key] = count
        else:
            _USER_INPUT_TURNS.pop(key, None)


# LLM: 每次 claim 注册唯一中断名，只能打到这一片，不能沿稳定 task ID 误中下一片。Ordinary lanes finish in finally. Gateway's write-ahead recovery binding makes terminal
# commit responsible for releasing pinned lanes, including the crash gap after returning a result.
# 函数用途: 保持心跳直到本轮退出；恢复专属车道由请求终态释放，避免返回结果后被抢先续跑。
@contextmanager
def _held_conversation_run_lane(request: ConversationRunLaneRequest) -> Iterator[dict]:
    from .store_threads import (
        coalesced_thread_closeout_tx,
        enter_thread_turn_lane,
        exit_thread_turn_lane,
    )

    claim = _acquire_conversation_run_claim(request)
    claim_id = str(claim.get("claim_id") or "")
    heartbeat = ConversationRunClaimHeartbeat(
        {
            "store": request.store,
            "thread_id": request.thread_id,
            "claim_id": claim_id,
            "lease_seconds": request.lease_seconds,
            "interval_seconds": request.heartbeat_interval_seconds,
        }
    )
    heartbeat.start()
    enter_thread_turn_lane(request.store, request.thread_id)
    status = "finished"
    error: BaseException | None = None
    try:
        with register_interruptible(conversation_claim_interrupt_name(claim_id)):
            if request.interrupt_check():
                raise InterruptedError("conversation turn interrupted before entering execution lane")
            yield claim
    except BaseException as exc:
        status = "cancelled" if isinstance(exc, InterruptedError) else "failed"
        error = exc
        raise
    finally:
        heartbeat.stop()
        exit_thread_turn_lane(request.store, request.thread_id)
        with coalesced_thread_closeout_tx(request.store, request.thread_id) as commit_scope:
            options = {"commit_scope": commit_scope} if commit_scope is not None else {}
            if request.recover_same_task_only:
                # Future 结果与退出是不同事实。子调用实际仍可能运行时保留原 claim。
                if error is None or not (
                    isinstance(error, (BoundedCallStillRunningError, ToolWriteContextUnavailable))
                    or request_resource_exit_unconfirmed(error)
                ):
                    request.store.claims.mark_lane_exited(request.thread_id, claim_id, **options)
            else:
                request.store.claims.finish(
                    {
                        "thread_id": request.thread_id,
                        "claim_id": claim_id,
                        "task_id": request.claim_task_id,
                        "status": status,
                        "error": error,
                        "runtime_facts": dict(request.runtime_facts),
                    }, **options,
                )


# LLM: claim_id 由原执行车道生成；名字仅用于进程内中断注册，不创造第二份执行状态。
# 函数用途: 让控制命令精确中断一次车道占用，旧消息不能命中新取得的车道。
def conversation_claim_interrupt_name(claim_id: str) -> str:
    return f"conversation-claim:{claim_id}"


__all__ = [
    "ConversationLaneDeferred",
    "ConversationRunClaimHeartbeat",
    "ConversationRunLaneRequest",
    "claim_heartbeat_interval_seconds",
    "conversation_run_lane",
    "conversation_claim_interrupt_name",
    "detached_task_claim_scope_id",
    "suspend_user_input_lane_view",
    "user_input_lane_view",
    "user_input_turn_gate",
    "user_input_turn_on_lane",
]
