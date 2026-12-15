# LLM: 本模块是 chat worker/Gateway structured rows 到 TuiEvent 的唯一 adapter；它不渲染、不执行工具，也不把 legacy 文案当状态。
# 后台流身份仅管理展示续接，换流不得清空本页面历史、待输入回执或已恢复工作片。
# 历史工具卡不再驱动实时 Todo；当前计划只由实时工具/活动快照发布，恢复和向前翻页都遵守这一边界。
# Gateway 续跑边界 turn_resumed 只收口同一回合上一执行代次的显示，不结束回合、不写回审批。
# local和旧Gateway raw均只计量；已验完整响应沿原committed入口展示，不能把batch净化误当prefix-safe。
# 模块用途: 发布会话、输入、回合和工具有序事件；计时是独立 UI 元数据，不进入模型历史。

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ...agent.common.opaque_id import validate_opaque_id
from ...agent.contracts.tool_approval import (
    ToolApprovalDecision,
    ToolApprovalRequest,
)
from ...agent.conversation.compact_progress import normalize_conversation_compact_progress
from ...agent.conversation.context_usage import public_context_usage
from ...agent.conversation.display_checkpoint import gateway_display_recovery
from ...agent.conversation.model_metrics import newer_model_metrics, public_model_metrics
from ...agent.conversation.tool_input_progress import ToolInputProgressEventProjector
from ...agent.conversation.turn_resume_notice import turn_resumed_notice_text
from ...agent.gateway_parts.response_renderer import StreamEventDisposition
from .tui_events import JournalAppendResult, TuiEventSequencer
from .tui_identity_window import TuiIdentityWindow
from .tui_permission_queue import (
    ExternalPermissionObservation,
    ExternalTuiPermissionOwner,
    TuiPermissionCoordinator,
    TuiPermissionRuntimeMixin,
)
from .tui_view_model import TuiStateStore, TuiSyncObservation

_BACKGROUND_TRANSCRIPT_SCHEMA = "background_transcript_event.v1"
_HISTORY_LIVE_PLAN_FIELDS = frozenset({
    "task_progress_items", "task_progress_generation_id", "task_progress_plan_revision",
})
_BACKGROUND_TRANSCRIPT_KINDS = frozenset(
    {
        "active_turn_input_consumed",
        "active_turn_input_submitted",
        "assistant_started",
        "assistant_delta",
        "assistant_discarded",
        "assistant_completed",
        "transcript_stream_closed",
        "thinking_started",
        "thinking_delta",
        "thinking_completed",
        "tool_input_started",
        "tool_input_progress",
        "tool_input_completed",
        "tool_started",
        "tool_progress",
        "tool_completed",
        "tool_failed",
        "system_message",
        "context_window_compacted",
        "conversation_compaction_started",
        "conversation_compaction_progress",
        "conversation_compaction_completed",
        "conversation_compaction_superseded",
        "conversation_compaction_failed",
        "compact_boundary",
    }
)
_BACKGROUND_TRANSCRIPT_PHASES = frozenset(
    {"started", "delta", "updated", "completed", "failed", "interrupted"}
)
# 这些网关事件说明模型已经重新有输出（正文、思考或工具），收到任何一个就收起“正在重连”动画行
MODEL_RESUMED_EVENT_KINDS = frozenset(
    {
        "tool_progress",
        "assistant_text_delta",
        "assistant_text_done",
        "model_delta",
        "assistant_commentary",
        "assistant_final",
        "assistant_thinking",
        "thinking_delta",
        "tool_input_progress",
        "model_metrics_updated",
    }
)
# 重连倒计时只显示这个秒数以内的等待；更长的等待不显示倒计时，避免时钟偏差显示离谱的数字
MODEL_RETRY_COUNTDOWN_MAX_SECONDS = 3_600
# 续跑提示按 recovery 标记的结构化 cause 选文案（文案表在 agent.conversation.turn_resume_notice，与 IM 共用）；
# 表里没有的新原因用通用提示，不拒绝也不显示原始取值。


# LLM: TuiTurnSummary 是 finalize 的结构化输入；error/status/token 不能从格式化 timing 文案反解析。
# 类用途: 汇总一个 worker 回合的最终响应和统计。
@dataclass(frozen=True)
class TuiTurnSummary:
    response_text: str = ""
    ok: bool = True
    interrupted: bool = False
    error: str = ""
    context_tokens: int = 0
    output_tokens: int = 0
    tool_rounds: int = 0
    outcome_unknown: bool = False
    work_pending: bool = field(default=False, kw_only=True)
    gateway_timing: dict[str, float] | None = field(default=None, kw_only=True)
    notice: str = field(default="", kw_only=True)


# LLM: pending 对象只在 adapter 内桥接审批线程；request 是授权身份，Event/decision 仅负责唤醒同一等待者。
# 类用途: 保存当前尚未答复的工具审批及其线程同步状态。
@dataclass
class _PendingTuiPermission:
    request: ToolApprovalRequest
    ready: threading.Event
    decision: ToolApprovalDecision | None = None
    feedback_by_option: dict[str, str] = field(default_factory=dict)
    feedback_mode: bool = False


# LLM: 该控制器独占一个 turn 的审批等待者、选择草稿和 Gateway sink；adapter 只保留事件流生命周期，避免两套审批状态。
# 类用途: 管理本地/Gateway 工具确认框的打开、编辑、决定、取消及跨线程唤醒。
class _TuiPermissionController:
    # LLM: owner 是唯一 TuiTurnEventAdapter；控制器复用 owner 锁和 publish 入口，不创建第二 sequencer/store。
    # 函数用途: 为一个活动回合初始化审批状态。
    def __init__(self, owner: object) -> None:
        self._owner = owner
        self._pending: _PendingTuiPermission | None = None
        self._sink: Callable[[ToolApprovalRequest, ToolApprovalDecision], None] | None = None
        self._resolved_ids: set[str] = set()
        self._release_defer = threading.local()

    # LLM: 只延迟当前线程的释放；原控制器及队列身份不变，外层退出后才允许激活另一owner。
    # 函数用途: 防止持有runtime锁时在全局审批队列中反向争取适配器锁。
    def _release(self) -> None:
        if getattr(self._release_defer, "depth", 0) > 0:
            self._release_defer.due = True
        else:
            self._owner.runtime._permission_coordinator.release(self)
            # 旧决定离开owner锁后，新审批可能已在同一控制器上打开；原enqueue按控制器去重，须保留新pending的队列责任。
            with self._owner._lock:
                reopen = self._pending is not None
            if reopen:
                self._owner.runtime._permission_coordinator.enqueue(self)

    # LLM: 作用域必须包在owner/runtime两把锁外；嵌套只在最外层提交，异常同样执行收口。
    # 函数用途: 将释放及首次入队激活延后到当前事件的双锁全部退出后。
    @contextmanager
    def deferred_release(self):
        self._release_defer.depth = getattr(self._release_defer, "depth", 0) + 1
        try:
            yield
        finally:
            self._release_defer.depth -= 1
            if self._release_defer.depth == 0:
                due = getattr(self._release_defer, "due", False)
                enqueue = getattr(self._release_defer, "enqueue", False)
                self._release_defer.due = self._release_defer.enqueue = False
                if due:
                    self._release()
                if enqueue:
                    self._owner.runtime._permission_coordinator.enqueue(self)

    # LLM: Gateway sink 只负责原子写决定文件，request/decision 都已由 shared approval contract 校验；本地模式保持 None。
    # 函数用途: 为当前 Gateway 回合安装审批答复写回函数。
    def configure_gateway_sink(
        self,
        sink: Callable[[ToolApprovalRequest, ToolApprovalDecision], None],
    ) -> None:
        if not callable(sink):
            raise TypeError("gateway permission sink must be callable")
        with self._owner._lock:
            self._sink = sink

    # LLM: 清理仅移除跨进程 sink；尚未收口的 pending request 会在 finalize 中按 cancelled 关闭，不能静默丢失。
    # 函数用途: 在 Gateway 轮询结束后解除审批文件写回函数。
    def clear_gateway_sink(self) -> None:
        with self._owner._lock:
            self._sink = None

    # LLM: 本地 ToolExecutor 在该方法内等待 UI typed decision；取消令牌可打断等待，批准仍只由精确 request binding 生成。
    # 函数用途: 发布本地工具审批面板并阻塞到用户选择或取消。
    def request_permission(
        self,
        request_value: Mapping[str, object],
        *,
        cancellation_token: object | None = None,
    ) -> dict[str, object]:
        request = ToolApprovalRequest.from_mapping(request_value)
        pending = self.open(request)
        # 外部取消源可能只暴露状态检查；没有取消源时只等原审批决定。
        while not pending.ready.wait(None if cancellation_token is None else 0.05):
            if _cancellation_requested(cancellation_token):
                self.resolve(request.permission_id, "cancelled")
        decision = pending.decision or ToolApprovalDecision(
            request.permission_id,
            "unavailable",
        )
        return decision.to_dict()

    # LLM: selection 事件必须命中当前 pending id 并在 options 范围内环绕；不存在面板时不产生 journal 噪声。
    # 函数用途: 移动当前审批选项并请求重绘。
    def move_selection(self, delta: int) -> bool:
        with self._owner._lock:
            pending = self._pending
            if pending is None or not pending.request.options:
                return False
            overlay = self._owner.runtime.store.snapshot().permission
            if overlay is None or overlay.permission_id != pending.request.permission_id:
                return False
            index = (overlay.selected_index + int(delta or 0)) % len(
                pending.request.options
            )
            option = pending.request.options[index]
            option_id = str(option.get("id") or "")
            pending.feedback_mode = False
            self._publish(
                "permission_selection_changed",
                {
                    "permission_id": pending.request.permission_id,
                    "selected_index": index,
                    "feedback_mode": False,
                    "feedback": pending.feedback_by_option.get(option_id, ""),
                    "feedback_placeholder": str(option.get("feedback_placeholder") or ""),
                },
            )
            return True

    # LLM: 只有声明 feedback_type 的当前选项支持 Tab；模式变化保留该选项自己的草稿但不修改审批决定。
    # 函数用途: 切换当前 Yes/No 选项的补充说明输入模式。
    def toggle_feedback(self) -> bool:
        with self._owner._lock:
            pending = self._pending
            overlay = self._owner.runtime.store.snapshot().permission
            if (
                pending is None
                or overlay is None
                or overlay.permission_id != pending.request.permission_id
            ):
                return False
            option = pending.request.options[overlay.selected_index]
            if not str(option.get("feedback_type") or ""):
                return False
            option_id = str(option.get("id") or "")
            pending.feedback_mode = not pending.feedback_mode
            self._publish(
                "permission_feedback_toggled",
                {
                    "permission_id": pending.request.permission_id,
                    "selected_index": overlay.selected_index,
                    "feedback_mode": pending.feedback_mode,
                    "feedback": pending.feedback_by_option.get(option_id, ""),
                    "feedback_placeholder": str(option.get("feedback_placeholder") or ""),
                },
            )
            return True

    # LLM: 文本草稿按 option id 隔离，且只在该 permission 的 feedback mode 中接受；文案本身没有控制权。
    # 函数用途: 更新当前权限选择的补充说明文本。
    def update_feedback(self, permission_id: str, text: str) -> bool:
        normalized_id = str(permission_id or "").strip()
        with self._owner._lock:
            pending = self._pending
            overlay = self._owner.runtime.store.snapshot().permission
            if (
                pending is None
                or overlay is None
                or normalized_id != pending.request.permission_id
                or not pending.feedback_mode
            ):
                return False
            option = pending.request.options[overlay.selected_index]
            option_id = str(option.get("id") or "")
            pending.feedback_by_option[option_id] = str(text or "")
            self._publish(
                "permission_feedback_changed",
                {
                    "permission_id": pending.request.permission_id,
                    "selected_index": overlay.selected_index,
                    "feedback": str(text or ""),
                },
            )
            return True

    # LLM: decision 必须属于 request 暴露的 option；外部 sink 成功后才关闭 overlay，本地等待者通过同一 Event 被唤醒。
    # 函数用途: 处理 Enter/Esc/Ctrl-C 产生的审批选择。
    def resolve(
        self,
        permission_id: str,
        decision_value: str,
        *,
        feedback: str = "",
    ) -> bool:
        normalized_id = str(permission_id or "").strip()
        normalized_decision = str(decision_value or "").strip().lower()
        with self._owner._lock:
            pending = self._pending
            if pending is None or pending.request.permission_id != normalized_id:
                return False
            allowed = {str(item.get("decision") or "") for item in pending.request.options}
            if normalized_decision not in allowed and normalized_decision != "cancelled":
                return False
            overlay = self._owner.runtime.store.snapshot().permission
            selected_option = (
                pending.request.options[overlay.selected_index]
                if overlay is not None and overlay.permission_id == normalized_id
                else {}
            )
            option_id = str(selected_option.get("id") or "")
            resolved_feedback = str(feedback or pending.feedback_by_option.get(option_id, ""))
            decision = ToolApprovalDecision(
                normalized_id,
                normalized_decision,
                resolved_feedback,
            )
            sink = self._sink
        if sink is not None:
            try:
                sink(pending.request, decision)
            except (OSError, TypeError, ValueError):
                return False
        with self._owner._lock:
            if self._pending is not pending:
                return False
            self._settle_pending_locked(pending, decision)
        self._release()
        return True

    # LLM: request 打开顺序必须在 tool_started 之后且一次仅一个；重复同 id 幂等，冲突请求显式失败而不覆盖等待者。
    # 函数用途: 建立 pending 对象并发布 permission_requested UI 事件。
    def open(self, request: ToolApprovalRequest) -> _PendingTuiPermission:
        with self._owner._lock:
            current = self._pending
            if current is not None:
                if current.request.permission_id == request.permission_id:
                    return current
                raise RuntimeError("another TUI permission request is already pending")
            pending = _PendingTuiPermission(request, threading.Event())
            self._pending = pending
        if getattr(self._release_defer, "depth", 0) > 0:
            self._release_defer.enqueue = True
        else:
            self._owner.runtime._permission_coordinator.enqueue(self)
        return pending

    # LLM: Only the global queue head may publish the overlay. Activation keeps
    # the original controller/request and never creates a replacement tool call.
    # 函数用途: 队列轮到本审批时打开底部确认面板。
    def activate_pending(self) -> bool:
        with self._owner._lock:
            pending = self._pending
            if pending is None:
                return False
            self._owner._complete_active_assistant(process=True)
            self._publish(
                "permission_requested",
                pending.request.to_dict(),
                phase="waiting_permission",
            )
            return True

    # LLM: Gateway terminal resolution 可能在本地 UI 已写回后重放；同 id 重放只消费，不制造 reducer mismatch。
    # 函数用途: 接收 Gateway writer 发布的最终审批决定。
    def accept_gateway_resolution(self, payload: Mapping[str, object]) -> bool:
        decision = ToolApprovalDecision.from_mapping(payload)
        with self._owner._lock:
            if decision.permission_id in self._resolved_ids:
                return True
            pending = self._pending
            if pending is None or pending.request.permission_id != decision.permission_id:
                return False
            self._settle_pending_locked(pending, decision)
        self._release()
        return True

    # LLM: turn 收口时仍在等待的审批必须成为 cancelled 并唤醒本地线程；不得留下悬挂 Event 或可迟到批准的 sink。
    # 函数用途: 取消并关闭当前 pending 审批。
    def cancel_pending(self, *, decision_value: str = "cancelled") -> None:
        with self._owner._lock:
            pending = self._pending
            if pending is None:
                return
            decision = ToolApprovalDecision(
                pending.request.permission_id,
                str(decision_value or "cancelled"),
            )
            self._settle_pending_locked(pending, decision)
        self._release()

    def _settle_pending_locked(
        self, pending: _PendingTuiPermission, decision: ToolApprovalDecision,
    ) -> None:
        pending.decision = decision
        pending.ready.set()
        self._pending = None
        self._resolved_ids.add(decision.permission_id)
        if self._owner.runtime._permission_coordinator.is_active(self):
            self._publish(
                "permission_resolved",
                decision.to_dict(),
                phase="completed",
                request=pending.request,
            )

    # LLM: 正文仍受adapter代次围栏；reset审批须精确permission+block，未显示就失效的pending不发孤立关闭事件。
    # 函数用途: 按真实面板发布审批事件，避免迟到重开和未打开先关闭。
    def _publish(
        self,
        kind: str,
        payload: dict[str, object],
        *,
        phase: str = "updated",
        request: ToolApprovalRequest | None = None,
    ) -> None:
        pending = self._pending
        effective_request = request or (pending.request if pending is not None else None)
        permission_id = str(payload.get("permission_id") or "")
        if effective_request is None or (
            permission_id and permission_id != effective_request.permission_id
        ):
            return
        generation = getattr(self._owner, "_resume_generation", 0)
        block_id = _tool_block_id(self._owner.request_id, effective_request.to_dict(), generation)
        publisher = getattr(self._owner, "_publish", self._owner.runtime._publish)
        with self._owner.runtime._lock:
            overlay = self._owner.runtime.store.snapshot().permission
            if kind == "permission_resolved" and overlay is None:
                return
            if (kind in {"permission_selection_changed", "permission_feedback_toggled",
                         "permission_feedback_changed", "permission_resolved"}
                    and overlay is not None and overlay.permission_id == effective_request.permission_id
                    and overlay.block_id == block_id):
                publisher = self._owner.runtime._publish
            publisher(kind, phase, block_id, payload, request_id=self._owner.request_id)


# LLM: This projection is a sanitized, display-only Todo snapshot. Generation
# and revision reject stale UI updates but never control durable task lifecycle.
# 类用途: 把 Todo 行、是否已知、所属用户回合和计划修订号作为一个不可拆分的显示值。
@dataclass(frozen=True)
class _TuiTaskProgressProjection:
    items: tuple[dict[str, object], ...] = ()
    known: bool = False
    generation_id: str = ""
    plan_revision: int = 0


# LLM: Controller state is replaced atomically under the owning runtime lock so
# activity rows, Todo projection, counters, and visibility cannot mix poll frames.
# 类用途: 保存 Working 区与独立上下文数值；数字已知不代表后台任务仍活跃。
@dataclass(frozen=True)
class _TuiBackgroundActivityState:
    count: int = 0
    started_at: float = 0.0
    compact_count: int = 0
    main_activity: dict[str, object] = field(default_factory=dict)
    context_usage: dict[str, object] | None = None
    model_metrics: dict[str, object] | None = None
    goals: tuple[dict[str, object], ...] = ()
    subagents: tuple[dict[str, object], ...] = ()
    task_progress: _TuiTaskProgressProjection = field(
        default_factory=_TuiTaskProgressProjection
    )
    hidden_subagent_count: int = 0
    thread_id: str = ""

    # LLM: Visibility is a pure display derivation; it cannot close or revive a task.
    # 函数用途: 判断底部 Working 区当前是否应挂在界面上。
    def visible(self) -> bool:
        return bool(self.count > 0 or self.main_activity or self.goals or self.subagents)

    # LLM: 历史名册只控制面板可见性，不能被当作仍有执行体的证据。
    # 函数用途: 仅在计数非零或主回合尚未结束时保留计时起点。
    def timing_active(self) -> bool:
        main = self.main_activity
        return self.count > 0 or bool(
            main and not main.get("ended_at")
            and str(main.get("phase") or "").lower() not in {
                "done", "completed", "failed", "cancelled", "stopped", "interrupted", "work_pending",
            }
        )


# LLM: This controller is runtime-owned and only factors the removable
# background display state out of TuiRuntime; it shares the runtime lock,
# sequencer, and store and must never become a second activity authority.
# 类用途: 保存一个 TUI 会话的后台 Working 计数、直属子代理快照和起始时间，并发布对应 typed 事件。
class _TuiBackgroundActivityController:
    # LLM: The owner remains the only event publisher and lock owner.
    # 函数用途: 绑定唯一 TuiRuntime，并初始化空闲显示状态。
    def __init__(self, owner: TuiRuntime) -> None:
        self._owner = owner
        self._state = _TuiBackgroundActivityState()

    # LLM: Poll cadence may read only the typed count already accepted by this controller. The
    # value is display liveness, not task scheduling or completion authority.
    # 函数用途: 返回最近一次有效活动快照是否表明还有后台主任务。
    def is_active(self) -> bool:
        with self._owner._lock:
            return self._state.count > 0

    # LLM: Count, focused-agent row and children share one display projection, not task authority.
    # Compact只在同thread退休缓存；跨线程替换指标基线时仍保留上一帧的块生命周期。
    # 函数用途: 更新 Working 区；跨 Compact 边界先退休旧数值，避免心跳复活前台已清除的上下文。
    def update(
        self,
        active_task_count: int,
        snapshot: object | None = None,
    ) -> bool:
        count = max(0, int(active_task_count or 0))
        owner = self._owner
        block_id = f"background-activity:{owner.session_id}"
        with owner._lock:
            incoming_thread = str(snapshot.get("thread_id") or "").strip() if isinstance(snapshot, Mapping) else ""
            bound_thread = _tui_thread_id(owner)
            if not _accept_thread_frame(owner, snapshot, "background_activity"):
                return False
            if isinstance(snapshot, Mapping):
                usage = snapshot.get("context_usage")
                if isinstance(usage, Mapping) and usage.get("thread_id") and not _accept_thread_frame(
                    owner, usage, "background_activity", own_stream=True,
                ):
                    return False
            thread_id = incoming_thread or bound_thread
            previous = self._state
            current = previous
            if thread_id and current.thread_id and thread_id != current.thread_id:
                current = _TuiBackgroundActivityState(thread_id=thread_id)
            view = owner.store.snapshot()
            status = view.status
            previously_visible = any(block.block_id == block_id for block in view.active_blocks)
            store_generation = status.compact_count if not (thread_id and status.thread_id and thread_id != status.thread_id) else 0
            generation = max(
                store_generation,
                _nonnegative_int(snapshot.get("compact_count")) if isinstance(snapshot, Mapping) else 0,
            )
            if generation > current.compact_count:
                current = replace(
                    current, compact_count=generation, context_usage=None,
                    main_activity={key: value for key, value in current.main_activity.items() if key != "context_usage"},
                )
            next_state = _next_background_activity_state(current, count, snapshot, thread_id=thread_id)
            origin = next_state.main_activity.get("started_at")
            if not next_state.timing_active():
                started_at = 0.0
            elif type(origin) in (int, float) and math.isfinite(origin) and origin > 0:
                started_at = float(origin)
            elif not current.timing_active() or (current.count == 0 and count > 0):
                started_at = time.time()
            else:
                started_at = current.started_at or time.time()
            next_state = replace(next_state, started_at=started_at)
            if next_state == self._state:
                return False
            # 从动画态切入静止终态时，再排一帧给刷新线程。即时 store
            # invalidate 仍是主链；这一帧只防止终态事件恰好撞上渲染收尾而留屏。
            if previous.count > 0 and next_state.count == 0:
                owner._terminal_refresh_pending = True
            if not previously_visible and next_state.visible():
                kind, phase = "background_activity_started", "started"
            elif next_state.visible():
                kind, phase = "background_activity_updated", "updated"
            else:
                kind, phase = "background_activity_completed", "completed"
            self._state = next_state
            payload = _background_activity_payload(next_state)
            if generation > store_generation and "context_usage" not in payload:
                payload["context_usage_cleared"] = True
            owner._publish(
                kind,
                phase,
                block_id,
                payload,
                request_id=f"background:{owner.session_id}",
            )
        return True

    # LLM: Returning from a descendant may expose a parent runtime whose last
    # child roster predates the descendant's own canonical detail snapshot.
    # Replace only those display rows; task count, Todo, Goal, and lifecycle
    # authority remain untouched and the next normal poll still replaces the
    # complete projection.
    # 函数用途: 从下级页面返回时，立即用已知的最新子代理状态修正父页面名册，避免短暂显示旧的“运行中”。
    def reconcile_subagents(self, value: object) -> bool:
        rows = _normalize_subagent_activity_rows(value)
        owner = self._owner
        with owner._lock:
            current = self._state
            if rows == current.subagents:
                return False
            next_state = replace(current, subagents=rows)
            self._state = next_state
            owner._publish(
                "background_activity_updated",
                "updated",
                f"background-activity:{owner.session_id}",
                _background_activity_payload(next_state),
                request_id=f"background:{owner.session_id}",
            )
        return True


# 子代理活动面板最多显示 64 行
_SUBAGENT_ACTIVITY_ROW_COUNT = 64
# 目标活动面板最多显示 16 行
_GOAL_ACTIVITY_ROW_COUNT = 16
_MAIN_ACTIVITY_FIELDS = frozenset(
    {"task_id", "phase", "activity", "started_at", "updated_at", "ended_at"}
)
_CONTEXT_USAGE_SCHEMA = "model_visible_context_usage.v1"
# 状态行显示用的两个短标签（模型名、思考档位），和 Gateway 清洗、reducer 同一份字段名。
_CONTEXT_USAGE_LABEL_FIELDS = ("model_name", "reasoning_level")
_SUBAGENT_ACTIVITY_FIELDS = frozenset(
    {
        "run_id",
        "root_task_id",
        "parent_run_id",
        "depth",
        "name",
        "role",
        "status",
        "lifecycle_phase",
        "description",
        "attempts",
        "context_tokens",
        "context_known",
        "compact_count",
        "progress_item_ids",
        "created_at",
        "updated_at",
        "heartbeat_at",
        "ended_at",
        # 已被接替时由 Gateway 摊平的 kernel replaced_by 投影（接替者 run_id 与处置）。
        "replaced_by_run_id",
        "replaced_by_disposition",
        # Gateway 算好的失败类型专属标签（宿主停机中断、额度不足等）。
        "failure_label",
    }
)
_GOAL_ACTIVITY_FIELDS = frozenset(
    {
        "goal_id",
        "name",
        "objective",
        "status",
        "tokens_used",
        "token_budget",
        "time_used_seconds",
        "duration_seconds",
        "created_at",
        "updated_at",
    }
)


# LLM: Poll snapshots are normalized as one thread-scoped frame; stale Compact counts also gate nested usage.
# Missing fields retain active values; invalid child/progress projections cannot clear a valid frame.
# 函数用途: 整理同一轮询帧，旧 Compact 代的迟到数字不覆盖当前快照，空闲数字不扩大活动谓词。
def _next_background_activity_state(
    current: _TuiBackgroundActivityState,
    count: int,
    value: object,
    *,
    thread_id: str = "",
) -> _TuiBackgroundActivityState:
    snapshot = value if isinstance(value, Mapping) else {}
    if thread_id and current.thread_id and thread_id != current.thread_id:
        current = _TuiBackgroundActivityState(thread_id=thread_id)
    compact_count = (
        current.compact_count
        if snapshot.get("compact_count") is None
        else max(
            current.compact_count,
            _nonnegative_int(snapshot.get("compact_count")),
        )
    )
    main_value = snapshot.get("main_activity")
    main_activity = (
        _normalize_main_activity(main_value)
        if main_value is not None
        else current.main_activity if count > 0 else {}
    )
    if snapshot.get("compact_count") is not None and _nonnegative_int(snapshot["compact_count"]) < current.compact_count:
        main_activity = {key: value for key, value in main_activity.items() if key != "context_usage"}
    if snapshot.get("goal_projection_ok", True) is not False and snapshot.get(
        "goals"
    ) is not None:
        goals = _normalize_goal_activity_rows(snapshot.get("goals"))
    else:
        goals = current.goals
    if snapshot.get("projection_ok", True) is not False and snapshot.get(
        "subagents"
    ) is not None:
        subagents = _normalize_subagent_activity_rows(snapshot.get("subagents"))
        hidden_count = _nonnegative_int(snapshot.get("hidden_subagent_count"))
    elif count > 0:
        subagents = current.subagents
        hidden_count = current.hidden_subagent_count
    else:
        subagents, hidden_count = (), 0
    task_progress = current.task_progress
    if snapshot.get("task_progress_projection_ok", True) is not False:
        projected = _normalize_task_progress_projection(snapshot.get("task_progress"))
        if projected is not None:
            task_progress = projected
    return _TuiBackgroundActivityState(
        count=count,
        model_metrics=newer_model_metrics(current.model_metrics, snapshot.get("model_metrics")),
        started_at=current.started_at,
        compact_count=compact_count,
        main_activity=main_activity,
        context_usage=(
            _normalize_context_usage(snapshot["context_usage"])
            if isinstance(snapshot.get("context_usage"), Mapping)
            and (snapshot.get("compact_count") is None or _nonnegative_int(snapshot["compact_count"]) >= current.compact_count)
            else current.context_usage
        ),
        goals=goals,
        subagents=subagents,
        task_progress=task_progress,
        hidden_subagent_count=hidden_count,
        thread_id=thread_id or current.thread_id,
    )


# LLM: A progress frame is valid only when it explicitly contains a typed list;
# empty is authoritative, while absent/wrongly typed remains unknown to callers.
# 函数用途: 清洗一份带回合标识的 Todo 投影，保留明确空列表语义。
def _normalize_task_progress_projection(
    value: object,
) -> _TuiTaskProgressProjection | None:
    if not isinstance(value, Mapping) or not isinstance(
        value.get("items"), list | tuple
    ):
        return None
    return _TuiTaskProgressProjection(
        items=_normalize_task_progress_items(value.get("items")),
        known=True,
        generation_id=str(value.get("generation_id") or "").strip()[:240],
        plan_revision=_nonnegative_int(value.get("plan_revision")),
    )


# LLM: 数字与活动独立，canonical 空字典显式撤下旧快照；没有新字段的快照不清除已知数字。
# 函数用途: 将活动和最近上下文转换为同帧 typed 事件，空闲数字不制造 Working。
def _background_activity_payload(
    state: _TuiBackgroundActivityState,
) -> dict[str, object]:
    context_usage = state.context_usage
    if context_usage is None:
        context_usage = state.main_activity.get("context_usage")
    return {
        "active_task_count": state.count,
        "thread_id": state.thread_id,
        "compact_count": state.compact_count,
        "started_at": state.started_at,
        "main_activity": dict(state.main_activity),
        "goals": [dict(row) for row in state.goals],
        "subagents": [dict(row) for row in state.subagents],
        **_task_progress_payload(state.task_progress),
        "hidden_subagent_count": state.hidden_subagent_count,
        "context_usage_cleared": state.context_usage == {},
        "model_metrics": dict(state.model_metrics or {}),
        **(
            {"context_usage": dict(context_usage)}
            if isinstance(context_usage, dict)
            else {}
        ),
    }


# LLM: 身份只取显式会话/请求绑定；状态栏是事件投影，不能反过来决定事件归属。
# 函数用途: 以O(1)代价取得当前显示线程，供晚到帧和单调指标合并使用。
def _tui_thread_id(runtime: TuiRuntime) -> str:
    thread_id = getattr(runtime, "background_message_thread_id", "")
    if thread_id:
        return thread_id
    binding = getattr(runtime, "_background_watch_gateway_binding", None)
    if isinstance(binding, tuple) and len(binding) == 2 and binding[1]:
        return binding[1]
    return getattr(runtime, "_request_thread_id", "")


# LLM: 旧的无身份帧仅沿本页请求回调兼容；显式绑定不能被事件反向修改。
# 函数用途: 在事件送入投影前检查归属，拒绝时只记录有界诊断。
def _accept_thread_frame(runtime: TuiRuntime, value: object, kind: str, *, own_stream: bool = False) -> bool:
    incoming = str(value.get("thread_id") or "").strip() if isinstance(value, Mapping) else ""
    bound = _tui_thread_id(runtime)
    if (incoming and bound and incoming != bound) or (bound and not incoming and not own_stream):
        event = runtime._sequencer.emit(kind, "updated", f"foreign-thread:{kind}", {"thread_id": incoming})
        runtime.store.record_diagnostic("TUI_FOREIGN_THREAD_EVENT_REJECTED", event)
        return False
    return True


# LLM: Goal rows accept only bounded public scalars from the authenticated
# conversation projection. Internal task ids, wake records, and paths never
# enter TUI metadata.
# 函数用途: 清洗固定 Goal 状态行和详情页需要的公开字段。
def _normalize_goal_activity_rows(value: object) -> tuple[dict[str, object], ...]:
    if not isinstance(value, list | tuple):
        return ()
    rows: list[dict[str, object]] = []
    for item in value[:_GOAL_ACTIVITY_ROW_COUNT]:
        if not isinstance(item, Mapping):
            continue
        goal_id = str(item.get("goal_id") or "").strip()[:240]
        if not goal_id:
            continue
        row = {
            str(key): item[key]
            for key in _GOAL_ACTIVITY_FIELDS
            if key in item and not isinstance(item[key], dict | list | tuple | set)
        }
        row["goal_id"] = goal_id
        row["name"] = str(row.get("name") or "").strip()[:240]
        row["objective"] = str(row.get("objective") or "").strip()[:4_000]
        row["status"] = str(row.get("status") or "").strip().lower()[:40]
        for key in ("tokens_used", "time_used_seconds"):
            row[key] = _nonnegative_int(row.get(key))
        for key in ("token_budget", "duration_seconds"):
            if row.get(key) is not None:
                row[key] = max(1, _nonnegative_int(row.get(key)))
        rows.append(row)
    return tuple(rows)


# LLM: Main activity is an authenticated scalar-only Gateway projection. Nested
# values and unknown keys are discarded before entering the reducer metadata.
# 函数用途: 清洗后台主代理的实时活动行，避免路径、输出或其它内部字段进入 TUI。
def _normalize_main_activity(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    public = {
        str(key): value[key]
        for key in _MAIN_ACTIVITY_FIELDS
        if key in value and not isinstance(value[key], dict | list | tuple | set)
    }
    if usage := _normalize_context_usage(value.get("context_usage")):
        public["context_usage"] = usage
    return public


# LLM: 后台上下文沿唯一公开投影清洗；显式估算来源原样保留，旧来源未知，不向reducer传正文或任意标签。
# 函数用途: 保留后台main合法上下文数字和来源，避免TUI二次白名单丢字段。
def _normalize_context_usage(value: object) -> dict[str, object]:
    return public_context_usage(value)


# LLM: Todo snapshots are canonical display rows, never free-form tool output.
# Keep only bounded id/title/status scalars before publishing a TUI event.
# 函数用途: 清洗后台 task_progress 快照，供输入框上方清单实时替换。
def _normalize_task_progress_items(value: object) -> tuple[dict[str, object], ...]:
    if not isinstance(value, list | tuple):
        return ()
    return tuple(
        {
            "id": str(item.get("id") or "").strip()[:128],
            "title": " ".join(str(item.get("title") or "").split())[:240],
            "status": str(item.get("status") or "pending").strip()[:32],
        }
        for item in value[:128]
        if isinstance(item, Mapping) and str(item.get("id") or "").strip()
    )


# LLM: Snapshot presence and snapshot contents are separate protocol facts. Keep
# the field absent until a valid projection exists, but retain an explicit empty
# list so the reducer can clear stale state.
# 函数用途: 生成 Todo 快照事件字段，并保留“没数据”和“明确为空”的区别。
def _task_progress_payload(
    projection: _TuiTaskProgressProjection,
) -> dict[str, object]:
    if not projection.known:
        return {}
    return {
        "task_progress_items": [dict(row) for row in projection.items],
        "task_progress_generation_id": projection.generation_id,
        "task_progress_plan_revision": projection.plan_revision,
    }


# LLM: This is the client-side metadata whitelist for the authenticated activity
# snapshot. Only bounded progress ids may remain a list; all other nested values,
# goals, paths, and tool output are discarded before TuiBlock metadata.
# 函数用途: 清洗 Gateway 的直属子代理展示行，并限制 Todo 关联 ID 的数量与长度。
def _normalize_subagent_activity_rows(
    value: object,
) -> tuple[dict[str, object], ...]:
    if not isinstance(value, list | tuple):
        return ()
    rows: list[dict[str, object]] = []
    for item in value[:_SUBAGENT_ACTIVITY_ROW_COUNT]:
        if not isinstance(item, Mapping):
            continue
        row = {
            str(key): item[key]
            for key in _SUBAGENT_ACTIVITY_FIELDS
            if key in item and not isinstance(item[key], dict | list | tuple | set)
        }
        progress_ids = item.get("progress_item_ids")
        if isinstance(progress_ids, list | tuple):
            row["progress_item_ids"] = list(
                dict.fromkeys(
                    str(value).strip()[:128]
                    for value in progress_ids[:24]
                    if str(value or "").strip()
                )
            )
        rows.append(row)
    return tuple(rows)


# LLM: This narrow mixin owns typed persisted-control display and conversation
# boundaries. It delegates to TuiRuntime's sequencer/store and must not acquire
# a second lifecycle or execution source.
# 类用途: 为 TuiRuntime 提供可靠控制命令展示与已提交 Compact 边界的公开入口。
class _TuiConversationBoundaryRuntimeMixin:
    # LLM: Recovery prefers host-projected canonical display events; plain callers may provide
    # only their visible pairs. The exact last-read canonical byte cursor starts live message polling;
    # neither path reads storage, writes history, queues or calls a model. Older-page cursor is separate.
    # 函数用途: 在欢迎卡后用同一 reducer 恢复正文、工具和思考；不让恢复触发执行或 Working。
    def publish_recovered_history(
        self,
        turns: list[tuple[str, str]] | tuple[tuple[str, str], ...],
        *,
        display_events: tuple[dict[str, object], ...] | None = None,
        message_cursor: int = 0,
        before_message_cursor: int = 0,
    ) -> None:
        with self._lock:
            # history:<thread>:<message>是已有canonical显示身份；纯文本旧调用仍兼容空身份。
            recovered_thread = next((str(event.get("request_id") or "").split(":", 2)[1]
                for event in (display_events or ()) if isinstance(event, dict)
                and str(event.get("request_id") or "").startswith("history:")
                and len(str(event["request_id"]).split(":", 2)) == 3), "")
            thread_id = recovered_thread or _tui_thread_id(self)
            previous = self.background_message_thread_id
            base = self.background_message_cursor if not (previous and thread_id and previous != thread_id) else 0
            self.background_message_cursor = max(base, int(message_cursor))
            self.background_message_thread_id = thread_id
            self.history_before_cursor = max(0, int(before_message_cursor))
        if display_events is not None:
            self._publish_recovered_display_events(display_events)
            return
        for index, pair in enumerate(tuple(turns or ()), start=1):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            user_text, assistant_text = str(pair[0] or ""), str(pair[1] or "")
            history_request_id = f"history:{self.session_id}:{index}"
            if user_text:
                self._publish(
                    "user_message",
                    "completed",
                    f"{history_request_id}:user",
                    {"text": user_text},
                    request_id=history_request_id,
                )
            if assistant_text:
                self._publish(
                    "assistant_completed",
                    "completed",
                    f"{history_request_id}:assistant",
                    {"text": assistant_text},
                    request_id=history_request_id,
                )

    # LLM: 向前翻页只补未见显示块；不改实时游标、Working 或模型上下文，过期响应不能覆盖新分页边界。
    # 函数用途: 将一页更早记录放到已有正文前面，返回实际补入的块身份供视口保持原位置。
    def prepend_history_page(self, events, *, expected_before: int, next_before: int) -> tuple[str, ...]:
        with self._lock:
            if self.history_before_cursor != expected_before or not 0 <= next_before < expected_before:
                return ()
            previous = {block.block_id for block in self.store.snapshot().stable_blocks}
            events = tuple(events)
            # 旧页只能整页接在窗口前部；放不下时不补入、不前移游标，避免窗口裁掉阅读位置并拼出不连续的正文。
            if len(previous) + len(events) > self.store.reducer.max_stable_blocks:
                return ()
            self._publish_recovered_display_events(events)
            inserted = tuple(block.block_id for block in self.store.snapshot().stable_blocks if block.block_id not in previous)
            if inserted:
                self._publish("history_page_prepended", "completed", f"history-page:{expected_before}",
                              {"block_ids": list(inserted)})
            self.history_before_cursor = next_before
            return inserted

    # LLM: 静态事件不接管Todo或重启计时；完整后台片按过程→canonical final→冻结计时排列。
    # 函数用途: 恢复主/子历史卡片并保留前台来源编号，供迟到接回时替换副本；不改原始会话。
    def _publish_recovered_display_events(self, events: tuple[dict[str, object], ...]) -> None:
        background_blocks: dict[str, list[str]] = {}
        for item in events:
            gateway_id = gateway_display_recovery(item) or item.get("gateway_request_id")
            request_id = str(item.get("request_id") or "")
            block_id = str(item.get("block_id") or "")
            kind = str(item.get("kind") or "")
            phase = str(item.get("phase") or "")
            payload = item.get("payload")
            if (
                item.get("schema") != "conversation_history_display.v1"
                or not request_id.startswith(("history:", "bg-main:", "bg-agent:"))
                or not block_id.startswith(f"{request_id}:")
                or not (kind in {"user_message", "assistant_completed", "thinking_completed",
                                 "tool_completed", "tool_failed", "system_message"} and phase in {"completed", "failed"}
                        or kind == "tool_started" and phase == "started")
                or not isinstance(payload, Mapping)
            ):
                continue
            self._recover_gateway_display(item)
            source = self._recovered_gateway_requests.get(gateway_id)
            if source is not None and request_id.startswith("bg-main:") and request_id != source[1]:
                continue
            if (isinstance(gateway_id, str) and gateway_id in self._owned_gateway_requests
                    and gateway_id not in self._recovered_gateway_requests):
                continue
            if kind == "tool_started" and gateway_id not in self._recovered_gateway_requests:
                continue
            display_payload = {key: value for key, value in payload.items() if key not in _HISTORY_LIVE_PLAN_FIELDS}
            if kind == "user_message" and payload.get("message_id") and any(
                block.role == "user" and block.metadata.get("message_id") == payload["message_id"]
                for block in self.store.snapshot().stable_blocks
            ):
                continue
            display_payload.pop("foreground_gateway_request_id", None)
            if isinstance(gateway_id, str) and gateway_id:
                display_payload["foreground_gateway_request_id"] = gateway_id
            covered = str(item.get("covered_background_request_id") or "")
            replacement = item.get("replaces_live_block_id")
            if (
                kind == "assistant_completed" and request_id.startswith("history:")
                and covered.startswith("bg-main:") and isinstance(replacement, str)
                and replacement.startswith(f"{covered}:assistant:")
            ):
                display_payload["replaces_live_block_id"] = replacement
            self._publish(kind, phase, block_id, display_payload, request_id=request_id)
            if request_id.startswith("bg-main:"):
                background_blocks.setdefault(request_id, []).append(block_id)
            if kind == "assistant_completed" and request_id.startswith("history:") and covered.startswith("bg-main:"):
                timing_id = f"{covered}:completion"
                blocks = [key for key in background_blocks.get(covered, []) if key != timing_id]
                blocks.append(block_id)
                if any(block.block_id == timing_id for block in self.store.snapshot().stable_blocks):
                    blocks.append(timing_id)
                self._publish(
                    "history_blocks_reordered", "completed", f"{covered}:history-order",
                    {"block_ids": blocks, "final_block_id": block_id},
                    request_id=covered,
                )
                self._recovered_background_turns.add(covered)

    # LLM: A persisted slash control is shown as a local user-shaped block but
    # never enters the model queue or canonical conversation messages. The
    # durable control outbox/Gateway receipt remains its sole execution source.
    # 函数用途: 将已成功保存的 `/goal` 等控制命令留在当前 TUI 历史里，方便用户回看自己输入了什么。
    def publish_control_command_input(self, message_id: str, text: str) -> bool:
        normalized = _required_message_id(message_id)
        command_text = str(text or "").strip()
        if not command_text:
            return False
        with self._lock:
            if normalized in self._published_control_commands:
                return False
            self._published_control_commands.add(normalized)
            self._publish(
                "user_message",
                "completed",
                f"control-command:{normalized}",
                {"text": command_text},
                request_id=normalized,
            )
        return True

    # LLM: Esc may target only a currently active manual Compact block created from this TUI's
    # durable outbox identity.  Automatic/background Compact operation ids are intentionally
    # excluded because their cancellation belongs to the active request token.
    # 函数用途: 返回当前 TUI 手动 Compact 的原始控制消息 ID，供 Esc 精确停止。
    def active_manual_compact_control_message_id(self) -> str:
        snapshot = self.store.snapshot()
        for block in reversed(snapshot.active_blocks):
            if block.role != "compact" or block.phase in {
                "completed",
                "failed",
                "interrupted",
            }:
                continue
            operation_id = str(block.metadata.get("operation_id") or "").strip()
            if operation_id.startswith("manual:"):
                return operation_id.removeprefix("manual:")
        return ""

    # LLM: Manual `/compact` cannot stream server-internal percentages over its control POST, but
    # its persisted client operation is a real lifecycle fact. Keep one honest indeterminate block
    # active from outbox enqueue/restore until the canonical receipt resolves.
    # 函数用途: 手动压缩命令一进入可靠 outbox 就显示持续动画，慢模型期间不再像卡死。
    def publish_manual_compact_started(self, operation_id: str) -> None:
        selected = str(operation_id or "").strip()[:128]
        if not selected:
            raise ValueError("manual compact operation id is required")
        self._publish(
            "conversation_compaction_started",
            "started",
            f"manual-compact:{self.session_id}:{selected}",
            {
                "operation_id": f"manual:{selected}",
                "phase": "started",
                "stage": "preparing",
                "percent": 0,
                "indeterminate": True,
            },
        )

    # LLM: Only the durable control receipt may close a manual Compact block. Success removes the
    # spinner before publish_compact_boundary advances generation; a typed user interruption is
    # distinct from provider failure and never pretends that the transcript changed.
    # 函数用途: 根据手动压缩的真实控制回执，以成功、用户中断或失败三态结束动画。
    def publish_manual_compact_terminal(
        self,
        operation_id: str,
        *,
        succeeded: bool,
        interrupted: bool = False,
    ) -> None:
        selected = str(operation_id or "").strip()[:128]
        if not selected:
            raise ValueError("manual compact operation id is required")
        if succeeded and interrupted:
            raise ValueError("successful manual compact cannot be interrupted")
        kind = (
            "conversation_compaction_completed"
            if succeeded
            else "conversation_compaction_failed"
        )
        phase = "completed" if succeeded else ("interrupted" if interrupted else "failed")
        self._publish(
            kind,
            phase,
            f"manual-compact:{self.session_id}:{selected}",
            {
                "operation_id": f"manual:{selected}",
                "phase": phase,
                "stage": "completed" if succeeded else phase,
                "percent": 100 if succeeded else 0,
            },
        )

    # LLM: Manual control completion and streamed auto-compact share one typed boundary. The
    # generation comes from the canonical thread and carries that binding; display text cannot advance compact state.
    # 函数用途: 将一次已提交的会话 Compact 立即同步到历史和固定状态栏，不等待下一次模型调用。
    def publish_compact_boundary(self, generation: int, *, text: str = "") -> None:
        from .renderer import strip_ansi

        normalized_generation = max(0, int(generation or 0))
        if normalized_generation <= 0:
            raise ValueError("compact generation must be positive")
        normalized_text = strip_ansi(str(text or "")).rstrip("\n")
        self._publish(
            "compact_boundary",
            "completed",
            f"compact:{self.session_id}:{normalized_generation}",
            {
                "compact_generation": normalized_generation,
                "thread_id": _tui_thread_id(self),
                "text": normalized_text,
            },
        )


# LLM: 只存 Gateway 执行绑定投影和本地观察 job 去重；二者不授予运行权限、不从展示事件改写。
# 类用途: 为 TuiRuntime 保存用户发出操作时的执行快照，并防止重复接回同一个观察任务。
class _TuiExecutionBindingRuntimeMixin:
    # LLM: 只缓存原claim DTO；已收口前台ID拒绝迟到投影且保留其他目标，不从activity/job猜目标或增加控制权。
    # 函数用途: 更新当前执行目标投影，空目标清除旧绑定；返回是否变化。
    def publish_execution_target(self, payload: object) -> bool:
        from ...agent.gateway_parts.execution_target import GatewayExecutionTarget

        target = GatewayExecutionTarget.from_dict(payload)
        with self._lock:
            if target is not None and target.kind == "request" and target.turn_id in self._completed_gateway_requests:
                return False
            changed = target != self._execution_target
            self._execution_target = target
            if target is not None and target.kind == "request":
                self._bind_foreground_request_thread(target.turn_id, target.thread_id)
            return changed

    # LLM: 只用同源canonical关联确认thread；完成交接中的adapter仍可定位，已确认旧thread不能重标。
    # 函数用途: 把仍在本显示代次的精确前台请求绑定到宿主确认的线程，不改变执行资格。
    def _bind_foreground_request_thread(self, gateway_request_id: str, thread_id: str) -> None:
        if not gateway_request_id or not thread_id:
            return
        with self._lock:
            current_thread = _tui_thread_id(self)
            if current_thread and current_thread != thread_id:
                return
            for local_id, canonical_id in self._foreground_gateway_bindings.items():
                adapter = self._turns.get(local_id) or self._completing_turns.get(local_id)
                if (canonical_id == gateway_request_id and adapter is not None and not adapter._finished
                        and adapter._conversation_reset_generation == self.conversation_reset_generation
                        and (not adapter._thread_id_confirmed or adapter._thread_id == thread_id)):
                    adapter._thread_id = thread_id
                    adapter._thread_id_confirmed = True
                    self._request_thread_id = thread_id

    # LLM: 读取投影不取得控制资格；请求回执、完成事件与显示焦点都不能修改它。
    # 函数用途: 获取用户发出操作时看到的执行绑定副本。
    def execution_target(self) -> dict | None:
        with self._lock:
            return self._execution_target.to_dict() if self._execution_target is not None else None

    # LLM: 完成窗口只否定本页近期收口的前台ID；同锁只清精确request，不能清并发换入的目标或取消服务端工作。
    # 函数用途: 拒用已完成前台快照，并在它仍是当前绑定时撤下；未见完成的后台/远端目标不受影响。
    def clear_completed_execution_target(self, request_id: str) -> bool:
        with self._lock:
            if request_id not in self._completed_gateway_requests:
                return False
            target = self._execution_target
            if target is not None and target.kind == "request" and target.turn_id == request_id:
                self._execution_target = None
            return True

    # LLM: 此窗口只防回执重复接回本地观察 job，无模型、控制或持久执行权限。
    # 函数用途: 原子判断同一 Gateway 请求是否已进入本页观察队列。
    def claim_gateway_job_attachment(self, request_id: str) -> bool:
        with self._lock:
            if request_id in self._attached_gateway_jobs:
                return False
            self._attached_gateway_jobs.add(request_id)
            return True

    # LLM: 仅在 job 尚未成功入队的异常路径调用；不撤销已入队 job，不改服务端输入回执。
    # 函数用途: 回滚一次本地接回失败，让同一持久回执可以安全重试。
    def release_gateway_job_attachment(self, request_id: str) -> None:
        with self._lock:
            self._attached_gateway_jobs.discard(request_id)


# LLM: 后台活动只投影 canonical 状态供显示与轮询，不派生插话/停止目标。
# 类用途: 为 TuiRuntime 提供后台主任务和直属子代理快照的唯一公开更新入口。
class _TuiBackgroundActivityRuntimeMixin:
    # LLM: 仅登记宿主分配的 request ID；和背景事件消费持有同一显示锁，不改变执行权限或状态。
    # 函数用途: 前台接回排队请求时撤下早到背景副本，并拒绝晚到副本；相同正文不同请求不合并。
    def register_gateway_request(self, request_id: str) -> None:
        normalized = _required_request_id(request_id)
        with self._lock:
            if normalized in self._owned_gateway_requests:
                return
            self._owned_gateway_requests.add(normalized)
            self._publish(
                "foreground_request_attached", "completed", f"foreground-attach:{normalized}",
                {"gateway_request_id": normalized}, request_id=normalized,
            )

    # LLM: 调用方持显示锁；只查实际提交的精确身份，未采到thread时由首次canonical来源封口，不比较正文。
    # 函数用途: 让消息页和过程流共用同一个有界前台交付去重判断。
    def _foreground_delivery_already_displayed(self, gateway_request_id: str, thread_id: str) -> bool:
        if not gateway_request_id:
            return False
        key = (gateway_request_id, thread_id, self.conversation_reset_generation)
        if key in self._delivered_foreground_requests:
            return True
        unknown = (gateway_request_id, "", self.conversation_reset_generation)
        if unknown in self._delivered_foreground_requests:
            self._delivered_foreground_requests.discard(unknown)
            self._delivered_foreground_requests.add(key)
            return True
        return False

    # LLM: 调用方持显示锁；过程和正文共用代次/thread围栏，不能把successor当同一显示来源。
    # 函数用途: 判断暂存副本现在是否仍属于本页和这个前台请求。
    def _background_replay_matches_scope(self, generation: int, thread_id: str, adapter) -> bool:
        current_thread = _tui_thread_id(self)
        return (generation == self.conversation_reset_generation
                and (not current_thread or thread_id == current_thread)
                and (adapter is None or not adapter._thread_id_confirmed or adapter._thread_id == thread_id))

    # LLM: 调用方持显示锁；只结束当前代次的精确显示观察，与Gateway ownership和真实执行终态独立。
    # 函数用途: 让Direct和Gateway共用活动块/phase收口，旧回合不影响新代或其他仍在途的回合。
    def _publish_foreground_observation_released(self, observation_id: str, adapter) -> None:
        if adapter is not None and adapter._conversation_reset_generation != self.conversation_reset_generation:
            return
        self._publish(
            "status_updated", "updated", f"foreground-release:{observation_id}",
            {"gateway_request_id": observation_id, "foreground_observation_released": True,
             "foreground_request_id": adapter.request_id if adapter is not None else "",
             "foreground_block_ids": tuple(adapter._display_block_ids) if adapter is not None else ()},
            request_id=observation_id,
        )

    def _recover_gateway_display(self, event: Mapping) -> None:
        """同请求恢复后由 canonical 流负责显示；原观察器仍保留审批和终态责任。"""
        gateway_id = gateway_display_recovery(event)
        thread_id = event.get("thread_id")
        request_id = str(event.get("request_id") or "")
        if (gateway_id not in self._owned_gateway_requests
                or event.get("schema") not in {_BACKGROUND_TRANSCRIPT_SCHEMA, "conversation_history_display.v1"}
                or event.get("kind") not in _BACKGROUND_TRANSCRIPT_KINDS
                or event.get("phase") not in _BACKGROUND_TRANSCRIPT_PHASES
                or not isinstance(thread_id, str) or not thread_id
                or not request_id.startswith(f"bg-main:{thread_id}:")
                or not str(event.get("block_id") or "").startswith(f"{request_id}:")
                or not _accept_thread_frame(self, event, str(event.get("kind") or ""), own_stream=True)):
            return
        self._bind_foreground_request_thread(gateway_id, thread_id)
        recovery = event["payload"]["gateway_recovery"]
        source = (recovery["execution_attempt_id"], request_id)
        if self._recovered_gateway_requests.get(gateway_id) == source:
            return
        if (gateway_id, *source) in self._seen_gateway_display_sources:
            return
        adapter = next((self._turns.get(local_id) or self._completing_turns.get(local_id)
                        for local_id, canonical_id in self._foreground_gateway_bindings.items()
                        if canonical_id == gateway_id), None)
        if adapter is not None and not self._background_replay_matches_scope(
                adapter._conversation_reset_generation, thread_id, adapter):
            return
        blocks = tuple(block.block_id for block in self.store.snapshot().active_blocks
                       if block.metadata.get("foreground_gateway_request_id") == gateway_id)
        self._publish(
            "status_updated", "updated", f"foreground-release:{gateway_id}",
            {"gateway_request_id": gateway_id, "foreground_observation_released": True,
             "foreground_request_id": adapter.request_id if adapter is not None else "",
             "foreground_block_ids": (*blocks, *(adapter._display_block_ids if adapter is not None else ()))},
            request_id=gateway_id,
        )
        self._recovered_gateway_requests[gateway_id] = source
        self._seen_gateway_display_sources.add((gateway_id, *source))
        while len(self._recovered_gateway_requests) > self._owned_gateway_requests.maximum:
            self._recovered_gateway_requests.pop(next(iter(self._recovered_gateway_requests)))
        # 旧代暂存块已经由前台显示过，不能在真实终态时重新补放。
        for pending in (self._deferred_background_events, self._deferred_background_responses):
            for key in tuple(pending):
                if key[0] == gateway_id:
                    pending.pop(key)

    # LLM: 共用显示锁交接有界副本；已完成前台无正文也退休目标，观察未知/入队回滚不伪造完成，不改变服务端状态。
    # 函数用途: 释放前台显示所有权，补回完成缝隙中已经消费但尚未显示的canonical输出。
    def release_gateway_request(
        self, request_id: str, *, replay_deferred: bool = True, completed: bool = True,
    ) -> None:
        normalized = _required_request_id(request_id)
        with self._lock:
            if completed:
                self._completed_gateway_requests.add(normalized)
                self.clear_completed_execution_target(normalized)
            if normalized not in self._owned_gateway_requests:
                return
            adapter = next((value for local_id, value in self._completing_turns.items()
                            if self._foreground_gateway_bindings.get(local_id) == normalized), None)
            if (adapter is not None and adapter._displayed_response_text
                    and (completed or adapter._terminal_response_text)
                    and normalized not in self._recovered_gateway_requests):
                self._delivered_foreground_requests.add(
                    (normalized, adapter._thread_id, adapter._conversation_reset_generation))
            self._owned_gateway_requests.discard(normalized)
            queue_id = f"queue:{normalized}"
            if queue_id in self._observed_queue_ids:
                self._observed_queue_ids.discard(queue_id)
                self._queued_prompts.pop(queue_id, None)
                self._publish("queue_removed", "removed", queue_id,
                              {"queue_id": queue_id}, request_id=normalized)
            self._publish_foreground_observation_released(normalized, adapter)
            deferred = [self._deferred_background_events.pop(key) for key in tuple(self._deferred_background_events)
                        if key[0] == normalized]
            responses = [(key, self._deferred_background_responses.pop(key))
                         for key in tuple(self._deferred_background_responses) if key[0] == normalized]
            if replay_deferred:
                events = [event for generation, thread_id, event in deferred
                          if self._background_replay_matches_scope(generation, thread_id, adapter)]
                self._publish_background_transcript_events_locked(sorted(events, key=lambda item: item["seq"]))
                for (_, thread_id, message_id), (generation, content, events) in responses:
                    if (not self._background_replay_matches_scope(generation, thread_id, adapter)
                            or (adapter is not None and content and content == adapter._displayed_response_text)):
                        continue
                    self.publish_background_response(content, thread_id=thread_id, message_id=message_id,
                                                     display_events=events, gateway_request_id=normalized)
            self._recovered_gateway_requests.pop(normalized, None)

    # LLM: This is the single readback for display polling cadence; it delegates to the same
    # controller that consumes canonical activity snapshots and never parses rendered text.
    # 函数用途: 告诉后台轮询线程当前会话是否需要保持一秒刷新。
    def has_active_background_task(self) -> bool:
        return self._background_activity.is_active()

    # LLM: This display projection accepts only the canonical conversation-agent
    # snapshot. It never starts, stops, retries, or accepts work; equal snapshots
    # are idempotent and zero removes the active block without history.
    # 函数用途: 在输入框附近持续显示真实主任务和直属子代理，任务清零时原位收起。
    def update_background_activity(
        self,
        active_task_count: int,
        snapshot: object | None = None,
    ) -> bool:
        return self._background_activity.update(active_task_count, snapshot)

    # LLM: This is a display-only reconciliation hook for navigation return.
    # It cannot alter active counts, task state, or any backend run record.
    # 函数用途: 返回父代理页面时，先把已经掌握的直属子代理新状态画出来，随后仍由正常轮询全量校准。
    def reconcile_background_subagents(self, value: object) -> bool:
        return self._background_activity.reconcile_subagents(value)

    # LLM: A final background notice may arrive after the active-task block was
    # removed. A typed empty sequence is an authoritative clear, while a value
    # of the wrong type is absent/invalid and must not disturb the last snapshot.
    # 函数用途: 在后台最终回复显示前替换清单；明确空清单会清掉过期 Todo。
    def publish_task_progress_snapshot(
        self,
        items: object,
        *,
        generation_id: object = "",
        plan_revision: object = 0,
    ) -> bool:
        if not isinstance(items, list | tuple):
            return False
        normalized = _normalize_task_progress_items(items)
        normalized_generation = str(generation_id or "").strip()[:240]
        normalized_revision = _nonnegative_int(plan_revision)
        projection = _TuiTaskProgressProjection(
            items=normalized,
            known=True,
            generation_id=normalized_generation,
            plan_revision=normalized_revision,
        )
        with self._lock:
            self._background_activity._state = replace(
                self._background_activity._state,
                task_progress=projection,
            )
            self._publish(
                "task_progress_snapshot",
                "updated",
                f"task-progress:{self.session_id}",
                _task_progress_payload(projection),
                request_id=f"task-progress:{self.session_id}",
            )
        return True

    # LLM: A dequeued ordinary turn is the only client event allowed to replace
    # the visible Todo generation. It clears presentation immediately but does
    # not mutate the durable task_progress ledger or decide task completion.
    # 函数用途: 新一轮用户任务开始时清掉上一轮清单，并登记接下来只接收哪一代快照。
    def activate_task_progress_generation(self, generation_id: object) -> bool:
        normalized = str(generation_id or "").strip()[:240]
        if not normalized:
            return False
        with self._lock:
            self._background_activity._state = replace(
                self._background_activity._state,
                task_progress=_TuiTaskProgressProjection(
                    known=True,
                    generation_id=normalized,
                ),
            )
            self._publish(
                "task_progress_generation_started",
                "started",
                f"task-progress-generation:{self.session_id}",
                {
                    "task_progress_generation_id": normalized,
                    "task_progress_plan_revision": 0,
                },
                request_id=normalized,
            )
        return True


    # LLM: canonical行确认精确请求thread；只去重真实提交身份，未知thread由首次canonical行封口，不按正文合并。
    # 函数用途: 显示已提交正文或过程块，完成交接期间先保留后台副本以防两路都未落屏。
    def publish_background_response(
        self, content: str, *, thread_id: str, message_id: str,
        display_events: tuple[dict[str, object], ...] = (),
        gateway_request_id: str = "",
    ) -> None:
        text = str(content or "").strip()
        if (not text and not display_events) or not thread_id or not message_id:
            return
        request_id = f"history:{thread_id}:{message_id}"
        with self._lock:
            self._bind_foreground_request_thread(gateway_request_id, thread_id)
            for event in display_events:
                if event.get("thread_id") == thread_id:
                    self._recover_gateway_display(event)
            if (gateway_request_id in self._owned_gateway_requests
                    and gateway_request_id not in self._recovered_gateway_requests):
                key = (gateway_request_id, thread_id, message_id)
                self._deferred_background_responses[key] = (self.conversation_reset_generation, text, display_events)
                while len(self._deferred_background_responses) > self._owned_gateway_requests.maximum:
                    self._deferred_background_responses.pop(next(iter(self._deferred_background_responses)))
                return
            if self._foreground_delivery_already_displayed(gateway_request_id, thread_id):
                return
            # 最终回复进入 reducer 时仍会立即 invalidate；额外的一次刷新由
            # needs_periodic_refresh 消费，语义等同 会话运行时 FrameRequester 的终帧请求。
            self._terminal_refresh_pending = True
            if display_events:
                self._publish_recovered_display_events(display_events)
                return
            block_id = f"{request_id}:assistant"
            self._publish(
                "assistant_completed",
                "completed",
                block_id,
                {"text": text, "foreground_gateway_request_id": gateway_request_id},
                request_id=request_id,
            )

    # LLM: Background transcript rows are a display-only Gateway projection.
    # This entry accepts only the frozen schema and the explicit bg-main or
    # bg-agent namespace, then reuses one sequencer/reducer for the current page.
    # 函数用途: 接收同会话公开过程；原页跳过自己的前台副本，完整快照覆盖后不再重放旧流。
    def publish_background_transcript_events(self, value: object) -> int:
        with self._lock:
            return self._publish_background_transcript_events_locked(value)

    # LLM: 调用方持显示锁；owned副本捕获代次/thread，已交付过程去重但保留插话consumed确认，均不改变执行状态。
    # 函数用途: 在同一显示锁内消费观察流、记录来源并推进游标，避免排队回执与事件到达竞争。
    def _publish_background_transcript_events_locked(self, value: object) -> int:
        if not isinstance(value, list | tuple):
            return 0
        consumed_cursor = 0
        for item in value:
            if not isinstance(item, Mapping):
                continue
            try:
                remote_seq = max(0, int(item.get("seq") or 0))
            except (TypeError, ValueError):
                continue
            consumed_cursor = max(consumed_cursor, remote_seq)
            gateway_id = gateway_display_recovery(item) or item.get("gateway_request_id")
            request_id = str(item.get("request_id") or "").strip()
            block_id = str(item.get("block_id") or "").strip()
            kind = str(item.get("kind") or "").strip()
            phase = str(item.get("phase") or "").strip()
            payload = item.get("payload")
            if (
                item.get("schema") != _BACKGROUND_TRANSCRIPT_SCHEMA
                or kind not in _BACKGROUND_TRANSCRIPT_KINDS
                or phase not in _BACKGROUND_TRANSCRIPT_PHASES
                or not request_id.startswith(("bg-main:", "bg-agent:"))
                or not block_id.startswith(f"{request_id}:")
                or not isinstance(payload, Mapping)
            ):
                continue
            thread_id = item.get("thread_id")
            owned_stream = isinstance(gateway_id, str) and gateway_id in self._owned_gateway_requests
            if not _accept_thread_frame(self, item, kind, own_stream=owned_stream):
                continue
            if payload.get("thread_id") and not _accept_thread_frame(self, payload, kind, own_stream=True):
                continue
            thread_id = (thread_id if isinstance(thread_id, str) and thread_id else
                         _tui_thread_id(self) if owned_stream else "")
            self._recover_gateway_display(item)
            source = self._recovered_gateway_requests.get(gateway_id)
            if source is not None and request_id != source[1]:
                continue
            if (isinstance(gateway_id, str) and gateway_id in self._owned_gateway_requests
                    and gateway_id not in self._recovered_gateway_requests):
                self._deferred_background_events[(gateway_id, remote_seq)] = (
                    self.conversation_reset_generation, thread_id,
                    {**item, "seq": remote_seq, "payload": dict(payload)})
                while len(self._deferred_background_events) > self._owned_gateway_requests.maximum:
                    self._deferred_background_events.pop(next(iter(self._deferred_background_events)))
                continue
            if (kind != "active_turn_input_consumed" and isinstance(gateway_id, str)
                    and self._foreground_delivery_already_displayed(gateway_id, thread_id)):
                continue
            if request_id in self._recovered_background_turns and kind != "active_turn_input_consumed":
                continue
            if kind == "active_turn_input_submitted":
                raw_ids = payload.get("client_message_ids")
                message_ids = tuple(
                    dict.fromkeys(
                        str(item or "").strip()
                        for item in (raw_ids if isinstance(raw_ids, (list, tuple)) else ())
                        if str(item or "").strip()
                    )
                )
                if message_ids:
                    _replay_submitted_active_turn_inputs(
                        self,
                        payload.get("messages"),
                        request_id=request_id,
                        provider_call_id=str(payload.get("provider_call_id") or ""),
                        skip_message_ids=set(),
                    )
                continue
            if kind == "active_turn_input_consumed":
                raw_ids = payload.get("client_message_ids")
                message_ids = tuple(
                    dict.fromkeys(
                        str(item or "").strip()
                        for item in (
                            raw_ids if isinstance(raw_ids, (list, tuple)) else ()
                        )
                        if str(item or "").strip()
                    )
                )
                if message_ids:
                    promoted_ids = _promote_active_turn_input_ids(
                        self,
                        message_ids,
                        request_id=request_id,
                    )
                    _replay_consumed_active_turn_inputs(
                        self,
                        payload.get("messages"),
                        request_id=request_id,
                        skip_message_ids=set(promoted_ids),
                    )
                    # 已确认是终态:重连/切视角时按纯身份补一次确认事件,挡住此后任何迟到的
                    # "已提交/已入队"重放把这条消息重新挂成未确认(用户行已由上面补放)。
                    _confirm_active_turn_input_ids(
                        self,
                        message_ids,
                        request_id=request_id,
                    )
                continue
            display_payload = dict(payload)
            if thread_id:
                display_payload["thread_id"] = thread_id
            display_payload.pop("foreground_gateway_request_id", None)
            if isinstance(gateway_id, str) and gateway_id:
                display_payload["foreground_gateway_request_id"] = gateway_id
            self._publish(
                kind,
                phase,
                block_id,
                display_payload,
                request_id=request_id,
            )
        return consumed_cursor

    # LLM: A canonical child terminal status may arrive after its subprocess was
    # killed before emitting final display events. This closes only active blocks
    # in that exact bg-agent namespace; it cannot change task or model state.
    # 函数用途: 子代理已结束但最后一条展示事件丢失时，收起其遗留的思考、工具或 Compact 动画。
    def settle_agent_transcript(self, run_id: str, *, status: str) -> int:
        selected = validate_opaque_id(str(run_id or ""), kind="run_id")
        normalized_status = str(status or "").strip().upper()
        phase = (
            "completed"
            if normalized_status == "DONE"
            else "interrupted"
            if normalized_status in {"CANCELLED", "ABANDONED", "TAKEN_OVER"}
            else "failed"
        )
        prefix = f"bg-agent:{selected}:"
        active = tuple(
            block
            for block in self.store.snapshot().active_blocks
            if block.block_id.startswith(prefix)
            and block.role in {"assistant", "thinking", "tool_input", "tool", "compact"}
        )
        for block in active:
            attempt_suffix = block.block_id[len(prefix) :].split(":", 1)[0]
            request_id = f"{prefix}{attempt_suffix}" if attempt_suffix else prefix.rstrip(":")
            if block.role == "tool":
                kind = "tool_completed" if phase == "completed" else "tool_failed"
                payload = {"ok": phase == "completed"}
            elif block.role == "tool_input":
                kind = "tool_input_completed"
                payload = {}
            elif block.role == "compact":
                kind = (
                    "conversation_compaction_completed"
                    if phase == "completed"
                    else "conversation_compaction_failed"
                )
                payload = {}
            else:
                kind = (
                    "assistant_completed"
                    if block.role == "assistant"
                    else "thinking_completed"
                )
                payload = {}
            self._publish(
                kind,
                phase,
                block.block_id,
                payload,
                request_id=request_id,
            )
        return len(active)


# LLM: 仅显示投影，不创建执行状态；共用原 runtime 的锁和 journal。
# 类用途: 按单调选择版本更新模型显示，拒绝迟到回执。
class _TuiSelectionProjectionMixin:
    # LLM: 已确认选择只进显示事件，不能热改在途快照；迟到结果不能覆盖新版本。
    # 函数用途: 刷新欢迎卡模型名，不新增聊天消息或重置会话。
    def publish_model_selection(self, model: str, *, revision: int | None = None,
                                thread_id: str = "", bound: bool = True) -> JournalAppendResult | None:
        with self._lock:
            current_thread = _tui_thread_id(self)
            if thread_id and current_thread and thread_id != current_thread:
                return None
            current = self._selected_model_revision
            if current is not None and (revision is None or revision < current):
                return None
            if not bound and (self._selected_model_confirmed or self._observed_model_name):
                return None
            if revision is not None:
                self._selected_model_revision = revision
            self._selected_model_confirmed = bound
            return self._publish("session_model_selected", "updated", f"session:{self.session_id}",
                                 {"model": model, "selection_revision": revision})

    def _backfill_model_name(self, model: object) -> None:
        # 调用方持会话锁并已核对回合归属；遥测只填当前会话缺少的名字。
        if not isinstance(model, str) or not model or self._selected_model_confirmed or self._observed_model_name:
            return
        self._observed_model_name = model
        self._publish("session_model_selected", "updated", f"session:{self.session_id}", {"model": model})


# LLM: 会话初始化与输入接受投影使用同一 store/锁；不新建执行队列或第二本计时账，生命周期由派生 runtime 执行。
# 类用途: 建立 TUI 会话容器，管理欢迎卡、连接和排队输入的显示事实。
class _TuiSessionRuntimeMixin(
    _TuiSelectionProjectionMixin,
    _TuiExecutionBindingRuntimeMixin,
    _TuiConversationBoundaryRuntimeMixin,
    _TuiBackgroundActivityRuntimeMixin,
    TuiPermissionRuntimeMixin,
):
    # LLM: session_id 固定一个 UI 生命周期；去重编号仅短期有界保留，持久游标负责历史推进，不能影响任务执行。
    # 函数用途: 创建单调事件流、历史游标及本页已提交请求关联；这些显示集合没有执行或审批权。
    def __init__(self, session_id: str, *, store: TuiStateStore | None = None) -> None:
        normalized = str(session_id or "default").strip() or "default"
        self.session_id = normalized
        self.store = store or TuiStateStore()
        self._sequencer = TuiEventSequencer(
            f"tui:session:{normalized}",
            session_id=normalized,
        )
        self._turns: dict[str, TuiTurnEventAdapter] = {}
        self._retired_turns: dict[str, TuiTurnEventAdapter] = {}
        self._completing_turns: dict[str, TuiTurnEventAdapter] = {}
        from ..turn_completion import TurnCompletionLedger

        self.completions = TurnCompletionLedger()
        self._owned_gateway_requests = TuiIdentityWindow()
        self._recovered_gateway_requests: dict[str, tuple[str, str]] = {}
        self._seen_gateway_display_sources = TuiIdentityWindow()
        self._completed_gateway_requests = TuiIdentityWindow()
        self._delivered_foreground_requests = TuiIdentityWindow()
        self._deferred_background_events: dict[tuple[str, int], tuple[int, str, dict]] = {}
        self._deferred_background_responses: dict[tuple[str, str, str], tuple[int, str, tuple]] = {}
        self._attached_gateway_jobs = TuiIdentityWindow()
        self._execution_target = None
        self._pending_steers: dict[str, str] = {}
        self._queued_prompts: dict[str, str] = {}
        self._observed_queue_ids: set[str] = set()
        self._foreground_gateway_bindings: dict[str, str] = {}
        self._published_control_commands = TuiIdentityWindow()
        self._console_index = 0
        self._console_turn_scope = threading.local()
        self.background_message_cursor = 0
        self.background_message_thread_id = ""
        self._request_thread_id = ""
        self.history_before_cursor = 0
        self.background_event_stream_id = ""
        self._recovered_background_turns = TuiIdentityWindow()
        self._notice_text = ""
        self._notice_kind = ""
        self._notice_until = 0.0
        self._terminal_refresh_pending = False
        self._lock = threading.RLock()
        self._permission_coordinator = TuiPermissionCoordinator(self)
        self._background_activity = _TuiBackgroundActivityController(self)
        self.conversation_reset_generation = 0
        self._selected_model_revision: int | None = None
        self._selected_model_confirmed = False
        self._observed_model_name = ""
        self._assistant_reply_first_number = 1
        self._conversation_history_binding = None

    # LLM: worker传入共享历史和原锁，runtime仅负责成功new时清理，不复制或持久化第二份正文。
    # 函数用途: 注册当前worker实际使用的会话历史。
    def bind_conversation_history(self, history, history_lock, outputs):
        with self._lock:
            self._conversation_history_binding = (history, history_lock, outputs)

    # LLM: IO仍在锁外；reset围栏内原子提交快照和外部审批，跨owner激活须等外层runtime锁释放后再争取adapter锁。
    # 函数用途: 在同一reset锁内发表当前快照，出锁后安全切换审批面板。
    def apply_conversation_snapshot(self, generation, publish):
        with self._permission_coordinator.deferred_activation():
            with self._lock:
                return True if generation != self.conversation_reset_generation else publish()

    # LLM: 只能在/new服务端成功后调用；同锁清空前后台显示缓存，保留controller实例，不取消业务任务或改变transport session_id。
    # 函数用途: 清空旧历史游标与显示投影，新会话继续使用原终端通道。
    def publish_conversation_reset(self, thread_id: str) -> JournalAppendResult:
        with self._lock:
            self.conversation_reset_generation += 1
            self._selected_model_revision = None
            self._selected_model_confirmed = False
            self._observed_model_name = ""
            self._assistant_reply_first_number = 1
            if self._conversation_history_binding is not None:
                history, history_lock, outputs = self._conversation_history_binding
                with history_lock:
                    history.clear()
                outputs.clear()
            self.background_message_cursor = 0
            self.background_message_thread_id = thread_id
            self._request_thread_id = thread_id
            self.history_before_cursor = 0
            self.background_event_stream_id = ""
            self._recovered_gateway_requests.clear()
            self._seen_gateway_display_sources.clear()
            # 只退休显示责任，worker仍须将这些在途回合按原身份收口。
            self._retired_turns.update(self._turns)
            self._turns.clear()
            self._execution_target = None
            self._pending_steers.clear()
            # 已入队任务继续执行，保留原提问及 Gateway 观察任务的只读身份。
            self._background_activity._state = _TuiBackgroundActivityState(thread_id=thread_id)
            return self._publish("conversation_reset", "completed", f"new:{thread_id}", {"thread_id": thread_id})

    # LLM: 仅将后台完整读取结果投影为 UI 健康事件；重复结果不写 journal，不改 Gateway/turn/队列状态。
    # 函数用途: 刷新失败时通知界面显示旧状态提示，恢复后清除；返回是否需要重绘。
    def publish_background_sync_status(self, *, ok: bool) -> bool:
        if not isinstance(ok, bool):
            raise ValueError("background sync requires boolean ok")
        with self._lock:
            if self.store.snapshot().background_sync_failed == (not ok):
                return False
            return self._publish(
                "background_sync_changed", "updated", f"sync:{self.session_id}", {"ok": ok},
            ).accepted

    def publish_background_sync_observation(self, observation: TuiSyncObservation) -> bool:
        with self._lock:
            if self.store.snapshot().background_sync_observation == observation:
                return False
            return self._publish(
                "background_sync_changed", "updated", f"sync:{self.session_id}",
                {"ok": False, "observation": asdict(observation)},
            ).accepted

    # LLM: publish_session 只携带公开品牌/模型/目录元数据，真实配置与 secret 不进入 UI event。
    # 函数用途: 发布一次欢迎卡事件。
    def publish_session(self, *, version: str, model: str, workspace: str) -> JournalAppendResult:
        return self._publish(
            "session_started",
            "completed",
            f"session:{self.session_id}",
            {"version": version, "model": model, "workspace": workspace},
        )

    # LLM: readiness start 是从真实 Gateway wait 发出的临时 UI 事实；它不创建 turn、请求或第二个健康状态源。
    # 函数用途: 在 TUI 中开始显示 Gateway 连接动画。
    def publish_connection_check(self) -> JournalAppendResult:
        return self._publish(
            "connection_started",
            "started",
            f"connection:{self.session_id}:gateway",
            {"text": "Connecting to Gateway"},
        )

    # LLM: preflight 终态仅接收就绪/准备结果和结构化错误码；不能从异常正文猜历史损坏或泄漏端点密钥。
    # 函数用途: 结束启动动画，区分服务不可用与会话历史尚未恢复成功。
    def resolve_connection_check(
        self,
        *,
        ok: bool,
        error_code: str = "",
    ) -> JournalAppendResult:
        return self._publish(
            "connection_resolved",
            "completed" if ok else "failed",
            f"connection:{self.session_id}:gateway",
            {
                "ok": bool(ok),
                "error_code": str(error_code or ""),
                "text": "" if ok else (
                    "会话历史恢复失败，未开始处理任务。"
                    if error_code == "GATEWAY_HISTORY_UNAVAILABLE"
                    else "Gateway is unavailable."
                ),
            },
        )

    # LLM: 输入接受时捕获单调时钟，排队等待包含在总耗时；队列显示身份及原提升行为不改。
    # 函数用途: 立即显示空闲提交，或把运行中提交登记成可回取的用户队列预览。
    def enqueue_prompt(self, request_id: str, text: str, *, queued: bool, observed: bool = False) -> None:
        normalized = _required_request_id(request_id)
        if not observed:
            self.completions.accept(normalized)
        if queued:
            queue_id = f"queue:{normalized}"
            with self._lock:
                self._queued_prompts[queue_id] = str(text)
                if observed:
                    self._observed_queue_ids.add(queue_id)
                self._publish(
                    "queue_added",
                    "queued",
                    queue_id,
                    {"queue_id": queue_id, "text": str(text), "priority": "next",
                     "editable": queue_id not in self._observed_queue_ids},
                    request_id=normalized,
                )
            return
        self._publish(
            "user_message",
            "completed",
            f"user:{normalized}",
            {"text": str(text)},
            request_id=normalized,
        )

    # LLM: Active-turn input stays in a session-local receipt map until the runtime emits the
    # same opaque client id at the real model-injection boundary; acceptance alone is not proof.
    # 函数用途: 在 Gateway 接收补充消息前先固定显示“正在插入当前任务”的等待项。
    def enqueue_active_turn_input(self, message_id: str, text: str) -> None:
        normalized = _required_message_id(message_id)
        with self._lock:
            if normalized in self._pending_steers:
                raise KeyError(f"TUI pending steer already exists: {normalized}")
            self._pending_steers[normalized] = str(text)
            self._publish(
                "steer_added",
                "queued",
                f"steer:{normalized}",
                {"message_id": normalized, "text": str(text)},
            )

    # LLM: Rejected active-turn delivery removes only the exact local receipt. The caller may
    # then enqueue one ordinary ChatJob through the existing canonical queue.
    # 函数用途: 活动回合补充未被接收时撤销等待项，允许同一正文安全回退为下一条消息。
    def cancel_active_turn_input(self, message_id: str) -> bool:
        normalized = _required_message_id(message_id)
        with self._lock:
            if normalized not in self._pending_steers:
                return False
            self._pending_steers.pop(normalized, None)
            self._publish(
                "steer_removed",
                "removed",
                f"steer:{normalized}",
                {"message_id": normalized},
            )
        return True

    # LLM: Promotion intersects runtime-confirmed ids with this TUI's local receipt map. The
    # public bool wrapper remains the keybinding/test contract; the exact-id helper lets replay
    # render only committed rows that were not already promoted from local pending state.
    # 函数用途: 按精确消息 ID 将真正注入模型的补充消息移入当前回合历史。
    def promote_active_turn_inputs(
        self,
        message_ids: tuple[str, ...],
        *,
        request_id: str,
    ) -> bool:
        return bool(
            _promote_active_turn_input_ids(
                self,
                message_ids,
                request_id=request_id,
            )
        )

    # LLM: queued identity 只查 runtime 在 queue_added 时登记的 request 映射，input controller 不能按 pending 数量或文案猜测。
    # 函数用途: 判断一个尚在真实任务队列中的 request 是否属于可回取输入。
    def has_queued_prompt(self, request_id: str) -> bool:
        queue_id = f"queue:{_required_request_id(request_id)}"
        with self._lock:
            return queue_id in self._queued_prompts and queue_id not in self._observed_queue_ids

    # LLM: restore_prompts 只接受已从 canonical Queue 原子移除的 request id；每项发 queue_restored 并删除同一映射。
    # 函数用途: 将尚未执行的排队消息从 TUI 预览撤下，供输入控制器恢复编辑。
    def restore_prompts(self, request_ids: tuple[str, ...]) -> None:
        normalized_ids = tuple(_required_request_id(item) for item in request_ids)
        with self._lock:
            normalized_ids = tuple(item for item in normalized_ids
                                   if f"queue:{item}" not in self._observed_queue_ids)
            missing = [
                request_id
                for request_id in normalized_ids
                if f"queue:{request_id}" not in self._queued_prompts
            ]
            if missing:
                raise KeyError(f"TUI queued prompts not found: {missing!r}")
            for request_id in normalized_ids:
                queue_id = f"queue:{request_id}"
                self._publish(
                    "queue_restored",
                    "restored",
                    queue_id,
                    {"queue_id": queue_id},
                    request_id=request_id,
                )
                self._queued_prompts.pop(queue_id, None)
                self.release_gateway_request(request_id)

# LLM: TuiRuntime 统一拥有 session 事件序号与 turn adapter；mixin 共享唯一 publish/store 和初始化。
# 类用途: 管理活动回合生命周期、临时通知和同一会话事件发布。
class TuiRuntime(_TuiSessionRuntimeMixin):
    # LLM: 仅给调用线程绑定原adapter；嵌套调用退出后恢复，不能把旧worker的console当成新会话系统消息。
    # 函数用途: 让原local/Gateway控制台输出共享回合围栏，不改只读执行路径。
    @contextmanager
    def turn_console_output(self, adapter: TuiTurnEventAdapter | None):
        previous = getattr(self._console_turn_scope, "adapter", None)
        self._console_turn_scope.adapter = adapter if adapter is not None else previous
        try:
            yield
        finally:
            self._console_turn_scope.adapter = previous

    # LLM: 命令输出仍进typed system块；worker线程内先核原adapter围栏，其它线程的系统消息不受牵连。
    # 函数用途: 追加当前命令结果，拒绝reset后旧回合绕过正文入口的控制台输出。
    def write_console(self, text: str) -> None:
        from .renderer import strip_ansi

        normalized = strip_ansi(str(text or "")).rstrip("\n")
        if not normalized:
            return
        with self._lock:
            adapter = getattr(self._console_turn_scope, "adapter", None)
            if adapter is not None and not adapter._display_current():
                return
            self._console_index += 1
            block_id = f"console:{self.session_id}:{self._console_index}"
            self._publish(
                "system_message",
                "completed",
                block_id,
                {"text": normalized},
            )

    # LLM: notice 是有界的输入交互提示，不写事件 journal/会话历史；kind 只供同类提示做结构化替换/清理，禁止解析文案做机器判断。
    # 函数用途: 在 footer 短暂显示双击退出、只读拒绝等按键提示，并标记提示来源以免后台刷新误清用户反馈。
    def set_notice(
        self,
        text: str,
        *,
        duration_seconds: float = 0.8,
        notice_kind: str = "interaction",
    ) -> None:
        normalized = str(text or "")
        with self._lock:
            self._notice_text = normalized
            self._notice_kind = (
                str(notice_kind or "interaction").strip() or "interaction"
                if normalized
                else ""
            )
            self._notice_until = (
                time.monotonic() + max(0.0, float(duration_seconds or 0.0))
                if normalized
                else 0.0
            )
        self.store.invalidate()

    # LLM: Conditional clearing compares typed notice kind, never rendered prose. A stale
    # agent-startup refresh therefore cannot erase copy, delivery, rejection, or stop feedback.
    # 函数用途: 仅在提示属于指定来源时清除它；不传来源时显式清除当前任意短提示。
    def clear_notice(self, *, expected_kind: str = "") -> bool:
        expected = str(expected_kind or "").strip()
        with self._lock:
            if expected and self._notice_kind != expected:
                return False
            if not self._notice_text:
                return False
            self._notice_text = ""
            self._notice_kind = ""
            self._notice_until = 0.0
        self.store.invalidate()
        return True

    # LLM: notice expiry 只读 monotonic deadline 并清 UI 临时字段；不得发布 system_message 或修改 reducer status。
    # 函数用途: 返回当前尚未过期的输入提示。
    def notice(self) -> str:
        now = time.monotonic()
        with self._lock:
            if self._notice_text and now >= self._notice_until:
                self._notice_text = ""
                self._notice_kind = ""
                self._notice_until = 0.0
            return self._notice_text

    def notice_kind(self) -> str:
        now = time.monotonic()
        with self._lock:
            if self._notice_text and now >= self._notice_until:
                self._notice_text = ""
                self._notice_kind = ""
                self._notice_until = 0.0
            return self._notice_kind

    # LLM: Periodic refresh stays alive only for time-varying typed state. Expired notices and
    # committed background terminals each request exactly one follow-up frame so an invalidate
    # racing the prior render cannot leave stale Working/final text painted. A retained terminal-
    # agent roster is interactive but static and must not redraw forever merely because its block
    # remains mounted.
    # 函数用途: 以快照真实活动决定动画；提示到期或终态各补一帧，未勾完的清单不让空闲页面持续刷新。
    def needs_periodic_refresh(self) -> bool:
        now = time.monotonic()
        with self._lock:
            notice_expired = bool(
                self._notice_text
                and self._notice_until > 0.0
                and now >= self._notice_until
            )
            if notice_expired:
                self._notice_text = ""
                self._notice_kind = ""
                self._notice_until = 0.0
            notice_active = bool(
                self._notice_text
                and self._notice_until > 0.0
                and now < self._notice_until
            )
            terminal_refresh_pending = self._terminal_refresh_pending
            self._terminal_refresh_pending = False
        if notice_active or notice_expired or terminal_refresh_pending:
            return True
        snapshot = self.store.snapshot()
        return snapshot.has_active_work or any(
            block.role in {"connection", "thinking", "compact", "model_retry"}
            for block in snapshot.active_blocks
        )

    # LLM: 在途/退休/完成交接共用唯一adapter，已有request DTO可确认thread；重复dequeue不重放turn_started；
    # show-prompt 诊断轮可显式延迟 assistant 正文，保证终态 prompt 先于 response 落屏。
    # 函数用途: 从队列切换为运行中回合，启动 thinking，并按请求决定是否暂存回答正文。
    def begin_turn(
        self,
        request_id: str,
        *,
        task_progress_generation_id: str = "",
        defer_assistant_display: bool = False,
    ) -> TuiTurnEventAdapter:
        normalized = _required_request_id(request_id)
        with self._lock:
            existing = (self._turns.get(normalized) or self._retired_turns.get(normalized)
                        or self._completing_turns.get(normalized))
            if existing is not None:
                return existing
            queue_id = f"queue:{normalized}"
            queued_text = self._queued_prompts.get(queue_id)
            if queued_text is not None:
                self._publish(
                    "queue_promoted",
                    "removed",
                    f"user:{normalized}",
                    {"queue_id": queue_id, "text": queued_text},
                    request_id=normalized,
                )
                self._queued_prompts.pop(queue_id, None)
                self._observed_queue_ids.discard(queue_id)
            self._foreground_gateway_bindings[normalized] = task_progress_generation_id or normalized
            adapter = TuiTurnEventAdapter(
                self,
                normalized,
                defer_assistant_display=defer_assistant_display,
            )
            self._turns[normalized] = adapter
            target = self._execution_target
            if target is not None and target.kind == "request":
                self._bind_foreground_request_thread(target.turn_id, target.thread_id)
            self.activate_task_progress_generation(
                task_progress_generation_id or normalized
            )
            adapter.start()
            return adapter

    # LLM: finalize不持runtime锁；已知完成先同锁退休双ID，失败/中断亦同；outcome_unknown只结束观察，不否定服务端活动。
    # 函数用途: 收口原回合、释放观察并清全部完成引用；旧代不重放，未知编号仍抛出。
    def complete_turn(self, request_id: str, summary: TuiTurnSummary) -> None:
        normalized = _required_request_id(request_id)
        with self._lock:
            adapter = self._turns.pop(normalized, None) or self._retired_turns.pop(normalized, None)
            if adapter is not None:
                self._completing_turns[normalized] = adapter
                gateway_id = self._foreground_gateway_bindings.get(normalized, normalized)
                if not summary.outcome_unknown:
                    for completed_id in (normalized, gateway_id):
                        self._completed_gateway_requests.add(completed_id)
                        self.clear_completed_execution_target(completed_id)
        if adapter is None:
            raise KeyError(f"TUI turn not started: {normalized}")
        try:
            adapter.finalize(summary)
        finally:
            with self._lock:
                gateway_id = self._foreground_gateway_bindings.get(normalized, normalized)
                try:
                    if adapter._conversation_reset_generation == self.conversation_reset_generation:
                        if gateway_id not in self._owned_gateway_requests:
                            self._publish_foreground_observation_released(gateway_id, adapter)
                        displayed = bool(summary.response_text) and (
                            str(summary.response_text).strip() == adapter._displayed_response_text)
                        self.release_gateway_request(gateway_id, replay_deferred=not ((summary.ok or summary.work_pending) and displayed),
                                                     completed=not summary.outcome_unknown)
                    else:
                        self._owned_gateway_requests.discard(gateway_id)
                        for pending in (self._deferred_background_events, self._deferred_background_responses):
                            for key in tuple(pending):
                                if key[0] == gateway_id:
                                    pending.pop(key)
                finally:
                    self._foreground_gateway_bindings.pop(normalized, None)
                    self._completing_turns.pop(normalized, None)

    # LLM: interrupt intent 只更新当前唯一活动 adapter 的显示阶段；真正取消仍由 Conversation control 和 cancellation token 执行。
    # 函数用途: 在停止请求离开 UI 线程前立即把当前回合标为正在中断。
    def request_interrupt(self) -> bool:
        with self._lock:
            active = tuple(self._turns.values())
        if not active:
            return False
        active[-1].request_interrupt()
        return True

    # LLM: 命令只创建原 FIFO 控制器，不进入 _turns、不切主任务进度；调用方必须在结束时取消未决面板。
    # 函数用途: 给一次显式命令提供独立审批入口，让它与主子任务按原队列交互。
    def command_permission_controller(self, request_id: str) -> _TuiPermissionController:
        return _TuiPermissionController(ExternalTuiPermissionOwner(self, _required_request_id(request_id)))

    # LLM: Child requests are server-projected exact contracts. The coordinator
    # decorates only display text, queues them with foreground approvals, and
    # invokes the supplied writer for the original request on user selection.
    # 函数用途: 将当前会话等待中的子代理工具审批同步到统一底部面板。
    def sync_agent_permission_requests(
        self,
        value: object,
        *,
        decision_writer: Callable[
            [str, ToolApprovalRequest, ToolApprovalDecision],
            object,
        ],
        interest_id: str = "",
        complete: bool = True,
        observation: ExternalPermissionObservation | None = None,
    ) -> bool:
        return self._permission_coordinator.sync_external(
            value,
            decision_writer=decision_writer,
            controller_factory=_TuiPermissionController, interest_id=interest_id,
            complete=complete, observation=observation,
        )

    # LLM: 统一 publish 锁住 sequencer+store，任何来源都不能让较大 seq 先进入 journal。
    # 函数用途: 生成并发布一条 session stream TuiEvent。
    def _publish(
        self,
        kind: str,
        phase: str,
        block_id: str,
        payload: dict[str, Any] | None = None,
        *,
        request_id: str = "",
    ) -> JournalAppendResult:
        with self._lock:
            event = self._sequencer.emit(
                kind,
                phase,
                block_id,
                payload,
                request_id=request_id,
                turn_id=request_id,
            )
            return self.store.publish(event)


# LLM: TuiTurnEventAdapter四入口共享typed生命周期/block identity；本地/旧Gateway raw不公开，原完整committed响应才进入正文。
# 类用途: 把一次本地或 Gateway 回合的流式输出、工具事件和终态写入 TuiRuntime。
class TuiTurnEventAdapter:
    # LLM: adapter只记当前显示block/完整committed候选、工具卡与续跑代次；raw只计量，候选不授状态/权限或跨segment保存。
    # defer_assistant_display 只改变显式 show-prompt 的展示顺序，不改变终态 response 或会话保存。
    # 函数用途: 固定原会话显示代次并初始化回合，重置后旧adapter不得把上下文数值写进新线程。
    def __init__(
        self,
        runtime: TuiRuntime,
        request_id: str,
        *,
        defer_assistant_display: bool = False,
    ) -> None:
        self.runtime = runtime
        self.request_id = request_id
        self._conversation_reset_generation = runtime.conversation_reset_generation
        self._thread_id = _tui_thread_id(runtime)
        self._thread_id_confirmed = False
        self.turn_block_id = f"turn:{request_id}"
        self.thinking_block_id = f"thinking:{request_id}:0"
        self._thinking_active = False
        self._thinking_index = 0
        self._thinking_text = ""
        self._thinking_started_at = 0.0
        self._late_thinking_completion_expected = False
        self._compact_active = False
        self._compact_block_id = ""
        self._compact_payload: dict[str, object] = {}
        # generation 只负责拒绝旧代事件；每个 operation 都有独立动画。
        # live 候选结束后 transcript fallback 会从自己的真实阶段重新开始，
        # 不能继承上一候选的百分比而让用户误以为它已经推进。
        self._compact_progress_generation = 0
        self._compact_progress_operation_id = ""
        self._compact_progress_percent = 0
        self._assistant_index = 0
        self._assistant_block_id = ""
        self._assistant_text = ""
        self._model_candidate_text = ""
        # 非负数是下一序号；-1仅关闭候选输入，-2表示取消/后继取代且拒绝旧采纳帧。
        self._public_text_calls: dict[str, int] = {}
        self._public_text_call = ""
        self._public_text_work = 0
        self._public_text_commits = TuiIdentityWindow(maximum=256)
        self._terminal_response_text = ""
        self._displayed_response_text = ""
        self._display_block_ids: set[str] = set()
        self._committed_model_calls: set[str] = set()
        self._committed_commentary: list[str] = []
        self._submitted_input_boundaries: set[tuple[str, tuple[str, ...]]] = set()
        self._output_chars = 0
        self._output_bytes = 0
        self._defer_assistant_display = bool(defer_assistant_display)
        self._tool_blocks: set[str] = set()
        # 尚未收到终态的工具卡（按开始顺序）；续跑边界只收口这些卡，已终态的卡不会再收到第二个终态。
        self._open_tool_blocks: dict[str, None] = {}
        # 已消费的 turn_resumed 次数；大于 0 时工具卡与审批块号带代次，避免与上一代同轮同序号的卡撞号。
        self._resume_generation = 0
        self._tool_input_projector = ToolInputProgressEventProjector(
            block_prefix=f"tool-input:{request_id}",
            event_writer=lambda kind, phase, block_id, payload: self._publish(
                kind, phase, block_id, dict(payload), request_id=self.request_id),
        )
        self._runtime_progress_index = 0
        # 本回合的模型重连动画行：序号只增不减，当前行号为空表示没有在重连。
        self._model_retry_index = 0
        self._model_retry_block_id = ""
        self._interrupt_requested = False
        self._finished = False
        self._lock = threading.RLock()
        self._permissions = _TuiPermissionController(self)

    # LLM: 代次/thread核验和提交共锁；只记accepted块ID与final正文，交接不把被围栏拒绝当已显示。
    # 函数用途: 原子拒绝晚到事件并记录真正提交的显示结果，供完成交接精确去重和清理。
    def _publish(self, kind, phase, block_id, payload=None, *, request_id=""):
        with self.runtime._lock:
            if not self._display_current():
                return JournalAppendResult("rejected", "retired_turn")
            if not _accept_thread_frame(self.runtime, payload, kind, own_stream=True):
                return JournalAppendResult("rejected", "foreign_thread")
            gateway_id = self.runtime._foreground_gateway_bindings.get(self.request_id, self.request_id)
            if gateway_id in self.runtime._recovered_gateway_requests and (
                kind.startswith(("thinking_", "assistant_", "tool_", "conversation_compaction_"))
                or kind == "compact_boundary"
                or kind == "system_message" and (payload or {}).get("source_kind") == "turn_timing"
            ):
                return JournalAppendResult("rejected", "recovered_display_source")
            result = self.runtime._publish(kind, phase, block_id,
                {**(payload or {}), "thread_id": (payload or {}).get("thread_id") or self._thread_id or _tui_thread_id(self.runtime)}, request_id=request_id)
            if result.accepted:
                self._display_block_ids.add(block_id)
                if kind == "assistant_completed":
                    self._displayed_response_text = str((payload or {}).get("text") or "").strip()
            return result

    # LLM: 调用方持runtime锁；空thread兼容旧调用，身份变化与reset均使旧adapter失去显示责任。
    # 函数用途: 判断此回合是否仍属于当前可见线程，而非仅看reset计数。
    def _display_current(self) -> bool:
        thread_id = _tui_thread_id(self.runtime)
        return not self._finished and self._conversation_reset_generation == self.runtime.conversation_reset_generation and not (
            self._thread_id and thread_id and self._thread_id != thread_id)

    # LLM: start 只允许一次，并先发布 turn_started 再发布 thinking_started，顺序由 runtime 全局 seq 保证。
    # 函数用途: 启动回合与等待模型的活动块。
    def start(self) -> None:
        with self._lock:
            if self._thinking_active or self._finished:
                return
            self._publish(
                "turn_started",
                "started",
                self.turn_block_id,
                {"activity": "Thinking"},
                request_id=self.request_id,
            )
            self._thinking_started_at = time.time()
            self._publish(
                "thinking_started",
                "started",
                self.thinking_block_id,
                {"started_at": self._thinking_started_at},
                request_id=self.request_id,
            )
            self._thinking_active = True

    # LLM: 此事件只确认用户已发出 typed interrupt intent，不提前伪造后端终态；重复按键可幂等重发控制但只发布一次显示状态。
    # 函数用途: 立即把活动回合切换为 Interrupting，等待 worker 的真实 interrupted/completed 终态。
    def request_interrupt(self) -> None:
        with self._lock:
            if self._finished or getattr(self, "_interrupt_requested", False):
                return
            self._interrupt_requested = True
            self._publish(
                "turn_interrupt_requested",
                "updated",
                self.turn_block_id,
                {"activity": "Interrupting"},
                request_id=self.request_id,
            )

    # LLM: Gateway sink 只负责原子写决定文件，request/decision 都已由 shared approval contract 校验；本地模式保持 None。
    # 函数用途: 为当前 Gateway 回合安装审批答复写回函数。
    def configure_gateway_permission_sink(
        self,
        sink: Callable[[ToolApprovalRequest, ToolApprovalDecision], None],
    ) -> None:
        self._permissions.configure_gateway_sink(sink)

    # LLM: 清理仅移除跨进程 sink；尚未收口的 pending request 会在 finalize 中按 cancelled 关闭，不能静默丢失。
    # 函数用途: 在 Gateway 轮询结束后解除审批文件写回函数。
    def clear_gateway_permission_sink(self) -> None:
        self._permissions.clear_gateway_sink()

    # LLM: 本地 ToolExecutor 在该方法内等待 UI typed decision；取消令牌可打断等待，批准仍只由精确 request binding 生成。
    # 函数用途: 发布本地工具审批面板并阻塞到用户选择或取消。
    def request_permission(
        self,
        request_value: Mapping[str, object],
        *,
        cancellation_token: object | None = None,
    ) -> dict[str, object]:
        return self._permissions.request_permission(
            request_value,
            cancellation_token=cancellation_token,
        )

    # LLM: selection 事件必须命中当前 pending id 并在 options 范围内环绕；不存在面板时不产生 journal 噪声。
    # 函数用途: 移动当前审批选项并请求重绘。
    def move_permission_selection(self, delta: int) -> bool:
        return self._permissions.move_selection(delta)

    # LLM: 只有声明 feedback_type 的当前选项支持 Tab；模式变化保留该选项自己的草稿但不修改审批决定。
    # 函数用途: 切换当前 Yes/No 选项的补充说明输入模式。
    def toggle_permission_feedback(self) -> bool:
        return self._permissions.toggle_feedback()

    # LLM: 文本草稿按 option id 隔离，且只在该 permission 的 feedback mode 中接受；文案本身没有控制权。
    # 函数用途: 更新当前权限选择的补充说明文本。
    def update_permission_feedback(self, permission_id: str, text: str) -> bool:
        return self._permissions.update_feedback(permission_id, text)

    # LLM: decision 必须属于 request 暴露的 option；外部 sink 成功后才关闭 overlay，本地等待者通过同一 Event 被唤醒。
    # 函数用途: 处理 Enter/Esc/Ctrl-C 产生的审批选择。
    def resolve_permission(
        self,
        permission_id: str,
        decision_value: str,
        *,
        feedback: str = "",
    ) -> bool:
        return self._permissions.resolve(
            permission_id,
            decision_value,
            feedback=feedback,
        )

    # LLM: callable是local backend原on_chunk入口，只交write_model默认私有计量；完整正文等原committed hook或summary。
    # 函数用途: 接收一个未提交的本地模型增量，不将其直接写入公开事件。
    def __call__(self, chunk: str) -> bool:
        return self.write_model(chunk)

    # LLM: public_stream仅由原完整committed fallback传入，是已确认传输事实而非权限配置；本地和旧Gateway raw均只计量，正文等原commit/summary。
    #   本机 TUI 是私有通道（"tui"）：宿主完整路径照原样展示（Gateway 已按查看者裁决），凭据遮蔽不变。
    # 函数用途: 记录模型输出估计，并只展示宿主已公开的增量，防止未闭合凭据在batch脱敏生效前短暂泄漏。
    def write_model(self, chunk: str, *, public_stream: bool = False) -> bool:
        from ...agent.gateway_parts.stream_events import public_model_text

        text = str(chunk or "")
        if not text:
            return False
        with self._lock:
            if self._complete_thinking():
                self._late_thinking_completion_expected = True
            if self._defer_assistant_display or not public_stream:
                self._record_output_metrics(text)
                return bool(text.strip())
            self._ensure_assistant_started()
            self._model_candidate_text += text
            visible = public_model_text(self._model_candidate_text, max_chars=0, delivery_channel="tui", identifiers=())
            payload = ({"text": visible[len(self._assistant_text):]} if visible.startswith(self._assistant_text)
                       else {"text": visible, "replace_text": True})
            self._publish(
                "assistant_delta",
                "delta",
                self._assistant_block_id,
                payload,
                request_id=self.request_id,
            )
            self._assistant_text = visible
            self._record_output_metrics(text)
        return bool(text.strip())

    # LLM: 同次已验response替换候选即清私有候选全文；只沿原Gateway适配器，不从旧call恢复原文或扩大工具/控制语义。
    #   按本机私有通道（"tui"）投影：完整宿主路径保留，凭据遮蔽不变。
    # 函数用途: 为本地TUI显示流式或非流式模型确认消息，并防同调用重复提交。
    def commit_model_response(self, payload: dict) -> None:
        from ...agent.gateway_parts.stream_events import committed_model_events

        events = committed_model_events(payload, delivery_channel="tui")
        call_id = (payload.get("source") or {}).get("call_id")
        with self._lock:
            if not events or call_id in self._committed_model_calls:
                return
            self._committed_model_calls.add(call_id)
            self._model_candidate_text = ""
            for event in events:
                if event["kind"] == "assistant_commentary" and not payload.get("canonical_message_id"):
                    self._committed_commentary.append(event["text"])
                self.on_gateway_event(event)

    # LLM: 只读返回已验提交的模型说明；候选和工具状态不进入canonical会话。
    # 函数用途: 为本地TUI最终持久化提供完整过程正文。
    def assistant_commentary_messages(self) -> tuple[str, ...]:
        return tuple(self._committed_commentary)

    # LLM: This callback is invoked only at the runtime's real guidance-injection boundary. It
    # closes any preceding assistant segment, then promotes the exact correlated client ids.
    # 函数用途: 确认补充消息已经进入当前模型回合，并把等待提示变成正式用户消息。
    def begin_active_turn_input(self, client_message_ids: tuple[str, ...]) -> None:
        with self._lock:
            self._late_thinking_completion_expected = False
            _retire_public_text_candidate(self)
            self._complete_active_assistant()
            self.runtime.promote_active_turn_inputs(
                client_message_ids,
                request_id=self.request_id,
            )

    # LLM: Gateway 的 consumed 行在 provider delta 之后才到客户端，只能确认已排队用户消息；
    # 它不能像本地调用前边界那样切断当前 assistant block，否则终态 summary 会再建一个重复回复。
    # 函数用途: 确认 Gateway 已消费补充消息，同时保持正在流式输出的助手块连续。
    def confirm_gateway_active_turn_input(self, client_message_ids: tuple[str, ...]) -> None:
        with self._lock:
            self.runtime.promote_active_turn_inputs(
                client_message_ids,
                request_id=self.request_id,
            )

    # LLM: Gateway 的 submitted 行早于任何模型正文到达,只表示"已进入本次提供方调用的 prompt"。
    # 它不等于确认；首次精确调用边界先冻结旧回答，重复回执不切断新回答，不结算回复欠账。
    # 函数用途: 在新模型调用前分开插话前后的回答，用户消息沿原提交位置显示。
    def submit_gateway_active_turn_input(
        self,
        client_message_ids: tuple[str, ...],
        *,
        provider_call_id: str = "",
    ) -> None:
        with self._lock:
            boundary = (str(provider_call_id), tuple(client_message_ids))
            if client_message_ids and boundary not in self._submitted_input_boundaries:
                _retire_public_text_candidate(self)
                self._complete_active_assistant()
                self._submitted_input_boundaries.add(boundary)
            _submit_active_turn_input_ids(
                self.runtime,
                client_message_ids,
                request_id=self.request_id,
                provider_call_id=provider_call_id,
            )

    # LLM: rich thinking 必须来自上游显式事件，并通过同一 active-block finalizer；
    # 不能另建终态块后把初始 spinner 留到最终收尾才关闭。
    # 函数用途: 把一次模型调用的完整思考按真实时序收口为独立块。
    def write_thinking(self, text: str, *, duration_seconds: float = 0.0) -> bool:
        return self.finalize_thinking(text, duration_seconds=duration_seconds)

    # LLM: thinking_delta 是 gateway 流式思考增量；每次 provider 调用在上一块已经
    # 结束后必须新建独立 thinking block，不能把后续思考静默丢掉或迟到到最终正文之后。
    # 函数用途: 把一次模型调用的流式思考增量追加到活动 thinking 块。
    def write_thinking_delta(self, text: str) -> bool:
        content = str(text or "")
        if not content:
            return False
        with self._lock:
            self._ensure_thinking_started()
            self._thinking_text += content
            self._publish(
                "thinking_delta",
                "delta",
                self.thinking_block_id,
                {"text": content},
                request_id=self.request_id,
            )
        return True

    # LLM: callback 只接收共享脱敏合同，并通过 transient projector 生成可删除
    # block；它不能创建工具调用或把参数计数写入业务状态。
    # 函数用途: 在本地或 Gateway TUI 中实时显示大工具参数仍在生成。
    def write_tool_input_progress(self, value: object) -> bool:
        with self._lock:
            return self._tool_input_projector.publish(value)

    # LLM: 完整thinking冻结活动增量块并携带公开归档ref；已封口且无新delta时迟到ref只能附到旧ID。
    # 函数用途: 收口思考并保留完整原文引用，迟到终态不在正文后创建第二个思考。
    def finalize_thinking(self, text: str, *, duration_seconds: float = 0.0,
                          display_archive_ref: dict | None = None,
                          history_incomplete: bool = False) -> bool:
        with self._lock:
            content = str(text or "")
            if not self._thinking_active and self._late_thinking_completion_expected:
                self._late_thinking_completion_expected = False
                if display_archive_ref:
                    self._publish("thinking_completed", "completed", self.thinking_block_id,
                                          {"display_archive_ref": display_archive_ref}, request_id=self.request_id)
                return False
            if not content and not self._thinking_active:
                return False
            self._ensure_thinking_started()
            if content:
                self._thinking_text = content
            self._publish(
                "thinking_completed",
                "completed",
                self.thinking_block_id,
                {
                    "text": self._thinking_text,
                    "duration_seconds": max(0.0, float(duration_seconds or 0.0)),
                    **({"display_archive_ref": display_archive_ref} if display_archive_ref else {}),
                    **({"history_incomplete": True} if history_incomplete else {}),
                },
                request_id=self.request_id,
            )
            self._thinking_active = False
            self._thinking_text = ""
            return True

    # LLM: 同锁核thread与Compact代次；先独立退休异线程缓存/状态基线，再比较代数，不能把旧数值换标签。
    # 函数用途: 刷新实时Context，并让缺少新数值的后续心跳沿用本次快照而非旧会话数值。
    def write_context_usage(self, usage: Mapping[str, object]) -> bool:
        payload = _tui_context_usage_payload(usage)
        if not payload:
            return False
        with self.runtime._lock:
            if not self._display_current():
                return False
            if not _accept_thread_frame(self.runtime, usage, "context_usage_updated", own_stream=True):
                return False
            state = self.runtime._background_activity._state
            thread_id = self._thread_id or _tui_thread_id(self.runtime)
            if thread_id and state.thread_id and thread_id != state.thread_id:
                state = _TuiBackgroundActivityState(thread_id=thread_id, task_progress=state.task_progress)
            status = self.runtime.store.snapshot().status
            store_generation = 0 if thread_id and status.thread_id and thread_id != status.thread_id else status.compact_count
            generation = max(state.compact_count, store_generation)
            incoming_generation = usage.get("compact_generation")
            if type(incoming_generation) is int and incoming_generation < generation:
                return False
            self.runtime._backfill_model_name(payload.get("model_name"))
            self.runtime._background_activity._state = replace(state, compact_count=generation,
                context_usage=dict(payload), thread_id=thread_id)
            self._publish(
                "status_updated",
                "updated",
                f"status:{self.request_id}",
                {
                    "context_tokens": payload["current_tokens"],
                    "context_usage": payload,
                },
                request_id=self.request_id,
            )
        return True

    # LLM: 统计数字和模型名只用于当前回合显示，字段清洗和回放排序交给同一投影协议。
    # 函数用途: 模型开始、结算和工具解析后刷新统计条，不阻塞输入与滚动。
    def write_model_metrics(self, metrics: Mapping[str, object]) -> bool:
        public = public_model_metrics(metrics)
        if not public:
            return False
        with self.runtime._lock:
            if not self._display_current():
                return False
            self.runtime._backfill_model_name(public.get("model_name"))
            self._publish("status_updated", "updated", f"status:{self.request_id}", {"model_metrics": public}, request_id=self.request_id)
            return True

    # LLM: A mid-turn context compaction becomes one stable, content-free system event. It does
    # not advance durable conversation compact_generation or infer anything from display text.
    # 函数用途: 在当前回合留下“裁剪前后 token 与工具对数”的可展开历史提示。
    def write_context_compaction(self, value: Mapping[str, object]) -> bool:
        payload = _tui_context_compaction_payload(value)
        if not payload:
            return False
        with self._lock:
            generation = payload["generation"]
            self._publish(
                "context_window_compacted",
                "completed",
                f"context-window:{self.request_id}:{generation}",
                payload,
                request_id=self.request_id,
            )
        return True

    # LLM: 会话 Compact 块只消费冻结 schema 的顺序事件，不根据显示文案推断开始、完成、
    # superseded 或失败。superseded 仅结束候选展示，不推进 Compact generation。
    # 函数用途: 将 Gateway 传来的会话 Compact 阶段更新为一个原位进度块，并静默收起未采用候选。
    def write_conversation_compact_progress(
        self,
        value: Mapping[str, object],
    ) -> bool:
        payload = _tui_conversation_compact_progress_payload(value)
        if not payload:
            return False
        generation = int(payload["generation"])
        incoming_percent = int(payload["percent"])
        phase = str(payload["phase"])
        operation_id = str(payload["operation_id"])
        block_id = f"conversation-compact:{self.request_id}:{operation_id}"
        with self._lock:
            if generation < self._compact_progress_generation:
                return False
            same_operation = (
                generation == self._compact_progress_generation
                and operation_id == self._compact_progress_operation_id
            )
            if generation > self._compact_progress_generation:
                if self._compact_active:
                    return False
                self._compact_progress_generation = generation
                self._compact_progress_operation_id = operation_id
                self._compact_progress_percent = incoming_percent
            elif same_operation:
                self._compact_progress_percent = max(
                    self._compact_progress_percent,
                    incoming_percent,
                )
            elif phase == "started" and not self._compact_active:
                self._compact_progress_operation_id = operation_id
                self._compact_progress_percent = incoming_percent
            else:
                return False
            payload = {**payload, "percent": self._compact_progress_percent}
            if phase == "started":
                if self._compact_active:
                    return False
                self._compact_active = True
                self._compact_block_id = block_id
                self._compact_payload = dict(payload)
                self._publish(
                    "conversation_compaction_started",
                    "started",
                    block_id,
                    payload,
                    request_id=self.request_id,
                )
                return True
            if not self._compact_active or self._compact_block_id != block_id:
                return False
            self._compact_payload = dict(payload)
            if phase == "progress":
                kind, event_phase = "conversation_compaction_progress", "updated"
            elif phase == "completed":
                kind, event_phase = "conversation_compaction_completed", "completed"
            elif phase == "superseded":
                kind, event_phase = "conversation_compaction_superseded", "interrupted"
            else:
                kind, event_phase = "conversation_compaction_failed", "failed"
            self._publish(
                kind,
                event_phase,
                block_id,
                payload,
                request_id=self.request_id,
            )
            if phase in {"completed", "superseded", "failed"}:
                self._compact_active = False
                self._compact_block_id = ""
                self._compact_payload = {}
            return True

    # LLM: progress 只读取结构化 event；真实 started 先清参数临时行，legacy_text
    # 参数为旧调用兼容但不得参与 phase/tool/id 决策。
    # 函数用途: 真实工具开始先冻结上一思考和 commentary，避免下一轮增量继续写进旧思考位置。
    def write_progress(self, event: dict[str, object], legacy_text: str = "") -> None:
        del legacy_text
        progress = dict(event or {})
        with self._lock:
            if str(progress.get("phase") or "").strip().lower() == "started":
                if self._complete_thinking():
                    self._late_thinking_completion_expected = True
                self._tool_input_projector.clear()
            _retire_public_text_candidate(self, reject_commit=False)
            self._complete_active_assistant(process=True)
            self._publish_tool_progress(progress)

    # LLM: 退休Gateway回合仅可收口仍保留的精确审批；其余typed行须命中当前显示代次，不由正文猜类型。
    # 函数用途: 接收一个 Gateway chunk object 并映射为 TUI event。
    def on_gateway_event(self, payload: dict[str, Any]) -> bool | StreamEventDisposition:
        with self._permissions.deferred_release():
            with self._lock, self.runtime._lock:
                if not self._display_current():
                    overlay = self.runtime.store.snapshot().permission
                    pending = self._permissions._pending
                    if (not self._finished and payload.get("kind") == "permission_resolved"
                            and overlay is not None and pending is not None
                            and payload.get("permission_id") == overlay.permission_id == pending.request.permission_id):
                        return self._permissions.accept_gateway_resolution(payload)
                    return (StreamEventDisposition.REJECTED if payload.get("kind") in
                            {"assistant_commentary", "assistant_final"} else False)
                return _consume_gateway_turn_event(self, payload)

    # LLM: finalize 只使用结构化 summary；技术失败仍保留已收到的响应正文，失败提示另列，不能伪装完整成功。
    # 活动块先 terminal，再 status，最后 turn terminal 且仅一次；不影响模型或持久化。
    # 函数用途: 结束回合并保留半截回复，明确显示失败/中断原因，避免非流式失败正文被丢掉。
    def finalize(self, summary: TuiTurnSummary) -> None:
        with self._lock:
            if self._finished:
                return
            self._permissions.cancel_pending()
            self._tool_input_projector.clear()
            self._close_compact_if_active(
                phase="interrupted" if summary.interrupted else "failed"
            )
            self._complete_thinking()
            if summary.interrupted or not summary.response_text:
                _clear_public_text_candidate(self)
            if not summary.interrupted and summary.response_text:
                self._finalize_assistant_text(summary.response_text)
            else:
                self._complete_active_assistant(phase="interrupted" if summary.interrupted else "failed")
            self._publish(
                "status_updated",
                "updated",
                f"status:{self.request_id}",
                {
                    "context_tokens": summary.context_tokens,
                    "output_tokens": summary.output_tokens,
                    "tool_rounds": summary.tool_rounds,
                },
                request_id=self.request_id,
            )
            self._publish_turn_terminal(summary)
            self._finished = True

    # LLM: 回合终态不得遗留活动 Compact 块；这里只收口展示状态，不修改会话摘要或代际。
    # 函数用途: 在回合异常结束时把未收到终态的 Compact 进度块标记为失败/中断。
    def _close_compact_if_active(self, *, phase: str) -> None:
        if not self._compact_active or not self._compact_block_id:
            return
        payload = {
            **self._compact_payload,
            "phase": "failed",
            "stage": "failed",
        }
        self._publish(
            "conversation_compaction_failed",
            "interrupted" if phase == "interrupted" else "failed",
            self._compact_block_id,
            payload,
            request_id=self.request_id,
        )
        self._compact_active = False
        self._compact_block_id = ""
        self._compact_payload = {}

    # LLM: thinking terminal 携带完整思考文本与真实耗时；返回值只表示本次确实关闭了活动块，
    # 供 assistant transition 标记旧 Gateway 可能迟到的全文终态；空 spinner 仍走 typed discard。
    #   phase 由调用方按结构化事实显式给出（续跑边界用 interrupted），不从思考文本推断。
    # 函数用途: 关闭当前等待模型的 thinking block，并告知调用方是否发生了真实状态转换。
    def _complete_thinking(self, *, phase: str = "completed") -> bool:
        if not self._thinking_active:
            return False
        if not self._thinking_text:
            self._publish(
                "thinking_discarded",
                "removed",
                self.thinking_block_id,
                {},
                request_id=self.request_id,
            )
            self._thinking_active = False
            return True
        elapsed = max(0.0, time.time() - self._thinking_started_at)
        self._publish(
            "thinking_completed",
            phase,
            self.thinking_block_id,
            {
                "text": self._thinking_text,
                "duration_seconds": round(elapsed, 1),
            },
            request_id=self.request_id,
        )
        self._thinking_active = False
        self._thinking_text = ""
        return True

    # LLM: Initial turn start owns index 0; every later provider call increments exactly once
    # when its first explicit thinking delta/full block arrives. No assistant text is inspected.
    # 函数用途: 确保当前 provider 调用有一个可追加、可独立收口的思考块。
    def _ensure_thinking_started(self) -> None:
        if self._thinking_active:
            return
        self._late_thinking_completion_expected = False
        self._thinking_index += 1
        self.thinking_block_id = f"thinking:{self.request_id}:{self._thinking_index}"
        self._thinking_started_at = time.time()
        self._thinking_text = ""
        self._publish(
            "thinking_started",
            "started",
            self.thinking_block_id,
            {"started_at": self._thinking_started_at},
            request_id=self.request_id,
        )
        self._thinking_active = True

    # LLM: streaming token 是 UI 临时估计，只累计已发布 assistant delta 的字符/字节并写 typed status；终态精确 summary 可覆盖。
    # 函数用途: 更新当前回合的保守输出 token 计数，让长回合状态行即时可见。
    def _record_output_metrics(self, text: str) -> None:
        self._output_chars += len(text)
        self._output_bytes += len(text.encode("utf-8"))
        estimated_tokens = max(
            1,
            (self._output_chars + 2) // 3,
            (self._output_bytes + 2) // 3,
        )
        self._publish(
            "status_updated",
            "updated",
            f"status:{self.request_id}",
            {"output_tokens": estimated_tokens},
            request_id=self.request_id,
        )

    # LLM: 新segment重置仅显示用候选全文，工具/输入/attempt边界不得串旧正文；identity仍原回合内index，不授执行身份。
    # 函数用途: 确保当前存在一个活动助手块。
    def _ensure_assistant_started(self) -> None:
        if self._assistant_block_id:
            return
        self._assistant_index += 1
        self._assistant_block_id = f"assistant:{self.request_id}:{self._assistant_index}"
        self._assistant_text = ""
        self._model_candidate_text = ""
        self._publish(
            "assistant_started",
            "started",
            self._assistant_block_id,
            request_id=self.request_id,
        )

    # LLM: complete仅冻结当前公开segment一次并清私有候选；phase显式传入，不能由候选正文判断状态。
    # process 标记表示该段是工具边界前的模型过程说明，renderer 据此折叠展示。
    # 函数用途: 结束活动助手块（可选归为可折叠过程）并清空 adapter 指针。
    def _complete_active_assistant(
        self,
        *,
        phase: str = "completed",
        process: bool = False,
    ) -> None:
        if not self._assistant_block_id:
            return
        payload: dict[str, Any] = {"text": self._assistant_text}
        if process:
            payload["process"] = True
        self._publish(
            "assistant_completed",
            phase,
            self._assistant_block_id,
            payload,
            request_id=self.request_id,
        )
        self._assistant_block_id = ""
        self._assistant_text = ""
        self._model_candidate_text = ""

    # LLM: committed final 采用 summary 完整正文覆盖 active delta；无 active 时创建并立即冻结新 segment。
    # 函数用途: 发布最终助手正文且不产生重复块。
    # LLM: 内部summary先完整公开净化再比较/唯一freeze；typed final仍active，已stable不重写，不能用原文恢复被拒正文。
    #   净化按本机私有通道（"tui"）：完整宿主路径保留（Gateway 已按查看者裁决），凭据遮蔽不变。
    # 函数用途: 在原summary边界安全固定同一活动块，保show-prompt和原终态更正顺序。
    def _finalize_assistant_text(self, text: str) -> None:
        from ...agent.gateway_parts.stream_events import public_model_text

        text = public_model_text(text, max_chars=0, delivery_channel="tui", identifiers=())
        if not text:
            if self._assistant_block_id:
                self._publish("assistant_delta", "updated", self._assistant_block_id,
                    {"text": "", "replace_text": True}, request_id=self.request_id)
            self._assistant_text = ""
            self._model_candidate_text = ""
            self._complete_active_assistant()
            return
        if self._terminal_response_text == str(text):
            return
        self._ensure_assistant_started()
        self._publish(
            "assistant_completed",
            "completed",
            self._assistant_block_id,
            {"text": str(text)},
            request_id=self.request_id,
        )
        self._assistant_block_id = ""
        self._assistant_text = ""
        self._model_candidate_text = ""

    # LLM: tool block id 只使用结构化 round/call_index/request 与本 adapter 的续跑代次，unknown tool 仍有稳定开放名称；
    #   开始时登记为未终态，收到终态即移出，续跑边界只收口仍登记的卡。
    # 函数用途: 将一个 structured progress 映射为工具 block 事件。
    def _publish_tool_progress(self, progress: dict[str, Any]) -> None:
        block_id = _tool_block_id(self.request_id, progress, self._resume_generation)
        phase = str(progress.get("phase") or "updated").strip().lower()
        if block_id not in self._tool_blocks:
            self._publish(
                "tool_started",
                "started",
                block_id,
                _tool_payload(progress),
                request_id=self.request_id,
            )
            self._tool_blocks.add(block_id)
            self._open_tool_blocks[block_id] = None
        terminal_kind, terminal_phase = _tool_terminal(phase, progress)
        if terminal_kind:
            self._publish(
                terminal_kind,
                terminal_phase,
                block_id,
                _tool_payload(progress),
                request_id=self.request_id,
            )
            self._open_tool_blocks.pop(block_id, None)
            return
        self._publish(
            "tool_progress",
            "updated",
            block_id,
            _tool_payload(progress),
            request_id=self.request_id,
        )

    # LLM: runtime_progress 允许 normal（重要自动重试/排队）与 full/stream 档位以平静 system block 呈现；
    #   内部无重试/排队的 off 级行保持静默，不暴露底层连接明细。
    # 函数用途: 处理 Gateway runtime_progress 并返回是否消费。
    def _publish_runtime_progress(self, payload: dict[str, Any]) -> bool:
        level = str(payload.get("verbose_level") or "off").strip().lower()
        retry = payload.get("retry") if isinstance(payload.get("retry"), dict) else None
        queue = payload.get("provider_queue") if isinstance(payload.get("provider_queue"), dict) else None
        if level not in {"normal", "on", "full", "stream"} and not (retry and retry.get("final") is True):
            return True
        if retry is not None and retry.get("final") is not True:
            # 自动重连期间只显示一条带动画和倒计时的状态行（见 _start_model_retry），不再逐次堆一行网关原文。
            self._settle_model_retry()
            self._start_model_retry(retry)
            return True
        text = str(payload.get("text") or "").strip()
        if retry is not None and retry.get("final") is True and retry.get("error_code"):
            from ...agent.gateway_parts.request_errors import gateway_client_error_message

            text = gateway_client_error_message(retry.get("error_code"))
        elif not text and retry is not None:
            status_code = retry.get("http_status")
            attempt = retry.get("attempt")
            total = retry.get("total")
            wait = retry.get("wait_seconds")
            parts = ["模型请求遇到临时波动"]
            if type(status_code) is int:
                parts.append(f"HTTP {status_code}")
            if type(attempt) is int and type(total) is int and total > 0:
                parts.append(f"第 {attempt}/{total} 次重试")
            if type(wait) in {int, float} and float(wait) > 0:
                parts.append(f"等待 {float(wait):.1f}s")
            text = "，".join(parts)
        elif not text and queue is not None:
            phase = str(queue.get("phase") or "")
            pos = queue.get("queue_position")
            if phase == "waiting":
                text = f"模型请求排队等待中（第 {pos} 位）" if type(pos) is int and pos > 0 else "模型请求排队等待中"
            elif phase == "admitted":
                text = "模型请求已获得调用名额，继续执行"
        elif text and retry is not None:
            status_code = retry.get("http_status")
            if type(status_code) is int and f"HTTP {status_code}" not in text and f" {status_code}" not in text:
                text = f"{text}（HTTP {status_code}）"
        if retry is not None:
            # 重试已收口（final）：先收起重连动画行，再按原样写一行结果。
            self._settle_model_retry()
        if text:
            self._runtime_progress_index += 1
            self._publish(
                "system_message",
                "completed",
                f"runtime:{self.request_id}:{self._runtime_progress_index}",
                {"text": text, "severity": "info"},
                request_id=self.request_id,
            )
        return True

    # LLM: 只用 typed retry 的次数和等待秒数；计划重试时刻按本机时钟换算，仅供倒计时显示，不驱动任何重试。
    # 函数用途: 模型调用失败、网关安排自动重连时，开启一条带动画的“正在重连”行。
    def _start_model_retry(self, retry: dict[str, Any]) -> None:
        payload: dict[str, Any] = {}
        attempt, total, wait = retry.get("attempt"), retry.get("total"), retry.get("wait_seconds")
        if type(attempt) is int and attempt > 0:
            payload["retry_attempt"] = attempt
        if type(total) is int and total > 0:
            payload["retry_total"] = total
        if type(wait) in {int, float} and 0 < float(wait) < MODEL_RETRY_COUNTDOWN_MAX_SECONDS:
            payload["retry_at"] = time.time() + float(wait)
        status = retry.get("http_status")
        if type(status) is int and 100 <= status <= 599:
            payload["retry_http_status"] = status
        with self._lock:
            self._model_retry_index += 1
            block_id = f"model-retry:{self.request_id}:{self._model_retry_index}"
        if self._publish("model_retry_started", "started", block_id, payload, request_id=self.request_id).accepted:
            with self._lock:
                self._model_retry_block_id = block_id

    # LLM: 模型恢复输出、重试收口或回合结束时调用；重复调用安全，只收起本回合当前那一行。
    # 函数用途: 收起“正在重连”动画行。
    def _settle_model_retry(self) -> None:
        with self._lock:
            block_id, self._model_retry_block_id = self._model_retry_block_id, ""
        if block_id:
            self._publish("model_retry_settled", "completed", block_id, {}, request_id=self.request_id)

    # LLM: typed summary确认终态；首次计时优先用网关数字，稳定请求后缀幂等去重，运输未知只提示一次并交还同页后台消息流，不输出客户端错误。
    # 函数用途: 发布确认终态和消息流计时尾标，保留旧 CLI 文本合同；温和提示不发红字 turn_failed。
    def _publish_turn_terminal(self, summary: TuiTurnSummary) -> None:
        self._settle_model_retry()
        if summary.outcome_unknown:
            with self.runtime._lock:
                if self._display_current():
                    self.runtime.write_console("暂时没能确认这次回复，稍后收到时会自动显示在这里。")
            self._publish("turn_observation_ended", "updated", self.turn_block_id, {}, request_id=self.request_id)
            return
        if summary.interrupted:
            kind, phase = "turn_interrupted", "interrupted"
        elif summary.work_pending:
            kind, phase = "turn_unfinished", "completed"
        elif summary.ok:
            kind, phase = "turn_completed", "completed"
        else:
            kind, phase = "turn_failed", "failed"
        if summary.interrupted:
            self._publish(
                "interrupt_notice",
                "completed",
                f"interrupt:{self.request_id}",
                {"text": "已中断 · 接下来希望 my-agent 怎么做？"},
                request_id=self.request_id,
            )
        if summary.error:
            self._publish(
                "system_message",
                "failed",
                f"error:{self.request_id}",
                {"text": summary.error, "severity": "error"},
                request_id=self.request_id,
            )
        if summary.notice:
            self._publish(
                "system_message",
                "completed",
                f"notice:{self.request_id}",
                {"text": summary.notice, "severity": "info"},
                request_id=self.request_id,
            )

        from ..turn_completion import render_completion

        status = "unfinished" if kind == "turn_unfinished" else phase
        completion, first = self.runtime.completions.finish(self.request_id, status, gateway_timing=summary.gateway_timing)
        if first:
            self._publish("system_message", "completed", f"{self.request_id}:completion",
                {"text": render_completion(completion), "source_kind": "turn_timing", "display": asdict(completion)}, request_id=self.request_id)
        self._publish(kind, phase, self.turn_block_id, {"completion": asdict(completion)}, request_id=self.request_id)


# LLM: 旧model_delta仍是未提交raw，只计量；完整正文仅由原committed事件展示。Compact边界与会话代次校验同锁。
# 函数用途: 按结构化 kind 将一条 Gateway 事件交给当前回合的唯一 typed 入口。
def _consume_gateway_turn_event(
    adapter: TuiTurnEventAdapter,
    payload: dict[str, Any],
) -> bool | StreamEventDisposition:
    kind = str(payload.get("kind") or "")
    with adapter.runtime._lock:
        if not _accept_thread_frame(adapter.runtime, payload, kind, own_stream=True):
            return (StreamEventDisposition.REJECTED if kind in
                    {"assistant_commentary", "assistant_final"} else False)
    if kind in MODEL_RESUMED_EVENT_KINDS:
        # 模型重新有输出（正文、思考、工具），说明已经重新连上：收起重连动画行。
        adapter._settle_model_retry()
    if kind == "tool_progress" and isinstance(payload.get("progress"), dict):
        adapter.write_progress(dict(payload["progress"]))
        return True
    if kind in {"assistant_text_delta", "assistant_text_reset", "assistant_text_done"}:
        return _consume_public_text_event(adapter, payload)
    if kind == "model_delta":
        adapter.write_model(str(payload.get("text") or ""))
        return True
    if kind in {"assistant_commentary", "assistant_final"}:
        return _consume_committed_assistant_event(adapter, payload)
    if kind == "assistant_thinking":
        # 完整 thinking 事件：冻结流式增量块（若有），否则按旧契约一次性建块。
        return adapter.finalize_thinking(
            str(payload.get("text") or ""),
            duration_seconds=float(payload.get("duration_seconds") or 0.0),
            display_archive_ref=payload.get("display_archive_ref") if isinstance(payload.get("display_archive_ref"), dict) else None,
            history_incomplete=payload.get("history_incomplete") is True,
        )
    if kind == "thinking_delta":
        return adapter.write_thinking_delta(str(payload.get("text") or ""))
    if kind == "tool_input_progress":
        return adapter.write_tool_input_progress(payload.get("progress"))
    if kind == "tool_input_reset":
        with adapter._lock:
            return bool(adapter._tool_input_projector.clear())
    if kind == "runtime_progress":
        return adapter._publish_runtime_progress(payload)
    if kind == "active_turn_input_submitted":
        adapter.submit_gateway_active_turn_input(
            _active_input_message_ids(payload),
            provider_call_id=str(payload.get("provider_call_id") or ""),
        )
        return True
    if kind == "active_turn_input_consumed":
        consumed_ids = _active_input_message_ids(payload)
        adapter.confirm_gateway_active_turn_input(consumed_ids)
        # 终态身份与"本地是否持有等待项"无关:同一批 id 一律标成已确认,迟到重放不得降级。
        _confirm_active_turn_input_ids(
            adapter.runtime,
            consumed_ids,
            request_id=adapter.request_id,
        )
        return True
    if kind == "model_metrics_updated" and isinstance(payload.get("model_metrics"), Mapping):
        return adapter.write_model_metrics(payload["model_metrics"])
    if kind == "context_usage_updated" and isinstance(
        payload.get("context_usage"),
        Mapping,
    ):
        return adapter.write_context_usage(payload["context_usage"])
    if kind == "context_window_compacted" and isinstance(
        payload.get("context_compaction"),
        Mapping,
    ):
        return adapter.write_context_compaction(payload["context_compaction"])
    if kind == "conversation_compaction_progress" and isinstance(
        payload.get("compact_progress"),
        Mapping,
    ):
        return adapter.write_conversation_compact_progress(payload["compact_progress"])
    if kind == "conversation_compacted":
        generation = _nonnegative_int(payload.get("compact_generation"))
        if generation <= 0:
            return False
        with adapter.runtime._lock:
            if adapter._conversation_reset_generation != adapter.runtime.conversation_reset_generation:
                return False
            adapter._publish(
                "compact_boundary",
                "completed",
                f"compact:{adapter.request_id}:{generation}",
                {"compact_generation": generation, "thread_id": payload.get("thread_id") or adapter._thread_id},
                request_id=adapter.request_id,
            )
        return True
    if kind == "turn_resumed":
        return _close_resumed_turn_generation(adapter, payload)
    if kind == "host_notice":
        return _publish_host_notice(adapter, payload)
    if kind == "runtime_notice":
        info = payload.get("runtime_notice") if isinstance(payload.get("runtime_notice"), Mapping) else payload
        text = str(info.get("text") or "").strip()
        level = str(info.get("level") or "warning").strip()
        if text:
            notice_kind = "warning" if level == "warning" else str(info.get("notice_kind") or "interaction")
            adapter.runtime.set_notice(text, duration_seconds=8.0, notice_kind=notice_kind)
            return True
        return False
    if kind == "permission_requested" and isinstance(payload.get("permission"), dict):
        adapter._permissions.open(ToolApprovalRequest.from_mapping(payload["permission"]))
        return True
    if kind == "permission_resolved":
        return adapter._permissions.accept_gateway_resolution(payload)
    return False


# LLM: 只显示 Gateway 结构化 host_notice 事件里的宿主正文，画成灰色系统行（role=system）；块号带请求号与提示编号，
#   重放同一事件不会多出一行。缺编号或正文时忽略，不从别的字段拼文案。
# 函数用途: 在当前回合里显示一条宿主提示（如智能程度检测结论）。
def _publish_host_notice(adapter: TuiTurnEventAdapter, payload: Mapping[str, object]) -> bool:
    notice = payload.get("notice") if isinstance(payload.get("notice"), Mapping) else {}
    text, notice_id = str(notice.get("text") or "").strip(), str(notice.get("notice_id") or "").strip()
    if not text or not notice_id:
        return False
    adapter._publish("system_message", "completed", f"host-notice:{adapter.request_id}:{notice_id}",
                             {"text": text}, request_id=adapter.request_id)
    return True


# LLM: turn_resumed 是 Gateway 在同一请求重新执行前写的结构化边界，只收口上一执行代次的显示：审批本地按 cancelled 关闭
#   （不经 sink 写回，那一代已经结束；先于代次推进，permission 事件仍落在旧代块号上），思考与回复按 interrupted 冻结，
#   仍登记为未终态的工具卡按中断收口、已终态的不再重发；随后代次加一，新代工具卡与审批用带代次的块号。
#   cause 只用来选提示文案，未知或缺失时用通用提示，不读取正文；进入恢复流程不代表 core 已准许续跑。回合已结束时不再发布。
# 函数用途: 同一回合进入恢复流程时，关掉旧确认框、旧动画和仍在“运行中”的旧工具卡，后续是否执行由恢复结果决定。
def _close_resumed_turn_generation(
    adapter: TuiTurnEventAdapter,
    payload: Mapping[str, object],
) -> bool:
    with adapter._lock:
        if adapter._finished:
            return False
        adapter._permissions.cancel_pending()
        adapter._tool_input_projector.clear()
        adapter._close_compact_if_active(phase="interrupted")
        adapter._complete_thinking(phase="interrupted")
        adapter._late_thinking_completion_expected = False
        _retire_public_text_candidate(adapter)
        adapter._complete_active_assistant(phase="interrupted")
        for block_id in tuple(adapter._open_tool_blocks):
            adapter._publish(
                "tool_failed",
                "interrupted",
                block_id,
                {"phase": "interrupted"},
                request_id=adapter.request_id,
            )
        adapter._open_tool_blocks.clear()
        adapter._resume_generation += 1
        if payload.get("silent") is True:
            return True
        cause = str(payload.get("cause") or "").strip()
        adapter._publish(
            "system_message",
            "completed",
            f"turn-resumed:{adapter.request_id}:{adapter._resume_generation}",
            {"text": turn_resumed_notice_text(cause)},
            request_id=adapter.request_id,
        )
    return True


# LLM: request id 是所有回合 block/queue 的 canonical 显示关联，空值必须在入口失败。
# 函数用途: 规范并验证 request id。
def _required_request_id(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError("TUI request_id is required")
    return normalized


# LLM: Client message ids are opaque correlation facts; validation checks presence only and
# never derives identity from user text, sequence position, or request count.
# 函数用途: 校验活动回合补充消息的客户端关联 ID。
def _required_message_id(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError("TUI active-turn message_id is required")
    return normalized


def _normalize_active_input_ids(message_ids: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            _required_message_id(message_id)
            for message_id in tuple(message_ids or ())
            if str(message_id or "").strip()
        )
    )


def _publish_submitted_active_turn_input(
    runtime: TuiRuntime,
    message_id: str,
    text: str,
    request_id: str,
    provider_call_id: str,
) -> None:
    runtime._publish(
        "steer_submitted",
        "started",
        f"steer:{message_id}",
        {
            "message_id": message_id,
            "text": text,
            "provider_call_id": str(provider_call_id or "").strip(),
        },
        request_id=request_id,
    )


# LLM: 已提交不等于已消费:运行时确认"这批补充输入已进入这一次提供方调用的 prompt"之后,客户端必须
# 立刻按原提交位置把它显示出来(慢流/失败时也不能让用户以为没送进去),同时保留"尚未获模型确认"的事实。
# 这里只搬动本地等待项的状态并发展示事件,不写任何账本、不清回复欠账、不触发重发。
# 函数用途: 按精确 message_id 把本地等待项标记为"已提交当前回合"，并发布带身份的展示事件。
def _submit_active_turn_input_ids(
    runtime: TuiRuntime,
    message_ids: tuple[str, ...],
    *,
    request_id: str,
    provider_call_id: str = "",
) -> tuple[str, ...]:
    normalized_request_id = _required_request_id(request_id)
    normalized_ids = _normalize_active_input_ids(message_ids)
    submitted_ids: list[str] = []
    with runtime._lock:
        for message_id in normalized_ids:
            text = runtime._pending_steers.get(message_id)
            if text is None:
                continue
            _publish_submitted_active_turn_input(runtime, message_id, text, normalized_request_id, provider_call_id)
            submitted_ids.append(message_id)
    return tuple(submitted_ids)


# LLM: The exact promoted-id set prevents duplicate user rows when one consumed batch mixes
# inputs from this TUI and another client. It mutates only the supplied runtime's pending display
# projection and does not acknowledge provider or conversation state.
# 函数用途: 提升当前 TUI 确实持有的等待消息，并返回实际提升成功的消息 ID。
def _promote_active_turn_input_ids(
    runtime: TuiRuntime,
    message_ids: tuple[str, ...],
    *,
    request_id: str,
) -> tuple[str, ...]:
    normalized_request_id = _required_request_id(request_id)
    normalized_ids = _normalize_active_input_ids(message_ids)
    promoted_ids: list[str] = []
    with runtime._lock:
        for message_id in normalized_ids:
            text = runtime._pending_steers.pop(message_id, None)
            if text is None:
                continue
            runtime._publish(
                "steer_promoted",
                "completed",
                f"user:{normalized_request_id}:steer:{message_id}",
                {"message_id": message_id, "text": text},
                request_id=normalized_request_id,
            )
            promoted_ids.append(message_id)
    return tuple(promoted_ids)


def _iter_replayed_active_turn_inputs(
    value: object, skip_message_ids: set[str],
) -> Iterator[tuple[str, str]]:
    if not isinstance(value, list | tuple):
        return
    seen: set[str] = set(skip_message_ids)
    for item in value:
        if not isinstance(item, Mapping):
            continue
        message_id = str(item.get("message_id") or "").strip()
        text = str(item.get("text") or "")
        if not message_id or not text or message_id in seen:
            continue
        seen.add(message_id)
        yield message_id, text


# LLM: A reattached client has no session-local pending text, so the durable consumed event
# supplies a bounded public copy. Message ids, not text, dedupe rows within the event batch; this
# helper creates display blocks only and never writes guidance or child state.
# 函数用途: 重连或重新进入子代理时，补回已经提交给模型的用户消息历史。
def _replay_consumed_active_turn_inputs(
    runtime: TuiRuntime,
    value: object,
    *,
    request_id: str,
    skip_message_ids: set[str],
) -> None:
    for message_id, text in _iter_replayed_active_turn_inputs(value, skip_message_ids):
        runtime._publish(
            "user_message",
            "completed",
            f"user:{request_id}:steer:{message_id}",
            {"message_id": message_id, "text": text},
            request_id=request_id,
        )


# LLM: 已确认(consumed)是插话的终态身份事实,与正文无关。重连客户端即使没有本地等待项,也必须把
# 这批 id 标成终态,否则随后重放的"已提交"事件会把已确认消息重新挂成未确认。
# 函数用途: 按精确 message_id 发布"已确认"身份事件(不造用户行、不写账本)。
def _confirm_active_turn_input_ids(
    runtime: TuiRuntime,
    message_ids: tuple[str, ...],
    *,
    request_id: str,
) -> tuple[str, ...]:
    normalized_request_id = _required_request_id(request_id)
    normalized_ids = _normalize_active_input_ids(message_ids)
    confirmed: list[str] = []
    with runtime._lock:
        for message_id in normalized_ids:
            runtime._publish(
                "steer_confirmed",
                "completed",
                f"steer:{message_id}",
                {"message_id": message_id},
                request_id=normalized_request_id,
            )
            confirmed.append(message_id)
    return tuple(confirmed)


# LLM: 重连客户端同样没有本会话的等待项,但**已提交**事件是持久事实,必须能重放出同一批用户行
# (不含已消费的收尾语义)。这里只发展示事件,由 view model 按精确 message_id 去重建行,绝不写账本。
# 函数用途: 重连或重新进入子代理时，补回"已提交但尚未确认"的用户消息行。
def _replay_submitted_active_turn_inputs(
    runtime: TuiRuntime,
    value: object,
    *,
    request_id: str,
    provider_call_id: str = "",
    skip_message_ids: set[str],
) -> None:
    for message_id, text in _iter_replayed_active_turn_inputs(value, skip_message_ids):
        _publish_submitted_active_turn_input(runtime, message_id, text, request_id, provider_call_id)


# LLM: 插话事件的 client message id 是唯一身份来源;这里只做去空与去重,不做任何正文匹配。
# 函数用途: 从插话事件 payload 里取出去空去重后的 client message id 元组。
def _active_input_message_ids(payload: Mapping) -> tuple[str, ...]:
    raw = payload.get("client_message_ids")
    return tuple(
        dict.fromkeys(
            str(value or "").strip()
            for value in (raw if isinstance(raw, (list, tuple)) else ())
            if str(value or "").strip()
        )
    )


# LLM: 工具 block identity 只取 typed round/call_index 与 adapter 自己数的续跑代次，不使用 detail/output 文本；
#   续跑回合的轮号按已落账调用数接着数，被打断那一轮没有记录时会与新一轮同号，所以代次大于 0 时追加后缀。
#   首代保持原格式，`tool:<request_id>:` 前缀不变（插话排序按该前缀找本回合块）。
# 函数用途: 生成工具显示块稳定 id，续跑后同轮同序号的新卡不会撞上上一代的旧卡。
def _tool_block_id(request_id: str, progress: dict[str, Any], generation: int = 0) -> str:
    block_id = (
        f"tool:{request_id}:"
        f"{_nonnegative_int(progress.get('round'))}:"
        f"{_nonnegative_int(progress.get('call_index'))}"
    )
    return f"{block_id}:resume{generation}" if generation > 0 else block_id


# LLM: tool payload只转发公开字段；原文ref与history_incomplete同源保留，不能把采集缺口当工具失败或正文状态。
# 函数用途: 生成实时工具事件，与恢复历史同样保留调用摘要及原文缺失标记，不复制内部字段。
def _tool_payload(progress: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "tool",
        "round",
        "call_index",
        "phase",
        "status",
        "detail",
        "output",
        "display",
        "display_archive_ref",
        "history_incomplete",
        "ok",
        "handler_executed",
        "duration_ms",
        "failure_stage",
        "error_code",
        # S-TP1（真机实锤）：gateway 在 task_progress 工具 ok 时附的 items 快照，
        # 白名单漏掉导致 TUI todo 面板永远收不到数据。必须与 reducer 的
        # _update_todo_block 消费端对齐。
        "task_progress_items",
        "task_progress_generation_id",
        "task_progress_plan_revision",
    }
    return {key: progress[key] for key in allowed if key in progress}


# LLM: terminal 映射只认 typed phase/ok，未知 phase 保持 progress，不根据本地化 status 文案判断。
# 函数用途: 返回工具 terminal kind/phase，非终态返回空字符串。
def _tool_terminal(phase: str, progress: dict[str, Any]) -> tuple[str, str]:
    if phase in {"interrupted", "cancelled"}:
        return "tool_failed", "interrupted"
    if phase not in {"finished", "completed", "succeeded", "failed"}:
        return "", ""
    ok = bool(progress.get("ok")) if "ok" in progress else phase not in {"failed"}
    return ("tool_completed", "completed") if ok else ("tool_failed", "failed")


# LLM: 工具序号畸形时归零只影响显示 identity，不授权或选择任何工具。
# 函数用途: 安全读取非负整数。
def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: 本地与Gateway上下文事件复用唯一公开投影；仅放行合法来源，不让任意嵌套正文进入reducer或渲染缓存。
# 函数用途: 为前台状态保留同一份合法数字、短标签和明确估算来源。
def _tui_context_usage_payload(value: object) -> dict[str, object]:
    return public_context_usage(value)


# LLM: Direct and Gateway compaction paths converge through one exact counter whitelist; this
# event is display evidence only and cannot mutate conversation compact authority.
# 函数用途: 校验活动回合上下文裁剪事件并丢弃任何未知正文或字段。
def _tui_context_compaction_payload(value: object) -> dict[str, object]:
    if not isinstance(value, Mapping):
        return {}
    if value.get("schema") != "model_visible_context_compaction.v1":
        return {}
    fields = (
        "generation",
        "before_tokens",
        "after_tokens",
        "trigger_tokens",
        "dropped_pairs",
        "preserved_pairs",
    )
    payload = {
        "schema": "model_visible_context_compaction.v1",
        **{field: _nonnegative_int(value.get(field)) for field in fields},
    }
    return payload if payload["generation"] > 0 else {}


# LLM: TUI revalidates Compact phase/stage/counters and the bounded typed error code after the
# Gateway projection, so direct/replayed chunks cannot inject arbitrary failure text.
# 函数用途: 将合法会话 Compact 进度和结构化失败码转成 reducer 可用的有界快照。
def _tui_conversation_compact_progress_payload(
    value: object,
) -> dict[str, object]:
    return normalize_conversation_compact_progress(value)


# LLM: 本地审批等待只读 cancellation_token 的结构化状态；取消原因文案不参与控制判断。
# 函数用途: 判断等待审批的回合是否已被取消。
def _cancellation_requested(token: object | None) -> bool:
    if token is None:
        return False
    checker = getattr(token, "is_cancelled", None)
    if callable(checker):
        return bool(checker())
    return bool(getattr(token, "cancelled", False))


__all__ = ["TuiRuntime", "TuiTurnEventAdapter", "TuiTurnSummary"]


# LLM: 只读投影当前是否有审批面板在显示；升级守护线程据此判断“空闲”，不授予或改变审批。放在模块级是为了不再撑大 TuiRuntime 类。
# 函数用途: 告诉调用方这个 TUI runtime 现在有没有待用户决定的审批。
def runtime_has_active_permission(runtime: TuiRuntime) -> bool:
    return runtime._permission_coordinator.active_controller() is not None


# 公开候选已由宿主完整上下文净化；只投影到原活动块，绝不提交会话正文。
# 同调用序号及有界累计拼接成本防重放/欠序；超限只放弃候选，终稿仍可发表。
def _clear_public_text_candidate(adapter: TuiTurnEventAdapter) -> None:
    if adapter._public_text_call and adapter._assistant_block_id:
        adapter._publish("assistant_discarded", "removed", adapter._assistant_block_id,
            request_id=adapter.request_id)
        adapter._assistant_block_id = ""
        adapter._assistant_text = ""
        adapter._model_candidate_text = ""


def _retire_public_text_candidate(adapter: TuiTurnEventAdapter, *, reject_commit: bool = True) -> None:
    _clear_public_text_candidate(adapter)
    if adapter._public_text_call:
        if adapter._public_text_calls.get(adapter._public_text_call) != -2:
            adapter._public_text_calls[adapter._public_text_call] = -2 if reject_commit else -1
        adapter._public_text_call = ""


def _consume_public_text_event(adapter: TuiTurnEventAdapter, payload: dict[str, Any]) -> bool:
    call = payload.get("model_call_id")
    if (not isinstance(call, str) or not call.strip() or len(call) > 240
            or (payload.get("request_id") and payload["request_id"] != adapter.request_id)):
        return False
    calls = adapter._public_text_calls
    if call not in calls and len(calls) >= 128:
        return False
    kind = payload["kind"]
    expected = calls.get(call, 0)
    if expected < 0 or adapter._defer_assistant_display:
        return True
    if kind == "assistant_text_reset":
        reason = payload.get("reason")
        if reason not in {"retry", "cancel", "tool_call", "superseded"}:
            return False
        if adapter._public_text_call == call:
            _clear_public_text_candidate(adapter)
            if reason != "retry":
                adapter._public_text_call = ""
        calls[call] = 0 if reason == "retry" else (-1 if reason == "tool_call" else -2)
        return True
    seq = payload.get("seq")
    if type(seq) is not int or seq < 0:
        return False
    if kind == "assistant_text_done":
        if seq != max(0, expected - 1) and adapter._public_text_call == call:
            _clear_public_text_candidate(adapter)
        calls[call] = -1
        return True
    text = payload.get("text")
    if not isinstance(text, str) or payload.get("level", payload.get("verbose_level")) != "stream":
        return False
    if seq < expected:
        return True
    if seq != expected:
        if adapter._public_text_call == call:
            _clear_public_text_candidate(adapter)
        calls[call] = -1
        return True
    if adapter._public_text_call != call:
        _clear_public_text_candidate(adapter)
        if adapter._public_text_call:
            calls[adapter._public_text_call] = -2
        adapter._public_text_call = call
    if adapter._complete_thinking():
        adapter._late_thinking_completion_expected = True
    adapter._ensure_assistant_started()
    cost = len(adapter._assistant_text) + len(text)
    adapter._public_text_work += cost
    if cost > 1_048_576 or adapter._public_text_work > 16_777_216:
        _clear_public_text_candidate(adapter)
        calls[call] = -1
        return True
    adapter._assistant_text += text
    calls[call] = expected + 1
    adapter._publish("assistant_delta", "delta", adapter._assistant_block_id,
        {"text": text}, request_id=adapter.request_id)
    adapter._record_output_metrics(text)
    return True


# LLM: committed入口在defer后复用原thinking完成/late标记；fallback显式public_stream，final待summary唯一freeze，不覆写stable或续接旧call正文。
# 函数用途: 将确认过程和终答落到原TUI块，终态summary可更正同一final块而不双发。
def _consume_committed_assistant_event(adapter: TuiTurnEventAdapter, payload: dict[str, Any]) -> bool | StreamEventDisposition:
    kind = str(payload.get("kind") or "")
    source = payload.get("model_source")
    source_call = source.get("call_id") if isinstance(source, dict) else None
    if isinstance(source_call, str) and source_call in adapter._public_text_calls:
        if adapter._public_text_calls[source_call] == -2:
            return StreamEventDisposition.REJECTED
        if adapter._public_text_call and source_call != adapter._public_text_call:
            return StreamEventDisposition.REJECTED
        key = (source_call, kind, hashlib.sha256(str(payload.get("text") or "").encode()).hexdigest())
        if key in adapter._public_text_commits:
            return True
        adapter._public_text_commits.add(key)
    if (kind == "assistant_final" and adapter._public_text_calls
            and adapter._terminal_response_text == str(payload.get("text") or "")):
        return True
    replace_public_candidate = bool(adapter._public_text_call)
    if adapter._public_text_call:
        # 采纳边界用完整已净化正文替换候选，不能把它再追加一次。
        call = adapter._public_text_call
        adapter._model_candidate_text = ""
        adapter._public_text_calls[call] = -1
        adapter._public_text_call = ""
    if adapter._defer_assistant_display:
        return True
    with adapter._lock:
        if adapter._complete_thinking():
            adapter._late_thinking_completion_expected = True
    if kind == "assistant_commentary":
        # 完整已确认正文沿原块冻结为过程；没有当前块时按原全文入口创建，不能从旧raw delta补正文。
        with adapter._lock:
            adapter._model_candidate_text = ""
            if payload.get("replace_candidate") is True or replace_public_candidate:
                adapter._ensure_assistant_started()
                adapter._assistant_text = str(payload.get("text") or "")
            if adapter._assistant_block_id:
                adapter._complete_active_assistant(process=True)
            else:
                adapter.write_model(str(payload.get("text") or ""), public_stream=True)
                adapter._complete_active_assistant(process=True)
        return True
    if kind == "assistant_final":
        final_text = str(payload.get("text") or "")
        if "model_source" in payload:
            with adapter._lock:
                adapter._model_candidate_text = ""
                adapter._ensure_assistant_started()
                adapter._assistant_text = final_text
                adapter._publish("assistant_delta", "updated", adapter._assistant_block_id,
                    {"text": final_text, "replace_text": True}, request_id=adapter.request_id)
            return True
        adapter.write_model(final_text, public_stream=True)
        with adapter._lock:
            if not adapter._defer_assistant_display:
                adapter._complete_active_assistant()
                adapter._terminal_response_text = final_text
        return True
    return False
