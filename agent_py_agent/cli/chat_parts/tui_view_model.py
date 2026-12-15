# LLM: 本模块是 typed TUI event 到可渲染快照的唯一 reducer；不得读取模型正文猜状态，也不得执行工具、权限或会话动作。
# 模块用途: 管理历史、候选与界面状态；用户行索引类型仅供瞬态布局，新会话只清本地投影而不停止后台执行，终态不被旧回执改写。

from __future__ import annotations

import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Any

from ...agent.conversation.compact_progress import COMPACT_CAPACITY_PROGRESS_FIELDS
from ...agent.conversation.context_usage import public_context_usage
from ...agent.conversation.model_metrics import newer_model_metrics
from .tui_events import JournalAppendResult, TuiEvent, TuiEventJournal
from .tui_identity_window import TuiIdentityWindow

TERMINAL_BLOCK_PHASES = frozenset({"completed", "failed", "interrupted"})
_LOGGER = logging.getLogger(__name__)


# LLM: TuiBlock 是纯显示投影，metadata 只能携带脱敏/有界字段和 canonical refs，不能成为业务状态源。
# 类用途: 表示用户、助手、思考、工具、系统或错误的一块终端内容。
@dataclass(frozen=True)
class TuiBlock:
    block_id: str
    kind: str
    role: str
    phase: str
    text: str = ""
    title: str = ""
    detail: str = ""
    created_seq: int = 0
    updated_seq: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)


# LLM: 用户块与摘要只属显示；完整原文的block_index取冻结排序，窗口外start_line为None，不能伪造物理行号或持久化。
# 类用途: 为正文外的上一条用户消息顶栏提供只读导航目标。
@dataclass(frozen=True)
class TuiUserTurnLine:
    block_id: str
    start_line: int | None
    summary: str
    block_index: int = -1


# LLM: TuiQueuedInput 保存输入队列的 UI 事实，真实执行顺序仍由同一 canonical prompt queue 驱动。
# 类用途: 展示一条已排队、可弹回编辑的用户输入。
@dataclass(frozen=True)
class TuiQueuedInput:
    queue_id: str
    text: str
    priority: str
    seq: int
    editable: bool = False


# LLM: TuiPendingSteer is a UI-only receipt keyed by the opaque client message id; the text
# becomes stable history only after the active runtime reports that exact id was injected.
# 类用途: 展示一条正在送入当前任务、但尚未收到模型注入确认的用户补充消息。
@dataclass(frozen=True)
class TuiPendingSteer:
    message_id: str
    text: str
    seq: int
    # "queued"=已入队但还没进 prompt;"submitted"=已进入本次提供方调用的 prompt 但未获模型确认。
    # 两个状态都必须显示,但说辞不同;它绝不表示已消费(那由 steer_promoted 单独表达)。
    state: str = "queued"
    provider_call_id: str = ""


# LLM: TuiPermissionOverlay 只投影 ActionPolicy 请求；decision 必须由 typed intent 送回授权主链。
# 类用途: 描述当前底部权限面板的标题、选项和绑定身份。
@dataclass(frozen=True)
class TuiPermissionOverlay:
    permission_id: str
    block_id: str
    title: str
    description: str
    options: tuple[dict[str, Any], ...]
    selected_index: int = 0
    feedback_mode: bool = False
    feedback: str = ""
    feedback_placeholder: str = ""


# LLM: 仅保存公开数字、短标签及已验证估算来源；缺来源的旧快照保持None/空串，不持有正文或Compact权限。
# 类用途: 保存最近一次真实模型调用前的上下文总量、窗口、压缩线和分类估算。
@dataclass(frozen=True)
class TuiContextUsage:
    current_tokens: int = 0
    context_window_tokens: int = 0
    compact_trigger_tokens: int = 0
    prompt_tokens: int = 0
    messages_tokens: int = 0
    runtime_guidance_tokens: int = 0
    tool_schema_tokens: int = 0
    estimated: bool = True
    protocol: str = "unknown"
    # 状态行显示用：这次调用的模型名与思考档位（"off" 关、"auto" 模型默认），旧 Gateway 事件没有时为空串。
    model_name: str = ""
    reasoning_level: str = ""
    raw_estimated_tokens: int | None = None
    calibrated_tokens: int | None = None
    measurement_kind: str = ""
    counter_id: str = ""
    count_scope: str = ""


# LLM: TuiStatus 是 footer/spinner/context strip 的结构化快照；elapsed 等展示值由 renderer 的 clock 计算，不写回状态机。
# 类用途: 保存当前 turn 活动、统计、实时上下文、提示和模式。
@dataclass(frozen=True)
class TuiStatus:
    phase: str = "idle"
    activity: str = ""
    started_at: float = 0.0
    last_event_at: float = 0.0
    context_tokens: int = 0
    output_tokens: int = 0
    tool_rounds: int = 0
    compact_count: int = 0
    mode: str = "default"
    context_usage: TuiContextUsage | None = None
    model_metrics: dict[str, object] = field(default_factory=dict)
    completion: dict[str, object] = field(default_factory=dict)
    thread_id: str = ""


# LLM: TuiDiagnostic 记录被拒绝/未知/非法事件的有界机器事实，默认不作为用户消息显示。
# 类用途: 为测试和 debug 提供 reducer 失败原因。
@dataclass(frozen=True)
class TuiDiagnostic:
    code: str
    event_id: str
    kind: str
    block_id: str


@dataclass(frozen=True)
class TuiSyncObservation:
    """当前去抖后的刷新来源，随会话换代和确认恢复清空。"""

    source: str
    route: str
    http_status: int
    reason: str
    elapsed_ms: int = field(compare=False)
    cursor_generation: int
    view: str = ""


# LLM: TuiViewSnapshot 是 UI 线程读取的不可变投影；活动谓词只供显示/刷新，不改 Todo 或运行账，调用方不得修改 reducer。
# 类用途: 一次性取得历史、活动、队列和确认后的模型显示名；这些投影不改变执行配置。
@dataclass(frozen=True)
class TuiViewSnapshot:
    stable_blocks: tuple[TuiBlock, ...]
    active_blocks: tuple[TuiBlock, ...]
    pending_steers: tuple[TuiPendingSteer, ...]
    queued_inputs: tuple[TuiQueuedInput, ...]
    permission: TuiPermissionOverlay | None
    status: TuiStatus
    diagnostics: tuple[TuiDiagnostic, ...]
    background_sync_failed: bool = False
    selected_model_name: str = ""
    background_sync_observation: TuiSyncObservation | None = None

    # LLM: Display activity comes from the current turn phase or canonical background count,
    # never from unfinished Todo items; renderer and refresh cadence must share this predicate.
    # 函数用途: 判断页面是否仍有前台或后台工作，避免模型漏勾清单导致终态页面永远闪动；不改变业务状态。
    @property
    def has_active_work(self) -> bool:
        return self.status.phase in {"running", "interrupting"} or any(
            block.role == "background"
            and block.phase not in TERMINAL_BLOCK_PHASES
            and _nonnegative_int(block.metadata.get("active_task_count"), 0) > 0
            for block in self.active_blocks
        )


# LLM: 该 mixin 只实现权限 overlay 的 typed 状态转换，由唯一 TuiViewModelReducer 继承；不得独立实例化或持有第二份状态。
# 类用途: 将权限请求、选项、反馈和结束事件分组维护，避免主 reducer 类体过长。
class _TuiPermissionReducerMixin:
    permission: TuiPermissionOverlay | None
    active_blocks: dict[str, TuiBlock]

    # LLM: 权限请求必须带 permission_id/options 并绑定 active tool block，缺失时不显示空壳面板。
    # 函数用途: 打开底部权限 overlay，并把工具块标成 waiting_permission。
    def _handle_permission_requested(self, event: TuiEvent) -> None:
        permission_id = str(event.payload.get("permission_id") or "").strip()
        options = event.payload.get("options")
        if not permission_id or not isinstance(options, (list, tuple)):
            raise ValueError("permission_id/options required")
        public_options = tuple(dict(item) for item in options if isinstance(item, dict))
        if not public_options:
            raise ValueError("permission options required")
        selected_index = min(
            len(public_options) - 1,
            max(0, int(event.payload.get("selected_index") or 0)),
        )
        self.permission = TuiPermissionOverlay(
            permission_id=permission_id,
            block_id=event.block_id,
            title=str(event.payload.get("title") or "Tool use"),
            description=str(event.payload.get("description") or ""),
            options=public_options,
            selected_index=selected_index,
            feedback_placeholder=str(
                public_options[selected_index].get("feedback_placeholder") or ""
            ),
        )
        block = self.active_blocks.get(event.block_id)
        if block is not None:
            self.active_blocks[event.block_id] = replace(
                block,
                phase="waiting_permission",
                updated_seq=event.seq,
            )

    # LLM: selection 只允许更新同 permission_id 且落在 options 范围内；迟到或越界事件不能改变授权面板。
    # 函数用途: 更新审批面板当前高亮选项。
    def _handle_permission_selection_changed(self, event: TuiEvent) -> None:
        permission_id = str(event.payload.get("permission_id") or "").strip()
        if self.permission is None or self.permission.permission_id != permission_id:
            self.record_diagnostic("PERMISSION_SELECTION_MISMATCH", event)
            return
        selected_index = int(event.payload.get("selected_index") or 0)
        if selected_index < 0 or selected_index >= len(self.permission.options):
            self.record_diagnostic("PERMISSION_SELECTION_OUT_OF_RANGE", event)
            return
        self.permission = replace(
            self.permission,
            selected_index=selected_index,
            feedback_mode=bool(event.payload.get("feedback_mode")),
            feedback=str(event.payload.get("feedback") or ""),
            feedback_placeholder=str(event.payload.get("feedback_placeholder") or ""),
        )

    # LLM: feedback mode 只能修改同一 pending permission 的当前选项投影；它不改变 decision 或产生授权。
    # 函数用途: 展开或收起当前权限选项的补充说明输入框。
    def _handle_permission_feedback_toggled(self, event: TuiEvent) -> None:
        permission_id = str(event.payload.get("permission_id") or "").strip()
        if self.permission is None or self.permission.permission_id != permission_id:
            self.record_diagnostic("PERMISSION_FEEDBACK_MISMATCH", event)
            return
        selected_index = int(event.payload.get("selected_index") or 0)
        if selected_index != self.permission.selected_index:
            self.record_diagnostic("PERMISSION_FEEDBACK_SELECTION_MISMATCH", event)
            return
        self.permission = replace(
            self.permission,
            feedback_mode=bool(event.payload.get("feedback_mode")),
            feedback=str(event.payload.get("feedback") or ""),
            feedback_placeholder=str(event.payload.get("feedback_placeholder") or ""),
        )

    # LLM: feedback 文本只是给后续模型的上下文；更新时必须命中当前 permission/selection，不能解释为批准。
    # 函数用途: 将权限补充说明输入投影到当前面板。
    def _handle_permission_feedback_changed(self, event: TuiEvent) -> None:
        permission_id = str(event.payload.get("permission_id") or "").strip()
        if self.permission is None or self.permission.permission_id != permission_id:
            self.record_diagnostic("PERMISSION_FEEDBACK_MISMATCH", event)
            return
        selected_index = int(event.payload.get("selected_index") or 0)
        if selected_index != self.permission.selected_index:
            self.record_diagnostic("PERMISSION_FEEDBACK_SELECTION_MISMATCH", event)
            return
        self.permission = replace(
            self.permission,
            feedback=str(event.payload.get("feedback") or ""),
        )

    # LLM: resolved 只能关闭同 permission_id 的 overlay；冲突决定不能误关另一个请求。
    # 函数用途: 清除已完成的权限面板，并把活动工具恢复为 started 或 interrupted。
    def _handle_permission_resolved(self, event: TuiEvent) -> None:
        permission_id = str(event.payload.get("permission_id") or "").strip()
        if self.permission is None or self.permission.permission_id != permission_id:
            self.record_diagnostic("PERMISSION_RESOLUTION_MISMATCH", event)
            return
        decision = str(event.payload.get("decision") or "").strip().lower()
        self.permission = None
        block = self.active_blocks.get(event.block_id)
        if block is not None:
            next_phase = (
                "interrupted"
                if decision in {"deny", "denied", "cancel", "cancelled"}
                else "started"
            )
            self.active_blocks[event.block_id] = replace(
                block,
                phase=next_phase,
                updated_seq=event.seq,
            )

    # LLM: mixin 通过唯一 reducer 的有界诊断入口记录冲突；子类必须提供同签名实现。
    # 函数用途: 声明权限处理器依赖的诊断接口，实际由 TuiViewModelReducer 实现。
    def record_diagnostic(self, code: str, event: TuiEvent) -> None:
        raise NotImplementedError


# LLM: TuiViewModelReducer 是事件到显示状态的唯一转换表；权限方法按领域拆入内部 mixin，新增 kind 仍须注册 handler 并补状态转换测试。
# 类用途: 顺序应用已通过 journal 的事件，并维持 active→stable 一次冻结。
class TuiViewModelReducer(_TuiPermissionReducerMixin):
    # LLM: handler registry明确列出显示事件；在途phase只按请求跟踪显示，终态/reset释放，不保存执行权限。
    # 函数用途: 初始化空显示和唯一事件表；会话重置走显式事件，不读取命令正文或改变真实任务。
    def __init__(
        self,
        *,
        max_diagnostics: int = 200,
        max_stable_blocks: int = 20_000,
    ) -> None:
        self.stable_blocks: list[TuiBlock] = []
        self.active_blocks: dict[str, TuiBlock] = {}
        # H17D-07：活动块尚未并入 text 的追加片段（按块），只在本 reducer 内部可见；任何非追加事件处理前与每次快照前并入。
        self._pending_text: dict[str, list[str]] = {}
        self.pending_steers: list[TuiPendingSteer] = []
        self.queued_inputs: list[TuiQueuedInput] = []
        # 已确认(consumed)插话的身份集合:确认是终态,任何迟到/重放的"已提交/已入队"事件都不得
        # 把它降级回未确认。只按 client message_id 记录(正文不参与判定),条目有界。
        self._confirmed_steer_ids: OrderedDict[str, None] = OrderedDict()
        self.permission: TuiPermissionOverlay | None = None
        self.status = TuiStatus()
        self._active_turn_phases: dict[str, str] = {}
        self.background_sync_failed = False
        self.background_sync_observation: TuiSyncObservation | None = None
        self.selected_model_name = ""
        self.diagnostics: list[TuiDiagnostic] = []
        self.max_diagnostics = max(1, int(max_diagnostics or 1))
        self.max_stable_blocks = max(1, int(max_stable_blocks or 1))
        self._stable_ids = TuiIdentityWindow(maximum=self.max_stable_blocks * 2)
        self._task_progress_generation_id = ""
        # 本轮聊天请求的身份（只用于展示去重/诊断），与计划代次严格分开。
        self._task_progress_turn_id = ""
        self._task_progress_plan_revision = 0
        self._handlers: dict[str, Callable[[TuiEvent], None]] = {
            "session_started": self._handle_session_started,
            "conversation_reset": self._handle_conversation_reset,
            "session_model_selected": self._handle_session_model_selected,
            "connection_started": self._handle_connection_started,
            "connection_resolved": self._handle_connection_resolved,
            "model_retry_started": self._handle_model_retry_started,
            "model_retry_settled": self._handle_model_retry_settled,
            "background_sync_changed": self._handle_background_sync_changed,
            "background_activity_started": self._handle_background_activity_started,
            "background_activity_updated": self._handle_background_activity_updated,
            "background_activity_completed": self._handle_background_activity_completed,
            "task_progress_snapshot": self._handle_task_progress_snapshot,
            "task_progress_generation_started": (
                self._handle_task_progress_generation_started
            ),
            "user_message": self._handle_user_message,
            "system_message": self._handle_system_message,
            "interrupt_notice": self._handle_system_message,
            "compact_boundary": self._handle_compact_boundary,
            "context_window_compacted": self._handle_system_message,
            "conversation_compaction_started": self._handle_compact_started,
            "conversation_compaction_progress": self._handle_compact_progress,
            "conversation_compaction_completed": self._handle_compact_terminal,
            "conversation_compaction_superseded": self._handle_compact_terminal,
            "conversation_compaction_failed": self._handle_compact_terminal,
            "assistant_started": self._handle_block_started,
            "assistant_delta": self._handle_block_delta,
            "assistant_completed": self._handle_block_completed,
            "assistant_discarded": self._handle_block_discarded,
            "transcript_stream_closed": self._handle_transcript_stream_closed,
            "thinking_started": self._handle_block_started,
            "thinking_delta": self._handle_block_delta,
            "thinking_completed": self._handle_block_completed,
            "thinking_discarded": self._handle_block_discarded,
            "tool_input_started": self._handle_tool_input_started,
            "tool_input_progress": self._handle_tool_input_progress,
            "tool_input_completed": self._handle_tool_input_completed,
            "tool_started": self._handle_tool_started,
            "tool_progress": self._handle_tool_progress,
            "tool_completed": self._handle_tool_terminal,
            "tool_failed": self._handle_tool_terminal,
            "permission_requested": self._handle_permission_requested,
            "permission_selection_changed": self._handle_permission_selection_changed,
            "permission_feedback_toggled": self._handle_permission_feedback_toggled,
            "permission_feedback_changed": self._handle_permission_feedback_changed,
            "permission_resolved": self._handle_permission_resolved,
            "steer_added": self._handle_steer_added,
            "steer_removed": self._handle_steer_removed,
            "steer_promoted": self._handle_steer_promoted,
            "steer_submitted": self._handle_steer_submitted,
            "steer_confirmed": self._handle_steer_confirmed,
            "queue_added": self._handle_queue_added,
            "queue_removed": self._handle_queue_removed,
            "queue_restored": self._handle_queue_removed,
            "queue_promoted": self._handle_queue_promoted,
            "turn_started": self._handle_turn_status,
            "turn_interrupt_requested": self._handle_turn_status,
            "turn_completed": self._handle_turn_status,
            "turn_unfinished": self._handle_turn_status,
            "turn_failed": self._handle_turn_status,
            "turn_observation_ended": self._handle_turn_status,
            "turn_interrupted": self._handle_turn_status,
            "status_updated": self._handle_status_updated,
            "history_blocks_reordered": self._handle_history_blocks_reordered,
            "history_page_prepended": self._handle_history_page_prepended,
            "foreground_request_attached": self._handle_foreground_request_attached,
        }

    # LLM: 只消费服务端确认的重置事件，保留模型偏好、待处理审批和仍在队列中的输入预览。
    # 函数用途: 清空旧会话显示与去重索引，并将状态绑定到已确认的新线程。
    def _handle_conversation_reset(self, event: TuiEvent) -> None:
        selected, permission = self.selected_model_name, self.permission
        queued_inputs = self.queued_inputs
        self.__init__(max_diagnostics=self.max_diagnostics, max_stable_blocks=self.max_stable_blocks)
        self.selected_model_name, self.permission = selected, permission
        self.queued_inputs = queued_inputs
        self.status = replace(self.status, thread_id=str(event.payload.get("thread_id") or ""))

    # LLM: Only typed foreground provenance selects disposable observer copies. Keep stable seen IDs
    # to reject late replay; do not touch canonical messages, other requests, queues, Todo or status.
    # 函数用途: 同请求转由前台流显示时撤下已抢先到达的历史/活动副本，原始对话和其他请求不受影响。
    def _handle_foreground_request_attached(self, event: TuiEvent) -> None:
        request_id = str(event.payload.get("gateway_request_id") or "").strip()
        if not request_id or request_id != event.request_id:
            return
        self.stable_blocks[:] = [
            block for block in self.stable_blocks
            if block.metadata.get("foreground_gateway_request_id") != request_id
        ]
        self.active_blocks = {
            key: block for key, block in self.active_blocks.items()
            if block.metadata.get("foreground_gateway_request_id") != request_id
        }

    # LLM: 原过程重排只交换非计时槽位，计时不能占用或拖走final锚点；计时另沿renderer全序移动，不改journal。
    # 函数用途: 补齐同片历史过程，再只调整完成计时的相对位置，保持无关块显示顺序。
    def _handle_history_blocks_reordered(self, event: TuiEvent) -> None:
        ids = event.payload.get("block_ids")
        final_id = event.payload.get("final_block_id")
        timing_id = f"{event.request_id}:completion"
        if (
            not event.request_id.startswith("bg-main:") or not isinstance(ids, list)
            or not isinstance(final_id, str) or not final_id.startswith("history:")
            or not ids or (ids[-1] != final_id and ids[-2:] != [final_id, timing_id])
            or not all(isinstance(key, str) and (key == final_id or key.startswith(f"{event.request_id}:")) for key in ids)
            or len(set(ids)) != len(ids)
        ):
            return
        id_set = set(ids)
        selected = {block.block_id: block for block in self.stable_blocks if block.block_id in id_set}
        if len(selected) != len(ids):
            return
        ordered = iter(selected[key] for key in ids if key != timing_id)
        self.stable_blocks = [
            replace(next(ordered), created_seq=block.created_seq)
            if block.block_id in selected and block.block_id != timing_id else block
            for block in self.stable_blocks
        ]
        if timing_id in selected:
            self._align_history_timing(final_id, timing_id, event.seq)

    # LLM: stable/active共用renderer全序，只把本计时移到final后；已紧邻时不改槽位，保证canonical重复回放严格幂等。
    #   槽位上界不超过本次真实事件seq，后续新事件仍在尾部；不改updated_seq、journal、正文或业务状态。
    # 函数用途: 保持所有其它稳定/活动块相对次序，让计时在真实渲染中紧邻final，而不是只在列表中相邻。
    def _align_history_timing(self, final_id: str, timing_id: str, event_seq: int) -> None:
        blocks = sorted([*self.stable_blocks, *self.active_blocks.values()],
                        key=lambda block: (block.created_seq, block.updated_seq, block.block_id))
        timing = next(block for block in blocks if block.block_id == timing_id)
        final_index = next(i for i, block in enumerate(blocks) if block.block_id == final_id)
        if final_index + 1 < len(blocks) and blocks[final_index + 1].block_id == timing_id:
            return
        blocks = [block for block in blocks if block.block_id != timing_id]
        index = next(i for i, block in enumerate(blocks) if block.block_id == final_id)
        blocks.insert(index + 1, timing)
        start = min(0, event_seq - len(blocks))
        positioned = {block.block_id: replace(block, created_seq=start + index) for index, block in enumerate(blocks)}
        stable_ids = {block.block_id for block in self.stable_blocks}
        self.stable_blocks = [positioned[block.block_id] for block in blocks if block.block_id in stable_ids]
        self.active_blocks = {key: positioned[block.block_id] for key, block in self.active_blocks.items()}

    # LLM: created_seq 在显示层充当排序槽位；仅更早页取得前置槽位，原事件 journal/运行时间/活动块不改。
    # 函数用途: 把后读到的历史放回正文前部，保留欢迎卡在顶部，不让 renderer 又按到达时间排回底部。
    def _handle_history_page_prepended(self, event: TuiEvent) -> None:
        ids = event.payload.get("block_ids")
        if not isinstance(ids, list) or not ids or not all(
            isinstance(key, str) and key.startswith(("history:", "bg-main:")) for key in ids
        ):
            return
        selected = {block.block_id: block for block in self.stable_blocks if block.block_id in ids}
        if len(selected) != len(ids):
            return
        remaining = [block for block in self.stable_blocks if block.block_id not in selected]
        start = min((block.created_seq for block in remaining), default=0) - len(ids) - 1
        prefix = [replace(selected[key], created_seq=start + index) for index, key in enumerate(ids)]
        self.stable_blocks = [
            replace(block, created_seq=start - 1) if block.kind == "session_started" else block
            for block in [*prefix, *remaining]
        ]

    # LLM: apply 只接受 journal 已裁决事件；异常 handler 转为诊断并保留上一合法快照。
    # 函数用途: 将一条 typed event 应用到 view model。
    def apply(self, event: TuiEvent) -> None:
        handler = self._handlers.get(event.kind)
        if handler is None:
            self.record_diagnostic("UNKNOWN_EVENT_KIND", event)
            return
        if handler != self._handle_block_delta:
            # 其它处理器可能读、冻结、改名或丢弃活动块：先把待并入的流式片段写回 text，它们看到的永远是完整正文。
            self._flush_pending_text()
        try:
            handler(event)
            self._touch_active_status(event)
        except (KeyError, TypeError, ValueError):
            self.record_diagnostic("INVALID_EVENT_PAYLOAD", event)

    # LLM: 活动时间由已识别任务事件推进；客户端刷新健康不能冒充模型进展或重置 stall 计时。
    # 函数用途: 运行回合收到新任务事件后刷新活动时间，忽略状态连接失败/恢复通知。
    def _touch_active_status(self, event: TuiEvent) -> None:
        if (
            event.kind != "background_sync_changed"
            and self.status.phase in {"running", "interrupting"}
            and event.created_at > self.status.last_event_at
        ):
            self.status = replace(self.status, last_event_at=event.created_at)

    # LLM: diagnostics 只保存身份和代码，不复制可能含敏感内容的 payload。
    # 函数用途: 追加一条有界 reducer/journal 诊断。
    def record_diagnostic(self, code: str, event: TuiEvent) -> None:
        self.diagnostics.append(
            TuiDiagnostic(str(code), event.event_id, event.kind, event.block_id)
        )
        if len(self.diagnostics) > self.max_diagnostics:
            del self.diagnostics[: len(self.diagnostics) - self.max_diagnostics]

    # LLM: snapshot 按 stable 顺序和 active 插入顺序复制，不暴露内部可变容器。
    # 函数用途: 返回当前不可变渲染快照，同时保留与任务运行状态分离的刷新健康。
    def snapshot(self) -> TuiViewSnapshot:
        self._flush_pending_text()
        return TuiViewSnapshot(
            stable_blocks=tuple(self.stable_blocks),
            active_blocks=tuple(self.active_blocks.values()),
            pending_steers=tuple(self.pending_steers),
            queued_inputs=tuple(self.queued_inputs),
            permission=self.permission,
            status=self.status,
            diagnostics=tuple(self.diagnostics),
            background_sync_failed=self.background_sync_failed,
            selected_model_name=self.selected_model_name,
            background_sync_observation=self.background_sync_observation,
        )

    # LLM: 刷新结果必须是 typed bool，只改变本客户端显示健康；不得清空旧快照、终结任务或清除待发消息。
    # 函数用途: 标记后台状态是否读取失败，成功后收起提示；不把一次网络故障判断为代理失败。
    def _handle_background_sync_changed(self, event: TuiEvent) -> None:
        ok = event.payload.get("ok")
        if not isinstance(ok, bool):
            raise ValueError("background sync requires boolean ok")
        raw = event.payload.get("observation")
        self.background_sync_observation = TuiSyncObservation(**raw) if not ok and isinstance(raw, dict) else None
        self.background_sync_failed = not ok

    # LLM: session_started 只生成一次欢迎块；初始模型名随后可被已确认的选择事件更新，不修改历史正文。
    # 函数用途: 建立欢迎块和初始模型显示名。
    def _handle_session_started(self, event: TuiEvent) -> None:
        block = self._block_from_event(event, role="system", phase="completed")
        self._append_stable(block, event)
        if not self.selected_model_name:
            self.selected_model_name = str(event.payload.get("model") or "")

    # LLM: 仅投影宿主确认的公开模型名，不重建欢迎块、切换后端或改变 active turn。
    # 函数用途: 让顶部欢迎区随模型选择刷新，保留已有历史和当前执行。
    def _handle_session_model_selected(self, event: TuiEvent) -> None:
        model = event.payload.get("model")
        if isinstance(model, str) and model.strip():
            self.selected_model_name = model.strip()

    # LLM: connectivity 是真实 Gateway readiness 的临时显示块；同 id 重复启动不能覆盖既有活动或稳定消息。
    # 函数用途: 在欢迎区下方显示正在连接 Gateway 的原位 spinner。
    def _handle_connection_started(self, event: TuiEvent) -> None:
        self._start_display_block(event, role="connection", restart_code="CONNECTION_RESTART_REJECTED")

    # LLM: readiness 成功只移除临时块，失败才冻结 typed error；不能把一次成功连接伪装成会话消息。
    # 函数用途: 收起连接 spinner，或在 Gateway 超时后留下明确错误。
    def _handle_connection_resolved(self, event: TuiEvent) -> None:
        active = self.active_blocks.pop(event.block_id, None)
        if active is None:
            self.record_diagnostic("CONNECTION_WITHOUT_START", event)
            return
        if event.payload.get("ok") is True:
            return
        failed = replace(
            active,
            kind=event.kind,
            role="error",
            phase="failed",
            text=str(event.payload.get("text") or "Gateway is unavailable."),
            updated_seq=event.seq,
            metadata={**active.metadata, **_public_metadata(event.payload)},
        )
        self._append_stable(failed, event)

    # LLM: 模型自动重连是本回合的临时显示块：只由 typed retry 事件开启，模型恢复输出、终态或交接时移除，不写历史。
    # 函数用途: 显示“模型服务暂时不可用，正在重连”的动画行。
    def _handle_model_retry_started(self, event: TuiEvent) -> None:
        self._start_display_block(event, role="model_retry", restart_code="MODEL_RETRY_RESTART_REJECTED")

    # LLM: 收起只移除同 id 的临时块；没有对应块时什么都不做（晚到或重复的收起都安全）。
    # 函数用途: 模型恢复输出或重试结束后收起重连动画行。
    def _handle_model_retry_settled(self, event: TuiEvent) -> None:
        self.active_blocks.pop(event.block_id, None)

    # LLM: 按精确请求清理；request_id 为空时只清理无主的重连行，不碰其它回合。
    # 函数用途: 回合结束或前台交接时，撤下该回合残留的重连动画行。
    def _clear_model_retry_blocks(self, request_id: str) -> None:
        prefix = f"model-retry:{request_id}:"
        for block_id in [key for key, block in self.active_blocks.items()
                         if block.role == "model_retry" and key.startswith(prefix)]:
            self.active_blocks.pop(block_id, None)

    # LLM: Background activity is a removable display projection, not a turn or
    # transcript message. Its lifecycle is keyed by one stable session block.
    # 函数用途: 建立前台让出后仍有会话任务运行的常驻 Working 块。
    def _handle_background_activity_started(self, event: TuiEvent) -> None:
        if not self._start_display_block(
            event, role="background", restart_code="BACKGROUND_ACTIVITY_RESTART_REJECTED",
        ):
            return
        self._apply_background_activity_snapshot(event)

    # LLM: Count updates may change only the existing projection; they cannot
    # synthesize activity after a missed start event.
    # 函数用途: 更新后台 Working 块显示的真实进行中任务数量。
    def _handle_background_activity_updated(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is None:
            self.record_diagnostic("BACKGROUND_ACTIVITY_UPDATE_WITHOUT_START", event)
            return
        self.active_blocks[event.block_id] = replace(
            block,
            phase="updated",
            updated_seq=event.seq,
            metadata={**block.metadata, **_public_metadata(event.payload)},
        )
        self._apply_background_activity_snapshot(event)

    # LLM: A zero active-task count removes the projection without freezing a fake chat message,
    # but the same canonical snapshot may hydrate compact/context status while no block exists.
    # 函数用途: 会话没有进行中任务时收起 Working，同时保留同帧携带的权威 Compact 与 Context 状态。
    def _handle_background_activity_completed(self, event: TuiEvent) -> None:
        self.active_blocks.pop(event.block_id, None)
        self._apply_background_activity_snapshot(event)

    def _apply_background_activity_snapshot(self, event: TuiEvent) -> None:
        self.status = _status_with_update(self.status, event)
        self._consume_task_progress_items(event)

    # LLM: A final canonical Todo snapshot may arrive after Working was removed.
    # It updates only the existing display ledger and cannot reopen a task or turn.
    # 函数用途: 用后台最终消息携带的结构化进度刷新清单勾选状态。
    def _handle_task_progress_snapshot(self, event: TuiEvent) -> None:
        self._consume_task_progress_items(event)

    # LLM: Only an explicit dequeued-turn event may advance the expected Todo
    # generation. This is presentation state: clearing the block cannot alter the
    # durable ledger, child status, completion, or scheduling.
    # 函数用途: 开始新用户回合时收起上一轮 Todo，并拒绝随后迟到的旧快照。
    def _handle_task_progress_generation_started(self, event: TuiEvent) -> None:
        # LLM: 这里只登记"新一轮开始了"，**不能**据此清空 Todo 面板或改写计划代次。
        #   代次属于计划（服务端按任务账本下发），聊天轮次属于用户消息；把两者当同一个东西，
        #   就会出现"用户插话问进度 → 面板消失"（2026-09-11 真机）。真正的计划切换由
        #   _consume_task_progress_items 里"带内容的异代次快照"表达。
        # 函数用途: 校验新回合事件的结构化身份，不做任何面板副作用。
        generation_id = str(
            event.payload.get("task_progress_generation_id") or ""
        ).strip()
        if not generation_id:
            raise ValueError("task_progress_generation_id required")
        self._task_progress_turn_id = generation_id

    # LLM: 用户消息始终直接进入稳定历史，不能留在 active 后被模型终态覆盖。
    # 函数用途: 按精确输入编号去重实时回执与历史检查点，再追加稳定用户块。
    def _handle_user_message(self, event: TuiEvent) -> None:
        if _has_visible_input(self, event.payload.get("message_id")):
            return
        self._append_stable(
            self._block_from_event(event, role="user", phase="completed"),
            event,
        )

    # LLM: 系统/错误消息的 severity 只影响 metadata/style，不能改变 turn 或工具状态。
    # 函数用途: 追加一个稳定系统消息块。
    def _handle_system_message(self, event: TuiEvent) -> None:
        role = "error" if str(event.payload.get("severity") or "") == "error" else "system"
        self._append_stable(
            self._block_from_event(event, role=role, phase=event.phase),
            event,
        )

    # LLM: Only a canonical compact boundary may advance the visible main-agent count. The last
    # provider preflight snapshot describes the pre-compact history, so it must be retired until
    # the next real model call publishes a fresh model_visible_context_usage.v1 snapshot.
    # 函数用途: 按线程记录Compact次数，清掉旧Context并保留稳定边界提示。
    def _handle_compact_boundary(self, event: TuiEvent) -> None:
        generation = _nonnegative_int(event.payload.get("compact_generation"), 0)
        if generation <= 0:
            raise ValueError("compact_generation must be positive")
        self.status = _status_with_update(self.status, replace(event, payload={
            **event.payload, "compact_count": generation, "context_usage_cleared": True,
        }))
        self._handle_system_message(event)

    # LLM: Compact 开始事件必须创建独立 active block，不得复用 thinking 或修改会话 compact generation。
    # 函数用途: 建立一个原位更新的会话 Compact 进度块。
    def _handle_compact_started(self, event: TuiEvent) -> None:
        if self._start_display_block(event, role="compact", restart_code="COMPACT_RESTART_REJECTED"):
            block = self.active_blocks[event.block_id]
            if not block.metadata.get("started_at") and event.created_at > 0:
                # 只为显示已用时间：取事件自身的时刻，不作为压缩是否完成的依据。
                self.active_blocks[event.block_id] = replace(
                    block, metadata={**block.metadata, "started_at": event.created_at})

    # LLM: Compact progress 只能更新同 id 活动块，百分比单调不退但 stage 仍保留底层当前事实。
    # 函数用途: 刷新 Compact 阶段、百分比与压缩前后 token 计数。
    def _handle_compact_progress(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is None:
            self.record_diagnostic("COMPACT_PROGRESS_WITHOUT_START", event)
            return
        incoming = _public_metadata(event.payload)
        incoming["percent"] = max(
            int(block.metadata.get("percent") or 0),
            int(incoming.get("percent") or 0),
        )
        self.active_blocks[event.block_id] = replace(
            block,
            phase="updated",
            updated_seq=event.seq,
            metadata={**block.metadata, **incoming},
        )

    # LLM: Completed is replaced by canonical compact_boundary; superseded means no candidate
    # committed and is removed silently. Only a real failure/interruption freezes evidence.
    # 函数用途: 收起已完成或未采用的 Compact 进度条，只为真实失败保留红色提示。
    def _handle_compact_terminal(self, event: TuiEvent) -> None:
        active = self.active_blocks.pop(event.block_id, None)
        if active is None:
            self.record_diagnostic("COMPACT_TERMINAL_WITHOUT_START", event)
            return
        if event.kind in {
            "conversation_compaction_completed",
            "conversation_compaction_superseded",
        }:
            return
        failed = replace(
            active,
            phase=event.phase if event.phase in TERMINAL_BLOCK_PHASES else "failed",
            updated_seq=event.seq,
            metadata={**active.metadata, **_public_metadata(event.payload)},
        )
        self._append_stable(failed, event)

    # LLM: started 对已经 stable/active 的 block 都视为非法重启，避免终态回退或双活动块。
    # 函数用途: 创建 assistant/thinking 活动块。
    def _handle_block_started(self, event: TuiEvent) -> None:
        self._start_display_block(event)

    # LLM: delta须命中active；显式assistant replace_text只替该活动正文，stable仍拒绝，普通/思考delta保追加。
    #   H17D-07：追加不再在状态锁内做 block.text + value（长思考块每个 delta 复制整段正文，总量 O(N^2)）：片段先记进本块
    #   的待并入列表，按“新段不短于前一段就合并”压实（每个字节至多被复制 O(log N) 次，列表长度 O(log N)），快照或任何
    #   非追加事件处理前一次性并入 text；对外的 block.text 与快照内容逐字不变。
    # 函数用途: 追加活动文本或用同源完整候选替换当前半句，不提前冻结或修改稳定历史。
    def _handle_block_delta(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is None:
            self.record_diagnostic("DELTA_WITHOUT_ACTIVE_BLOCK", event)
            return
        value = str(event.payload.get("text") or "")
        detail = block.detail + str(event.payload.get("detail") or "")
        if event.kind == "assistant_delta" and event.payload.get("replace_text") is True:
            # 完整候选替换整段正文：尚未并入的旧片段一并作废。
            self._pending_text.pop(event.block_id, None)
            block = replace(block, text=value)
        elif value:
            parts = self._pending_text.setdefault(event.block_id, [])
            parts.append(value)
            while len(parts) > 1 and len(parts[-1]) >= len(parts[-2]):
                tail = parts.pop()
                parts[-1] = parts[-1] + tail
        self.active_blocks[event.block_id] = replace(
            block,
            phase="delta",
            detail=detail,
            updated_seq=event.seq,
        )

    # 函数用途: 把各活动块待并入的流式片段一次性写回 text（块已不在时丢弃其片段）。
    def _flush_pending_text(self) -> None:
        if not self._pending_text:
            return
        pending, self._pending_text = self._pending_text, {}
        for block_id, parts in pending.items():
            block = self.active_blocks.get(block_id)
            if block is not None and parts:
                self.active_blocks[block_id] = replace(block, text="".join((block.text, *parts)))

    # LLM: canonical final 可接替已验证的同片候选 ID，不能删除稳定历史或其它角色；重放无副作用。
    # 函数用途: 将完整正文原子替换活动半句并固定为历史，避免先删再添造成闪烁或两份回复。
    def _handle_block_completed(self, event: TuiEvent) -> None:
        old_id = event.payload.get("replaces_live_block_id")
        if (
            event.kind == "assistant_completed" and event.request_id.startswith("history:")
            and isinstance(old_id, str) and old_id.startswith("bg-main:")
            and event.block_id not in self._stable_ids
        ):
            candidate = self.active_blocks.get(old_id)
            if candidate is not None and candidate.role == "assistant":
                self.active_blocks.pop(old_id)
                self.active_blocks[event.block_id] = replace(candidate, block_id=event.block_id, kind=event.kind)
        self._freeze_block(event, role=_role_for_kind(event.kind))

    # LLM: 只清 exact display request 的活动块，不关闭真实 turn/权限；未知工具/Compact 保留中性缺口提示。
    # 函数用途: 前台取消或异常且没有 final 时收起孤立动画，不能将未观察到的执行结果标成成功。
    def _handle_transcript_stream_closed(self, event: TuiEvent) -> None:
        if not event.request_id.startswith("bg-main:"):
            return
        for key, block in tuple(self.active_blocks.items()):
            if not key.startswith(f"{event.request_id}:") or block.role not in {"assistant", "thinking", "tool_input", "tool", "compact"}:
                continue
            self.active_blocks.pop(key)
            if block.role in {"tool", "compact"}:
                self._append_stable(replace(
                    block, role="system", kind="system_message", phase="completed",
                    text=f"{block.title or '过程块'}：本工作片未保存完整结果。", detail="", updated_seq=event.seq,
                ), event)

    # LLM: discarded 仅删除同 identity 的易失块，不能删除稳定历史或把未知 block 当作成功；仅 typed 边界可调用。
    # 函数用途: 移除空思考动画或插话前未确认的候选半句，不抹掉已提交的回复和思考。
    def _handle_block_discarded(self, event: TuiEvent) -> None:
        if event.block_id in self._stable_ids:
            self.record_diagnostic("DISCARD_STABLE_BLOCK_REJECTED", event)
            return
        if self.active_blocks.pop(event.block_id, None) is None:
            self.record_diagnostic("DISCARD_WITHOUT_ACTIVE_BLOCK", event)

    # LLM: tool_started 只使用结构化 tool/title/detail 字段，并先清同轮易失
    # 参数行；不解析 legacy 文本，也不把参数 ready 当工具开始。
    # 函数用途: 收起参数生成提示并创建一个运行中的工具卡片。
    def _handle_tool_started(self, event: TuiEvent) -> None:
        self._clear_tool_input_blocks()
        self._start_display_block(event, role="tool")

    # LLM: 该 block 只显示 provider 参数生成活性，不能复用 tool role 或进入
    # stable 历史；payload 已在共享合同处移除所有参数正文。
    # 函数用途: 创建一条可动画、可原位删除的“正在准备工具参数”临时行。
    def _handle_tool_input_started(self, event: TuiEvent) -> None:
        self._start_display_block(event, role="tool_input")

    # LLM: 进度更新只能覆盖累计字符计数和工具名等公开元数据；它既不
    # 冻结 block，也不能推进真实工具或回合状态。
    # 函数用途: 原位刷新工具参数生成量，避免长写入期间看起来卡死。
    def _handle_tool_input_progress(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is None or block.role != "tool_input":
            self.record_diagnostic("TOOL_INPUT_PROGRESS_WITHOUT_START", event)
            return
        self.active_blocks[event.block_id] = replace(
            block,
            phase="updated",
            title=str(event.payload.get("tool") or block.title),
            updated_seq=event.seq,
            metadata={**block.metadata, **_public_metadata(event.payload)},
        )

    # LLM: ready/clear 仅删除易失进度块，绝不追加一条“工具已完成”的稳定
    # 历史；迟到事件允许幂等忽略，避免重试/终态竞态制造诊断噪声。
    # 函数用途: 参数闭合、重试或回合结束时收起临时行。
    def _handle_tool_input_completed(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is not None and block.role == "tool_input":
            self.active_blocks.pop(event.block_id, None)

    # LLM: 清理范围严格限定 role=tool_input；真实 tool/thinking/assistant
    # active block 不能被一次 provider 参数边界误删。
    # 函数用途: 在真实工具开始或回合终态时兜底清除所有参数临时行。
    def _clear_tool_input_blocks(self) -> None:
        for block_id in tuple(
            block_id
            for block_id, block in self.active_blocks.items()
            if block.role == "tool_input"
        ):
            self.active_blocks.pop(block_id, None)

    # LLM: tool_progress 只能更新同一 active tool id；output/detail 都由上游脱敏/有界投影提供。
    # 函数用途: 更新工具卡的阶段、摘要和结果预览。
    def _handle_tool_progress(self, event: TuiEvent) -> None:
        block = self.active_blocks.get(event.block_id)
        if block is None:
            self.record_diagnostic("TOOL_PROGRESS_WITHOUT_START", event)
            return
        detail = str(event.payload.get("detail") or event.payload.get("output") or block.detail)
        detail = _tool_preview(event.payload.get("tool") or block.metadata.get("tool") or block.title,
                               detail, event.payload)
        self.active_blocks[event.block_id] = replace(
            block,
            phase=str(event.payload.get("phase") or event.phase),
            detail=detail,
            updated_seq=event.seq,
            metadata={**block.metadata, **_public_metadata(event.payload)},
        )
        # task_progress 工具: 更新 todo 面板块(□/☑/● 自动打钩)
        self._consume_task_progress_items(event)

    # LLM: task_progress_items is a replace-all snapshot within one exact opaque
    # generation. A mismatched/older projection is ignored, absent data preserves
    # the prior block, and an explicit matching empty list removes it.
    # 函数用途: 用当前用户回合的结构化快照替换 Todo，并拦住上一轮迟到数据。
    def _consume_task_progress_items(self, event: TuiEvent) -> None:
        items = event.payload.get("task_progress_items")
        if not isinstance(items, list):
            return
        incoming_generation = str(
            event.payload.get("task_progress_generation_id") or ""
        ).strip()
        expected_generation = self._task_progress_generation_id
        if expected_generation and incoming_generation != expected_generation:
            # 异代次：空快照一律忽略（新一轮还没写计划时的空投影不能清掉仍在执行的计划）；
            # 带内容的快照说明确实换了另一份计划，接受它并重建面板。
            if not items:
                return
            self._task_progress_generation_id = incoming_generation
            self._task_progress_plan_revision = 0
        elif incoming_generation and not expected_generation:
            self._task_progress_generation_id = incoming_generation
        incoming_revision = _nonnegative_int(
            event.payload.get("task_progress_plan_revision"),
            0,
        )
        if (
            incoming_generation
            and incoming_generation == self._task_progress_generation_id
            and incoming_revision < self._task_progress_plan_revision
        ):
            return
        if incoming_generation:
            self._task_progress_plan_revision = max(
                self._task_progress_plan_revision,
                incoming_revision,
            )
        if not items:
            self.active_blocks.pop("todo:task_progress", None)
            return
        self._update_todo_block(
            items,
            event.seq,
            generation_id=incoming_generation,
            plan_revision=incoming_revision,
        )

    # LLM: todo 面板是 task_progress 账本的持续投影; 每次 items 更新替换整块
    # (block 内容即快照, 不增量合并, 避免跨轮残留旧项)。
    # 函数用途: 更新 todo 面板块(role=todo)。
    def _update_todo_block(
        self,
        items: list[dict[str, Any]],
        seq: int,
        *,
        generation_id: str = "",
        plan_revision: int = 0,
    ) -> None:
        clean = [
            {
                "id": str(item.get("id") or ""),
                "title": str(item.get("title") or ""),
                "status": str(item.get("status") or "pending"),
            }
            for item in items
            if isinstance(item, dict)
        ]
        block_id = "todo:task_progress"
        existing = self.active_blocks.get(block_id)
        metadata = {**existing.metadata} if existing is not None else {}
        metadata["items"] = clean
        metadata["updated_at"] = seq
        metadata["task_progress_generation_id"] = str(generation_id or "")
        metadata["task_progress_plan_revision"] = max(0, int(plan_revision or 0))
        self.active_blocks[block_id] = TuiBlock(
            block_id=block_id,
            kind="task_progress",
            role="todo",
            phase="active",
            text="",
            title="任务清单",
            created_seq=(existing.created_seq if existing is not None else seq),
            updated_seq=seq,
            metadata=metadata,
        )

    # LLM: tool terminal 按 ok/phase 冻结一次；permission_required 不是 terminal，必须留在 active。
    # 函数用途: 完成或失败一个工具卡片（task_progress 终态同时更新 todo 面板）。
    def _handle_tool_terminal(self, event: TuiEvent) -> None:
        self._consume_task_progress_items(event)
        self._freeze_block(event, role="tool")

    # LLM: Pending steer identity comes only from the client-generated opaque id. Duplicate ids
    # are replay diagnostics and text is never used for correlation.
    # 函数用途: 加入一条等待 Gateway 确认已注入当前任务的补充消息。
    def _handle_steer_added(self, event: TuiEvent) -> None:
        message_id = str(event.payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("steer message_id required")
        if self._steer_confirmed(message_id):
            self.record_diagnostic("STEER_CONFIRMED_REPLAY", event)
            return
        if any(item.message_id == message_id for item in self.pending_steers):
            self.record_diagnostic("STEER_ID_REPLAY", event)
            return
        self.pending_steers.append(
            TuiPendingSteer(
                message_id=message_id,
                text=str(event.payload.get("text") or ""),
                seq=event.seq,
            )
        )
        self.pending_steers.sort(key=lambda item: item.seq)

    # LLM: A rejected transport/control race removes only the exact pending id and cannot alter
    # the canonical next-turn queue.
    # 函数用途: Gateway 未接收活动回合补充时，撤下对应的等待提示。
    def _handle_steer_removed(self, event: TuiEvent) -> None:
        message_id = str(event.payload.get("message_id") or "").strip()
        if self._steer_confirmed(message_id):
            return
        before = len(self.pending_steers)
        self.pending_steers[:] = [
            item for item in self.pending_steers if item.message_id != message_id
        ]
        if len(self.pending_steers) == before:
            self.record_diagnostic("STEER_ID_NOT_FOUND", event)

    # LLM: Promotion requires an existing exact pending id and keeps the original local submit
    # sequence. A late Gateway receipt must place the user row before later output from the same
    # request instead of appending it after the already-frozen final.
    # 函数用途: 模型运行时确认收到补充消息后，按原提交位置把它从等待区移入对话历史。
    def _handle_steer_promoted(self, event: TuiEvent) -> None:
        message_id = str(event.payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("steer message_id required")
        self._mark_steer_confirmed(message_id)
        pending = next(
            (item for item in self.pending_steers if item.message_id == message_id),
            None,
        )
        if pending is None:
            self.record_diagnostic("STEER_ID_NOT_FOUND", event)
            return
        self.pending_steers[:] = [
            item for item in self.pending_steers if item.message_id != message_id
        ]
        if pending.state == "submitted":
            # 已提交边界已经把这一行按原提交位置插进历史;消费确认只收掉"未确认"标记,
            # 不允许再插第二行(重复行会让同一条用户消息在历史里出现两次)。
            return
        promoted = replace(
            event,
            payload={**event.payload, "text": pending.text},
        )
        block = replace(
            self._block_from_event(promoted, role="user", phase="completed"),
            created_seq=pending.seq,
        )
        self._insert_promoted_user(block, promoted)

    # LLM: 已提交是独立于已确认的展示边界:消息确实进入了本次提供方调用的 prompt,但没有模型
    # 答复。此时必须按**原提交序号**把它记入可见历史(慢流/失败时用户也要能看到自己发过什么),
    # 同时在等待区保留"未获确认"事实。身份只用 client message_id,绝不按正文匹配;重复事件
    # (重连补放)按同一个块 ID 去重,因此不会丢也不会重。
    # 函数用途: 把已提交当前回合的补充消息按原位置记入历史，并保留未确认标记。
    def _handle_steer_submitted(self, event: TuiEvent) -> None:
        message_id = str(event.payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("steer message_id required")
        if self._steer_confirmed(message_id):
            # 确认是终态:迟到的已提交事件不得把已确认消息重新挂成"未确认"。
            self.record_diagnostic("STEER_CONFIRMED_REPLAY", event)
            return
        text = str(event.payload.get("text") or "")
        provider_call_id = str(event.payload.get("provider_call_id") or "")
        pending = next(
            (item for item in self.pending_steers if item.message_id == message_id),
            None,
        )
        if pending is None:
            # 重连补放:本会话没有等待项,用事件里的同一身份补一条"已提交"记录(不是新消息)。
            pending = TuiPendingSteer(
                message_id=message_id,
                text=text,
                seq=event.seq,
                state="submitted",
                provider_call_id=provider_call_id,
            )
            self.pending_steers.append(pending)
            self.pending_steers.sort(key=lambda item: item.seq)
        else:
            self.pending_steers[:] = [
                replace(
                    item,
                    state="submitted",
                    provider_call_id=provider_call_id or item.provider_call_id,
                )
                if item.message_id == message_id
                else item
                for item in self.pending_steers
            ]
        block_id = f"user:{str(event.request_id or '').strip()}:steer:{message_id}"
        if block_id in self._stable_ids:
            return  # 同一条消息的重复已提交事件:行已经在历史里,不再插第二行
        submitted = replace(
            event,
            payload={**event.payload, "text": pending.text},
        )
        block = replace(
            self._block_from_event(submitted, role="user", phase="completed"),
            created_seq=pending.seq,
        )
        self._insert_promoted_user(block, submitted)

    # LLM: 重连/切换视角时,持久已确认事件只带身份(不带本地等待项)。这里只把身份记进终态集合,
    # 让随后的迟到"已提交/已入队"事件被挡掉;用户行由已消费重放单独负责,不在这里造第二份历史。
    # 函数用途: 按精确 message_id 记录"该插话已获模型确认"这一终态。
    def _handle_steer_confirmed(self, event: TuiEvent) -> None:
        message_id = str(event.payload.get("message_id") or "").strip()
        if not message_id:
            raise ValueError("steer message_id required")
        self._mark_steer_confirmed(message_id)
        self.pending_steers[:] = [
            item for item in self.pending_steers if item.message_id != message_id
        ]

    # LLM: 确认集合只有身份与顺序,没有正文;条目有界(超出淘汰最旧),淘汰只可能让一条极老的
    # 重复事件重新变成可处理,不会伪造确认。
    # 函数用途: 记录一次已确认插话身份。
    def _mark_steer_confirmed(self, message_id: str) -> None:
        normalized = str(message_id or "").strip()
        if not normalized:
            return
        self._confirmed_steer_ids[normalized] = None
        self._confirmed_steer_ids.move_to_end(normalized)
        while len(self._confirmed_steer_ids) > _MAX_CONFIRMED_STEER_ID_COUNT:
            self._confirmed_steer_ids.popitem(last=False)

    # 函数用途: 判断某条插话是否已经处于"已确认"终态。
    def _steer_confirmed(self, message_id: str) -> bool:
        return str(message_id or "").strip() in self._confirmed_steer_ids

    # LLM: This insertion is intentionally scoped to one promoted user message and one request.
    # Global stable ordering remains completion-ordered, while a delayed transport receipt may
    # move only ahead of same-turn blocks that began after the user's real local submission.
    # 函数用途: 把迟到确认的插话插到同回合后续思考/工具/回答之前，不重排其他历史块。
    def _insert_promoted_user(self, block: TuiBlock, event: TuiEvent) -> None:
        if _has_visible_input(self, event.payload.get("message_id")):
            return
        if block.block_id in self._stable_ids:
            self.record_diagnostic("STABLE_BLOCK_REPLAY", event)
            return
        request_id = str(event.request_id or "").strip()
        insert_at = len(self.stable_blocks)
        if request_id:
            request_prefixes = tuple(
                f"{kind}:{request_id}:"
                for kind in ("assistant", "thinking", "tool", "tool-input", "compact")
            )
            for index, existing in enumerate(self.stable_blocks):
                if (
                    existing.block_id.startswith(request_prefixes)
                    and existing.created_seq > block.created_seq
                ):
                    insert_at = index
                    break
        self._stable_ids.add(block.block_id)
        self.stable_blocks.insert(insert_at, block)
        overflow = len(self.stable_blocks) - self.max_stable_blocks
        if overflow > 0:
            del self.stable_blocks[:overflow]

    # LLM: queue item 身份必须来自 canonical queue id；重复 id 不可追加第二份输入。
    # 函数用途: 按优先级和 seq 加入一条排队输入。
    def _handle_queue_added(self, event: TuiEvent) -> None:
        queue_id = str(event.payload.get("queue_id") or event.block_id).strip()
        if any(item.queue_id == queue_id for item in self.queued_inputs):
            self.record_diagnostic("QUEUE_ID_REPLAY", event)
            return
        self.queued_inputs.append(
            TuiQueuedInput(
                queue_id=queue_id,
                text=str(event.payload.get("text") or ""),
                priority=str(event.payload.get("priority") or "next"),
                seq=event.seq,
                editable=event.payload.get("editable") is True,
            )
        )
        self.queued_inputs.sort(key=_queue_sort_key)

    # LLM: remove/restored 都按 queue_id 精确删除，恢复到编辑器由 input controller 自己处理 typed intent。
    # 函数用途: 从显示队列移除一个项目。
    def _handle_queue_removed(self, event: TuiEvent) -> None:
        queue_id = str(event.payload.get("queue_id") or event.block_id).strip()
        before = len(self.queued_inputs)
        self.queued_inputs[:] = [item for item in self.queued_inputs if item.queue_id != queue_id]
        if len(self.queued_inputs) == before:
            self.record_diagnostic("QUEUE_ID_NOT_FOUND", event)

    # LLM: promote 是 queue preview→stable user block 的单事件转换；它必须先核对 queue_id，不能留下重复预览或凭正文创建任务。
    # 函数用途: 在 worker 真正开始消费排队任务时，将同一输入原子移入稳定对话历史。
    def _handle_queue_promoted(self, event: TuiEvent) -> None:
        queue_id = str(event.payload.get("queue_id") or "").strip()
        if not queue_id or not any(item.queue_id == queue_id for item in self.queued_inputs):
            self.record_diagnostic("QUEUE_ID_NOT_FOUND", event)
            return
        self.queued_inputs[:] = [item for item in self.queued_inputs if item.queue_id != queue_id]
        self._append_stable(
            self._block_from_event(event, role="user", phase="completed"),
            event,
        )

    # LLM: turn状态只由kind映射；按精确请求收口，其他仍在途的回合保留其显示phase，不解析文案。
    # 函数用途: 收口临时展示并更新当前回合状态和事件时间。
    def _handle_turn_status(self, event: TuiEvent) -> None:
        terminal = event.kind in {"turn_completed", "turn_unfinished", "turn_failed", "turn_interrupted", "turn_observation_ended"}
        if terminal:
            self._clear_tool_input_blocks()
            self._clear_model_retry_blocks(event.request_id)
            self._active_turn_phases.pop(event.request_id, None)
        elif event.request_id:
            self._active_turn_phases[event.request_id] = (
                "interrupting" if event.kind == "turn_interrupt_requested" else "running")
        self.status = _status_for_turn_event(self.status, event)
        if terminal and self._active_turn_phases:
            self.status = replace(self.status, phase=next(reversed(self._active_turn_phases.values())))

    # LLM: 本地精确release只结束对应显示请求及实际活动ID；最后一个观察结束回到idle，不伪造后端成功。
    # 函数用途: 合并统计状态，并在前台显示交接结束时撤下该回合残留的活动块。
    def _handle_status_updated(self, event: TuiEvent) -> None:
        if (event.payload.get("foreground_observation_released") is True
                and event.payload.get("gateway_request_id") == event.request_id
                and event.block_id == f"foreground-release:{event.request_id}"):
            block_ids = event.payload.get("foreground_block_ids")
            if isinstance(block_ids, (list, tuple)):
                for block_id in block_ids:
                    if isinstance(block_id, str):
                        self.active_blocks.pop(block_id, None)
            request_id = event.payload.get("foreground_request_id")
            if isinstance(request_id, str):
                self._clear_model_retry_blocks(request_id)
            if isinstance(request_id, str) and request_id in self._active_turn_phases:
                self._active_turn_phases.pop(request_id)
                phase = next(reversed(self._active_turn_phases.values())) if self._active_turn_phases else "idle"
                self.status = replace(self.status, phase=phase)
        self.status = _status_with_update(self.status, event)

    def _start_display_block(
        self, event: TuiEvent, *, role: str | None = None,
        restart_code: str = "BLOCK_RESTART_REJECTED",
    ) -> bool:
        if event.block_id in self._stable_ids or event.block_id in self.active_blocks:
            self.record_diagnostic(restart_code, event)
            return False
        self.active_blocks[event.block_id] = self._block_from_event(
            event,
            role=_role_for_kind(event.kind) if role is None else role,
            phase="started",
        )
        return True

    # LLM: block 工厂只拷贝公开字段，禁止把完整未知 payload 塞进 metadata 后被 renderer 意外展示。
    # 函数用途: 从事件构造一个新显示块。
    def _block_from_event(self, event: TuiEvent, *, role: str, phase: str) -> TuiBlock:
        return _block_from_tui_event(event, role=role, phase=phase)

    # LLM: stable id 一旦存在后续事件都不能追加第二份或覆盖旧终态；显示窗口有界但 seen id 保留以拒绝迟到重放。
    # 函数用途: 幂等追加一个稳定块，并裁剪超出 TUI 投影上限的最旧块。
    def _append_stable(self, block: TuiBlock, event: TuiEvent) -> None:
        if block.block_id in self._stable_ids:
            self.record_diagnostic("STABLE_BLOCK_REPLAY", event)
            return
        self._stable_ids.add(block.block_id)
        self.stable_blocks.append(block)
        overflow = len(self.stable_blocks) - self.max_stable_blocks
        if overflow > 0:
            del self.stable_blocks[:overflow]

    # LLM: freeze是active→stable出口；已有真实终态不覆盖，仅同block的typed历史缺口可升级为完整工具结果。
    # 函数用途: 固定完整内容并补回恢复时未知的工具结果，不新增重复卡片、不改变任务状态。
    def _freeze_block(self, event: TuiEvent, *, role: str) -> None:
        if event.block_id in self._stable_ids:
            if self._attach_thinking_archive(event):
                return
            if self._resolve_history_placeholder(event):
                return
            self.record_diagnostic("TERMINAL_BLOCK_REPLAY", event)
            return
        active = self.active_blocks.pop(event.block_id, None)
        if active is None:
            if not _terminal_has_content(event.payload):
                self.record_diagnostic("TERMINAL_WITHOUT_BLOCK", event)
                return
            active = self._block_from_event(event, role=role, phase=event.phase)
        terminal_phase = event.phase if event.phase in TERMINAL_BLOCK_PHASES else "completed"
        text = str(event.payload.get("text") or active.text)
        detail = (
            _tool_terminal_detail(event, active)
            if role == "tool"
            else str(
                event.payload.get("detail")
                or event.payload.get("output")
                or active.detail
            )
        )
        title = str(event.payload.get("title") or event.payload.get("tool") or active.title)
        block = replace(
            active,
            phase=terminal_phase,
            text=text,
            detail=detail,
            title=title,
            updated_seq=event.seq,
            metadata={**active.metadata, **_public_metadata(event.payload)},
        )
        self._append_stable(block, event)

    # LLM: 仅同一已冻结thinking首次附公开原文ref；不改终态、正文或位置，不允许覆盖既有归档。
    # 函数用途: 工具边界后才到的完整思考可补原文链接，不能再建一个底部思考或关闭新轮块。
    def _attach_thinking_archive(self, event: TuiEvent) -> bool:
        reference = event.payload.get("display_archive_ref")
        if event.kind != "thinking_completed" or not isinstance(reference, dict) or reference.get("schema") != "display_archive_ref.v1":
            return False
        for index, block in enumerate(self.stable_blocks):
            if block.block_id == event.block_id and block.role == "thinking" and not block.metadata.get("display_archive_ref"):
                self.stable_blocks[index] = replace(block, updated_seq=event.seq, metadata={
                    **block.metadata, "display_archive_ref": dict(reference), "history_incomplete": False,
                })
                return True
        return False

    # LLM: 仅替换host标记history_incomplete的system占位；精确block+bg请求+工具终态校验，正文不能授予覆盖权。
    # 函数用途: 页面恢复后收到迟到的真实工具结果时原位补齐；旧开始事件和真实已知终态保持不可覆盖。
    def _resolve_history_placeholder(self, event: TuiEvent) -> bool:
        if (event.kind not in {"tool_completed", "tool_failed"} or event.phase not in {"completed", "failed"}
                or not event.request_id.startswith(("bg-main:", "bg-agent:"))
                or not event.block_id.startswith(f"{event.request_id}:") or not _terminal_has_content(event.payload)):
            return False
        for index, block in enumerate(self.stable_blocks):
            if block.block_id != event.block_id or block.role != "system" or block.metadata.get("history_incomplete") is not True:
                continue
            complete = self._block_from_event(event, role="tool", phase=event.phase)
            self.stable_blocks[index] = replace(complete, created_seq=block.created_seq, detail=_tool_terminal_detail(event, complete))
            return True
        return False


# LLM: TuiStateStore 将 journal 与 reducer 锁在同一原子 publish 内，并只在接受新事件后通知 UI。
# 类用途: 提供跨 worker/UI 线程安全的 publish、snapshot 和 redraw 订阅。
# LLM: 已确认身份集合上界:确认是终态,条目只保留最近若干条身份即可挡住现实的迟到/重放事件。
_MAX_CONFIRMED_STEER_ID_COUNT = 1024


# LLM: store 是 reducer 变更的唯一发布入口；缓存只复用不可变显示投影，不改变事件接收或业务状态。
# 类用途: 原子接收显示事件并按需生成快照，避免每个控件重复复制历史。
class TuiStateStore:
    # LLM: store 只拥有显示账和 reducer；快照及稳定块缓存各只持有当前一个版本，不持有业务 executor。
    # 函数用途: 创建状态容器与有界快照缓存，所有显示变更须经 publish 发布。
    def __init__(
        self,
        journal: TuiEventJournal | None = None,
        reducer: TuiViewModelReducer | None = None,
    ) -> None:
        self.journal = journal or TuiEventJournal()
        self.reducer = reducer or TuiViewModelReducer()
        self._lock = threading.Lock()
        self._subscribers: list[Callable[[], None]] = []
        self._snapshot: TuiViewSnapshot | None = None
        self._stable_snapshot: tuple[TuiBlock, ...] = ()

    # LLM: Journal/reducer mutation is canonical, while redraw subscribers are best-effort UI
    # notifications. Every reducer mutation invalidates the snapshot, including rejection diagnostics.
    # A closed or broken renderer must never turn an already-applied business event
    # into a failed delivery receipt or make a durable control outbox replay forever.
    # 函数用途: 原子发布状态事件，再尽力通知界面刷新；单个重绘失败不会反咬业务状态。
    def publish(self, event: TuiEvent) -> JournalAppendResult:
        with self._lock:
            result = self.journal.append(event)
            if result.accepted or result.status == "rejected":
                self._snapshot = None
            if result.accepted:
                self.reducer.apply(event)
            elif result.status == "rejected":
                self.reducer.record_diagnostic(result.reason.upper(), event)
            subscribers = tuple(self._subscribers) if result.accepted else ()
        for callback in subscribers:
            try:
                callback()
            except Exception:  # noqa: BLE001 - redraw is explicitly weaker than canonical state
                _LOGGER.debug("TUI redraw subscriber failed", exc_info=True)
        return result

    # LLM: snapshot 在 reducer 锁域内按发布版本缓存；稳定块按完整 tuple 等值复用，不能只比长度或尾部而漏掉历史替换/重排。
    # 函数用途: 同一显示状态只复制一次历史；流式活动变化保留未变的稳定块身份，供渲染缓存复用。
    def snapshot(self) -> TuiViewSnapshot:
        with self._lock:
            if self._snapshot is None:
                current = self.reducer.snapshot()
                if current.stable_blocks == self._stable_snapshot:
                    current = replace(current, stable_blocks=self._stable_snapshot)
                else:
                    self._stable_snapshot = current.stable_blocks
                self._snapshot = current
            return self._snapshot

    # LLM: 入口拒绝只更新有界诊断，不把外线程事件送进 reducer，也不刷新状态栏时间。
    # 函数用途: 在存储锁内记录拒绝原因并使快照缓存失效，保持业务状态不变。
    def record_diagnostic(self, code: str, event: TuiEvent) -> None:
        with self._lock:
            self.reducer.record_diagnostic(code, event)
            self._snapshot = None

    # LLM: subscriber 只能请求 redraw，不得在 callback 中重入 publish 或执行业务动作。
    # 函数用途: 注册状态更新后的轻量通知函数。
    def subscribe(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._subscribers.append(callback)

    # LLM: invalidate 仅通知纯显示选项/动画变化，不写 journal 或 reducer；调用方不得用它隐藏业务状态变更。
    # 函数用途: 请求所有已注册界面重新渲染当前快照。
    def invalidate(self) -> None:
        with self._lock:
            subscribers = tuple(self._subscribers)
        for callback in subscribers:
            callback()


# LLM: 角色只按事件 kind 映射，不读 payload 正文。
# 函数用途: 返回 assistant/thinking block 的显示角色。
def _role_for_kind(kind: str) -> str:
    return "thinking" if str(kind).startswith("thinking_") else "assistant"


# LLM: block 工厂只拷贝公开字段，禁止把完整未知 payload 塞进 metadata 后被 renderer 意外展示。
# 函数用途: 从事件构造一个新的显示块。
def _block_from_tui_event(event: TuiEvent, *, role: str, phase: str) -> TuiBlock:
    detail = str(event.payload.get("detail") or event.payload.get("output") or "")
    if role == "tool":
        detail = _tool_preview(event.payload.get("tool") or event.payload.get("title"), detail, event.payload)
    return TuiBlock(
        block_id=event.block_id,
        kind=event.kind,
        role=role,
        phase=phase,
        text=str(event.payload.get("text") or ""),
        title=str(event.payload.get("title") or event.payload.get("tool") or ""),
        detail=detail,
        created_seq=event.seq,
        updated_seq=event.seq,
        metadata=_public_metadata(event.payload),
    )


# LLM: turn 状态映射仅依赖 typed kind 和显式时间/活动字段，不解析任何展示文案。
# 函数用途: 根据一次回合生命周期事件返回新的状态快照。
def _status_for_turn_event(status: TuiStatus, event: TuiEvent) -> TuiStatus:
    phase = {
        "turn_started": "running",
        "turn_interrupt_requested": "interrupting",
        "turn_completed": "idle",
        "turn_unfinished": "idle",
        "turn_failed": "failed",
        "turn_observation_ended": "idle",
        "turn_interrupted": "interrupted",
    }[event.kind]
    started_at = event.created_at if event.kind == "turn_started" else status.started_at
    return replace(
        status,
        phase=phase,
        activity=str(event.payload.get("activity") or status.activity),
        started_at=started_at,
        last_event_at=event.created_at,
        completion=dict(event.payload.get("completion") or {}) if event.kind != "turn_started" else {},
    )


# LLM: 数值仅取 typed payload；只有显式 context_usage_cleared 才撤下旧快照，坏 schema 不清合法数字。
# 函数用途: 同线程单调合并状态；换线程先清旧指标，包括新帧的空值，再采用新线程事实。
def _status_with_update(status: TuiStatus, event: TuiEvent) -> TuiStatus:
    thread_id = str(event.payload.get("thread_id") or "").strip()
    if thread_id and status.thread_id and thread_id != status.thread_id:
        status = replace(status, compact_count=0, context_tokens=0, context_usage=None, model_metrics={})
    context_usage = _context_usage_from_mapping(
        event.payload.get("context_usage"),
        status.context_usage,
    )
    context_tokens = _nonnegative_int(
        event.payload.get("context_tokens"),
        status.context_tokens,
    )
    raw_context_usage = event.payload.get("context_usage")
    if event.payload.get("compact_count") is not None and _nonnegative_int(event.payload["compact_count"], 0) < status.compact_count:
        context_usage, context_tokens = status.context_usage, status.context_tokens
        raw_context_usage = None
    elif event.payload.get("context_usage_cleared") is True:
        context_usage, context_tokens = None, 0
    if (
        context_usage is not None
        and isinstance(raw_context_usage, Mapping)
        and raw_context_usage.get("schema") == "model_visible_context_usage.v1"
    ):
        context_tokens = context_usage.current_tokens
    return replace(
        status,
        activity=str(event.payload.get("activity") or status.activity),
        thread_id=thread_id or status.thread_id,
        last_event_at=event.created_at or status.last_event_at,
        context_tokens=context_tokens,
        output_tokens=_nonnegative_int(event.payload.get("output_tokens"), status.output_tokens),
        tool_rounds=_nonnegative_int(event.payload.get("tool_rounds"), status.tool_rounds),
        compact_count=max(
            status.compact_count,
            _nonnegative_int(
                event.payload.get("compact_count"),
                status.compact_count,
            ),
        ),
        mode=str(event.payload.get("mode") or status.mode),
        context_usage=context_usage,
        model_metrics=newer_model_metrics(status.model_metrics, event.payload.get("model_metrics")),
    )


# LLM: reducer复用同一公开白名单并仅取dataclass字段；有效旧快照重建未知来源，畸形事件保留原对象。
# 函数用途: 将合法的实时上下文事件转换成不可变 TUI 快照，畸形事件保留上一份数据。
def _context_usage_from_mapping(
    value: object,
    previous: TuiContextUsage | None,
) -> TuiContextUsage | None:
    public = public_context_usage(value)
    if not public:
        return previous
    return TuiContextUsage(**{item.name: public[item.name] for item in fields(TuiContextUsage) if item.name in public})


# 函数用途: 只接受字符串、去首尾空白、截到 80 字符；其它类型按空串，不让事件把长正文带进状态行。
def _short_label(value: object) -> str:
    return value.strip()[:80] if isinstance(value, str) else ""


# LLM: 白名单保留显示字段及host历史缺口标记；标题由公开detail投影，标记不影响运行或控制权限。
# 函数用途: 统一实时与恢复的安全元数据，允许同一工具结果补齐缺口，不回读原始参数。
def _public_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "message_id",
        "input_state",
        "foreground_gateway_request_id",
        "severity",
        "tool",
        "round",
        "call_index",
        "ok",
        "error_code",
        "failure_stage",
        "duration_ms",
        "handler_executed",
        "display",
        "display_archive_ref",
        "invocation",
        "duration_seconds",
        "started_at",
        "request_id",
        "model",
        "version",
        "workspace",
        "compact_generation",
        "generation",
        "operation_id",
        "source_kind",
        "commit_authority",
        "before_tokens",
        "after_tokens",
        "trigger_tokens",
        "dropped_pairs",
        "preserved_pairs",
        "stage",
        "percent",
        "indeterminate",
        "source_messages",
        "process",
        "active_task_count",
        "hidden_subagent_count",
        "stream_index",
        "received_chars",
        "history_incomplete",
        "next_action",
        "effect_outcome",
        "retry_attempt",
        "retry_total",
        "retry_at",
        "retry_http_status",
        *COMPACT_CAPACITY_PROGRESS_FIELDS,
    }
    metadata = {key: payload[key] for key in allowed if key in payload}
    if (
        "invocation" not in metadata
        and isinstance(payload.get("tool"), str) and payload["tool"]
        and isinstance(payload.get("detail"), str)
    ):
        metadata["invocation"] = payload["detail"]
    if metadata.get("tool") == "read_artifact":
        invocation = _artifact_call_label(metadata.get("invocation"))
        if invocation:
            metadata["invocation"] = invocation
    raw_goals = payload.get("goals")
    if isinstance(raw_goals, list | tuple):
        metadata["goals"] = _public_goal_rows(raw_goals)
    raw_subagents = payload.get("subagents")
    if isinstance(raw_subagents, list | tuple):
        metadata["subagents"] = _public_subagent_rows(raw_subagents)
    raw_main = payload.get("main_activity")
    if isinstance(raw_main, Mapping):
        metadata["main_activity"] = _public_main_activity(raw_main)
    return metadata


_PUBLIC_MAIN_ACTIVITY_FIELDS = frozenset(
    {"task_id", "phase", "activity", "started_at", "updated_at", "ended_at"}
)

_PUBLIC_GOAL_FIELDS = frozenset(
    {
        "goal_id",
        "revision",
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


# LLM: Goal display metadata repeats the runtime scalar whitelist. It is a
# read-only projection and intentionally excludes task ids, paths, wake state,
# and control authority.
# 函数用途: 保留底部 Goal 状态行和展开详情需要的公开字段。
def _public_goal_rows(value: list[object] | tuple[object, ...]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for item in value[:16]:
        if not isinstance(item, Mapping):
            continue
        row = {
            str(key): item[key]
            for key in _PUBLIC_GOAL_FIELDS
            if key in item and not isinstance(item[key], dict | list | tuple | set)
        }
        if str(row.get("goal_id") or "").strip():
            rows.append(row)
    return rows


# LLM: Replay/test-injected main activity receives the same scalar whitelist as
# the live runtime so hidden output or nested payloads cannot enter rendering.
# 函数用途: 保留固定 main 行真正需要的公开字段。
def _public_main_activity(value: Mapping[str, object]) -> dict[str, object]:
    return {
        str(key): value[key]
        for key in _PUBLIC_MAIN_ACTIVITY_FIELDS
        if key in value and not isinstance(value[key], dict | list | tuple | set)
    }


_PUBLIC_SUBAGENT_FIELDS = frozenset(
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
        # 与 runtime 白名单同步：已被接替时的接替者 run_id 与处置。
        "replaced_by_run_id",
        "replaced_by_disposition",
        # 与 runtime 白名单同步：Gateway 算好的失败类型专属标签（宿主停机中断、额度不足等）。
        "failure_label",
    }
)


# LLM: The reducer repeats the runtime whitelist so replayed or test-injected
# events cannot smuggle paths, permissions, runtime activity, or nested tool
# output into a render block. Description is bounded display prose and only
# progress ids are accepted as a public list.
# 函数用途: 保留直属子代理面板的职责短标题、公开标量和 Todo 关联 ID。
def _public_subagent_rows(value: list[object] | tuple[object, ...]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for item in value[:64]:
        if not isinstance(item, Mapping):
            continue
        row = {
            str(key): item[key]
            for key in _PUBLIC_SUBAGENT_FIELDS
            if key in item
            and not isinstance(item[key], dict | list | tuple | set)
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
    return rows


# LLM: 工具终态文案只从 typed error_code/phase 和脱敏 output 选择；开始阶段的 command detail 不能掩盖拒绝或取消。
# 函数用途: 为完成、失败和用户拒绝生成明确的工具结果子行。
def _tool_terminal_detail(event: TuiEvent, active: TuiBlock) -> str:
    error_code = str(event.payload.get("error_code") or "").strip().upper()
    if error_code == "APPROVAL_REJECTED":
        return "用户拒绝了工具调用"
    if error_code == "CANCELLED" or event.phase == "interrupted":
        return "已中断"
    detail = str(
        event.payload.get("output")
        or event.payload.get("detail")
        or active.detail
    )
    failed = (
        event.phase == "failed"
        or event.kind == "tool_failed"
        or event.payload.get("ok") is False
        or bool(error_code)
    )
    return _tool_preview(
        event.payload.get("tool") or active.metadata.get("tool") or active.title,
        detail,
        event.payload,
        failed=failed,
    )


_MANAGEMENT_TOOL_LABELS = {
    "scripts": "脚本", "schedule": "计划任务",
}


def _preview_label(value: object, limit: int = 64) -> str:
    """JSON 解码后的名称不可重新引入转义控制符或多行终端指令。"""
    if not isinstance(value, str):
        return ""
    text = " ".join("".join(char for char in value if char.isprintable() or char.isspace()).split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _artifact_call_label(value: object) -> str:
    """只缩短显示用的 scoped call 引用；原事件与归档引用不变。"""
    if not isinstance(value, str) or len(value) > 512:
        return ""
    prefix, separator, call = value.strip().rpartition(":")
    if not separator or not re.fullmatch(r"[\w.:-]+", prefix) or not re.fullmatch(r"call_[\w-]+", call):
        return ""
    return f"已外置工具输出（{_preview_label(call, 32)}）"


def _tool_item_name(value: object) -> str:
    if isinstance(value, Mapping):
        descriptor = value.get("descriptor")
        if isinstance(descriptor, Mapping):
            name = _preview_label(descriptor.get("name"))
            if name:
                return name
        return next((name for key in ("name", "display_name", "title")
                     if (name := _preview_label(value.get(key)))), "")
    return _preview_label(value)


def _management_preview(tool: str, data: dict | list) -> str:
    label = _MANAGEMENT_TOOL_LABELS[tool]
    prefix, collection_key, items = "", tool, data if isinstance(data, list) else None
    if isinstance(data, dict):
        action = _preview_label(data.get("action"), 32)
        prefix = f"action={action} · " if action else ""
        message = _preview_label(data.get("error")) or _preview_label(data.get("message"))
        if message:
            return prefix + message
        collections = [(key, value) for key, value in data.items() if isinstance(value, list)]
        if collections:
            collection_key, items = next((row for row in collections if row[0] in (tool, "items", "jobs")), collections[0])
    if items is not None:
        known = collection_key in (tool, "items", "jobs")
        heading = f"共 {len(items)} 个{label}" if known else f"{_preview_label(collection_key)}：{len(items)} 项"
        names = [name for item in items[:3] if (name := _tool_item_name(item))]
        return prefix + heading + ("：" + "、".join(names) + ("…" if len(items) > 3 else "") if names else "")
    name = _tool_item_name(data)
    if not name and isinstance(data, dict):
        for index, value in enumerate(data.values()):
            if index >= 3:
                break
            if isinstance(value, dict) and (name := _tool_item_name(value)):
                break
    return prefix + (f"{label}：{name}" if name else f"{label}结构化结果")


def _failed_json_preview(data: dict) -> str:
    """从任意失败工具的结构化 JSON 提取可读错误信息、下一步提示与副作用状态。"""
    parts: list[str] = []
    message = (
        _preview_label(data.get("error"), 140)
        or _preview_label(data.get("message"), 140)
        or _preview_label(data.get("reason"), 140)
    )
    if message:
        parts.append(message)
    next_hint = _preview_label(data.get("next_action"), 120) or _preview_label(data.get("hint"), 120)
    if next_hint and next_hint not in (message or ""):
        parts.append(f"下一步：{next_hint}")
    outcome = str(data.get("effect_outcome") or "").strip().lower()
    if outcome == "not_started":
        parts.append("未产生副作用")
    elif outcome == "unknown":
        parts.append("执行结果未确认")
    return " · ".join(parts)


def _tool_preview(tool: object, text: str, payload: Mapping, *, failed: bool = False) -> str:
    """共用实时/历史预览；有界解析只影响显示，不从正文推导执行状态。"""
    if not isinstance(tool, str):
        return text
    if tool == "read_artifact":
        reference = _artifact_call_label(text or payload.get("artifact_ref"))
        if reference:
            return reference
    elif tool not in _MANAGEMENT_TOOL_LABELS and not failed:
        return text
    if not text[:64].lstrip().startswith(("{", "[", '"')):
        return text
    label = _MANAGEMENT_TOOL_LABELS.get(tool, "外置工具输出" if tool == "read_artifact" else tool)
    if len(text) > 16_384:
        return f"{label}（预览过长）"
    try:
        data = json.loads(text)
        if isinstance(data, str) and data.lstrip().startswith(("{", "[")):
            data = json.loads(data)
    except (ValueError, RecursionError):
        # 上游按字符截断的 JSON 不能冒充完整列表，更不能用正则猜数量。
        return text if (failed and tool not in _MANAGEMENT_TOOL_LABELS and tool != "read_artifact") else f"{label}（预览不完整）"
    if tool in _MANAGEMENT_TOOL_LABELS:
        return _management_preview(tool, data) if isinstance(data, (dict, list)) else text
    if tool != "read_artifact":
        if failed and isinstance(data, dict):
            summary = _failed_json_preview(data)
            return summary or text
        return text
    if not isinstance(data, dict) or not (reference := _artifact_call_label(data.get("artifact_ref"))):
        if failed and isinstance(data, dict):
            summary = _failed_json_preview(data)
            return summary or text
        return text
    parts = [reference]
    mode = _preview_label(data.get("read_mode") or data.get("mode"), 32)
    if mode:
        parts.append(mode)
    offset = data.get("content_offset", data.get("offset"))
    if type(offset) is int and offset >= 0:
        parts.append(f"偏移 {_preview_label(str(offset), 32)}")
    amount = data.get("content_chars")
    if type(amount) is int and amount >= 0:
        parts.append(f"{_preview_label(str(amount), 32)} 字符")
    message = _preview_label(data.get("error")) or _preview_label(data.get("message"))
    if message:
        parts.append(message)
    return " · ".join(parts)


# LLM: queue 排序只使用显式 priority 和 seq，文本内容不影响执行/显示顺序。
# 函数用途: 生成 now>next>later、同级 FIFO 的排序键。
def _queue_sort_key(item: TuiQueuedInput) -> tuple[int, int]:
    rank = {"now": 0, "next": 1, "later": 2}.get(item.priority, 1)
    return rank, item.seq


# LLM: terminal-only 恢复只认显式内容字段存在，不读取值的语义。
# 函数用途: 判断终态事件是否携带足以重建 block 的完整投影。
def _terminal_has_content(payload: dict[str, Any]) -> bool:
    return any(key in payload for key in ("text", "detail", "output", "title", "tool"))


# LLM: 数值合并只做非负整数校验，畸形值保留上一结构化事实。
# 函数用途: 安全读取 status 数值字段。
def _nonnegative_int(value: Any, default: int) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


# LLM: 输入身份在当前会话投影内去重；内容相同的不同消息仍独立显示，不从文字推断已消费。
# 函数用途: 识别同一插话的实时、检查点和重连副本，保留首次显示位置。
def _has_visible_input(model: TuiViewModelReducer, message_id: object) -> bool:
    return isinstance(message_id, str) and bool(message_id) and any(
        block.role == "user" and block.metadata.get("message_id") == message_id
        for block in model.stable_blocks
    )


__all__ = [
    "TERMINAL_BLOCK_PHASES",
    "TuiBlock",
    "TuiContextUsage",
    "TuiDiagnostic",
    "TuiPermissionOverlay",
    "TuiPendingSteer",
    "TuiQueuedInput",
    "TuiStateStore",
    "TuiStatus",
    "TuiViewModelReducer",
    "TuiViewSnapshot",
]
