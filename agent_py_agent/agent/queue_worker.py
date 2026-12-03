# LLM: 队列worker沿原claim/heartbeat/complete权威工作；停止只撤销新领取并按单一总deadline等待，不伪造完成。
# 模块用途: 管理并发消费者、持续在途心跳和可再次等待的结构化排空结果。
from __future__ import annotations

import logging
import random
import re
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum

from agent_py_agent.agent import ingress_queue
from agent_py_agent.agent.ingress_queue import ClaimedMessage, IngressQueue

Handler = Callable[[dict], None]
_LOGGER = logging.getLogger(__name__)
_CLAIM_CONTENTION = getattr(ingress_queue, "QueueClaimContended", ())


def _safe_lease_seconds(lease: int) -> float:
    # 以请求发出时间计时，保留余量并丢弃迟到确认。
    return lease - min(1.0, lease / 10)


# LLM: 只投影实际alive线程及同一monotonic截止时刻，不把停止请求视为持久任务完成。
# 类用途: 明确区分已排空与仍有在途线程的停止结果。
@dataclass(frozen=True)
class DrainReport:
    drained: bool
    unfinished: int
    deadline_monotonic: float
    in_flight: tuple[dict, ...] = ()

    # LLM: 返回结构化机器事实，无handler正文或凭据。
    # 函数用途: 供进程入口记录排空状态和非零退出原因。
    def to_dict(self) -> dict:
        return {'status': 'drained' if self.drained else 'unfinished',
                'drained': self.drained, 'unfinished': self.unfinished,
                'deadline_monotonic': self.deadline_monotonic, 'in_flight': list(self.in_flight)}


class DeliveryAck(Enum):
    """只有已持久记录待人工对账的结果，才能以 RECONCILE 结束入站重试。"""

    CONFIRMED = 'confirmed'
    RETRY = 'retry'
    UNKNOWN = 'unknown'
    RECONCILE = 'reconcile'


@dataclass(frozen=True)
class DeliveryDefer:
    """确认未启动业务效果时，请求在指定 UTC 毫秒前保持待领。"""

    not_before_ms: int
    reason_code: str = 'capacity_wait'

    def __post_init__(self) -> None:
        if type(self.not_before_ms) is not int or not 0 < self.not_before_ms <= 2**63 - 1:
            raise ValueError('DELIVERY_DEFER_TIME_INVALID: not_before_ms 须为正的 Unix 毫秒整数，未写入队列')
        if not isinstance(self.reason_code, str) or not re.fullmatch(r'[a-z0-9_]{1,64}', self.reason_code):
            raise ValueError('DELIVERY_DEFER_REASON_INVALID: reason_code 须为短 ASCII 标识符，未写入队列')


class LostDeliveryLease(RuntimeError):
    """本代领取已经失权，不能启动新的副作用。"""


class DeliveryContext:
    def __init__(self, message: ClaimedMessage, safe_until_monotonic: float) -> None:
        self.claim_epoch = message.claim_token
        self.message_id = message.id
        self.attempt = message.attempts
        self._safe_until = safe_until_monotonic
        self._revoked = False
        self._lock = threading.Lock()
        self._revocation_waiters: set[threading.Event] = set()

    @property
    def safe_until_monotonic(self) -> float:
        with self._lock:
            return self._safe_until

    def is_active(self) -> bool:
        with self._lock:
            if time.monotonic() >= self._safe_until:
                self._revoke_locked()
            return not self._revoked

    def require_active(self) -> None:
        if not self.is_active():
            raise LostDeliveryLease('DELIVERY_LEASE_LOST: 新效果未启动，已发效果按持久投递账对账')

    def _renew(self, safe_until: float) -> bool:
        with self._lock:
            # 晚到的成功回执不能复活已到期的本地执行体。
            if self._revoked or time.monotonic() >= self._safe_until:
                self._revoke_locked()
                return False
            self._safe_until = safe_until
            return True

    def _revoke(self) -> None:
        with self._lock:
            self._revoke_locked()

    def _revoke_locked(self) -> None:
        self._revoked = True
        for wake in self._revocation_waiters:
            wake.set()
        self._revocation_waiters.clear()

    @contextmanager
    def wake_on_revocation(self, wake: threading.Event):
        """登记本次等待，锁内复核撤销以免错过并发心跳拒绝。"""
        with self._lock:
            if self._revoked or time.monotonic() >= self._safe_until:
                wake.set()
            else:
                self._revocation_waiters.add(wake)
        try:
            yield
        finally:
            with self._lock:
                self._revocation_waiters.discard(wake)


class _Heartbeat(threading.Thread):
    def __init__(self, queue: IngressQueue, delivery: DeliveryContext, lease_seconds: int) -> None:
        super().__init__(daemon=True)
        self._queue = queue
        self._delivery = delivery
        self._lease = lease_seconds
        self._stop_event = threading.Event()

    def run(self) -> None:
        interval = self._lease / 3
        while not self._stop_event.wait(interval):
            if not self._delivery.is_active():
                return
            started = time.monotonic()
            try:
                renewed = self._queue.heartbeat(self._delivery.claim_epoch, lease_seconds=self._lease)
            except Exception as exc:
                # 传输错误只保留上次确证的期限，超过期限的调用方自行失权。
                _LOGGER.warning('queue_heartbeat_unconfirmed', extra={
                    'event': 'queue_heartbeat_unconfirmed', 'message_id': self._delivery.message_id,
                    'error_type': type(exc).__name__, 'action': 'retry_before_confirmed_expiry',
                })
                continue
            if renewed is not True:
                self._delivery._revoke()
                _LOGGER.warning('queue_heartbeat_rejected', extra={
                    'event': 'queue_heartbeat_rejected', 'message_id': self._delivery.message_id,
                    'action': 'stop_new_effects_and_reconcile_started_delivery',
                })
                return
            if not self._delivery._renew(started + _safe_lease_seconds(self._lease)):
                return

    def stop(self) -> None:
        self._stop_event.set()


class QueueWorker:
    # LLM: 只保存依赖，启动仍由run_forever或run_once显式进行。
    # 函数用途: 准备一个队列消费者。
    def __init__(self, queue: IngressQueue, handler: Handler, *, lease_seconds: int = 120, poll_interval: float = 0.5) -> None:
        self._queue = queue
        self._handler = handler
        self._fenced_handler = getattr(handler, 'handle_fenced', None)
        self._reconcile_claim = getattr(queue, 'reconcile_claim', None)
        if lease_seconds <= 0:
            raise ValueError('WORKER_LEASE_INVALID: lease_seconds 必须大于 0，尚未启动消费者')
        self._lease = lease_seconds
        self._poll = poll_interval
        self._stop = threading.Event()
        self._gate = threading.Lock()
        self._pending: dict | None = None
        self._executing = False
        self._deadline: float | None = None
        self._heartbeat: _Heartbeat | None = None
        self._claim_attempt: tuple[str, float] | None = None
        self._claim_errors = 0
        self._last_claim_at: float | None = None

    # LLM: 只复制本消费者从原队列取得的消息ID/attempt及阶段，不把payload或claim token放进日志。
    # 函数用途: 让停止报告看到尚未确认落账的责任。
    @property
    def in_flight(self) -> dict | None:
        with self._gate:
            if (self._pending is not None and self._pending['phase'] == 'heartbeat_unfinished'
                    and self._heartbeat is not None and not self._heartbeat.is_alive()):
                self._pending = None
            return dict(self._pending) if self._pending is not None else None

    # LLM: 已确认任务的心跳清理沿当前池等待预算收尾；绝不清除settlement_unknown责任。
    # 函数用途: 后续显式等待能观察上次超时后完成的心跳退出。
    def wait_cleanup(self, deadline: float) -> None:
        with self._gate:
            heartbeat = self._heartbeat if self._pending is not None and self._pending['phase'] == 'heartbeat_unfinished' else None
        if heartbeat is not None and heartbeat.is_alive():
            heartbeat.join(timeout=max(0.0, deadline - time.monotonic()))

    # LLM: 线程死亡不能清除pending；这里只区分当前是否仍在本次执行内，供停止结果去重计数。
    # 函数用途: 返回是否正在领取、处理或确认任务。
    @property
    def executing(self) -> bool:
        with self._gate:
            return self._executing

    @property
    def ready(self) -> bool:
        with self._gate:
            return not self._stop.is_set() and self._claim_errors == 0

    @property
    def last_claim_at(self) -> float | None:
        with self._gate:
            return self._last_claim_at

    def run_once(self) -> bool:
        with self._gate:
            if self._stop.is_set() or self._executing:
                return False
            attempt = self._claim_attempt
            if self._pending is not None and attempt is None:
                return False
            if attempt is None:
                self._pending = {'message_id': None, 'phase': 'claiming'}
            self._executing = True
        try:
            msg, started = self._claim(attempt)
            with self._gate:
                self._claim_attempt = None
                self._claim_errors = 0
                self._pending = None if msg is None else {
                    'message_id': msg.id, 'attempt': msg.attempts, 'phase': 'processing'}
                if msg is not None:
                    self._last_claim_at = time.time()
            if msg is None:
                return False
            self._process(msg, started)
            if self.in_flight is not None:
                self._log_pending('UnconfirmedAcknowledgment')
            return True
        except Exception as exc:
            with self._gate:
                self._pending = {**(self._pending or {}), 'phase': 'settlement_unknown',
                                 'error_type': type(exc).__name__}
                if self._claim_attempt is None:
                    self._stop.set()
                else:
                    self._claim_errors += 1
            self._log_pending(type(exc).__name__)
            return True
        finally:
            with self._gate:
                self._executing = False

    def _claim(self, attempt: tuple[str, float] | None) -> tuple[ClaimedMessage | None, float]:
        if attempt is not None:
            token, started = attempt
            msg = self._reconcile_claim(token)
        else:
            started = time.monotonic()
            if not callable(self._reconcile_claim):
                # 原队列/测试替身没有按 token 回读能力，错误时保留未决责任。
                return self._queue.claim(lease_seconds=self._lease), started
            token = uuid.uuid4().hex
            with self._gate:
                self._claim_attempt = (token, started)
            try:
                msg = self._queue.claim(lease_seconds=self._lease, claim_token=token)
            except _CLAIM_CONTENTION:
                # 队列已证明无提交，调度器按空轮的有界间隔让出争用。
                return None, started
        if msg is not None and msg.claim_token != token:
            raise RuntimeError('QUEUE_CLAIM_EPOCH_MISMATCH: 本次领取未交给 handler，需按原 token 核查')
        return msg, started

    # LLM: 只记录类型/阶段/消息ID与attempt；不含payload、claim token、异常正文或traceback，不改变持久确认事实。
    # 函数用途: 在无人等待的后台消费者退出前输出机器可读故障诊断。
    def _log_pending(self, error_type: str) -> None:
        pending = self.in_flight or {}
        _LOGGER.error('queue_worker_settlement_unknown', extra={
            'event': 'queue_worker_settlement_unknown', 'phase': pending.get('phase'),
            'message_id': pending.get('message_id'), 'attempt': pending.get('attempt'),
            'error_type': error_type, 'action': (
                'reconcile_claim_before_dispatch' if self._claim_attempt is not None
                else 'inspect_settlement_before_replay'),
        })

    def _record_deferred_delivery(self, msg: ClaimedMessage, reason: str, error: Exception | None = None) -> None:
        _LOGGER.warning('queue_delivery_deferred', extra={
            'event': 'queue_delivery_deferred', 'message_id': msg.id, 'attempt': msg.attempts,
            'reason': reason, 'error_type': type(error).__name__ if error is not None else None,
            'action': 'reconcile_persisted_delivery_after_lease_expiry',
        })

    def _process_fenced(self, msg: ClaimedMessage, delivery: DeliveryContext) -> None:
        try:
            ack = self._fenced_handler(msg.payload, delivery)
        except LostDeliveryLease:
            if delivery.is_active():
                raise
            self._record_deferred_delivery(msg, 'lease_revoked')
            return
        if ack is DeliveryAck.UNKNOWN or not delivery.is_active():
            # 持久出站账负责对账，立即 fail 会把不确定的发送视为可盲重试。
            self._record_deferred_delivery(msg, 'delivery_unknown' if ack is DeliveryAck.UNKNOWN else 'lease_revoked')
            return
        if not isinstance(ack, (DeliveryAck, DeliveryDefer)):
            raise ValueError('DELIVERY_ACK_INVALID: handler 必须返回 DeliveryAck 或 DeliveryDefer，确认未提交')
        try:
            if ack is DeliveryAck.CONFIRMED:
                settled = self._queue.complete(msg.claim_token)
            elif ack is DeliveryAck.RECONCILE:
                settled = self._queue.fail(
                    msg.claim_token, retryable=False, error='DELIVERY_RECONCILIATION_REQUIRED')
            elif isinstance(ack, DeliveryDefer):
                settled = self._queue.defer_capacity(
                    msg.claim_token, not_before_ms=ack.not_before_ms, reason_code=ack.reason_code)
            else:
                settled = self._queue.fail(msg.claim_token, error='DELIVERY_RETRY')
        except Exception as exc:
            # 已落账的发送或明确无效果可以交回持久恢复，当前槽不用永久退出。
            self._record_deferred_delivery(msg, 'queue_ack_unconfirmed', exc)
        else:
            if settled is not True:
                self._record_deferred_delivery(msg, 'queue_ack_not_applied')

    def _process(self, msg: ClaimedMessage, started: float) -> None:
        delivery = DeliveryContext(msg, started + _safe_lease_seconds(self._lease))
        hb = _Heartbeat(self._queue, delivery, self._lease)
        with self._gate:
            self._heartbeat = hb
        resolved = False
        try:
            if not delivery.is_active():
                # 对账返回时保守执行期限已过，交由原过期恢复，无业务副作用。
                resolved = True
                return
            hb.start()
            if callable(self._fenced_handler):
                self._process_fenced(msg, delivery)
                resolved = True
            else:
                try:
                    self._handler(msg.payload)
                except Exception as exc:
                    if delivery.is_active():
                        resolved = self._queue.fail(
                            msg.claim_token, error=f'HANDLER_RAISED: {type(exc).__name__}，按队列退避重试或检查死信') is True
                else:
                    if delivery.is_active():
                        resolved = self._queue.complete(msg.claim_token) is True
        finally:
            delivery._revoke()
            hb.stop()
            with self._gate:
                deadline = self._deadline
            if hb.ident is not None:
                hb.join(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
            with self._gate:
                if resolved and not hb.is_alive():
                    self._pending = None
                else:
                    self._pending = {**(self._pending or {}), 'phase': 'heartbeat_unfinished' if resolved else 'settlement_unknown'}
                    self._stop.set()

    def run_forever(self) -> None:
        while not self._stop.is_set():
            worked = self.run_once()
            if self._claim_errors:
                # 一个槽只对账同一次领取，故障期间不换 token 盲派新活。
                delay = min(10.0, self._poll * 2 ** min(self._claim_errors, 5))
                self._stop.wait(delay * random.uniform(0.75, 1.0))
            elif not worked:
                self._stop.wait(self._poll)

    # LLM: 不写complete或fail，不丢弃在途claim。
    # 函数用途: 请求消费者停止领取新活。
    def stop(self, *, deadline: float | None = None) -> None:
        with self._gate:
            self._stop.set()
            if deadline is not None:
                self._deadline = deadline


# LLM: 线程引用是本池的在途事实源；一个总deadline覆盖全部join，超时保留引用供后续等待。
# 类用途: 并发消费原队列并如实报告停止是否排空。
class WorkerPool:
    # LLM: 不创建后台线程，所有worker共享同一原队列。
    # 函数用途: 配置消费者数量与租约。
    def __init__(self, queue: IngressQueue, handler: Handler, *, workers: int = 2, lease_seconds: int = 120) -> None:
        self._pool = [QueueWorker(queue, handler, lease_seconds=lease_seconds) for _ in range(max(1, workers))]
        self._threads: list[threading.Thread] = []
        self._worker_threads: dict[QueueWorker, threading.Thread] = {}

    # LLM: 启动后台消费者；已有在途线程时禁止重复启动另一批消费者。
    # 函数用途: 显式启动一次线程池。
    def start(self) -> None:
        if any(thread.is_alive() for thread in self._threads):
            raise RuntimeError('worker pool already started')
        for worker in self._pool:
            thread = threading.Thread(target=worker.run_forever, daemon=True)
            thread.start()
            self._threads.append(thread)
            self._worker_threads[worker] = thread

    def health(self) -> dict:
        live = [worker for worker, thread in self._worker_threads.items() if thread.is_alive()]
        last_claims = (worker.last_claim_at for worker in self._pool)
        return {'desired_consumers': len(self._pool), 'live_consumers': len(live),
                'ready_consumers': sum(worker.ready for worker in live),
                'last_claim_at': max((claim for claim in last_claims if claim is not None), default=None)}

    def request_stop(self, *, deadline: float) -> None:
        for worker in self._pool:
            worker.stop(deadline=deadline)

    # LLM: deadline可由进程层传入以共享总预算；超时不取消handler、不停其心跳、不清空活线程。
    # 函数用途: 请求停止领取，并在一份总预算内等待所有消费者。
    def stop(self, timeout: float = 5.0, *, deadline: float | None = None) -> DrainReport:
        until = time.monotonic() + max(0.0, timeout) if deadline is None else deadline
        self.request_stop(deadline=until)
        for thread in self._threads:
            thread.join(timeout=max(0.0, until - time.monotonic()))
        for worker in self._pool:
            worker.wait_cleanup(until)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        pending = [(worker, value) for worker in self._pool if (value := worker.in_flight) is not None]
        unknown_dead = sum(worker not in self._worker_threads or not self._worker_threads[worker].is_alive() for worker, value in pending)
        unfinished = len(self._threads) + unknown_dead
        return DrainReport(unfinished == 0, unfinished, until, tuple(value for worker, value in pending))


class StaleReaper(threading.Thread):
    """按过期水位分批维护，由队列的持久围栏裁决每一行。"""

    def __init__(
        self, queue: IngressQueue, *, interval: float = 30.0, purge_interval: float = 3600.0,
        retention_days: float = 7.0, batch_size: int = 500, round_budget: float = 2.0,
    ) -> None:
        super().__init__(daemon=True)
        if min(interval, purge_interval, batch_size, round_budget) <= 0:
            raise ValueError('QUEUE_MAINTENANCE_INVALID: 周期、批量和时限必须大于 0，维护尚未启动')
        self._queue = queue
        self._interval = interval
        self._purge_interval = purge_interval
        self._retention_ms = int(retention_days * 86_400_000)
        self._batch_size = batch_size
        self._round_budget = round_budget
        self._stop_event = threading.Event()
        self._state_lock = threading.Lock()
        self._state: dict = {'oldest_expired_ms': None, 'oldest_purgeable_ms': None,
                             'recover_error': None, 'purge_error': None}

    def health(self) -> dict:
        with self._state_lock:
            return {'reaper_alive': self.is_alive(), **self._state}

    def run(self) -> None:
        next_purge = time.monotonic() + self._purge_interval
        delay = self._interval
        while not self._stop_event.wait(delay * random.uniform(0.8, 1.0)):
            recover_more = self._safe_recover()
            if self._retention_ms > 0 and time.monotonic() >= next_purge and not self._stop_event.is_set():
                purge_more = self._safe_purge()
                next_purge = time.monotonic() + (self._interval if purge_more else self._purge_interval)
            delay = min(self._interval, 1.0) if recover_more else self._interval

    def _safe_recover(self) -> bool:
        try:
            read_age = getattr(self._queue, 'oldest_expired_age_ms', None)
            if callable(read_age):
                age = read_age()
                more = self._drain_batches(
                    lambda batch: self._queue.recover_stale(limit=batch),
                    limit=self._limit_for_age(age),
                )
                with self._state_lock:
                    self._state['oldest_expired_ms'] = age
            else:
                self._queue.recover_stale()
                more = False
        except Exception as exc:
            self._record_error('recover', exc)
            return False
        with self._state_lock:
            self._state['recover_error'] = None
        return more

    def _safe_purge(self) -> bool:
        try:
            read_age = getattr(self._queue, 'oldest_purgeable_age_ms', None)
            age = read_age(retention_ms=self._retention_ms) if callable(read_age) else None
            more = self._drain_batches(
                lambda batch: self._queue.purge_old(limit=batch, retention_ms=self._retention_ms),
                limit=self._limit_for_age(age),
            )
            with self._state_lock:
                self._state['oldest_purgeable_ms'] = age
        except Exception as exc:
            self._record_error('purge', exc)
            return False
        with self._state_lock:
            self._state['purge_error'] = None
        return more

    def _limit_for_age(self, age: int | None) -> int:
        interval_ms = max(1, int(self._interval * 1000))
        return self._batch_size * min(4, 1 + (age or 0) // interval_ms)

    def _drain_batches(self, operation: Callable[[int], int], *, limit: int) -> bool:
        deadline = time.monotonic() + self._round_budget
        for _ in range(8):
            if self._stop_event.is_set():
                return False
            if operation(limit) < limit:
                return False
            if time.monotonic() >= deadline:
                break
        return True

    def _record_error(self, operation: str, error: Exception) -> None:
        kind = type(error).__name__
        with self._state_lock:
            self._state[f'{operation}_error'] = kind
            watermark = 'oldest_expired_ms' if operation == 'recover' else 'oldest_purgeable_ms'
            self._state[watermark] = None
        _LOGGER.error('queue_maintenance_failed', extra={
            'event': 'queue_maintenance_failed', 'operation': operation, 'error_type': kind,
            'action': 'check_database_then_resume_on_next_tick',
        })

    def stop(self) -> None:
        self._stop_event.set()
