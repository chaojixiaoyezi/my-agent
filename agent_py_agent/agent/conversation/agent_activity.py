# LLM: 活动读取只投影 canonical 任务和执行状态；后台回调的审批写入委托唯一审批桥，展示状态不能授权或驱动生命周期。
# 子代理结束页同步投影 canonical thread/message ID；显示层不得从正文猜最终回复身份。
# Goal 时间从共享 goal_clock 只读查询，不建立展示页自己的计时基线。
# 前台与后台 main 共用唯一数值/阶段投影，显式审批等待仍属于活动回合；历史正文和生命周期不得由此驱动。
# 模块用途: 投影主子任务及物理排队状态，接续后台原审批和进度；同次展示复用 canonical thread。

from __future__ import annotations

import json
import math
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from ..agent_core.runtime.task_identity import task_path_progress_ledger_id
from ..contracts.diagnostics import redact_diagnostic_text
from ..contracts.error_taxonomy import error_contract
from ..runtime_errors import fallback_error_code, is_structured_error_code
from ..subagents.direct_parent_lifecycle import parent_wait_blocks_dispatch
from ..subagents.kernel import replaced_by_view
from ..subagents.models import SUBAGENT_ENDED_STATUSES, task_status_in
from ..subagents.runner_display_projection import (
    capability_request_resolution,
    runner_display_label,
    runner_failure_label,
)
from ..task_progress import (
    read_task_progress_report,
    task_progress_display_identity,
    task_progress_display_items,
)
from .agent_transcript import (
    agent_transcript_attempt_has_events,
    read_agent_transcript_events,
)
from .background_publication_gate import (
    WITHHELD_TEXT,
    PublicationGate,
    PublicationWrite,
    publication_gate_for,
)
from .background_transcript import BackgroundTranscriptSink
from .channels import project_user_reply, redact_host_absolute_paths
from .context_usage import context_usage_from_thread
from .context_usage import public_context_usage as _public_context_usage
from .model_metrics import model_metrics_from_thread, public_model_metrics
from .models import (
    THREAD_TASK_LINK_ACTIVE_STATUS,
    THREAD_TASK_LINK_INACTIVE_STATUSES,
    thread_task_run_started_at,
)
from .projection_numbers import int_or_zero as _safe_int
from .tool_input_progress import public_tool_input_progress

_SCHEMA_VERSION = "conversation_agent_activity.v6"
# 活动投影：子代理最多 64 个。
_MAX_PROJECTED_SUBAGENTS_COUNT = 64
# 活动投影：进度条目最多 128 条。
_MAX_PROJECTED_PROGRESS_ITEMS_COUNT = 128
# 活动投影：目标最多 16 个。
_MAX_PROJECTED_GOALS_COUNT = 16
# 活动投影：单条活动文本最多 240 字符，避免投影过大。
_ACTIVITY_TEXT_LIMIT_CHARS = 240
# 活动投影：agent prompt 文本最多 10000 字符，控制投影体积。
_AGENT_PROMPT_TEXT_LIMIT_CHARS = 10_000
# 活动投影：目标 objective 文本最多 4000 字符。
_GOAL_OBJECTIVE_TEXT_LIMIT_CHARS = 4_000
# 子代理投影瞬态读失败的告警码与原因码前缀（通知子视图据此给出可重试的 PROJECTION_READ_UNAVAILABLE）。
PROJECTION_TRANSIENT_WARNING = "subagent_projection_transient"
PROJECTION_REASON_PREFIX = "subagent_projection_reason:"
_REASON_CODE = re.compile(r"[a-z0-9_]{1,64}")
_MAIN_ACTIVITY_STATE_ATTR = "_conversation_main_activity_projection"
_MAIN_ACTIVITY_LOCK_ATTR = "_conversation_main_activity_projection_lock"
_MAIN_ACTIVITY_SETUP_LOCK = threading.Lock()
_MAIN_ACTIVITY_LIVE_PHASES = frozenset(
    {
        "compacting",
        "responding",
        "retrying",
        "running",
        "thinking",
        "tool",
        "working",
        "waiting_permission",
    }
)


# LLM: main 活动行与公开正文只作展示，具体审批复用 transcript sink 的原账本，不发明任务状态或新的权限来源。
# 类用途: 接收后台主代理的思考、排队、工具、审批与回复，更新原 main 行和公开过程。
class BackgroundMainActivitySink:
    # LLM: Construction registers one exact thread/task identity; later updates
    # may replace only that thread's display row under the agent-owned lock.
    # 函数用途: 建立后台主代理活动接收器，并立即显示“整理任务上下文”。
    def __init__(
        self,
        agent: object,
        *,
        thread_id: str,
        task_id: str,
        lifetime_owner: object | None = None,
        publication_gate: PublicationGate | None = None,
    ) -> None:
        self.agent = agent
        self.thread_id = str(thread_id or "").strip()
        self.conversation_thread_id = self.thread_id
        self.task_id = str(task_id or "").strip()
        self._turn_lifetime_owner = lifetime_owner
        self._turn_redaction: object | None = None
        self._turn_holding_lease = None
        self.started_at = time.time()
        from .background_delivery import has_publication_provenance

        if publication_gate is None and has_publication_provenance(lifetime_owner):
            run_id = str(getattr(lifetime_owner, "conversation_turn_id", "") or "")
            publication_gate = publication_gate_for(run_id) if run_id else PublicationGate(run_id)
        self._transcript = BackgroundTranscriptSink(
            agent,
            thread_id=self.thread_id,
            task_id=self.task_id,
            publication_gate=publication_gate,
        )
        self._publication_owns_hold = publication_gate is not None and lifetime_owner is not None
        if self._publication_owns_hold:
            # 与该请求已有的脱敏租约共用寿命，跨执行和投递闭合原工作片。
            object.__setattr__(lifetime_owner, "_background_publication_sink", self)
        self._publish("running", "整理任务上下文", begin=True)

    @property
    def publication_gate(self) -> PublicationGate:
        return self._transcript.publication_gate

    @property
    def saw_tool_display(self) -> bool:
        return self._transcript._saw_tool_display

    def archive_tool_rows(self, rows) -> dict:
        return self._transcript.archive_tool_rows(rows)

    def project_publication_payload(self, payload: dict) -> dict:
        return self._transcript.project_publication_payload(payload)

    def abandon_publication(self) -> None:
        try:
            self._transcript.abandon_publication()
        finally:
            self._release_turn_holding_lease()

    def _release_turn_holding_lease(self) -> None:
        lease = self._turn_holding_lease
        self._turn_holding_lease = None
        if lease is not None:
            handle, token = lease
            handle.release(token)

    def resolve_publication(self, decision, *, redactions=()) -> None:
        self._transcript.resolve_publication(decision, redactions=redactions)
        if self.publication_gate.decision == "withheld":
            self._publish("waiting", WITHHELD_TEXT, begin=True, withhold_record=True)

    def bind_turn_holding_handle(self, handle) -> bool:
        # 受发布门管理的接收器由交付 finally 显式释放，包含 Compact 后的投递。
        if not self._publication_owns_hold:
            return False
        if self._turn_redaction is handle.redaction and self._turn_holding_lease is not None:
            return True
        lease = handle.acquire(self)
        if lease is None:
            return False
        self._release_turn_holding_lease()
        self._turn_holding_lease = handle, lease
        self.bind_credential_redaction(handle.redaction)
        return True

    def bind_credential_redaction(self, turn_redaction: object) -> None:
        """幂等绑定当前回合凭据脱敏器，并转发至底层后台转录接收器。"""
        if turn_redaction is None:
            return
        if self._turn_redaction is not turn_redaction:
            self._turn_redaction = turn_redaction
        self._transcript.bind_credential_redaction(turn_redaction)

    def _scrub_text(self, value: object) -> str:
        text = str(value or "")
        turn_red = self._turn_redaction
        if turn_red is not None and bool(getattr(turn_red, "active", True)):
            public_text = getattr(turn_red, "public_text", None)
            if callable(public_text):
                return str(public_text(text))
        return text

    # LLM: Plain callback compatibility records only a generic phase; arbitrary
    # legacy text is never parsed into status or echoed into the public panel.
    # 函数用途: 兼容只会调用普通 callback 的模型/工具路径。
    def __call__(self, _text: str) -> None:
        self._publish("running", "处理中")

    # LLM: 审批仍由原会话桥核对完整调用与当前 claim；这里仅发布等待阶段，Goal 暂停不撤销审批，中断令牌继续透传。
    # 函数用途: 将后台主代理具体工具请求交给原 TUI/私人 IM 审批，决定后继续原调用，不自动放行。
    def request_permission(self, request_value: dict[str, object], *, cancellation_token: object | None = None) -> dict[str, object]:
        self._publish("waiting_permission", "等待工具审批")
        try:
            return self._transcript.request_permission(request_value, cancellation_token=cancellation_token)
        finally:
            self._publish("working", "继续处理当前回合")

    # LLM: Model deltas indicate generation liveness only; answer content stays
    # in the normal committed transcript and is not duplicated into activity state.
    # 函数用途: 模型开始生成普通回复时更新 main 行。
    def write_model(self, text: str) -> None:
        self._transcript.write_model(text)
        self._publish("responding", "正在生成回复")

    # LLM: 只转发原同源已验响应，不拼业务文案或打开第二IM投递路径；主发言权仍归原会话。
    # 函数用途: 将后台主代理的完整模型说明提交给既有正文显示接收器。
    def commit_model_response(self, payload: dict) -> None:
        self._transcript.commit_model_response(payload)

    # LLM: Streaming thinking is forwarded only through the explicit typed
    # provider callback; the scalar activity row remains a content-free liveness hint.
    # 函数用途: 实时显示后台主代理的显式思考增量，同时更新 main 活动行。
    def write_thinking_delta(self, text: str) -> bool:
        published = self._transcript.write_thinking_delta(text)
        if published:
            self._publish("thinking", "思考中")
        return published

    # LLM: 大工具参数只通过共享脱敏计数投影进入正文；main 标量活动行不
    # 保存参数内容，也不把这一阶段当成真实工具已经开始。
    # 函数用途: 显示后台主代理仍在生成工具参数，并刷新 main 活动提示。
    def write_tool_input_progress(self, value: dict[str, object]) -> bool:
        public = public_tool_input_progress(value)
        if not public:
            return False
        published = self._transcript.write_tool_input_progress(public)
        if published and str(public.get("phase") or "") != "ready":
            tool = _bounded_text(self._scrub_text(public.get("tool")), limit=80) or "工具"
            self._publish("thinking", f"正在准备 {tool} 参数")
        return published

    # LLM: Thinking text is bounded and whitespace-normalized for display; it
    # remains non-authoritative and never enters prompts or completion logic.
    # 函数用途: 把后台主代理最近一段真实思考显示在 main 行，避免用户误判卡死。
    def write_thinking(self, text: str, *, duration_seconds: float = 0.0) -> None:
        self._transcript.write_thinking(text, duration_seconds=duration_seconds)
        activity = _bounded_text(self._scrub_text(text), limit=_ACTIVITY_TEXT_LIMIT_CHARS)
        self._publish("thinking", activity or "思考中")

    # LLM: 数字来自同一 provider-preflight schema，前后台共用发布函数；更新数字不改变活动阶段。
    # 函数用途: 保存后台 main 最近一次调用前的上下文总量，供所有同会话窗口读取。
    def write_context_usage(self, usage: dict[str, object]) -> bool:
        public = _public_context_usage(usage)
        if not self.thread_id or not public:
            return False
        self.publication_gate.write("activity", PublicationWrite(("", "", False, public), self._publish_activity))
        return True

    # LLM: Tool activity reads only typed progress fields. The compact row keeps
    # a short tool phase while the separate ring receives the existing bounded
    # public output/display projection for rich rendering.
    # 函数用途: 后台主代理调用工具时更新 main 行，并把公开结果送入正文工具卡片。
    def write_progress(self, progress: dict[str, object], _legacy_text: str = "") -> None:
        self._transcript.write_progress(progress)
        tool = _bounded_text(self._scrub_text(progress.get("tool")), limit=80)
        phase = str(progress.get("phase") or "").strip().lower()
        if tool and phase in {"finished", "completed", "succeeded", "failed"}:
            activity = f"已完成 {tool}"
        elif tool:
            activity = f"正在使用 {tool}"
        else:
            activity = "正在处理工具结果"
        self._publish("tool", activity)

    # LLM: 排队事实只经原白名单构造展示；沿 _publish 更新同一 main 行和原 IM pulse，不创建模型调用、投递或状态权威。
    # 函数用途: 显示后台主代理正在排队或已解除等待，保留原请求的短状态窗口。
    def write_provider_queue(self, value: object) -> bool:
        from ..gateway_parts.stream_events import provider_queue_event

        public = provider_queue_event(value)
        if not public:
            return False
        self._publish("running", public["text"])
        return True

    # LLM: Retry display uses typed attempt/delay facts only and returns True so
    # provider code does not fall back to leaking an exception string as prose.
    # params 是可选收口参数包（{"final": True, "error_code": ...}）：状态行与后台正文一起切换成停止提示。
    # 函数用途: 显示后台主代理的模型连接重试进度；到上限时显示收口状态。
    def write_provider_retry(
        self,
        *,
        scope: str,
        attempt: int,
        total: int,
        delay_seconds: float,
        error_type: str,
        params: dict | None = None,
    ) -> bool:
        del scope, error_type
        self._transcript.write_provider_retry(
            attempt=attempt,
            total=total,
            delay_seconds=delay_seconds,
            params=params,
        )
        if isinstance(params, dict) and params.get("final") is True:
            # 状态行短句统一登记在 request_errors；函数内延迟 import 避免 conversation 与 gateway_parts 的模块级循环。
            from ..gateway_parts.request_errors import (
                PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED_STATUS_TEXT,
            )

            self._publish("retrying", PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED_STATUS_TEXT)
        else:
            self._publish(
                "retrying",
                f"模型重连 {max(1, int(attempt))}/{max(1, int(total))}，等待 {max(0.0, float(delay_seconds)):.1f}s",
            )
        return True

    # LLM: Native IR compaction is forwarded as public numeric transcript data;
    # the scalar main row remains a liveness hint and cannot advance generations.
    # 函数用途: 在后台正文显示一次真实工具上下文裁剪。
    def write_context_compaction(self, value: dict[str, object]) -> bool:
        published = self._transcript.write_context_compaction(value)
        if published:
            self._publish("working", "继续当前任务")
        return published

    # LLM: Durable Compact progress shares the foreground TUI block protocol;
    # this callback does not write checkpoints or infer phase from display text. A superseded
    # candidate returns the scalar activity to ordinary work instead of leaving a false failure.
    # 函数用途: 把后台会话 Compact 的结构化进度送进正文进度块，所有结束阶段都撤下压缩中提示。
    def write_conversation_compact_progress(self, value: dict[str, object]) -> bool:
        published = self._transcript.write_conversation_compact_progress(value)
        if published:
            if str(value.get("phase") or "") in {"completed", "superseded", "failed"}:
                self._publish("working", "继续当前任务")
            else:
                self._publish("compacting", "正在压缩会话上下文")
        return published

    # LLM: Finish marks only rendering phase while the durable task link remains
    # active; one model turn ending does not prove the whole task is final.
    # 函数用途: 模型轮返回后显示等待后续事件，避免有活跃 child 时误报“整理最终回复”。
    def finish(self) -> None:
        self._transcript.finish()
        self._publish("waiting", "等待后续事件")
        if self.publication_gate.decision == "pending":
            # 执行已交接，待决阶段由原请求持有接收器，取消时可直接回收。
            self._turn_lifetime_owner = None

    # LLM: Background main finalization reads only the transcript sink's typed,
    # tool-boundary-confirmed segments; scalar activity text is never promoted.
    # 函数用途: 把后台主代理已经确认的过程回复交给会话持久化层。
    def assistant_commentary_messages(self) -> tuple[str, ...]:
        return self._transcript.assistant_commentary_messages()

    # LLM: 工作片快照来自唯一 transcript sink，与活动标量无关，调用方只可随最终消息保存。
    # 函数用途: 将完整过程展示交给后台消息提交层，避免恢复时只能读到已裁剪的临时环。
    def display_history_snapshot(self) -> dict:
        return self._transcript.display_history_snapshot()

    # LLM: attempt 只给同一后台工作片的显示块命名，不能授予重试或恢复权限。
    # 函数用途: 将宿主模型执行批次传给过程 sink，保证 Compact 后工具编号不碰撞。
    def begin_model_attempt(self, attempt: int) -> None:
        self._transcript.begin_model_attempt(attempt)

    # LLM: Fail is a liveness hint only. The real exception/retry/task state is
    # still owned by the background runtime and structured lifecycle stores.
    # 函数用途: 后台主代理轮异常退出时让 main 行显示真实失败阶段。
    def fail(self, error: Exception) -> None:
        self._transcript.fail()
        from .background_execution import BackgroundCompactPreflightDeferred

        code = fallback_error_code(error)
        code = code if is_structured_error_code(code) else "UNKNOWN_ERROR"
        if isinstance(error, BackgroundCompactPreflightDeferred):
            capacity = error.capacity
            detail = (f"候选 {capacity.candidate_tokens} tokens，上限 {capacity.input_ceiling_tokens}"
                      if capacity is not None else "上下文压缩尚未就绪")
            self._publish("failed", f"{code} · {detail}。本次业务请求尚未发送。请在原任务查看退避重试进度。")
            return
        # 展示异常须和公共诊断使用同一脱敏器；权限与是否可重试均不由此显示字符串决定。
        detail = _public_agent_text(redact_diagnostic_text(self._scrub_text(str(error))), limit=88)
        if code.startswith("COMPACT_"):
            from ..gateway_parts.request_errors import gateway_client_error_message

            hint = gateway_client_error_message(code)
        else:
            hint = error_contract(code).recovery_hint
        self._publish("failed", f"{code} · {type(error).__name__} · {detail}。{hint}")

    # LLM: 前后台只写同一 owner Agent 的线程级快照；不得为后台另设状态源。
    # 函数用途: 将后台真实阶段交给共用的 main 显示发布入口。
    def _publish(self, phase: str, activity: str, *, begin: bool = False, withhold_record: bool = False) -> None:
        if self._transcript.publication_closed and not withhold_record:
            return
        self.publication_gate.write("activity", PublicationWrite(
            (phase, activity, begin, None), self._publish_activity, withhold_record,
        ))

    def _publish_activity(self, value) -> None:
        phase, activity, begin, context_usage = value
        safe_activity = self._transcript._scrub_text(activity)
        pulse = getattr(self._transcript, "_im_progress", None)
        if pulse is not None and phase:
            pulse.update(safe_activity)
        publish_main_activity(
            self.agent, MainActivitySource(self.thread_id, self.task_id, self.started_at, self._transcript.request_id),
            phase=phase, activity=safe_activity, begin=begin, context_usage=context_usage,
        )


# LLM: 该身份只关联一个显示工作片，task/thread 来自宿主；projection_id 不能作为运行或权限依据。
# 类用途: 固定一次 main 活动更新的归属，防止旧工作片的迟到事件覆盖新工作片。
@dataclass(frozen=True)
class MainActivitySource:
    thread_id: str
    task_id: str
    started_at: float
    projection_id: str


# LLM: 这是前后台 main 标量的唯一写入点，身份由宿主提供；只保存白名单数字/短阶段。
# 换 task 不继承旧上下文；迟到的旧工作片不能覆盖新工作片。显示身份不授予执行权。
# 函数用途: 原子更新同一会话的活动与上下文，让不同 TUI 看到同一份最新数字。
def publish_main_activity(
    agent: object, source: MainActivitySource, *,
    phase: str = "", activity: str = "", context_usage: object = None, begin: bool = False,
) -> None:
    thread_id, task_id = source.thread_id, source.task_id
    if not thread_id:
        return
    with _main_activity_lock(agent):
        rows = _main_activity_rows(agent)
        current = dict(rows.get(thread_id, {}))
        if begin:
            current_start = current.get("started_at")
            if isinstance(current_start, (int, float)) and current_start > source.started_at:
                return
        elif current.get("projection_id") != source.projection_id:
            return
        if current.get("task_id") != task_id:
            current = {}
        row = {
            "projection_id": source.projection_id,
            "task_id": task_id,
            "phase": phase or current.get("phase") or "running",
            "activity": _bounded_text(activity or current.get("activity"), limit=_ACTIVITY_TEXT_LIMIT_CHARS),
            "started_at": source.started_at,
            "updated_at": time.time(),
        }
        usage = _public_context_usage(context_usage) or _public_context_usage(current.get("context_usage"))
        if usage:
            row["context_usage"] = usage
        rows[thread_id] = row


# LLM: The lock is stored on the shared Gateway agent so all scheduler threads
# serialize updates without creating a second service or durable authority.
# 函数用途: 取得后台 main 活动投影共用的线程锁。
def _main_activity_lock(agent: object) -> threading.Lock:
    lock = getattr(agent, _MAIN_ACTIVITY_LOCK_ATTR, None)
    if lock is not None:
        return lock
    with _MAIN_ACTIVITY_SETUP_LOCK:
        lock = getattr(agent, _MAIN_ACTIVITY_LOCK_ATTR, None)
        if lock is None:
            lock = threading.Lock()
            setattr(agent, _MAIN_ACTIVITY_LOCK_ATTR, lock)
    return lock


# LLM: The mutable mapping is private volatile display state keyed by thread id;
# only bounded copies cross the public activity endpoint.
# 函数用途: 取得或初始化 Gateway 进程内的后台 main 活动表。
def _main_activity_rows(agent: object) -> dict[str, dict[str, object]]:
    rows = getattr(agent, _MAIN_ACTIVITY_STATE_ATTR, None)
    if not isinstance(rows, dict):
        rows = {}
        setattr(agent, _MAIN_ACTIVITY_STATE_ATTR, rows)
    return rows


# LLM: Readback requires the exact active task identity when one is present;
# stale rows from an older task cannot appear under a new active conversation task.
# 函数用途: 读取当前 thread 对应的 main 活动快照，供 TUI/Web 状态接口展示。
def background_main_activity(
    agent: object,
    thread_id: str,
    active_task_ids: set[str],
) -> dict[str, object]:
    lock = _main_activity_lock(agent)
    with lock:
        row = dict(_main_activity_rows(agent).get(str(thread_id or ""), {}))
    task_id = str(row.get("task_id") or "").strip()
    if not row or (task_id and active_task_ids and task_id not in active_task_ids):
        return {}
    public = {
        "task_id": task_id,
        "phase": _bounded_text(row.get("phase"), limit=40),
        "activity": _bounded_text(row.get("activity"), limit=_ACTIVITY_TEXT_LIMIT_CHARS),
        "started_at": max(0.0, _safe_float(row.get("started_at"))),
        "updated_at": max(0.0, _safe_float(row.get("updated_at"))),
    }
    if usage := _public_context_usage(row.get("context_usage")):
        public["context_usage"] = usage
    return public


# LLM: 仅复用现有 main 展示行，冷读取不初始化投影；精确 task 和当前绑定时间过滤旧阶段，不读 activity 正文。
# 函数用途: 给模型采用状态提供无正文的当前阶段；缺失、旧任务或绑定前的阶段保持未知。
def main_activity_metadata(agent: object, thread_id: str, *, task_id: str, bound_at: float) -> dict:
    lock = getattr(agent, _MAIN_ACTIVITY_LOCK_ATTR, None)
    rows = getattr(agent, _MAIN_ACTIVITY_STATE_ATTR, None)
    if lock is None or not isinstance(rows, dict) or not task_id:
        return {}
    with lock:
        row = rows.get(thread_id) or {}
        if row.get("task_id") != task_id or float(row.get("updated_at") or 0) < bound_at:
            return {}
        phase = row.get("phase")
        return {"phase": phase, "updated_at": row.get("updated_at")} if phase in _MAIN_ACTIVITY_LIVE_PHASES else {}


# LLM: ConversationAgentActivity is an immutable, display-only projection. Lifecycle
# decisions must continue to read ThreadTaskLink and SubAgentTask, never this snapshot.
# 类用途: 汇总活跃主任务和子代理，另存不依赖任务是否活跃的最近上下文展示。
@dataclass(frozen=True)
class ConversationAgentActivity:
    active_task_count: int = 0
    compact_count: int = 0
    main_activity: dict[str, object] | None = None
    context_usage: dict[str, object] | None = None
    model_metrics: dict[str, object] | None = None
    context_usage_projection_ok: bool = True
    goals: tuple[dict[str, object], ...] = ()
    subagents: tuple[dict[str, object], ...] = ()
    task_progress_items: tuple[dict[str, object], ...] = ()
    task_progress_generation_id: str = ""
    task_progress_plan_revision: int = 0
    hidden_subagent_count: int = 0
    active_task_projection_ok: bool = True
    goal_projection_ok: bool = True
    subagent_projection_ok: bool = True
    task_progress_projection_ok: bool = True
    warnings: tuple[str, ...] = ()

    # LLM: JSON output contains only bounded public fields; canonical task/run
    # records and load errors remain in their existing stores.
    # 函数用途: 生成 Gateway 有界投影，空上下文表示没有本代快照，不表示上下文被删除。
    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": _SCHEMA_VERSION,
            "active_task_count": max(0, int(self.active_task_count or 0)),
            "compact_count": max(0, int(self.compact_count or 0)),
            "main_activity": dict(self.main_activity or {}),
            "context_usage": dict(self.context_usage or {}),
            "model_metrics": dict(self.model_metrics or {}),
            "context_usage_projection_ok": self.context_usage_projection_ok,
            "goals": [dict(row) for row in self.goals],
            "subagents": [dict(row) for row in self.subagents],
            "task_progress_items": [dict(row) for row in self.task_progress_items],
            "task_progress_generation_id": str(self.task_progress_generation_id or ""),
            "task_progress_plan_revision": max(
                0,
                int(self.task_progress_plan_revision or 0),
            ),
            "hidden_subagent_count": max(0, int(self.hidden_subagent_count or 0)),
            "active_task_projection_ok": bool(self.active_task_projection_ok),
            "goal_projection_ok": bool(self.goal_projection_ok),
            "subagent_projection_ok": bool(self.subagent_projection_ok),
            "task_progress_projection_ok": bool(self.task_progress_projection_ok),
            "subagent_projection_warnings": list(self.warnings),
        }


# LLM: 空闲和活动页共用同一会话数值与目标读取，不因 active link 缺失丢失统计。
# 函数用途: 读取无运行副作用的公共显示部分，避免两个分支分别维护重复字段。
def _conversation_display_state(
    store: object, thread_id: str, thread_snapshot: tuple[object | None, list[str]],
) -> tuple[ConversationAgentActivity, list[str], list[str]]:
    compact_count, context_usage, compact_warnings = _conversation_context_state(
        store, thread_id, thread_snapshot=thread_snapshot)
    thread, _warnings = thread_snapshot
    goals, goal_warnings = _conversation_goal_rows(store, thread_id)
    try:
        metrics = public_model_metrics(getattr(thread, 'model_metrics', None))
    except (OSError, RuntimeError, TypeError, ValueError):
        metrics = {}
    return ConversationAgentActivity(
        compact_count=compact_count,
        context_usage=context_usage,
        model_metrics=metrics,
        context_usage_projection_ok=not compact_warnings,
        goals=tuple(goals),
        goal_projection_ok=not goal_warnings,
    ), compact_warnings, goal_warnings


# LLM: This is the single read adapter from conversation task identity to direct
# child run activity. It must not infer roots from prompt text or expose descendants
# outside the active, already-authenticated thread.
# 函数用途: 读取会话及直属子代理的状态，空闲也返回同代上下文数字，不启动或延长任务。
def conversation_agent_activity(
    agent: object,
    store: object,
    thread_id: str,
    *,
    display_thread: object | None = None,
) -> ConversationAgentActivity:
    # 只复用调用方本拍已核的展示记录；任务/claim/progress授权仍走原独立读口。
    thread_snapshot = (
        (display_thread, [])
        if display_thread is not None and getattr(display_thread, "thread_id", None) == thread_id
        else _conversation_display_thread(store, thread_id)
    )
    thread, _thread_warnings = thread_snapshot
    display, compact_warnings, goal_warnings = _conversation_display_state(store, thread_id, thread_snapshot)
    active_links, link_warnings = _active_task_links(store, thread_id)
    workspace_task_id = str(getattr(thread, 'workspace_task_id', '') or '').strip()
    [
        str(getattr(link, "task_id", "") or "").strip() for link in active_links
    ]
    display_links = list(active_links)
    if not display_links:
        retained_link, retained_warnings = _retained_workspace_task_link(store, thread_id, thread_snapshot)
        link_warnings.extend(retained_warnings)
        if retained_link is not None:
            display_links.append(retained_link)
    display_task_ids = [
        str(getattr(link, "task_id", "") or "").strip() for link in display_links
    ]
    if not display_task_ids:
        return replace(
            display,
            active_task_count=0,
            active_task_projection_ok=not link_warnings,
            warnings=tuple(
                dict.fromkeys((*link_warnings, *goal_warnings, *compact_warnings))
            ),
        )

    rows, run_warnings = _direct_subagent_rows(
        agent,
        set(display_task_ids),
        conversation_store=store,
    )
    main_activity = _conversation_main_activity(
        agent,
        thread_id,
        active_links,
        workspace_task_id=workspace_task_id,
    )
    live_task_ids, execution_warnings = _live_activity_task_ids(
        agent,
        store,
        thread_id,
        active_links,
        rows,
        main_activity,
        subagent_projection_ok=not run_warnings,
    )
    (
        progress_items,
        progress_generation_id,
        progress_plan_revision,
        progress_warnings,
    ) = _task_progress_items_from_links(
        agent,
        display_links,
        preferred_task_id=workspace_task_id,
        hidden_item_ids=_row_run_ids(rows),
    )
    if _todo_panel_should_collapse(display_links, rows):
        progress_items = ()
    visible = rows[:_MAX_PROJECTED_SUBAGENTS_COUNT]
    return replace(
        display,
        active_task_count=len(live_task_ids),
        main_activity=main_activity,
        subagents=tuple(visible),
        task_progress_items=progress_items,
        task_progress_generation_id=progress_generation_id,
        task_progress_plan_revision=progress_plan_revision,
        hidden_subagent_count=max(0, len(rows) - len(visible)),
        active_task_projection_ok=not link_warnings,
        subagent_projection_ok=not run_warnings,
        task_progress_projection_ok=not progress_warnings,
        warnings=tuple(
            dict.fromkeys(
                (
                    *link_warnings,
                    *goal_warnings,
                    *run_warnings,
                    *execution_warnings,
                    *progress_warnings,
                    *compact_warnings,
                )
            )
        ),
    )


# LLM: 已结束任务仍保留子代理名册供进入查看，但不再把模型未勾选的旧 Todo 画成"正在做"：
#   只有在**这个任务确实没有在跑的子代理**时才收起面板。链接结束 ≠ 计划结束——用户在主代理收尾时
#   插话问进度，该轮 link 会立刻变非活跃，但子代理还在跑；若此时收起面板，用户看到的就是"计划消失了"
#   （2026-09-11 真机）。渲染器已有 active_execution/"待继续"表达"不闪动"，不需要靠清空面板表达。
#   判据只看结构化行状态，不读正文。
# 函数用途: 判断 Todo 面板是否应当收起（全部展示链接终态且没有在跑的子代理）。
def _todo_panel_should_collapse(display_links: list[object], rows: list[dict[str, object]]) -> bool:
    if not display_links or not all(_task_link_is_inactive(link) for link in display_links):
        return False
    return not any(
        str(row.get("status") or "").strip().upper() not in SUBAGENT_ENDED_STATUSES
        for row in rows
    )


# LLM: Goal rows are a bounded owner-facing projection of exact ThreadGoal
# records. They are display data only: the TUI must never use these rows to
# schedule, pause, resume, or complete a goal.
# 函数用途: 读取当前会话尚未完成的 Goal，供底部状态行和只读详情展示。
def _conversation_goal_rows(
    store: object,
    thread_id: str,
) -> tuple[list[dict[str, object]], list[str]]:
    loader = getattr(getattr(store, 'goals', None), 'list_report', None)
    if not callable(loader):
        # Embedded/legacy read adapters may intentionally omit Goal support;
        # absence means no projection, while an available loader that fails is
        # a real authoritative-read warning and must retain the prior TUI row.
        return [], []
    try:
        raw_goals, load_error = loader(str(thread_id or ""))
    except Exception:
        return [], ["conversation_goal_projection_unavailable"]
    if load_error:
        return [], ["conversation_goal_projection_load_error"]
    elapsed_reader = getattr(getattr(store, "goal_clock", None), "current_time_seconds", None)
    rows: list[dict[str, object]] = []
    for goal in list(raw_goals or []):
        status = str(getattr(goal, "status", "") or "").strip().lower()
        goal_id = str(getattr(goal, "goal_id", "") or "").strip()
        if not goal_id or status == "complete":
            continue
        try:
            elapsed = (
                float(elapsed_reader(goal))
                if callable(elapsed_reader)
                else float(getattr(goal, "time_used_seconds", 0.0) or 0.0)
            )
        except Exception:
            elapsed = float(getattr(goal, "time_used_seconds", 0.0) or 0.0)
        token_budget = getattr(goal, "token_budget", None)
        duration_seconds = getattr(goal, "duration_seconds", None)
        row: dict[str, object] = {
            "goal_id": goal_id,
            "revision": max(1, int(getattr(goal, "revision", 1))),
            "name": _bounded_text(getattr(goal, "name", ""), limit=240),
            "objective": _bounded_text(
                getattr(goal, "objective", ""),
                limit=_GOAL_OBJECTIVE_TEXT_LIMIT_CHARS,
            ),
            "status": status,
            "tokens_used": max(0, int(getattr(goal, "tokens_used", 0) or 0)),
            "time_used_seconds": max(0, int(elapsed)),
            "created_at": max(0.0, _safe_float(getattr(goal, "created_at", 0.0))),
            "updated_at": max(0.0, _safe_float(getattr(goal, "updated_at", 0.0))),
        }
        if token_budget is not None:
            row["token_budget"] = max(1, int(token_budget))
        if duration_seconds is not None:
            row["duration_seconds"] = max(1, int(duration_seconds))
        rows.append(row)
    rows.sort(key=lambda item: (float(item.get("created_at") or 0.0), str(item["goal_id"])))
    return rows[:_MAX_PROJECTED_GOALS_COUNT], []


# LLM: TUI liveness follows the active-turn boundary, not the resumable
# ThreadTaskLink index. Exact thread claims/policies, nonterminal direct children,
# and a volatile live main phase may keep a row active; a waiting row plus a fully
# terminal child roster must become idle without mutating the durable task link.
# 函数用途: 判断哪些主任务此刻真有执行器或未结束子代理，避免任务记录仍 active 时底部永久闪 Working。
def _live_activity_task_ids(
    agent: object,
    store: object,
    thread_id: str,
    active_links: list[object],
    rows: list[dict[str, object]],
    main_activity: dict[str, object],
    *,
    subagent_projection_ok: bool,
) -> tuple[set[str], list[str]]:
    del agent
    active_ids = {
        str(getattr(link, "task_id", "") or "").strip()
        for link in active_links
        if str(getattr(link, "task_id", "") or "").strip()
    }
    if not active_ids:
        return set(), []

    warnings: list[str] = []
    execution_ids: set[str] = set()
    execution_state_known = False
    execution_reader_available = callable(
        getattr(getattr(store, 'progress', None), 'list_report', None)
    ) and callable(getattr(getattr(store, "claims", None), "load_report", None))
    try:
        if not execution_reader_available:
            raise AttributeError("conversation execution readers unavailable")
        from .task_promotion import conversation_thread_execution_state

        state = conversation_thread_execution_state(store, thread_id)
        execution_state_known = state.get("state_available") is True
        raw_running = state.get("running_task_ids")
        if isinstance(raw_running, list | tuple | set):
            execution_ids.update(
                str(item).strip() for item in raw_running if str(item).strip()
            )
        if execution_reader_available and not execution_state_known:
            warnings.append("conversation_execution_state_unavailable")
    except Exception:
        if execution_reader_available:
            warnings.append("conversation_execution_state_unavailable")

    live_ids = active_ids & execution_ids
    for row in rows:
        status = str(row.get("status") or "").strip().upper()
        if task_status_in(status, SUBAGENT_ENDED_STATUSES):
            continue
        root_task_id = str(row.get("root_task_id") or "").strip()
        if root_task_id in active_ids:
            live_ids.add(root_task_id)

    main_task_id = str(main_activity.get("task_id") or "").strip()
    main_phase = str(main_activity.get("phase") or "").strip().lower()
    if main_task_id in active_ids and main_phase in _MAIN_ACTIVITY_LIVE_PHASES:
        live_ids.add(main_task_id)

    # A broken child or execution projection must not falsely announce idle.
    # Real ConversationStore reads are exact; lightweight test/legacy adapters
    # intentionally keep the previous conservative behavior.
    if not execution_state_known or not subagent_projection_ok:
        live_ids.update(active_ids)
    return live_ids, warnings


# LLM: The main row is bound to ConversationThread.workspace_task_id, which is the
# current user turn's canonical root. Child links and an older volatile sink row may
# never replace its identity or clock; live turn start wins over persisted run activation,
# then legacy link creation. All clocks remain structured display-only facts.
# 函数用途: 组合当前主任务的实时阶段与持久起点，让新回合和 Gateway 重启后计时仍然正确。
def _conversation_main_activity(
    agent: object,
    thread_id: str,
    active_links: list[object],
    *,
    workspace_task_id: str,
) -> dict[str, object]:
    active_by_id = {
        str(getattr(link, "task_id", "") or "").strip(): link
        for link in active_links
        if str(getattr(link, "task_id", "") or "").strip()
    }
    current_link = active_by_id.get(str(workspace_task_id or "").strip())
    allowed_task_ids = (
        {str(workspace_task_id).strip()}
        if current_link is not None
        else set(active_by_id)
    )
    if not allowed_task_ids:
        return {}
    row = background_main_activity(agent, thread_id, allowed_task_ids)
    if current_link is None:
        return row
    candidates = (
        _safe_float(row.get("started_at")),
        thread_task_run_started_at(current_link),
        _safe_float(getattr(current_link, "created_at", 0.0)),
    )
    started_at = next((value for value in candidates if math.isfinite(value) and value > 0), 0.0)
    return {
        "task_id": str(workspace_task_id).strip(),
        "phase": _bounded_text(row.get("phase"), limit=40) or "waiting",
        "activity": (
            _bounded_text(row.get("activity"), limit=_ACTIVITY_TEXT_LIMIT_CHARS)
            or "等待后续事件"
        ),
        "started_at": started_at,
        "updated_at": max(started_at, _safe_float(row.get("updated_at"))),
        **(
            {"context_usage": dict(row["context_usage"])}
            if isinstance(row.get("context_usage"), dict)
            else {}
        ),
    }


# LLM: Child detail is a bounded owner-facing projection over one exact canonical
# run. The exact delegated goal is the first user-message source; the roster-only
# description must never replace it. This reader cannot authorize or mutate a run.
# 函数用途: 返回子代理详情页的完整派工要求、状态、直属下级、上下文、过程事件和最终回复。
def conversation_agent_view(
    agent: object,
    store: object,
    run_id: str,
    *,
    after: int = 0,
) -> dict[str, object]:
    selected = str(run_id or "").strip()
    manager = getattr(agent, "subagents", None)
    if manager is None or not selected:
        raise FileNotFoundError(selected or "subagent")
    task = manager.load(selected)
    context_state = _subagent_context_state(task, store)
    row = _subagent_row(agent, task, conversation_store=store, context_state=context_state)
    rows, warnings = _child_subagent_rows(
        agent,
        task,
        conversation_store=store,
    )
    (
        progress_items,
        progress_generation_id,
        progress_plan_revision,
        progress_warnings,
    ) = _task_progress_items_for_run(
        agent,
        selected,
        hidden_item_ids=_row_run_ids(rows),
    )
    transcript = read_agent_transcript_events(
        agent,
        run_id=selected,
        after=after,
    )
    thread_id = str(getattr(task, "agent_thread_id", "") or "").strip()
    goals, goal_warnings = _conversation_goal_rows(store, thread_id)
    (
        final_response,
        final_response_request_id,
        final_response_message_id,
        history_warnings,
    ) = _agent_final_response(store, thread_id)
    status = str(getattr(task, "status", "") or "").strip().upper()
    terminal = task_status_in(status, SUBAGENT_ENDED_STATUSES)
    transcript_warnings = (
        ["agent_transcript_load_error"] if transcript.get("load_errors") else []
    )
    return {
        "schema_version": "conversation_agent_view.v2",
        "ok": True,
        "thread_id": thread_id,
        "agent": {
            **row,
            "goal": _public_agent_text(
                getattr(task, "goal", "") or getattr(task, "description", ""),
                limit=_AGENT_PROMPT_TEXT_LIMIT_CHARS,
            ),
            "activity": _subagent_current_activity(
                task,
                lifecycle_phase=str(row.get("lifecycle_phase") or ""),
            ),
            "context_usage": context_state[1],
            "model_metrics": model_metrics_from_thread(store, thread_id),
        },
        "terminal": terminal,
        "children": rows[:_MAX_PROJECTED_SUBAGENTS_COUNT],
        "goals": goals,
        "goal_projection_ok": not goal_warnings,
        "hidden_child_count": max(0, len(rows) - _MAX_PROJECTED_SUBAGENTS_COUNT),
        "task_progress_items": list(progress_items),
        "task_progress_generation_id": progress_generation_id,
        "task_progress_plan_revision": progress_plan_revision,
        "transcript_events": list(transcript.get("events") or []),
        "event_cursor": max(0, _safe_int(transcript.get("cursor"))),
        "events_truncated": bool(transcript.get("truncated")),
        # 运行中的历史 assistant 段可能只是 Compact 前一轮，不能冒充当前任务 final。
        "final_response": final_response if terminal else "",
        "final_response_message_id": final_response_message_id if terminal else "",
        # typed transcript 和兜底 final 都指向同一个模型 request；TUI 必须按
        # 这个结构化身份归并，不能拿自然语言正文猜是不是重复。
        "final_response_request_id": (
            f"bg-agent:{selected}:{final_response_request_id}"
            if terminal and final_response and final_response_request_id
            else ""
        ),
        "warnings": list(
            dict.fromkeys(
                (
                    *warnings,
                    *progress_warnings,
                    *history_warnings,
                    *goal_warnings,
                    *transcript_warnings,
                )
            )
        ),
    }


# LLM: generation 与数值从同一 thread 读取，旧代快照不得配上新代数；不从累计用量或活动文字推断。
# 函数用途: 一次读取会话压缩次数及其最近上下文数字，空闲和重启后使用同一权威记录。
def _conversation_context_state(
    store: object,
    thread_id: str,
    *,
    thread_snapshot: tuple[object | None, list[str]] | None = None,
) -> tuple[int, dict[str, object], list[str]]:
    thread, warnings = (_conversation_display_thread(store, thread_id)
                        if thread_snapshot is None else thread_snapshot)
    count = max(0, _safe_int(getattr(thread, "compact_generation", 0)))
    return count, context_usage_from_thread(thread) if thread is not None else {}, warnings


def _conversation_display_thread(store: object, thread_id: str) -> tuple[object | None, list[str]]:
    """只读一次展示事实；未知不借坏对象选任务，原执行未知不降级。"""
    loader = getattr(getattr(store, 'threads', None), 'load_report', None)
    if not callable(loader):
        return None, []
    try:
        thread, load_error = loader(thread_id)
    except Exception:
        return None, ["conversation_thread_unavailable"]
    if load_error or (getattr(thread, 'thread_id', thread_id) != thread_id):
        return None, ["conversation_thread_load_error"]
    return thread, []


# LLM: active_task_ids is only a resumability index; every returned row is
# filtered through its authoritative ThreadTaskLink status before projection.
# 函数用途: 找出当前 thread 中状态仍为 active 的主任务记录。
def _active_task_links(store: object, thread_id: str) -> tuple[list[object], list[str]]:
    try:
        links, load_errors = store.tasks.active_report(thread_id)
    except Exception:
        return [], ["conversation_task_links_unavailable"]
    active = [
        link
        for link in links
        if str(getattr(link, "status", "") or "").strip().lower()
        == THREAD_TASK_LINK_ACTIVE_STATUS
        if str(getattr(link, "task_id", "") or "").strip()
    ]
    warnings = ["conversation_task_link_load_error"] if load_errors else []
    deduplicated = {
        str(getattr(link, "task_id", "") or "").strip(): link for link in active
    }
    return list(deduplicated.values()), warnings


# LLM: Completed child rows remain discoverable through the thread's canonical
# workspace_task_id only when its task link belongs to this exact thread. This
# is a read projection and cannot reactivate an inactive link.
# 函数用途: 主任务结束后保留最近一次任务的子代理名册，供方向键进入查看历史。
def _retained_workspace_task_link(
    store: object,
    thread_id: str,
    thread_snapshot: tuple[object | None, list[str]],
) -> tuple[object | None, list[str]]:
    thread, thread_warnings = thread_snapshot
    link_loader = getattr(getattr(store, 'tasks', None), 'load_report', None)
    if not callable(link_loader):
        return None, []
    task_id = str(getattr(thread, "workspace_task_id", "") or "").strip()
    if not task_id:
        return None, list(thread_warnings)
    try:
        link, link_error = link_loader(task_id)
    except Exception:
        return None, ["conversation_task_link_load_error"]
    if (
        link is None
        or str(getattr(link, "thread_id", "") or "").strip()
        != str(thread_id or "").strip()
    ):
        return None, ["conversation_workspace_task_mismatch"]
    warnings = []
    if thread_warnings or link_error:
        warnings.append("conversation_task_link_load_error")
    return link, warnings


# LLM: Todo visibility follows only the typed ConversationTaskLink lifecycle. This presentation
# helper never closes ledger rows, accepts task quality, or infers completion from assistant prose.
# 函数用途: 判断任务链接是否已结束，以便终态仍保留子代理名册但收起误导性的活动清单。
def _task_link_is_inactive(link: object) -> bool:
    return (
        str(getattr(link, "status", "") or "").strip().lower()
        in THREAD_TASK_LINK_INACTIVE_STATUSES
    )


# LLM: The ConversationThread workspace_task_id is the canonical Todo owner when
# it matches an active link. Child links share the thread but must never replace
# the root ledger merely because they were created later. Rows still come only
# from task_progress.v1 and are reduced to stable display fields.
# 函数用途: 按会话明确登记的主任务选择权威进度账本，再压成 TUI 可展示的清单。
def _task_progress_items_from_links(
    agent: object,
    links: list[object],
    *,
    preferred_task_id: str = "",
    hidden_item_ids: set[str] | None = None,
) -> tuple[tuple[dict[str, object], ...], str, int, list[str]]:
    candidates = [link for link in links if link is not None]
    if not candidates:
        return (), "", 0, []
    preferred = str(preferred_task_id or "").strip()
    link = next(
        (
            item
            for item in candidates
            if preferred
            and str(getattr(item, "task_id", "") or "").strip() == preferred
        ),
        None,
    )
    if link is None:
        link = max(
            candidates,
            key=lambda item: _safe_float(getattr(item, "created_at", 0.0)),
        )
    task_path = str(getattr(link, "task_path", "") or "").strip()
    owner_root = _owner_runtime_root(agent)
    if not task_path or owner_root is None:
        return (), "", 0, []
    ledger_id = task_path_progress_ledger_id(task_path)
    progress, load_error = read_task_progress_report(owner_root, ledger_id)
    if load_error:
        return (), "", 0, ["task_progress_load_error"]
    raw_items = task_progress_display_items(progress) if isinstance(progress, dict) else None
    if not isinstance(raw_items, list | tuple):
        return (), "", 0, []
    generation_id, plan_revision = task_progress_display_identity(progress)
    hidden = hidden_item_ids or set()
    rows: list[dict[str, object]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        item_id = _bounded_text(item.get("id"), limit=128)
        if not item_id or item_id in hidden:
            continue
        rows.append(
            {
                "id": item_id,
                "title": _bounded_text(item.get("title"), limit=_ACTIVITY_TEXT_LIMIT_CHARS),
                "status": _bounded_text(item.get("status"), limit=32) or "pending",
            }
        )
        if len(rows) >= _MAX_PROJECTED_PROGRESS_ITEMS_COUNT:
            break
    return tuple(rows), generation_id, plan_revision, []


# LLM: Child identity joins are exact run-id joins. This helper must never use
# descriptions, goals, titles, roles, or status prose to decide Todo visibility.
# 函数用途: 从直属子代理展示行提取精确 run_id，供 Todo 视图去掉重复的自动派工项。
def _row_run_ids(rows: list[dict[str, object]]) -> set[str]:
    return {
        str(row.get("run_id") or "").strip()
        for row in rows
        if str(row.get("run_id") or "").strip()
    }


# LLM: Owner root lookup follows the same structured home/root fallback as the
# progress tool but remains read-only and never creates directories.
#   S4-5n：规范解析经 resolve_directory_cached 复用（输入与缓存规范路径须解析到同一目录 (dev, ino)，否则重解析），
#   结果与 Path.expanduser().resolve(strict=False) 相同，轮询不再逐级 lstat。
# 函数用途: 找到 task_progress 账本所在的 owner 根目录。
def _owner_runtime_root(agent: object) -> Path | None:
    from ..io.verified_read_cache import resolve_directory_cached

    owner_home = getattr(getattr(agent, "home_paths", None), "owner_home_dir", None)
    root = owner_home or getattr(agent, "root", None)
    return resolve_directory_cached(root) if root else None


# LLM: Direct-child selection uses only root/parent/depth fields from canonical
# SubAgentTask rows. A grandchild remains visible through its own parent surface,
# not flattened into the main user's default list.
# 函数用途: 从子代理权威账中挑出当前主任务的直属子代理并生成有界展示行。
def _direct_subagent_rows(
    agent: object,
    root_task_ids: set[str],
    *,
    conversation_store: object | None = None,
) -> tuple[list[dict[str, object]], list[str]]:
    tasks, warnings = _related_subagent_tasks(
        agent,
        root_task_ids=root_task_ids,
        parent_run_ids=root_task_ids,
        depth=1,
    )
    if tasks is None:
        return [], warnings

    selected: list[object] = []
    for task in tasks:
        root_id = str(getattr(task, "root_id", "") or "").strip()
        parent_id = str(getattr(task, "parent_id", "") or "").strip()
        depth = _safe_int(getattr(task, "depth", 0))
        if root_id not in root_task_ids:
            continue
        if parent_id not in root_task_ids or depth != 1:
            continue
        selected.append(task)
    selected.sort(key=_subagent_sort_key)
    rows = [
        _subagent_row(agent, task, conversation_store=conversation_store)
        for task in selected
    ]
    return rows, warnings


# LLM: A detail page lists only exact children of the selected run and preserves
# the canonical root/depth relationship; it never flattens descendants by name.
# 函数用途: 读取一个子代理自己直接创建的下级，供递归进入详情页。
def _child_subagent_rows(
    agent: object,
    parent: object,
    *,
    conversation_store: object | None = None,
) -> tuple[list[dict[str, object]], list[str]]:
    parent_id = str(getattr(parent, "id", "") or "").strip()
    root_id = str(getattr(parent, "root_id", "") or parent_id).strip()
    depth = max(0, _safe_int(getattr(parent, "depth", 0))) + 1
    tasks, warnings = _related_subagent_tasks(
        agent,
        root_task_ids={root_id},
        parent_run_ids={parent_id},
        depth=depth,
    )
    if tasks is None:
        return [], warnings
    selected = [
        task
        for task in tasks
        if str(getattr(task, "parent_id", "") or "").strip() == parent_id
        and str(getattr(task, "root_id", "") or "").strip() == root_id
        and _safe_int(getattr(task, "depth", 0)) == depth
    ]
    selected.sort(key=_subagent_sort_key)
    return [
        _subagent_row(agent, task, conversation_store=conversation_store)
        for task in selected
    ], warnings


# LLM: SQLite 只按 root/parent/depth 选 ID，持久层仍回读 canonical；生产投影不可用时保持未知。
# 只有未提供精确读口的旧适配器保留兼容行为，不以正文、名称或状态文案决定范围。
#   S4-5n：把 local_store 交给索引读取，原生 LocalStore 读口可复用已核读结果；canonical 逐 ID 重读不变。
# 函数用途: 先按结构化父子关系查索引，再只读取命中的子代理，避免每个 TUI 快照复制全部历史 run。
def _related_subagent_tasks(
    agent: object,
    *,
    root_task_ids: set[str],
    parent_run_ids: set[str],
    depth: int,
) -> tuple[list[object] | None, list[str]]:
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return None, ["subagent_manager_unavailable"]
    local_store = getattr(manager, "local_store", None)
    tree_reader = getattr(local_store, "list_agent_tree", None)
    selected_reader = getattr(manager, "list_runs_by_ids_report", None)
    if callable(selected_reader):
        if not callable(tree_reader):
            return None, ["subagent_runs_unavailable"]
        try:
            selected_ids = _indexed_related_run_ids(
                tree_reader,
                root_task_ids=root_task_ids,
                parent_run_ids=parent_run_ids,
                depth=depth,
                projection_store=local_store,
            )
            report = selected_reader(selected_ids)
            tasks = list(report.runs or ())
            load_errors = list(getattr(report, "load_errors", ()) or ())
            return tasks, (["subagent_run_load_error"] if load_errors else [])
        except Exception as exc:
            # 索引读口已装配时，读失败只把本次子代理投影标为未知；被动轮询绝不退回全历史扫描。
            # 目录权限需属主修复时另附类型化原因，界面据此给出可执行的下一步而不是无限重试。
            return None, ["subagent_runs_unavailable", *_projection_repair_warning(exc),
                          *_projection_transient_warning(exc)]
    return _all_subagent_tasks(agent)


# LLM: 只认只读门抛出的结构化 reason（原异常或其包装/原因链），不解析异常文案。
# 函数用途: 子代理树读口因投影目录权限过宽被拒时返回类型化告警码。
def _projection_repair_warning(exc: BaseException) -> list[str]:
    for error in (exc, exc.__cause__):
        if getattr(error, "reason", None) == "projection_permission_repair_required":
            return ["projection_permission_repair_required"]
    return []


# LLM: 与上面一样只认结构化字段：原异常或原因链上是可重试的只读投影不可用或运行库延期时，追加瞬态告警码，并用
#   固定前缀附上原因码（只收小写码字，其余记 unspecified）。不可重试的保持原样，异常文案一律不解析。
# 函数用途: 子代理树读口遇可重试的瞬态读失败时返回类型化告警码与原因码。
def _projection_transient_warning(exc: BaseException) -> list[str]:
    from ..io.readonly_sqlite import ProjectionReadUnavailableError
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    for error in (exc, exc.__cause__):
        if isinstance(error, (ProjectionReadUnavailableError, RuntimeDatabaseDeferred)) and error.retryable is True:
            reason = error.reason if isinstance(error.reason, str) and _REASON_CODE.fullmatch(error.reason) else ""
            return [PROJECTION_TRANSIENT_WARNING, PROJECTION_REASON_PREFIX + (reason or "unspecified")]
    return []


# 函数用途: 用父运行索引只读直属关系，所有根共用一次原生只读核验，不读孙辈正文或汇总。
def _direct_tree_rows(store, roots, parents, depth):
    from ..local_storage.control_plane_models import AgentRunRecord, AgentTreeReport

    with store._passive_connection() as conn:
        rows = conn.execute(
            "SELECT root_task_id,parent_run_id,depth,run_id FROM legacy_agent_runs "
            "WHERE parent_run_id IN (SELECT value FROM json_each(?)) AND depth=? "
            "AND +root_task_id IN (SELECT value FROM json_each(?)) "
            "ORDER BY root_task_id,created_at,run_id", (json.dumps(parents), depth, json.dumps(roots)),
        ).fetchall()
    grouped = {root: [] for root in roots}
    for root, parent, level, run in rows:
        grouped[root].append(AgentRunRecord(run_id=run, root_task_id=root, parent_run_id=parent, depth=level))
    return tuple((root, _tree_run_rows(AgentTreeReport(root, runs))) for root, runs in grouped.items())


# 函数用途: 从一个或多个根任务索引中收集符合父级和层级条件的唯一子代理 id。
def _indexed_related_run_ids(
    tree_reader: object,
    *,
    root_task_ids: set[str],
    parent_run_ids: set[str],
    depth: int,
    projection_store: object | None = None,
) -> list[str]:
    roots = sorted(root_task_ids)
    projection = _verified_tree_projection(projection_store, tree_reader)
    if projection is None:
        rows_by_root = {root_id: _tree_run_rows(tree_reader(root_id)) for root_id in roots}
    else:
        from ..io.verified_read_cache import read_verified_projection_keys

        db_path, store_root = projection
        group = tuple(roots)
        parents = tuple(sorted(parent_run_ids))
        rows_by_root = dict(read_verified_projection_keys(
            db_path, (group,),
            lambda keys: _direct_tree_rows(projection_store, keys, parents, depth),
            scope=("legacy_agent_tree", str(store_root), parents, depth),
        )[group])
    selected: list[str] = []
    for root_id in roots:
        selected.extend(
            _indexed_run_ids_for_root(
                rows_by_root[root_id],
                root_id=root_id,
                parent_run_ids=parent_run_ids,
                depth=depth,
            )
        )
    return list(dict.fromkeys(selected))


# LLM: 只认原生实现：读口须是该 LocalStore 实例上未被替换的 list_agent_tree 绑定方法，且类上的 list_agent_tree 与
#   _passive_connection 都是原 mixin 实现、库与根是绝对路径；否则返回 None（调用方逐根直读，不缓存）。
# 函数用途: 判断子代理树读口能否使用已核读结果复用，返回 (库路径, 存储根) 或 None。
def _verified_tree_projection(local_store: object, tree_reader: object) -> tuple[Path, Path] | None:
    if local_store is None:
        return None
    from ..local_storage.control_plane import LocalStoreControlPlaneMixin
    from ..local_storage.schema import LocalStoreSchemaMixin

    cls = type(local_store)
    if (getattr(tree_reader, "__self__", None) is not local_store
            or getattr(tree_reader, "__func__", None) is not LocalStoreControlPlaneMixin.list_agent_tree
            or getattr(cls, "list_agent_tree", None) is not LocalStoreControlPlaneMixin.list_agent_tree
            or getattr(cls, "_passive_connection", None) is not LocalStoreSchemaMixin._passive_connection):
        return None
    db_path = getattr(local_store, "db_path", None)
    store_root = getattr(local_store, "root", None)
    if not isinstance(db_path, Path) or not isinstance(store_root, Path):
        return None
    if not db_path.is_absolute() or not store_root.is_absolute():
        return None
    return db_path, store_root


# LLM: Index records are reduced to typed (root, parent, depth, run) fields only; display names,
# task prose, status labels, and paths never enter the cached rows or select a child relation.
# 函数用途: 把一份子代理树报告压成不可变的结构化行，供筛选与已核读结果缓存共用。
def _tree_run_rows(tree: object) -> tuple[tuple[str, str, int, str], ...]:
    return tuple(
        (
            str(getattr(record, "root_task_id", "") or "").strip(),
            str(getattr(record, "parent_run_id", "") or "").strip(),
            _safe_int(getattr(record, "depth", 0)),
            str(getattr(record, "run_id", "") or "").strip(),
        )
        for record in list(getattr(tree, "runs", ()) or ())
    )


# LLM: Index records are matched only by typed root, parent, depth, and run id fields. Display
# names, task prose, status labels, and paths must never select a child relation.
# 函数用途: 在单个根任务的结构化行中筛出指定直属层级的 run id。
def _indexed_run_ids_for_root(
    rows: tuple[tuple[str, str, int, str], ...],
    *,
    root_id: str,
    parent_run_ids: set[str],
    depth: int,
) -> list[str]:
    return [
        run_id
        for record_root, parent_id, record_depth, run_id in rows
        if record_root == root_id and parent_id in parent_run_ids and record_depth == depth and run_id
    ]


# LLM: One bounded report read is shared by root and nested child projections;
# load errors remain explicit warnings and never cause guessed rows.
# 函数用途: 从子代理权威管理器读取一次完整 run 名册，供精确关系过滤。
def _all_subagent_tasks(
    agent: object,
) -> tuple[list[object] | None, list[str]]:
    manager = getattr(agent, "subagents", None)
    if manager is None:
        return None, ["subagent_manager_unavailable"]
    try:
        report_method = getattr(manager, "list_runs_report", None)
        if callable(report_method):
            report = report_method()
            tasks = list(getattr(report, "runs", ()) or ())
            load_errors = list(getattr(report, "load_errors", ()) or ())
        else:
            tasks = list(manager.list_runs())
            load_errors = []
    except Exception:
        return None, ["subagent_runs_unavailable"]
    return tasks, (["subagent_run_load_error"] if load_errors else [])


# LLM: Sorting is presentation-only and reads canonical statuses/timestamps; it
# cannot change dispatch order or lifecycle priority.
# 函数用途: 让运行中和待处理的子代理排在已结束子代理前面。
def _subagent_sort_key(task: object) -> tuple[int, float, str]:
    status = str(getattr(task, "status", "") or "").strip().upper()
    priority = {
        "RUNNING": 0,
        "PENDING": 1,
        "PLANNING": 1,
        "BLOCKED": 2,
        "PAUSED": 2,
    }.get(status, 3)
    created_at = _safe_float(getattr(task, "created_at", 0.0))
    run_id = str(getattr(task, "id", "") or "")
    return priority, created_at, run_id


# LLM: This row exposes one bounded human-facing task description and numeric
# live context usage, but still omits response, tool output, paths, permissions,
# and runtime activity prose. Explicit covers ids support display joins only.
#   failure_label 是失败类型的专属标签（宿主停机中断、额度不足等），由 runner_display_projection 唯一算出；
#   TUI 与 IM 只读这个标量，不在客户端另写失败类型映射；没有专属标签时为空串。
# 函数用途: 生成子代理职责和状态；上下文与 Compact 次数使用同一次 thread 读取，避免混代。
def _subagent_row(
    agent: object,
    task: object,
    *,
    conversation_store: object | None = None,
    context_state: tuple[int, dict[str, object], list[str]] | None = None,
) -> dict[str, object]:
    compact_count, context_usage, _ = context_state if context_state is not None else _subagent_context_state(task, conversation_store)
    status = str(getattr(task, "status", "") or "").strip().upper()
    lifecycle_phase = _subagent_lifecycle_phase(agent, task, status=status)
    return {
        "run_id": str(getattr(task, "id", "") or ""),
        "root_task_id": str(getattr(task, "root_id", "") or ""),
        "parent_run_id": str(getattr(task, "parent_id", "") or ""),
        "depth": max(0, _safe_int(getattr(task, "depth", 0))),
        "name": _bounded_text(
            getattr(task, "agent_name", "") or getattr(task, "role", "") or "subagent",
            limit=80,
        ),
        "role": _bounded_text(getattr(task, "role", ""), limit=80),
        "status": status,
        "lifecycle_phase": lifecycle_phase,
        "failure_label": runner_failure_label(status, getattr(task, "failure_type", ""), capability_resolution=capability_request_resolution(task)),
        "description": _subagent_description(task),
        "attempts": max(0, _safe_int(getattr(task, "runner_attempts", 0))),
        "context_tokens": context_usage.get("current_tokens", 0),
        "context_known": bool(context_usage),
        "compact_count": compact_count,
        "progress_item_ids": _progress_item_ids(task),
        "created_at": max(0.0, _safe_float(getattr(task, "created_at", 0.0))),
        "updated_at": max(0.0, _safe_float(getattr(task, "updated_at", 0.0))),
        "heartbeat_at": max(0.0, _safe_float(getattr(task, "heartbeat_at", 0.0))),
        "ended_at": max(0.0, _safe_float(getattr(task, "ended_at", 0.0))),
        **_replaced_by_fields(task),
    }


# LLM: 网关层（gateway_parts）按分层规则不能直接导入 subagents；这里是它读子代理界面标签的唯一出口，只转调
#   runner_display_projection.runner_display_label，不另写映射。/status 的异常细分用它。
# 函数用途: 返回一个子代理任务当前状态的界面标签（宿主停机中断、额度不足、失败等）。
def subagent_display_label(task: object) -> str:
    return runner_display_label(getattr(task, "status", ""), getattr(task, "failure_type", ""), capability_resolution=capability_request_resolution(task))


# LLM: 仅描述性快照，仍按tuple兼容旧caller；申请清单随同原值传递，不靠可变全局账本或扩大执行权。
# 类用途: 让旧中断调用也携带当时冻结的精确申请编号。
class _ParentCapabilityRequestSnapshot(tuple):
    # LLM: 复制原清单为不可变tuple；不读盘、不获取执行来源，空快照仍等于原空tuple。
    # 函数用途: 构造同时记住父级和申请集合的孩子编号快照。
    def __new__(cls, parent_task_id, requests):
        snapshot = super().__new__(cls, requests)
        snapshot.parent_task_id = parent_task_id
        snapshot.request_items = tuple((run_id, tuple(ids)) for run_id, ids in requests.items())
        return snapshot


# LLM: 显式生命周期桥；新证明只从已冻结库存还原，旧tuple消费者保即时选择，不把UI读取变写入。
# 函数用途: 冻结这次父回合收口允许处理的子代理编号。
def parent_capability_request_snapshot(agent: object, parent_task_id: str, *,
                                       request_ids: dict[str, tuple[str, ...]] | None = None,
                                       selection_boundary=None, workspace=None) -> tuple[str, ...]:
    from ..subagents.capability_request_expiry import select_orphaned_capability_runs
    from ..subagents.model_capabilities import capability_request_counts_as_open

    if selection_boundary is not None:
        from ..subagents.capability_request_expiry import existing_capability_request_snapshot

        selected = existing_capability_request_snapshot(workspace, selection_boundary["children"])
        if request_ids is not None:
            request_ids.update(selected)
        return _ParentCapabilityRequestSnapshot(parent_task_id, selected)
    manager = getattr(agent, "subagents", None)
    if not callable(getattr(manager, "creation_guard", None)) or not callable(getattr(manager, "list_runs_for_root_report", None)):
        return ()
    owner_id = getattr(getattr(agent, "home_paths", None), "owner_id", None)
    with manager.creation_guard():
        report = manager.list_runs_for_root_report(parent_task_id)
        if report.load_errors:
            raise OSError("parent capability request snapshot unavailable")
        selected = {task.id: tuple(request.id for request in task.capability_requests
                                   if capability_request_counts_as_open(request.status))
                    for task in select_orphaned_capability_runs(report.runs, parent_task_id, owner_id=owner_id)}
        selected = {run_id: ids for run_id, ids in selected.items() if ids}
        if request_ids is not None:
            request_ids.update(selected)
        return _ParentCapabilityRequestSnapshot(parent_task_id, selected)


# LLM: 只在原release/creation窗口读原canonical库存；首证明前产生边界，失败显式未知，不能事后用当前孩子补造。
# 函数用途: 为父终态冻结原孩子身份及申请前缀，供live和冷恢复共用。
def parent_capability_request_boundary(agent, parent_task_id, owner_id, *, committed_only=False):
    from ..subagents.capability_request_expiry import capability_request_selection_boundary

    manager = agent.subagents

    def select_boundary():
        report = manager.list_runs_for_root_report(parent_task_id)
        if report.load_errors or (committed_only and (not report.complete or report.pending_ids)):
            raise OSError("parent capability selection boundary unavailable")
        return capability_request_selection_boundary(report.runs, parent_task_id, owner_id)

    if committed_only:
        # 创建闸忙时只读原根库存，不在其他写者下面等待或变更申请。
        return select_boundary()
    root_guard = getattr(manager, "root_creation_guard", None)
    guard = root_guard(parent_task_id) if callable(root_guard) else manager.creation_guard()
    with guard:
        return select_boundary()


# LLM: 只有宿主已确认的父回合终态/中断调用；精确集合及原选择元数据决定写入，不供UI触发。
# 函数用途: 让网关沿conversation边界收口原孩子的未授权申请，不跨层直接导入subagents。
def close_parent_capability_requests(agent: object, parent_task_id: str, *, reason: str,
                                     run_ids: tuple[str, ...],
                                     request_ids: dict[str, tuple[str, ...]] | None = None,
                                     selection_metadata=None) -> list[str]:
    from ..subagents.capability_request_expiry import close_stale_capability_requests

    if not run_ids:
        return []
    if request_ids is None and isinstance(run_ids, _ParentCapabilityRequestSnapshot):
        if run_ids.parent_task_id != parent_task_id:
            raise ValueError("parent capability snapshot identity changed")
        request_ids = dict(run_ids.request_items)
    return close_stale_capability_requests(agent.subagents, parent_task_id=parent_task_id, reason=reason,
                                           run_ids=run_ids, request_ids=request_ids, selection_metadata=selection_metadata)


# LLM: 仅消费已验证的原workspace、精确申请和首证明边界；不初始化Agent/manager，读回未知不当作ack。
# 函数用途: 为Gateway恢复提供既有孩子元数据的领域桥。
def reconcile_parent_capability_requests(workspace, parent_task_id, reason, request_ids, *, read_only=False, selection_metadata=None):
    from ..subagents.capability_request_expiry import (
        close_existing_capability_requests,
        existing_capability_closeout_confirmed,
    )

    if not read_only:
        close_existing_capability_requests(workspace, parent_task_id, reason, request_ids, selection_metadata=selection_metadata)
    return existing_capability_closeout_confirmed(workspace, parent_task_id, request_ids, selection_metadata=selection_metadata)


def persist_creation_root_retirement_intent(workspace, task_store, link) -> None:
    """在原 TaskLink 发布前保存维护定位。仅规范终态可授权删除。"""
    from ..subagents.coordination import creation_root_sidecars_exist
    from ..subagents.services.persistence.run_index import SubagentRunIndex

    if workspace is None or not creation_root_sidecars_exist(workspace, link.task_id):
        return
    # 缺库不会从终态路径重建；有待退役资源时，提示提交失败由原状态更新调用方重试。
    SubagentRunIndex(Path(workspace), read_only=True).readiness()
    SubagentRunIndex(Path(workspace)).defer_creation_root_retirement(
        link.task_id, link.thread_id, link.run_epoch, str(task_store.storage.root.resolve()),
    )


@contextmanager
def _verified_inactive(workspace, task_store, link):
    from ..common.json_io import locked_json_path
    from ..concurrency.lock_order import LockLevel
    from ..subagents.services.persistence.run_index import SubagentRunIndex
    from .task_state import conversation_task_link_is_terminal

    with locked_json_path(task_store.storage.task_path(link.task_id), blocking=False,
                          category=LockLevel.TASK_STORE):
        current, error = task_store.load_report(link.task_id)
        valid = (error is None and current is not None and current.thread_id == link.thread_id
                 and current.run_epoch == link.run_epoch and conversation_task_link_is_terminal(current.status))
        yield valid and not SubagentRunIndex(Path(workspace), read_only=True).creation_root_has_live_references(link.task_id)


def retire_terminal_creation_root(workspace, task_store, link) -> bool:
    """在原业务任务和项目屏障内核验关闭，清退不可再被旧等待者使用的创建锁。"""
    from ..subagents.coordination import retire_subagent_creation_root
    from ..subagents.services.persistence.run_index import SubagentRunIndexUnavailable

    try:
        return retire_subagent_creation_root(
            workspace, link.task_id, verified_inactive=partial(_verified_inactive, workspace, task_store, link),
        )
    except (OSError, SubagentRunIndexUnavailable):
        return False


def close_task_creation_root(workspace, task_store, link) -> None:
    """终态收尾先尝试即时退役，未能退役时保留可重试的维护定位。"""
    import logging
    import sqlite3

    from ..subagents.coordination import creation_root_sidecars_exist
    from ..subagents.services.persistence.run_index import SubagentRunIndexUnavailable

    try:
        # 终态链接已提交。确实没有待收的文件时，不再把它当成退役失败而重新登记。
        if not creation_root_sidecars_exist(workspace, link.task_id):
            return
        if not retire_terminal_creation_root(workspace, task_store, link):
            persist_creation_root_retirement_intent(workspace, task_store, link)
    # keep: CREATION_ROOT_RETIREMENT_DEFERRED 终态已成立，保留创建锁与提交前的退役定位供维护复核。
    except (OSError, sqlite3.Error, SubagentRunIndexUnavailable) as exc:
        logging.getLogger(__name__).warning(
            "CREATION_ROOT_RETIREMENT_DEFERRED task=%s workspace=%s 终态已提交，保留原件待维护复核 %s",
            link.task_id, workspace, exc,
        )


def owner_has_active_subagents(home, scoped, workspace):
    """治理列表只展示最近 200 项。归档必须另核实每个旧状态及所有已登记的运行索引。"""
    import os

    from ..common.nofollow_fs import open_directory_beneath
    from ..subagents.services.persistence.owner_capacity import registered_owner_creation_workspaces
    from ..subagents.services.persistence.run_index import SubagentRunIndex
    from ..user_space.local_user_store import LocalUserStore

    accounts = LocalUserStore(home.root)
    parts = home.agents_dir.relative_to(home.root).parts
    try:
        directory = open_directory_beneath(home.root, parts, require_dir_fd=True)
    except FileNotFoundError:
        pass
    else:
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        raise ValueError("unverified agent directory")
                    if entry.is_dir(follow_symlinks=False):
                        state = accounts.read_json((*parts, entry.name, "state.json"))
                        if state and state.get("status") in {"queued", "running", "active", "claimed", "waiting"}:
                            return True
        finally:
            os.close(directory)

    for project in {workspace, *registered_owner_creation_workspaces(scoped)}:
        if not project.is_relative_to(home.home_dir) or project.resolve() != project:
            raise ValueError("unverified workspace")
        index = project / SubagentRunIndex.filename
        if index.is_symlink():
            raise ValueError("unverified run index")
        if index.exists() and SubagentRunIndex(project, read_only=True).active_counts()[0]:
            return True
    return False


def maintain_registered_creation_roots(home, cursor, *, now, deadline, limit):
    """沿 owner 既有项目登记和持久到期提示推进一个有界退役页。"""
    import sqlite3
    import time

    from ..common.opaque_id import validate_opaque_id
    from ..subagents.coordination import creation_root_sidecars_exist
    from ..subagents.services.persistence.owner_capacity import (
        OwnerCapacityUnavailable,
        registered_owner_creation_workspaces,
    )
    from ..subagents.services.persistence.run_index import (
        SubagentRunIndex,
        SubagentRunIndexUnavailable,
    )
    from .store import ConversationStore
    from .task_state import conversation_task_link_is_terminal

    owner = Path(home.owner_home_dir).resolve()
    try:
        projects = registered_owner_creation_workspaces(home, after_project=cursor, limit=9, owner_scope=owner)
    except (OwnerCapacityUnavailable, SubagentRunIndexUnavailable):
        return {"after_project": cursor, "examined": 0, "retired": 0, "registration_unavailable": True}
    examined = retired = 0
    after = cursor
    for project in projects[:8]:
        if examined >= limit or time.monotonic() >= deadline:
            break
        after = str(project)
        try:
            if project.resolve(strict=True) != project:
                continue
            reader = SubagentRunIndex(project, read_only=True)
            rows = reader.due_creation_root_retirements(now, limit=min(8, limit - examined))
            if not rows:
                continue
            writer = SubagentRunIndex(project)
            for row in rows:
                if time.monotonic() >= deadline:
                    break
                examined += 1
                task_id, thread_id, epoch, store_root = row
                next_attempt = now + 300
                try:
                    validate_opaque_id(task_id, kind="task_id")
                    source = Path(store_root)
                    if source.is_relative_to(owner) and source.resolve(strict=True) == source:
                        store = ConversationStore(source, initialize=False)
                        link, error = store.tasks.load_report(task_id)
                        if error is None and link is not None and link.thread_id == thread_id:
                            # 已明确换代只撤销旧提示，不触及新根正在使用的实体锁。
                            if link.run_epoch > epoch:
                                next_attempt = None
                            elif link.run_epoch == epoch:
                                if not creation_root_sidecars_exist(project, task_id):
                                    next_attempt = None
                                elif conversation_task_link_is_terminal(link.status) and retire_terminal_creation_root(
                                    project, store.tasks, link,
                                ):
                                    retired += 1
                                    next_attempt = None
                except (OSError, ValueError):
                    pass
                writer.settle_creation_root_retirement(row, next_attempt=next_attempt)
        except (OSError, sqlite3.Error, SubagentRunIndexUnavailable):
            continue
    return {"after_project": after, "examined": examined, "retired": retired}


# 函数用途: 按记录自身的创建/更新时间计算申请行年龄；时间缺失或非法时按 0（最新）处理，绝不放宽门槛。
def _run_age_seconds(run: object) -> float:
    stamps = [value for value in (getattr(run, "created_at", 0.0), getattr(run, "updated_at", 0.0))
              if type(value) in (int, float) and math.isfinite(value)]
    return time.time() - max(stamps) if stamps and max(stamps) > 0 else 0.0


def _safe_opaque_run_segment(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value not in {".", ".."}
        and not any(sep in value for sep in ("/", "\\", "\x00"))
    )


def _iter_blocked_open_capability_pages(subagents, page_budget: int):
    persistence = getattr(subagents, "persistence", None)
    run_index = getattr(persistence, "run_index", None)
    if persistence is not None and run_index is not None:
        try:
            persistence.prepare_run_index()
            after = ""
            while True:
                page_ids, after = run_index.candidate_ids(
                    statuses=("BLOCKED",),
                    include_open_capabilities=True,
                    after=after,
                    limit=page_budget,
                )
                if page_ids:
                    report = persistence.list_runs_by_ids_report(page_ids)
                    yield report.runs, report.load_errors
                if not after:
                    break
        except Exception as exc:
            yield [], [{"error": type(exc).__name__}]
        return
    list_current = getattr(subagents, "list_current_runs_report", None)
    if not callable(list_current):
        return
    report = list_current(statuses=("BLOCKED",), include_open_capabilities=True)
    runs = list(getattr(report, "runs", ()) or ())
    errors = list(getattr(report, "load_errors", ()) or ())
    if not runs:
        if errors:
            yield [], errors
        return
    for offset in range(0, len(runs), page_budget):
        yield runs[offset : offset + page_budget], errors if offset == 0 else []


def settle_orphaned_capability_requests(
    agent: object,
    *,
    canonical_terminal_reason,
    page_budget: int,
    absent_parent_reason=None,
    older_than_seconds: float | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    from ..runtime_errors import DataCorruptionError
    from ..subagents.capability_request_expiry import (
        close_existing_capability_requests,
        existing_capability_closeout_confirmed,
    )
    from ..subagents.model_capabilities import capability_request_counts_as_open
    from ..subagents.models import FailureType, TaskStatus, task_has_ended_status
    from ..subagents.services.persistence.service import load_subagent_task

    subagents = getattr(agent, "subagents", None)
    workspace = getattr(subagents, "workspace", None)
    if subagents is None or workspace is None:
        return [], []
    owner_id = getattr(getattr(agent, "home_paths", None), "owner_id", None)
    settled: list[str] = []
    unproven: list[dict[str, str]] = []
    seen_runs: set[str] = set()
    for runs, load_errors in _iter_blocked_open_capability_pages(subagents, max(1, int(page_budget))):
        for err in load_errors or ():
            unproven.append({
                "run_id": str(err.get("run_id") or "") if isinstance(err, dict) else "",
                "root_id": "",
                "parent_id": "",
                "reason_code": "PARENT_TERMINAL_UNPROVEN",
            })
        for run in runs:
            run_id = str(getattr(run, "id", "") or "")
            if not run_id or run_id in seen_runs:
                continue
            seen_runs.add(run_id)
            if (getattr(run, "status", "") != TaskStatus.BLOCKED.value
                    or getattr(run, "failure_type", "") != FailureType.CAPABILITY_REQUEST.value
                    or getattr(run, "runner_active_attempt_id", "")):
                continue
            open_ids = tuple(
                req.id for req in (getattr(run, "capability_requests", ()) or ())
                if capability_request_counts_as_open(getattr(req, "status", ""))
            )
            if not open_ids:
                continue
            root_id = str(getattr(run, "root_id", "") or "").strip()
            parent_id = str(getattr(run, "parent_id", "") or "").strip()
            if owner_id and getattr(run, "owner", None) != owner_id:
                unproven.append({
                    "run_id": run_id,
                    "root_id": root_id,
                    "parent_id": parent_id,
                    "reason_code": "PARENT_TERMINAL_UNPROVEN",
                })
                continue
            reason = canonical_terminal_reason(root_id) if _safe_opaque_run_segment(root_id) else None
            if (reason is None and absent_parent_reason is not None and older_than_seconds is not None
                    and _safe_opaque_run_segment(root_id) and _run_age_seconds(run) >= older_than_seconds):
                # 仅管理员显式结清：超龄申请的定时父级已不在调度权威中时，才用“已不存在”证明替代精确终态。
                reason = absent_parent_reason(root_id)
            direct_parent_terminal = False
            if reason is not None and _safe_opaque_run_segment(parent_id):
                if parent_id == root_id:
                    direct_parent_terminal = True
                else:
                    try:
                        parent_run = load_subagent_task(workspace, parent_id)
                        direct_parent_terminal = (
                            getattr(parent_run, "root_id", "") == root_id
                            and task_has_ended_status(parent_run)
                        )
                    except (FileNotFoundError, OSError, ValueError, DataCorruptionError):
                        direct_parent_terminal = False
            if reason is None or not direct_parent_terminal:
                unproven.append({
                    "run_id": run_id,
                    "root_id": root_id,
                    "parent_id": parent_id,
                    "reason_code": "PARENT_TERMINAL_UNPROVEN",
                })
                continue
            try:
                close_existing_capability_requests(workspace, root_id, reason, {run_id: open_ids})
                if existing_capability_closeout_confirmed(workspace, root_id, {run_id: open_ids}):
                    settled.append(run_id)
                else:
                    unproven.append({
                        "run_id": run_id,
                        "root_id": root_id,
                        "parent_id": parent_id,
                        "reason_code": "PARENT_TERMINAL_UNPROVEN",
                    })
            except (OSError, ValueError, DataCorruptionError):
                unproven.append({
                    "run_id": run_id,
                    "root_id": root_id,
                    "parent_id": parent_id,
                    "reason_code": "PARENT_TERMINAL_UNPROVEN",
                })
    return settled, unproven


# LLM: 名册行只摊平 kernel 的唯一投影 replaced_by_view（接替者 run_id 与处置）成两个标量，TUI 白名单只收标量；
#   不从状态或正文推断接替。没被接替时不带这两个键。
# 函数用途: 给子代理名册行补上“已被谁接替”的字段，供 TUI 面板标注。
def _replaced_by_fields(task: object) -> dict[str, str]:
    view = replaced_by_view(task)
    if not view:
        return {}
    return {"replaced_by_run_id": view["run_id"], "replaced_by_disposition": view["disposition"]}


# LLM: 子页和名册从同一 agent_thread_id 一次读取代次与数字；旧 run 属性不作为回退事实源。
# 函数用途: 读取子代理最近上下文及其压缩代次，成功压缩后旧快照不可复活。
def _subagent_context_state(task: object, store: object | None) -> tuple[int, dict[str, object], list[str]]:
    thread_id = str(getattr(task, "agent_thread_id", "") or "").strip()
    if not thread_id:
        return 0, {}, []
    return _conversation_context_state(store, thread_id)


# LLM: Activity text is presentation-only and comes from typed tool/current-step
# fields with status fallbacks. It cannot decide whether the run is alive or done.
#   终态或等待处理时，失败类型有专属标签（runner_failure_label：宿主停机中断、额度不足等）就用它，避免一律显示
#   “执行失败”；排队重跑中的任务可能残留上次的失败类型，不套用。
# 函数用途: 用一句短话说明当前子代理正在做什么，供详情页 Working 行显示。
def _subagent_current_activity(
    task: object,
    *,
    lifecycle_phase: str = "",
) -> str:
    status = str(getattr(task, "status", "") or "").strip().upper()
    ended = task_status_in(status, SUBAGENT_ENDED_STATUSES) or _safe_float(getattr(task, "ended_at", 0.0)) > 0
    if ended and status in {"BLOCKED", "PAUSED"}:
        reason = runner_failure_label(status, getattr(task, "failure_type", ""), capability_resolution=capability_request_resolution(task))
        return f"已结束 · {reason or ('受阻' if status == 'BLOCKED' else '暂停')}"
    if ended and status in {"PLANNING", "PENDING", "RUNNING"}:
        return "已结束"
    terminal_activity = {
        "DONE": "已完成",
        "FAILED": "执行失败",
        "BLOCKED": "等待处理",
        "PAUSED": "已暂停",
        "CANCELLED": "已停止",
        "ABANDONED": "已放弃",
        "TIMEOUT": "已超时",
        "CHANNEL_ERROR": "执行通道失败",
        "TAKEN_OVER": "已被接管",
    }.get(status)
    if terminal_activity:
        return runner_failure_label(status, getattr(task, "failure_type", ""), capability_resolution=capability_request_resolution(task)) or terminal_activity
    startup_activity = {
        "queued": "等待调度",
        "starting": "正在启动执行器",
        "waiting_first_event": "等待模型首个响应",
        "waiting_descendants": "等待直属子代理完成",
    }.get(str(lifecycle_phase or "").strip().lower())
    if startup_activity:
        return startup_activity
    tool = _bounded_text(getattr(task, "current_tool", ""), limit=80)
    if tool:
        return f"正在使用 {tool}"
    for value in (
        getattr(task, "current_step", ""),
        getattr(task, "last_progress_summary", ""),
        getattr(task, "latest_summary", ""),
    ):
        if text := _bounded_text(value, limit=_ACTIVITY_TEXT_LIMIT_CHARS):
            return text
    return {
        "PLANNING": "准备任务",
        "PENDING": "等待启动",
        "RUNNING": "运行中",
    }.get(status, "状态未知")


# LLM: This presentation phase distinguishes initialization, active turns and child waiting using only
# canonical task status, the durable direct-child wait marker, and the exact active-attempt public
# event stream. It never uses elapsed time, prose, or context-token estimates and cannot schedule.
# 函数用途: 区分子代理排队、启动、等待模型首事件、等待直属下级和真正运行，供 TUI/Web 如实显示。
def _subagent_lifecycle_phase(
    agent: object,
    task: object,
    *,
    status: str,
) -> str:
    if task_status_in(status, SUBAGENT_ENDED_STATUSES) or _safe_float(getattr(task, "ended_at", 0.0)) > 0:
        return "terminal"
    if status == "PLANNING":
        return "queued"
    if status == "PENDING":
        if parent_wait_blocks_dispatch(task):
            return "waiting_descendants"
        return "starting"
    if status == "RUNNING":
        run_id = str(getattr(task, "id", "") or "").strip()
        attempt_id = str(getattr(task, "runner_active_attempt_id", "") or "").strip()
        if run_id and attempt_id:
            try:
                if not agent_transcript_attempt_has_events(
                    agent,
                    run_id=run_id,
                    attempt_id=attempt_id,
                ):
                    return "waiting_first_event"
            except (OSError, RuntimeError, TypeError, ValueError):
                return "waiting_first_event"
        return "running"
    if status == "PAUSED":
        return "paused"
    return "unknown"


# LLM: A child Todo ledger is selected only by its exact run id, which is the
# same task_local progress key used by the tool runtime. Titles remain display text.
# 函数用途: 读取子代理自己的任务清单，并隐藏与直属下级行重复的自动派工项。
def _task_progress_items_for_run(
    agent: object,
    run_id: str,
    *,
    hidden_item_ids: set[str] | None = None,
) -> tuple[tuple[dict[str, object], ...], str, int, list[str]]:
    owner_root = _owner_runtime_root(agent)
    if owner_root is None:
        return (), "", 0, []
    progress, load_error = read_task_progress_report(owner_root, str(run_id or "").strip())
    if load_error:
        return (), "", 0, ["task_progress_load_error"]
    raw_items = task_progress_display_items(progress) if isinstance(progress, dict) else None
    if not isinstance(raw_items, list | tuple):
        return (), "", 0, []
    generation_id, plan_revision = task_progress_display_identity(progress)
    hidden = hidden_item_ids or set()
    rows = [
        {
            "id": _bounded_text(item.get("id"), limit=128),
            "title": _bounded_text(item.get("title"), limit=_ACTIVITY_TEXT_LIMIT_CHARS),
            "status": _bounded_text(item.get("status"), limit=32) or "pending",
        }
        for item in raw_items
        if isinstance(item, dict)
        and _bounded_text(item.get("id"), limit=128)
        and _bounded_text(item.get("id"), limit=128) not in hidden
    ][:_MAX_PROJECTED_PROGRESS_ITEMS_COUNT]
    return tuple(rows), generation_id, plan_revision, []


# LLM: Only the canonical child ConversationThread assistant tail can become a
# completed detail-page response. Return its canonical message id and conversation request id
# with the text so typed transcript and history fallback can be joined without
# natural-language dedupe; internal runner files and result aliases are not fallbacks.
# 函数用途: 读取子代理正式回复、消息 ID 和回合标识；不能用正文内容代替去重身份。
def _agent_final_response(
    store: object,
    thread_id: str,
) -> tuple[str, str, str, list[str]]:
    if not thread_id:
        return "", "", "", []
    reader = getattr(getattr(store, 'messages', None), 'recent_report', None)
    if not callable(reader):
        return "", "", "", ["agent_thread_unavailable"]
    try:
        messages, load_errors = reader(thread_id, limit=12)
    except Exception:
        return "", "", "", ["agent_thread_unavailable"]
    message = next(
        (
            item
            for item in reversed(messages)
            if str(getattr(item, "role", "") or "") == "assistant"
        ),
        None,
    )
    if message is None:
        return "", "", "", (["agent_thread_load_error"] if load_errors else [])
    response = _public_agent_text(getattr(message, "content", ""), limit=24_000)
    metadata = getattr(message, "metadata", None)
    request_id = (
        str(metadata.get("conversation_request_id") or "").strip()
        if isinstance(metadata, dict)
        else ""
    )
    return (
        response,
        request_id,
        str(getattr(message, "message_id", "") or ""),
        (["agent_thread_load_error"] if load_errors else []),
    )


# LLM: Owner-visible model prose uses the same projection and host-path
# redaction as other public transcript surfaces, then applies a display bound.
# 函数用途: 清洗子代理任务说明或最终回复，避免控制字符和宿主绝对路径进入界面。
def _public_agent_text(value: object, *, limit: int) -> str:
    content = redact_host_absolute_paths(project_user_reply(str(value or "")).content).strip()
    if len(content) <= max(1, int(limit or 1)):
        return content
    return content[: max(1, int(limit or 1)) - 1].rstrip() + "…"


# LLM: Covers are explicit task-progress ids recorded at dispatch time. They
# may drive display joins but never infer work from goal/title/summary text.
# 函数用途: 取出子代理明确负责的 Todo 项 ID，供界面原位打标。
def _progress_item_ids(task: object) -> list[str]:
    attributes = getattr(task, "attributes", None)
    covers = attributes.get("covers") if isinstance(attributes, dict) else None
    if not isinstance(covers, list | tuple):
        return []
    return list(
        dict.fromkeys(
            _bounded_text(item, limit=128)
            for item in covers[:24]
            if _bounded_text(item, limit=128)
        )
    )


# LLM: Description is display prose only. Prefer the explicit description when
# present, otherwise expose a bounded one-line copy of the creation goal; neither
# value may drive lifecycle, authorization, matching, or recovery.
# 函数用途: 选择一句能说明“这个子代理干什么”的短标题，供面板按宽度截断。
def _subagent_description(task: object) -> str:
    for field_name in ("description", "goal", "role"):
        text = _bounded_text(getattr(task, field_name, ""), limit=_ACTIVITY_TEXT_LIMIT_CHARS)
        if text:
            return text
    return ""


# LLM: Display text is whitespace-normalized and bounded before crossing the
# Gateway. Terminal-control stripping still happens at the final TUI render chokepoint.
# 函数用途: 将活动文字压成一行并限制长度，避免底栏被长内容撑爆。
def _bounded_text(value: object, *, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


# LLM: Numeric coercion is conservative and display-only; invalid data becomes
# zero and is never written back to canonical state.
# 函数用途: 安全读取展示所需的时间戳。
def _safe_float(value: object) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0



def open_readonly_subagent_activity(workspace: Path):
    """为活动投影打开现有子代理存储，不安装索引或启动维护。"""
    from ..subagents.services.persistence.service import SubAgentPersistenceService

    return SubAgentPersistenceService(SimpleNamespace(workspace=workspace), read_only=True)


def read_conversation_subagent_runs(
    children, *, store, owner_id, request_ids, live_subagents, read_payload, workspace_absent, limit,
):
    """只读已绑定的子代理，索引选择有界且每个候选由调用方提供规范读取。"""
    from ..common.opaque_id import is_opaque_id
    from ..subagents.services.persistence.run_index import request_selection
    from ..subagents.services.persistence.service import task_from_payload
    from .authority import CONVERSATION_REQUEST_ID_ATTR

    # 按当前执行身份点查索引，再用规范记录复核归属和成员关系。
    direct = {link.task_id: payload for link, payload in live_subagents}
    if not request_ids:
        request_ids = tuple(dict.fromkeys(
            identifier
            for payload in direct.values()
            for identifier in (payload.get("root_id"), payload["attributes"].get(CONVERSATION_REQUEST_ID_ATTR))
            if isinstance(identifier, str) and identifier
        ))
    ids = set(direct)
    selections = []
    if request_ids and not workspace_absent:
        owner = SimpleNamespace(conversation_store=store)
        for request in request_ids:
            scope_ids, request_key, epoch = request_selection(owner, request)
            candidate_ids = children.run_index.request_ids(
                scope_ids, request_key, epoch, limit=limit,
            )
            selections.append((scope_ids, request_key, epoch))
            ids.update(candidate_ids)
            if len(ids) > limit:
                return None
    runs = []
    for run_id in ids:
        if not is_opaque_id(run_id, kind="run_id"):
            return None
        payload = direct.get(run_id) or read_payload(run_id)
        if payload is None or payload.get("owner") != owner_id:
            return None
        run = task_from_payload(payload)
        if run_id not in direct:
            attrs = run.attributes
            lineage = {run.id, run.root_id, run.parent_id, attrs.get("conversation_task_id")}
            if not any((lineage & scope_ids or attrs.get(CONVERSATION_REQUEST_ID_ATTR) == request_key)
                       and (epoch is None or epoch == attrs.get("audit_run_epoch", 0))
                       for scope_ids, request_key, epoch in selections):
                return None
        runs.append(run)
    return runs


__all__ = [
    "BackgroundMainActivitySink",
    "ConversationAgentActivity",
    "background_main_activity",
    "conversation_agent_activity",
    "conversation_agent_view",
]
