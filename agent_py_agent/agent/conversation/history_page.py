# LLM: 历史页仅倒读同一canonical JSONL，共用物理LF尾界；游标不进入模型、执行状态或Compact，不改正文。
#   普通工作片合页，超长工作片按记录边界分段。
# 模块用途: 按页读取会话（限制每次记录数与累计字节），为历史显示和精确请求原文查找提供分页；调用方自行按结构化身份筛选。

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from ..common.json_io import complete_jsonl_end
from ..runtime_errors import DataCorruptionError
from .message_scan import MessageReadDeferred, TranscriptReader, transcript_manifest
from .models import MessageLogEntry


# LLM: 显示分组只依据持久身份字段；正文、时间和任务名称不得成为分组依据。
# 函数用途: 前台统一按Gateway请求、child按attempt分组；过程检查点不能把同片user/final切成多个页面。
def history_group_identity(row: object) -> str:
    metadata = getattr(row, "metadata", {})
    metadata = metadata if isinstance(metadata, dict) else {}
    if metadata.get("gateway_request_id") and not metadata.get("background_delivery_reason"):
        return str(metadata["gateway_request_id"])
    if metadata.get("agent_attempt_id"):
        # 同次尝试可能有多个 Goal 回合，检查点保存的是对应回合的请求号。
        turn_id = metadata.get("conversation_request_id")
        return turn_id if isinstance(turn_id, str) and turn_id.strip() else str(metadata["agent_attempt_id"])
    return str(
        metadata.get("background_transcript_request_id")
        or metadata.get("conversation_request_id")
        or metadata.get("gateway_request_id")
        or metadata.get("agent_attempt_id")
        or getattr(row, "message_id", "")
    )


# LLM: 两端偏移来自同一次文件快照，后到追加不改变本页；errors 非空时调用方不得推进任一游标。
# 类用途: 携带一页按时间排列的记录、更早入口和实时续读位置。
@dataclass(frozen=True)
class ConversationHistoryPage:
    rows: tuple[MessageLogEntry, ...] = ()
    before: int = 0
    after: int = 0
    errors: tuple[dict[str, str], ...] = ()


# LLM: 目标窗口保留普通工作片；800 条/8MiB 到达后必须按 canonical 行边界续页，不改变消息身份或状态。
# 函数用途: 倒读有界历史页；忽略未完成尾行，单条记录完整读取，超长工作片下次上翻继续。
def read_conversation_history_page(
    path: Path, thread_id: str, *, before: int | None = None, limit: int = 80, read_budget=None,
) -> ConversationHistoryPage:
    try:
        if not path.exists() and before in (None, 0) and transcript_manifest(path) is None:
            return ConversationHistoryPage()
        with TranscriptReader(path, read_budget=read_budget) as handle:
            return read_open_history_page(handle, thread_id, before=before, limit=limit)
    except (OSError, ValueError, TypeError, UnicodeError, DataCorruptionError, MessageReadDeferred) as exc:
        return _history_page_error(exc)


def read_open_history_page(
    handle: TranscriptReader, thread_id: str, *, before: int | None, limit: int,
) -> ConversationHistoryPage:
    """在调用方已经打开的本次同线程快照上分页，不另开路径或改变已冻结尾界。"""
    try:
        # 读取器已在同一快照上找到完整 LF 尾界，不必为首页重扫最后一块。
        end = handle.complete_end if before is None else int(before)
        if end < 0 or end > handle.complete_end:
            raise ValueError("history cursor outside transcript")
        if end and not _ends_in_lf(handle, end):
            # 默认页仍能找到上一个完整行；调用方指定的游标则不能挪动。
            if before is None:
                end = complete_jsonl_end(handle, end)
            if before is not None or (end and not _ends_in_lf(handle, end)):
                raise ValueError("history cursor must be a complete row boundary")
        selected: list[MessageLogEntry] = []
        start, oldest_group = end, ""
        for offset, line in _rows_backward(handle, end):
            if selected and (len(selected) >= 800 or end - offset > 8 * 1024 * 1024):
                break
            raw = json.loads(line.decode("utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("invalid history row")
            row = MessageLogEntry.from_dict(raw)
            if row.thread_id != thread_id or not row.message_id or not row.role:
                raise ValueError("invalid history identity")
            group = history_group_identity(row)
            if len(selected) >= max(1, min(800, int(limit))) and group != oldest_group:
                break
            selected.append(row)
            start, oldest_group = offset, group
        return ConversationHistoryPage(tuple(reversed(selected)), start, end)
    except (OSError, ValueError, TypeError, UnicodeError, DataCorruptionError, MessageReadDeferred) as exc:
        return _history_page_error(exc)


def _history_page_error(exc: Exception) -> ConversationHistoryPage:
    return ConversationHistoryPage(errors=({
        "error_code": "CLIENT_HISTORY_LOAD_FAILED", "error_type": type(exc).__name__,
    },))


# LLM: 反向块读取保留跨块 UTF-8/长行原字节；只在完整行处解码，偏移不以字符数计算。
# 函数用途: 从给定完整行末向前逐条产生消息及其起始字节位置。
def _rows_backward(handle: BinaryIO, end: int) -> Iterator[tuple[int, bytes]]:
    position, pending = end, b""
    while position:
        step = min(position, 65536)
        position -= step
        handle.seek(position)
        block = handle.read(step) + pending
        parts = block.split(b"\n")
        right = position + len(block)
        for line in reversed(parts[1:]):
            start = right - len(line)
            if line.strip():
                yield start, line
            right = start - 1
        pending = parts[0]
    if pending.strip():
        yield 0, pending


def _ends_in_lf(handle: BinaryIO, end: int) -> bool:
    handle.seek(end - 1)
    return handle.read(1) == b"\n"
