# LLM: 历史只读canonical原消息；续页复用已验证的冻结前缀，nofollow且返回前重核文件，不借paired turns或Compact摘要猜内容。
# 模块用途: 分页投影完整可见聊天记录、公开工具状态，并排除控制提示、思考与私密工具载荷。
from __future__ import annotations

import json
import math
import os
import re
import time

from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import open_readonly_file_beneath, read_bytes_beneath
from ..conversation.display_checkpoint import display_checkpoint_event
from ..conversation.models import MessageLogEntry
from ..runtime_errors import DataCorruptionError
from .conversations import CURSOR_LIFETIME_SECONDS, BoundCursor, digest, public_time
from .errors import HostAPIError
from .history_snapshot import HistorySnapshot, prove_snapshot
from .schemas import PAGE_MAX_BYTES, canonical_json

# 原消息单行的内存上限，超出明确413，不伪装损坏或空历史（bytes）。
HISTORY_RECORD_MAX_BYTES = 8 * 1024 * 1024
# 冻结首尾摘要各取的字节窗口（bytes）。
ANCHOR_SAMPLE_BYTES = 4096
# 流式复核固定前缀时的块大小（bytes）。
HASH_CHUNK_BYTES = 65536
# 为页信封与MAC游标预留的JSON字节预算（bytes）。
PAGE_ENVELOPE_RESERVE_BYTES = 8192


# LLM: 重复键必须拒绝，避免正文/角色/归属被后键无声覆盖。
# 函数用途: 严格解码一行的唯一键对象。
def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate history field")
        result[key] = value
    return result


# LLM: 严格JSON不接受NaN和Infinity，错误不带原文。
# 函数用途: 拒绝非标准数字。
def _invalid_number(value):
    raise ValueError("nonfinite history value")


# LLM: 每个原记录都验证身份/类型，即使不公开也不能把损坏文件称作完整。
# 函数用途: 解码一条固定thread的完整JSONL行。
def _entry(raw, thread_id):
    if not raw.endswith(b"\n"):
        raise ValueError("incomplete history line")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
    if (not isinstance(value, dict) or value.get("thread_id") != thread_id
            or not isinstance(value.get("message_id"), str) or not value["message_id"]
            or not isinstance(value.get("role"), str) or not isinstance(value.get("content"), str)
            or not isinstance(value.get("metadata", {}), dict)
            or type(value.get("created_at")) not in (float, int) or not math.isfinite(value["created_at"])):
        raise ValueError("invalid history record")
    value["content"].encode("utf-8")
    return MessageLogEntry.from_dict(value)


# LLM: ID只公开逻辑标识，不接受路径、URL或任意宿主元数据作为media/turn引用。
# 函数用途: 保留安全的逻辑引用。
def _public_ref(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_:.\-]{1,256}", value) else None


# LLM: 工具白名单仅含名称和结构化成功事实；绝不转发arguments/output/result或任意摘要，哪怕已标为public。
# 函数用途: 从原工具记录中生成最小公开结果。
def _tool_outcome(payload, kind=""):
    value = payload if isinstance(payload, dict) else {}
    tool = _public_ref(value.get("tool") or value.get("tool_name"))
    ok = value.get("ok") if type(value.get("ok")) is bool else None
    if kind == "tool_failed":
        ok = False
    status = "succeeded" if ok is True else "failed" if ok is False else "unknown"
    return canonical_json({"tool": tool, "ok": ok, "status": status})


# LLM: 原检查点校验器决定display关联有效性；只投影公开assistant和tool，thinking/system/start均不出站。
# 函数用途: 选择一条原记录的可见角色、阶段和已脱敏正文。
def _visible_content(entry):
    if entry.role == "display":
        event = display_checkpoint_event(entry, live=True)
        if not event:
            return None
        if event["kind"] == "assistant_completed":
            text = event["payload"].get("text")
            return ("assistant", "commentary", redact_sensitive_text(text)) if isinstance(text, str) else None
        if event["kind"] in {"tool_completed", "tool_failed"}:
            return "tool", "tool_result", _tool_outcome(event["payload"], event["kind"])
        return None
    if entry.role == "user":
        return "user", "final", redact_sensitive_text(entry.content)
    if entry.role == "assistant":
        phase = entry.metadata.get("phase", "final")
        if phase in {"final", "commentary"}:
            return "assistant", phase, redact_sensitive_text(entry.content)
    if entry.role == "tool":
        try:
            value = json.loads(entry.content)
        except (ValueError, RecursionError):
            value = {}
        return "tool", "tool_result", _tool_outcome(value)
    return None


# LLM: 字节长度以完整公开正文计，不泄露打码前的秘密长度；decode(ignore)只切掉不完整尾codepoint。
# 函数用途: 创建固定字段的公开Message并按UTF8字节预算裁剪。
def _message(entry, visible, seq, budget):
    role, phase, text = visible
    raw = text.encode("utf-8")
    refs = entry.metadata.get("media_refs", [])
    refs = list(dict.fromkeys(ref for value in refs if (ref := _public_ref(value)))) if isinstance(refs, list) else []
    turn = next((ref for key in ("turn_id", "gateway_request_id", "background_transcript_request_id")
                 if (ref := _public_ref(entry.metadata.get(key)))), None)
    return {"message_id": entry.message_id, "thread_id": entry.thread_id, "turn_id": turn, "seq": seq,
            "role": role, "phase": phase, "content": raw[:budget].decode("utf-8", errors="ignore"),
            "content_truncated": len(raw) > budget, "content_bytes": len(raw), "media_refs": refs,
            "created_at": public_time(entry.created_at)}


# LLM: 整页预算先于limit，保留连续前缀；单项JSON转义膨胀时继续字节裁剪并明确标记，不丢整条消息。
# 函数用途: 将一条消息加入有界页面，返回是否已无空间。
def _collect(rows, message, used, limit):
    if len(rows) >= limit:
        return used, True
    size = len(canonical_json(message).encode("utf-8"))
    ceiling = PAGE_MAX_BYTES - PAGE_ENVELOPE_RESERVE_BYTES
    if rows and used + size + 1 > ceiling:
        return used, True
    while not rows and size > ceiling and message["content"]:
        raw = message["content"].encode("utf-8")
        message["content"] = raw[:len(raw) // 2].decode("utf-8", errors="ignore")
        message["content_truncated"] = True
        size = len(canonical_json(message).encode("utf-8"))
    if size > ceiling:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    if used + size + 1 > ceiling:
        return used, True
    rows.append(message)
    return used + size + 1, False


def _read_entry(handle, through, thread_id):
    raw = handle.readline(min(through - handle.tell(), HISTORY_RECORD_MAX_BYTES + 1))
    return _decode_entry(raw, thread_id)


def _decode_entry(raw, thread_id):
    if len(raw) > HISTORY_RECORD_MAX_BYTES:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    entry = _entry(raw, thread_id)
    return entry, _visible_content(entry)


def _history_rows(handle, through, thread_id, offset, position, payload):
    handle.seek(position)
    rows, used = [], 0
    while handle.tell() < through:
        start = handle.tell()
        entry, visible = _read_entry(handle, through, thread_id)
        if visible is None:
            continue
        message = _message(entry, visible, offset + len(rows) + 1, payload["max_content_bytes"])
        used, full = _collect(rows, message, used, payload["limit"])
        if full:
            return rows, start
    return rows, None


# LLM: 只从原规范存储根逐段nofollow打开，拒绝硬链接；逻辑thread归属由ConversationDomain先核。
#   物理热文件句柄只供Bot等需要fileno/fstat/seek的原调用方；插件历史/回复改走下方_canonical虚拟快照。
# 函数用途: 打开消息文件且不初始化任何目录。
def _open(store, thread_id):
    path = store.storage.message_path(thread_id)
    return os.fdopen(open_readonly_file_beneath(store.storage.root, path.relative_to(store.storage.root).parts), "rb")


# LLM: 受信存储根下逐段no-follow冻结同次清单、冷段、索引、热FD与物理EOF（拒链接/硬链接）；冷段按清单SHA核验。
#   EOF含未完成尾行，由扫描按坏行处理而不是静默截掉；热文件缺失而分卷清单仍在属于损坏，不能当成空历史；
#   真正从未写过消息时仍原样抛FileNotFoundError。
# 函数用途: 打开一个线程canonical转写本（冷段+热尾）的只读虚拟快照。
def _canonical(store, thread_id):
    root = store.storage.root
    path = store.storage.message_path(thread_id)
    try:
        return HistorySnapshot(path, root=root, decode_entry=_decode_entry,
                               record_limit=HISTORY_RECORD_MAX_BYTES, hash_chunk=HASH_CHUNK_BYTES,
                               cold_buffer=ANCHOR_SAMPLE_BYTES)
    except FileNotFoundError:
        manifest = path.with_suffix(".manifest.json").relative_to(root).parts
        if read_bytes_beneath(root, manifest, max_bytes=65536, require_dir_fd=True) is not None:
            raise DataCorruptionError("canonical hot transcript is missing") from None
        raise


def _verify_current(store, thread_id, anchor):
    try:
        with _canonical(store, thread_id) as reader:
            prove_snapshot(reader, anchor["byte_size"], prior=anchor)
    except (OSError, DataCorruptionError, ValueError):
        raise HostAPIError("CURSOR_EXPIRED", 409) from None


def history_page(store, thread, payload, authorized, context, cursor_codec):
    filters = {key: value for key, value in payload.items() if key != "cursor"}
    cursor = BoundCursor(cursor_codec, authorized, context, filters)
    saved = cursor.decode(payload.get("cursor"))
    thread_id = thread.thread_id
    try:
        with _canonical(store, thread_id) as reader:
            prior = saved["anchor"] if saved else None
            through = prior.get("byte_size") if prior else reader.end
            anchor = prove_snapshot(reader, through, prior=prior)
            offset = saved["offset"] if saved else 0
            position = prior["position"] if saved else 0
            reader.begin_selection(position)
            rows, next_position = _history_rows(reader, through, thread_id, offset, position, payload)
            reader.verify_selection(anchor)
            _verify_current(store, thread_id, anchor)
    except FileNotFoundError:
        if saved:
            raise HostAPIError("CURSOR_EXPIRED", 409) from None
        return {"items": [], "next_cursor": None, "snapshot_id": digest([thread_id, 0]),
                "complete": True, "load_errors": []}
    except HostAPIError as exc:
        if saved and exc.code != "CURSOR_EXPIRED":
            _verify_current(store, thread_id, saved["anchor"])
        raise
    except (OSError, DataCorruptionError, ValueError, TypeError, OverflowError, RecursionError):
        raise HostAPIError("CURSOR_EXPIRED" if saved else "CORRUPT_HISTORY", 409 if saved else 500) from None
    expires = saved["expires"] if saved else time.time() + CURSOR_LIFETIME_SECONDS
    token = (cursor.encode({**anchor, "position": next_position}, offset + len(rows), expires)
             if next_position is not None else None)
    page = {"items": rows, "next_cursor": token, "snapshot_id": digest({key: value for key, value in anchor.items() if key != "cold_stamp"}),
            "complete": token is None, "load_errors": []}
    if len(canonical_json(page).encode("utf-8")) > PAGE_MAX_BYTES:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    return page
