# LLM: 消息追加、幂等提交和游标读取；只显式调用线程校验与活动更新，保留原 JSONL 和 display 边界；保持 canonical 文件、锁和错误报告合同。
# 模块用途: 消息追加、幂等提交、游标读取与纯分叉复制；分叉只生成新ID，不改原JSONL、时间或活动状态。
from __future__ import annotations

import copy
import errno
import hashlib
import io
import json
import logging
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from itertools import takewhile
from pathlib import Path
from types import MethodType
from typing import Any, TypeVar

from ..common import step_looks
from ..common.cache_freshness import cache_stat_signature
from ..common.json_io import complete_jsonl_end, locked_json_path
from ..common.nofollow_fs import (
    ensure_private_dir,
    file_descriptor_change_ns,
    file_identity_snapshot,
)
from ..gateway_parts import request_event_hub
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space import kept_files
from . import transcript_generation
from .display_checkpoint import (
    DISPLAY_CHECKPOINT_ROLE,
    display_checkpoint_event,
    is_display_checkpoint,
)
from .message_cursor import locate_message_cursor, read_after_rows
from .message_scan import (
    TranscriptReader,
    _note_manifest_absent,
    _settled_hot_source,
    _source_generation,
    cached_append_rotation_token,
    cold_message_lookup,
    complete_message_offset,
    manifest_absent_in_settled_dir,
    message_source_changed,
    owner_message_write_transaction,
    prepare_message_dedupe,
    read_message_page,
    record_direct_message_append,
    recover_transcript_transition,
    transcript_look_key,
    transcript_manifest,
    transcript_write_boundary,
    transcript_write_lock,
)
from .models import (
    ConversationThread,
    MessageLogEntry,
    new_id,
    with_user_activity,
)
from .store_io import (
    iter_jsonl_tail_lines,
    json_row,
    jsonl_error,
    now,
    read_jsonl_tail_report,
)
from .store_layout import ConversationStorage

_Projected = TypeVar("_Projected")
_READ_CONTEXT = "conversation.messages.read"
_PARSE_CONTEXT = "conversation.messages.parse"
_O_BINARY = int(os.__dict__.get("O_BINARY", 0))
_O_NOFOLLOW = int(os.__dict__.get("O_NOFOLLOW", 0))
_O_DIRECTORY = int(os.__dict__.get("O_DIRECTORY", 0))
_FCHMOD = os.__dict__.get("fchmod")
_PREAD = os.__dict__.get("pread")
_EXPECTED_UNSET = object()
logger = logging.getLogger(__name__)


def _write_all_fd(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("short write while appending canonical transcript")
        view = view[written:]


def _fsync_parent_dir(parent: Path) -> None:
    if os.name != "posix":
        return
    dir_fd = os.open(parent, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def fsync_transcript_file(path: Path) -> None:
    """补交命中已存在行但尚未确认正文落盘时，在删 repairs 前确保热正文已 fsync。"""
    if os.name == "nt" and path.is_symlink():
        return
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:  # absent: transcript file does not exist
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _last_byte_is_lf(fd: int, size: int) -> bool:
    if size <= 0:
        return True
    if _PREAD is not None:
        return _PREAD(fd, 1, size - 1) == b"\n"
    os.lseek(fd, size - 1, os.SEEK_SET)
    return os.read(fd, 1) == b"\n"


# LLM: Caller holds the transcript writer lock; exclusive private sidecar is durable before truncation.
# 函数用途: 原样保存坏尾字节，留档失败时不裁剪原账本。
def _quarantine_torn_tail(path: Path, tail: bytes) -> Path:
    sidecar = path.with_name(f".{path.name}.torn-{int(now() * 1000)}")
    with os.fdopen(os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
        handle.write(tail)
        handle.flush()
        os.fsync(handle.fileno())
    return sidecar


def _classify_torn_tail_action(tail: bytes) -> str:
    try:
        parsed = json.loads(tail.decode("utf-8"))
    except (ValueError, UnicodeError):
        return "quarantined"
    return "completed" if isinstance(parsed, dict) else "quarantined"


def _seal_torn_open_fd(path: Path, fd: int, size: int) -> str:
    if not size or _last_byte_is_lf(fd, size):
        return ""
    dup_fd = os.dup(fd)
    with os.fdopen(dup_fd, "r+b") as handle:
        end = complete_jsonl_end(handle, size)
        handle.seek(end)
        tail = handle.read(size - end)
    action = _classify_torn_tail_action(tail)
    sidecar = "-"
    if action == "completed":
        _write_all_fd(fd, b"\n")
    else:
        sidecar = str(_quarantine_torn_tail(path, tail))
        os.ftruncate(fd, end)
    os.fsync(fd)
    logger.warning("TRANSCRIPT_TORN_TAIL_SEALED path=%s action=%s bytes=%s sidecar=%s", path, action, len(tail), sidecar)
    return action


# LLM: Caller owns transcript_write_boundary; re-read actual file tail inside the boundary before sealing.
# 函数用途: 完整对象补换行，坏尾先私有留档再裁剪，缺失和完整文件不动。
def _seal_torn_jsonl_tail(path: Path) -> str:
    if os.name == "nt" and path.is_symlink():
        return ""
    try:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:  # absent: transcript file does not exist yet
        return ""
    try:
        size = os.fstat(fd).st_size
        return _seal_torn_open_fd(path, fd, size)
    finally:
        os.close(fd)


# LLM: 只读canonical JSONL，逐行校验并流式哈希，含display/同长改写；首末文件签名变化或坏读拒绝，不新建锁/索引。
# 函数用途: 获取消息总数、末ID、字节数和内容摘要，供闲置幂等与提交CAS核对完整规范消息状态。
def canonical_message_tail_marker(path: Path, thread_id: str) -> dict[str, Any]:
    try:
        reader = TranscriptReader(path)
    except FileNotFoundError:
        if transcript_manifest(path) is not None:
            raise DataCorruptionError('canonical hot transcript is missing') from None
        return {"message_count": 0, "last_message_id": "", "byte_size": 0, "sha256": hashlib.sha256(b'').hexdigest()}
    with reader:
        manifest, handle = reader.manifest, reader.hot
        digest = bytes.fromhex(manifest['chain_sha256']) if manifest else hashlib.sha256(b'').digest()
        count = manifest['cold_message_count'] if manifest else 0
        base = reader.base
        size, last = 0, ''
        handle.seek(0)
        before = os.fstat(handle.fileno())
        changed = file_descriptor_change_ns(handle.fileno(), before)
        for raw in handle:
            digest = hashlib.sha256(digest + raw).digest()
            size += len(raw)
            if not raw.strip():
                continue
            row = json.loads(raw)
            if (not raw.endswith(b"\n") or not isinstance(row, dict) or row.get("thread_id") != thread_id
                    or not isinstance(row.get("message_id"), str) or not row["message_id"]):
                raise DataCorruptionError("canonical message tail is invalid")
            count += 1
            last = row["message_id"]
        # 路径投影和读 FD 使用同一种时钟；末次 FD 探测覆盖路径核验期间的原位修改。
        current, current_changed = file_identity_snapshot(path)
        after = os.fstat(handle.fileno())
        final_changed = file_descriptor_change_ns(handle.fileno(), after)
        keys = ("st_dev", "st_ino", "st_mode", "st_nlink", "st_size", "st_mtime_ns", "st_ctime_ns")
        if (size != before.st_size or changed is None or changed != current_changed or changed != final_changed
                or any(getattr(before, key) != getattr(after, key) or getattr(current, key) != getattr(after, key)
                       for key in keys)):
            raise message_source_changed(
                thread_id, "canonical message source changed during tail observation",
                invariant="stable_source_during_tail_observation")
    return {"message_count": count, "last_message_id": last, "byte_size": base + size, "sha256": digest.hex()}


# LLM: 只在内存克隆已验证的前缀，源消息及嵌套metadata零修改；新消息ID映射交Compact重建引用。
# 函数用途: 为主会话分叉生成独立消息对象，不追加文件或更新源线程活动时间。
def fork_message_prefix(entries: list[MessageLogEntry], thread_id: str) -> tuple[MessageLogEntry, ...]:
    if len({row.message_id for row in entries}) != len(entries) or any(not row.message_id for row in entries):
        raise ValueError("FORK_TRANSCRIPT_INVALID: 消息身份缺失或重复")
    return tuple(replace(row, message_id=new_id("msg"), thread_id=thread_id, metadata=copy.deepcopy(row.metadata))
                 for row in entries)


# LLM: 一个尾部窗口的扫描状态：只含投影值、错误和两个计数，不含正文；计数与 recent_report 的停止条件逐项对应。
# 类用途: 在逐行投影和翻倍重读之间传递窗口事实。
@dataclass
class _TailWindow:
    path: Path
    limit: int
    project: Callable[[MessageLogEntry], Any]
    projected: list[Any] = field(default_factory=list)
    json_errors: list[dict[str, Any]] = field(default_factory=list)
    parse_errors: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    rows: int = 0
    selected: int = 0

    # LLM: 与原实现错误同序：先 JSONL 坏行（文件顺序），后解析失败（row_index 为窗口内正向序号）。
    # 函数用途: 把倒序收集的错误换成原 recent_report 的顺序与行号。
    def errors(self) -> list[dict[str, Any]]:
        for reverse_index, report in self.parse_errors:
            report["row_index"] = self.rows - reverse_index + 1
        return [*reversed(self.json_errors), *(report for _index, report in reversed(self.parse_errors))]


# LLM: 与 recent_report 的单窗逐行处理相同：坏行记错不计行；解析失败记错计行；display 不计选中；只投影最新 limit 条。
# 函数用途: 处理倒读到的一行并更新窗口状态。
def _project_tail_line(window: _TailWindow, line: str) -> None:
    row, error = json_row(line, context=_READ_CONTEXT, path=window.path, line_number=0)
    if error is not None:
        window.json_errors.append(error)
        return
    window.rows += 1
    try:
        entry = MessageLogEntry.from_dict(row)
    except Exception as exc:
        window.parse_errors.append((window.rows, runtime_error_report(exc, context=_PARSE_CONTEXT)))
        return
    if is_display_checkpoint(entry):
        return
    window.selected += 1
    if window.selected <= window.limit:
        window.projected.append(window.project(entry))


# LLM: 与 recent_report 的单个窗口等价；读取错误时丢弃已投影结果，与原实现"读失败即空行加一条错误"一致；project 必须是纯投影。
# 函数用途: 倒序扫描一个尾部窗口，返回投影值（新到旧）、错误与两个计数，不驻留正文。
def _project_tail_window(path: Path, *, read_limit: int, limit: int, project: Callable[[MessageLogEntry], Any]) -> tuple[list[Any], list[dict[str, Any]], int, int]:
    window = _TailWindow(path, limit, project)
    try:
        for line in iter_jsonl_tail_lines(path, limit=read_limit):
            _project_tail_line(window, line)
    except OSError as exc:
        return [], [jsonl_error(exc, _READ_CONTEXT, path=path)], 0, 0
    return window.projected, window.errors(), window.rows, window.selected


# LLM: 与 read_jsonl_report 同源：文本模式通用换行、严格 UTF-8（解码错误照原样抛出）、跳过空白行、行号含空白行。
# 函数用途: 正向逐行产出（行号, 去掉换行的文本），供全量扫描两遍共用，不物化文件。
def _forward_lines(handle) -> Iterator[tuple[int, str]]:
    for line_number, line in enumerate(handle, start=1):
        text = line[:-1] if line.endswith("\n") else line
        text = text[:-1] if text.endswith("\r") else text
        if text.strip():
            yield line_number, text


# LLM: 全量校验的逐行状态；错误顺序与 recent_report(limit=0) 相同：先 JSONL 坏行（行序），后解析失败（row_index 正向）。
# 类用途: 第一遍只累积错误、行数和末行行号，不保留条目。
@dataclass
class _Validation:
    path: Path
    json_errors: list[dict[str, Any]] = field(default_factory=list)
    parse_errors: list[dict[str, Any]] = field(default_factory=list)
    rows: int = 0
    last_line: int = 0

    # LLM: 消息库校验辅助；只核规范文件及行记录，不把损坏或未覆盖数据当空历史，联测闲置CAS。
    # 函数用途: 校验一行并更新状态。
    def check(self, line_number: int, text: str) -> None:
        self.last_line = line_number
        row, error = json_row(text, context=_READ_CONTEXT, path=self.path, line_number=line_number)
        if error is not None:
            self.json_errors.append(error)
            return
        self.rows += 1
        try:
            MessageLogEntry.from_dict(row)
        except Exception as exc:
            report = runtime_error_report(exc, context=_PARSE_CONTEXT)
            report["row_index"] = self.rows
            self.parse_errors.append(report)


# LLM: 第一遍全量校验，只保留错误与末行行号；文件身份供第二遍核对仍是同一个 canonical 文件。
# 函数用途: 返回（错误, 末行行号, 文件身份）。
def _validate_all(path: Path) -> tuple[list[dict[str, Any]], int, tuple[int, int]]:
    validation = _Validation(path)
    with path.open("r", encoding="utf-8") as handle:
        identity = _file_identity(handle)
        for line_number, text in _forward_lines(handle):
            validation.check(line_number, text)
    return [*validation.json_errors, *validation.parse_errors], validation.last_line, identity


# LLM: 第二遍只在同一文件上读到第一遍的末行，之后追加的行留给下次；已校验过的行不应失败，改写则按异常上抛。
# 函数用途: 正向产出已校验范围内的条目（含 display，由调用方过滤）。
def _validated_entries(path: Path, identity: tuple[int, int], last_line: int) -> Iterator[MessageLogEntry]:
    with path.open("r", encoding="utf-8") as handle:
        if _file_identity(handle) != identity:
            raise OSError("canonical transcript was replaced between validation and visit")
        for _line_number, text in takewhile(lambda item: item[0] <= last_line, _forward_lines(handle)):
            yield MessageLogEntry.from_dict(json.loads(text))


# LLM: 消息库校验辅助；只核规范文件及行记录，不把损坏或未覆盖数据当空历史，联测闲置CAS。
# 函数用途: 读取打开文件的设备号与 inode，用于确认两遍扫描读的是同一个 canonical 文件。
def _file_identity(handle) -> tuple[int, int]:
    info = os.fstat(handle.fileno())
    return info.st_dev, info.st_ino


# LLM: store_messages 的持久化合同：把 JSONL 对象逐条解析为消息，同时保留行号对应的解析错误；修改须同步本领域调用方与存储回归。
# 函数用途: 把 JSONL 对象逐条解析为消息，同时保留行号对应的解析错误。
def _message_entries(
    rows: list[dict[str, Any]],
) -> tuple[list[MessageLogEntry], list[dict[str, Any]]]:
    entries: list[MessageLogEntry] = []
    errors: list[dict[str, Any]] = []
    for index, row in enumerate(rows, start=1):
        try:
            entries.append(MessageLogEntry.from_dict(row))
        except Exception as exc:
            report = runtime_error_report(exc, context="conversation.messages.parse")
            report["row_index"] = index
            errors.append(report)
    return entries, errors


# LLM: 原热FD保持打开以防inode复用；热查询前后都核清单及路径身份，跨轮转不得返回无错误未命中。
# 函数用途: 判断冷查快照与即将查询的物理热索引是否属于同一个布局。
def _reader_layout_is_current(reader):
    opened, current = os.fstat(reader.hot.fileno()), reader.path.stat()
    return ((opened.st_dev, opened.st_ino) == (current.st_dev, current.st_ino)
            and reader.manifest == transcript_manifest(reader.path))


def _history_watermark(reader: TranscriptReader | None = None) -> dict:
    """冻结已覆盖的完整行字节水位；position 使用转录的逻辑字节坐标。"""
    manifest = (reader.manifest or {}) if reader is not None else {}
    segments = manifest.get("segment_count", 0)
    identity = _file_identity(reader.hot) if reader is not None else (0, 0)
    return {
        "schema": "conversation_history_watermark.v1",
        "position": reader.complete_end if reader is not None else 0,
        "cold_count": manifest.get("cold_message_count", 0),
        "cold_segments": segments,
        "last_segment": f"seg-{segments:020d}.jsonl" if segments else "",
        "hot_dev": identity[0], "hot_ino": identity[1],
        "hot_offset": reader.complete_end - reader.base if reader is not None else 0,
    }


def _history_watermark_valid(watermark, current: dict) -> bool:
    """只接受当前水位协议及仍存在的冷段前缀，不按旧状态别名猜测进度。"""
    if not isinstance(watermark, dict) or watermark.get("schema") != current["schema"]:
        return False
    numbers = ("position", "cold_count", "cold_segments", "hot_dev", "hot_ino", "hot_offset")
    if any(type(watermark.get(key)) is not int or watermark[key] < 0 for key in numbers):
        return False
    segments = watermark["cold_segments"]
    last = f"seg-{segments:020d}.jsonl" if segments else ""
    return (segments <= current["cold_segments"] and watermark.get("last_segment") == last
            and watermark["cold_count"] <= current["cold_count"])


def _history_range_lines(reader: TranscriptReader, start: int) -> Iterator[tuple[int, str]]:
    """复用全量读取的通用换行与坏行判定，读取范围固定，不追赶迟到追加。"""
    def lines():
        reader.seek(start)
        while reader.tell() < reader.end:
            yield from io.StringIO(reader.readline().decode("utf-8"), newline=None)

    yield from _forward_lines(lines())


def _history_range_entries(reader: TranscriptReader, start: int) -> Iterator[MessageLogEntry]:
    if reader.manifest is None:
        for _line_number, text in _history_range_lines(reader, start):
            yield MessageLogEntry.from_dict(json.loads(text))
        return
    # 冷热布局沿原 bytes JSON 解析合同；不把 Unicode 空白行误当作可跳过的 ASCII 空行。
    reader.seek(start)
    while reader.tell() < reader.end:
        raw = reader.readline()
        if raw.strip():
            yield MessageLogEntry.from_dict(json.loads(raw))


def _history_range_errors(reader: TranscriptReader, start: int) -> list[dict]:
    validation = _Validation(reader.path)
    try:
        if reader.manifest is not None:
            for _entry in _history_range_entries(reader, start):
                pass
        else:
            for line_number, text in _history_range_lines(reader, start):
                validation.check(line_number, text)
    except Exception as exc:
        return [jsonl_error(exc, _READ_CONTEXT, path=reader.path)]
    return [*validation.json_errors, *validation.parse_errors]


# LLM: 复用canonical完整前缀验证及首ID地址；只报告目标前的JSON错误和目标自身解析错误，不受目标后的坏行影响。
# 函数用途: 用字节索引seek目标消息，保持精确证据查询的前缀损坏合同。
def _message_entry_by_id_in_path(
    path: Path,
    target: str,
) -> tuple[MessageLogEntry | None, list[dict[str, Any]]]:
    from .message_selection import message_position_index

    through = complete_message_offset(path)
    if through == path.stat().st_size:
        index = message_position_index(path, through)
        position = index.by_id.get(target)
        target_line = position.line_number if position is not None else index.lines + 1
        errors = [error for line_no, error, model_only in index.errors if line_no < target_line and not model_only]
        errors.extend(error for line_no, error, _model_only in index.errors if line_no == target_line)
        if errors or position is None:
            return None, errors
        with path.open("rb") as handle:
            status = os.fstat(handle.fileno())
            handle.seek(position.address.offset)
            raw = handle.read(position.address.length)
        import hashlib

        if ((status.st_dev, status.st_ino) != index.identity
                or hashlib.sha256(raw).digest() != position.address.digest):
            raise message_source_changed(
                path.stem, "canonical message source changed during selection",
                invariant="stable_source_during_selection")
        return MessageLogEntry.from_dict(json.loads(raw)), []
    return _message_entry_unfinished_tail(path, target)


# LLM: 未完成LF尾部不加入增量索引；保留旧by_id接受完整末行JSON、命中即止及坏行错误合同。
# 函数用途: 对尚未提交完整行边界的文件执行原始精确定位，不把半行当作已验证前缀。
def _message_entry_unfinished_tail(path: Path, target: str):
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            row, error = json_row(
                line,
                context="conversation.messages.by_id",
                path=path,
                line_number=line_number,
            )
            if error is not None:
                return None, [error]
            if row is None or str(row.get("message_id") or "") != target:
                continue
            try:
                return MessageLogEntry.from_dict(row), []
            except Exception as exc:
                return None, [
                    jsonl_error(
                        exc,
                        "conversation.messages.by_id",
                        path=path,
                        line_number=line_number,
                    )
                ]
    return None, []


# LLM: 消息追加、幂等提交和游标读取；只显式调用线程校验与活动更新，保留原 JSONL 和 display 边界；修改须核对直接调用方与原子存储测试。
# 类用途: 消息追加、幂等提交和游标读取；只显式调用线程校验与活动更新，保留原 JSONL 和 display 边界。
def _sanitize_message_request_for_turn(storage_root: Path, request: dict) -> dict:
    from ..tooling.host_output_redaction import active_turn_redactions_for_scope

    thread_id = str(request.get("thread_id") or "").strip()
    meta = request.get("metadata") if isinstance(request.get("metadata"), dict) else {}
    turn_keys = (
        str(meta.get("conversation_request_id") or ""),
        str(meta.get("request_id") or ""),
        str(meta.get("run_id") or ""),
        str(meta.get("task_id") or ""),
    )
    active = active_turn_redactions_for_scope(
        conversation_root=storage_root,
        thread_id=thread_id,
        turn_keys=turn_keys,
    )
    if not active:
        return request
    content = str(request.get("content") or "")
    safe_meta: Any = dict(meta)
    for turn_red in active:
        content = turn_red.public_text(content)
        safe_meta = turn_red.redact_value(safe_meta)
    return {
        **request,
        "content": content,
        "metadata": safe_meta if isinstance(safe_meta, dict) else {},
    }


def _sanitize_checkpoint_metadata_for_turn(storage_root: Path, thread_id: str, metadata: dict) -> dict:
    from ..tooling.host_output_redaction import active_turn_redactions_for_scope

    active = active_turn_redactions_for_scope(conversation_root=storage_root, thread_id=thread_id)
    if not active or not isinstance(metadata, dict):
        return metadata
    safe_meta: Any = dict(metadata)
    for turn_red in active:
        safe_meta = turn_red.redact_value(safe_meta)
    return safe_meta if isinstance(safe_meta, dict) else metadata


class ConversationHistoryChanged(DataCorruptionError):
    """准备时冻结的原文已换代，当前用户输入尚未落账。"""


def _member_revision_identity(member: Path):
    try:
        info, changed_ns = file_identity_snapshot(member)
    except FileNotFoundError:  # absent: transcript or manifest file not created yet
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, changed_ns)


def _manifest_revision_identity(path: Path):
    if manifest_absent_in_settled_dir(path):
        return None
    ident = _member_revision_identity(path.with_suffix(".manifest.json"))
    if ident is None:
        _note_manifest_absent(path)
    return ident


def _transcript_revision(path: Path) -> tuple:
    return _manifest_revision_identity(path), _member_revision_identity(path)


def _open_append_fd_with_parent(path: Path, flags: int) -> int:
    try:
        return os.open(path, flags, 0o600)
    except FileNotFoundError:
        ensure_private_dir(path.parent)
        return os.open(path, flags, 0o600)


def _append_entry_single_open(
    path: Path,
    entry: MessageLogEntry,
    *,
    expected_hot=_EXPECTED_UNSET,
    manifest=None,
    dedupe_key_checked: str = "",
    before_write: Callable[[], None] | None = None,
    durable: bool = False,
) -> tuple:
    """单次 os.open(O_APPEND) + 单次 os.write + close 追加完整 LF 行；常规写不落盘，仅修补残尾或补交最后副本时 fsync。"""
    raw = (json.dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    if os.name == "nt" and path.is_symlink():
        raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file")

    if expected_hot is not _EXPECTED_UNSET and expected_hot is None:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | _O_NOFOLLOW | _O_BINARY
        try:
            fd = _open_append_fd_with_parent(path, flags)
        except FileExistsError as exc:
            raise ConversationHistoryChanged(
                "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
            ) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file") from exc
            raise
        wrote = False
        try:
            if os.name == "nt":
                os.chmod(path, 0o600)
            elif _FCHMOD is not None and stat.S_IMODE(os.fstat(fd).st_mode) & 0o077:
                _FCHMOD(fd, 0o600)
            if before_write is not None:
                before_write()
            _write_all_fd(fd, raw)
            if durable:
                os.fsync(fd)
            wrote = True
            after_stat = os.fstat(fd)
            after_source = _source_generation(after_stat, file_descriptor_change_ns(fd, after_stat))
        finally:
            os.close(fd)
            if not wrote:
                path.unlink(missing_ok=True)
        if durable:
            _fsync_parent_dir(path.parent)
        record_direct_message_append(
            path, None, after_source, raw, entry, manifest=manifest, dedupe_key_checked=dedupe_key_checked,
        )
        return after_source

    if expected_hot is not _EXPECTED_UNSET:
        flags = os.O_RDWR | os.O_APPEND | _O_NOFOLLOW | _O_BINARY
        try:
            fd = os.open(path, flags)
        except FileNotFoundError as exc:
            raise ConversationHistoryChanged(
                "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
            ) from exc
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file") from exc
            raise
    else:
        flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | _O_NOFOLLOW | _O_BINARY
        try:
            fd = _open_append_fd_with_parent(path, flags)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file") from exc
            raise

    try:
        before_stat = os.fstat(fd)
        if not stat.S_ISREG(before_stat.st_mode) or before_stat.st_nlink != 1:
            raise DataCorruptionError("CONVERSATION_TRANSCRIPT_UNSAFE: expected a private regular file")
        if os.name == "nt":
            if expected_hot is not _EXPECTED_UNSET:
                _, before_changed = file_identity_snapshot(path)
            else:
                before_changed = file_descriptor_change_ns(fd, before_stat)
        else:
            before_changed = file_descriptor_change_ns(fd, before_stat)
        if expected_hot is not _EXPECTED_UNSET:
            actual_hot = (
                before_stat.st_dev,
                before_stat.st_ino,
                before_stat.st_size,
                before_stat.st_mtime_ns,
                before_stat.st_ctime_ns,
                before_changed,
            )
            if actual_hot != expected_hot:
                raise ConversationHistoryChanged(
                    "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
                )
        if before_stat.st_size > 0:
            before_sig = cache_stat_signature(before_stat)
            if not transcript_generation.is_known_clean_head(before_sig):
                if _seal_torn_open_fd(path, fd, before_stat.st_size):
                    before_stat = os.fstat(fd)
                    before_changed = file_descriptor_change_ns(fd, before_stat)
        if os.name == "nt":
            if stat.S_IMODE(before_stat.st_mode) & 0o077:
                os.chmod(path, 0o600)
                before_stat = os.fstat(fd)
                before_changed = file_descriptor_change_ns(fd, before_stat)
        elif _FCHMOD is not None and stat.S_IMODE(before_stat.st_mode) & 0o077:
            _FCHMOD(fd, 0o600)
            before_stat = os.fstat(fd)
            before_changed = file_descriptor_change_ns(fd, before_stat)
        raw_before = _source_generation(before_stat, before_changed)
        before_source = (
            None
            if before_stat.st_size == 0 and manifest is None and not _settled_hot_source(raw_before)
            else raw_before
        )
        created_new = before_stat.st_size == 0
        if before_write is not None:
            before_write()
        _write_all_fd(fd, raw)
        if durable:
            os.fsync(fd)
        after_stat = os.fstat(fd)
        after_source = _source_generation(after_stat, file_descriptor_change_ns(fd, after_stat))
    finally:
        os.close(fd)
    if durable and created_new:
        _fsync_parent_dir(path.parent)
    record_direct_message_append(
        path, before_source, after_source, raw, entry, manifest=manifest, dedupe_key_checked=dedupe_key_checked,
    )
    return after_source


def _normalize_history_revision(revision: tuple | list) -> tuple:
    return tuple(tuple(item) if isinstance(item, list) else item for item in revision)


def _merge_existing_thread_activity(
    latest: ConversationThread, existing: MessageLogEntry
) -> ConversationThread:
    updated_at = max(latest.updated_at, existing.created_at)
    if existing.role != "user":
        return replace(latest, updated_at=updated_at) if updated_at != latest.updated_at else latest
    existing_req_id = str(existing.metadata.get("conversation_request_id") or "")
    last_msg_id = latest.last_user_message_id
    last_req_id = latest.last_user_request_id
    if not last_msg_id or existing.created_at > latest.updated_at:
        last_msg_id = existing.message_id
        if existing_req_id:
            last_req_id = existing_req_id
    elif last_msg_id == existing.message_id and not last_req_id and existing_req_id:
        last_req_id = existing_req_id
    if (
        updated_at == latest.updated_at
        and last_msg_id == latest.last_user_message_id
        and last_req_id == latest.last_user_request_id
    ):
        return latest
    return replace(
        latest,
        updated_at=updated_at,
        last_user_message_id=last_msg_id,
        last_user_request_id=last_req_id,
    )


class MessageStore:
    def history_revision(self, thread_id: str, *, once_per_step: bool = False) -> tuple:
        """短读原文文件和冷热清单身份，缺失作为可核验的布局代次。

        once_per_step 用这一步里最近看到的版本：给加载和预先检查用。真正追加前在写锁里还会重新核对，中途变过的照样拒绝。
        """
        path = self.storage.message_path(thread_id)
        look = step_looks.once if once_per_step else step_looks.look_again
        return look(transcript_look_key(path), lambda: _transcript_revision(path))

    # LLM: 与原消息文件同源，不丢错误；此读口不取会创建sidecar的锁，提交端须在原append锁内重核。
    # 函数用途: 只读消息尾部指纹，损坏或并发读变更时返回错误而不是空消息证明。
    def tail_marker_report(self, thread_id: str):
        try:
            return canonical_message_tail_marker(self.storage.message_path(thread_id), thread_id), []
        except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
            return {}, [runtime_error_report(exc, context="conversation.messages.tail_marker")]

    # LLM: 只注入线程存在校验和原子更新；不能反向访问整棵 ConversationStore 或创建额外账本。
    # 函数用途: 绑定消息目录及写后活动更新能力，初始化不追加消息或改线程状态。
    def __init__(
        self,
        storage: ConversationStorage,
        *,
        require_thread: Callable[[str], ConversationThread],
        update_thread_atomic: Callable[
            [str, Callable[[ConversationThread], ConversationThread]], ConversationThread
        ],
    ) -> None:
        self.storage = storage
        self._require_thread = require_thread
        self._update_thread_atomic = update_thread_atomic

    # LLM: 历史页只从当前 store 的 canonical 路径倒读；不修改消息、Compact、模型上下文或实时消费位置。
    # 函数用途: 提供独立向前游标，让客户端按需补更早记录，而不是固定截断或全量载入会话。
    def history_page_report(self, thread_id: str, *, before: int | None = None, limit: int = 80, read_budget=None):
        from .history_page import read_conversation_history_page

        return read_conversation_history_page(
            self.storage.message_path(thread_id), thread_id, before=before, limit=limit,
            **({"read_budget": read_budget} if read_budget is not None else {})
        )

    def _is_thread_store_updater(self) -> bool:
        if not isinstance(self._update_thread_atomic, MethodType):
            return False
        from .store_threads import ThreadStore

        return (
            isinstance(self._update_thread_atomic.__self__, ThreadStore)
            and self._update_thread_atomic.__func__ is ThreadStore.update_atomic
        )

    def _call_update_thread_atomic(
        self,
        thread_id: str,
        updater: Callable[[ConversationThread], ConversationThread],
        *,
        thread_locked: bool = False,
    ) -> ConversationThread:
        if thread_locked and self._is_thread_store_updater():
            return self._update_thread_atomic(thread_id, updater, thread_locked=True)
        return self._update_thread_atomic(thread_id, updater)

    def _backfill_existing_thread_activity(
        self, existing: MessageLogEntry, *, thread_locked: bool = False
    ) -> None:
        try:
            self._call_update_thread_atomic(
                existing.thread_id,
                lambda latest: _merge_existing_thread_activity(latest, existing),
                thread_locked=thread_locked,
            )
        except FileNotFoundError:  # absent: legacy transcript without thread record
            pass

    @contextmanager
    def _thread_and_tx_scope(self, thread_id: str, path: Path) -> Iterator[tuple[bool, bool]]:
        # 锁顺序全仓库唯一：先正文锁（调用方已持），再会话锁，最后开写事务；绝不在写事务内等会话锁。
        if thread_id and self._is_thread_store_updater():
            thread_path = self.storage.thread_path(thread_id)
            if kept_files.active_ref(thread_path) is not None:
                with locked_json_path(thread_path):
                    with owner_message_write_transaction(path, durable=False) as tx_conn:
                        yield (tx_conn is not None), True
                return
        with owner_message_write_transaction(path, durable=False) as tx_conn:
            yield (tx_conn is not None), False

    # LLM: 会话记录锁内先恢复布局并封口坏尾；追加后活动投影合并到最新线程，不回写旧快照。
    # 函数用途: 追加一条对话记录，并只刷新会话活动时间，避免迟到消息把新任务目录改回旧目录。
    def append(
        self,
        request: dict,
        *,
        expected_history_revision: tuple | None = None,
        after_append_in_tx: Callable[[MessageLogEntry], None] | None = None,
        durable: bool = False,
    ) -> MessageLogEntry:
        thread_id = str(request.get("thread_id") or "")
        path = self.storage.message_path(thread_id)
        with transcript_write_lock(path):
            with self._thread_and_tx_scope(thread_id, path) as (in_owner_tx, thread_locked):
                expected_hot = _EXPECTED_UNSET
                if expected_history_revision is not None:
                    expected = (
                        _normalize_history_revision(expected_history_revision)
                        if isinstance(expected_history_revision, (tuple, list))
                        else expected_history_revision
                    )
                    if not isinstance(expected, tuple) or len(expected) != 2:
                        raise ConversationHistoryChanged(
                            "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
                        )
                    manifest_id = _manifest_revision_identity(path)
                    if manifest_id != expected[0]:
                        raise ConversationHistoryChanged(
                            "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
                        )
                    expected_hot = expected[1]
                    manifest = recover_transcript_transition(path) if manifest_id is not None else None
                else:
                    manifest_id = _manifest_revision_identity(path)
                    manifest = recover_transcript_transition(path) if manifest_id is not None else None
                entry = self._append_unlocked(
                    request,
                    manifest=manifest,
                    manifest_id=manifest_id,
                    expected_hot=expected_hot,
                    in_owner_tx=in_owner_tx,
                    thread_locked=thread_locked,
                    defer_activity=False,
                    after_append_in_tx=after_append_in_tx,
                    durable=durable,
                )
        request_event_hub.publish_notice_hint(self.storage.root, "message", thread_id=entry.thread_id)
        return entry

    # LLM: Gateway turn-start repair uses the same writer lock; missing files remain absent, thread state is untouched.
    # 函数用途: 在读上下文前收口当前线程半行，不扫描其他账本。
    def seal_torn_tail(self, thread_id: str, *, blocking=True) -> str:
        path = self.storage.message_path(thread_id)
        with transcript_write_boundary(path, durable=False, blocking=blocking):
            return _seal_torn_jsonl_tail(path)

    # LLM: 仅供已持原消息锁的普通/幂等入口调用；消息写入与活动合并使用原方向，不递归获取非重入消息锁。
    # 函数用途: 创建并追加真实消息，再合并当前线程活动时间。
    def _append_unlocked(
        self,
        request: dict,
        *,
        manifest=None,
        manifest_id=_EXPECTED_UNSET,
        dedupe_key_checked="",
        expected_hot=_EXPECTED_UNSET,
        in_owner_tx: bool = False,
        thread_locked: bool = False,
        defer_activity: bool,
        after_append_in_tx: Callable[..., None] | None = None,
        durable: bool = False,
    ) -> MessageLogEntry:
        request = _sanitize_message_request_for_turn(self.storage.root, request)
        thread_id = str(request.get("thread_id") or "")
        path = self.storage.message_path(thread_id)
        thread = self._require_thread(thread_id)
        entry = MessageLogEntry(
            message_id=new_id("msg"),
            thread_id=thread.thread_id,
            role=str(request.get("role") or ""),
            content=str(request.get("content") or ""),
            channel=str(request.get("channel") or "internal"),
            channel_message_id=str(request.get("channel_message_id") or ""),
            created_at=now(request.get("now")),
            metadata=request.get("metadata") or {},
        )
        # 用户输入先推进旧续跑失效标记：即使后续消息追加失败，也只能保守停旧任务。
        # 每条消息仍只更新线程一次；模型只有在消息追加成功后才能进入执行。
        activity_request_id = str(request.get("user_activity_request_id") or "")

        def touched(latest: ConversationThread) -> ConversationThread:
            if activity_request_id:
                latest = with_user_activity(latest, activity_request_id, entry.created_at)
            return replace(
                latest,
                updated_at=max(latest.updated_at, entry.created_at),
                **({"last_user_message_id": entry.message_id,
                    "last_user_request_id": str(entry.metadata.get("conversation_request_id") or "")}
                   if entry.role == "user" else {}),
            )

        def mark_activity():
            self._call_update_thread_atomic(thread.thread_id, touched, thread_locked=thread_locked)

        if entry.role == "user" and not defer_activity:
            if expected_hot is not _EXPECTED_UNSET and _member_revision_identity(path) != expected_hot:
                raise ConversationHistoryChanged(
                    "GATEWAY_HISTORY_CONTEXT_CHANGED: user append not_started; reload canonical history"
                )
            mark_activity()
        tx_scope = nullcontext() if in_owner_tx else owner_message_write_transaction(path, durable=False)
        with tx_scope:
            after_source = _append_entry_single_open(
                path,
                entry,
                expected_hot=expected_hot,
                manifest=manifest,
                dedupe_key_checked=dedupe_key_checked,
                durable=durable,
            )
            if after_append_in_tx is not None:
                resolved_manifest_id = (
                    _manifest_revision_identity(path) if manifest_id is _EXPECTED_UNSET else manifest_id
                )
                post_revision = (resolved_manifest_id, (*after_source[:5], after_source[-1]))
                hot_base = manifest["hot_base"] if manifest else 0
                chain_sha = manifest.get("chain_sha256", "") if manifest else ""
                post_snapshot = (
                    json.dumps([after_source[0], after_source[1], hot_base, chain_sha]),
                    hot_base + after_source[2],
                    json.dumps(list(after_source[2:5])),
                )
                rot_token = cached_append_rotation_token(path, after_source, manifest)
                after_append_in_tx(entry, post_revision, post_snapshot, rot_token)
        if entry.role != "user" and not defer_activity:
            mark_activity()
        return entry

    # LLM: typed display在原锁内恢复布局并封口后写本thread账本；不更新活动、Memory、执行或Compact状态。
    # 函数用途: 逐块保存已公开过程；失败向上报告，不能把这类记录当助手回复或用来凑最近对话条数。
    def append_display_checkpoint(self, thread_id: str, metadata: dict) -> MessageLogEntry:
        thread = self._require_thread(thread_id)
        metadata = _sanitize_checkpoint_metadata_for_turn(self.storage.root, thread.thread_id, metadata)
        entry = MessageLogEntry(
            message_id=new_id("msg"),
            thread_id=thread.thread_id,
            role=DISPLAY_CHECKPOINT_ROLE,
            content="",
            created_at=now(None),
            metadata=metadata,
        )
        if display_checkpoint_event(entry) is None:
            raise ValueError("invalid canonical display checkpoint")
        path = self.storage.message_path(thread.thread_id)
        with transcript_write_boundary(path, durable=False):
            self._require_thread(thread.thread_id)
            manifest = recover_transcript_transition(path)
            _append_entry_single_open(path, entry, manifest=manifest)
        request_event_hub.publish_notice_hint(self.storage.root, "message", thread_id=entry.thread_id)
        return entry

    def append_once(self, request: dict, *, dedupe_key: str) -> MessageLogEntry:
        """Append one transcript event exactly once across retries and process restarts."""
        request = _sanitize_message_request_for_turn(self.storage.root, request)
        thread_id = str(request.get("thread_id") or "").strip()
        key = str(dedupe_key or "").strip()
        if not thread_id or not key:
            raise ValueError("thread_id and dedupe_key are required")
        path = self.storage.message_path(thread_id)
        for _ in range(3):
            try:
                observed = prepare_message_dedupe(path, key)
            except DataCorruptionError:
                raise
            except Exception as exc:
                raise DataCorruptionError(
                    f"TRANSCRIPT_DEDUPE_READ_FAILED: {type(exc).__name__} during canonical dedupe preparation; "
                    "append not_started; verify transcript availability and format before retrying the original key",
                    record_family="conversation.messages",
                    invariant="decodable_dedupe_transcript",
                    record_key=f"thread:{thread_id}",
                ) from exc
            if observed is None:
                continue
            with transcript_write_lock(path):
                existing_hit: MessageLogEntry | None = None
                with self._thread_and_tx_scope(thread_id, path) as (in_owner_tx, thread_locked):
                    observed = observed.reconcile(path, key)
                    if observed is None:
                        continue
                    manifest = recover_transcript_transition(path, prepared=observed)
                    _seal_torn_jsonl_tail(path)
                    if not observed.is_current(path, manifest):
                        continue
                    existing = observed.existing
                    if existing is not None:
                        if existing.role != str(request.get("role") or "") or existing.content != str(
                            request.get("content") or ""
                        ):
                            raise DataCorruptionError(
                                f"conversation message dedupe key reused with different input: {key}"
                            )
                        existing_hit = existing
                        if in_owner_tx:
                            self._backfill_existing_thread_activity(existing_hit, thread_locked=thread_locked)
                    else:
                        metadata = request.get("metadata")
                        request = {
                            **request,
                            "metadata": {
                                **(metadata if isinstance(metadata, dict) else {}),
                                "dedupe_key": key,
                            },
                        }
                        entry = self._append_unlocked(
                            request,
                            manifest=manifest,
                            dedupe_key_checked=key,
                            in_owner_tx=in_owner_tx,
                            thread_locked=thread_locked,
                            defer_activity=not in_owner_tx,
                        )
                if existing_hit is not None:
                    if not in_owner_tx:
                        self._backfill_existing_thread_activity(existing_hit)
                    return existing_hit
                if not in_owner_tx:
                    self._call_update_thread_atomic(
                        entry.thread_id,
                        lambda latest: replace(
                            latest,
                            updated_at=max(latest.updated_at, entry.created_at),
                            **({"last_user_message_id": entry.message_id,
                                "last_user_request_id": str(entry.metadata.get("conversation_request_id") or "")}
                               if entry.role == "user" else {}),
                        ),
                    )
                break
        else:
            raise ConversationHistoryChanged(
                "TRANSCRIPT_DEDUPE_SOURCE_CHANGED: append not_started; retry with the original dedupe key")
        request_event_hub.publish_notice_hint(self.storage.root, "message", thread_id=entry.thread_id)
        return entry

    # LLM: store_messages 的持久化合同：读取最近真实对话，需要坏行报告时使用 recent_report，展示块不占消息数；修改须同步本领域调用方与存储回归。
    # 函数用途: 读取最近真实对话，需要坏行报告时使用 recent_report，展示块不占消息数。
    def recent(self, thread_id: str, *, limit: int = 20) -> list[MessageLogEntry]:
        entries, _errors = self.recent_report(thread_id, limit=limit)
        return entries

    # LLM: 模型/记忆读取排除display；行级错误保留并计入物理窗口，只有文件级错误阻止翻倍，不让展示突发挤掉真实消息。
    # 函数用途: 读取最近对话及损坏报告；完整显示分页使用独立原文件游标，不复用模型消息条数。
    def recent_report(
        self,
        thread_id: str,
        *,
        limit: int = 20,
    ) -> tuple[list[MessageLogEntry], list[dict[str, Any]]]:
        message_path = self.storage.message_path(thread_id)
        try:
            manifest = transcript_manifest(message_path)
        except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
            if not message_path.exists() and not os.path.lexists(message_path.with_suffix(".manifest.json")):
                return [], []
            return [], [jsonl_error(exc, _READ_CONTEXT, path=message_path)]
        if manifest is None and not message_path.exists():
            return [], []
        return self._recent_report(
            message_path, thread_id, limit=limit, segmented=manifest is not None, manifest=manifest,
        )

    def _recent_report(self, message_path: Path, thread_id: str, *, limit: int, segmented: bool, manifest=None):
        if segmented:
            try:
                reader_kwargs = {"complete_only": False}
                if manifest is not None:
                    reader_kwargs["manifest"] = manifest
                if limit > 0:
                    from .history_page import read_open_history_page

                    with TranscriptReader(message_path, **reader_kwargs) as reader:
                        selected, before = [], reader.complete_end
                        if reader.complete_end < reader.end:
                            reader.seek(reader.complete_end)
                            entry = MessageLogEntry.from_dict(json.loads(reader.read()))
                            if not is_display_checkpoint(entry):
                                selected.append(entry)
                        if len(selected) >= limit:
                            return selected[-limit:], []
                        # 最近记录的翻页属于一次读取：同一热FD与冷布局直到读完，
                        # 不把另一代快照的较旧页面拼到本次已经读取的消息上。
                        while True:
                            page = read_open_history_page(reader, thread_id, before=before,
                                                          limit=min(800, max(16, limit)))
                            if page.errors:
                                return [], list(page.errors)
                            selected = [entry for entry in page.rows if not is_display_checkpoint(entry)] + selected
                            if len(selected) >= limit or page.before == 0:
                                return selected[-limit:], []
                            before = page.before
                with TranscriptReader(message_path, **reader_kwargs) as reader:
                    entries = []
                    while reader.tell() < reader.end:
                        raw = reader.readline()
                        if raw.strip():
                            entries.append(MessageLogEntry.from_dict(json.loads(raw)))
                selected = [entry for entry in entries if not is_display_checkpoint(entry)]
                return (selected if limit <= 0 else selected[-limit:]), []
            except Exception as exc:
                return [], [jsonl_error(exc, _READ_CONTEXT, path=message_path)]
        read_limit = 0 if limit <= 0 else max(limit * 2, limit + 8)
        while True:
            report = read_jsonl_tail_report(
                message_path, context="conversation.messages.read", limit=read_limit
            )
            entries, parse_errors = _message_entries(report.rows)
            selected = [entry for entry in entries if not is_display_checkpoint(entry)]
            errors = [*report.load_errors, *parse_errors]
            fatal = any("line_number" not in error and "row_index" not in error for error in errors)
            physical_rows = len(report.rows) + sum("line_number" in error for error in errors)
            if fatal or limit <= 0 or len(selected) >= limit or physical_rows < read_limit:
                return (selected if limit <= 0 else selected[-limit:]), errors
            read_limit *= 2

    # LLM: 与 recent_report(limit) 同窗同错：行级错误不阻止满物理窗口翻倍；坏JSON计入窗口，解析失败已计入rows，不重复计数；
    # 只把选中条目交给纯投影 project，返回投影值（新到旧）与错误，不驻留正文。修改须同步 recent_report 等价测试。
    # 函数用途: 给只要元数据的调用方（近期产物、追加与补写去重）读取最近消息，避免整块物化尾部正文。
    def recent_projection_report(
        self,
        thread_id: str,
        *,
        limit: int,
        project: Callable[[MessageLogEntry], _Projected],
    ) -> tuple[list[_Projected], list[dict[str, Any]]]:
        if limit <= 0:
            raise ValueError("recent projection needs a positive limit")
        path = self.storage.message_path(thread_id)
        from .message_selection import cached_recent_projection

        try:
            manifest = transcript_manifest(path)
        except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
            if not path.exists() and not os.path.lexists(path.with_suffix(".manifest.json")):
                return [], []
            return [], [jsonl_error(exc, _READ_CONTEXT, path=path)]
        if manifest is not None:
            rows, errors = self._recent_report(path, thread_id, limit=limit, segmented=True, manifest=manifest)
            return [project(entry) for entry in reversed(rows)], errors
        cached = cached_recent_projection(path, limit, project, manifest_known_absent=True)
        if cached is not None:
            return cached
        read_limit = max(limit * 2, limit + 8)
        while True:
            projected, errors, rows, selected = _project_tail_window(
                path, read_limit=read_limit, limit=limit, project=project,
            )
            fatal = any("line_number" not in error and "row_index" not in error for error in errors)
            physical_rows = rows + sum("line_number" in error for error in errors)
            if fatal or selected >= limit or physical_rows < read_limit:
                return projected, errors
            read_limit *= 2

    # LLM: 与 recent_report(limit=0) 同源同错；先完整校验一遍，有任何错误就一条都不交给 visitor（原实现先读全量再判断）。
    # 第二遍核对仍是同一文件，只读到第一遍的最后一行，之后追加的行留给下次；visitor 按正向顺序只收非 display 条目。
    # 函数用途: 顺序访问全部消息而不驻留全量正文，供搜索索引逐条投影；返回错误列表，非空时未访问任何条目。
    def visit_all_report(self, thread_id: str, visitor: Callable[[MessageLogEntry], object]) -> list[dict[str, Any]]:
        path = self.storage.message_path(thread_id)
        try:
            manifest = transcript_manifest(path)
        except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
            if not path.exists() and not os.path.lexists(path.with_suffix(".manifest.json")):
                return []
            return [jsonl_error(exc, _READ_CONTEXT, path=path)]
        if manifest is not None:
            try:
                reader = TranscriptReader(path, complete_only=False, manifest=manifest)
            except Exception as exc:
                return [jsonl_error(exc, _READ_CONTEXT, path=path)]
            with reader:
                errors = _history_range_errors(reader, 0)
                if errors:
                    return errors
                for entry in _history_range_entries(reader, 0):
                    if not is_display_checkpoint(entry):
                        visitor(entry)
            return []
        if not path.exists():
            return []
        try:
            errors, last_line, identity = _validate_all(path)
        except OSError as exc:
            return [jsonl_error(exc, _READ_CONTEXT, path=path)]
        if errors:
            return errors
        for entry in _validated_entries(path, identity, last_line):
            if not is_display_checkpoint(entry):
                visitor(entry)
        return []

    def visit_from_report(
        self, thread_id: str, watermark: dict | None, visitor: Callable[[MessageLogEntry], object],
    ) -> tuple[list[dict], dict]:
        """先校验再访问水位之后的消息；失败保留旧水位，业务回调异常原样传播。"""
        path = self.storage.message_path(thread_id)
        # 用户删除转录后视为新的空历史；不创建文件，也不保留指向旧文件的偏移。
        if not path.exists():
            return [], _history_watermark()
        try:
            reader = TranscriptReader(path, complete_only=False)
        except Exception as exc:
            return [jsonl_error(exc, _READ_CONTEXT, path=path)], watermark
        with reader:
            current = _history_watermark(reader)
            valid = _history_watermark_valid(watermark, current)
            start = reader.base
            if valid:
                previous_segments = watermark["cold_segments"]
                if previous_segments < current["cold_segments"]:
                    # 段描述符按序号寻址，禁止遍历旧段目录；新增段与整个热文件允许重复投影。
                    start = 0
                    if previous_segments:
                        try:
                            descriptor = reader.index.get(reader.manifest["index"], f"segment:{previous_segments}")
                            start = descriptor["end"]
                            if type(start) is not int or not 0 <= start <= reader.base:
                                raise DataCorruptionError("canonical transcript segment boundary is invalid")
                        except Exception as exc:
                            return [jsonl_error(exc, _READ_CONTEXT, path=path)], watermark
                elif ((watermark["hot_dev"], watermark["hot_ino"])
                      == (current["hot_dev"], current["hot_ino"])
                      and watermark["hot_offset"] <= reader.end - reader.base):
                    offset = watermark["hot_offset"]
                    reader.hot.seek(max(0, offset - 1))
                    valid = (watermark["position"] == reader.base + offset
                             and (offset == 0 or reader.hot.read(1) == b"\n"))
                    start = reader.base + offset
            if not valid:
                errors = self.visit_all_report(thread_id, visitor)
            else:
                errors = _history_range_errors(reader, start)
                if not errors:
                    for entry in _history_range_entries(reader, start):
                        if not is_display_checkpoint(entry):
                            visitor(entry)
            if errors:
                return errors, watermark
            try:
                if (not _reader_layout_is_current(reader)
                        or os.fstat(reader.hot.fileno()).st_size < reader.end - reader.base):
                    raise message_source_changed(
                        thread_id, "canonical transcript changed during history indexing",
                        invariant="stable_source_during_history_indexing")
            except Exception as exc:
                return [jsonl_error(exc, _READ_CONTEXT, path=path)], watermark
            return [], current

    # LLM: 固定完整LF尾界供多页共享；只读、不产生Compact覆盖证明，半行和后续追加留待下次快照。
    # 函数用途: 获取原消息文件的完整行结束位置，失败时返回结构化错误，不把坏读当成空历史。
    def complete_offset_report(self, thread_id: str) -> tuple[int, list[dict[str, Any]]]:
        path = self.storage.message_path(thread_id)
        try:
            if not path.exists() and transcript_manifest(path) is None:
                return 0, []
            with TranscriptReader(path) as reader:
                return reader.end, []
        except Exception as exc:
            return 0, [jsonl_error(exc, "conversation.messages.snapshot", path=path)]

    # LLM: 同thread完整行游标可带固定through与页字节预算；错误保留原游标，超大单行不能假装空页或损坏。
    # 函数用途: 顺序读取canonical消息；旧显示调用保持原行为，有界宿主显式冻结尾界和页大小。
    def page_after_offset_report(
        self,
        thread_id: str,
        *,
        after: int = 0,
        limit: int = 100,
        through: int | None = None,
        max_bytes: int | None = None,
    ) -> tuple[list[MessageLogEntry], int, list[dict[str, Any]]]:
        path = self.storage.message_path(thread_id)
        cursor = max(0, int(after))
        try:
            entries, cursor = read_message_page(
                path, thread_id, after=cursor, limit=limit, through=through, max_bytes=max_bytes,
            )
            return entries, cursor, []
        except Exception as exc:
            return [], max(0, int(after)), [jsonl_error(exc, "conversation.messages.page", path=path)]

    # LLM: Memory Curator经同源有界只读缓存定位；指纹/锚行失效重扫，display/坏行/limit与原合同相同，不推进持久游标。
    # 函数用途: 跳过展示记录后收集有界真实消息；不改变调用方已消费的消息编号或正式记忆。
    def after_report(
        self,
        thread_id: str,
        *,
        after_message_id: str = "",
        limit: int = 100,
    ) -> tuple[list[MessageLogEntry], list[dict[str, Any]]]:
        bounded_limit = max(1, min(1_000, int(limit or 100)))
        path = self.storage.message_path(thread_id)
        if not path.exists():
            return [], []
        try:
            rows, errors = read_after_rows(path, after_message_id, bounded_limit)
            entries, parse_errors = _message_entries(rows)
            return entries, [*errors, *parse_errors]
        except Exception as exc:
            return [], [jsonl_error(exc, "conversation.messages.after", path=path)]

    def after_slice_report(self, thread_id: str, *, after_message_id: str = "", limit: int = 100, budget,
                           locate_only=False):
        """后台读口显式区分partial与EOF；不修改同步after_report或持久消费ID。"""
        from .message_cursor_slice import MessageReadOutcome, read_after_slice

        path = self.storage.message_path(thread_id)
        try:
            path.stat()
        except FileNotFoundError:
            try:
                path.with_suffix('.manifest.json').stat()
                cold_layout = True
            except FileNotFoundError:
                cold_layout = False
            except OSError as exc:
                return MessageReadOutcome(load_errors=(jsonl_error(exc, "conversation.messages.after", path=path),))
            if after_message_id or cold_layout:
                error = DataCorruptionError("canonical message source is missing during bounded read")
                return MessageReadOutcome(load_errors=(jsonl_error(error, "conversation.messages.after", path=path),))
            return MessageReadOutcome()
        except OSError as exc:
            return MessageReadOutcome(load_errors=(jsonl_error(exc, "conversation.messages.after", path=path),))
        try:
            outcome = read_after_slice(path, after_message_id, max(1, min(1000, int(limit or 100))), budget,
                                       locate_only=locate_only)
            entries, errors = _message_entries(outcome.rows)
            return replace(outcome, rows=tuple(entries), load_errors=(*outcome.load_errors, *errors))
        except Exception as exc:
            return MessageReadOutcome(load_errors=(jsonl_error(exc, "conversation.messages.after", path=path),))

    # LLM: Persona/Memory证据复用canonical字节索引，前缀损坏仍拒绝；不使用派生搜索库或改变owner路径。
    # 函数用途: 按原消息首地址读取单条记录，并返回目标前的结构化读取错误。
    def by_id_report(
        self,
        thread_id: str,
        message_id: str,
        *, read_budget=None,
    ) -> tuple[MessageLogEntry | None, list[dict[str, Any]]]:
        path = self.storage.message_path(thread_id)
        target = str(message_id or "").strip()
        if not target or (not path.exists() and not path.with_suffix('.manifest.json').exists()):
            return None, []
        try:
            for _attempt in range(4):
                reader_scope = (TranscriptReader(path) if read_budget is None else
                    TranscriptReader(path, root=self.storage.root, read_budget=read_budget))
                with reader_scope as reader:
                    cold = (cold_message_lookup(path, f'id:{target}', reader=reader) if read_budget is None else
                            cold_message_lookup(path, f'id:{target}', reader=reader, read_budget=read_budget))
                    if cold is not None:
                        return cold[0], []
                    if not _reader_layout_is_current(reader):
                        continue
                    result = (_message_entry_by_id_in_path(path, target) if read_budget is None else
                              _bounded_message_entry(reader, target, read_budget))
                    if _reader_layout_is_current(reader):
                        return result
            raise message_source_changed(
                thread_id, "canonical transcript layout changed during message lookup",
                invariant="stable_layout_during_message_lookup")
        except Exception as exc:
            return None, [jsonl_error(exc, "conversation.messages.by_id", path=path)]

    # LLM: Compact输入只含真实会话消息；display行仍留在canonical文件，压缩游标必须锚定真实消息而非展示块。
    # 函数用途: 读取未压缩的对话尾部，防止过程显示增加压缩次数或成为摘要/缓存输入。
    def after_compact_report(
        self,
        thread: ConversationThread,
    ) -> tuple[list[MessageLogEntry], list[dict[str, Any]]]:
        """Read only the append-only tail after a validated compact byte cursor."""
        offset = max(0, int(thread.compacted_through_byte_offset or 0))
        if offset <= 0:
            return self.recent_report(thread.thread_id, limit=0)
        path = self.storage.message_path(thread.thread_id)
        try:
            if transcript_manifest(path) is not None:
                with TranscriptReader(path, complete_only=False) as handle:
                    handle.seek(offset)
                    data = handle.read()
                rows, errors = [], []
                for line in data.split(b'\n'):
                    if line.strip():
                        rows.append(MessageLogEntry.from_dict(json.loads(line)))
                return [entry for entry in rows if not is_display_checkpoint(entry)], errors
            size = path.stat().st_size
            if offset > size:
                raise DataCorruptionError(
                    f"conversation compact byte cursor {offset} exceeds transcript size {size}"
                )
            with path.open("rb") as handle:
                handle.seek(offset)
                data = handle.read()
        except Exception as exc:
            return [], [jsonl_error(exc, "conversation.messages.after_compact", path=path)]
        rows: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for line in data.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            row, error = json_row(
                line,
                context="conversation.messages.after_compact",
                path=path,
                line_number=0,
            )
            if error is not None:
                errors.append(error)
            elif row is not None:
                rows.append(row)
        entries, parse_errors = _message_entries(rows)
        return [entry for entry in entries if not is_display_checkpoint(entry)], [
            *errors,
            *parse_errors,
        ]

    # LLM: Compact与增量读取共用message_cursor定位首条精确ID；缓存是可丢弃提示，替换/截断/改写退回原完整扫描错误合同。
    # 函数用途: 扫描精确消息之后的字节位置，供 Compact 和增量读取沿原文件续读。
    def byte_offset_after(self, thread_id: str, message_id: str) -> int:
        """Return the byte position immediately after a message in the raw ledger."""
        path = self.storage.message_path(thread_id)
        return locate_message_cursor(path, message_id).end


def _bounded_message_entry(reader, target, budget):
    """原exact读口的预算分支；优先缓存原地址，不为一次scope查询重建全文件位置表。"""
    from .message_scan import MessageReadDeferred, _message_from_line
    from .message_selection import cached_message_address
    path = reader.path
    address = cached_message_address(path, target)
    if address is not None:
        if address.length > budget.max_bytes - budget.size:
            raise MessageReadDeferred('message row exceeds read budget')
        reader.seek(reader.base + address.offset)
        raw = reader.read(address.length)
        if hashlib.sha256(raw).digest() != address.digest:
            raise DataCorruptionError('canonical message changed at cached address')
        row = _message_from_line(raw, path.stem)
        if row.message_id != target:
            raise DataCorruptionError('canonical message id differs from cached locator')
        return row, []
    # 没有可信地址时仅在剩余预算内读热段；大源回partial，由显式原单条读口另行处理。
    size = os.fstat(reader.hot.fileno()).st_size
    if size > budget.max_bytes - budget.size:
        raise MessageReadDeferred('message locator unavailable within read budget')
    reader.hot.seek(0)
    while True:
        remaining = budget.max_bytes - budget.size
        if remaining <= 0:
            raise MessageReadDeferred('message source read budget exhausted')
        raw = reader.hot.readline(remaining)
        budget.charge(size=len(raw))
        if not raw:
            return None, []
        if not raw.endswith(b'\n'):
            raise MessageReadDeferred('message row incomplete within read budget')
        if not raw.strip():
            continue
        row = _message_from_line(raw, path.stem)
        if row.message_id == target:
            return row, []
