# LLM: 历史只读canonical原消息；续页复用已验证的冻结前缀，nofollow且返回前重核文件，不借paired turns或Compact摘要猜内容。
# 模块用途: 分页投影完整可见聊天记录、公开工具状态，并排除控制提示、思考与私密工具载荷。
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import time
from dataclasses import dataclass, field
from types import TracebackType

from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.log_redaction import redact_sensitive_text
from ..common.nofollow_fs import (
    inspect_file_snapshot_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    read_bytes_snapshot_beneath,
)
from ..conversation import transcript_generation
from ..conversation.display_checkpoint import display_checkpoint_event
from ..conversation.message_cursor_slice import source_stamp_is_trustworthy
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TranscriptReader,
    _descriptor_generation,
    _generation_anchor,
    _source_generation,
)
from ..conversation.models import MessageLogEntry
from ..io.cursor_cache import file_stamp
from ..runtime_errors import DataCorruptionError
from .conversations import CURSOR_LIFETIME_SECONDS, BoundCursor, digest, public_time
from .errors import HostAPIError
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


# 缓存只留 SHA 上下文与文件身份。每个读取句柄最多留一个冷段 FD。
_HOT = ShardedByteBudgetCache("plugin_history_hot_proofs", max_entries=4096, max_bytes=4 * 1024 * 1024,
                             register_health=False)
_COLD = ShardedByteBudgetCache("plugin_history_cold_proofs", max_entries=16384, max_bytes=16 * 1024 * 1024,
                              register_health=False)
_LAYOUTS = ShardedByteBudgetCache("plugin_history_cold_layouts", max_entries=4096, max_bytes=4 * 1024 * 1024,
                                 register_health=False)


@dataclass
class _HotSelection:
    start: int
    size: int = 0
    digest: object = field(default_factory=hashlib.sha256)


class HistorySnapshot(TranscriptReader):
    def __init__(self, path, *, root, decode_entry, record_limit, hash_chunk, cold_buffer):
        super().__init__(path, root=root, complete_only=False)
        self.decode_entry = decode_entry
        self.record_limit = record_limit
        self.hash_chunk = hash_chunk
        self.cold_buffer = cold_buffer
        self.layout = hashlib.sha256(canonical_json(self.manifest).encode()).hexdigest()
        self.layout_key = canonical_json([os.fspath(self.path), self.layout])
        self.cold = None
        self.cold_range = (0, 0)
        self.cold_source = None
        self.selection = None
        self.continuing = False

    def __exit__(
        self, exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None, traceback: TracebackType | None = None,
    ) -> None:
        try:
            self._close_cold(verify=False)
        finally:
            super().__exit__(exc_type, exc_value, traceback)

    def _close_cold(self, *, verify=True):
        if self.cold is not None:
            cold, self.cold = self.cold, None
            try:
                if verify and self.cold_source is not None and _descriptor_generation(cold) != self.cold_source:
                    raise HostAPIError("CURSOR_EXPIRED", 409)
            finally:
                cold.close()

    def _key(self, sequence):
        return f"{self.layout_key}:{sequence}"

    def _parts_for(self, sequence):
        return (*self._parts, "archive", self.manifest["thread_id"], f"seg-{sequence:020d}.jsonl")

    def _inspect_cold(self, parts):
        observed = inspect_file_snapshot_beneath(self._base, parts, require_dir_fd=True)
        if observed is None:
            raise DataCorruptionError("canonical history segment is missing")
        return observed

    def _descriptor(self, sequence, *, use_cache=True):
        cached = _COLD.get(self._key(sequence)) if use_cache else None
        if cached is not None:
            return cached[0]
        try:
            descriptor = self.index.get(self.manifest.get("index"), f"segment:{sequence}")
        except FileNotFoundError as exc:
            raise DataCorruptionError("canonical history cold index is missing") from exc
        if (not isinstance(descriptor, dict) or type(descriptor.get("start")) is not int
                or type(descriptor.get("end")) is not int or not isinstance(descriptor.get("sha256"), str)
                or not 0 < descriptor["end"] - descriptor["start"] <= TRANSCRIPT_MAX_SEGMENT_BYTES
                or not 0 <= descriptor["start"] < descriptor["end"] <= self.base):
            raise DataCorruptionError("canonical history segment descriptor is invalid")
        return descriptor

    def _cold_evidence(self, sequence, descriptor, *, include_body=False):
        parts = self._parts_for(sequence)
        size = descriptor["end"] - descriptor["start"]
        key = self._key(sequence)
        observed = self._inspect_cold(parts)
        if observed.stat.st_size != size:
            raise DataCorruptionError("canonical history segment changed length")
        source = _source_generation(observed.stat, observed.changed_ns)
        stamp = source, observed.parents
        reusable = source_stamp_is_trustworthy(file_stamp(observed.stat), observed.changed_ns)
        if reusable and _COLD.get(key) == (descriptor, stamp):
            return parts, stamp, None, True
        checked = read_bytes_snapshot_beneath(self._base, parts, max_bytes=size, require_dir_fd=True)
        if (checked is None or len(checked.content) != size
                or hashlib.sha256(checked.content).hexdigest() != descriptor["sha256"]):
            raise DataCorruptionError("canonical history segment digest or length mismatches")
        with io.BytesIO(checked.content) as segment:
            while raw := segment.readline(self.record_limit + 1):
                self.decode_entry(raw, self.path.stem)
        checked_stamp = _source_generation(checked.stat, checked.changed_ns), checked.parents
        reusable = reusable and checked_stamp == stamp
        _COLD.put(key, (descriptor, checked_stamp if reusable else None), 768 + len(key))
        return parts, checked_stamp, checked.content if include_body else None, reusable

    def _cold_stamp(self, count):
        identity = hashlib.sha256()
        for sequence in range(1, count + 1):
            item = self._inspect_cold(self._parts_for(sequence))
            if not source_stamp_is_trustworthy(file_stamp(item.stat), item.changed_ns):
                return None
            stamp = _source_generation(item.stat, item.changed_ns), item.parents
            identity.update(canonical_json(stamp).encode())
        return identity.hexdigest()

    def verify_cold(self, prior):
        if self.manifest is None:
            return None
        count = self.manifest["segment_count"]
        previous = prior or _LAYOUTS.get(self.layout_key)
        if previous is not None and self._cold_stamp(count) == previous:
            return previous
        # 游标保存整组叶身份摘要。缓存淘汰不影响未变段的页间验证；
        # 身份变化时，规范索引只补读被逐出的描述符，已有证据只重算受影响段。
        identity = hashlib.sha256()
        covered, settled = 0, True
        for sequence in range(1, count + 1):
            descriptor = self._descriptor(sequence)
            if descriptor["start"] != covered:
                raise DataCorruptionError("canonical history cold coverage is not continuous")
            _, stamp, _, reusable = self._cold_evidence(sequence, descriptor)
            settled = settled and reusable
            identity.update(canonical_json(stamp).encode())
            covered = descriptor["end"]
        if covered != self.base:
            raise DataCorruptionError("canonical history cold coverage does not reach the hot boundary")
        if not settled:
            return None
        result = identity.hexdigest()
        _LAYOUTS.put(self.layout_key, result, 256 + len(self.layout_key))
        return result

    def _open_cold_at_position(self):
        self._close_cold()
        low, high = 1, self.manifest["segment_count"]
        while low <= high:
            sequence = (low + high) // 2
            descriptor = self._descriptor(sequence)
            start, end = descriptor["start"], descriptor["end"]
            if self.position < start:
                high = sequence - 1
            elif self.position >= end:
                low = sequence + 1
            else:
                # 选中的冷段沿规范索引核对实际节点。空闲校验仅检查冷段文件身份。
                current = self._descriptor(sequence, use_cache=False)
                if current != descriptor:
                    raise DataCorruptionError("canonical history cold descriptor changed")
                parts, (source, parents), body, _ = self._cold_evidence(sequence, current, include_body=True)
                if body is not None:
                    self.cold, self.cold_source = io.BytesIO(body), None
                else:
                    actual_parents = []
                    try:
                        fd = open_readonly_file_beneath(self._base, parts, directory_observations=actual_parents)
                    except FileNotFoundError as exc:
                        raise DataCorruptionError("canonical history cold segment disappeared") from exc
                    try:
                        self.cold = os.fdopen(fd, "rb", buffering=self.cold_buffer)
                    except BaseException:
                        os.close(fd)
                        raise
                    self.cold_source = source
                    if tuple(actual_parents) != parents or _descriptor_generation(self.cold) != source:
                        raise HostAPIError("CURSOR_EXPIRED", 409)
                self.cold_range = start, end
                return
        raise DataCorruptionError("canonical history cursor is outside cold segments")

    def readline(self, size=-1):
        if self.position >= self.base:
            raw = super().readline(size)
            if self.selection is not None:
                self.selection.digest.update(raw)
                self.selection.size += len(raw)
            return raw
        start, end = self.cold_range
        if self.cold is None or not start <= self.position < end:
            try:
                self._open_cold_at_position()
            except HostAPIError:
                raise
            except (OSError, DataCorruptionError):
                if self.continuing:
                    raise HostAPIError("CURSOR_EXPIRED", 409) from None
                raise
            start, end = self.cold_range
        self.cold.seek(self.position - start)
        maximum = end - self.position
        raw = self.cold.readline(maximum if size < 0 else min(size, maximum))
        if not raw:
            raise DataCorruptionError("canonical history cold segment truncated during read")
        self.position += len(raw)
        return raw

    def begin_selection(self, position):
        self.selection = _HotSelection(max(position, self.base) - self.base)

    def verify_selection(self, anchor):
        self._close_cold()
        opened = self.proof
        current = _descriptor_generation(self.hot)
        if _reusable(current, opened.source, opened.generation):
            return
        # 热文件代次不可靠时在同一次完整哈希中对照实际解码的选区。
        # 这样即使旧前缀最终被恢复，也不能发出期间读到的异版正文。
        through = anchor["byte_size"] - self.base
        prefix = _hash_prefix(self, through, selection=self.selection)
        if prefix.digest.hexdigest() != anchor["hot_sha256"]:
            raise HostAPIError("CURSOR_EXPIRED", 409)


@dataclass(frozen=True)
class _HotPrefix:
    source: tuple
    generation: object
    digest: object


def _reusable(source, previous, generation):
    return (source[5:7] == previous[5:7] and source[2] >= previous[2]
            and source[-1] is not None
            and (source[-1] % 1_000_000_000 != 0 or cache_entry_trustworthy(source[-1]))
            and (source == previous or source[2] > previous[2] and source[-1] != previous[-1])
            and transcript_generation.follow(generation, source[:5]) is not None)


def _hash_prefix(reader, through, *, start=0, prefix=None, validate=False, selection=None):
    source = _descriptor_generation(reader.hot)
    generation = _generation_anchor(source)
    if prefix is not None and not _reusable(source, prefix.source, prefix.generation):
        selection, start, prefix = _HotSelection(0, start, prefix.digest), 0, None
    digest = prefix.digest.copy() if prefix is not None else hashlib.sha256()
    selected = hashlib.sha256()
    reader.hot.seek(start)
    while (at := reader.hot.tell()) < through:
        if validate:
            block = reader.hot.readline(min(through - at, reader.record_limit + 1))
            reader.decode_entry(block, reader.path.stem)
        else:
            block = reader.hot.read(min(through - at, reader.hash_chunk))
        if not block:
            raise HostAPIError("CURSOR_EXPIRED", 409)
        digest.update(block)
        if selection is not None:
            lower = max(0, selection.start - at)
            upper = min(len(block), selection.start + selection.size - at)
            if lower < upper:
                selected.update(block[lower:upper])
    current = _descriptor_generation(reader.hot)
    if current != source and not _reusable(current, source, generation):
        raise HostAPIError("CURSOR_EXPIRED", 409)
    if selection is not None and selected.digest() != selection.digest.digest():
        raise HostAPIError("CURSOR_EXPIRED", 409)
    return _HotPrefix(source, generation, digest)


def _hot_prefix(reader, through, *, previous=None, validated=None):
    key = canonical_json([os.fspath(reader.path), reader.layout, through])
    saved = _HOT.get(key)
    current = _descriptor_generation(reader.hot)
    if saved is not None and _reusable(current, saved.source, saved.generation):
        if validated is None or saved.digest.hexdigest() == validated:
            return saved
    start, prefix = previous or (0, None)
    result = _hash_prefix(reader, through, start=start, prefix=prefix, validate=validated is None)
    if validated is not None and result.digest.hexdigest() != validated:
        raise HostAPIError("CURSOR_EXPIRED", 409)
    _HOT.put(key, result, 512 + len(key))
    return result


def prove_snapshot(reader, through, *, prior=None, cold_preverified=False):
    source = _descriptor_generation(reader.hot)
    identity = list(source[:2])
    if type(through) is not int or not reader.base <= through <= reader.end:
        raise HostAPIError("CURSOR_EXPIRED", 409)
    if prior is not None:
        old_end = prior.get("byte_size")
        if (type(old_end) is not int or not reader.base <= old_end <= through or prior.get("identity") != identity
                or prior.get("layout") != reader.layout or not isinstance(prior.get("hot_sha256"), str)):
            raise HostAPIError("CURSOR_EXPIRED", 409)
    cold_stamp = prior.get("cold_stamp") if prior is not None else None
    if prior is None or not cold_preverified:
        try:
            cold_stamp = reader.verify_cold(cold_stamp)
        except (OSError, DataCorruptionError, ValueError, TypeError, OverflowError, RecursionError):
            if prior is not None:
                raise HostAPIError("CURSOR_EXPIRED", 409) from None
            raise
    old = (_hot_prefix(reader, old_end - reader.base, validated=prior["hot_sha256"])
           if prior is not None else None)
    prefix = (old if old is not None and old_end == through else
              _hot_prefix(reader, through - reader.base,
                          previous=(old_end - reader.base, old) if old is not None else None))
    reader.proof = prefix
    reader.continuing = prior is not None
    return {"identity": identity, "layout": reader.layout, "byte_size": through, "cold_stamp": cold_stamp,
            "hot_sha256": prefix.digest.hexdigest()}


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
