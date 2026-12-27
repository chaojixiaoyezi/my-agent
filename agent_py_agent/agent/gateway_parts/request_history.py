# LLM: Gateway 正文投影、canonical 追加和延迟补交共用本模块；保留 request/assistant_part 去重、原生信封与原提交顺序。
# 模块用途: 保存或原样补交本轮会话记录，索引只是投影；错误与停止不伪造用户答复，改动需联测上下文读取。
from __future__ import annotations

import errno
import hashlib
import inspect
import json
import logging
import math
import sqlite3
import stat
import threading
import time
import weakref
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from ..backends.reply_diagnostics import public_user_reply_diagnostic
from ..common.step_looks import known_record
from ..concurrency.retry import jittered_backoff
from ..conversation.channels import (
    LOCAL_CHAT_CHANNEL,
    LOCAL_CHAT_SOURCE,
    project_message_paths_for_channel,
    project_user_reply,
    redact_structured_identifiers,
    thread_channel,
)
from ..conversation.history_index import (
    conversation_record,
    index_conversation_message,
)
from ..conversation.host_notices import HostNotice, take_host_notices
from ..conversation.learning_source import (
    LEARNING_SOURCE_KEY,
    thread_source_projection,
    user_dialogue_projection,
)
from ..conversation.message_scan import TRANSCRIPT_MAX_SEGMENT_BYTES
from ..conversation.native_history import (
    CANONICAL_NATIVE_MESSAGES_METADATA_KEY,
    canonical_native_messages_envelope,
)
from ..conversation.store_io import LEDGER_ARCHIVE_DIR, archive_ledger_file
from ..conversation.tool_context_window import (
    TERMINAL_TOOL_FOLD_METADATA_KEY,
    build_conversation_terminal_tool_fold,
)
from ..io.verified_read_cache import registry_directory_key
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..tooling.operation_verification import public_operation_verification
from ..turn_end import (
    TurnEndReason,
    is_gateway_turn_unfinished,
    normalize_turn_end_reason,
    result_turn_end_reason,
)
from .history_ledger import (
    GatewayHistoryLedger,
    HistoryIndexPending,
    HistoryLedgerChanged,
    _is_transient_sqlite_lock_error,
    acknowledge_legacy_repair_page,
    legacy_repair_page,
)
from .io import (
    read_json_file_report,
)
from .request_errors import UserReplyUnavailableError
from .response_renderer import (
    gateway_operation_verification_failed,
    is_silent_user_stop,
    project_gateway_run_terminal_outcome,
)
from .stream_writer import BufferedChunkStreamWriter

if TYPE_CHECKING:
    from ...core import SimpleAgent
    from . import request_context
    from .logging import RequestIndexRows

logger = logging.getLogger(__name__)


class _ThreadAppendLock:
    """按线程持有强引用锁包装器，确保在锁等待/持有期间不会被 WeakValueDictionary 提前回收。"""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()

    def try_acquire(self) -> bool:
        return self.lock.acquire(blocking=False)

    def release(self) -> None:
        self.lock.release()

    def __enter__(self) -> threading.Lock:
        self.lock.acquire()
        return self.lock

    def __exit__(self, exc_type, exc, tb) -> None:
        self.lock.release()


_THREAD_APPEND_LOCKS_GUARD = threading.Lock()
_THREAD_APPEND_LOCKS: weakref.WeakValueDictionary[tuple[str, str], _ThreadAppendLock] = (
    weakref.WeakValueDictionary()
)


def _thread_append_lock(store: object, thread_id: str) -> _ThreadAppendLock:
    root = getattr(getattr(store, "storage", None), "root", None)
    if root is None:
        resolved_root = ""
    else:
        try:
            resolved_root = str(registry_directory_key(Path(root)))
        except OSError:
            resolved_root = str(Path(root).absolute())
    key = (resolved_root, str(thread_id))
    with _THREAD_APPEND_LOCKS_GUARD:
        holder = _THREAD_APPEND_LOCKS.get(key)
        if holder is None:
            holder = _ThreadAppendLock()
            _THREAD_APPEND_LOCKS[key] = holder
        return holder


# LLM: Context-only failures use Gateway's warning channel; ordinary list callers retain their error contract.
# 函数用途: 将可降级读取错误送到警告列表，没有专用列表则保持原行为。
def _degrade(load_errors: list[dict], error: dict) -> None:
    warnings = getattr(load_errors, "warnings", None)
    (warnings if isinstance(warnings, list) else load_errors).append(error)


# LLM: 这是同一结果的不可变传输包，不是第二份会话事实源；正常提交和 repair 必须使用相同投影。
#   host_notices 是本轮随最终回复送出的宿主提示（HostNotice.to_dict），只进元数据供显示与回放，不拼进正文、不进模型历史。
# 类用途: 将原生消息、结束原因、独立显示快照与宿主提示一起交给 final/repair，展示数据不进入模型历史。
@dataclass(frozen=True)
class GatewayAssistantTurn:
    native_messages: object = None
    end_reason: str = ""
    display_snapshot: dict | None = None
    host_notices: tuple[dict[str, str], ...] = ()
    gateway_status: str = ""

    def permits_empty_content(self) -> bool:
        """允许写入已知终态的原生历史，公开正文仍为空。"""
        reason = normalize_turn_end_reason(self.end_reason)
        return (
            is_gateway_turn_unfinished(status=self.gateway_status, turn_end_reason=reason)
            or self.gateway_status in {"failed", "interrupted"}
            or reason in {"max-tokens", "error", "aborted", "interrupted"}
        )

    # LLM: 只消费显示片原冻结时钟；终态展示与原生结束原因独立，repair使用同一个冻结包。
    # 函数用途: 为正常落账与延迟补交生成同一份元数据；显示快照复制后传出，避免调用方污染原包。
    def metadata(self) -> dict[str, object]:
        metadata: dict[str, object] = {}
        if envelope := canonical_native_messages_envelope(self.native_messages):
            metadata[CANONICAL_NATIVE_MESSAGES_METADATA_KEY] = envelope
        reason = normalize_turn_end_reason(self.end_reason)
        if reason:
            metadata["turn_end_reason"] = reason
        if self.display_snapshot:
            from ..conversation.background_history import completed_display_snapshot

            if is_gateway_turn_unfinished(status=self.gateway_status, turn_end_reason=reason):
                display_status = TurnEndReason.UNFINISHED.value
            else:
                display_status = {
                    "done": "failed" if reason == TurnEndReason.MAX_TOKENS.value else "completed",
                    "failed": "failed",
                    "interrupted": "interrupted",
                }.get(self.gateway_status, "")
            metadata["background_transcript_request_id"] = self.display_snapshot["request_id"]
            metadata["background_display_turn"] = completed_display_snapshot(
                self.display_snapshot, reason or self.end_reason, display_status=display_status,
            )
        if self.host_notices:
            metadata["host_notices"] = [dict(row) for row in self.host_notices]
        return metadata


# LLM: 正常回复和 typed 停止都保留 native IR；停止只禁止正文投递，不禁止已有事实进入同一 canonical final。
#   host_notices 是本轮开始时发布过的宿主提示：只在正常回复提交时按编号取走（提交即已读），放进最终元数据与
#   channel_delivery.host_notices；停止与失败不取走，留给下一轮。
# 函数用途: 保存回复或中断前的执行历史；空正文不伪装成模型答复，写失败沿原 repair 补交。
#   空回复仍抛同一错误；只附无正文诊断，压缩间隔只从当前canonical线程的成功提交时间读取。
def persist_gateway_assistant_result(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    result: object,
    host_notices: tuple[HostNotice, ...] = (),
    *,
    supply_prefix: str = "",
    defer_unfinished: Callable[[Callable[[dict, bool], None]], None] | None = None,
):
    if is_silent_user_stop(result):
        persist_gateway_partial_result(context, conversation, result, gateway_status="interrupted")
        result.channel_delivery = silent_user_stop_delivery()
        return result
    verification = getattr(result, "operation_verification", None)
    delivery_projection = project_user_reply(str(getattr(result, "response", "") or ""), finalized=True)
    channel_delivery = delivery_projection.to_dict()
    identifiers = gateway_identifier_redactions(context, conversation, result=result)
    # 整条最终回复走整条消息出口：对外通道脱敏过宿主绝对路径时末尾附一次说明（之后投递服务不会再附）。
    public_content = redact_structured_identifiers(
        project_message_paths_for_channel(
            delivery_projection.content,
            gateway_conversation_channel(context, conversation),
            preserve_host_paths=gateway_request_preserves_host_paths(context.request),
        ),
        identifiers,
        channel=gateway_conversation_channel(context, conversation),
        preserve_host_paths=gateway_request_preserves_host_paths(context.request),
    )
    channel_delivery["content"] = public_content
    channel_delivery["operation_verification"] = public_operation_verification(verification)
    outcome = project_gateway_run_terminal_outcome(result, public_response=public_content, channel_delivery=channel_delivery)
    if outcome["status"] == "done" and (delivery_projection.internal_signal or not delivery_projection.content):
        # 兜底只替正常完成的轮补总结；等待输入、表达失败或核心已判 USER_REPLY_UNAVAILABLE 时不得冒充回复。
        completed = str(getattr(result, "runtime_status", "") or "ok").strip().lower() == "ok"
        fallback_projection = _fallback_commentary_or_tool_summary_projection(
            result,
            preserve_internal_signal_block=bool(delivery_projection.internal_signal),
        ) if completed else None
        if fallback_projection is not None:
            delivery_projection = fallback_projection
            channel_delivery = delivery_projection.to_dict()
            public_content = redact_structured_identifiers(
                project_message_paths_for_channel(
                    delivery_projection.content,
                    gateway_conversation_channel(context, conversation),
                    preserve_host_paths=gateway_request_preserves_host_paths(context.request),
                ),
                identifiers,
                channel=gateway_conversation_channel(context, conversation),
                preserve_host_paths=gateway_request_preserves_host_paths(context.request),
            )
            channel_delivery["content"] = public_content
            channel_delivery["operation_verification"] = public_operation_verification(verification)
            outcome = project_gateway_run_terminal_outcome(
                result, public_response=public_content, channel_delivery=channel_delivery,
            )
        elif delivery_projection.internal_signal:
            raise _unavailable_reply_error(context, conversation, result, "任务只返回了运行时内部信号，没有生成可交付给用户的回复")
        else:
            persist_gateway_partial_result(context, conversation, result, end_reason="error", gateway_status="failed")
            _persist_gateway_assistant_commentaries(context, conversation, result, identifiers)
            raise _unavailable_reply_error(context, conversation, result, "模型没有生成可安全交付的自然回复")
    # 先判定模型正文可公开，再附宿主说明；不可把内部信号拼成正常回复或篡改模型原始历史。
    if supply_prefix and public_content and outcome["status"] == "done":
        result.response = public_content = supply_prefix + "\n" + public_content
        channel_delivery["content"] = public_content
    channel_delivery["artifacts"] = _metadata_artifact_refs(
        getattr(result, "delivery_artifacts", None)
    )
    terminal_tool_fold = build_conversation_terminal_tool_fold(
        context.agent,
        getattr(result, "archive_tool_calls", None),
    )
    if getattr(result, "pack_verifications", None):
        # 能力包宿主核验事实只来自核验账本；不进公开投影白名单，只随本轮交付记录保存。
        channel_delivery["pack_verifications"] = result.pack_verifications
    result.channel_delivery = channel_delivery
    commentaries_persisted = _persist_gateway_assistant_commentaries(
        context,
        conversation,
        result,
        identifiers,
    )
    if not commentaries_persisted:
        result.conversation_persist_degraded = True
        result.conversation_persist_error = "assistant commentary append deferred for repair"
    notices = () if gateway_operation_verification_failed(verification) else tuple(
        notice.to_dict() for notice in _take_host_notices(context, conversation, host_notices)
    )
    if notices:
        channel_delivery["host_notices"] = list(notices)
    assistant_turn = GatewayAssistantTurn(
        native_messages=getattr(result, "canonical_native_messages", None),
        end_reason=result_turn_end_reason(result),
        gateway_status=outcome["status"],
        display_snapshot=context.on_chunk.prepare_display_history() if isinstance(context.on_chunk, BufferedChunkStreamWriter) else None,
        host_notices=notices,
    )
    fields = dict(
        content=public_content,
        delivery_artifacts=channel_delivery["artifacts"],
        operation_verification=channel_delivery.get("operation_verification"),
        terminal_tool_fold=terminal_tool_fold,
        assistant_turn=assistant_turn,
        assistant_part_id="final",
    )
    append_error = "assistant transcript append deferred for repair"
    if defer_unfinished is not None and assistant_turn.end_reason == TurnEndReason.UNFINISHED.value:
        # 实测额度断供后的同代 /stop 可在此之后胜出；正文和证据已冻结，final 等原收口裁决后只写一次。
        def append_final(response: dict, interrupted: bool) -> None:
            if interrupted:
                fields["assistant_turn"] = replace(
                    assistant_turn, end_reason=TurnEndReason.INTERRUPTED.value, gateway_status="interrupted",
                )
            if not _append_or_queue_gateway_assistant(context, conversation, fields):
                response.update(conversation_persist_degraded=True, conversation_persist_error=append_error)

        defer_unfinished(append_final)
    elif not _append_or_queue_gateway_assistant(context, conversation, fields):
        result.conversation_persist_degraded = True
        result.conversation_persist_error = append_error
    return result


def _append_or_queue_gateway_assistant(context, conversation, fields: dict[str, object]) -> bool:
    fields = {"request_id": context.request_id, "role": "assistant", **fields}
    if append_gateway_conversation_message(
        context.agent, context.request, conversation, index_rows=context.index_rows, **fields,
    ):
        return True
    _queue_gateway_conversation_repair(context.agent, context.request, conversation, **fields)
    return False


def _fallback_commentary_or_tool_summary_projection(
    result: object,
    *,
    preserve_internal_signal_block: bool,
):
    commentaries = [
        str(item or "").strip()
        for item in (getattr(result, "assistant_commentary_messages", None) or ())
        if str(item or "").strip()
    ]
    for candidate in reversed(commentaries):
        projected = project_user_reply(candidate, finalized=True)
        if projected.content and not projected.internal_signal:
            return projected
    if preserve_internal_signal_block:
        return None
    tool_rounds = int(getattr(result, "tool_rounds", 0) or 0)
    executed_tools = [
        str(name or "").strip()
        for name in (getattr(result, "executed_tools", None) or ())
        if str(name or "").strip()
    ]
    if tool_rounds <= 0 and not executed_tools:
        return None
    tools_label = "、".join(dict.fromkeys(executed_tools[-6:])) if executed_tools else "工具调用"
    summary = (
        f"本轮已完成 {max(tool_rounds, 1)} 轮工具调用（{tools_label}），工具结果与会话历史已保留。"
        "模型末轮未输出总结文本，发送「继续」即可生成完整汇总或继续下一步。"
    )
    projected = project_user_reply(summary, finalized=True)
    return projected if projected.content and not projected.internal_signal else None


# LLM: 诊断失败不能覆盖原USER_REPLY_UNAVAILABLE；线程缺失、未压缩或读取失败均记录None，不改成功/失败投递。
# 函数用途: 在原抛错点绑定循环事实和压缩间隔，不保存正文或触发额外模型调用。
def _unavailable_reply_error(context, conversation, result, message: str) -> UserReplyUnavailableError:
    diagnostic = public_user_reply_diagnostic(getattr(result, "user_reply_diagnostic", None))
    diagnostic["seconds_since_last_compaction"] = _last_compaction_elapsed(context, conversation)
    return UserReplyUnavailableError(message, diagnostic=diagnostic)


# LLM: compact_updated_at是成功压缩的权威时钟；拒绝非有限值，不把异常时间误报为零间隔。
# 函数用途: 计算最后成功压缩到当前失败的间隔，证据缺失时明确保持未知。
def _last_compaction_elapsed(context, conversation) -> float | None:
    try:
        store = getattr(getattr(context, "agent", None), "conversation_store", None)
        thread_id = getattr(conversation, "thread_id", "")
        thread = store.threads.load(thread_id) if store is not None and thread_id else None
        updated = getattr(thread, "compact_updated_at", None)
        if type(updated) in (int, float) and math.isfinite(updated) and updated > 0:
            return max(0.0, time.time() - updated)
    except Exception:
        pass
    return None


# LLM: 按本轮发布过的编号从线程里取走（本轮期间新到的留给下一轮）；没有线程或存储时不取。副作用：改写会话线程记录。
# 函数用途: 取走本轮随最终回复送出的宿主提示。
def _take_host_notices(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    notices: tuple[HostNotice, ...],
) -> tuple[HostNotice, ...]:
    store = getattr(context.agent, "conversation_store", None)
    ids = [notice.notice_id for notice in notices]
    return take_host_notices(store, conversation.thread_id, ids) if ids and conversation.thread_id else ()


# LLM: 回调在异常栈退出前使用宿主冻结的 owner/thread/request；不重新取当前会话，不发频道消息，也不调模型。
#   已确定USER_REPLY_UNAVAILABLE时显式携原host error结束事实，避免completed空carrier被原追加门拒绝；不改provider终态。
# 函数用途: 将中断、异常或空公开回复前的原生历史写进原会话；原final幂等和repair不变，不生成替代正文。
def persist_gateway_partial_result(context, conversation, result, *, end_reason: str = "", gateway_status: str = "") -> None:
    if not getattr(result, "canonical_native_messages", None):
        return
    turn = GatewayAssistantTurn(
        native_messages=result.canonical_native_messages,
        end_reason=end_reason or result_turn_end_reason(result),
        gateway_status=gateway_status,
        display_snapshot=context.on_chunk.prepare_display_history()
        if isinstance(context.on_chunk, BufferedChunkStreamWriter) else None,
    )
    fields = dict(content="", assistant_turn=turn)
    if not _append_or_queue_gateway_assistant(context, conversation, fields):
        result.conversation_persist_degraded = True
        result.conversation_persist_error = "partial native transcript append deferred for repair"


# LLM: Only typed tool-boundary commentary captured by the run sink may become additional
# assistant parts. Each part has its own structured identity; content length/order is not guessed.
# 函数用途: 在最终回复前按原顺序持久化模型已确认的过程回复，让后续连续任务保留完整上下文。
def _persist_gateway_assistant_commentaries(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    result: object,
    identifiers: tuple[tuple[object, str], ...],
) -> bool:
    raw_messages = getattr(result, "assistant_commentary_messages", None)
    if not isinstance(raw_messages, (list, tuple)):
        return True
    channel = gateway_conversation_channel(context, conversation)
    all_persisted = True
    for index, raw in enumerate(raw_messages, start=1):
        projection = project_user_reply(str(raw or ""))
        # 每条说明消息各自是一条完整消息，同样走整条消息出口（脱敏过路径才附说明，每条最多一次）。
        content = redact_structured_identifiers(
            project_message_paths_for_channel(projection.content, channel,
                preserve_host_paths=gateway_request_preserves_host_paths(context.request)),
            identifiers,
            channel=channel,
            preserve_host_paths=gateway_request_preserves_host_paths(context.request),
        )
        if not content:
            continue
        part_id = f"commentary:{index}"
        fields = dict(content=content, assistant_part_id=part_id)
        if not _append_or_queue_gateway_assistant(context, conversation, fields):
            all_persisted = False
    return all_persisted


_IDENTIFIER_PUBLIC_LABELS = {
    "user_id": "当前用户",
    "canonical_user_id": "当前用户",
    "channel_user_id": "当前用户",
    "conversation_id": "当前会话",
    "channel_conversation_id": "当前会话",
    "channel_chat_id": "当前会话",
    "message_id": "当前消息",
    "request_id": "当前请求",
    "thread_id": "当前会话",
    "task_id": "当前任务",
    "goal_id": "当前目标",
    "audit_id": "当前监控",
    "owner_id": "当前空间",
    "reply_to": "当前消息",
    "progress_handle": "当前进度",
}


# LLM: 用户出口遮蔽只枚举可信 request/conversation/task 结构中的稳定字段；不得解析模型正文猜 ID。
# 函数用途: 为最终回复和流式 commentary 生成同一份精确标识替换表，内部 transcript 保留原始正文。
def gateway_identifier_redactions(
    context: request_context.GatewayAskRunContext,
    conversation: request_context.GatewayConversationContext,
    *,
    result: object | None = None,
) -> tuple[tuple[object, str], ...]:
    pairs: list[tuple[object, str]] = [(context.request_id, "当前请求")]
    required_task_ids: list[str] = []
    for source in (
        context.request,
        context.request.get("metadata"),
        context.request.get("conversation"),
        context.request.get("conversation_runtime"),
        context.request.get("conversation_audit_scope"),
    ):
        if not isinstance(source, dict):
            continue
        if source.get('task_id'):
            required_task_ids.append(str(source['task_id']))
        pairs.extend(
            (source.get(key), label)
            for key, label in _IDENTIFIER_PUBLIC_LABELS.items()
            if source.get(key)
        )
    pairs.append((conversation.thread_id, "当前会话"))
    if conversation.scope is not None:
        pairs.extend(
            (
                (conversation.scope.owner_id, "当前空间"),
                (conversation.scope.canonical_user_id, "当前用户"),
                (conversation.scope.channel_conversation_id, "当前会话"),
                (conversation.scope.channel_user_id, "当前用户"),
            )
        )
    if isinstance(conversation.thread_goal, dict):
        if conversation.thread_goal.get('task_id'):
            required_task_ids.append(str(conversation.thread_goal['task_id']))
        pairs.extend(
            (
                (conversation.thread_goal.get("goal_id"), "当前目标"),
                (conversation.thread_goal.get("task_id"), "当前任务"),
            )
        )
    if conversation.workspace_task is not None:
        required_task_ids.append(conversation.workspace_task.task_id)
        pairs.append((conversation.workspace_task.task_id, "当前任务"))
    completions = conversation.subagent_completions
    if isinstance(completions, dict):
        roots = completions.get('completion_root_task_ids') or ()
        for identifier in roots if isinstance(roots, (list, tuple)) else ():
            if isinstance(identifier, str) and identifier:
                required_task_ids.append(identifier)
                pairs.append((identifier, '当前任务'))
        items = completions.get('items') or ()
        for item in items if isinstance(items, (list, tuple)) else ():
            if not isinstance(item, dict):
                continue
            for key, label in (('root_task_id', '当前任务'), ('task_id', '子代理任务')):
                identifier = item.get(key)
                if isinstance(identifier, str) and identifier:
                    pairs.append((identifier, label))
    store = getattr(context.agent, "conversation_store", None)
    if store is not None and conversation.thread_id:
        # 与本轮模型上下文同一有界候选集；准确请求/目标/工作区引用已从结构字段保留。
        required = tuple(dict.fromkeys(required_task_ids))
        key = (store, conversation.thread_id, required)
        links = known_record(gateway_identifier_redactions, key) if result is None else None
        if links is None:
            links = store.tasks.context_report(conversation.thread_id, required_task_ids=required)[0]
        for link in links:
            task_id = str(getattr(link, "task_id", "") or "").strip()
            if not task_id:
                continue
            work_kind = str(getattr(link, "work_kind", "") or "").strip().lower()
            label = {
                "audit": "当前监控",
                "goal": "当前目标",
            }.get(work_kind, "当前任务")
            pairs.append((task_id, label))
    pairs.extend(_result_identifier_redactions(result))
    return tuple(pairs)


# LLM: 本轮工具新生成的运行标识只能从可信工具结果外壳读取；不得扫描模型正文猜测 ID。
# 函数用途: 让新建 watch 等本轮才出现的内部标识在最终正文与会话落账前统一被遮蔽。
def _result_identifier_redactions(result: object | None) -> tuple[tuple[object, str], ...]:
    pairs: list[tuple[object, str]] = []
    records = getattr(result, "archive_tool_calls", None) if result is not None else None
    for record in records or ():
        if not isinstance(record, dict):
            continue
        tool = str(record.get("tool") or "").strip()
        parameters = record.get("parameters")
        if tool == "watch_stream" and isinstance(parameters, dict):
            pairs.append((parameters.get("watch_id"), "当前来源读取"))
        payload = _complete_runtime_tool_output(record)
        if tool == "watch_stream":
            pairs.append((payload.get("watch_id"), "当前来源读取"))
            source_binding = payload.get("source_binding")
            if isinstance(source_binding, dict):
                pairs.append((source_binding.get("watch_id"), "当前来源读取"))
        elif tool == "publish_audit_update":
            pairs.append((payload.get("audit_id"), "当前监控"))
    return tuple(pairs)


# LLM: 只读取可信工具记录的完整内存预览；外置或非对象结果不能被当成标识来源，不扫描正文猜 ID。
# 函数用途: 为公开标识投影解析可用的工具外壳，缺少完整结果时返回空事实。
def _complete_runtime_tool_output(record: dict[str, object]) -> dict[str, object]:
    """Parse only a complete, in-memory runtime tool envelope preview."""
    if record.get("output_externalized") is True:
        return {}
    raw = record.get("output_preview")
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


# LLM: 近期产物只采信当前thread的结构化metadata；投影错误可降级，不阻断Gateway，普通列表仍保留错误。
# 函数用途: 为“把上一个文件发我”提供已登记产物引用，避免模型重新搜索、复制或生成。
def gateway_recent_artifacts(
    agent: SimpleAgent,
    thread_id: str,
    current_request_id: str,
    load_errors: list[dict],
) -> tuple[dict[str, object], ...]:
    store = getattr(agent, "conversation_store", None)
    try:
        # 与原 recent_report(limit=80) 同窗同错，只保留每行的产物引用（新到旧），不驻留正文。
        refs_by_row, errors = store.messages.recent_projection_report(
            thread_id, limit=80, project=lambda row: _conversation_row_artifacts(row, current_request_id),
        )
    except Exception as exc:
        _degrade(load_errors, runtime_error_report(exc, context="gateway.conversation.recent_artifacts"))
        return ()
    for error in errors:
        if isinstance(error, dict):
            _degrade(load_errors, error)
    selected: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    candidates = [ref for refs in refs_by_row for ref in reversed(refs)]
    for ref in candidates:
        key = (str(ref.get("artifact_id") or ""), str(ref.get("path") or ""))
        if key in seen:
            continue
        seen.add(key)
        selected.append(ref)
        if len(selected) >= 20:
            return tuple(reversed(selected))
    return tuple(reversed(selected))


# LLM: 只有非当前请求的 assistant 行能贡献产物引用；权威来源只有结构化 metadata。
# 函数用途: 从一条会话消息提取可信的最小产物引用。
def _conversation_row_artifacts(row: object, current_request_id: str) -> list[dict[str, object]]:
    if str(getattr(row, "role", "") or "").strip().lower() != "assistant":
        return []
    metadata = getattr(row, "metadata", None)
    metadata = metadata if isinstance(metadata, dict) else {}
    if metadata.get("gateway_request_id") == current_request_id:
        return []
    refs = _metadata_artifact_refs(metadata.get("delivery_artifacts"))
    previous_request_id = metadata.get("gateway_request_id")
    if isinstance(previous_request_id, str) and previous_request_id:
        for ref in refs:
            ref["gateway_request_id"] = previous_request_id
    return refs


# LLM: delivery_artifacts 写入会话 metadata 前只保留最小稳定字段；不得复制验收协议或任意嵌套对象。
# 函数用途: 清洗能跨轮复用的产物引用。
def _metadata_artifact_refs(value: object) -> list[dict[str, object]]:
    if not isinstance(value, (list, tuple)):
        return []
    refs: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        artifact_id = str(item.get("artifact_id") or "").strip()
        path = str(item.get("path") or "").strip()
        if not artifact_id and not path:
            continue
        key = (artifact_id, path)
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            {
                "artifact_id": artifact_id,
                "path": path,
                "name": str(item.get("name") or Path(path).name or artifact_id),
                "kind": str(item.get("kind") or "file"),
                "ok": item.get("ok") is True,
            }
        )
    return refs


def verify_gateway_history_preparation(agent, request, conversation):
    """在会话执行车道中复核原文修订与已提交的实际索引覆盖。"""
    from . import request_context
    from .request_errors import GatewayHistoryPreparationPending

    store = agent.conversation_store
    thread_id = conversation.thread_id
    revision = conversation.history_revision
    if revision is None:
        raise GatewayHistoryPreparationPending(request, thread_id, {
            "preflight_reason": "canonical_history_changed",
            "error_code": "GATEWAY_HISTORY_REQUIRED_REVISION_MISSING",
        })
    report, cause = request_context._verified_history_progress(
        store, thread_id, revision=revision, purpose=request_context.HistoryReadPurpose.PRE_EXECUTION)
    if report is not None and report["index_ready"]:
        return dict(report, thread_id=thread_id, status="ready")
    if request_context.ledger_identity_failed(cause):
        raise DataCorruptionError(f"{cause}: history ledger identity changed before preparation acknowledgement")
    status = request_context.history_repair_status(store, thread_id, required_revision=revision)
    if status["status"] == "failed":
        raise DataCorruptionError(
            f'GATEWAY_HISTORY_REPAIR_FAILED: {status["error_code"]}; '
            'preparation not_started; inspect the original conversation ledger before retry')
    enqueued = request_context._schedule_history_repair(store, thread_id, foreground=True)
    if not enqueued and cause != HistoryLedgerChanged.error_code:
        raise HistoryIndexPending("GATEWAY_HISTORY_REPAIR_QUEUE_FULL: preparation not_started; retry original request")
    reason = cause if cause == "canonical_history_changed" else "background_repair_pending"
    raise GatewayHistoryPreparationPending(request, thread_id, dict(
        status, preflight_reason=reason, history_repair_cause=cause,
        history_repair_enqueued=enqueued,
    ))


# LLM: 助手正文、工具事实与来源metadata分别持久；公开正文不被投影改写，宿主学习来源不采信模型summary。
# persisted in separate fields. The public body must stay unchanged while later model turns may
# consume the bounded fold from metadata.
# 本地队列来源决定展示通道，owner provider 仍只负责身份；实时和重放不得使用不同的路径策略。
# 仅热尾窗口的无身份坏JSON可跳过；模型解析、I/O及不完整轮转窗口仍拒绝去重判定。
# 函数用途: 幂等追加 Gateway 消息；空正文停止、截断或错误也落 final 元数据，保留工具历史但不生成替代正文。
def _validate_first_user_append_preflight(
    conn: object,
    store: object,
    request: dict,
    conversation: object,
    *,
    revision: object,
    needs_revision: bool,
    source_progress: dict,
    repair_dir: Path,
) -> None:
    from . import request_context
    from .request_errors import GatewayHistoryPreparationPending

    # 早一点发现、少白干；真正追加时在写锁里还会重新核对。
    if needs_revision and store.messages.history_revision(conversation.thread_id, once_per_step=True) != revision:
        raise GatewayHistoryPreparationPending(request, conversation.thread_id, {
            **source_progress, "preflight_reason": "canonical_history_changed",
        })
    remaining = conn.execute(
        "SELECT 1 FROM repairs WHERE thread=? LIMIT 1", (conversation.thread_id,),
    ).fetchone()
    stamp = _legacy_source_stamp(repair_dir)
    legacy_changed = (
        source_progress.get("legacy_source_stamp") != stamp if needs_revision else
        stamp is not None and request_context._legacy_repairs_present(repair_dir) is not False
    )
    if remaining or legacy_changed:
        if request_context._schedule_history_repair(store, conversation.thread_id, foreground=True):
            raise GatewayHistoryPreparationPending(request, conversation.thread_id, {
                **source_progress, "preflight_reason": "background_repair_pending",
            })
        raise HistoryIndexPending("GATEWAY_HISTORY_REPAIR_QUEUE_FULL: user append not_started")


def _append_message_with_revision(
    store: object,
    payload: dict,
    expected_revision: object,
    *,
    after_append_in_tx=None,
    durable: bool = False,
) -> object:
    """在持有规范修订时透传 CAS 期望版本，同时兼容无 kwargs 的单参测试替身。"""
    from ..conversation.store_messages import MessageStore

    messages = store.messages
    append_fn = messages.append
    if isinstance(messages, MessageStore) and "append" not in messages.__dict__:
        return append_fn(
            payload,
            expected_history_revision=expected_revision,
            after_append_in_tx=after_append_in_tx,
            durable=durable,
        )
    params = inspect.signature(append_fn).parameters
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, object] = {}
    if expected_revision is not None and ("expected_history_revision" in params or has_var_kw):
        kwargs["expected_history_revision"] = expected_revision
    if after_append_in_tx is not None and ("after_append_in_tx" in params or has_var_kw):
        kwargs["after_append_in_tx"] = after_append_in_tx
    if durable and ("durable" in params or has_var_kw):
        kwargs["durable"] = True
    if kwargs:
        return append_fn(payload, **kwargs)
    return append_fn(payload)


def _merge_ledger_progress(target: dict, source: dict) -> None:
    for key, value in source.items():
        if key != "verified_revision":
            target[key] = value


def append_gateway_conversation_message(
    agent: SimpleAgent,
    request: dict,
    conversation: request_context.GatewayConversationContext,
    *,
    request_id: str,
    role: str,
    content: str,
    delivery_artifacts: object = (),
    operation_verification: object = None,
    terminal_tool_fold: object = None,
    assistant_turn: GatewayAssistantTurn | None = None,
    assistant_part_id: str = "final",
    defer_index_pending: bool = False,
    index_rows: RequestIndexRows | None = None,
) -> bool:
    from ..conversation.store_messages import ConversationHistoryChanged
    from . import request_context
    from .request_errors import GatewayHistoryPreparationPending

    empty_terminal = (
        role == "assistant" and assistant_part_id == "final"
        and assistant_turn is not None and assistant_turn.permits_empty_content()
    )
    if not conversation.thread_id or (not content and not empty_terminal):
        return not conversation.thread_id
    store = getattr(agent, "conversation_store", None)
    metadata = request.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    channel_message_id = str(metadata.get("message_id") or "") if role == "user" else ""
    try:
        ledger = GatewayHistoryLedger(store)
        progress = {}
        revision = getattr(conversation, "history_revision", None)
        is_first = role == "user" and defer_index_pending
        needs_revision = is_first and revision is not None
        normalized_part_id = (
            str(assistant_part_id or "final").strip() or "final" if role == "assistant" else ""
        )
        execution_attempt_id = str(request.get("execution_attempt_id") or "")
        turn_end_reason = assistant_turn.end_reason if assistant_turn else ""
        source_progress = getattr(conversation, "history_repair_progress", {}) if is_first else {}
        repair_dir = Path(store.storage.root) / "message_repairs"

        entry_metadata: dict[str, object] = {
            "conversation_request_id": request_id,
            "gateway_request_id": request_id,
            "delivery_artifacts": _metadata_artifact_refs(delivery_artifacts),
        }
        if role == "user":
            # 当前用户消息的消息级来源=回合冻结事实（显式不可学原样保留）；旧线程上下文无来源时
            # 只给本条补用户对话来源，不追认历史；后台/派活唤醒不经过本入口。
            frozen = thread_source_projection(getattr(conversation, "learning_source", None))
            entry_metadata[LEARNING_SOURCE_KEY] = frozen or user_dialogue_projection()
        if role == "assistant":
            _add_gateway_assistant_metadata(
                entry_metadata, request, normalized_part_id, operation_verification,
                terminal_tool_fold, assistant_turn,
            )

        with _thread_append_lock(store, conversation.thread_id):
            entry = None
            max_cas_attempts = 1 if defer_index_pending else 3
            total_passes = max_cas_attempts if defer_index_pending else max_cas_attempts + 1
            for attempt in range(total_passes):
                ready = False
                already_matched = False
                ro_verified = False
                verify_progress: dict[str, object] = {}
                # 先走无锁只读快照检查；稳态已追平线程无需对 .gateway-history.sqlite3 加写锁。
                try:
                    with ledger.read_connection() as ro_conn:
                        if ro_conn is not None:
                            if is_first:
                                _validate_first_user_append_preflight(
                                    ro_conn, store, request, conversation,
                                    revision=revision, needs_revision=needs_revision,
                                    source_progress=source_progress, repair_dir=repair_dir,
                                )
                            if ledger.append_index_ready(
                                ro_conn, conversation.thread_id, progress=verify_progress, read_only=True
                            ):
                                ro_verified = True
                                ready = True
                                already_matched = ledger.matches(
                                    ro_conn, conversation.thread_id, role=role, request_id=request_id,
                                    channel_message_id=channel_message_id, assistant_part_id=normalized_part_id,
                                    execution_attempt_id=execution_attempt_id,
                                    turn_end_reason=turn_end_reason,
                                )
                except HistoryLedgerChanged:
                    ro_verified = False
                    ready = False
                    already_matched = False
                    verify_progress.clear()

                if not ro_verified:
                    with ledger.connection() as ledger_conn:
                        if is_first:
                            _validate_first_user_append_preflight(
                                ledger_conn, store, request, conversation,
                                revision=revision, needs_revision=needs_revision,
                                source_progress=source_progress, repair_dir=repair_dir,
                            )
                            if needs_revision:
                                ready = ledger.append_index_ready(
                                    ledger_conn, conversation.thread_id, progress=verify_progress
                                )
                            else:
                                ready = ledger.catch_up(
                                    ledger_conn, conversation.thread_id, progress=verify_progress
                                )
                            if not ready and needs_revision:
                                if request_context._schedule_history_repair(store, conversation.thread_id, foreground=True):
                                    raise GatewayHistoryPreparationPending(request, conversation.thread_id, {
                                        **source_progress, "preflight_reason": "background_repair_pending",
                                    })
                                raise HistoryIndexPending("GATEWAY_HISTORY_REPAIR_QUEUE_FULL: user append not_started")
                        else:
                            ready = ledger.catch_up(
                                ledger_conn, conversation.thread_id, progress=verify_progress
                            )
                        if ready:
                            already_matched = ledger.matches(
                                ledger_conn, conversation.thread_id, role=role, request_id=request_id,
                                channel_message_id=channel_message_id, assistant_part_id=normalized_part_id,
                                execution_attempt_id=execution_attempt_id,
                                turn_end_reason=turn_end_reason,
                            )

                if not ready:
                    _merge_ledger_progress(progress, verify_progress)
                    # 正常退出原事务后才抛准备中，避免回滚刚推进的有界水位；正文尚未追加。
                    if defer_index_pending and role == 'user':
                        pending = GatewayHistoryPreparationPending(request, conversation.thread_id, progress)
                        if pending.progressed:
                            raise pending
                        raise HistoryIndexPending('GATEWAY_HISTORY_INDEX_STALLED: no proven progress; no append or automatic replay')
                    logger.warning('GATEWAY_HISTORY_INDEX_PENDING thread=%s; append not_started, retry repair', conversation.thread_id)
                    return False

                if already_matched:
                    if role == "user" and index_rows is not None:
                        _index_the_question_again(agent, store, conversation.thread_id, request_id, index_rows)
                    return True

                if attempt >= max_cas_attempts:
                    # 跨进程 CAS 连续碰撞耗尽后交由 repair 队列兜底，避免重复落盘或直接丢失。
                    logger.warning(
                        "会话消息 CAS 重试耗尽，转入延迟修复(thread=%s, role=%s)",
                        conversation.thread_id,
                        role,
                    )
                    return False

                expected_revision = (
                    revision if needs_revision else verify_progress.get("verified_revision")
                )
                payload = {
                    "thread_id": conversation.thread_id,
                    "role": role,
                    "content": content,
                    "channel": gateway_request_channel(request) or thread_channel(store, conversation.thread_id),
                    "channel_message_id": channel_message_id,
                    "metadata": entry_metadata,
                    # 车道一次就拿到的问题，到这里才和用户消息一起登记这次发言；等车道时已经登记过的不会再算一次。
                    "user_activity_request_id": request_id if role == "user" else "",
                }
                # 必须在退出 ledger.connection() 释放 SQLite 写锁之后再执行 transcript 落盘 I/O；
                # owner runtime.db 模式下由 after_append_in_tx 在消息去重同一个事务内一并登记网关历史。
                try:
                    entry = _append_message_with_revision(
                        store,
                        payload,
                        expected_revision,
                        after_append_in_tx=ledger.record_appended_entry_in_tx if ledger.uses_runtime_db else None,
                    )
                    break
                except ConversationHistoryChanged:
                    if defer_index_pending:
                        raise
        if entry is None:
            return False
        try:
            if index_rows is None:
                index_conversation_message(agent, store, entry)
            elif (row := conversation_record(agent, store, entry)) is not None:
                index_rows.add(row)
        except Exception as exc:
            logger.warning(
                "会话消息索引失败(thread=%s, message=%s): %s: %s",
                conversation.thread_id,
                entry.message_id,
                type(exc).__name__,
                exc,
            )
            indexed = getattr(agent, "_conversation_indexed_threads", set())
            indexed.discard(conversation.thread_id)
        return True
    except ConversationHistoryChanged as exc:
        if defer_index_pending:
            raise GatewayHistoryPreparationPending(request, conversation.thread_id, {
                **getattr(conversation, "history_repair_progress", {}),
                "preflight_reason": "canonical_history_changed",
            }) from exc
        raise
    except GatewayHistoryPreparationPending:
        logger.info('GATEWAY_HISTORY_INDEX_PENDING thread=%s; append not_started, same request deferred', conversation.thread_id)
        raise
    except Exception as exc:
        logger.error(
            "会话消息持久化失败(thread=%s, role=%s): %s: %s",
            conversation.thread_id,
            role,
            type(exc).__name__,
            exc,
        )
        if defer_index_pending:
            raise
        return False


def _add_gateway_assistant_metadata(
    metadata: dict[str, object],
    request: dict,
    part_id: str,
    operation_verification: object,
    terminal_tool_fold: object,
    assistant_turn: GatewayAssistantTurn | None,
) -> None:
    metadata["assistant_part_id"] = part_id
    if request.get("execution_attempt_id"):
        metadata["gateway_execution_attempt_id"] = str(request["execution_attempt_id"])
    if operation_verification is not None:
        metadata["operation_verification"] = public_operation_verification(operation_verification)
    if isinstance(terminal_tool_fold, dict):
        fold = dict(terminal_tool_fold)
        if fold:
            metadata[TERMINAL_TOOL_FOLD_METADATA_KEY] = fold
    if part_id == "final" and assistant_turn is not None:
        metadata.update(assistant_turn.metadata())


# LLM: Delayed repair preserves the same canonical request identity, sanitized body, artifacts,
# operation facts, terminal native messages and turn-end reason as normal append; no repair may lose history.
# 展示通道与正常提交共用 resolver，不把 owner provider 当作本地 TUI 的外部投递通道。
# 函数用途: 写失败时保存原消息与结束原因，包括空正文中断、截断或错误；补交不再次执行任务。
def _queue_gateway_conversation_repair(
    agent: SimpleAgent,
    request: dict,
    conversation: request_context.GatewayConversationContext,
    *,
    request_id: str,
    role: str,
    content: str,
    delivery_artifacts: object = (),
    operation_verification: object = None,
    terminal_tool_fold: object = None,
    assistant_turn: GatewayAssistantTurn | None = None,
    assistant_part_id: str = "final",
) -> None:
    store = getattr(agent, "conversation_store", None)
    root = getattr(getattr(store, "storage", None), "root", None)
    empty_terminal = (
        role == "assistant" and assistant_part_id == "final"
        and assistant_turn is not None and assistant_turn.permits_empty_content()
    )
    if not root or not conversation.thread_id or (not content and not empty_terminal):
        return
    repair_metadata: dict[str, object] = {
        "conversation_request_id": request_id,
        "gateway_request_id": request_id,
        "repair": True,
        "gateway_repair_queued_at_ns": time.time_ns(),
        "delivery_artifacts": _metadata_artifact_refs(delivery_artifacts),
    }
    normalized_part_id = str(assistant_part_id or "final").strip() or "final"
    if role == "assistant":
        _add_gateway_assistant_metadata(
            repair_metadata, request, normalized_part_id, operation_verification,
            terminal_tool_fold, assistant_turn,
        )
    payload = {
        "thread_id": conversation.thread_id,
        "role": role,
        "content": content,
        "channel": gateway_request_channel(request) or thread_channel(store, conversation.thread_id),
        "channel_message_id": "",
        "metadata": repair_metadata,
    }
    # 无执行身份的旧格式保留原文件名；有身份的 final 明确带类型，旧包仍由通用重放消费。
    # 每条 commentary 保留独立编号，不与 final 覆盖。
    if role == "assistant" and normalized_part_id != "final":
        filename = f"{request_id}-{role}-{normalized_part_id.replace(':', '-')}.json"
    else:
        filename = f"{request_id}-{role}.json"
    # 同一请求不同执行尝试或终态的待补交消息不能互相覆盖；旧文件仍可原样消费。
    if role == "assistant":
        identity = [repair_metadata.get("gateway_execution_attempt_id", ""),
                    repair_metadata.get("turn_end_reason", "")]
        if any(identity):
            suffix = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:24]
            priority = "1" if repair_metadata.get("turn_end_reason") == "completed" else "0"
            stem = f"{request_id}-{role}-final" if normalized_part_id == "final" else filename[:-5]
            filename = f"{stem}-{priority}-{suffix}.json"
    path = Path(root) / "message_repairs" / filename
    try:
        from .io import write_json_file_atomic

        # message_repairs 含消息正文，落盘走已私有的原子写（目录 0700、文件出生 0600）；
        # 无需持 .gateway-history.sqlite3 写锁，由 _legacy_source_stamp 侦测新文件。
        write_json_file_atomic(path, payload)
        indexed = getattr(agent, "_conversation_indexed_threads", set())
        indexed.discard(conversation.thread_id)
    except Exception as exc:
        logger.error("会话修复记录写入失败(%s): %s: %s", path, type(exc).__name__, exc)


# LLM: 接着做一个被打断的请求：问题早已写进正文，检索库那一行可能随上一个进程一起没了。问题在正文末尾附近，看最近几条就够；
#   没找到、读不出都不影响回答，只是这一行仍然搜不到。
# 函数用途: 把这个请求的问题重新放进这一次要写的检索行里。
def _index_the_question_again(agent, store, thread_id: str, request_id: str, index_rows: RequestIndexRows) -> None:
    for entry in reversed(store.messages.recent(thread_id)):
        if entry.role == "user" and entry.metadata.get("gateway_request_id") == request_id:
            if (row := conversation_record(agent, store, entry)) is not None:
                index_rows.add(row)
            return


# LLM: 原锁内封口后按thread/request/part补交；隔离失败也降级，坏包不占100个可读包预算，去重仍保守，不重做工具。
# 函数用途: 在加载历史前修复半行和该线程延迟消息，坏修复包不阻断其他线程。
def repair_gateway_conversation_messages(
    store: object, thread_id: str, load_errors: list[dict], *,
    progress=None, limit=None, max_bytes=None, deadline=None, migrate_only=False,
) -> None:
    _repair_gateway_conversation_messages(store, thread_id, load_errors, progress=progress,
        limit=limit, max_bytes=max_bytes, deadline=deadline, migrate_only=migrate_only)


def _rebegin_ledger_transaction(conn: object, *, immediate: bool, blocking: bool) -> None:
    if getattr(conn, "in_transaction", False):
        return
    sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
    max_retries = 3 if blocking else 0
    attempt = 0
    while True:
        try:
            conn.execute(sql)
            return
        except sqlite3.OperationalError as exc:
            if attempt >= max_retries or not _is_transient_sqlite_lock_error(exc):
                raise
            attempt += 1
            time.sleep(jittered_backoff(attempt, base_delay=0.01, max_delay=0.08))


def _repair_gateway_conversation_messages(
    store, thread_id, load_errors, *, progress=None, limit=None,
    max_bytes=None, deadline=None, migrate_only=False, connection=None, blocking=True,
    legacy_verified=False, expected_legacy_stamp=None,
):
    from ..conversation.store_messages import ConversationHistoryChanged, fsync_transcript_file

    report = dict(repair_thread_id=thread_id, legacy_complete=False,
                  legacy_source_stamp=None, legacy_entries_advanced=0, repairs_imported=0,
                  repairs_consumed=0, transcript_appended=0, repairs_remaining=True,
                  index_ready=False, repair_error=False, repair_error_code="", visited_entries=0, visited_bytes=0)
    budget = 1000 if limit is None else max(0, limit)
    byte_budget = TRANSCRIPT_MAX_SEGMENT_BYTES if max_bytes is None else max(0, max_bytes)
    root = getattr(getattr(store, "storage", None), "root", None)
    if root is None:
        report.update(repair_error=True, repair_error_code="GATEWAY_HISTORY_ROOT_MISSING")
        if progress is not None:
            progress.update(report)
        return
    # 无可用额度不能封尾、发现目录或打开账本，更不能把非正文目录项算成恢复进度。
    if budget == 0 or byte_budget == 0 or (deadline is not None and time.monotonic() >= deadline):
        if progress is not None:
            progress.update(report)
        return
    repair_dir = Path(root) / "message_repairs"
    ledger = GatewayHistoryLedger(store)
    append_attempted = False
    thread_lock_holder = None
    thread_lock_acquired = False
    try:
        # 所有非 migrate_only 的线程修复必须以 per-thread append lock 为最外层锁，严禁在持 ledger 连接时等待该锁。
        if connection is None and thread_id and not migrate_only:
            thread_lock_holder = _thread_append_lock(store, thread_id)
            if blocking:
                thread_lock_holder.lock.acquire()
                thread_lock_acquired = True
            elif not thread_lock_holder.try_acquire():
                report.update(
                    repair_error=True,
                    repair_error_code="GATEWAY_HISTORY_THREAD_APPEND_BUSY",
                    repair_retryable=True,
                )
                _degrade(
                    load_errors,
                    {
                        "error_code": "GATEWAY_HISTORY_THREAD_APPEND_BUSY",
                        "code": "GATEWAY_HISTORY_THREAD_APPEND_BUSY",
                        "retryable": True,
                        "transcript_side_effects": "not_started",
                        "next_action": "Retry thread history repair after concurrent append completes",
                        "context": "gateway.conversation.repair.thread_lock",
                    },
                )
                return
        if thread_id and not migrate_only:
            reopen_conn = connection is not None and connection.in_transaction
            if reopen_conn:
                connection.commit()
            try:
                store.messages.seal_torn_tail(thread_id, **({} if blocking else {"blocking": False}))
            except Exception as exc:
                report.update(repair_error=True, repair_error_code=history_repair_error_code(exc),
                              repair_retryable=history_repair_error_retryable(exc))
                _degrade(load_errors, runtime_error_report(exc, context='gateway.conversation.tail_seal'))
                return
            if reopen_conn:
                _rebegin_ledger_transaction(connection, immediate=False, blocking=blocking)
        with (ledger.connection(durable=not legacy_verified) if connection is None else nullcontext(connection)) as conn:
            if legacy_verified:
                if _legacy_source_stamp(repair_dir) != expected_legacy_stamp:
                    raise HistoryLedgerChanged("legacy repairs appeared before thread indexing")
                visited = used = 0
                report.update(legacy_complete=True, legacy_source_stamp=expected_legacy_stamp)
            else:
                discovery = {}
                expected_stamp = _legacy_source_stamp(repair_dir)
                candidates, exhausted = (legacy_repair_page(repair_dir, budget, progress=discovery)
                                         if expected_stamp is not None else ([], True))
                report['visited_entries'] = len(candidates)
                imported = visited = used = 0
                quarantine_failed = False
                succeeded = False
                try:
                    for entry in candidates:
                        if _legacy_source_stamp(repair_dir) != expected_stamp:
                            raise DataCorruptionError('GATEWAY_REPAIR_SOURCE_CHANGED: discard discovery cursor and reconcile fresh source')
                        if deadline is not None and time.monotonic() >= deadline:
                            exhausted = False
                            break
                        visited += 1
                        if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                            continue
                        path = Path(entry.path)
                        size = path.stat().st_size
                        if used + size > byte_budget:
                            visited -= 1
                            exhausted = False
                            break
                        used += size
                        current = read_json_file_report(path, context="gateway.conversation.repair.read")
                        if current.load_error is not None:
                            try:
                                archived = archive_ledger_file(path, repair_dir / LEDGER_ARCHIVE_DIR)
                            except Exception as exc:
                                archived = False
                                _degrade(load_errors, runtime_error_report(exc, context='gateway.conversation.repair.quarantine'))
                            expected_stamp = _legacy_source_stamp(repair_dir)
                            quarantine_failed |= not archived
                            _degrade(load_errors, current.load_error)
                            logger.warning('GATEWAY_REPAIR_FILE_QUARANTINED path=%s archived=%s', path, archived)
                            continue
                        ledger.import_repair(conn, entry.name, current.payload, path.stat().st_mtime_ns)
                        conn.commit()
                        imported += 1
                        path.unlink(missing_ok=True)
                        expected_stamp = _legacy_source_stamp(repair_dir)
                    if _legacy_source_stamp(repair_dir) != expected_stamp:
                        raise DataCorruptionError('GATEWAY_REPAIR_SOURCE_CHANGED: discard discovery cursor and reconcile fresh source')
                    conn.commit()
                    succeeded = visited == len(candidates) and not quarantine_failed
                finally:
                    acknowledge_legacy_repair_page(repair_dir, succeeded=succeeded)
                report.update(legacy_complete=exhausted and succeeded,
                              legacy_entries_advanced=visited if not exhausted or imported else 0, repairs_imported=imported,
                              legacy_source_stamp=_legacy_source_stamp(repair_dir),
                              visited_entries=len(candidates), visited_bytes=used)
                if quarantine_failed:
                    report.update(repair_error=True, repair_error_code='GATEWAY_REPAIR_QUARANTINE_FAILED')
                if not report["legacy_complete"] and not (exhausted and quarantine_failed):
                    _degrade(load_errors, runtime_error_report(
                        HistoryIndexPending('GATEWAY_REPAIR_MIGRATION_PENDING: bounded import incomplete; no transcript append, retry'),
                        context='gateway.conversation.repair.migration'))
                    return
            if migrate_only:
                return
            initial_progress: dict[str, object] = {}
            report["index_ready"] = ledger.catch_up(conn, thread_id, progress=initial_progress)
            _merge_ledger_progress(report, initial_progress)
            verified_revision = initial_progress.get("verified_revision")
            if not report["index_ready"]:
                return
            pending = conn.execute(
                "SELECT id,length(CAST(payload AS BLOB)) FROM repairs WHERE thread=? ORDER BY queued,id LIMIT ?",
                (thread_id, min(100, max(0, budget - visited))),
            ).fetchall()
            report['visited_entries'] += len(pending)
            consumed = 0
            for repair_id, size in pending:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if used + size > byte_budget:
                    break
                used += size
                raw = conn.execute('SELECT payload FROM repairs WHERE id=?', (repair_id,)).fetchone()[0]
                payload = json.loads(raw)
                metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
                role = str(payload.get("role") or "")
                req_id = str(metadata.get("gateway_request_id") or "")
                channel_msg_id = str(payload.get("channel_message_id") or "")
                part_id = str(metadata.get("assistant_part_id") or "final")
                attempt_id = str(metadata.get("gateway_execution_attempt_id") or "")
                end_reason = str(metadata.get("turn_end_reason") or "")
                max_cas_attempts = 3
                row_resolved = False
                for _cas_attempt in range(max_cas_attempts):
                    if ledger.matches(
                        conn, thread_id, role=role, request_id=req_id,
                        channel_message_id=channel_msg_id, assistant_part_id=part_id,
                        execution_attempt_id=attempt_id, turn_end_reason=end_reason,
                    ):
                        fsync_transcript_file(store.storage.message_path(thread_id))
                        row_resolved = True
                        break
                    # 先提交并释放 SQLite 写锁，避免在最多 100 条补交的 transcript I/O 期间长持写锁。
                    if getattr(conn, "in_transaction", False):
                        conn.commit()
                    prev_append_attempted = append_attempted
                    append_attempted = True
                    try:
                        _append_message_with_revision(store, payload, verified_revision, durable=True)
                        report["transcript_appended"] += 1
                        _rebegin_ledger_transaction(conn, immediate=(connection is None), blocking=blocking)
                        step_progress: dict[str, object] = {}
                        if not ledger.catch_up(conn, thread_id, progress=step_progress):
                            raise HistoryIndexPending("GATEWAY_HISTORY_INDEX_PENDING: append committed, indexing pending; retry safely")
                        _merge_ledger_progress(report, step_progress)
                        verified_revision = step_progress.get("verified_revision")
                        row_resolved = True
                        break
                    except ConversationHistoryChanged as exc:
                        # CAS 失败代表写入前即被跨进程推进，本条并未发生 transcript 副作用。
                        append_attempted = prev_append_attempted
                        _rebegin_ledger_transaction(conn, immediate=(connection is None), blocking=blocking)
                        step_progress = {}
                        caught_up = ledger.catch_up(conn, thread_id, progress=step_progress)
                        _merge_ledger_progress(report, step_progress)
                        verified_revision = step_progress.get("verified_revision")
                        if ledger.matches(
                            conn, thread_id, role=role, request_id=req_id,
                            channel_message_id=channel_msg_id, assistant_part_id=part_id,
                            execution_attempt_id=attempt_id, turn_end_reason=end_reason,
                        ):
                            fsync_transcript_file(store.storage.message_path(thread_id))
                            row_resolved = True
                            break
                        if not caught_up:
                            report["index_ready"] = False
                            if (
                                step_progress.get("cursor_after", 0) > step_progress.get("cursor_before", 0)
                                or step_progress.get("source_advanced")
                            ):
                                break
                            err = HistoryIndexPending(
                                "GATEWAY_HISTORY_INDEX_PENDING: canonical history changed during repair; retry safely"
                            )
                            err.retryable = True
                            err.effect_outcome = "not_started"
                            raise err from exc
                if not row_resolved:
                    if not report["index_ready"]:
                        break
                    err = HistoryIndexPending(
                        "GATEWAY_HISTORY_CAS_RETRY_EXHAUSTED: canonical history changed during repair; retry safely"
                    )
                    err.retryable = True
                    err.effect_outcome = "not_started"
                    raise err
                conn.execute("DELETE FROM repairs WHERE id=?", (repair_id,))
                consumed += 1
                report['visited_bytes'] = used
            conn.commit()
            report["repairs_consumed"] = consumed
            report["repairs_remaining"] = conn.execute("SELECT 1 FROM repairs WHERE thread=? LIMIT 1", (thread_id,)).fetchone() is not None
    except Exception as exc:
        if connection is not None:
            connection.rollback()
        report.update(repair_error=True, repair_error_code=history_repair_error_code(exc),
                      repair_retryable=history_repair_error_retryable(exc),
                      legacy_entries_advanced=0, repairs_imported=0, repairs_consumed=0)
        error = runtime_error_report(exc, context="gateway.conversation.repair")
        error.update(transcript_side_effects='unknown' if append_attempted else 'not_started',
                     next_action='Reconcile canonical history and queue; do not rerun model or tools')
        load_errors.append(error)
    finally:
        if thread_lock_acquired and thread_lock_holder is not None:
            thread_lock_holder.release()
        if progress is not None:
            progress.update(report)


def _legacy_source_stamp(directory):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISDIR(info.st_mode):
        raise DataCorruptionError("GATEWAY_HISTORY_REPAIR_DIR_UNSAFE: expected original directory")
    return (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)


def history_repair_error_retryable(exc):
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, RuntimeDatabaseRecoveryRequired

    if isinstance(exc, RuntimeDatabaseRecoveryRequired):
        return False
    if isinstance(exc, (RuntimeDatabaseDeferred, BlockingIOError, TimeoutError)):
        # 后台重核无业务重放。即使连接代次暂不能重试请求，也保留历史等待责任。
        return True
    if isinstance(exc, sqlite3.OperationalError):
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                        sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL)
    if isinstance(exc, OSError):
        return exc.errno in (errno.EAGAIN, errno.EBUSY, errno.EINTR, errno.EMFILE, errno.ENFILE,
                             errno.ENOENT, errno.ENOSPC, errno.ETIMEDOUT)
    return getattr(exc, "retryable", False) is True and getattr(exc, "effect_outcome", None) == "not_started"


def history_repair_error_code(exc):
    code = getattr(exc, "error_code", None) or getattr(exc, "sqlite_errorname", None)
    if isinstance(exc, DataCorruptionError):
        head, _, _ = str(exc).partition(":")
        if head.startswith("GATEWAY_") and head.isidentifier():
            return head
    return code or type(exc).__name__


def history_repair_ready(progress):
    return (progress.get("legacy_complete") is True and progress.get("repairs_remaining") is False
            and progress.get("index_ready") is True and progress.get("repair_error") is False)


# LLM: 本地队列的 source 由 submit_gateway_ask 写入，metadata.channel 是 owner provider，二者不能混用。
# 只把两个精确本地来源映射为私有展示；HTTP/IM/未知来源保留其通道策略，不改变鉴权、owner 或投递路由。
# 函数用途: 决定前台文字的路径展示策略，让多用户本地 TUI 和默认本地 TUI 一样保留绝对路径。
def gateway_request_channel(request: object) -> str:
    if not isinstance(request, dict):
        return ""
    source = str(request.get("source") or "").strip().lower()
    if source == LOCAL_CHAT_SOURCE:
        return LOCAL_CHAT_CHANNEL
    if source == "cli_gateway":
        return "gateway-cli"
    metadata = request.get("metadata")
    declared = metadata.get("channel") if isinstance(metadata, dict) else None
    return str(declared or request.get("source") or request.get("channel") or "").strip().lower()


# LLM: 只读取HTTP准入时覆盖的精确metadata键；缺少标志的历史请求不从用户名、通道或正文推断管理员。
# 函数用途: 取得当前请求已冻结的完整路径展示资格，不访问认证服务。
def gateway_request_preserves_host_paths(request: object) -> bool:
    metadata = request.get("metadata") if isinstance(request, dict) else None
    return isinstance(metadata, dict) and metadata.get("host_path_display") == "full"


# LLM: 展示与落账共用请求的通道 resolver；缺请求事实时回到会话绑定，不能从模型内容或 rich 开关猜私有性。
# 函数用途: 取得本次交付/落账所用会话的通道身份。
def gateway_conversation_channel(context: object, conversation: object) -> str:
    request = getattr(context, "request", None)
    channel = gateway_request_channel(request)
    if channel:
        return channel
    return thread_channel(
        getattr(getattr(context, "agent", None), "conversation_store", None),
        getattr(conversation, "thread_id", ""),
    )


# LLM: 这是显式用户停止的通道控制投影，不是模型答复或任务完成；原生历史由独立提交入口保存。
# 函数用途: 将已停止回合标为不投递正文，供执行器与历史保存共同使用。
def silent_user_stop_delivery() -> dict[str, object]:
    """Return the channel projection for a non-message user interruption."""
    return {
        "content": "",
        "artifact_names": [],
        "internal_signal": True,
        "projection_status": "suppressed_user_stop",
    }
