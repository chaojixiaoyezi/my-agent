# LLM: Gateway记忆仍沿原owner Agent，历史共用显式Store分页叶子；C只能传已认证owner原只读库，不能借此创建会话或写记忆。
# 模块用途: 为终端、飞书和未来Web提供记忆操作与同一份历史显示分页，保持原配对、媒体及游标语义。

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..common.fast_dataclass import fast_frozen
from ..conversation.history_display import conversation_history_display_events
from ..conversation.models import is_audit_background_transcript_entry
from .control_service import GatewayControlScope, resolve_gateway_scope_agent


# LLM: Memory result 只投影用户可见记录字段和稳定错误码；底层路径、异常正文、候选审核内部状态不得出 Gateway。
# 类用途: 表示一次记忆查询或显式保存的结构化结果。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayClientMemoryResult:
    operation: str
    ok: bool
    records: tuple[dict[str, object], ...] = ()
    error_code: str = ""
    # 后台记忆提取状态（curator_extraction_status 的结构化投影）；只在请求显式带 include_status 时才有。
    status: dict[str, object] | None = None

    # LLM: 序列化字段是 HTTP 与各前端共用合同，新增字段必须保持向后兼容：没要状态的老请求回执逐字节不变。
    # 函数用途: 转换成可发送的 JSON 字典。
    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "operation": self.operation,
            "ok": self.ok,
            "records": [dict(item) for item in self.records],
            "error_code": self.error_code,
        }
        if self.status is not None:
            payload["status"] = dict(self.status)
        return payload


# LLM: History result 分开保存预览、显示、向前分页和实时游标；游标只用于展示，不回灌模型。
# 类用途: 表示同 owner/channel/conversation 的预览、正文恢复和读取错误。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayClientHistoryResult:
    ok: bool
    thread_id: str = ""
    turns: tuple[dict[str, str], ...] = ()
    load_errors: tuple[dict[str, object], ...] = ()
    display_events: tuple[dict[str, object], ...] = ()
    message_cursor: int = 0
    before_message_cursor: int = 0
    has_older: bool = False
    active_request_id: str = ""
    in_flight_status: str = "idle"
    turn_phase: str = ""
    stream_cursor: int = 0
    progress_path: str = ""
    queued_request_ids: tuple[str, ...] = ()

    # LLM: HTTP 投影区分预览和 display-only 事件，不输出内部 envelope、服务端路径或异常原文。
    # 函数用途: 转换成各前端共用的公开历史合同。
    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "thread_id": self.thread_id,
            "turns": [dict(item) for item in self.turns],
            "load_errors": [dict(item) for item in self.load_errors],
            "display_events": [dict(item) for item in self.display_events],
            "message_cursor": self.message_cursor,
            "before_message_cursor": self.before_message_cursor,
            "has_older": self.has_older,
            "active_request_id": self.active_request_id,
            "in_flight_status": self.in_flight_status,
            "turn_phase": self.turn_phase,
            "stream_cursor": self.stream_cursor,
            "progress_path": self.progress_path,
            "queued_request_ids": list(self.queued_request_ids),
        }


# LLM: 操作选择只读显式 operation 枚举；自然语言 query/content 不得改变路由、权限或写入类型。
# 函数用途: 在已解析 owner 的长期记忆服务中查询最近记录、搜索或保存一条明确事实。
def execute_gateway_client_memory(
    base_agent: object,
    *,
    scope: GatewayControlScope,
    operation: str,
    query: str = "",
    content: str = "",
    kind: str = "fact",
    limit: int = 5,
    include_status: bool = False,
) -> GatewayClientMemoryResult:
    normalized = str(operation or "").strip().lower()
    if normalized not in {"recent", "search", "remember"}:
        return GatewayClientMemoryResult(normalized, False, error_code="UNSUPPORTED_OPERATION")
    try:
        owner_agent = resolve_gateway_scope_agent(base_agent, scope)
        status = owner_extraction_status(owner_agent) if include_status and normalized == "recent" else None
        bounded_limit = _bounded_limit(limit)
        if normalized == "remember":
            record = owner_agent.remember(str(content or "").strip(), kind=str(kind or "fact"))
            records = (memory_record_payload(record),)
        elif normalized == "search":
            records = tuple(
                memory_record_payload(record)
                for record in owner_agent.recall(str(query or "").strip(), bounded_limit)
            )
        else:
            records = tuple(
                memory_record_payload(record)
                for record in list(owner_agent.memory.all())[-bounded_limit:]
            )
    except Exception as exc:  # noqa: BLE001 HTTP 合同只暴露稳定错误类别
        return GatewayClientMemoryResult(
            normalized,
            False,
            error_code=type(exc).__name__,
        )
    return GatewayClientMemoryResult(normalized, True, records=records, status=status)


# LLM: 只读：owner 记忆总闸取已解析的 owner 策略，其余同 curator_extraction_status；不建后端、不读记忆正文。
# 函数用途: 为 /memory 回执给出这个 owner 的后台记忆提取状态。
def owner_extraction_status(host: object, *, memory_enabled: bool | None = None) -> dict[str, object]:
    from ..settings.curator_profile import curator_extraction_status

    if memory_enabled is None:
        memory_enabled = bool(getattr(getattr(host, "owner_policy", None), "memory_enabled", True))
    return curator_extraction_status(host, memory_enabled=memory_enabled)


# LLM: path必须来自已认证owner原runtime resolver；只读唯一JSONL叶子，limit与公开record字段复用原合同，不构造Agent/Memory或执行搜索/学习。
# 函数用途: 为C recent返回正式长期记忆末尾记录，保原版本物化、容错和安全错误类别。
def read_gateway_client_memory_from_path(path, *, limit: int = 5,
                                         status: dict[str, object] | None = None) -> GatewayClientMemoryResult:
    from ..memory_store.jsonl import read_memory_records_from_path

    try:
        records = tuple(memory_record_payload(record)
                        for record in read_memory_records_from_path(path)[-_bounded_limit(limit):])
    except Exception as exc:  # noqa: BLE001 仅公开原错误类型，不泄露路径或异常正文
        return GatewayClientMemoryResult("recent", False, error_code=type(exc).__name__)
    return GatewayClientMemoryResult("recent", True, records=records, status=status)


# LLM: Count0保持原owner Agent解析及失败投影；之后复用同一Store叶子，不能把C或假宿主塞进Agent解析器。
#   S5-7：冷owner改读原canonical只读库，不为读取构造Agent；base/已驻留/受管账号仍走原解析与原错误。
# 函数用途: 为原业务Agent路径读取一页历史，保持原owner裁决与错误合同。
def read_gateway_client_history(
    base_agent: object,
    *,
    scope: GatewayControlScope,
    max_turns: int,
    before_message_cursor: int | None = None,
) -> GatewayClientHistoryResult:
    from .owner_conversation_store import cold_owner_read_store

    try:
        # S5-7：冷 owner 只读原 canonical 会话库，不为一次历史读取构造 Agent；其余情形沿原解析。
        store = cold_owner_read_store(base_agent, scope)
        if store is None:
            store = resolve_gateway_scope_agent(base_agent, scope).conversation_store
    except Exception as exc:  # noqa: BLE001 读取失败必须成为显式 typed error
        return GatewayClientHistoryResult(False, load_errors=(_safe_load_error(exc),))
    return read_gateway_client_history_from_store(
        store, scope=scope, max_turns=max_turns, before_message_cursor=before_message_cursor,
    )


# LLM: Store必须来自已认证owner的原库；只用原绑定解析/有界页/配对/媒体投影，不创建线程或索引，不把坏账当空。
#   前后游标保持原同次快照，显示事件不进入模型上下文；C调用方另守原lease来源。
# 函数用途: 从已选定的会话库返回原一页显示与预览，让C与Count0使用完全同一分页实现。
def read_gateway_client_history_from_store(
    store: object,
    *,
    scope: GatewayControlScope,
    max_turns: int,
    before_message_cursor: int | None = None,
) -> GatewayClientHistoryResult:
    try:
        thread, thread_error = store.threads.resolve_report(
            channel=scope.channel,
            channel_conversation_id=scope.conversation_id,
            channel_user_id=scope.user_id,
        )
    except Exception as exc:  # noqa: BLE001 读取失败必须成为显式 typed error
        return GatewayClientHistoryResult(False, load_errors=(_safe_load_error(exc),))
    if thread_error is not None:
        return GatewayClientHistoryResult(
            False,
            load_errors=(_safe_load_error(thread_error),),
        )
    if thread is None:
        return GatewayClientHistoryResult(True)
    thread_id = str(getattr(thread, "thread_id", "") or "")
    limit = _bounded_limit(max_turns, maximum=200)
    try:
        page = store.messages.history_page_report(
            thread_id,
            before=before_message_cursor,
            limit=max(16, limit * 4),
        )
    except Exception as exc:  # noqa: BLE001 同上
        return GatewayClientHistoryResult(
            False,
            thread_id=thread_id,
            load_errors=(_safe_load_error(exc),),
        )
    safe_errors = tuple(_safe_load_error(item) for item in page.errors)
    return GatewayClientHistoryResult(
        not safe_errors,
        thread_id=thread_id,
        turns=_paired_history_turns(list(page.rows), max_turns=limit),
        load_errors=safe_errors,
        display_events=conversation_history_display_events(page.rows),
        message_cursor=page.after,
        before_message_cursor=page.before,
        has_older=page.before > 0,
    )


# LLM: 记忆投影只开放稳定 ID、角色、类型和正文；attributes/source 等内部审核字段保留在服务端。
# 函数用途: 把一条正式记忆转换成前端通用记录。
def memory_record_payload(record: Any) -> dict[str, object]:
    return {
        "entry_id": str(getattr(record, "entry_id", "") or ""),
        "kind": str(getattr(record, "kind", "") or ""),
        "role": str(getattr(record, "role", "") or ""),
        "content": str(getattr(record, "content", "") or ""),
    }


# LLM: Paired client history uses only the typed final assistant part; process commentary stays
# available in canonical history but cannot become the one-line terminal answer projection.
# 函数用途: 将会话消息账本整理成最终问答回合，不让过程段覆盖最终回复。
def _paired_history_turns(
    rows: list[object],
    *,
    max_turns: int,
) -> tuple[dict[str, str], ...]:
    user_by_request: dict[str, str] = {}
    assistant_by_request: dict[str, str] = {}
    request_order: list[str] = []
    for row in rows:
        if is_audit_background_transcript_entry(row):
            continue
        metadata = getattr(row, "metadata", {})
        request_id = str(
            metadata.get("gateway_request_id") if isinstance(metadata, dict) else ""
        ).strip()
        role = str(getattr(row, "role", "") or "").strip().lower()
        content = str(getattr(row, "content", "") or "")
        if not request_id or not content:
            continue
        if role == "user":
            if request_id not in user_by_request:
                request_order.append(request_id)
            user_by_request[request_id] = content
        elif (
            role == "assistant"
            and request_id in user_by_request
            and str(metadata.get("assistant_part_id") or "final") == "final"
        ):
            assistant_by_request[request_id] = content
    complete = tuple(
        {
            "request_id": request_id,
            "user_message": user_by_request[request_id],
            "assistant_message": assistant_by_request[request_id],
        }
        for request_id in request_order
        if request_id in assistant_by_request
    )
    return complete[-max(1, int(max_turns)):]


# LLM: 数量限制是资源边界而非内容判断；无效值回落默认且 0 不表示无限。
# 函数用途: 将前端请求的记录数限制在安全范围。
def _bounded_limit(value: object, *, maximum: int = 100) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = 5
    return max(1, min(maximum, parsed))


# LLM: 客户端错误不得携带服务端路径或任意异常正文，只保留稳定错误类别。
# 函数用途: 把异常或存储错误报告压缩成安全的小型字典。
def _safe_load_error(value: object) -> dict[str, object]:
    if isinstance(value, BaseException):
        return {"error_code": "CLIENT_HISTORY_LOAD_FAILED", "error_type": type(value).__name__}
    if isinstance(value, dict):
        return {
            "error_code": str(value.get("error_code") or value.get("category") or "LOAD_FAILED"),
            "error_type": str(value.get("error_type") or ""),
        }
    return {"error_code": "CLIENT_HISTORY_LOAD_FAILED", "error_type": type(value).__name__}


__all__ = [
    "GatewayClientHistoryResult",
    "GatewayClientMemoryResult",
    "execute_gateway_client_memory",
    "read_gateway_client_memory_from_path",
    "read_gateway_client_history",
    "read_gateway_client_history_from_store",
]
