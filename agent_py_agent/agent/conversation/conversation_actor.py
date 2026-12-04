"""可重建的命令序列器：邮箱短门只改内存，业务提交仍由调用线程在 T 内完成。"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from sys import getsizeof

from ..concurrency import DurableDaemonThreadPoolExecutor
from ..concurrency.lock_order import note_handler_overrun

# 单条邮箱处理超过50毫秒只记诊断，严格测试将其视为阻塞处理器。
ACTOR_HANDLER_BUDGET_MS = 50


@dataclass(frozen=True)
class Command:
    owner_key: str
    conversation_key: str
    request_id: str = ""
    attempt_id: str = ""
    epoch: int = 0
    seq: int = 0


class Admit(Command):
    pass


class Steer(Command):
    pass


class Stop(Command):
    pass


class TurnFinished(Command):
    pass


@dataclass(frozen=True)
class Recover(Command):
    exit_proof: bool = False
    previous_attempt: tuple | None = None


@dataclass(frozen=True)
class ActorDecision:
    seq: int = 0
    action: str = ""
    expected_seq: int = 0


class ActorCurrency(Enum):
    CURRENT = auto()
    LOCK_BUSY = auto()
    SUPERSEDED = auto()
    ACTIVE_VERSION_ADVANCED = auto()
    STOP_PENDING_OR_ACCEPTED = auto()


class ConversationSequencer:
    def __init__(self):
        self._lock = threading.Lock()
        self._conversations: dict[str, _Mailbox] = {}
        self._next_sequence = 0

    def _box(self, key):
        return self._conversations.setdefault(key, _Mailbox())

    def _stamp(self, box, msg):
        if msg.seq:
            box.seq = max(box.seq, msg.seq)
            self._next_sequence = max(self._next_sequence, msg.seq)
            return msg
        self._next_sequence += 1
        box.seq = self._next_sequence
        return replace(msg, seq=box.seq)

    def _advance_version(self, box):
        # 排队命令可能晚于新控制完成；提交版本另取新序号，不能倒退或复活旧决策。
        self._next_sequence += 1
        box.version = self._next_sequence

    def decide(self, msg) -> ActorDecision:
        if not self._lock.acquire(blocking=False):
            return ActorDecision(0, "retry", -1)
        try:
            box = self._box(msg.conversation_key)
            command = self._stamp(box, msg)
            action = self._apply(box, command)
            return ActorDecision(command.seq, action, -1 if action == "stale" else box.version)
        finally:
            self._lock.release()

    def _apply(self, box, msg):
        target = (msg.request_id, msg.attempt_id, msg.epoch)
        if isinstance(msg, (Stop, Steer)):
            if box.inflight.get(message_key(msg)) == msg.seq:
                box.inflight.pop(message_key(msg))
            if msg.seq < max(box.control_seq, box.version):
                return "stale"
            box.control_seq = msg.seq
            self._advance_version(box)
            if isinstance(msg, Stop):
                stopped = msg.request_id or (box.active[0] if box.active else "")
                if stopped:
                    box.stopped.add(stopped)
                if box.active is None:
                    return "run_leftover_cleanup"
                if not msg.request_id or box.active[0] == msg.request_id:
                    box.state = "stopping"
                return "stop"
            return "steer" if box.active is not None and box.state == "running" else "rejected"
        if isinstance(msg, TurnFinished):
            if box.active == target:
                box.active, box.state = None, "idle"
                self._advance_version(box)
                return "finished"
            return "ignored"
        if isinstance(msg, Recover):
            if (not msg.exit_proof or box.controls or box.inflight
                    or box.active is not None and box.active != msg.previous_attempt):
                return "require_exit_proof"
            if msg.request_id in box.stopped:
                return "rejected"
            box.active, box.state = target, "running"
            self._advance_version(box)
            return "admit"
        if isinstance(msg, Admit):
            if msg.request_id in box.stopped:
                return "rejected"
            provisional = box.active is not None and box.active[0] == msg.request_id and not box.active[1]
            if box.controls or box.inflight or (box.active is not None and box.active != target and not provisional):
                return "defer"
            if box.state == "stopping":
                return "rejected"
            if box.active == target:
                return "already_running"
            box.active, box.state = target, "running"
            self._advance_version(box)
            return "admit"
        raise TypeError("unknown conversation command")

    def check_currency(
        self, conversation_key: str, expected_seq: int, *, target: tuple[str, str, int] | None = None,
    ) -> ActorCurrency:
        if expected_seq < 0:
            return ActorCurrency.SUPERSEDED
        if not self._lock.acquire(blocking=False):
            return ActorCurrency.LOCK_BUSY
        try:
            box = self._conversations.get(conversation_key)
            if box is None or (target is not None and box.active != target):
                return ActorCurrency.SUPERSEDED
            if target is not None and target[0] in box.stopped:
                return ActorCurrency.STOP_PENDING_OR_ACCEPTED
            if box.version == expected_seq:
                return ActorCurrency.CURRENT
            if target is not None:
                return ActorCurrency.ACTIVE_VERSION_ADVANCED
            return ActorCurrency.SUPERSEDED
        finally:
            self._lock.release()

    def check_still_current(self, conversation_key: str, expected_seq: int) -> bool:
        return self.check_currency(conversation_key, expected_seq) is ActorCurrency.CURRENT

    def enqueue(self, msg):
        envelope, previous = self.put(msg)
        if previous is not None and not previous.result.done():
            previous.result.set_result(ActorDecision(previous.command.seq, "superseded", -1))
        return envelope.command

    def put(self, msg, handler=None):
        """消息、回调、回执同槽绑定；Future回调只能在短门外触发。"""
        with self._lock:
            box = self._box(msg.conversation_key)
            if isinstance(msg, Stop) and not msg.request_id and box.active is not None:
                msg = replace(msg, request_id=box.active[0])
            msg = self._stamp(box, msg)
            queue = box.controls if isinstance(msg, (Stop, Steer)) else box.work
            key = message_key(msg)
            previous = queue.get(key)
            if previous is not None and previous.command.seq > msg.seq:
                return previous, None
            envelope = _Envelope(msg, handler)
            queue[key] = envelope
            if isinstance(msg, (Stop, Steer)):
                # 控制一经接收即成为顺序屏障，不允许 Future.cancel 绕过提交义务。
                envelope.result.set_running_or_notify_cancel()
                box.control_seq = max(box.control_seq, msg.seq)
                box.version = max(box.version, msg.seq)
                if isinstance(msg, Stop) and msg.request_id:
                    box.stopped.add(msg.request_id)
            return envelope, previous

    def pop(self, conversation_key):
        with self._lock:
            box = self._box(conversation_key)
            queue = box.controls if box.controls else box.work
            if not queue:
                return None
            msg = queue.popitem(last=False)[1].command
            if isinstance(msg, (Stop, Steer)):
                box.inflight[message_key(msg)] = msg.seq
            return msg

    def take_decision(self, conversation_key, *, control_only=False):
        """出队及状态应用在同一个短门内，控制不留越过窗口。"""
        if not self._lock.acquire(blocking=False):
            return None, ActorDecision(0, "retry", -1)
        try:
            box = self._conversations.get(conversation_key)
            if box is None:
                return None, None
            queue = box.controls if control_only or box.controls else box.work
            if not queue:
                return None, None
            envelope = queue.popitem(last=False)[1]
            if not isinstance(envelope.command, (Stop, Steer)) and not envelope.result.set_running_or_notify_cancel():
                self._drop_empty_projection(conversation_key, box)
                return envelope, ActorDecision(envelope.command.seq, "cancelled", -1)
            action = self._apply(box, envelope.command)
            self._drop_empty_projection(conversation_key, box)
            return envelope, ActorDecision(envelope.command.seq, action, -1 if action == "stale" else box.version)
        finally:
            self._lock.release()

    def settle_known_execution(self, msg: TurnFinished):
        """已知执行体退出是收尾责任，不能因普通邮箱容量而丢失。"""
        target = (msg.request_id, msg.attempt_id, msg.epoch)
        with self._lock:
            box = self._conversations.get(msg.conversation_key)
            if box is None or box.controls or box.inflight:
                return None
            if box.active != target and msg.request_id not in box.stopped:
                return None
            command = self._stamp(box, msg)
            action = self._apply(box, command)
            return ActorDecision(command.seq, action, box.version)

    def _drop_empty_projection(self, key, box):
        if not (box.version or box.active or box.controls or box.work or box.inflight or box.stopped):
            self._conversations.pop(key, None)

    def has_pending(self, key, *, control_only=False):
        with self._lock:
            box = self._conversations.get(key)
            return box is not None and bool(box.controls or (not control_only and box.work))

    def discard(self, envelope):
        with self._lock:
            msg = envelope.command
            box = self._box(msg.conversation_key)
            queue = box.controls if isinstance(msg, (Stop, Steer)) else box.work
            if queue.get(message_key(msg)) is envelope:
                queue.pop(message_key(msg))
            self._drop_empty_projection(msg.conversation_key, box)

    def retire_terminal(self, conversation_key, request_id):
        """只消费调用方已确认的canonical终态；不以计时淘汰未结tombstone。"""
        with self._lock:
            box = self._conversations.get(conversation_key)
            if box is None:
                return
            box.stopped.discard(request_id)
            if box.active is None and not (box.controls or box.work or box.inflight or box.stopped):
                self._conversations.pop(conversation_key)

    def snapshot(self, conversation_key):
        with self._lock:
            box = self._conversations.get(conversation_key) or _Mailbox()
            return {"state": box.state, "active": box.active, "seq": box.seq,
                    "controls": len(box.controls), "queued": len(box.work)}

    def rebuild(self, durable_commands):
        """调用方只传已核durable活跃集；恢复仍须原退出证明。"""
        for command in durable_commands:
            self.decide(command)


@dataclass
class _Mailbox:
    seq: int = 0
    control_seq: int = 0
    version: int = 0
    active: tuple | None = None
    state: str = "idle"
    stopped: set[str] = field(default_factory=set)
    controls: OrderedDict = field(default_factory=OrderedDict)
    work: OrderedDict = field(default_factory=OrderedDict)
    inflight: dict = field(default_factory=dict)


def message_key(msg):
    return ((type(msg), msg.request_id) if isinstance(msg, (Stop, Steer))
            else (type(msg), msg.request_id, msg.attempt_id, msg.epoch))


@dataclass
class _Envelope:
    command: Command
    handler: object = None
    result: Future = field(default_factory=Future)


class MailboxCapacityError(RuntimeError):
    """准入失败发生在写入邮箱前，等待已有消息处理后可重新提交。"""

    code = "CONVERSATION_MAILBOX_FULL"
    side_effects = "not_started"

    def __init__(self, scope, lane, count_limit, byte_limit):
        self.scope = scope
        self.lane = lane
        super().__init__(f"{self.code}: {scope}/{lane} 邮箱已满（{count_limit} 条、{byte_limit} 字节）；"
                         "未接收本消息。等待队列腾出空间后重试，超大消息须缩小后重试。")


# 注册的回调只接收小型身份信封。回调自己持有的业务数据须在其所属存储计费。
_MAILBOX_LIMITS = {
    "work": ((1024, 4 << 20), (128, 512 << 10), (32, 128 << 10)),
    "control": ((256, 1 << 20), (32, 128 << 10), (8, 32 << 10)),
}


def _mailbox_charge(msg):
    size = 512 + sum(getsizeof(value) for value in (
        msg.owner_key, msg.conversation_key, msg.request_id, msg.attempt_id, msg.epoch, msg.seq,
    ))
    if isinstance(msg, Recover) and msg.previous_attempt is not None:
        size += sum(map(getsizeof, msg.previous_attempt))
    lane = "control" if isinstance(msg, (Stop, Steer)) else "work"
    keys = ((lane,), (lane, msg.owner_key), (lane, msg.owner_key, msg.conversation_key))
    return size, keys


class ActorScheduler:
    """按会话排空，控制可走独立执行槽；Durable 命令仍由业务提交门持久化。"""

    def __init__(self, *, workers: int, sequencer=None):
        self.sequencer = sequencer if sequencer is not None else ConversationSequencer()
        self._executor = DurableDaemonThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="conversation-mailbox", idle_timeout_seconds=0.1)
        self._control_executor = DurableDaemonThreadPoolExecutor(max_workers=1, thread_name_prefix="conversation-control")
        self._lock = threading.Lock()
        self._scheduled: set[tuple[str, bool]] = set()
        self._runners: dict[tuple[str, bool], object] = {}
        self._closed = False
        self._pending_results: set[Future] = set()
        self._usage: dict[tuple, tuple[int, int]] = {}
        self._charges: dict[Future, tuple] = {}
        self._cancellations: dict[Future, threading.Event] = {}
        self.slow_handlers = 0

    def _schedule_locked(self, key, control_only):
        slot = (key, control_only)
        token = object()
        self._scheduled.add(slot)
        self._runners[slot] = token
        executor = self._control_executor if control_only else self._executor
        try:
            executor.submit(self._drain, slot, token)
        except BaseException:
            self._scheduled.discard(slot)
            self._runners.pop(slot, None)
            raise

    def _reserve_locked(self, charge):
        size, keys = charge
        for scope, key, (count_limit, byte_limit) in zip(
            ("global", "owner", "conversation"), keys, _MAILBOX_LIMITS[keys[0][0]]
        ):
            count, used = self._usage.get(key, (0, 0))
            if count >= count_limit or used + size > byte_limit:
                raise MailboxCapacityError(scope, key[0], count_limit, byte_limit)
        for key in keys:
            count, used = self._usage.get(key, (0, 0))
            self._usage[key] = count + 1, used + size

    def _release_charge_locked(self, charge):
        size, keys = charge
        for key in keys:
            count, used = self._usage[key]
            if count == 1:
                del self._usage[key]
            else:
                self._usage[key] = count - 1, used - size

    def _release_result_locked(self, result):
        charge = self._charges.pop(result, None)
        if charge is not None:
            self._release_charge_locked(charge)
        self._pending_results.discard(result)

    def _settle_if_known(self, msg, handler):
        with self._lock:
            if self._closed:
                raise RuntimeError("conversation scheduler is closed")
            decision = self.sequencer.settle_known_execution(msg)
        if decision is None:
            return None
        result = Future()
        try:
            if handler is not None:
                handler(replace(msg, seq=decision.seq), decision)
        except BaseException as error:
            result.set_exception(error)
        else:
            result.set_result(decision)
        return result

    def post(self, msg, *, handler=None, cancellable_handler: Callable | None = None):
        """可取消的 I/O 回调接收 Event，取消后仍由回调清理它自己的资源。"""
        if handler is not None and cancellable_handler is not None:
            raise TypeError("Specify handler or cancellable_handler, not both")
        if isinstance(msg, TurnFinished) and cancellable_handler is None:
            settlement = self._settle_if_known(msg, handler)
            if settlement is not None:
                return settlement
        if cancellable_handler is not None:
            cancelled = threading.Event()

            def handler(command, decision):
                if not cancelled.is_set():
                    cancellable_handler(command, decision, cancelled)

        previous = None
        charge = _mailbox_charge(msg)
        try:
            with self._lock:
                if self._closed:
                    raise RuntimeError("conversation scheduler is closed")
                self._reserve_locked(charge)
                control = isinstance(msg, (Stop, Steer))
                key = msg.conversation_key
                control_only = control and ((key, True) in self._scheduled or ("work",) in self._usage)
                try:
                    if (key, control_only) not in self._scheduled:
                        # 执行器需先接收排空者，失败时控制还未写入墓碑或版本屏障。
                        self._schedule_locked(key, control_only)
                    envelope, previous = self.sequencer.put(msg, handler)
                except BaseException:
                    self._release_charge_locked(charge)
                    raise
                if envelope.result in self._pending_results:
                    self._release_charge_locked(charge)
                    return envelope.result
                self._charges[envelope.result] = charge
                self._pending_results.add(envelope.result)
                if cancellable_handler is not None:
                    self._cancellations[envelope.result] = cancelled
        finally:
            if previous is not None:
                with self._lock:
                    self._release_result_locked(previous.result)
                    self._cancellations.pop(previous.result, None)
                if previous.result.running() or previous.result.set_running_or_notify_cancel():
                    previous.result.set_result(ActorDecision(previous.command.seq, "superseded", -1))
        return envelope.result

    def request_cancel(self, result: Future) -> bool:
        with self._lock:
            event = self._cancellations.get(result)
            if event is None:
                return False
            event.set()
            return True

    def _drain(self, slot, token):
        key, control_only = slot
        with self._lock:
            # submit 可能入队后才抛错；失败代次不能领取后来消息。
            if self._runners.get(slot) is not token:
                return
        while True:
            envelope = None
            continue_here = False
            try:
                if control_only:
                    envelope, decision = self.sequencer.take_decision(key, control_only=True)
                else:
                    envelope, decision = self.sequencer.take_decision(key)
                if envelope is not None and not envelope.result.cancelled():
                    started = time.monotonic()
                    try:
                        if envelope.handler is not None and decision.action != "stale":
                            envelope.handler(envelope.command, decision)
                    finally:
                        if (time.monotonic() - started) * 1000 > ACTOR_HANDLER_BUDGET_MS:
                            with self._lock:
                                self.slow_handlers += 1
                            note_handler_overrun()
                    with self._lock:
                        self._release_result_locked(envelope.result)
                        self._cancellations.pop(envelope.result, None)
                    envelope.result.set_result(decision)
            except BaseException as error:
                if envelope is not None and not envelope.result.done():
                    with self._lock:
                        self._release_result_locked(envelope.result)
                        self._cancellations.pop(envelope.result, None)
                    envelope.result.set_exception(error)
                else:
                    raise
            finally:
                with self._lock:
                    if envelope is not None:
                        self._release_result_locked(envelope.result)
                        self._cancellations.pop(envelope.result, None)
                    if self._runners.get(slot) is token:
                        self._runners.pop(slot)
                        self._scheduled.discard(slot)
                        if self.sequencer.has_pending(key, control_only=control_only):
                            try:
                                self._schedule_locked(key, control_only)
                            except Exception:
                                # 交接失败仍由本 worker 排空，直到完成已经接受的消息。
                                self._runners[slot] = token
                                self._scheduled.add(slot)
                                continue_here = True
            if not continue_here:
                return

    def close(self, *, wait=False):
        with self._lock:
            self._closed = True
            pending = tuple(self._pending_results)
            if not wait:
                for event in self._cancellations.values():
                    event.set()
        if wait:
            for result in pending:
                try:
                    result.result()
                except BaseException:
                    # 原 Future 向提交者报错；其它资源仍须清理。
                    pass
        # wait=False 的执行器也要由最后一轮排空；停止再提交时，失败路径保留原清理者。
        self._executor.shutdown(wait=wait)
        self._control_executor.shutdown(wait=wait)
