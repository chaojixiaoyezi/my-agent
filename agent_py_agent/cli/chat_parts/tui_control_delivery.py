# LLM: 原持久 outbox 与 claim 仍是唯一投递事实；普通控制、未绑定停止、会话设置和状态查询各用一个线程。
# 模块用途: 对账控制命令并隔离模型/档位选择与慢控制，断线后沿原身份继续。
from __future__ import annotations

"""LLM: Persist TUI slash controls until their Gateway operation receipt is resolved.

模块用途: 在 TUI 发送 `/stop`、`/compact`、`/btw` 等控制命令前保存稳定消息 ID，
断线后用同一 ID 重试，拿到 operation_id 后只读查询，避免用户重按命令造成第二次副作用。
"""

import hashlib
import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from ...agent.conversation.control_commands import (
    ConversationControlResult,
    control_retry_notice,
    unreadable_stop_message,
)
from ...agent.gateway_parts.durable_commit import reaffirm_durable_commit, sync_moved_source
from ...agent.gateway_parts.io import (
    locked_file_transition,
    read_json_file_report,
    write_json_file_atomic,
)
from .control_runtime import (
    CONTROL_RETRY_WINDOW_SECONDS,
    CONTROL_SETTLED_STATES,
    control_result_needs_poll,
    control_retry_delay,
    is_transient_control_contention,
)

_CONTROL_OUTBOX_SCHEMA = "tui_control_operation_outbox.v1"
_THREAD_BOUND_OUTBOX_SCHEMA = "tui_thread_bound_control_outbox.v2"


class ControlRetryNotice(RuntimeError):
    """网关明确拒收时可直接展示的重试说明。"""


class ControlWriteUnconfirmed(RuntimeError):
    def __init__(self, cause: Exception):
        self.error_code = getattr(cause, "error_code", type(cause).__name__)
        self.effect_outcome = getattr(cause, "effect_outcome", "unknown")
        super().__init__(f"TUI 控制写入未确认（{self.error_code}）")


# LLM: One row freezes the exact command plus expected turn or manual-Compact target observed at
# Enter/Esc time. Retry timing and operation id are transport state; neither may alter identity.
# 类用途: 保存一条尚未完成对账的 TUI 控制命令、精确目标和稳定身份。
@dataclass(frozen=True)
class TuiControlOperationEntry:
    message_id: str
    command_text: str
    command_kind: str
    expected_turn_id: str = ""
    target_control_message_id: str = ""
    operation_id: str = ""
    attempts: int = 0
    next_attempt_at: float = 0.0
    expected_execution: dict | None = None
    sequence: int = 0
    model_payload: dict | None = None
    stop_expires_at: float | None = None
    stop_outcome_unknown: bool = False
    retry_notice_sent: bool = False
    setting_expires_at: float | None = None

    def __post_init__(self):
        if self.setting_expires_at is None and self.command_kind in {"model", "effort"} and is_session_setting(self):
            object.__setattr__(self, "setting_expires_at", time.time() + CONTROL_RETRY_WINDOW_SECONDS)
        if self.command_kind == "stop" and not self.operation_id and self.stop_expires_at is None:
            from ...agent.gateway_parts.stop_convergence import STOP_CONVERGENCE_DEADLINE_SECONDS

            # 从用户发起时计时，排队、保存重试和重启都不能延长这次停止的有效期。
            object.__setattr__(self, "stop_expires_at", time.time() + STOP_CONVERGENCE_DEADLINE_SECONDS)

    @property
    def thread_bound(self) -> bool:
        return self.model_payload is not None and "expected_thread_id" in self.model_payload

    # LLM: Serialization is complete enough to replay the same POST or switch to read-only GET.
    # 函数用途: 把控制 outbox 行转换成持久 JSON 字典。
    def to_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id,
            "command_text": self.command_text,
            "command_kind": self.command_kind,
            "expected_turn_id": self.expected_turn_id,
            "expected_execution": self.expected_execution,
            "target_control_message_id": self.target_control_message_id,
            "operation_id": self.operation_id,
            "attempts": self.attempts,
            **({"retry_notice_sent": True} if self.retry_notice_sent else {}),
            "next_attempt_at": self.next_attempt_at,
            **({"setting_expires_at": self.setting_expires_at} if self.setting_expires_at is not None else {}),
            "sequence": self.sequence,
            "model_payload": self.model_payload,
            **({"stop_expires_at": self.stop_expires_at} if self.stop_expires_at is not None else {}),
            **({"stop_outcome_unknown": True} if self.stop_outcome_unknown else {}),
        }

    # LLM: Missing identity/content is corruption; a partial row is never retried with defaults.
    # 函数用途: 从 JSON 校验并恢复一条 TUI 控制 outbox 行。
    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> TuiControlOperationEntry:
        from ...agent.gateway_parts.execution_target import GatewayExecutionTarget

        try:
            attempts = max(0, int(payload.get("attempts") or 0))
            next_attempt_at = max(0.0, float(payload.get("next_attempt_at") or 0.0))
        except (TypeError, ValueError) as exc:
            raise ValueError("TUI control outbox retry state is invalid") from exc
        # 旧版未绑定行无法证明年龄，不能按重启时间重新授予停止权。
        kind = str(payload.get("command_kind") or "").strip()
        operation = str(payload.get("operation_id") or "").strip()
        expires = payload.get("stop_expires_at") if kind == "stop" else None
        if kind == "stop":
            if type(expires) not in (int, float) or not math.isfinite(expires):
                expires = 0.0
            if not operation:
                next_attempt_at = min(next_attempt_at, expires)
        setting_deadline = payload.get("setting_expires_at") if kind in {"model", "effort"} else None
        if setting_deadline is not None:
            if type(setting_deadline) not in (int, float) or not math.isfinite(setting_deadline):
                raise ValueError("TUI setting retry deadline is invalid")
            next_attempt_at = min(next_attempt_at, setting_deadline)
        entry = cls(
            setting_expires_at=setting_deadline,
            stop_expires_at=expires,
            retry_notice_sent=payload.get("retry_notice_sent") is True,
            stop_outcome_unknown=payload.get("stop_outcome_unknown") is True or expires == 0.0,
            message_id=str(payload.get("message_id") or "").strip(),
            command_text=str(payload.get("command_text") or "").strip(),
            command_kind=kind,
            expected_turn_id=str(payload.get("expected_turn_id") or "").strip(),
            expected_execution=payload.get("expected_execution"),
            target_control_message_id=str(
                payload.get("target_control_message_id") or ""
            ).strip(),
            operation_id=operation,
            attempts=attempts,
            next_attempt_at=next_attempt_at,
            sequence=max(0, int(payload.get("sequence") or 0)),
            model_payload=payload.get("model_payload"),
        )
        if not entry.message_id or not entry.command_text or not entry.command_kind:
            raise ValueError("TUI control outbox entry is invalid")
        if entry.model_payload is not None:
            data = entry.model_payload
            if (not isinstance(data, dict) or set(data) - {"profile_id", "expected_revision", "expected_thread_id"}
                    or entry.command_kind != "model" or entry.command_text != f"/model {data.get('profile_id')}"
                    or not isinstance(data.get("profile_id"), str)):
                raise ValueError("TUI model selection input is invalid")
            if "expected_thread_id" in data and (not isinstance(data["expected_thread_id"], str) or not data["expected_thread_id"]):
                raise ValueError("TUI model selection thread is invalid")
        if entry.expected_execution is not None:
            target = GatewayExecutionTarget.from_dict(entry.expected_execution)
            if target is None or target.turn_id != entry.expected_turn_id:
                raise ValueError("TUI control execution binding is invalid")
        return entry


# 未绑定停止不排在慢控制请求之后；精确 Compact 停止的一次抢发也共用同一持久行和领取权。
class TuiControlOperationReconciler:
    def __init__(
        self,
        *,
        path: Path,
        submit: Callable[[TuiControlOperationEntry], ConversationControlResult],
        status: Callable[[str], ConversationControlResult],
        on_restore: Callable[[TuiControlOperationEntry], None],
        on_complete: Callable[[TuiControlOperationEntry, ConversationControlResult], None],
        on_terminal_unknown: Callable[
            [TuiControlOperationEntry, ConversationControlResult], None
        ],
        on_conflict: Callable[[TuiControlOperationEntry], None],
        on_error: Callable[[BaseException], None],
        stop_event: threading.Event,
        initial_delay: float,
        maximum_delay: float,
        idle_delay: float = 0.0,
    ) -> None:
        self.path = Path(path)
        self.submit = submit
        self.status = status
        self.on_complete = on_complete
        self.on_terminal_unknown = on_terminal_unknown
        self.on_conflict = on_conflict
        self.on_error = on_error
        self.stop_event = stop_event
        self.initial_delay = max(0.05, float(initial_delay))
        self.maximum_delay = max(self.initial_delay, float(maximum_delay))
        # 通道无任何待办行时的等待上限；入队与停止仍立即唤醒，未传时与原 maximum_delay 相同。
        self.idle_delay = max(self.maximum_delay, float(idle_delay or 0))
        self._wake = threading.Event()
        self._settings_wake = threading.Event()
        self._status_wake = threading.Event()
        self._lock = threading.RLock()
        self._inflight_message_ids: set[str] = set()
        self._unconfirmed_message_ids: set[str] = set()
        self._live_status_entries: dict[str, TuiControlOperationEntry] = {}
        self._worker: threading.Thread | None = None
        self._stop_worker: threading.Thread | None = None
        self._stop_due = False
        self._settings_worker: threading.Thread | None = None
        self._status_worker: threading.Thread | None = None
        from .tui_setting_enqueue import SettingEnqueuer

        self._setting_enqueuer = SettingEnqueuer(self)
        restored = {}
        try:
            with self._lock, locked_file_transition(self._transition_path()):
                entries = self._read_entries_locked()
                restored = {
                    key: entry for key, entry in entries.items() if entry.command_kind != "status"
                }
                if len(restored) != len(entries):
                    self._write_entries_locked(restored, thread_bound=False)
        except Exception as exc:
            self.on_error(exc)
        for entry in restored.values():
            on_restore(entry)
        if restored or self.path.exists() or self._thread_bound_path().exists():
            self._ensure_worker_started()

    # LLM: Persist-before-send and same-id comparison prevent a second command from borrowing a
    # durable operation identity after response loss. A local start projection may run only after
    # the row is durable and while both transition locks still exclude every dispatcher.
    # 函数用途: 保存一条新控制命令，在派发前原子发布可选开始状态，再唤醒统一对账线程。
    def enqueue(
        self,
        entry: TuiControlOperationEntry,
        *,
        on_persisted_before_dispatch: Callable[
            [TuiControlOperationEntry], None
        ]
        | None = None,
    ) -> None:
        entry = TuiControlOperationEntry.from_dict(entry.to_dict())
        callback_error: Exception | None = None
        persisted = False
        try:
            with self._lock, locked_file_transition(self._transition_path()):
                entries = self._read_entries_locked()
                existing = entries.get(entry.message_id)
                if existing is not None and _control_entry_identity(existing) != _control_entry_identity(entry):
                    raise ValueError("TUI control message id was reused with different input")
                saved = existing or replace(entry,
                    sequence=max((row.sequence for row in entries.values()), default=0) + 1)
                entries[entry.message_id] = saved
                try:
                    self._write_entries_locked(entries, thread_bound=entry.thread_bound)
                except Exception as exc:
                    # 原子替换后、目录同步前也可能报错，不能把读得到的行当成已持久化。
                    error = ControlWriteUnconfirmed(exc)
                    if error.effect_outcome != "not_started":
                        self._unconfirmed_message_ids.add(entry.message_id)
                    raise error from exc
                persisted = True
                if entry.command_kind == "status" and (
                    existing is None or entry.message_id in self._unconfirmed_message_ids
                ):
                    self._live_status_entries[entry.message_id] = saved
                self._unconfirmed_message_ids.discard(entry.message_id)
                if on_persisted_before_dispatch is not None:
                    on_persisted_before_dispatch(saved)
        except Exception as exc:
            if not persisted:
                raise
            callback_error = exc
        if callback_error is not None:
            self.on_error(callback_error)
        try:
            self._ensure_worker_started()
            if entry.target_control_message_id:
                self._dispatch_urgent(saved)
        except Exception as exc:
            self.on_error(exc)
        finally:
            self._wake.set()
            self._settings_wake.set()
            if entry.command_kind == "status":
                self._status_wake.set()
            if _unbound_stop(saved):
                # 复用落盘队列的条件；独立标记防止普通车道先清掉唤醒信号。
                with self._setting_enqueuer.condition:
                    self._stop_due = True
                    self._setting_enqueuer.condition.notify_all()

    # LLM: 只允许本会话设置进入后台持久化，不把所有控制扩成异步；此返回不表示已经落盘或服务器已保存。
    # 函数用途: 把设置交给一个有界后台保存队列，立即归还输入线程。
    def enqueue_setting(self, entry):
        if not is_session_setting(entry):
            raise ValueError("不是会话设置")
        self._setting_enqueuer.submit(entry)

    # LLM: 按键入口只做有界内存接纳；后台仍调用同一 enqueue，callback 只在原持久写成功后执行。
    # 函数用途: 让其他控制也不等待设置持有的 outbox 磁盘锁。
    def enqueue_background(self, entry, callback=None):
        self._setting_enqueuer.submit(entry, callback)

    def close_and_drain(self):
        if self.stop_event.is_set():
            self._wake.set()
            self._settings_wake.set()
            self._status_wake.set()
        return self._setting_enqueuer.close_and_drain()

    # 每个通道只有一个线程，状态查询与写操作互不占用运输线程。
    def _ensure_worker_started(self) -> None:
        with self._lock:
            if self.stop_event.is_set():
                return
            for attr, name, wake, select in (
                ("_worker", "control", self._wake,
                 lambda: [row for row in _lane_entries(self._read_entries(), False) if not _unbound_stop(row)]),
                ("_stop_worker", "stop", None,
                 lambda: sorted((row for row in self._read_entries().values() if _unbound_stop(row)),
                                key=lambda row: row.sequence)),
                ("_settings_worker", "setting", self._settings_wake,
                 lambda: _lane_entries(self._read_entries(), True)),
                ("_status_worker", "status", self._status_wake, self._status_entries),
            ):
                if name == "status" and not self._live_status_entries:
                    continue
                worker = getattr(self, attr)
                if worker is not None and worker.is_alive():
                    continue
                worker = threading.Thread(
                    target=self._run,
                    args=(wake, select),
                    name=f"tui-{name}-reconciler-{self.path.stem[-8:]}",
                    daemon=True,
                )
                worker.start()
                setattr(self, attr, worker)

    def _status_entries(self) -> list[TuiControlOperationEntry]:
        # 另一个 TUI 打开同一会话并清理历史行时，当前 TUI 仍能完成自己发起的查询。
        with self._lock:
            return list(self._live_status_entries.values())

    # 函数用途: 按原退避循环处理各通道可派发的行。
    def _run(
        self, wake: threading.Event | None,
        select: Callable[[], list[TuiControlOperationEntry]],
    ) -> None:
        while not self.stop_event.is_set():
            try:
                entries = select()
                now = time.time()
                due = [entry for entry in entries if entry.next_attempt_at <= now]
                for entry in due[:32]:
                    if self.stop_event.is_set():
                        return
                    if self._claim_entry(entry.message_id):
                        self._reconcile_claimed(entry)
                remaining = select()
                cap = self.maximum_delay if remaining else self.idle_delay
                next_due = min(
                    (entry.next_attempt_at for entry in remaining),
                    default=now + cap,
                )
                timeout = max(0.05, min(cap, next_due - time.time()))
            except Exception as exc:
                self.on_error(exc)
                timeout = min(self.maximum_delay, max(self.initial_delay, 0.25))
            if wake is None:
                with self._setting_enqueuer.condition:
                    self._setting_enqueuer.condition.wait_for(lambda: self._stop_due or self.stop_event.is_set(), timeout)
                    self._stop_due = False
            else:
                wake.wait(timeout)
                wake.clear()

    # LLM: The urgent lane is allowed only for a structured exact Compact target. It performs one
    # normal reconciliation attempt after the durable row exists; retry/backoff ownership remains
    # with the stop worker and no fresh operation identity is ever generated.
    # 函数用途: 立即派发一次精确 Compact 停止，避免它排在仍阻塞的 Compact 请求后面。
    def _dispatch_urgent(self, entry: TuiControlOperationEntry) -> None:
        if self.stop_event.is_set() or not self._claim_entry(entry.message_id):
            return
        threading.Thread(
            target=self._reconcile_claimed,
            args=(entry,),
            name=f"tui-control-interrupt-{entry.message_id[-8:]}",
            daemon=True,
        ).start()

    # LLM: General and urgent lanes share one in-process claim per durable message id so callback,
    # removal, POST and status GET cannot run twice concurrently for the same control operation.
    # 函数用途: 尝试领取一条控制消息的本次对账权。
    def _claim_entry(self, message_id: str) -> bool:
        with self._lock:
            if message_id in self._inflight_message_ids or message_id in self._unconfirmed_message_ids:
                return False
            self._inflight_message_ids.add(message_id)
            return True

    # LLM: Every claimed reconciliation releases its in-process claim in finally and wakes the
    # normal worker, allowing a transport-unknown urgent attempt to continue its persisted retry.
    # 函数用途: 执行一次已领取的对账并在结束后恢复普通退避调度。
    def _reconcile_claimed(self, entry: TuiControlOperationEntry) -> None:
        try:
            self._reconcile_one(entry)
        except Exception as exc:  # noqa: BLE001 - durable row remains for the normal retry lane
            try:
                self.on_error(exc)
            finally:
                # Outbox file locks have already unwound; wait a bounded backoff while keeping
                # the in-memory claim so failure recovery does not hot-spin.
                self.stop_event.wait(self.maximum_delay)
        finally:
            with self._lock:
                self._inflight_message_ids.discard(entry.message_id)
            self._wake.set()
            self._settings_wake.set()

    # LLM: A known operation id irrevocably switches the row to GET-only reconciliation. Completed,
    # terminal_unknown, conflict, and rejected are structural states, not inferred from message text.
    # 函数用途: 对账一条控制命令并按服务端结构化状态完成或继续退避。
    def _reconcile_one(self, entry: TuiControlOperationEntry) -> None:
        if entry.command_kind in {"steer", "stop"} and not entry.operation_id:
            with self._lock, locked_file_transition(self._transition_path()):
                current = self._read_entries_locked().get(entry.message_id)
                if current is None:
                    return
                if _control_entry_identity(current) != _control_entry_identity(entry):
                    raise ValueError("TUI control outbox identity changed before dispatch")
                entry = current
                if not entry.operation_id:
                    # 另一个进程可能在替换后、同步目录前退出。确认同一行仍可恢复再发首次 POST。
                    reaffirm_durable_commit(self.path, "state")
        if entry.setting_expires_at is not None and time.time() >= entry.setting_expires_at:
            result = ConversationControlResult(
                entry.command_kind, False, "两分钟内未能确认设置是否生效，已停止重试。请先核对当前设置，再决定是否重新设置。",
                operation_id=entry.operation_id, delivery_status="unknown", control_state="terminal_unknown",
            )

            def expired():
                self._setting_enqueuer.results.complete(entry, result)
                self.on_terminal_unknown(entry, result)

            self._finish(entry, expired, require_current=True)
            return
        if entry.command_kind == "stop" and not entry.operation_id and time.time() >= entry.stop_expires_at:
            self._expire_stop(entry)
            return
        if entry.command_kind == "status":
            # 先消费本次查询资格，收尾写盘失败也不会再次请求或重复显示旧卡。
            with self._lock:
                if self._live_status_entries.pop(entry.message_id, None) is None:
                    return
        try:
            result = self.status(entry.operation_id) if entry.operation_id else self.submit(entry)
        except Exception:
            result = ConversationControlResult(
                entry.command_kind,
                False,
                "控制操作状态暂时无法确认。",
                control_state="transport_unknown",
            )
        if entry.command_kind == "status" and result.control_state not in CONTROL_SETTLED_STATES:
            self._finish(entry, lambda: self.on_terminal_unknown(entry, result))
            return
        operation_id = str(result.operation_id or entry.operation_id).strip()
        if result.control_state in CONTROL_SETTLED_STATES and not control_result_needs_poll(result):
            self._setting_enqueuer.results.complete(entry, result)
        # S1-4（D-4）：physical_exit_unconfirmed 是 stop 的结论（取消已送达、退出未能确认），与完成一样展示服务端文案后
        #   结束本行；stop_convergence_pending 仍是进行中，落到下面的退避继续 GET。
        if (result.control_state in {"completed", "physical_exit_unconfirmed"}
                and not control_result_needs_poll(result)):
            self._finish(entry, lambda: self.on_complete(entry, result))
            return
        elif (
            result.control_state == "terminal_unknown"
            and entry.command_kind == "steer"
            and operation_id
        ):
            # wrapper 状态未知时，guidance 回执仍可能稍后收成 accepted/rejected；保留 GET-only 行。
            pass
        elif result.control_state in {"terminal_unknown", "rejected"}:
            self._finish(entry, lambda: self.on_terminal_unknown(entry, result))
            return
        elif result.control_state == "conflict":
            self._finish(entry, lambda: self.on_conflict(entry))
            return
        attempts = entry.attempts + 1
        delay = control_retry_delay(attempts, self.initial_delay, self.maximum_delay)
        now = time.time()
        next_attempt_at = now + delay
        setting_expires_at = entry.setting_expires_at
        if (setting_expires_at is not None and not operation_id
                and is_transient_control_contention(entry.command_kind, result)
                and not self._has_following_new(entry)):
            setting_expires_at = now + CONTROL_RETRY_WINDOW_SECONDS
        if setting_expires_at is not None:
            next_attempt_at = min(next_attempt_at, setting_expires_at)
        if entry.command_kind == "stop" and not operation_id:
            # 丢失应答可能发生在服务端提交之后，后一次明确未执行不能抹去前一次的不确定性。
            if (result.details or {}).get("effect_outcome") != "not_started":
                entry = replace(entry, stop_outcome_unknown=True)
            if now >= entry.stop_expires_at:
                self._expire_stop(entry)
                return
            next_attempt_at = min(next_attempt_at, entry.stop_expires_at)
        if entry.command_kind == "stop" and entry.operation_id and result.control_state in {"", "transport_unknown"}:
            if now >= (entry.stop_expires_at or 0):
                unknown = ConversationControlResult(
                    "stop", False, unreadable_stop_message(),
                    operation_id=entry.operation_id, error_code="STOP_STATUS_UNCONFIRMED",
                    delivery_status="unknown", control_state="terminal_unknown",
                )
                self._finish(entry, lambda: self.on_terminal_unknown(entry, unknown), require_current=True)
                return
            next_attempt_at = min(next_attempt_at, entry.stop_expires_at)
        notice = control_retry_notice(result.error_code, result.delivery_status, result.details, result.message)
        retry_saved = self._replace(
            replace(
                entry,
                setting_expires_at=setting_expires_at,
                retry_notice_sent=entry.retry_notice_sent or bool(notice),
                operation_id=operation_id,
                attempts=attempts,
                next_attempt_at=next_attempt_at,
            )
        )
        stop_delivery_confirmed = (
            entry.command_kind == "stop"
            and result.control_state == "stop_convergence_pending"
            and result.delivery_status == "accepted"
            and bool(operation_id)
        )
        if (retry_saved and entry.command_kind == "stop" and not entry.operation_id and operation_id
                and result.ok and result.message and result.delivery_status == "unknown"
                and result.control_state in {"prepared", "executing", "stop_convergence_pending"}):
            self.on_error(ControlRetryNotice(result.message))
        elif retry_saved and notice and not entry.retry_notice_sent:
            self.on_error(ControlRetryNotice(notice))
        elif retry_saved and attempts == 1 and not stop_delivery_confirmed:
            self.on_error(RuntimeError("控制确认尚未收到，已安排退避重试。"))

    def _has_following_new(self, entry: TuiControlOperationEntry) -> bool:
        return any(
            row.command_kind == "new" and row.sequence > entry.sequence
            for row in self._read_entries().values()
        )

    def _expire_stop(self, entry: TuiControlOperationEntry) -> None:
        reason = ("停止请求已过期，网关未返回送达确认，无法确定原任务是否已停止。系统已停止重试。"
                  if entry.stop_outcome_unknown else "停止请求未能在期限内送达网关执行，本次没有停止任何任务。")
        result = ConversationControlResult(
            "stop", False, reason + "请先核对当前任务，再决定是否重新停止。",
            error_code="STOP_SUBMISSION_EXPIRED", delivery_status="unknown", control_state="terminal_unknown",
        )
        self._finish(entry, lambda: self.on_terminal_unknown(entry, result), only_unbound=True)

    def _finish(self, entry: TuiControlOperationEntry, callback: Callable[[], None], *,
                only_unbound=False, require_current=False) -> None:
        # 多个终端可能同时读到原回执，只有取走同一持久行的终端展示结果。状态查询另有本机领取权。
        with self._lock, locked_file_transition(self._transition_path()):
            entries = self._read_entries_locked()
            current = entries.pop(entry.message_id, None)
            if current is not None:
                if require_current and current != entry:
                    return  # 较晚的成功读取不能被另一终端的过期失败覆盖。
                if only_unbound and current.operation_id:
                    return  # 另一终端已确认操作号，期限不能截断只读对账。
                if _control_entry_identity(current) != _control_entry_identity(entry):
                    raise ValueError("TUI control outbox identity changed before completion")
                self._write_entries_locked(entries, thread_bound=current.thread_bound)
            elif entry.command_kind != "status":
                return
        try:
            callback()
        except Exception as exc:  # 界面回调失败不重复投递已经结算的操作。
            self.on_error(exc)

    # LLM: Backoff updates replace only a still-present row with the same immutable client id.
    # 函数用途: 保存一条控制命令的新 operation ID 和下次重试时间。
    def _replace(self, entry: TuiControlOperationEntry) -> bool:
        with self._lock, locked_file_transition(self._transition_path()):
            entries = self._read_entries_locked()
            current = entries.get(entry.message_id)
            if current is None:
                return False
            if _control_entry_identity(current) != _control_entry_identity(entry):
                raise ValueError("TUI control outbox identity changed during retry")
            if current.operation_id and entry.operation_id != current.operation_id:
                return False  # 晚到的运输失败不能覆盖另一终端已确认的只读对账入口。
            if current.retry_notice_sent and not entry.retry_notice_sent:
                entry = replace(entry, retry_notice_sent=True)
            if current.stop_outcome_unknown and not entry.stop_outcome_unknown:
                entry = replace(entry, stop_outcome_unknown=True)
            entries[entry.message_id] = entry
            self._write_entries_locked(entries, thread_bound=entry.thread_bound)
            return True

    # LLM: All readers share the same cross-process transition as writers.
    # 函数用途: 读取当前会话全部有效控制 outbox 行。
    def _read_entries(self) -> dict[str, TuiControlOperationEntry]:
        with self._lock, locked_file_transition(self._transition_path()):
            return self._read_entries_locked()

    # LLM: Missing file means no work; an existing empty, malformed, or wrong-schema file remains
    # an explicit error and is never overwritten as a fresh outbox.
    # 函数用途: 在锁内读取并校验控制 outbox JSON。
    def _read_entries_locked(self) -> dict[str, TuiControlOperationEntry]:
        legacy = self._read_outbox(self.path, _CONTROL_OUTBOX_SCHEMA)
        bound = self._read_outbox(self._thread_bound_path(), _THREAD_BOUND_OUTBOX_SCHEMA)
        if any(not entry.thread_bound for entry in bound.values()):
            raise ValueError("TUI thread-bound outbox contains an unbound control")

        migrated = {}
        for message_id, entry in legacy.items():
            if message_id in bound and (not entry.thread_bound or bound[message_id] != entry):
                raise ValueError("TUI control outbox migration has conflicting rows")
            if entry.thread_bound:
                migrated[message_id] = entry
        if migrated:
            # 先保存原投递身份。若第二次写中断，下次读会核对两份完整记录再继续迁移。
            bound.update(migrated)
            self._write_outbox(self._thread_bound_path(), _THREAD_BOUND_OUTBOX_SCHEMA, bound, durability="state")
            legacy = {key: value for key, value in legacy.items() if key not in migrated}
            self._write_outbox(self.path, _CONTROL_OUTBOX_SCHEMA, legacy, durability="state")
        return dict(sorted((legacy | bound).items()))

    @staticmethod
    def _read_outbox(path: Path, schema: str) -> dict[str, TuiControlOperationEntry]:
        report = read_json_file_report(path, context="tui.control_outbox.read")
        if report.load_error is not None:
            raise RuntimeError("TUI control outbox is unreadable")
        if not report.payload:
            if path.exists():
                raise RuntimeError("TUI control outbox is empty or invalid")
            return {}
        if report.payload.get("schema_version") != schema:
            raise RuntimeError("TUI control outbox schema is invalid")
        rows = report.payload.get("entries")
        if not isinstance(rows, dict):
            raise RuntimeError("TUI control outbox entries are invalid")
        entries: dict[str, TuiControlOperationEntry] = {}
        for message_id, payload in rows.items():
            if not isinstance(payload, dict):
                raise RuntimeError("TUI control outbox row is invalid")
            entry = TuiControlOperationEntry.from_dict(payload)
            if entry.message_id != str(message_id):
                raise RuntimeError("TUI control outbox key conflicts")
            entries[entry.message_id] = entry
        return entries

    def _write_entries_locked(
        self, entries: dict[str, TuiControlOperationEntry], *, thread_bound: bool
    ) -> None:
        # 1203 继续派发 v1。依赖线程前置条件的行等待支持该条件的客户端恢复。
        if thread_bound:
            path = self._thread_bound_path()
            bound = {key: value for key, value in entries.items() if value.thread_bound}
            if bound:
                self._write_outbox(path, _THREAD_BOUND_OUTBOX_SCHEMA, bound, durability="state")
            else:
                path.unlink()
                sync_moved_source(path)
        else:
            legacy = {key: value for key, value in entries.items() if not value.thread_bound}
            # 覆写 v1 时也须保住已经确认排队的控制；仍用 1203 能直接读取的 schema。
            durability = "state" if any(entry.command_kind in {"steer", "stop"} for entry in legacy.values()) else ""
            self._write_outbox(self.path, _CONTROL_OUTBOX_SCHEMA, legacy, durability=durability)

    @staticmethod
    def _write_outbox(
        path: Path, schema: str, entries: dict[str, TuiControlOperationEntry], *, durability: str = ""
    ) -> None:
        write_json_file_atomic(
            path,
            {
                "schema_version": schema,
                "entries": {key: value.to_dict() for key, value in sorted(entries.items())},
                "updated_at": time.time(),
            },
            durability=durability,
        )

    def _thread_bound_path(self) -> Path:
        return self.path.with_suffix(".thread-bound.json")

    # LLM: Each session uses a colocated transition file; independent sessions never share locks.
    # 函数用途: 返回控制 outbox 的跨进程状态转换锁路径。
    def _transition_path(self) -> Path:
        return self.path.with_name(f".{self.path.name}.transition")


# LLM: Stable identity excludes operation/backoff fields so transport progress may update without
# permitting command, exact-turn, or manual-Compact target drift.
# 函数用途: 返回控制 outbox 行包含精确目标的不可变身份。
def _control_entry_identity(
    entry: TuiControlOperationEntry,
) -> tuple:
    return (
        entry.message_id,
        entry.command_text,
        entry.command_kind,
        entry.model_payload,
        entry.expected_turn_id,
        entry.target_control_message_id,
        entry.expected_execution,
    )


# LLM: Session ids are hashed before filename construction so user/channel text cannot escape the
# Gateway client_outbox directory.
# 函数用途: 返回一个 TUI 会话的控制操作 outbox 文件。
def tui_control_operation_outbox_path(gateway_root: Path, session_id: str) -> Path:
    digest = hashlib.sha256(str(session_id or "default").encode("utf-8")).hexdigest()
    return Path(gateway_root) / "client_outbox" / f"tui-control-{digest}.json"


# LLM: 只认原命令解析器确认的本会话 model select / effort set/reset，不按文字前缀放开其它操作。
# 函数用途: 判定一条控制是否可以进入短设置通道。
def is_session_setting(entry) -> bool:
    from ...agent.conversation.control_commands import parse_conversation_control

    command = parse_conversation_control(entry.command_text, reject_unknown_slash=True)
    return bool(command and command.valid and command.kind == entry.command_kind and (
        command.kind == "model" and command.operation == "select"
        or command.kind == "effort" and command.operation in {"set", "reset"}))


def _unbound_stop(row: TuiControlOperationEntry) -> bool:
    return row.command_kind == "stop" and not row.operation_id


# LLM: sequence 在原 outbox 锁中分配，旧记录缺字段按原顺序恢复；普通命令保序，停止可越过等待重试的普通命令。
# 函数用途: 选择当前通道可处理的原行，不写另一本队列账。
def _lane_entries(entries, settings):
    # 仅 /new 是设置的会话边界。两者按原入队顺序互等，不能让重试跨到新会话；
    # 慢 Compact 等其它控制仍可旁路，已有操作号的只读查询始终可推进。
    rows = sorted(entries.values(), key=lambda row: row.sequence)
    stops, selected = [], []
    post_selected = setting_pending = False
    for row in rows:
        if row.command_kind == "status":
            continue
        if is_session_setting(row):
            if settings:
                return [row]
            setting_pending = True
            continue
        if settings:
            if row.command_kind == "new":
                return []
            continue
        if row.operation_id:
            selected.append(row)
            continue
        if _unbound_stop(row):
            stops.append(row)
        elif not post_selected and not (row.command_kind == "new" and setting_pending):
            selected.append(row)
        post_selected = True
    return stops + selected


__all__ = [
    "TuiControlOperationEntry",
    "TuiControlOperationReconciler",
    "tui_control_operation_outbox_path",
]
