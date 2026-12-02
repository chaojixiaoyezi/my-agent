# LLM: 流缓冲只消费已授权公开事件；MAC游标和入口授权由A提供，不授执行或取消权。
# 模块用途: 提供有界SSE传输、心跳和慢消费者关闭。
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import threading
from collections import deque
from contextlib import ExitStack

from .errors import HostAPIError
from .schemas import canonical_json, validate_request_event

# SSE 流式心跳间隔 15 秒：无新事件时定期发送注释帧保持连接活跃。
_HEARTBEAT_SECONDS = 15.0
# 单条 SSE 事件帧最大字节数 64 KiB：防止超大事件占用流缓冲。
_MAX_FRAME_BYTES = 65536


# LLM: 这里只校验SSE编码安全，MAC真实性仍由A的游标服务核验。
# 函数用途: 拒绝游标换行注入及超长输入。
def _safe_cursor(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 2048 or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise HostAPIError("INVALID_SCHEMA")
    return value


# LLM: HTTP泵与缓冲消费同一schema，新增可选计量/耗时不能在第二份合同中丢失；不放行任意原始工具字段。
# 函数用途: 使用宿主唯一公开事件校验器，返回独立JSON副本。
def _public_event(event):
    return validate_request_event(event)


# LLM: 每条帧有明确字节上限，超限拒绝而不截断业务事件。
# 函数用途: 编码一条已白名单校验的SSE事件。
def _event_frame(event, cursor):
    frame = f"id: {cursor}\nevent: {event['kind']}\ndata: {canonical_json(event)}\n\n".encode()
    if len(frame) > _MAX_FRAME_BYTES:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    return frame


# LLM: 只回安全码和最后已交付位置；慢消费者错误不指令取消任务。
# 函数用途: 生成关闭前的安全错误帧。
def _error_frame(code, cursor):
    data = {"code": code}
    if code == "BACKPRESSURE":
        data["event_cursor"] = cursor
        return ("retry: 1000\nevent: error\ndata: " + canonical_json(data) + "\n\n").encode()
    return ("event: error\ndata: " + canonical_json(data) + "\n\n").encode()


# LLM: 此传输叶子不读取业务账本，不运行模型；调用方独立泵轮询take，禁止在普通HTTP池阻塞。
# 类用途: 保存单条连接尚未交付的事件，容量和单帧大小同时受限。
class RequestEventBuffer:
    # LLM: 参数来自宿主解码游标，不接受公开after_seq；时间采用宿主单调时钟。
    # 函数用途: 建立有界缓冲和已交付位置。
    def __init__(self, *, capacity=32, last_sequence=0, last_cursor=None, now=0.0):
        if type(capacity) is not int or not 1 <= capacity <= 64 or type(last_sequence) is not int or last_sequence < 0:
            raise ValueError("invalid stream buffer bounds")
        self._capacity = capacity
        self._last_sequence = last_sequence
        self._last_cursor = _safe_cursor(last_cursor) if last_cursor is not None else None
        self._seen_sequence = last_sequence
        self._last_sent = now
        self._pending = deque()
        self._error = None
        self._closed = False
        self._lock = threading.RLock()

    # LLM: 编码前核公开字段；序列从宿主原日志产生，入缓冲不推进最后交付游标。
    # 函数用途: 去重并放入事件，超载时清正文且准备重连提示。
    def push(self, event, cursor):
        row = _public_event(event)
        cursor = _safe_cursor(cursor)
        frame = _event_frame(row, cursor)
        with self._lock:
            if self._closed or self._error or row["sequence"] <= self._seen_sequence:
                return False
            if len(self._pending) >= self._capacity:
                self._pending.clear()
                self._error = "BACKPRESSURE"
                return False
            self._pending.append((row["sequence"], cursor, frame))
            self._seen_sequence = row["sequence"]
            return True

    # LLM: 每帧含心跳均先复验；拒绝只输出安全错误，无traceback、业务正文或令牌。
    # 函数用途: 返回下一帧或15秒心跳，撤销后关闭连接。
    def take(self, *, now, check_current):
        with self._lock:
            if self._closed:
                return None
            try:
                check_current()
            except HostAPIError as error:
                self._pending.clear()
                self._closed = True
                return _error_frame(error.code, None)
            except Exception:
                self.close()
                raise
            if self._error:
                frame = _error_frame(self._error, self._last_cursor)
                self.close()
                return frame
            if self._pending:
                self._last_sequence, self._last_cursor, frame = self._pending.popleft()
                self._last_sent = now
                return frame
            if now - self._last_sent >= _HEARTBEAT_SECONDS:
                self._last_sent = now
                return b": heartbeat\n\n"
            return None

    # LLM: 清除待发正文，不向底层执行发出任何控制操作。
    # 函数用途: 关闭传输。
    def close(self):
        with self._lock:
            self._closed = True
            self._pending.clear()


# LLM: 检查当前流生产线程是否已收到订阅关闭信号。
# 函数用途: 判断SSE流订阅是否已停止。
def _stream_stopped() -> bool:
    stop = getattr(threading.current_thread(), "_plugin_stream_stop", None)
    return bool(stop is not None and stop.is_set())


# LLM: 先消费同请求原chunk再读最终消息，MAC保存字节前缀/分片位置；逐次核A/B1，断连不取消请求。
# 函数用途: 将真实过程、最终消息和规范终态有序交给原SSE泵。
def request_events(conversation, authorized):
    from .conversations import read_context
    from .requests import RequestDomain
    from .schemas import thaw, validate_request_event

    domain = RequestDomain(conversation)
    context = read_context(authorized)
    if domain.ports is None:
        raise HostAPIError("HOST_NOT_READY", 503)
    paths, store = domain.ports.paths_for(context), conversation.store_resolver(context)
    token = authorized.call.payload.get("event_cursor")
    filters = {"channel": "stream"}
    position = thaw(domain.codec.decode(authorized, token, filters).position) if token else {}
    from ..gateway_parts.request_event_hub import hub_for_paths

    request_id = authorized.call.payload["request_id"]
    progress_reader = RequestProgressReader(paths, request_id)
    hub = hub_for_paths(paths)
    wake = getattr(threading.current_thread(), "_plugin_stream_wake", None) or threading.Event()
    delay = (hub.fallback_poll_seconds if hub is not None else None) or 0.25
    with ExitStack() as stack:
        subscription = hub.subscribe(("request", request_id), wake_event=wake) if hub is not None else None
        if subscription is not None:
            stack.callback(subscription.close)
        while not _stream_stopped():
            # 已脱离的订阅没有通知可确认。回到限频核读，防止闭合的 Event 空转。
            if subscription is None or (wake.is_set() and not subscription.read()):
                wake.clear()
            context = read_context(authorized)
            facts = domain.facts(authorized, context, paths, store)
            if position.get("terminal"):
                return
            prior_offset = position.get("progress", {}).get("offset", 0)
            event = _next_request_event(paths, store, facts, position, progress_reader=progress_reader)
            if event is None:
                if position["progress"].get("offset", 0) == prior_offset and not _stream_stopped():
                    wake.wait(delay)
                continue
            kind, data, stamp = event
            sequence = position.get("sequence", 0) + 1
            position["sequence"] = sequence
            event_id = domain.codec.encode(authorized, facts["request_id"], position, filters)
            read_context(authorized)
            yield validate_request_event({"event_id": event_id, "sequence": sequence,
                                          "kind": kind, "created_at": stamp, "data": data})


# LLM: 顺序固定为原过程→最终消息→规范终态；空闲不推进sequence，续读位置只在原MAC内保存。
# 函数用途: 选择下一条公开事件并推进其准确字节位置，不用多层分支拼状态。
def _next_request_event(paths, store, facts, position, *, progress_reader=None):
    from datetime import datetime, timezone

    from .requests import request_replies

    progress, saved, pending = request_progress(paths, facts, position.get("progress", {}), reader=progress_reader)
    position["progress"] = saved
    if progress or pending:
        return progress
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    rows, reply, more = request_replies(store, facts, position.get("reply", {}))
    if rows:
        position["reply"] = reply
        row = rows[0]
        return "assistant_delta", {"message_id": row["message_id"], "part": "final",
            "offset_bytes": row["offset_bytes"], "text": row["content"]}, stamp
    if facts["terminal"] is not None and not more:
        position["terminal"] = True
        return "terminal", facts["terminal"], facts["terminal"]["completed_at"]
    if position.get("state") != facts["state"]:
        position["state"] = facts["state"]
        return "status", {"state": facts["state"]}, stamp
    return None


# LLM: 原producer无模型call_id时，仅按本请求round/index生成稳定展示ID；不赋予审批或执行能力。
# 函数用途: 给原生工具卡配对展示身份，不依赖文案或日志字节位置。
def _progress_tool_id(progress, request_id):
    explicit = progress.get("call_id", progress.get("tool_call_id"))
    if explicit is not None:
        return explicit
    parts = (progress.get("round"), progress.get("call_index"))
    if not all(type(value) is int and 0 <= value < 2 ** 63 for value in parts):
        raise HostAPIError("STORE_UNAVAILABLE", 503)
    return "tool-" + hashlib.sha256(f"{request_id}:{parts[0]}:{parts[1]}".encode()).hexdigest()[:32]


# LLM: 只消费原writer已净化的typed公开事件；原phase优先于中文status，不暴露raw参数/输出/旧文本。
# 函数用途: 将原chunk的公开说明或工具状态裁为Host事件。
def _progress_event(row, request_id, offset):
    from datetime import datetime, timezone

    from ..gateway_parts.stream_events import public_model_text

    kind = row.get("kind")
    stamp = row.get("t")
    stamp = stamp if type(stamp) in (int, float) and math.isfinite(stamp) else None
    created = datetime.fromtimestamp(stamp, timezone.utc) if stamp is not None else datetime.now(timezone.utc)
    created = created.isoformat().replace("+00:00", "Z")
    if kind in {"assistant_commentary", "thinking_delta"}:
        text = public_model_text(row.get("text"), max_chars=0, delivery_channel="plugin", identifiers=())
        if text:
            return "assistant_delta", {"message_id": request_id + ":p" + str(offset), "part": "commentary",
                                       "offset_bytes": 0, "text": text}, created
    if kind == "tool_progress":
        progress = row.get("progress", row.get("data", {}))
        if type(progress) is not dict:
            raise HostAPIError("STORE_UNAVAILABLE", 503)
        states = {"started": "started", "progress": "progress", "ended": "ended",
                  "finished": "ended", "completed": "ended", "deferred": "ended", "interrupted": "ended"}
        status = states.get(progress.get("phase")) or states.get(progress.get("status"))
        if status is None:
            return None
        summary = public_model_text(progress.get("summary", progress.get("status", "")), max_chars=1024,
                                    delivery_channel="plugin", identifiers=())
        elapsed = progress.get("elapsed_ms")
        if elapsed is None and type(progress.get("elapsed_seconds")) in (int, float):
            seconds = progress["elapsed_seconds"]
            elapsed = round(seconds * 1000) if math.isfinite(seconds) and seconds >= 0 else None
        return "tool_progress", {"call_id": _progress_tool_id(progress, request_id),
            "tool_name": progress.get("tool_name", progress.get("tool")),
            "status": status, "elapsed_ms": elapsed, "summary": summary}, created
    return None


class _ProgressReadRace(OSError):
    """原进度在读片内变化，丢弃本次页并保留原游标。"""


class RequestProgressReader:
    """单次订阅保留已核验前缀、滚动摘要和一页预读。"""

    def __init__(self, paths, request_id):
        from ..gateway_parts.paths import gateway_chunk_path
        from ..gateway_parts.progress_reader import SealedProgressSnapshot
        from ..gateway_parts.stream_writer import watch_chunk_appends

        self._paths = paths
        self._request_id = request_id
        self._sealed = SealedProgressSnapshot()
        self._appends = watch_chunk_appends(gateway_chunk_path(paths, request_id))
        self._stamp = None
        self._identity = None
        self._generation = None
        self._observed_size = 0
        self._position = None
        self._prefix = hashlib.sha256()
        self._raw = b""
        self._page_start = 0

    def window(self, position):
        from ..gateway_parts.progress_reader import open_request_progress

        offset = position.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise HostAPIError("CURSOR_EXPIRED", 410)
        for _ in range(2):
            try:
                with open_request_progress(self._paths, self._request_id, strict=True, snapshot=self._sealed) as source:
                    if source is None:
                        return None
                    return self._read_window(source, offset, position)
            except _ProgressReadRace:
                continue
            except OSError:
                raise HostAPIError("STORE_UNAVAILABLE", 503) from None
        raise _ProgressReadRace()

    def _read_window(self, source, offset, position):
        from ..gateway_parts.stream_writer import chunk_file_stamp

        sealed = isinstance(source, io.BytesIO)
        if sealed:
            size = source.seek(0, os.SEEK_END)
            stamp = self._sealed.record[1] if self._sealed.record is not None else None
            identity = None
        else:
            info = os.fstat(source.fileno())
            size = info.st_size
            stamp = chunk_file_stamp(source.fileno(), info)
            identity = (info.st_dev, info.st_ino)
        if offset > size or self._identity is not None and identity is not None and (
            identity != self._identity or size < self._observed_size
        ):
            raise HostAPIError("CURSOR_EXPIRED", 410)

        generation = self._appends.generation(stamp) if identity is not None else None
        stable = stamp is not None and stamp == self._stamp
        if not stable and size > self._observed_size and identity is not None and identity == self._identity:
            prior_generation = self._generation or self._appends.generation(self._stamp)
            stable = generation is not None and generation is prior_generation
        if stable and position == self._position:
            prefix = self._prefix.copy()
            raw, start = self._raw, offset - self._page_start
            # 页内逐行消费，只有当前页缺整行且原源仍有字节时才补读。
            if raw.find(b"\n", start) < 0 and self._page_start + len(raw) < size:
                source.seek(self._page_start + len(raw))
                tail = raw[start:]
                raw = tail + source.read(min(1024 * 1024 - len(tail), size - source.tell()))
                start = 0
        else:
            source.seek(0)
            prefix, remaining = hashlib.sha256(), offset
            while remaining:
                block = source.read(min(65536, remaining))
                if not block:
                    raise _ProgressReadRace()
                prefix.update(block)
                remaining -= len(block)
            raw, start = source.read(min(1024 * 1024, size - offset)), 0
        if not sealed:
            after = os.fstat(source.fileno())
            if after.st_nlink > 1:
                raise HostAPIError("CURSOR_EXPIRED", 410)
            after_stamp = chunk_file_stamp(source.fileno(), after)
            if (after.st_size, after.st_mtime_ns, after_stamp) != (size, info.st_mtime_ns, stamp):
                before_generation = generation or self._appends.generation(stamp)
                if (after.st_size <= size or before_generation is None
                        or self._appends.generation(after_stamp) is not before_generation):
                    raise _ProgressReadRace()
        if position.get("sha256", hashlib.sha256(b"").hexdigest()) != prefix.hexdigest():
            raise HostAPIError("CURSOR_EXPIRED", 410)
        self._stamp, self._identity, self._observed_size = stamp, identity, size
        self._generation = generation
        self._raw, self._page_start = raw, offset - start
        return raw, start, prefix, self._page_start + len(raw) == size

    def save(self, prefix, offset, content_offset, line_hash):
        position = {"offset": offset, "sha256": prefix.hexdigest(), "content_offset": content_offset}
        if content_offset:
            position["line_sha256"] = line_hash
        self._prefix, self._position = prefix, position.copy()
        return position


# LLM: 已签字节前缀只在冷游标或源变动时重读；一个未完成文本分片仍绑定当前完整行。
# 函数用途: 从原流取下一条有界事件，支持跨页且不写第二事件账。
def request_progress(paths, facts, position, *, reader=None):
    base, content_offset = position.get("offset", 0), position.get("content_offset", 0)
    if type(content_offset) is not int or content_offset < 0:
        raise HostAPIError("CURSOR_EXPIRED", 410)
    reader = reader if reader is not None else RequestProgressReader(paths, facts["request_id"])
    try:
        window = reader.window(position)
    except _ProgressReadRace:
        return None, position, True
    if window is None:
        if (base or content_offset) and facts.get("terminal") is not None:
            raise HostAPIError("CURSOR_EXPIRED", 410)
        return None, position, bool(base or content_offset)
    raw, start, prefix, eof = window
    offset = start
    for _ in range(64):
        end = raw.find(b"\n", offset)
        if end < 0:
            break
        line = raw[offset:end]
        line_hash = hashlib.sha256(line).hexdigest()
        if content_offset and position.get("line_sha256") != line_hash:
            raise HostAPIError("CURSOR_EXPIRED", 410)
        event = _parse_progress(line, facts["request_id"], base + offset - start)
        next_offset = end + 1
        if event and event[0] == "assistant_delta":
            encoded = event[1]["text"].encode("utf-8")
            if content_offset >= len(encoded):
                raise HostAPIError("CURSOR_EXPIRED", 410)
            piece = encoded[content_offset:content_offset + 8192].decode("utf-8", errors="ignore")
            event[1].update(text=piece, offset_bytes=content_offset)
            content_offset += len(piece.encode("utf-8"))
            if content_offset < len(encoded):
                next_offset = offset
            else:
                content_offset = 0
        prefix.update(raw[offset:next_offset])
        offset = next_offset
        if event:
            saved = reader.save(prefix, base + offset - start, content_offset, line_hash)
            return event, saved, not eof or offset < len(raw)
    if content_offset:
        raise HostAPIError("CURSOR_EXPIRED", 410)
    if offset == start and not eof:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    if eof and offset < len(raw) and raw.find(b"\n", offset) < 0 and facts.get("terminal") is not None:
        raise HostAPIError("STORE_UNAVAILABLE", 503)
    saved = reader.save(prefix, base + offset - start, 0, None)
    return None, saved, not eof or offset < len(raw)


# LLM: 任意坏JSON或深层递归都映射成安全存储错误；原始字段不能进入异常消息。
# 函数用途: 解码一条原日志并投影公开事件。
def _parse_progress(raw, request_id, offset):
    try:
        row = json.loads(raw, object_pairs_hook=_unique_progress_fields)
        if type(row) is not dict:
            raise ValueError("invalid event")
        return _progress_event(row, request_id, offset)
    except (ValueError, TypeError, OverflowError, OSError, RecursionError):
        raise HostAPIError("STORE_UNAVAILABLE", 503) from None


# LLM: 展示原账也不能接受重复键隐藏原始kind或身份；不从JSON值获取执行权。
# 函数用途: 拒绝进度JSON行里的歧义字段。
def _unique_progress_fields(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate progress key")
        value[key] = item
    return value
