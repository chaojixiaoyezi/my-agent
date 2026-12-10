"""Bounded public transcript events shared by background main and child turns."""

# LLM: This module owns the shared public event mapper and the main-agent volatile
# ring. Child callers may replace the event writer with their durable bounded JSONL;
# 主/子完整公开块先写canonical display记录，再投递；最终快照保留，展示不拥有生命周期或权限。
# 易失游标必须与当前 Agent 的 stream_id 配对，重建 Agent 后不能用旧进程序号跳过新事件。
# 模块用途: 统一主/子公开事件，保留调用摘要、原文引用和采集缺失标记；前台附精确宿主请求关联去重。

from __future__ import annotations

import copy
import json
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from typing import Any
from uuid import uuid4

from ..backends.reasoning_control import strip_empty_think_prefix
from ..gateway_parts import request_event_hub
from ..gateway_parts.stream_events import (
    committed_model_call_id,
    committed_model_events,
    workflow_step_event,
)
from . import display_archive
from .agent_tool_approval import AgentToolApprovalSinkMixin
from .background_history import BackgroundTurnHistory
from .background_im_progress import close_background_progress, make_background_progress
from .background_publication_gate import (
    WITHHELD_TEXT,
    PublicationGate,
    PublicationWrite,
    publication_gate_for,
)
from .channels import (
    project_host_paths_for_channel,
    project_user_reply,
    redact_host_absolute_paths,
    thread_channel,
)
from .compact_progress import normalize_conversation_compact_progress
from .display_archive import validate_display_archive_reference
from .display_checkpoint import DisplayCheckpointWriter
from .models import MessageLogEntry
from .tool_input_progress import ToolInputProgressSinkMixin

BACKGROUND_TRANSCRIPT_SCHEMA = "background_transcript_event.v1"
BACKGROUND_TRANSCRIPT_MAX_EVENTS = 1024
# 单Agent全部线程共用8MiB展示预算；单事件64KiB，canonical正文与终态不在此缓存中。
BACKGROUND_TRANSCRIPT_MAX_BYTES = 8 * 1024 * 1024
BACKGROUND_TRANSCRIPT_EVENT_MAX_BYTES = 64 * 1024
# 每次最多计量的节点数，不能为了判断展示大小而先展开整个对象。
BACKGROUND_TRANSCRIPT_PAYLOAD_MAX_NODES = 1024
# 展示数据逐层遍历的深度上限，避免深嵌套对象耗尽递归栈。
BACKGROUND_TRANSCRIPT_PAYLOAD_MAX_DEPTH = 32
# 后台转录最多跟踪 256 个线程：防止失控并发把事件环挤满。
BACKGROUND_TRANSCRIPT_MAX_THREADS_COUNT = 256
# 单条后台转录正文最多 12000 字符：截断后保留头部，避免单条超长撑爆存储。
BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS = 12_000
# 远端 TUI 每秒读取一次过程页；比这个频率更密的逐 token thinking 事件只会
# 挤满有界环并拖慢 reducer，合到短批次后仍能保持肉眼连续更新。
BACKGROUND_TRANSCRIPT_DELTA_FLUSH_SECONDS = 0.25
# 后台转录增量：累计 256 字符才刷一次，平衡远端 TUI 刷新频率与环形缓冲压力。
BACKGROUND_TRANSCRIPT_DELTA_FLUSH_CHARS = 256

_TRANSCRIPT_STATE_ATTR = "_conversation_background_transcript_projection"
_TRANSCRIPT_LOCK_ATTR = "_conversation_background_transcript_projection_lock"
_TRANSCRIPT_SEQ_ATTR = "_conversation_background_transcript_next_seq"
_TRANSCRIPT_STREAM_ATTR = "_conversation_background_transcript_stream_id"
_TRANSCRIPT_SETUP_LOCK = threading.Lock()
BACKGROUND_TRANSCRIPT_EVENT_KINDS = frozenset(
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
BACKGROUND_TRANSCRIPT_EVENT_PHASES = frozenset(
    {"started", "delta", "updated", "completed", "failed", "interrupted"}
)


def public_workflow_step_display(event: object) -> dict[str, object] | None:
    """复用步骤流白名单生成公开显示；不信任旁带text、工具输入或任意元数据。"""

    public = workflow_step_event(event)
    if not public:
        return None
    labels = {'pending': '待执行', 'running': '执行中', 'succeeded': '已成功',
              'failed': '已失败', 'skipped': '已跳过', 'paused_for_resume': '已暂停／待恢复'}
    return {'workflow_step': public,
            'text': f"工作流 {public['workflow_id']} · 步骤 {public['step_id']} · "
                f"{labels[public['status']]} · {public['duration_ms']}ms"}


_TOOL_PAYLOAD_FIELDS = frozenset(
    {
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
        "task_progress_items",
        "task_progress_generation_id",
        "task_progress_plan_revision",
    }
)
_CONTEXT_COMPACTION_FIELDS = frozenset(
    {
        "generation",
        "before_tokens",
        "after_tokens",
        "trigger_tokens",
        "dropped_pairs",
        "preserved_pairs",
    }
)


# LLM: 仅聚合宿主已解析的显示来源；不自行查找 owner/请求，也不参与任务或权限判断。
# 类用途: 把会话、任务、显示片及可选前台请求作为一组传给共享事件环，避免长参数表错位。
@dataclass(frozen=True)
class TranscriptSource:
    thread_id: str
    task_id: str
    request_id: str
    gateway_request_id: str = ""


# LLM: One thread state owns only a monotonic display cursor and a bounded ring.
# Clearing retained rows for a new task must not reset either sequence counter.
# 类用途: 保存一个会话当前任务的易失展示事件和连续游标。
@dataclass
class _ThreadTranscriptState:
    retained_bytes: int = 0
    sizes: deque[int] = field(default_factory=deque)
    task_id: str = ""
    next_seq: int = 0
    task_event_seq: int = 0
    truncated_through_seq: int = 0
    events: deque[dict[str, object]] = field(
        default_factory=lambda: deque(maxlen=BACKGROUND_TRANSCRIPT_MAX_EVENTS)
    )


# LLM: This helper owns only transport batching for one active thinking block; it never writes
# events or carries task/thread identity, so terminal recovery remains in BackgroundTranscriptSink.
# 类用途: 累积逐 token 思考碎片，并在首片、时间、换行或字符阈值到达时交出一批正文。
@dataclass
class _ThinkingDeltaBatcher:
    pending: str = ""
    emitted: bool = False
    last_flush_at: float = field(default_factory=lambda: time.monotonic())

    # LLM: Reset is called only when a new thinking block starts or its terminal full event lands.
    # 函数用途: 清空上一思考块的合批状态并重新开始计时。
    def reset(self) -> None:
        self.pending = ""
        self.emitted = False
        self.last_flush_at = time.monotonic()

    # LLM: Returned text preserves exact append order; an empty return means keep buffering and
    # must not be interpreted as a lifecycle or provider failure.
    # 函数用途: 追加一段思考碎片，并在达到刷新条件时返回整批文本。
    def append(self, content: str) -> str:
        self.pending += content
        now = time.monotonic()
        should_flush = (
            not self.emitted
            or len(self.pending) >= BACKGROUND_TRANSCRIPT_DELTA_FLUSH_CHARS
            or "\n" in self.pending
            or now - self.last_flush_at >= BACKGROUND_TRANSCRIPT_DELTA_FLUSH_SECONDS
        )
        if not should_flush:
            return ""
        batch = self.pending
        self.pending = ""
        self.emitted = True
        self.last_flush_at = now
        return batch


# LLM: 重试通知文案只按结构化字段选择：params.final 为真时用 request_errors 已登记的收口用户文案，
#   否则显示等待秒数；关键字参数让调用点自说明；函数内延迟 import，避免 conversation 与 gateway_parts
#   的模块级循环。
# 函数用途: 生成后台正文里一条模型重试提示的文本。
def _retry_notice_text(*, attempt: int, total: int, delay_seconds: float, params: dict | None) -> str:
    if isinstance(params, dict) and params.get("final") is True:
        from ..gateway_parts.request_errors import gateway_client_error_message

        return gateway_client_error_message(params.get("error_code"))
    return (
        f"模型重连 {max(1, int(attempt))}/{max(1, int(total))}，"
        f"等待 {max(0.0, float(delay_seconds)):.1f}s"
    )


# LLM: 主/子后台回调复用前台公开 block 词表与唯一审批桥；展示事件不修改业务生命周期，审批独立核对原调用身份。
# 类用途: 持久化后台思考、工具结果和 diff，并把主/子具体工具审批接到同一用户队列。
class BackgroundTranscriptSink(AgentToolApprovalSinkMixin, ToolInputProgressSinkMixin):
    # LLM: Construction allocates one display-only turn identity; canonical task
    # and thread ids are inputs, while the generated request id is not authority.
    # 函数用途: 为一片过程绑定逐块持久化及最终快照；前台请求号仅显示去重，child传输writer保持原合同。
    def __init__(
        self,
        agent: object,
        *,
        thread_id: str,
        task_id: str,
        request_id: str = "",
        event_writer: object | None = None,
        gateway_request_id: str = "",
        publication_gate: PublicationGate | None = None,
        child_commentary_writer: Callable[..., MessageLogEntry] | None = None,
    ) -> None:
        self.agent = agent
        self.thread_id = str(thread_id or "").strip()
        self.conversation_thread_id = self.thread_id
        self.channel = thread_channel(
            getattr(agent, "conversation_store", None), self.thread_id
        )
        self.task_id = str(task_id or "").strip()
        self.gateway_request_id = gateway_request_id
        self._event_writer = event_writer if callable(event_writer) else None
        self._child_commentary_writer = child_commentary_writer
        self._checkpoint_writer = DisplayCheckpointWriter(agent)
        self.request_id = str(request_id or "").strip() or begin_background_transcript_turn(
            agent,
            thread_id=self.thread_id,
            task_id=self.task_id,
        )
        self.publication_gate = publication_gate or publication_gate_for(self.request_id or uuid4().hex)
        if publication_gate is None:
            self.publication_gate.resolve("verified")
        self._im_progress = (make_background_progress(agent, self.task_id)
                             if self.publication_gate.decision == "verified" else None)
        self._waiting_for_publication = self.publication_gate.decision == "pending"
        self._publication_finished = False
        self._published_withhold = False
        self._publication_redactions = ()
        self._saw_tool_display = False
        self._tool_archive_refs: dict[str, dict] = {}
        self._display_history = (
            BackgroundTurnHistory(self.thread_id, self.task_id, self.request_id)
            if event_writer is None else None
        )
        self._turn_redaction: object | None = None
        self._credential_stream_filter: object | None = None
        self._thinking_filter_pending = False
        self._assistant_index = 0
        self._thinking_index = 0
        self._thinking_block_id = ""
        self._thinking_text = ""
        self._thinking_active = False
        self._late_thinking_completion_expected = False
        self._thinking_truncated = False
        self._thinking_started_at = 0.0
        self._closed_thinking_block_id = ""
        self._thinking_delta_batcher = _ThinkingDeltaBatcher()
        self._model_text = ""
        self._committed_commentary: list[str] = []
        self._commentary_lock = threading.Lock()
        self._committed_model_calls: OrderedDict[str, None] = OrderedDict()
        self._commentary_seen: OrderedDict[str, None] = OrderedDict()
        self._commentary_input_generation = 0
        self._commentary_index = 0
        self._terminal_model_call = ""
        self._published_model_final = ""
        self._tool_blocks: set[str] = set()
        self._workflow_sequences: dict[str, int] = {}
        self._workflow_progress_lock = threading.Lock()
        self._workflow_progress_closed = False
        self._tool_attempt = 0
        self._retry_index = 0
        self._active_input_index = 0

    def bind_credential_redaction(self, turn_redaction: object) -> None:
        """幂等绑定当前回合凭据脱敏器，并为增量思考块维护持久跨块流过滤器。"""
        if turn_redaction is None or self._turn_redaction is turn_redaction:
            return
        if self._credential_stream_filter is not None and callable(
            getattr(self._credential_stream_filter, "discard", None)
        ):
            self._credential_stream_filter.discard()
        self._thinking_filter_pending = False
        self._turn_redaction = turn_redaction
        new_filter = getattr(turn_redaction, "new_stream_filter", None)
        self._credential_stream_filter = new_filter() if callable(new_filter) else None

    def _redaction_active(self) -> bool:
        turn_red = self._turn_redaction
        return turn_red is not None and bool(getattr(turn_red, "active", True))

    def _scrub_text(self, value: object) -> str:
        text = str(value or "")
        if self._publication_redactions:
            for projection in self._publication_redactions:
                text = projection.redact(text)
            return text
        if self._redaction_active():
            public_text = getattr(self._turn_redaction, "public_text", None)
            if callable(public_text):
                return str(public_text(text))
        return text

    def _flush_thinking_stream_tail(self, *, force_delta: bool = False) -> None:
        if not self._thinking_filter_pending or self._credential_stream_filter is None:
            return
        self._thinking_filter_pending = False
        tail = _feed_credential_stream_filter(self._credential_stream_filter, "", final=True)
        discard_fn = getattr(self._credential_stream_filter, "discard", None)
        if callable(discard_fn):
            discard_fn()
        content = ""
        if tail:
            remaining = BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS - len(self._thinking_text)
            if remaining <= 0:
                self._thinking_truncated = True
            else:
                raw = redact_host_absolute_paths(tail)
                content = raw[:remaining]
                if content:
                    self._ensure_thinking_started()
                    self._thinking_truncated = self._thinking_truncated or len(raw) > remaining
                    self._thinking_text += content
        if force_delta:
            batch = self._thinking_delta_batcher.pending + content
            self._thinking_delta_batcher.reset()
        elif content:
            batch = self._thinking_delta_batcher.append(content)
        else:
            batch = ""
        if batch and self._thinking_active:
            self._event(
                "thinking_delta",
                "delta",
                self._thinking_block_id,
                {"text": batch},
            )

    # LLM: 插话令旧候选失效，但公开片段需在显示账本封口；不得写入正式 assistant 历史。
    # client ids 仅用于关联，正式投递与消费仍以 ConversationStore 的结构化记录为准。
    # 函数用途: 插话开始前保留已展示的旧候选片段，仅写显示检查点，不把候选升级为模型正式回复。
    def begin_active_turn_input(self, client_message_ids: tuple[str, ...]) -> None:
        _freeze_input_boundary_candidate(self)
        self._model_text = ""
        if client_message_ids:
            self._commentary_input_generation += 1

    # LLM: Provider acceptance is the only edge that may publish consumption.
    # The durable child transcript carries opaque ids plus bounded display text:
    # the sending TUI promotes its pending row by id, while a later client can
    # reconstruct the same committed user row without reading private mailboxes.
    # 函数用途: 模型真正收到子代理插话后发布可重放的消费回执，供当前或重连详情页显示。
    def complete_active_turn_input(
        self,
        client_message_ids: tuple[str, ...],
        *,
        client_messages: tuple[tuple[str, str], ...] = (),
    ) -> None:
        _emit_active_input_consumed(self, client_message_ids, client_messages=client_messages)

    # LLM: 已提交比已消费弱一档:它只证明这批插话进入了这一次提供方调用的 prompt,不证明模型
    # 处理过,也不结算任何回复欠账。子代理详情页据此提前显示用户行,同时保留"未获确认"事实。
    # 函数用途: 子代理插话进入提供方调用时发布可重放的"已提交"回执(不等于已消费)。
    def submit_active_turn_input(
        self,
        client_message_ids: tuple[str, ...],
        *,
        provider_call_id: str = "",
        client_messages: tuple[tuple[str, str], ...] = (),
    ) -> None:
        _emit_active_input_submitted(
            self, client_message_ids, provider_call_id=provider_call_id, client_messages=client_messages
        )

    # LLM: Candidate answer deltas stay private until a subsequent tool start proves that
    # segment was commentary. Provider output bounds already cap this text, so no second 12K
    # clipping layer may silently remove a detailed report from durable history.
    # 函数用途: 暂存模型过程文字，等待真实工具边界后再显示。
    def write_model(self, text: str) -> None:
        value = str(text or "")
        if not value:
            return
        if self.publication_gate.decision == "pending":
            if sys.getsizeof(self._model_text) + sys.getsizeof(value) > self.publication_gate.pending_record_budget():
                self.publication_gate.mark_overflow()
                self._model_text = ""
                return
        self._model_text += value

    # LLM: 仅已验同次response提交；复用原正文净化和显示环，call身份幂等，不由文本相等去重或向IM直发。
    # 函数用途: 为后台与子代理补齐非流式过程正文，并用终态全文替换候选。
    def commit_model_response(self, payload: dict) -> None:
        _commit_model_response(self, payload)

    # LLM: Provider thinking deltas are explicit public thinking, not hidden
    # reasoning. Each accepted piece is host-path-redacted and bounded before it
    # enters the ring; a later full event replaces it at terminal freeze.
    # 函数用途: 实时追加后台主代理的显式思考增量。
    def write_thinking_delta(self, text: str) -> bool:
        remaining = BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS - len(self._thinking_text)
        if remaining <= 0:
            self._thinking_truncated = True
            return False
        incoming = str(text or "")
        if not incoming:
            return False
        if self._credential_stream_filter is not None and self._redaction_active():
            self._thinking_filter_pending = True
            incoming = _feed_credential_stream_filter(self._credential_stream_filter, incoming, final=False)
            if not incoming:
                return False
        raw = redact_host_absolute_paths(incoming)
        content = raw[:remaining]
        if not content:
            return False
        self._ensure_thinking_started()
        self._thinking_truncated = self._thinking_truncated or len(raw) > remaining
        self._thinking_text += content
        batch = self._thinking_delta_batcher.append(content)
        if batch:
            self._event(
                "thinking_delta",
                "delta",
                self._thinking_block_id,
                {"text": batch},
            )
        return True

    # LLM: 全文终态冻结当前块；显式ref沿用，history_incomplete禁止把已裁预览再次归档冒充全文。
    # 函数用途: 用完整思考和耗时收口，忽略上一边界后、下一思考前补发的旧全文。
    def write_thinking(self, text: str, *, duration_seconds: float = 0.0,
                       display_archive_ref: dict | None = None,
                       history_incomplete: bool = False) -> bool:
        self._flush_thinking_stream_tail()
        safe_text = self._scrub_text(text)
        if not self._thinking_active and self._late_thinking_completion_expected:
            self._late_thinking_completion_expected = False
            full = public_background_transcript_text(safe_text, limit=0, channel=self.channel)
            extra = {"display_archive_ref": display_archive_ref} if display_archive_ref else {}
            if (display_archive_ref or not history_incomplete and len(full) > BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS) and self._closed_thinking_block_id:
                self._complete_thinking_event(self._closed_thinking_block_id, {
                    "text": public_background_transcript_text(safe_text, channel=self.channel), **extra,
                }, full if not display_archive_ref else "", late=True)
            return False
        full_content = public_background_transcript_text(safe_text, limit=0, channel=self.channel)
        content = public_background_transcript_text(safe_text, channel=self.channel)
        if not content and not self._thinking_active:
            return False
        self._ensure_thinking_started()
        if content:
            self._thinking_text = content
        self._complete_thinking_event(
            self._thinking_block_id,
            {
                "text": self._thinking_text,
                "duration_seconds": max(0.0, float(duration_seconds or 0.0)),
                **({"history_incomplete": True} if history_incomplete
                   else {"display_archive_ref": display_archive_ref} if display_archive_ref
                   else {}),
            },
            full_content if not display_archive_ref and not history_incomplete else "",
        )
        self._thinking_active = False
        self._thinking_block_id = ""
        self._thinking_text = ""
        self._thinking_truncated = False
        self._thinking_delta_batcher.reset()
        return True

    def _complete_thinking_event(self, block_id: str, payload: dict, archive_text: str, *, late: bool = False) -> None:
        if len(archive_text) > BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS:
            if self.publication_gate.decision == "pending":
                self._event("thinking_completed", "completed", block_id, payload, thinking_archive=archive_text)
                return
            archived = _thinking_archive_payload(self, archive_text)
            if late and not archived.get("display_archive_ref"):
                return
            payload = {**payload, **archived}
        # 前台 sink 在原调用上合并恢复标记，仅后台待决事件携带私有归档正文。
        self._event("thinking_completed", "completed", block_id, payload)

    # LLM: 仅转发 _structured_tool_progress 的白名单；公共 detail 在实时/终态中同源保留，标题由显示 metadata 统一投影。
    # 函数用途: 工具开始先关闭前一思考，再发布主/子卡片；避免缺失全文终态导致跨轮追加。
    def write_progress(
        self,
        progress: Mapping[str, object],
        _legacy_text: str = "",
    ) -> None:
        public = {
            key: copy.deepcopy(progress[key])
            for key in _TOOL_PAYLOAD_FIELDS
            if key in progress
        }
        if self._redaction_active():
            public = _scrub_turn_payload(self._turn_redaction, public)
        block_id = self._tool_block_id(progress)
        self._saw_tool_display = True
        self.publication_gate.write("activity", PublicationWrite(
            {"tool": public.get("tool"), "phase": progress.get("phase")}, self._publish_tool_activity,
        ))
        phase = str(progress.get("phase") or "updated").strip().lower()
        if phase == "started":
            self._close_thinking_boundary()
            self._flush_model_commentary()
        if block_id not in self._tool_blocks:
            self._tool_blocks.add(block_id)
            self._event("tool_started", "started", block_id, public)
        terminal_kind, terminal_phase = _tool_terminal(phase, progress)
        if terminal_kind:
            self._event(terminal_kind, terminal_phase, block_id, public)
        elif phase != "started":
            self._event("tool_progress", "updated", block_id, public)

    def write_workflow_step_progress(self, event: dict[str, object]) -> bool:
        """将步骤白名单写入原显示检查点，短步骤结束和重连后仍可读。"""
        payload = public_workflow_step_display(event)
        if payload is None:
            return False
        public = payload['workflow_step']
        with self._workflow_progress_lock:
            if self._workflow_progress_closed:
                return False
            run_id, seq = public['workflow_run_id'], public['seq']
            if seq <= self._workflow_sequences.get(run_id, -1):
                return False
            if len(self._workflow_sequences) >= 64 and run_id not in self._workflow_sequences:
                return False
            self._workflow_sequences[run_id] = seq
            # completed是这条显示记录已收齐，不是把pending/running步骤签成业务成功。
            self._event('system_message', 'completed',
                f"{self.request_id}:workflow:{run_id}:{public['step_id']}:{seq}", payload)
        return True

    # LLM: Retry display contains typed counters only and first clears any
    # incomplete provider-parameter row. Raw exception, endpoint, credential,
    # and provider response never enter this public event. params 是可选收口参数包
    # （{"final": True, "error_code": ...}），文案选择在 _retry_notice_text 里，按字段不按文案。
    # 函数用途: 追加一条灰色模型重连提示；到上限时追加收口提示。
    def write_provider_retry(
        self,
        *,
        attempt: int,
        total: int,
        delay_seconds: float,
        params: dict | None = None,
    ) -> None:
        self._clear_tool_input_progress()
        self._retry_index += 1
        self._event(
            "system_message",
            "completed",
            f"{self.request_id}:retry:{self._retry_index}",
            {
                "text": _retry_notice_text(attempt=attempt, total=total, delay_seconds=delay_seconds, params=params),
                "severity": "info",
            },
        )

    # LLM: Native IR compaction exposes numeric counters only and remains
    # separate from the durable conversation compact generation.
    # 函数用途: 在后台正文留下真实工具上下文裁剪记录。
    def write_context_compaction(self, value: Mapping[str, object]) -> bool:
        if value.get("schema") != "model_visible_context_compaction.v1":
            return False
        payload = {
            key: _nonnegative_int(value.get(key))
            for key in _CONTEXT_COMPACTION_FIELDS
        }
        generation = payload["generation"]
        if generation <= 0:
            return False
        self._event(
            "context_window_compacted",
            "completed",
            f"{self.request_id}:context-window:{generation}",
            payload,
        )
        return True

    # LLM: Durable Compact display consumes only its frozen safe schema. The operation id and
    # phase select one block, so an ineffective live candidate cannot hide a transcript fallback.
    # 函数用途: 原位发布后台会话 Compact 的开始、进度、完成、候选放弃或失败阶段。
    def write_conversation_compact_progress(self, value: Mapping[str, object]) -> bool:
        public = normalize_conversation_compact_progress(value)
        if not public:
            return False
        payload = {key: item for key, item in public.items() if key != "schema"}
        phase = str(payload["phase"])
        kind, event_phase = {
            "started": ("conversation_compaction_started", "started"),
            "progress": ("conversation_compaction_progress", "updated"),
            "completed": ("conversation_compaction_completed", "completed"),
            "superseded": ("conversation_compaction_superseded", "interrupted"),
            "failed": ("conversation_compaction_failed", "failed"),
        }[phase]
        self._event(
            kind,
            event_phase,
            f"{self.request_id}:conversation-compact:{payload['operation_id']}",
            payload,
        )
        return True

    # LLM: Finish freezes an incomplete explicit thinking block and clears
    # transient provider rows. Main background turns keep their durable notice
    # as the sole final projection; task-local child turns explicitly publish
    # their canonical interim/final text because no root notice owns that view.
    # typed end_reason 只生成技术提示，不能驱动 retry 或修改 task；正文为空也必须能解释长度限制。
    # 函数用途: 收口展示流；子代理可发布本轮正文及截断说明，主代理仍由 canonical final 投影避免重复。
    def finish(
        self,
        *,
        final_text: str = "",
        publish_final: bool = False,
        end_reason: str = "",
    ) -> None:
        with self._workflow_progress_lock:
            self._workflow_progress_closed = True
        close_background_progress(self._im_progress)
        self._clear_tool_input_progress()
        self._flush_thinking_stream_tail(force_delta=True)
        if self._thinking_active:
            self.write_thinking(self._thinking_text, history_incomplete=self._thinking_truncated)
        self._model_text = ""
        if publish_final:
            self._publish_final_response(final_text)
            from ..turn_end import turn_end_notice

            if notice := turn_end_notice(end_reason):
                self._event(
                    "system_message", "failed", f"{self.request_id}:turn-end", {"text": notice},
                )
        self._publication_finished = True
        if self._display_history is not None:
            self.publication_gate.write("history", PublicationWrite(
                (time.monotonic(), time.time()), self._finish_display_history,
            ))

    def _publish_tool_activity(self, progress) -> None:
        from .background_im_progress import update_background_progress

        safe = {**progress, "tool": self._scrub_text(progress.get("tool"))}
        update_background_progress(self._im_progress, safe)

    def _finish_display_history(self, times) -> None:
        self._display_history.finish(finished_monotonic=times[0], completed_at=times[1])

    def abandon_publication(self) -> None:
        if self.publication_gate.decision == "pending":
            self.publication_gate.resolve("withheld")

    def resolve_publication(self, decision, *, redactions=()) -> None:
        gate = self.publication_gate
        if gate.decision == "pending":
            self._publication_redactions = redactions
        # 重试沿首次决定选中的同一投影续写未应用条目；投影只在队列全部应用后释放。
        try:
            gate.resolve(decision)
        finally:
            if gate.settled:
                self._publication_redactions = ()
        if self.publication_gate.decision != "withheld" or self._published_withhold:
            return
        self._published_withhold = True
        payload: dict[str, object] = {"text": WITHHELD_TEXT, "publication_decision": "withheld"}
        try:
            payload["display_archive_ref"] = self._archive_rows(
                ({"kind": "withheld", "text": WITHHELD_TEXT},), withhold_record=True,
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            payload["history_incomplete"] = True
        self._event("system_message", "completed", f"{self.request_id}:publication", payload, withhold_record=True)
        if self._display_history is not None:
            self.publication_gate.write("history", PublicationWrite(
                (time.monotonic(), time.time()), self._finish_display_history, withhold_record=True,
            ))

    # LLM: 只返回显示副本；runtime 必须随同 canonical final 提交，不能用于模型上下文或机器状态。
    # 函数用途: 取得不受临时环裁剪影响的完整工作片展示。
    def display_history_snapshot(self) -> dict:
        if self._display_history is None:
            return {}
        snapshot = self._display_history.snapshot()
        if self.publication_gate.decision == "pending":
            snapshot["complete"] = self._publication_finished
            return snapshot
        if self._published_withhold or not self._redaction_active():
            return snapshot
        events = snapshot.get("events")
        if isinstance(events, list):
            snapshot["events"] = [
                {**item, "payload": _scrub_turn_payload(self._turn_redaction, item["payload"])}
                if isinstance(item, dict) and isinstance(item.get("payload"), Mapping)
                else item
                for item in events
            ]
        return snapshot

    # LLM: 同一工作片 Compact 重调 agent.run 时轮号会重置，宿主 attempt 序号必须进入工具块身份。
    # 函数用途: 切换模型批次时关闭旧思考，防止压缩后同号工具或新思考覆盖旧显示。
    def begin_model_attempt(self, attempt: int) -> None:
        self._close_thinking_boundary()
        self._tool_attempt = max(0, int(attempt))

    # LLM: 仅真实工具/attempt边界调用；不根据文本推断是否结束，不触碰模型输入。
    # 函数用途: 冻结尚未收到终态的思考，让下一次delta创建新块并保留真实事件顺序。
    def _close_thinking_boundary(self) -> None:
        self._flush_thinking_stream_tail(force_delta=True)
        if self._thinking_active:
            self._closed_thinking_block_id = self._thinking_block_id
            self.write_thinking(self._thinking_text, history_incomplete=self._thinking_truncated,
                                duration_seconds=max(0.0, time.time() - self._thinking_started_at))
            self._late_thinking_completion_expected = True

    # 已在工具边界写入子代理历史的消息通过原消息 ID 回放，不再随终答提交。
    def assistant_commentary_messages(self) -> tuple[str, ...]:
        if self._waiting_for_publication and self.publication_gate.decision != "verified":
            return ()
        if not self._redaction_active():
            return tuple(self._committed_commentary)
        return tuple(self._scrub_text(item) for item in self._committed_commentary)

    # LLM: Failure follows the same display cleanup as finish. Runtime exception
    # classification and recovery remain in the background scheduler.
    # 函数用途: 后台轮失败时关闭临时思考并丢弃未确认的候选回复。
    def fail(self) -> None:
        self.finish()

    # LLM: Thinking identity increments once per provider model call and carries
    # started_at solely for elapsed-time rendering.
    # 函数用途: 在第一段显式思考到达时创建活动思考块。
    def _ensure_thinking_started(self) -> None:
        if self._thinking_active:
            return
        self._late_thinking_completion_expected = False
        self._thinking_truncated = False
        self._thinking_index += 1
        self._thinking_block_id = f"{self.request_id}:thinking:{self._thinking_index}"
        self._thinking_active = True
        self._thinking_delta_batcher.reset()
        self._thinking_started_at = time.time()
        self._event(
            "thinking_started",
            "started",
            self._thinking_block_id,
            {"started_at": self._thinking_started_at},
        )

    # LLM: Only a real tool-start boundary promotes tentative model text to a
    # complete gray process block; this mirrors Gateway rich commentary and avoids final duplication.
    # 函数用途: 把工具调用前的模型说明冻结成完整灰色过程消息并登记为正式 commentary。
    def _flush_model_commentary(self, *, canonical_message_id: str = "", publication_id: str = "",
                                committed_text: str | None = None) -> None:
        if committed_text is None:
            with self._commentary_lock:
                committed_text, self._model_text = self._model_text, ""
        content = public_background_transcript_text(
            strip_empty_think_prefix(self._scrub_text(committed_text)), limit=0, channel=self.channel
        )
        if not content or self.publication_closed:
            return
        if self._child_commentary_writer is not None:
            # 有封存调用身份时按独立来源发布。无调用身份的旧工具边界仅在本片和本次输入内折叠同文。
            identity = (f"canonical:{canonical_message_id}" if canonical_message_id else
                        publication_id or self._legacy_commentary_id(content))
            with self._commentary_lock:
                if not _claim_publication(self._commentary_seen, identity):
                    return
            try:
                if canonical_message_id:
                    self._emit_commentary(content, canonical_message_id)
                else:
                    self.publication_gate.write("history", PublicationWrite(
                        (identity, content), self._publish_child_commentary,
                    ))
            except BaseException:
                with self._commentary_lock:
                    self._commentary_seen.pop(identity, None)
                raise
            return
        if not canonical_message_id:
            self.publication_gate.write("history", PublicationWrite(content, self._record_commentary))
        self._emit_commentary(content, canonical_message_id)

    def _legacy_commentary_id(self, content: str) -> str:
        digest = sha256(content.encode("utf-8")).hexdigest()
        return f"legacy:{self._tool_attempt}:{self._commentary_input_generation}:{digest}"

    def _publish_child_commentary(self, record) -> None:
        identity, content = record
        with self._commentary_lock:
            self._commentary_index += 1
            index = self._commentary_index
        row = self._child_commentary_writer(index=index,
            text=self._scrub_text(content), publication_id=identity)
        self._emit_commentary(row.content, row.message_id)

    def _emit_commentary(self, content: str, canonical_message_id: str) -> None:
        with self._commentary_lock:
            self._assistant_index += 1
            block_key = canonical_message_id or self._assistant_index
        self._event(
            "assistant_completed",
            "completed",
            f"{self.request_id}:assistant:{block_key}",
            {
                "text": content,
                "process": True,
                **({"canonical_message_id": canonical_message_id} if canonical_message_id else {}),
            },
        )

    # LLM: canonical结果仍是终答权威；typed提交按原call身份去重，不因不同消息同文吞final；旧无来源路径保持原展示合同。
    # 函数用途: 将子代理正式回复追加到详情页，已提交调用不重复发布，过程说明不替代不同终答。
    def _record_commentary(self, text) -> None:
        self._committed_commentary.append(self._scrub_text(text))

    def _publish_final_response(self, text: str) -> None:
        _publish_committed_final(self, text)

    # LLM: 工具身份来自本工作片的 attempt/round/call_index；不同执行批次同号工具不能合并。
    # 函数用途: 生成后台工具卡片稳定编号，正文或输出不能参与判重。
    def _tool_block_id(self, progress: Mapping[str, object]) -> str:
        return (
            f"{self.request_id}:"
            + (f"attempt:{self._tool_attempt}:" if self._tool_attempt else "")
            + f"tool:{_nonnegative_int(progress.get('round'))}:"
            f"{_nonnegative_int(progress.get('call_index'))}"
        )

    # LLM: 每次追加通过明确检查点字段保留 sink 的 canonical thread/task/request；不能替换成其他 run。
    # 函数用途: 先逐块写入canonical历史再发增量；保存故障告警但不终止任务，child传输签名保持不变。
    def _event(
        self,
        kind: str,
        phase: str,
        block_id: str,
        payload: Mapping[str, object],
        *,
        thinking_archive: str = "",
        withhold_record: bool = False,
        live: bool = True,
    ) -> None:
        if self.publication_closed and not withhold_record:
            return
        # 大段思考随事件持有，只有发布决定确定后才创建归档及引用。
        if len(thinking_archive) <= BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS:
            thinking_archive = ""
        record = (kind, phase, block_id, payload, thinking_archive, withhold_record, live)
        self.publication_gate.write("history", PublicationWrite(record, self._write_event, withhold_record))

    def _archive_rows(self, rows, *, withhold_record: bool = False):

        return self.publication_gate.publish("archive", PublicationWrite(
            rows, lambda value: display_archive.archive_display_rows(self.agent, thread_id=self.thread_id, rows=value),
            withhold_record,
        ))

    @property
    def publication_closed(self) -> bool:
        return self._waiting_for_publication and self._publication_finished and self.publication_gate.decision != "pending"

    def archive_tool_rows(self, rows) -> dict:
        if self.publication_closed:
            return {}
        if self.publication_gate.decision != "pending":
            return self._archive_rows(rows) or {}
        token = uuid4().hex
        packed = []
        remaining = self.publication_gate.pending_record_budget()
        for row in rows:
            line = json.dumps(row, ensure_ascii=False)
            remaining -= sys.getsizeof(line)
            if remaining < 0:
                self.publication_gate.mark_overflow()
                return {}
            packed.append(line)
        self.publication_gate.write("archive", PublicationWrite((token, "\n".join(packed)), self._flush_tool_archive))
        return {"schema": "display_archive_pending.v1", "publication_token": token}

    def _flush_tool_archive(self, data) -> None:
        token, lines = data
        try:
            rows = (json.loads(line) for line in lines.split("\n") if line)
            self._tool_archive_refs[token] = self._archive_rows(
                ({**row, "text": self._scrub_text(row["text"])} for row in rows),
            )
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            self._tool_archive_refs[token] = {
                "schema": "display_archive_error.v1", "error_code": "DISPLAY_ARCHIVE_WRITE_FAILED",
            }

    def project_publication_payload(self, payload: Mapping[str, object]) -> dict:
        if self._publication_redactions:
            from ..tooling.host_output_redaction import _clean_public_structure

            for projection in self._publication_redactions:
                payload = _clean_public_structure(payload, projection.snapshot.secret_values)
            return payload
        if self._redaction_active():
            return _scrub_turn_payload(self._turn_redaction, payload)
        return payload

    def _write_event(self, record) -> None:
        kind, phase, block_id, payload, thinking_archive, withhold_record, live = record
        if not withhold_record:
            payload = self.project_publication_payload(payload)
        pending_ref = payload.get("display_archive_ref")
        if isinstance(pending_ref, dict) and pending_ref.get("schema") == "display_archive_pending.v1":
            token = pending_ref.get("publication_token")
            reference = self._tool_archive_refs.get(token) if isinstance(token, str) else None
            payload = {key: value for key, value in payload.items() if key != "display_archive_ref"}
            payload = ({**payload, "display_archive_ref": reference} if reference
                       else {**payload, "history_incomplete": True})
        text = payload.get("text")
        if thinking_archive or (kind == "assistant_completed" and type(text) is str
                                and sys.getsizeof(text) > BACKGROUND_TRANSCRIPT_EVENT_MAX_BYTES // 4):
            try:
                if thinking_archive:
                    rows = ({"kind": "thinking", "text": row}
                            for row in self._scrub_text(thinking_archive).split("\n"))
                else:
                    rows = ({"kind": "text", "text": text},)
                payload = {**payload, "display_archive_ref": self._archive_rows(rows)}
            except Exception:  # noqa: BLE001 - 保留公开预览及明确缺口。
                payload = {**payload, "history_incomplete": True}
        if self._display_history is not None:
            self._display_history.record(kind, phase, block_id, payload)
        failed = self.publication_gate.publish("checkpoint", PublicationWrite({
            "thread_id": self.thread_id, "task_id": self.task_id, "request_id": self.request_id,
            "gateway_request_id": self.gateway_request_id, "kind": kind, "phase": phase,
            "block_id": block_id, "payload": payload,
        }, self._checkpoint_writer.record, withhold_record))
        if not live:
            return
        self.publication_gate.write("activity", PublicationWrite(
            {"kind": kind, "phase": phase, "block_id": block_id, "payload": payload},
            self._publish_event, withhold_record,
        ))
        if failed:
            self.publication_gate.write("activity", PublicationWrite(
                {"kind": "system_message", "phase": "failed", "block_id": f"{self.request_id}:history-write-failed",
                 "payload": {"text": "历史记录暂时保存失败；当前任务继续运行，恢复历史可能不完整。"}},
                self._publish_event, withhold_record,
            ))

    def _publish_event(self, event) -> None:
        try:
            if self._event_writer is None:
                append_background_transcript_event(
                    self.agent, source=TranscriptSource(self.thread_id, self.task_id, self.request_id, self.gateway_request_id),
                    **event,
                )
            else:
                self._event_writer(self.agent, thread_id=self.thread_id, task_id=self.task_id, request_id=self.request_id, **event)
        except (OSError, RuntimeError, TypeError, ValueError):
            return


# LLM: Client ids are opaque correlation values; normalization removes only
# blanks and repeats while preserving provider-injection order.
# 函数用途: 清理子代理消费回执里的消息 ID，不改变原排队顺序。
def _normalized_active_input_ids(value: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(
        dict.fromkeys(
            item
            for raw in tuple(value or ())
            if (item := str(raw or "").strip())
        )
    )


def _active_input_event_messages(
    sink: BackgroundTranscriptSink,
    message_ids: tuple[str, ...],
    client_messages: tuple[tuple[str, str], ...],
) -> list[dict[str, object]]:
    accepted = set(message_ids)
    return [
        {
            "message_id": message_id,
            "text": text[:BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS],
            "truncated": len(text) > BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS,
        }
        for raw_id, raw_text in tuple(client_messages or ())
        if (message_id := str(raw_id or "").strip()) in accepted
        and (text := sink._scrub_text(raw_text))
    ]


# LLM: This small display-only helper keeps BackgroundTranscriptSink below the
# class-size guard. Text is bounded before entering the public ring; full content
# remains canonical in ConversationStore and provider history.
# 函数用途: 为一批已被模型消费的子代理消息写可重放且有界的唯一展示回执。
def _emit_active_input_consumed(
    sink: BackgroundTranscriptSink,
    client_message_ids: tuple[str, ...],
    *,
    client_messages: tuple[tuple[str, str], ...] = (),
) -> None:
    message_ids = _normalized_active_input_ids(client_message_ids)
    if not message_ids:
        return
    messages = _active_input_event_messages(sink, message_ids, client_messages)
    sink._active_input_index += 1
    sink._event(
        "active_turn_input_consumed",
        "completed",
        f"{sink.request_id}:active-input:{sink._active_input_index}",
        {
            "client_message_ids": list(message_ids),
            **({"messages": messages} if messages else {}),
        },
    )


# LLM: 已提交回执与已消费回执共用同一批身份(channel_message_id),但用**不同的 kind 和块 ID 序号**
# 发布,因此重连客户端能把两者分别重放:先按已提交显示用户行,再按已消费收起"未确认"标记。
# 函数用途: 为一批刚进入提供方调用的子代理消息写可重放且有界的"已提交"展示回执。
def _emit_active_input_submitted(
    sink: BackgroundTranscriptSink,
    client_message_ids: tuple[str, ...],
    *,
    provider_call_id: str = "",
    client_messages: tuple[tuple[str, str], ...] = (),
) -> None:
    message_ids = _normalized_active_input_ids(client_message_ids)
    if not message_ids:
        return
    _record_active_input_display(sink, message_ids, client_messages)
    messages = _active_input_event_messages(sink, message_ids, client_messages)
    sink._active_input_index += 1
    sink._event(
        "active_turn_input_submitted",
        "started",
        f"{sink.request_id}:active-input-submitted:{sink._active_input_index}",
        {
            "client_message_ids": list(message_ids),
            "provider_call_id": str(provider_call_id or "").strip(),
            **({"messages": messages} if messages else {}),
        },
    )


# LLM: 候选只冻结到显示历史，不进入 committed commentary 或工具完成判定。
# 函数用途: 插话切断候选回答时保留用户已经看到的内容，下一段回答使用新块。
def _freeze_input_boundary_candidate(sink: BackgroundTranscriptSink) -> None:
    if sink._model_text:
        sink._assistant_index += 1
        sink._event("assistant_completed", "completed", f"{sink.request_id}:assistant:{sink._assistant_index}", {
            "text": public_background_transcript_text(sink._scrub_text(sink._model_text), limit=0, channel=sink.channel),
            "process": True,
        })


# LLM: 同一输入的显示位置在提交边界写入现有 checkpoint/final 快照；消费账仍由 guidance 独占。
# 函数用途: 让重连历史保留插话的实际位置，重复提交覆盖同一显示块，不重复输入模型。
def _record_active_input_display(sink: BackgroundTranscriptSink, message_ids: tuple[str, ...],
                                 messages: tuple[tuple[str, str], ...]) -> None:
    accepted = set(message_ids)
    for message_id, text in messages:
        if message_id not in accepted:
            continue
        block_id = f"{sink.request_id}:input-message:{message_id}"
        payload = {"text": public_background_transcript_text(sink._scrub_text(text), limit=0, channel=sink.channel),
                   "message_id": message_id, "input_state": "submitted"}
        sink._event("user_message", "completed", block_id, payload, live=False)


# LLM: The lock lives on the shared Agent, so every background scheduler thread
# serializes cursor allocation without introducing a service or durable store.
# 函数用途: 取得 Gateway 内所有后台展示事件共用的线程锁。
def _background_transcript_lock(agent: object) -> threading.Lock:
    lock = getattr(agent, _TRANSCRIPT_LOCK_ATTR, None)
    if lock is not None:
        return lock
    with _TRANSCRIPT_SETUP_LOCK:
        lock = getattr(agent, _TRANSCRIPT_LOCK_ATTR, None)
        if lock is None:
            lock = threading.Lock()
            setattr(agent, _TRANSCRIPT_LOCK_ATTR, lock)
    return lock


# LLM: The mapping is process-local display state keyed by canonical thread id;
# callers receive copies and cannot mutate the ring directly.
# 函数用途: 取得或初始化后台展示事件表。
class _TranscriptRows(OrderedDict):
    """只核算此 Agent 的易失展示；成员及字节数在同一把锁中更新。"""

    retained_bytes: int = 0


def _background_transcript_rows(agent: object) -> _TranscriptRows:
    rows = getattr(agent, _TRANSCRIPT_STATE_ATTR, None)
    if not isinstance(rows, _TranscriptRows):
        rows = _TranscriptRows(
            (str(key), value)
            for key, value in (rows.items() if isinstance(rows, dict) else ())
            if isinstance(value, _ThreadTranscriptState)
        )
        rows.retained_bytes = sum(item.retained_bytes for item in rows.values())
        setattr(agent, _TRANSCRIPT_STATE_ATTR, rows)
    return rows


def _reset_transcript_events(rows, state):
    rows.retained_bytes -= state.retained_bytes
    state.events.clear()
    state.task_event_seq = 0
    state.sizes.clear()
    state.retained_bytes = 0
    state.truncated_through_seq = 0


# LLM: The process-wide display cache is capped independently from each thread
# ring. Least-recently-used eviction may lose only optional process text; final
# notices and lifecycle facts live elsewhere and are never touched.
# 函数用途: 取得一个会话的事件环，并在会话过多时淘汰最久未使用的纯展示缓存。
def _background_thread_state(
    rows: _TranscriptRows,
    thread_key: str,
) -> _ThreadTranscriptState:
    state = rows.get(thread_key)
    if state is not None:
        rows.move_to_end(thread_key)
        return state
    while len(rows) >= BACKGROUND_TRANSCRIPT_MAX_THREADS_COUNT:
        _key, evicted = rows.popitem(last=False)
        rows.retained_bytes -= evicted.retained_bytes
    state = _ThreadTranscriptState()
    rows[thread_key] = state
    return state


# LLM: 每个显示工作片使用跨进程不可复用 ID，供 canonical 快照精确重基旧事件。When
# task identity changes, stale retained bodies are removed but cursor monotonicity
# is preserved so an already-connected client can continue incrementally.
# 函数用途: 为一次后台主代理续轮建立唯一展示身份，并在新任务开始时清除旧临时过程。
def begin_background_transcript_turn(
    agent: object,
    *,
    thread_id: str,
    task_id: str,
) -> str:
    thread_key = str(thread_id or "").strip()
    if not thread_key:
        return ""
    task_key = str(task_id or "").strip()
    lock = _background_transcript_lock(agent)
    with lock:
        rows = _background_transcript_rows(agent)
        state = _background_thread_state(rows, thread_key)
        if task_key and state.task_id and state.task_id != task_key:
            _reset_transcript_events(rows, state)
        if task_key:
            state.task_id = task_key
        return f"bg-main:{thread_key}:{uuid4().hex}"


def _copy_display_value(value, budget, depth=0):
    """在同一次有界遍历里取得独立副本；未知叶不执行其 __sizeof__ 或 __deepcopy__。"""
    budget[1] -= 1
    if budget[1] < 0 or depth > BACKGROUND_TRANSCRIPT_PAYLOAD_MAX_DEPTH:
        raise ValueError("display payload exceeds projection budget")
    kind = type(value)
    if kind in (str, int, float, bool, type(None)):
        budget[0] -= sys.getsizeof(value)
        if budget[0] < 0:
            raise ValueError("display payload exceeds projection budget")
        return value
    mapping = kind is dict or (depth == 0 and isinstance(value, Mapping))
    if not mapping and kind not in (tuple, list):
        raise ValueError("unsupported display payload")
    # 粗筛巨大内置容器；只把最终保留的新容器计入预算，不计同一旧/新容器两次。
    if kind in (dict, list, tuple) and sys.getsizeof(value) > budget[0]:
        raise ValueError("display payload exceeds projection budget")
    if mapping:
        result = {}
        for key, child in value.items():
            if type(key) is not str:
                raise ValueError("unsupported display key")
            result[_copy_display_value(key, budget, depth + 1)] = _copy_display_value(child, budget, depth + 1)
    else:
        items = [_copy_display_value(child, budget, depth + 1) for child in value]
        result = tuple(items) if kind is tuple else items
    budget[0] -= sys.getsizeof(result)
    if budget[0] < 0:
        raise ValueError("display payload exceeds projection budget")
    return result


def _copy_display_payload(payload, maximum):
    budget = [maximum, BACKGROUND_TRANSCRIPT_PAYLOAD_MAX_NODES]
    result = _copy_display_value(payload, budget)
    return result, maximum - budget[0]


def _bounded_display_payload(payload, thread_id):
    maximum = BACKGROUND_TRANSCRIPT_EVENT_MAX_BYTES // 2
    try:
        result, size = _copy_display_payload(payload, maximum)
        return result, size, False
    except (ValueError, RuntimeError):
        # 超大或读时变化的展示不能代替原页；保留同线程的规范引用供重连分页。
        result = {"history_incomplete": True, "truncated": True}
        if type(payload) is dict:
            if type(payload.get("process")) is bool:
                result["process"] = payload["process"]
            for key in ("tool", "status", "error_code", "text"):
                value = payload.get(key)
                if type(value) is str:
                    result[key] = value[:BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS // 4 if key == "text" else 128]
            reference = payload.get("display_archive_ref")
            if type(reference) is dict and len(reference) <= 6:

                try:
                    ref, _ = _copy_display_payload(reference, 2048)
                    if validate_display_archive_reference(ref)[1] == thread_id:
                        result["display_archive_ref"] = ref
                except (ValueError, RuntimeError):
                    pass
        result, size = _copy_display_payload(result, maximum)
        return result, size, True


def _drop_display_event(rows, state):
    event = state.events.popleft()
    size = state.sizes.popleft()
    state.retained_bytes -= size
    rows.retained_bytes -= size
    state.truncated_through_seq = max(state.truncated_through_seq, int(event["seq"]))


# LLM: Append accepts only the frozen public event vocabulary and scalar
# identities. Payloads are deep-copied because tool display dictionaries remain
# mutable in the executing thread; no event can affect task or transcript state.
# 函数用途: 追加有界会话展示事件；可选宿主请求号只用于客户端能力过滤和原页去重，不授权执行。
# LLM: S5-4b：事件进环（含因超限只记截断的情况）后序号变化，通知水位随之变化；已放开展示锁再发提示。
# 函数用途: 追加一条后台过程事件，并提示停泊在本会话上的通知长轮询。
def append_background_transcript_event(
    agent: object,
    *,
    source: TranscriptSource,
    kind: str,
    phase: str,
    block_id: str,
    payload: Mapping[str, object] | None = None,
) -> int:
    seq = _append_background_transcript_event(agent, source=source, kind=kind, phase=phase, block_id=block_id,
                                              payload=payload)
    if seq:
        _publish_transcript_notice_hint(agent, str(source.thread_id).strip())
    return seq


# LLM: 键取本 Agent 会话存储根，与通知水位同一来源；Agent 没有会话存储时不发。只发可丢的唤醒提示。
# 函数用途: 告诉停泊在本 Agent 会话上的通知长轮询：有新的过程事件。
def _publish_transcript_notice_hint(agent: object, thread_id: str) -> None:
    storage = getattr(getattr(agent, "conversation_store", None), "storage", None)
    root = getattr(storage, "root", None)
    if root is not None:
        request_event_hub.publish_notice_hint(root, "transcript", thread_id=thread_id)


# 函数用途: 在展示锁内把一条后台过程事件放进本线程事件环，返回其序号（参数不合法时为 0）。
def _append_background_transcript_event(
    agent: object,
    *,
    source: TranscriptSource,
    kind: str,
    phase: str,
    block_id: str,
    payload: Mapping[str, object] | None = None,
) -> int:
    thread_key = str(source.thread_id or "").strip()
    request_key = str(source.request_id or "").strip()
    block_key = str(block_id or "").strip()
    event_kind = str(kind or "").strip()
    event_phase = str(phase or "").strip()
    if (
        not thread_key
        or not request_key
        or not block_key
        or event_kind not in BACKGROUND_TRANSCRIPT_EVENT_KINDS
        or event_phase not in BACKGROUND_TRANSCRIPT_EVENT_PHASES
    ):
        return 0
    task_key = str(source.task_id or "").strip()
    # 各线程准备自己的展示副本，不在所有窗口共用的发表锁里遍历正文。
    bounded_payload, payload_bytes, incomplete = _bounded_display_payload(payload if payload is not None else {}, thread_key)
    lock = _background_transcript_lock(agent)
    with lock:
        rows = _background_transcript_rows(agent)
        state = _background_thread_state(rows, thread_key)
        if task_key and state.task_id and state.task_id != task_key:
            _reset_transcript_events(rows, state)
        if task_key:
            state.task_id = task_key
        next_seq = max(0, _safe_int(getattr(agent, _TRANSCRIPT_SEQ_ATTR, 0))) + 1
        setattr(agent, _TRANSCRIPT_SEQ_ATTR, next_seq)
        state.next_seq = next_seq
        if task_key:
            state.task_event_seq = next_seq
        event = {
            "schema": BACKGROUND_TRANSCRIPT_SCHEMA,
            "seq": next_seq,
            "thread_id": thread_key,
            "task_id": task_key,
            "request_id": request_key,
            "kind": event_kind,
            "phase": event_phase,
            "block_id": block_key,
            "payload": bounded_payload,
            **({"gateway_request_id": source.gateway_request_id} if source.gateway_request_id else {}),
        }
        event_bytes = payload_bytes + sys.getsizeof(event) + sum(
            sys.getsizeof(key) + sys.getsizeof(value) for key, value in event.items() if key != "payload"
        )
        if event_bytes > min(BACKGROUND_TRANSCRIPT_EVENT_MAX_BYTES, BACKGROUND_TRANSCRIPT_MAX_BYTES):
            state.truncated_through_seq = max(state.truncated_through_seq, next_seq)
            return next_seq
        if len(state.events) >= BACKGROUND_TRANSCRIPT_MAX_EVENTS:
            _drop_display_event(rows, state)
        # 每条事件只入队/淘汰一次；查找至多原256个当前线程，绝不遍历历史正文。
        while rows.retained_bytes + event_bytes > BACKGROUND_TRANSCRIPT_MAX_BYTES:
            oldest = next((item for item in rows.values() if item.events), None)
            if oldest is None:
                break
            _drop_display_event(rows, oldest)
        state.events.append(event)
        state.sizes.append(event_bytes)
        state.retained_bytes += event_bytes
        rows.retained_bytes += event_bytes
        if incomplete:
            state.truncated_through_seq = max(state.truncated_through_seq, next_seq)
        return next_seq



def peek_background_transcript_stamp(agent, thread_id, *, task_id=None):
    """只观察指定线程的进程水位，不初始化缓存、不读正文，也不等待发布者。"""
    lock = getattr(agent, _TRANSCRIPT_LOCK_ATTR, None)
    try:
        if lock is None:
            return ("", 0, 0)
        if not lock.acquire(blocking=False):
            return None
        try:
            rows = getattr(agent, _TRANSCRIPT_STATE_ATTR, None)
            row = rows.get(thread_id) if isinstance(rows, _TranscriptRows) else None
            stream = getattr(agent, _TRANSCRIPT_STREAM_ATTR, "")
            if row is None or task_id is not None and row.task_id != task_id:
                return stream, 0, 0
            if task_id is not None:
                return stream, row.task_event_seq, 0
            return stream, row.next_seq, row.truncated_through_seq
        finally:
            lock.release()
    except AttributeError:
        return None


# LLM: Readback pairs a process-owned stream identity with its cursor; an unknown stream
# starts at retained new events without changing canonical history or runtime state. A truncated
# flag is diagnostic for slow clients; terminal events carry full content so the
# TUI reducer can still recover completed blocks after a missed start.
# 函数用途: 读取同一流游标之后的后台展示事件；Agent 重建后换流，避免旧大序号挡住新输出。
def read_background_transcript_events(
    agent: object,
    *,
    thread_id: str,
    after: int,
    stream_id: str = "",
    observe_stamp: Callable[[tuple[str, int, int]], None] | None = None,
) -> dict[str, object]:
    thread_key = str(thread_id or "").strip()
    cursor = max(0, _safe_int(after))
    if not thread_key:
        return {"events": [], "cursor": cursor, "stream_id": stream_id, "truncated": False}
    lock = _background_transcript_lock(agent)
    with lock:
        current_stream = getattr(agent, _TRANSCRIPT_STREAM_ATTR, "")
        if not current_stream:
            current_stream = uuid4().hex
            setattr(agent, _TRANSCRIPT_STREAM_ATTR, current_stream)
        if stream_id != current_stream:
            cursor = 0
        rows = _background_transcript_rows(agent)
        state = rows.get(thread_key)
        if state is None:
            retained, next_seq, truncation = (), 0, 0
        else:
            rows.move_to_end(thread_key)
            # 已发表事件不再改写；锁内固定事件和线程水位，锁外复制或交接观察。
            retained = tuple(row for row in state.events if int(row["seq"]) > cursor)
            next_seq, truncation = state.next_seq, state.truncated_through_seq
        truncated = cursor < truncation
        cursor = max(cursor, next_seq)
    if observe_stamp is not None:
        observe_stamp((current_stream, next_seq, truncation))
    return {"events": [copy.deepcopy(row) for row in retained], "cursor": cursor,
            "stream_id": current_stream, "truncated": truncated}


# LLM: Model-authored text always passes through user projection and host-path redaction.
# A positive limit bounds volatile thinking; zero preserves committed assistant prose intact.
# 函数用途: 整理可公开正文；limit=0 时不做第二层字符裁剪。
def public_background_transcript_text(
    value: object, *, limit: int = 12_000, channel: object = ""
) -> str:
    projected = project_user_reply(str(value or "")).content
    content = project_host_paths_for_channel(projected, channel)
    max_chars = max(0, int(limit))
    if max_chars == 0:
        return content
    if len(content) <= max_chars:
        return content
    keep_head = max_chars * 2 // 3
    keep_tail = max_chars - keep_head
    return f"{content[:keep_head]}\n…（内容过长，已省略）…\n{content[-keep_tail:]}"


# LLM: 完整显式思考只保存公开净化后的字符串，事件仍有界；存档失败不改变模型或任务状态。
# 函数用途: 超长思考结束时保留不可变原文供Ctrl+E读取，避免12K预览变成永久丢失。
def _thinking_archive_payload(sink: object | None, text: str) -> dict:
    if len(text) <= BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS:
        return {}
    if sink is None:
        return {"history_incomplete": True}
    try:
        rows = ({"kind": "thinking", "text": row} for row in text.split("\n"))
        if isinstance(sink, BackgroundTranscriptSink):
            if sink.publication_gate.decision != "verified":
                return {"history_incomplete": True}
            reference = sink._archive_rows(rows)
        else:

            reference = display_archive.archive_display_rows(sink.agent, thread_id=sink.thread_id, rows=rows)
        return {"display_archive_ref": reference}
    except Exception:  # noqa: BLE001 - 展示失败仍应保留原有的有界预览。
        return {"history_incomplete": True}


# LLM: Terminal mapping reads only typed phase/ok. Status and output prose are
# display content and cannot decide whether a tool succeeded.
# 函数用途: 将后台工具终态映射为现有 TUI 的成功、失败或中断事件。
def _tool_terminal(
    phase: str,
    progress: Mapping[str, object],
) -> tuple[str, str]:
    if phase in {"interrupted", "cancelled"}:
        return "tool_failed", "interrupted"
    if phase not in {"finished", "completed", "succeeded", "failed"}:
        return "", ""
    ok = bool(progress.get("ok")) if "ok" in progress else phase != "failed"
    return ("tool_completed", "completed") if ok else ("tool_failed", "failed")


# LLM: Display counters clamp malformed values to zero; they never feed back
# into runtime accounting, Compact generations, or tool lifecycle.
# 函数用途: 安全读取后台展示使用的非负整数。
def _nonnegative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


# LLM: Cursor parsing affects only a display page and therefore clamps malformed
# values to zero instead of raising into the Gateway request path.
# 函数用途: 安全读取后台展示事件游标。
def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


__all__ = [
    "BACKGROUND_TRANSCRIPT_EVENT_KINDS",
    "BACKGROUND_TRANSCRIPT_EVENT_PHASES",
    "BACKGROUND_TRANSCRIPT_SCHEMA",
    "BackgroundTranscriptSink",
    "TranscriptSource",
    "append_background_transcript_event",
    "begin_background_transcript_turn",
    "public_background_transcript_text",
    "read_background_transcript_events",
]


def _feed_credential_stream_filter(stream_filter: object, text: str, *, final: bool = False) -> str:
    feed_fn = getattr(stream_filter, "feed_text", None) or getattr(stream_filter, "feed", None)
    if callable(feed_fn):
        return str(feed_fn(text, final=final) or "")
    return text


def _scrub_turn_payload(turn_red: object, payload: Mapping[str, object]) -> dict[str, object]:
    base = dict(payload)
    if turn_red is None or not bool(getattr(turn_red, "active", True)):
        return base
    redact_value = getattr(turn_red, "redact_value", None)
    if callable(redact_value):
        redacted = redact_value(base)
        if isinstance(redacted, dict):
            return redacted
    public_text = getattr(turn_red, "public_text", None)
    if callable(public_text) and not bool(getattr(turn_red, "withheld", False)):
        return {key: (str(public_text(val)) if isinstance(val, str) else val) for key, val in base.items()}
    placeholder = str(public_text("")) if callable(public_text) else "[REDACTED]"
    out: dict[str, object] = {"text": placeholder, "history_incomplete": True}
    if isinstance(base.get("process"), bool):
        out["process"] = base["process"]
    return out


# LLM: 只由原sink方法调用，同一实例状态保存原call幂等和显示档位；拆出以保持类尺寸，不新增账或入口。
# 函数用途: 将已净化的完整响应提交到原后台详情页，丢弃旧候选并复用原通道净化。
def _commit_model_response(sink: BackgroundTranscriptSink, payload: dict) -> None:
    call_id = committed_model_call_id(payload)
    if not call_id:
        return
    # 并行工具启动可能同时提交同一次模型响应。先领取发布权，再在锁外净化、存储和投递。
    with sink._commentary_lock:
        if not _claim_publication(sink._committed_model_calls, call_id):
            return
        sink._model_text = ""
    try:
        _publish_model_response(sink, payload, call_id)
    except BaseException:
        with sink._commentary_lock:
            sink._committed_model_calls.pop(call_id, None)
        raise


def _publish_model_response(sink: BackgroundTranscriptSink, payload: dict, call_id: str) -> None:
    if sink._redaction_active():
        rows = payload.get("messages")
        payload = {
            **payload,
            **(
                {
                    "messages": [
                        {**row, "text": sink._scrub_text(row.get("text", ""))}
                        if isinstance(row, dict) and "text" in row
                        else row
                        for row in rows
                    ]
                }
                if isinstance(rows, list)
                else {}
            ),
            **(
                {"final_text": sink._scrub_text(payload["final_text"])}
                if isinstance(payload.get("final_text"), str)
                else {}
            ),
        }
    events = committed_model_events(payload, delivery_channel=sink.channel)
    for index, event in enumerate(events):
        if event["kind"] == "assistant_commentary":
            sink._flush_model_commentary(canonical_message_id=str(payload.get("canonical_message_id") or ""),
                                         publication_id=f"call:{call_id}:{index}", committed_text=event["text"])
        else:
            sink._terminal_model_call = call_id


def _claim_publication(window: OrderedDict[str, None], identity: str) -> bool:
    if identity in window:
        return False
    window[identity] = None
    if len(window) > BACKGROUND_TRANSCRIPT_MAX_EVENTS:
        window.popitem(last=False)
    return True


# LLM: 与原finish/commit共用同一实例来源；仅按本次真实call幂等，旧无来源路径保原兼容显示，不发IM或改任务。
# 函数用途: 在原后台详情页发布最终正文，避免过程同文吞掉不同来源终答。
def _publish_committed_final(sink: BackgroundTranscriptSink, text: str) -> None:
    content = public_background_transcript_text(strip_empty_think_prefix(sink._scrub_text(text)), limit=0, channel=sink.channel)
    if not content:
        return
    if not sink._terminal_model_call and (content in sink._committed_commentary or
            sink._commentary_seen and sink._legacy_commentary_id(content) in sink._commentary_seen):
        return
    if sink._terminal_model_call and sink._published_model_final == sink._terminal_model_call:
        return
    sink._published_model_final = sink._terminal_model_call
    sink._assistant_index += 1
    sink._event(
        "assistant_completed",
        "completed",
        f"{sink.request_id}:assistant:{sink._assistant_index}",
        {"text": content, "process": False},
    )
