"""会话账本、不可变索引与 Compact 证据段的持久化读写。"""
from __future__ import annotations

import base64
import ctypes
import errno
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import stat
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, ExitStack, closing, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from itertools import islice
from pathlib import Path
from typing import Any

from ..common import nofollow_fs as fs
from ..common.json_io import (
    _flock_descriptor,
    jsonl_lines,
    read_jsonl_text_lines,
    read_private_text,
)
from ..common.settled_files import settled_answer
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.readonly_sqlite import _regular_identity, _verify_sidefiles
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_pool import SQLITE_READ_CAPACITY_REASONS, open_budgeted_sqlite
from ..io.sqlite_scope import ensure_private_sqlite_beneath
from ..local_storage.cold_segment_engine import (
    IdleStorageScan,
    scan_segments,
    scan_tree_step,
    segment_name,
    sha256_hex,
    unlink_permission,
    write_chunks_atomic_beneath,
    write_frame_chunks,
)
from ..runtime_errors import DataCorruptionError, runtime_error_report
from ..user_space.directory_paging import directory_page
from .compact_evidence_segments import (
    DEFAULT_MAX_BYTES,
    INDEX_SCHEMA,
    OBJECT_SCHEMA,
    PROOF_KEYS,
    PROOF_NAME,
    PROOF_SCHEMA,
    SCHEMA_READY,
    seal_coverage_proof,
    segment_frame,
)
from .immutable_node_store import ImmutableNodeStore, node_children
from .transcript_generation import own_lineage, own_transaction

_UTIME_NOFOLLOW_BY_DIR_FD = os.utime in os.supports_dir_fd and os.utime in os.supports_follow_symlinks


# LLM: 会话 JSONL 读取同时返回成功行和损坏事实；调用方不能把 load_errors 当成空账本。
# 类用途: 将账本数据与带路径、行号的读取错误一起交给领域存储。
@dataclass(frozen=True)
class JsonlReadReport:
    rows: list[dict[str, Any]]
    load_errors: list[dict[str, Any]]


# LLM: 仅按物理 LF 读取 canonical JSONL；不修复、不丢弃损坏事实，修改须联测用量与 transcript。
# 函数用途: 读取完整会话账本，返回可解析记录及逐行错误，不写文件。
def read_jsonl_report(path: Path, *, context: str) -> JsonlReadReport:
    # 记录边界只能是物理 LF：splitlines() 会在 U+0085/U+2028/U+2029 等合法 JSON 字符串字符处
    # 切开一条完整记录，制造假 JSON 错误并把可读账本判成损坏（真实事故见 jsonl_lines 注释）。
    try:
        lines = read_jsonl_text_lines(path)
    except OSError as exc:
        return JsonlReadReport([], [jsonl_error(exc, context, path=path)])
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        row, error = json_row(line, context=context, path=path, line_number=line_number)
        if error is not None:
            errors.append(error)
            continue
        if row is not None:
            rows.append(row)
    return JsonlReadReport(rows, errors)


# 读取 JSONL 尾部每块 64 KiB：控制读尾的 IO 粒度。
_TAIL_BLOCK_BYTES = 64 * 1024


# LLM: 尾读只按字节定位边界；上层负责舍弃不完整首行并解释 JSON，不改变文件。
# 函数用途: 分块从文件末尾读取足够行，避免分页时加载整个账本。
def _read_tail_bytes(path: Path, limit: int) -> tuple[bytes, int]:
    """按 64KB 块从文件尾部倒读，直到覆盖 limit+1 个换行或到达文件头。"""
    with path.open("rb") as handle:
        handle.seek(0, 2)
        pos = handle.tell()
        block = _TAIL_BLOCK_BYTES
        data = b""
        while pos > 0 and data.count(b"\n") <= limit:
            step = min(block, pos)
            pos -= step
            handle.seek(pos)
            data = handle.read(step) + data
    return data, pos


# LLM: 与 read_jsonl_tail_report 同窗：同样按 64KiB 块从文件尾对齐倒读，同样在"已读换行数超过 limit 或到文件头"时停，
# 窗口首个可能不完整的行同样丢弃（到文件头时保留）；只按 LF 字节切行，逐行 UTF-8 replace 解码并去掉一个行尾 CR，空白行不计。
# 修改须与 read_jsonl_tail_report 的等价测试同步；read_jsonl_tail_report 本身不经此实现，child/后台路径不受影响。
# 函数用途: 从新到旧逐行产出尾部最多 limit 条非空记录，内存只占一个块加一行，不物化整个尾部；凑够即停止读块。
def iter_jsonl_tail_lines(path: Path, *, limit: int) -> Iterator[str]:
    if limit <= 0:
        raise ValueError("tail line iteration needs a positive limit")
    texts = (_tail_line_text(raw) for raw in _tail_raw_lines(path, limit))
    return islice((text for text in texts if text.strip()), limit)


# LLM: 窗口规则的唯一实现：读块条件与原 _read_tail_bytes 相同；关窗时首段只在到达文件头时才是完整行。
# 函数用途: 从新到旧产出窗口内的完整原始行（含空行），由上层过滤与截断。
def _tail_raw_lines(path: Path, limit: int) -> Iterator[bytes]:
    with path.open("rb") as handle:
        position = handle.seek(0, 2)
        newlines = 0
        carry: deque[bytes] = deque()
        while position > 0 and newlines <= limit:
            step = min(_TAIL_BLOCK_BYTES, position)
            position -= step
            handle.seek(position)
            block = handle.read(step)
            newlines += block.count(b"\n")
            yield from _split_tail_block(block, carry)
        if position == 0 and carry:
            yield b"".join(carry)


# LLM: carry 按文件顺序保存较新块里尚未遇到行首的片段；块内第一条（最新）完整行接上它，之后清空，块首残段成为新的 carry。
# 函数用途: 从新到旧切出一个块里的完整行，跨块的行在找到其行首时一次拼接。
def _split_tail_block(block: bytes, carry: deque[bytes]) -> Iterator[bytes]:
    end = len(block)
    index = block.rfind(b"\n", 0, end)
    while index >= 0:
        yield block[index + 1:end] + b"".join(carry)
        carry.clear()
        end = index
        index = block.rfind(b"\n", 0, end)
    carry.appendleft(block[:end])


# LLM: 与整块解码后按 LF 切分等价：LF 不会出现在 UTF-8 多字节序列中，坏字节同样以 replace 处理；只去一个行尾 CR。
# 函数用途: 把倒读得到的一行原始字节变成记录文本。
def _tail_line_text(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace")
    return text[:-1] if text.endswith("\r") else text


# LLM: 有界读取保持与全量读取相同的坏行和 Unicode 规则；limit 非正时读取全量，不修改账本。
# 函数用途: 给 transcript 和消息窗口提供末尾记录及读取错误。
def read_jsonl_tail_report(path: Path, *, context: str, limit: int) -> JsonlReadReport:
    """从文件尾部按块倒读最后 limit 条记录，避免大账本全量加载。

    跨块边界可能截断的首行会被丢弃（它属于更早的记录）；limit<=0 退回全量读取。"""
    if limit <= 0:
        return read_jsonl_report(path, context=context)
    try:
        data, pos = _read_tail_bytes(path, limit)
    except OSError as exc:
        return JsonlReadReport([], [jsonl_error(exc, context, path=path)])
    # 尾部倒读同样只按 LF 切记录；跨块截断的首行仍按下面的既有规则丢弃。
    lines = list(jsonl_lines(data.decode("utf-8", errors="replace")))
    if pos > 0 and lines:
        lines = lines[1:]
    selected = [line for line in lines if line.strip()][-limit:]
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line in selected:
        row, error = json_row(line, context=context, path=path, line_number=0)
        if error is not None:
            errors.append(error)
            continue
        if row is not None:
            rows.append(row)
    return JsonlReadReport(rows, errors)


# LLM: 显式时间原样归一，否则读取墙钟；不作为 Goal 单调计时或运行身份的替代。
# 函数用途: 为会话持久记录生成时间戳，允许调用方提供确定性时间。
def now(value: float | None = None) -> float:
    return float(time.time() if value is None else value)


# LLM: 保持既有会话文件名映射，不能随组件拆分改变持久路径；调用方仍须验证身份。
# 函数用途: 将显式标识转换成原账本采用的文件名片段。
def safe_file_stem(value: str) -> str:
    text = str(value or "").strip()
    return "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in text) or "unknown"


# LLM: 单行必须是 JSON 对象；语法错误与非对象都返回结构化错误，不把它们当作空记录。
# 函数用途: 解析一行会话账本并保留出错路径与行号。
def json_row(
    line: str,
    *,
    context: str,
    path: Path,
    line_number: int,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        row = json.loads(line)
    except json.JSONDecodeError as exc:
        return None, jsonl_error(exc, context, path=path, line_number=line_number)
    if not isinstance(row, dict):
        return None, jsonl_error(
            ValueError(f"JSONL row is {type(row).__name__}, expected object"),
            context,
            path=path,
            line_number=line_number,
        )
    return row, None


# LLM: 复用运行时错误分类并附加 canonical 路径和可用行号；不读取或修改原文件。
# 函数用途: 给领域存储生成可追踪的 JSONL 损坏报告。
def jsonl_error(
    exc: BaseException,
    context: str,
    *,
    path: Path,
    line_number: int | None = None,
) -> dict[str, Any]:
    report = runtime_error_report(exc, context=context)
    report["path"] = str(path)
    if line_number is not None:
        report["line_number"] = line_number
    return report


LEDGER_ARCHIVE_DIR = ".ledger_archive"


class LedgerArchiveConflict(DataCorruptionError):
    def __init__(self, source: Path, cause: OSError):
        self.count = 1
        self.reason = type(cause).__name__
        super().__init__(f"ledger_archive_conflict type={self.reason} count={self.count}: {source}")


def publish_ledger_copy(dest: Path, body: bytes) -> None:
    """先落稳再无覆盖地发表；已有不同内容时让调用方保留两份。"""
    from ..user_space import kept_files

    fs.ensure_private_dir(dest.parent)
    temp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex}.tmp")
    try:
        fs.write_bytes_atomic_beneath(dest.parent, (temp.name,), body)
        try:
            fs.publish_exclusive(temp, dest)
        except FileExistsError:
            if os.name == "nt":
                # 既有严格账本读取器也支持没有目录描述符的平台。
                from .observation_index import _reader

                existing = _reader(dest)
            else:
                existing = os.fdopen(fs.open_readonly_file_beneath(dest.parent, (dest.name,)), "rb")
            with existing as handle:
                if handle.read() != body:
                    raise
                os.fsync(handle.fileno())
        kept_files._sync_parent_dir(dest.parent)
    finally:
        temp.unlink(missing_ok=True)


# LLM: 调用方先确认可归档；锁迁移失败回滚数据文件，回滚失败保留两个errno与路径供人工恢复。
# 函数用途: 将已确认可归档的单个账本文件及锁移入归档目录，返回是否成功。
def archive_ledger_file(src: Path, archive_dir: Path) -> bool:
    """把单个账本文件(及其 .lock)移入归档目录;文件已被并发清走则视为成功(幂等)。"""
    from ..user_space import kept_files

    if kept_files.active_ref(src) is not None:
        with kept_files.locked_path_scope(src):
            try:
                raw = kept_files.read(src)
            except FileNotFoundError:  # absent: this record was already archived
                return True
            try:
                publish_ledger_copy(archive_dir / src.name, raw)
                kept_files.remove(src)
            except (FileExistsError, BlockingIOError) as exc:
                raise LedgerArchiveConflict(src, exc) from exc
        return True
    try:
        archive_dir.mkdir(parents=True, exist_ok=True)
        src.rename(archive_dir / src.name)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    lock = Path(f"{src}.lock")
    try:
        lock.rename(archive_dir / lock.name)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger = logging.getLogger(__name__)
        try:
            (archive_dir / src.name).rename(src)
        except OSError as rollback_exc:
            logger.error(
                "LEDGER_ARCHIVE_LOCK_MOVE_FAILED rolled_back=False errno=%s rollback_errno=%s source=%s archived=%s",
                errno.errorcode.get(exc.errno, str(exc.errno)),
                errno.errorcode.get(rollback_exc.errno, str(rollback_exc.errno)), src, archive_dir / src.name,
            )
        else:
            logger.warning(
                "LEDGER_ARCHIVE_LOCK_MOVE_FAILED rolled_back=True errno=%s source=%s archived=%s",
                errno.errorcode.get(exc.errno, str(exc.errno)), src, archive_dir / src.name,
            )
        return False
    return True


def kept_read_active(path: Path) -> bool:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_path

    resolved = resolve_kept_path(path)
    if resolved is None:
        return False
    if (
        f"{resolved.family.scope}:{resolved.root}:{resolved.family.name}" not in kept_files._ENABLED_FAMILIES
        and f"{resolved.family.scope}:{resolved.root}" not in kept_files._ENABLED_ROOTS
        and not os.path.isdir(resolved.root)
    ):
        return False
    return kept_files.active_ref(path) is not None


def kept_dir_read_active(directory: Path) -> bool:
    from ..user_space import kept_files
    from ..user_space.kept_file_families import resolve_kept_dir_ref

    resolved = resolve_kept_dir_ref(directory)
    if resolved is None:
        return False
    if (
        f"{resolved.family.scope}:{resolved.root}:{resolved.family.name}" not in kept_files._ENABLED_FAMILIES
        and f"{resolved.family.scope}:{resolved.root}" not in kept_files._ENABLED_ROOTS
        and not os.path.isdir(resolved.root)
    ):
        return False
    return kept_files.active_dir(directory) is not None


# LLM: 原 JSON 对象读取与坏账报告统一入口，缺失文件仍为空，损坏不能被当作不存在。
# 函数用途: 只读线程或目标 JSON，返回原上下文和路径错误，不初始化目录。
def read_json_object_report(
    path: Path, *, context: str
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from ..user_space import kept_files

    try:
        raw_text = (
            kept_files.read(path).decode("utf-8")
            if kept_read_active(path)
            else read_private_text(path)
        )
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise DataCorruptionError(f"{path.name} is {type(payload).__name__}, expected object")
        return payload, None
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        from ..settings.thread_setting_write import raise_if_transient_setting_read

        raise_if_transient_setting_read(exc)
        report = runtime_error_report(exc, context=context)
        report["path"] = str(path)
        return {}, report
    except Exception as exc:
        report = runtime_error_report(exc, context=context)
        report["path"] = str(path)
        return {}, report


# LLM: 沿用唤醒和插话索引清理的尽力删除语义，只忽略 OSError；不用于判断业务完成或成功投递。
# 函数用途: 删除已经交接的队列文件或过期索引，保留调用方原先的失败处理边界。
def unlink_quietly(path: Path) -> None:
    from ..user_space import kept_files

    if kept_files.active_ref(path) is not None:
        kept_files.remove(path, missing_ok=True)
        return
    try:
        path.unlink()
    except OSError:  # absent: queue or index cleanup ignores already-missing file
        pass


# LLM: 只刷新已验证相同字节的单链接对象；父链不跟随链接，消失时沿原原子写者恢复完整字节。
# 函数用途: 让重新采用的不可变节点、载荷及检查点副本获得新的清扫宽限期。
def _touch_node(root, parts, raw):


    fs._validate_relative_parts(parts)
    try:
        if fs._supports_dir_fd() and _UTIME_NOFOLLOW_BY_DIR_FD:
            parent = fs.open_directory_beneath(root, parts[:-1])
            try:
                info = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise fs.NoFollowPathError('reused immutable object is not regular single-link')
                os.utime(parts[-1], dir_fd=parent, follow_symlinks=False)
            finally:
                os.close(parent)
        else:
            path = fs._portable_path(root, parts, create=False)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise fs.NoFollowPathError('reused immutable object is not regular single-link')
            os.utime(path)
    except FileNotFoundError:
        fs.write_bytes_atomic_beneath(root, parts, raw)


# owner 月段流名：已结算的 compact 冷副本与轮转代段（compact_pack 写入；读者经 read_packed_compact 读回原字节）。
COMPACT_PACK_STREAM = 'compact'
_COMPACT_PACK_LEAF = re.compile(r'[0-9a-f]{64}\.checkpoint\.json|gen-[0-9]+-[0-9]+-[0-9a-f]{16}\.jsonl')
_COMPACT_PACK_REVISION = re.compile(r'v1:([0-9a-f]{64}):([0-7]{1,6}):([0-9]{1,20})')
_COMPACT_PACK_LOOKUP = """
    SELECT l.revision,l.offset,l.length,l.hash,c.bucket,c.part,c.first_day,c.format,c.committed_end
    FROM segment_lookup l JOIN segment_catalog c ON c.segment=l.segment AND c.stream=l.kind AND c.scope=l.scope
    WHERE l.scope=? AND l.kind=? AND l.id=? AND c.state IN ('open','writing','closed')
    ORDER BY l.packed_at DESC, l.revision DESC LIMIT 1
"""


def compact_pack_key(parts) -> str:
    """已结算散叶的键：compact 根下相对路径 archive/<线程>/<副本或代段名>；其它路径一律不是打包键。"""
    if (len(parts) != 3 or parts[0] != 'archive' or not parts[1] or parts[1] in ('.', '..')
            or '/' in parts[1] or not _COMPACT_PACK_LEAF.fullmatch(parts[2])):
        raise OSError('compact pack key is not a settled archive leaf')
    return '/'.join(parts)


def compact_pack_revision(revision: str):
    """修订 v1:<原字节 sha256>:<八进制权限>:<mtime_ns>，导回据此还原散叶。"""
    match = _COMPACT_PACK_REVISION.fullmatch(revision)
    if match is None:
        raise OSError('compact pack revision is invalid')
    return match.group(1), int(match.group(2), 8), int(match.group(3))


def compact_owner_scope(owner_home) -> str:
    """规范 owner 编号，不随运行库或目录 inode 变化。"""
    parts = Path(owner_home).parts
    if parts[-3:-1] == ('owners', 'local'):
        return 'local/' + parts[-1]
    if parts[-5:-3] == ('owners', 'providers') and parts[-2] in ('users', 'groups'):
        return '/'.join(parts[-4:])
    raise OSError('compact pack owner home is not canonical')


def compact_pack_scope(owner_home, thread_id: str) -> str:
    """分片定位的 scope：owner 编号加线程；线程被清除时按 scope 整片删除，不留在别的线程的分片里。"""
    if not thread_id or thread_id in ('.', '..') or '/' in thread_id or '#' in thread_id:
        raise OSError('compact pack thread is invalid')
    return compact_owner_scope(owner_home) + '#' + thread_id


# LLM: 只读快照内按键取最近发表的修订；帧按原编码（stream_frames.decode_frame）逐项核对后才交出原字节。
# 函数用途: CP-J0 打包侧读取；从未打包或非规范 owner 根返回 None，坏库、坏片或坏帧报 OSError，不降级为缺失。
def read_packed_compact(compact_root, parts, *, max_bytes=None):
    from ..user_space import segment_reader

    root = Path(compact_root)
    try:
        key = compact_pack_key(tuple(parts))
        scope = compact_pack_scope(root.parent, parts[1])
    except OSError:  # absent: 上面只校验键和路径布局；此输入没有规范归档键，尚未访问磁盘。
        return None
    if root.name != 'compact' or not os.path.lexists(root.parent / 'segments' / COMPACT_PACK_STREAM):
        return None
    for attempt in range(2):
        try:
            with segment_reader(root.parent) as db:
                if db is None:
                    raise OSError('conversation compact packed stock lacks a verified catalog')
                row = db.execute(_COMPACT_PACK_LOOKUP, (scope, COMPACT_PACK_STREAM, key)).fetchone()
                return _read_compact_frame(root, scope, key, row, max_bytes)
        except BlockingIOError:
            if attempt:
                raise
        except (sqlite3.Error, ValueError, RuntimeError) as exc:
            raise OSError('conversation compact packed copy index is unreadable') from exc


def _read_compact_frame(root, scope, key, row, max_bytes):
    if row is None:
        return None
    revision, offset, length, frame_hash, bucket, part, first_day, fmt, end = row
    if (fmt != 'jsonl' or not all(type(n) is int for n in (offset, length, end, part))
            or not 0 <= offset < offset + length <= end):
        raise OSError('conversation compact packed copy location is invalid')
    name = segment_name(bucket, '.jsonl', token=f'part-{part:06d}-from-{first_day}')
    fd = fs.open_readonly_file_beneath(root.parent, ('segments', COMPACT_PACK_STREAM, name))
    try:
        frame = os.pread(fd, length, offset)
    finally:
        os.close(fd)
    try:
        if len(frame) != length or sha256_hex(frame) != frame_hash:
            raise ValueError('frame digest')
        body = json.loads(frame)
        if (body['version'], body['scope'], body['stream'], body['key'], body['revision']) != (
                1, scope, COMPACT_PACK_STREAM, key, revision):
            raise ValueError('frame identity')
        payload = base64.b64decode(body['payload'], validate=True)
    except (ValueError, KeyError, TypeError) as exc:
        raise OSError('conversation compact packed frame mismatches its index') from exc
    if (sha256_hex(payload) != body.get('digest') or compact_pack_revision(revision)[0] != body.get('digest')
            or (max_bytes is not None and len(payload) > max_bytes)):
        raise OSError('conversation compact packed copy digest or size mismatches')
    return payload


def read_compact_artifact(compact_root, parts, *, max_bytes=None):
    """CP-J0 读取合同：散叶在则读散叶，否则读打包副本；两者都无返回 None。字节与原散叶相同。"""
    raw = fs.read_bytes_beneath(compact_root, tuple(parts), max_bytes=max_bytes)
    return raw if raw is not None else read_packed_compact(compact_root, parts, max_bytes=max_bytes)


# LLM: 只区分已确认缺失的节点；不将digest、长度、形状或危险路径错误重新归类为空索引。
# 类用途: 让有限恢复入口辨识数据丢失，其余OSError调用者仍按原错误处理。
class ImmutableIndexNodeMissing(FileNotFoundError):
    reason = "immutable_index_corrupt"


def _invalid_immutable_index(message):
    # 保留现有 OSError 对外类型，给调用方区分已核实的损坏及底层存储 I/O 异常。
    error = OSError(message)
    error.reason = "immutable_index_corrupt"
    return error


def immutable_node_path(directory: Path, ref_name: str) -> Path:
    """将已验证的不可变引用名映射到哈希前缀目录，引用本身保持原样。"""
    return directory / ref_name[:2] / ref_name


# LLM: 内容寻址索引只存储调用领域给出的不可变投影，根引用必须由原CAS封印；不创建业务提交权威。
# 类用途: 为有界热清单提供共享历史节点的固定深度键索引。
class ImmutableJsonIndex:
    # LLM: 固定根和命名空间由领域代码提供，不能把任意输入路径解释成授权。
    # 函数用途: 绑定不可变节点的所有者目录。
    def __init__(self, root: Path, parts: tuple[str, ...], *, ordered: bool = False, durable_nodes: bool = False):
        self.root, self.parts, self.ordered = root, parts, ordered
        self.durable_nodes = durable_nodes

    @contextmanager
    def write_batch(self):
        """同一逻辑根构造只提交一次；嵌套访问不能提前提交外层事务。"""
        if self.durable_nodes:

            with ImmutableNodeStore(self.root, self.parts).batch():
                yield
        else:
            yield

    # LLM: SHA256路由固定64层，每叶最多8个键；有序索引的键必须已是64位十六进制字串。
    # 函数用途: 生成固定宽度路由，避免索引深度随历史代次无界增长。
    def _route(self, key):
        if not isinstance(key, str):
            raise ValueError('immutable index requires a string key')
        if self.ordered:
            if len(key) != 64 or any(ch not in '0123456789abcdef' for ch in key):
                raise ValueError('ordered index requires a 64 digit hexadecimal key')
            return key
        return hashlib.sha256(key.encode('utf-8', 'surrogatepass')).hexdigest()

    # LLM: 最大代次只来自节点原值或已封印子引用；空值不参与范围最大值选择。
    # 函数用途: 汇总时间子树的最高代次，不枚举子树历史。
    @staticmethod
    def _maximum(values):
        candidates = [value for value in values if isinstance(value, dict) and type(value.get('generation')) is int]
        return max(candidates, key=lambda value: value['generation'], default=None)

    # LLM: 根及子引用原封印不变；缺字节用专用FileNotFoundError区分，路径、长度及hash错误仍拒绝。
    # 函数用途: 从私有no-follow目录读取一个有界不可变节点。
    def _load(self, reference, *, read_budget=None):
        from ..common.nofollow_fs import read_bytes_beneath

        if type(reference) is not dict or set(reference) != {'ref', 'maximum'}:
            raise _invalid_immutable_index('immutable index root is invalid')
        ref = reference['ref']
        if type(ref) is not dict or set(ref) != {'sha256', 'byte_length', 'ref'}:
            raise _invalid_immutable_index('immutable index reference is invalid')
        digest, size = ref['sha256'], ref['byte_length']
        if (type(digest) is not str or len(digest) != 64 or any(ch not in '0123456789abcdef' for ch in digest)
                or type(size) is not int or not 0 < size <= 1024 * 1024 or ref['ref'] != f'{digest}.json'):
            raise _invalid_immutable_index('immutable index reference is invalid')

        if read_budget is not None:
            from .message_scan import MessageReadDeferred
            if size > read_budget.max_bytes - read_budget.size:
                raise MessageReadDeferred('message index read budget exhausted')
            read_budget.charge(size=size)
        name = ref['ref']
        nodes = ImmutableNodeStore(self.root, self.parts)
        raw = nodes.read(name) if read_budget is None else nodes.read(name, max_bytes=size)
        if raw is None:
            if read_budget is not None:
                if read_budget.exhausted():
                    raise MessageReadDeferred('message index sentinel exceeds read budget')
                read_budget.charge(size=1)
            shard = immutable_node_path(Path(*self.parts), name).parts
            raw = read_bytes_beneath(self.root, shard, max_bytes=size)
            if raw is None:
                raw = read_bytes_beneath(self.root, (*self.parts, name), max_bytes=size)
                if raw is None:
                    # 旧叶可以在两次探测之间改名，此时只复查目标分片一次。
                    raw = read_bytes_beneath(self.root, shard, max_bytes=size)
        if raw is None:
            # 保留准确缺失节点，调用方才能定位坏引用；不得把缺源降级为空索引。
            raise ImmutableIndexNodeMissing(
                errno.ENOENT, 'immutable index node is missing',
                str(self.root.joinpath(*self.parts, name)),
            )
        if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
            raise _invalid_immutable_index('immutable index node digest or length mismatches')
        try:
            node = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise _invalid_immutable_index('immutable index node is unreadable') from exc
        if (type(node) is not dict or set(node) not in ({'entries'}, {'children'})
                or type(next(iter(node.values()))) is not dict):
            raise _invalid_immutable_index('immutable index node shape is invalid')
        if ('entries' in node and len(node['entries']) > 8) or ('children' in node and (
            len(node['children']) > 16 or any(key not in '0123456789abcdef' or len(key) != 1 for key in node['children'])
        )):
            raise _invalid_immutable_index('immutable index node exceeds its fanout')
        return node

    # LLM: 节点出生即0600，逐段no-follow且先刷盘再返回；相同字节复用时刷新引用寿命，不覆盖损坏对象。
    # 函数用途: 保存一个不可变小节点并携带有序范围查询需要的子树最大代次。
    def _save(self, node):
        from ..common.nofollow_fs import read_bytes_beneath, write_bytes_atomic_beneath

        raw = (json.dumps(node, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
        if len(raw) > 1024 * 1024:
            raise ValueError('immutable index node exceeds byte budget')
        digest = hashlib.sha256(raw).hexdigest()
        parts = (*self.parts, f'{digest}.json')
        if self.durable_nodes:

            ImmutableNodeStore(self.root, self.parts).save(parts[-1], raw, node_children(raw))
        else:
            previous = read_bytes_beneath(self.root, parts, max_bytes=len(raw))
            if previous is not None and previous != raw:
                raise _invalid_immutable_index('immutable index node digest mismatches')
            if previous is None:
                self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
                write_bytes_atomic_beneath(self.root, parts, raw)
            else:
                _touch_node(self.root, parts, raw)
        values = node.get('entries', {}).values() if 'entries' in node else (
            child.get('maximum') for child in node['children'].values()
        )
        return {'ref': {'sha256': digest, 'byte_length': len(raw), 'ref': parts[-1]},
                'maximum': self._maximum(values)}

    # LLM: 更新只复制命中路径，其它子树保留原引用；分裂有固定扇出，64层碰撞拒绝而非无限递归。
    # 函数用途: 向不可变树插入一个键值，返回新根，旧根永远不变。
    def _put(self, reference, key, value, route, depth):
        node = self._load(reference) if reference is not None else {'entries': {}}
        if 'entries' in node:
            entries = {**node['entries'], key: value}
            if len(entries) <= 8:
                return self._save({'entries': entries})
            if depth >= 64:
                raise OSError('immutable index hash collision budget exceeded')
            children = {}
            for item, item_value in entries.items():
                item_route = self._route(item)
                digit = item_route[depth]
                children[digit] = self._put(children.get(digit), item, item_value, item_route, depth + 1)
        else:
            if depth >= 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            children = dict(node['children'])
            digit = route[depth]
            children[digit] = self._put(children.get(digit), key, value, route, depth + 1)
        return self._save({'children': children})

    # LLM: 根是纯结果，调用方必须等原业务CAS确认后才可采用；写孤儿节点不产生业务提交。
    # 函数用途: 添加或替换一个准确键并返回新根引用。
    def put(self, reference, key: str, value):
        return self._put(reference, key, value, self._route(key), 0)

    # LLM: 树形只由键集合决定（叶超8键才分裂且永不合并），整批合并与逐键get/put得到同一根；
    #   只保存最终节点，不为每个键复制整条路径。已有键与批内重复键保留首值，不覆盖原地址。
    # 函数用途: 一次插入一批尚不存在的键并返回新根引用。
    def put_absent(self, reference, items):
        batch = {}
        for key, value in items:
            if key not in batch:
                batch[key] = (value, self._route(key))
        return self._merge(reference, batch, 0) if batch else reference

    # LLM: 只复制本批命中的路径；叶分裂与深度上限沿原_put规则，未变子树保留原引用。
    # 函数用途: 将已路由的一批键并入一个子树。
    def _merge(self, reference, batch, depth):
        node = self._load(reference) if reference is not None else {'entries': {}}
        if 'entries' in node:
            entries = dict(node['entries'])
            for key, (value, _route) in batch.items():
                entries.setdefault(key, value)
            if reference is not None and len(entries) == len(node['entries']):
                return reference
            if len(entries) <= 8:
                return self._save({'entries': entries})
            if depth >= 64:
                raise OSError('immutable index hash collision budget exceeded')
            groups, children = {}, {}
            for key, value in entries.items():
                route = batch[key][1] if key in batch else self._route(key)
                groups.setdefault(route[depth], {})[key] = (value, route)
        else:
            if depth >= 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            groups, children = {}, dict(node['children'])
            for key, item in batch.items():
                groups.setdefault(item[1][depth], {})[key] = item
        for digit, group in groups.items():
            children[digit] = self._merge(children.get(digit), group, depth + 1)
        if 'children' in node and children == node['children']:
            return reference
        return self._save({'children': children})

    # LLM: 每次至多访问64个分支加一叶，缺键返回None；坏节点不能当作缺键。
    # 函数用途: 不枚举历史地查询一个准确键。
    def get(self, reference, key: str, *, read_budget=None):
        route = self._route(key)
        for depth in range(65):
            if reference is None:
                return None
            node = self._load(reference) if read_budget is None else self._load(reference, read_budget=read_budget)
            if 'entries' in node:
                return node['entries'].get(key)
            if depth == 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            reference = node['children'].get(route[depth])
        return None

    def get_many(self, reference, keys, *, check_cancelled=None):
        """按共享前缀批量点查，只读取请求键经过的分支。"""
        routes = {key: self._route(key) for key in dict.fromkeys(keys)}
        values = dict.fromkeys(routes)

        def visit(current, group, depth):
            if current is None:
                return
            if check_cancelled is not None:
                check_cancelled()
            node = self._load(current)
            if "entries" in node:
                for key in group:
                    values[key] = node["entries"].get(key)
                return
            if depth == 64:
                raise _invalid_immutable_index("immutable index depth exceeds hash width")
            branches = {}
            for key in group:
                branches.setdefault(routes[key][depth], []).append(key)
            for digit, matching in branches.items():
                visit(node["children"].get(digit), matching, depth + 1)

        if routes:
            visit(reference, routes, 0)
        return values

    # LLM: 显式全量遍历按实际历史量收费，不用于热摘要恢复或每轮选源；堆栈始终受64层限制。
    # 函数用途: 逐节点产出全部键值，供显式核验与旧库一次性迁移。
    def items(self, reference):
        pending = [(reference, 0)]
        while pending:
            current, depth = pending.pop()
            if current is None:
                continue
            if depth > 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            node = self._load(current)
            if 'entries' in node:
                yield from node['entries'].items()
            else:
                pending.extend((child, depth + 1) for child in node['children'].values())

    # LLM: 小于边界的整个子树直接用父节点封印的最大值，只有相等分支继续下钻；不假设时钟单调。
    # 函数用途: 在有序索引里求不晚于边界的最高代次，最多64层且每层最多16项。
    def range_max(self, reference, boundary: str):
        if not self.ordered:
            raise ValueError('range query requires an ordered index')
        self._route(boundary)
        candidates = []
        for depth in range(65):
            if reference is None:
                break
            node = self._load(reference)
            if 'entries' in node:
                candidates.extend(value for key, value in node['entries'].items() if key <= boundary)
                break
            if depth == 64:
                raise _invalid_immutable_index('immutable index depth exceeds hash width')
            candidates.extend(child['maximum'] for digit, child in node['children'].items() if digit < boundary[depth])
            reference = node['children'].get(boundary[depth])
        return self._maximum(candidates)


# Compact 证据段与 HAMT 节点共用存储层，寻址索引与证据段原子提交。
_SLICE_END = ContextVar('compact_evidence_slice_end', default=None)
# 本线程已打开、正在合并登记的 owner 索引写事务：(根, 线程, 连接)；新线程会继承上下文，所以核对线程。
_OPEN_WRITE = ContextVar('compact_evidence_open_write', default=None)
# 单条 Compact 证据原始记录可读取的字节上限。
_MAX_RECORD_BYTES = 64 * 1024 * 1024
_INDEX = 'index.sqlite3'
_SPANS = 'large-record-manifests.sqlite3'
_GROUP = re.compile(r'(?:day|week)-[0-9-]{10}-[0-9a-f]{32}\.parts')
_VOLUME = re.compile(r'(?:day|week)-\d{4}-\d{2}-\d{2}-\d+\.cepack')
_NODE = re.compile(r'[a-f0-9]{64}\.json')
_ERRORS = (OSError, sqlite3.Error, ValueError, RecursionError)


def segment_policy(agent):
    config = getattr(agent, 'config', None)
    return (getattr(config, 'cold_segment_period', None) or 'day',
            getattr(config, 'cold_segment_max_bytes', 0) or DEFAULT_MAX_BYTES)


def remember_checkpoint_policy(root, tid, period, max_bytes):
    scope = '/'.join(('evidence', tid, 'indexes'))
    value = json.dumps([period, max_bytes])
    with _database(root, write=True) as db:
        db.execute("INSERT INTO graph_state VALUES(?,'checkpoint_pack_policy',?) "
                   "ON CONFLICT(scope,key) DO UPDATE SET value=excluded.value WHERE value!=excluded.value", (scope, value))


def coverage_index(index):
    # 冷转与原生工具循环经同一覆盖对象消费封印；兼容调用方传来的通用 HAMT 读句柄。
    if type(index) is not ImmutableJsonIndex or len(index.parts) != 3 or index.parts[0] != 'evidence':
        return index
    period, cap = 'day', DEFAULT_MAX_BYTES
    try:
        with _database(index.root) as db:
            row = db.execute("SELECT value FROM graph_state WHERE scope=? AND key='checkpoint_pack_policy'",
                             ('/'.join(index.parts),)).fetchone()
            if row:
                period, cap = json.loads(row[0])
    except (OSError, ValueError, sqlite3.Error):
        pass  # 此布局提示只供新证明写入；旧证据的可读性仍由原引用决定。
    return CompactEvidenceIndex(index.root, index.parts, ordered=index.ordered, period=period, max_bytes=cap)


def _relative(parts):
    if (len(parts) not in (3, 4, 5) or parts[0] != 'evidence'
            or any(not isinstance(p, str) or p in ('', '.', '..') or any(c in p for c in ('/', '\\', '\x00', ':'))
                   for p in parts) or not parts[-1].endswith('.json')):
        raise ValueError('COMPACT_EVIDENCE_PATH_INVALID：请检查证据相对路径')
    if len(parts) > 3 and (parts[2] not in ('indexes', 'timeline') or not _NODE.fullmatch(parts[-1])
                           or (len(parts) == 5 and parts[3] != parts[-1][:2])):
        raise ValueError('COMPACT_EVIDENCE_NODE_PATH_INVALID：请检查节点命名空间及摘要')
    if len(parts) == 3 and parts[-1].startswith('.') and parts[-1] != PROOF_NAME:
        raise ValueError('COMPACT_EVIDENCE_UNKNOWN_METADATA：保留未识别的元数据')
    return '/'.join(parts)


def _node_body(raw):
    node = json.loads(raw)
    if (type(node) is not dict or set(node) not in ({'entries'}, {'children'})
            or type(next(iter(node.values()))) is not dict
            or len(node.get('entries', {})) > 8 or len(node.get('children', {})) > 16
            or any(len(k) != 1 or k not in '0123456789abcdef' for k in node.get('children', {}))):
        raise _invalid_immutable_index('immutable index node shape is invalid')
    for ref in node.get('children', {}).values():
        _reference(ref)
    return node


def _reference(reference):
    if type(reference) is dict and set(reference) == {'ref', 'maximum'}:
        ref = reference['ref']
        if (type(ref) is dict and set(ref) == {'sha256', 'byte_length', 'ref'}
                and type(ref['ref']) is str and _NODE.fullmatch(ref['ref'])
                and ref['sha256'] == ref['ref'][:-5] and type(ref['byte_length']) is int
                and 0 < ref['byte_length'] <= 1024 * 1024):
            return ref
    raise _invalid_immutable_index('immutable index reference is invalid')


def _validate(parts, raw):
    digest = sha256_hex(raw)
    if not 0 < len(raw) <= _MAX_RECORD_BYTES or (_NODE.fullmatch(parts[-1]) and parts[-1][:-5] != digest):
        raise ValueError('COMPACT_EVIDENCE_DIGEST_OR_SIZE：保留原文件并核实大小和摘要')
    if len(parts) > 3:
        if len(raw) > 1024 * 1024:
            raise ValueError('COMPACT_EVIDENCE_NODE_SIZE：节点超出读取上限')
        _node_body(raw)
    else:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError('COMPACT_EVIDENCE_INVALID_JSON：证据正文必须是 JSON 对象')
        if parts[-1] == PROOF_NAME:
            if (set(body) != PROOF_KEYS or body['schema'] != PROOF_SCHEMA or body['thread_id'] != parts[1]
                    or body['seal'] != seal_coverage_proof({k: v for k, v in body.items() if k != 'seal'})):
                raise ValueError('COMPACT_EVIDENCE_PROOF_SEAL：保留旧证明并核实封印')
    return digest


def _db_path(root, name, *, create):
    if name not in (_INDEX, _SPANS) and not _VOLUME.fullmatch(name):
        raise ValueError('COMPACT_EVIDENCE_VOLUME_INVALID：核实索引中的段名')
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if fs._supports_dir_fd():
        os.close(fs.open_directory_beneath(root, ('segments',), create=create))
    else:
        fs._portable_directory(root, ('segments',), create=create)
    path = (root / 'segments' / name).absolute()
    _verify_sidefiles(path, transient_unlinked=True)
    identity = _regular_identity(path, require_owner=True)
    if identity is None:
        if not create:
            raise FileNotFoundError(path)
        ensure_private_sqlite_beneath(root, ('segments', name))
        identity = _regular_identity(path, require_owner=True)
        if identity is None:
            raise FileNotFoundError(path)
    return path, identity


def segment_identity(root):
    """段库现状的身份：各文件名字与 inode 的摘要，加索引所在的本进程写入链；缺目录返回 None。

    同 owner 的会话共写一个段库，但各写各名下的记录，本进程里别的会话写入不改变本会话已核验的结果，所以不看大小和时间。
    删除、替换任一文件，或索引被别的进程写入、被旧备份就地盖掉，身份都会换；刚被这样改过、还不能证明稳定时链为 None。
    """
    segments = Path(root) / 'segments'

    def look():
        with os.scandir(segments) as items:
            found = sorted((item.name, item.inode()) for item in items
                           if item.name.endswith(('.sqlite3', '.cepack', '.parts')))
        return sha256_hex(repr(found).encode())

    try:
        # 增、删、替换任何一个文件都会动这个文件夹的时间；没动过就不用再列一遍。
        found = settled_answer(f'segments {segments}', (segments,), look, first=os.stat(segments))
    except FileNotFoundError:  # absent: 这个 owner 还没有会话压缩过，没有段库可认
        return None
    return found, own_lineage(segments / _INDEX)


@contextmanager
def segment_transaction(root):
    """把本线程对同一 owner 索引的连续登记合成一次提交。

    每次提交从写日志到落盘都独占索引；一次压缩拆成十来次提交，同 owner 其它窗口的读取会在忙等里一再错过空隙。
    """
    with _database(root, write=True) as db:
        token = _OPEN_WRITE.set((Path(root), threading.get_ident(), db))
        try:
            yield
        finally:
            _OPEN_WRITE.reset(token)


@contextmanager
def _database(root, name=_INDEX, *, write=False, timeout=5.0):
    batch = _OPEN_WRITE.get()
    if write and batch is not None and batch[:2] == (Path(root), threading.get_ident()):
        yield batch[2]
        return
    path, identity = _db_path(Path(root), name, create=write)
    uri = path.as_uri() + ('?mode=rw' if write else '?mode=ro')
    deadline = _SLICE_END.get()
    if deadline is not None:
        timeout = min(timeout, max(0, deadline - time.monotonic()))

    def verify_identity():
        if _regular_identity(path, require_owner=True) != identity:
            raise OSError('COMPACT_EVIDENCE_DB_CHANGED：数据库在打开期间被更换，重新核实')

    def before_connect():
        # 准入可能等待，交给 SQLite 前重新核对侧车及原库身份。
        _verify_sidefiles(path, transient_unlinked=True)
        verify_identity()

    with closing(open_budgeted_sqlite(path, uri, uri=True, timeout=timeout, isolation_level=None,
                                     before_connect=before_connect)) as db:
        verify_identity()
        if deadline is not None and timeout:
            # 连接准入已用掉的时间不能再留给 SQLite 锁等待。
            remaining_ms = int(min(timeout, max(0, deadline - time.monotonic())) * 1000)
            db.execute(f'PRAGMA busy_timeout={remaining_ms}')
        db.execute(f'PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
        if write:
            journal = db.execute('PRAGMA journal_mode').fetchone()[0]
            if journal != 'delete' and db.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise OSError('COMPACT_EVIDENCE_JOURNAL_MODE：核实 SQLite 回滚日志模式后重试')
            db.execute('PRAGMA synchronous=FULL')
            if not db.execute('PRAGMA user_version').fetchone()[0]:
                db.execute('PRAGMA auto_vacuum=INCREMENTAL')
                db.execute('BEGIN IMMEDIATE')
                try:
                    for statement in INDEX_SCHEMA.strip().split(';'):
                        if statement.strip():
                            db.execute(statement)
                    db.execute(f'PRAGMA user_version={SCHEMA_READY}')
                    db.commit()
                except BaseException:
                    db.rollback()
                    raise
            db.execute('BEGIN IMMEDIATE')
        with own_transaction(path) if write else nullcontext():
            try:
                yield db
                if write:
                    db.commit()
            except BaseException:
                if write:
                    db.rollback()
                raise


def _attach(db, root, volume, *, create=False, read_only=False):
    opened = db.execute('PRAGMA database_list').fetchall()
    for _, alias, filename in opened:
        if alias.startswith('v') and Path(filename).name == volume:
            return alias
    path, identity = _db_path(Path(root), volume, create=create)
    alias = 'v' + str(len(opened))
    db.execute(f'ATTACH DATABASE ? AS {alias}', (path.as_uri() + ('?mode=ro' if read_only else '?mode=rw'),))
    if _regular_identity(path, require_owner=True) != identity:
        raise OSError('COMPACT_EVIDENCE_VOLUME_CHANGED：段在打开期间被更换，重新核实')
    if not read_only and db.execute(f'PRAGMA {alias}.journal_mode').fetchone()[0] not in ('delete', 'truncate', 'persist'):
        raise OSError('COMPACT_EVIDENCE_VOLUME_JOURNAL：段未启用原子多库提交所需的回滚日志')
    db.execute(f'PRAGMA {alias}.journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
    if create and not db.execute(f'PRAGMA {alias}.user_version').fetchone()[0]:
        db.execute(f'PRAGMA {alias}.page_size=4096')
        db.execute(f'PRAGMA {alias}.auto_vacuum=INCREMENTAL')
        db.execute(OBJECT_SCHEMA.format(alias=alias))
        db.execute(f'PRAGMA {alias}.user_version={SCHEMA_READY}')
    return alias


def _head(db, path):
    return db.execute('SELECT i.volume,i.sha,i.size FROM heads h JOIN items i '
                      'ON i.path=h.path AND i.sha=h.sha WHERE h.path=?', (path,)).fetchone()


def _span_info(span):
    name, count, cap = json.loads(span)
    if type(name) is not str or not _GROUP.fullmatch(name) or type(count) is not int or type(cap) is not int or min(count, cap) < 1:
        raise ValueError('COMPACT_EVIDENCE_SPAN_INVALID：检查分段描述')
    return name, count, cap


def _stage_span(root, path, sha, raw, now, period, cap):
    # 超过单个 SQLite 段容量时，原始自描述字节流跨物理段保存。就绪前中断的片有持久回收续点。
    name = segment_name(cold_segment_bucket(period, now), '.parts')
    header = segment_frame(path, sha, now, len(raw))
    total = len(header) + len(raw)
    count = (total + cap - 1) // cap
    with _database(root, write=True) as db:
        db.execute('INSERT INTO spill_cleanup VALUES(?,0,?,?)', (name, count, time.time() + 86400))
    for i in range(count):
        start, end = i * cap, min((i + 1) * cap, total)
        piece = (header[start:end], memoryview(raw)[max(0, start-len(header)):max(0, end-len(header))])
        write_chunks_atomic_beneath(root, ('segments', name, f'{i:08d}.part'), piece)
    return json.dumps([name, count, cap])


def _raw(db, table, root, path, sha, size):
    row = db.execute(f'SELECT raw,span,packed_at FROM {table} WHERE original_relpath=? AND sha256=? AND size=? '
                     'AND (length(raw)=size OR (length(raw)=0 AND span IS NOT NULL))', (path, sha, size)).fetchone()
    if row is None:
        raise OSError('COMPACT_EVIDENCE_SEGMENT_MISSING：请保留原件并核实段记录')
    raw, span, packed = row
    if span is not None:
        name, count, cap = _span_info(span)
        header = segment_frame(path, sha, packed, size)
        total = len(header) + size
        if count != (total + cap - 1) // cap:
            raise OSError('COMPACT_EVIDENCE_SPAN_COUNT：分段数量与自描述长度不符')
        data = bytearray()
        for i in range(count):
            length = min(cap, total - i * cap)
            part = fs.read_bytes_beneath(root, ('segments', name, f'{i:08d}.part'), max_bytes=length)
            if part is None or len(part) != length:
                raise OSError('COMPACT_EVIDENCE_SPAN_MISSING：保留原件并检查缺失的分段')
            data.extend(part)
        if not data.startswith(header):
            raise OSError('COMPACT_EVIDENCE_SPAN_HEADER：检查原路径、时间与完整字节长度')
        raw = bytes(memoryview(data)[len(header):])
    if sha256_hex(raw) != sha:
        raise OSError('COMPACT_EVIDENCE_SEGMENT_DAMAGED：请保留原件并从备份核实段')
    return raw


def _clean_spans(root, limit=8):
    with _database(root, write=True, timeout=0) as db:
        row = db.execute('SELECT name,next_part,total FROM spill_cleanup WHERE retry<=? ORDER BY retry LIMIT 1',
                         (time.time(),)).fetchone()
        if not row:
            return
        name, start, count = row
        if not _GROUP.fullmatch(name):
            raise ValueError('COMPACT_EVIDENCE_SPAN_PATH：保留无法验证的分段路径')
        end = min(count, start + limit)
        for i in range(start, end):
            try:
                fs.unlink_file_beneath(root, ('segments', name, f'{i:08d}.part'))
            except FileNotFoundError:
                pass
        if end == count:
            with _directory(root, ('segments',)) as parent:
                try:
                    if isinstance(parent, int):
                        os.rmdir(name, dir_fd=parent)
                    else:
                        os.rmdir(parent / name)
                except FileNotFoundError:
                    pass
            db.execute('DELETE FROM spill_cleanup WHERE name=?', (name,))
        else:
            db.execute('UPDATE spill_cleanup SET next_part=? WHERE name=?', (end, name))


def read_packed(root, parts, *, max_bytes, timeout=5.0):
    path = _relative(parts)
    try:
        with _database(root, timeout=timeout) as db:
            db.execute('BEGIN')
            head = _head(db, path)
            if head is None:
                return None
            volume, sha, size = head
            if type(size) is not int or not 0 < size <= min(max_bytes, _MAX_RECORD_BYTES) or (_NODE.fullmatch(parts[-1]) and sha != parts[-1][:-5]):
                raise ValueError('COMPACT_EVIDENCE_RECORD_SIZE_OR_SEAL：核实封印和读取上限')
            with _database(root, volume, timeout=timeout) as segment:
                return _raw(segment, 'records', root, path, sha, size)
    except FileNotFoundError:
        return None


def read_evidence(root, parts, *, max_bytes, timeout=5.0):
    try:
        raw = read_packed(root, parts, max_bytes=max_bytes, timeout=timeout)
    except _ERRORS:
        raw = fs.read_bytes_beneath(root, parts, max_bytes=max_bytes)
        if raw is None:
            raise
        return raw
    return raw if raw is not None else fs.read_bytes_beneath(root, parts, max_bytes=max_bytes)


def _drop_version(db, root, path, sha):
    row = db.execute('SELECT volume FROM items WHERE path=? AND sha=?', (path, sha)).fetchone()
    if row:
        table = _attach(db, root, row[0])
        desc = db.execute(f'SELECT span FROM {table}.records WHERE original_relpath=? AND sha256=?', (path, sha)).fetchone()
        if desc and desc[0] is not None:
            name, count, _ = _span_info(desc[0])
            db.execute('INSERT OR REPLACE INTO spill_cleanup VALUES(?,0,?,0)', (name, count))
        db.execute(f'DELETE FROM {table}.records WHERE original_relpath=? AND sha256=?', (path, sha))
        db.execute('INSERT OR IGNORE INTO vacuum_due VALUES(?,0)', (row[0],))
        db.execute('DELETE FROM items WHERE path=? AND sha=?', (path, sha))
        db.execute('DELETE FROM heads WHERE path=? AND sha=?', (path, sha))


def _write_record(db, root, record, period, max_bytes, visible, span):
    path, sha, raw, now = record.path, record.sha, record.raw, record.now
    # 证明原位展开只可覆盖发布时亲见的旧字节，定长字段也计入试写的实际 SQLite 页数。
    rollback_sha = record.previous_sha or (' ' * 64 if record.parts[-1] == PROOF_NAME else None)
    known = db.execute('SELECT volume FROM items WHERE path=? AND sha=?', (path, sha)).fetchone()
    if known:
        alias = _attach(db, root, known[0])
        if _raw(db, alias + '.records', root, path, sha, len(raw)) != raw:
            raise OSError('COMPACT_EVIDENCE_DIGEST_CONFLICT：保留原件并核实已存字节')
    elif span:
        alias = _attach(db, root, _SPANS, create=True)
        name, _, _ = _span_info(span)
        claimed = db.execute('DELETE FROM spill_cleanup WHERE name=? AND next_part=0', (name,))
        if not claimed.rowcount:
            raise OSError('COMPACT_EVIDENCE_SPAN_LEASE：临时分段已开始回收，请重新保存')
        db.execute(f'INSERT INTO {alias}.records VALUES(?,?,?,?,?,?,?,?)',
                   (path, b'', sha, now, int(visible), span, len(raw), rollback_sha))
        db.execute('INSERT INTO items VALUES(?,?,?,?,?)', (path, sha, _SPANS, now, len(raw)))
    else:
        bucket = cold_segment_bucket(period, now)
        last = db.execute('SELECT number FROM volumes WHERE bucket=?', (bucket,)).fetchone()
        number = last[0] if last else 1
        while True:
            volume = segment_name(bucket, '.cepack', token=f'{number:08d}')
            alias = _attach(db, root, volume, create=True)
            page_size = db.execute(f'PRAGMA {alias}.page_size').fetchone()[0]
            # 利用实际页数试写，避免按 JSON 长度估计造成跨上限。
            db.execute('SAVEPOINT append_record')
            db.execute(f'INSERT INTO {alias}.records VALUES(?,?,?,?,?,NULL,?,?)',
                       (path, raw, sha, now, int(visible), len(raw), rollback_sha))
            used = db.execute(f'PRAGMA {alias}.page_count').fetchone()[0] * page_size
            if used <= max_bytes:
                db.execute('RELEASE append_record')
                break
            db.execute('ROLLBACK TO append_record')
            db.execute('RELEASE append_record')
            if not db.execute(f'SELECT 1 FROM {alias}.records LIMIT 1').fetchone():
                raise _SpanRequired()
            number += 1
        db.execute('INSERT OR REPLACE INTO volumes VALUES(?,?)', (bucket, number))
        db.execute('INSERT INTO items VALUES(?,?,?,?,?)', (path, sha, volume, now, len(raw)))
    if visible:
        old = _head(db, path)
        if old and old[1] != sha:
            if db.execute('SELECT 1 FROM pending WHERE path=? AND sha=?', (path, old[1])).fetchone():
                prior = _attach(db, root, old[0])
                db.execute(f'UPDATE {prior}.records SET visible=0 WHERE original_relpath=? AND sha256=?', (path, old[1]))
            else:
                _drop_version(db, root, path, old[1])
        if known and record.previous_sha is not None and record.previous_sha != sha:
            db.execute(f'UPDATE {alias}.records SET rollback_sha=? WHERE original_relpath=? AND sha256=?',
                       (record.previous_sha, path, sha))
        db.execute(f'UPDATE {alias}.records SET visible=1 WHERE original_relpath=? AND sha256=?', (path, sha))
        db.execute('INSERT INTO heads VALUES(?,?,?) ON CONFLICT(path) DO UPDATE SET sha=excluded.sha,'
                   'native=max(heads.native,excluded.native)', (path, sha, int(record.stamp is None)))


def _scope(parts):
    return '/'.join(parts[:3]) if len(parts) > 3 else '/'.join((*parts[:2], 'indexes'))


def _graph_put(db, scope, path, kind, now):
    db.execute('INSERT INTO graph(path,scope,kind,touched) VALUES(?,?,?,?) '
               'ON CONFLICT(path) DO UPDATE SET touched=max(touched,excluded.touched)', (path, scope, kind, now))


def _register(db, root, parts, raw, now, *, importing):
    scope = _scope(parts)
    if len(parts) == 3:
        if _NODE.fullmatch(parts[-1]):
            _graph_put(db, scope, '/'.join(parts), 'payload', now)
        return
    path = scope + '/' + parts[-1]
    _graph_put(db, scope, path, 'node', now)
    if db.execute('UPDATE graph SET expanded=1 WHERE path=? AND expanded=0', (path,)).rowcount:
        children = {ref['ref']['ref']: ref for ref in json.loads(raw).get('children', {}).values()}
        for name, ref in children.items():
            child = scope + '/' + name
            if not importing and not any(_head(db, path) for path in _node_aliases(scope, name)):
                ImmutableJsonIndex(root, tuple(scope.split('/')))._load(ref)
            _graph_put(db, scope, child, 'node', now)
            db.execute('INSERT INTO edges VALUES(?,?)', (path, child))
            db.execute('UPDATE graph SET refs=refs+1 WHERE path=?', (child,))


class _SpanRequired(Exception):
    """实际 SQLite 页开销超过空段容量，改用自描述分片。"""


class _ProofConflict(ValueError):
    """无法建立已封段证明与散件的先后关系，保留两份原字节。"""

    def __init__(self):
        super().__init__('COMPACT_EVIDENCE_PROOF_CONFLICT：保留段内证明和散件，请核实检查点提交与继承关系')


@dataclass(frozen=True, slots=True)
class _Record:
    parts: tuple
    path: str
    raw: bytes
    sha: str
    now: float
    stamp: str | None
    native: bool
    previous_sha: str | None


def _prepare(root, parts, raw, now, stamp):
    path, sha = _relative(parts), _validate(parts, raw)
    # 旧库仍持有原 checkpoint 的边和 pin。先登记节点，发布段失败时旧路径仍可重试。
    legacy = _NativeGraph(root, tuple(_scope(parts).split('/')))
    native = legacy.exists()
    if native and _NODE.fullmatch(parts[-1]):
        if stamp is not None:
            legacy.import_legacy(parts, raw, now)
        elif len(parts) > 3:
            legacy.save(parts[-1], raw, node_children(raw))
        else:
            legacy.track_file('payload', parts[-1])
    previous_sha = None
    if parts[-1] == PROOF_NAME and stamp is None:
        try:
            previous = fs.read_bytes_beneath(root, parts, max_bytes=_MAX_RECORD_BYTES)
            if previous is not None:
                previous_sha = _validate(parts, previous)
        except _ERRORS:
            pass  # 无法验证就不能在展开时覆盖这份旧证明。
    elif parts[-1] == PROOF_NAME and native:
        from .transcript_coverage_proof import _is_legacy_proof_successor

        try:
            previous = read_packed(root, parts, max_bytes=_MAX_RECORD_BYTES)
            if previous is not None and previous != raw:
                digest = _validate(parts, previous)
                if _is_legacy_proof_successor(root, parts[1], previous, raw, legacy):
                    previous_sha = digest
        except (*_ERRORS, DataCorruptionError, TypeError, KeyError):
            pass  # 发布时以实际当前 head 为准；关系未知时不接管、不删除散件。
    return _Record(parts, path, raw, sha, now, stamp, native, previous_sha)


def _proof_head_replaces(db, root, path, head, sha, *, write=False):
    alias = _attach(db, root, head[0], read_only=not write)
    row = db.execute(f'SELECT rollback_sha FROM {alias}.records WHERE original_relpath=? AND sha256=?',
                     (path, head[1])).fetchone()
    if row != (sha,):
        return False
    # 接管其他版本前也须确认最终会展开的 head 仍然可读。
    _raw(db, alias + '.records', root, path, head[1], head[2])
    return True


def _publish(db, root, record, period, cap, span=None):
    parts, path, sha, raw, now, stamp = record.parts, record.path, record.sha, record.raw, record.now, record.stamp
    head = _head(db, path)
    prior = db.execute('SELECT sha,stamp FROM pending WHERE path=?', (path,)).fetchone()
    if stamp is not None and head is not None and head[1] != sha and parts[-1] == PROOF_NAME:
        visible = record.previous_sha == head[1]
        if not visible and not _proof_head_replaces(db, root, path, head, sha, write=True):
            raise _ProofConflict()
    else:
        published = db.execute('SELECT native FROM heads WHERE path=?', (path,)).fetchone()
        visible = stamp is None or head is None or head[1] == sha or published == (0,)
    if stamp is not None and prior and prior[0] != sha and not visible and parts[-1] != PROOF_NAME:
        raise OSError('COMPACT_EVIDENCE_DIVERGED：原件在新证明发布后又被改写，保留双方')
    _write_record(db, root, record, period, cap, visible, span)
    if not record.native:
        _register(db, root, parts, raw, now, importing=stamp is not None)
    if stamp is not None and prior != (sha, stamp):
        db.execute('INSERT OR REPLACE INTO pending VALUES(?,?,?,?,0)', (path, sha, stamp, now))
        if prior and prior[0] != sha and prior[0] != _head(db, path)[1]:
            _drop_version(db, root, path, prior[0])


def _needs_span(record, cap):
    size = len(record.raw) + len(record.path.encode()) * 2 + 512
    return 16384 + ((size + 4091) // 4092) * 4096 > cap


def _persist(root, record, period, cap):
    path, sha, raw, now = record.path, record.sha, record.raw, record.now
    span = None
    # SQLite 最小头部和 B 树页留在元数据文件，小于物理页或大于单段的正文仍可逐段展开。
    split = _needs_span(record, cap)
    while True:
        if split:
            try:
                with _database(root) as db:
                    known = db.execute('SELECT 1 FROM items WHERE path=? AND sha=?', (path, sha)).fetchone()
            except FileNotFoundError:
                known = None
            if not known:
                span = _stage_span(root, path, sha, raw, now, period, cap)
        try:
            with _database(root, write=True) as db:
                _publish(db, root, record, period, cap, span)
                if span is not None:
                    name, _, _ = _span_info(span)
                    db.execute('UPDATE spill_cleanup SET retry=0 WHERE name=?', (name,))
            return
        except _SpanRequired:
            if split:
                raise OSError('COMPACT_EVIDENCE_SPLIT_CHANGED：对象发生并发回收，请重新保存') from None
            split = True


def write_evidence(root, parts, raw, *, period='day', max_bytes=DEFAULT_MAX_BYTES, now=None, stamp=None):
    root, now = Path(root), time.time() if now is None else now
    cold_segment_bucket(period, now)
    if type(max_bytes) is not int or max_bytes < 0:
        raise ValueError('COMPACT_EVIDENCE_LIMIT_INVALID：段字节上限必须是非负整数')
    record = _prepare(root, parts, raw, now, stamp)
    _persist(root, record, period, max_bytes or DEFAULT_MAX_BYTES)
    return record.sha


def _publish_page(root, records, period, cap, *, skipped=None, deferred=None):
    """先在锁外取快照，再短事务发布有界的一页；软错误只影响对应记录。"""
    done = 0
    single = []
    end = _SLICE_END.get()
    with _database(root, write=True) as db:
        for record in records:
            if deferred is not None and (done or single) and time.monotonic() >= end:
                deferred.append(record.parts)
                continue
            if _needs_span(record, cap) or len(db.execute('PRAGMA database_list').fetchall()) >= 7:
                single.append(record)
                continue
            db.execute('SAVEPOINT one_record')
            try:
                _publish(db, root, record, period, cap)
            except _SpanRequired:
                db.execute('ROLLBACK TO one_record')
                single.append(record)
            except _ERRORS as exc:
                db.execute('ROLLBACK TO one_record')
                if skipped is None:
                    raise
                skipped(exc)
            else:
                done += 1
            finally:
                db.execute('RELEASE one_record')
    for record in single:
        if deferred is not None and done and time.monotonic() >= end:
            deferred.append(record.parts)
            continue
        try:
            _persist(root, record, period, cap)
        except _ERRORS as exc:
            if skipped is None:
                raise
            skipped(exc)
        else:
            done += 1
    return done


class CompactEvidenceIndex(ImmutableJsonIndex):
    """沿用旧 HAMT 的引用、封印和路由，只有节点的物理读写位置改变。"""

    def __init__(self, root, parts, *, ordered=False, period='day', max_bytes=DEFAULT_MAX_BYTES, batch=None):
        super().__init__(root, parts, ordered=ordered)
        self.period, self.max_bytes = period, max_bytes
        # batch：与同 owner 的另一索引共用暂存，两处节点随它一次提交。
        self._local = threading.local() if batch is None else batch._local

    @contextmanager
    def write_batch(self):
        if getattr(self._local, 'pending', None) is not None:
            yield
            return
        self._local.pending = {}
        self._local.size = 0
        try:
            yield
            self._flush()
        finally:
            del self._local.pending
            del self._local.size

    def _flush(self):
        records = self._local.pending
        if records:
            _publish_page(self.root, records.values(), self.period, self.max_bytes or DEFAULT_MAX_BYTES)
            records.clear()
            self._local.size = 0

    def stage(self, parts, raw):
        """把一条证据并入当前批次，与节点一次提交。"""
        pending = self._local.pending
        if parts not in pending:
            pending[parts] = _prepare(self.root, parts, raw, time.time(), None)
            self._local.size += len(raw)
            if len(pending) >= 64 or self._local.size >= 2 * 1024 * 1024:
                self._flush()

    def _save(self, node):
        raw = (json.dumps(node, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode()
        digest = sha256_hex(raw)
        name = digest + '.json'
        parts = (*self.parts, name)
        pending = getattr(self._local, 'pending', None)
        if pending is None:
            write_evidence(self.root, parts, raw, period=self.period, max_bytes=self.max_bytes)
        else:
            self.stage(parts, raw)
        values = node['entries'].values() if 'entries' in node else (ref['maximum'] for ref in node['children'].values())
        return {'ref': {'sha256': digest, 'byte_length': len(raw), 'ref': name}, 'maximum': self._maximum(values)}

    def _load(self, reference, *, read_budget=None):
        ref = _reference(reference)
        name, size = ref['ref'], ref['byte_length']
        if read_budget is not None and size > read_budget.max_bytes - read_budget.size:
            from .message_scan import MessageReadDeferred
            raise MessageReadDeferred('message index read budget exhausted')
        try:
            staged = getattr(self._local, 'pending', None)
            parts = (*self.parts, name)
            raw = staged[parts].raw if staged and parts in staged else read_packed(self.root, parts, max_bytes=size)
            if raw is None:
                raw = read_packed(self.root, (*self.parts, name[:2], name), max_bytes=size)
            if raw is not None:
                if len(raw) != size:
                    raise _invalid_immutable_index('immutable index byte length mismatches')
                node = _node_body(raw)
                if read_budget is not None:
                    read_budget.charge(size=size)
                return node
        except _ERRORS as damaged:
            try:
                return super()._load(reference, read_budget=read_budget)
            except ImmutableIndexNodeMissing:
                raise damaged from None
        return super()._load(reference, read_budget=read_budget)


def _node_aliases(scope, name):
    return (scope + '/' + name, scope + '/' + name[:2] + '/' + name)


def _protected(db, root, paths):
    return any(db.execute('SELECT 1 FROM pending WHERE path=?', (path,)).fetchone() for path in paths) or _physical_exists(root, paths)


def _physical_exists(root, paths):
    for path in paths:
        try:
            parts = tuple(path.split('/'))
            if fs._supports_dir_fd():
                parent = fs.open_directory_beneath(root, parts[:-1])
                try:
                    os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
                finally:
                    os.close(parent)
            else:
                fs._portable_path(root, parts, create=False).lstat()
            return True
        except FileNotFoundError:
            continue
    return False


def _discard(db, root, paths):
    for path in paths:
        for sha, in db.execute('SELECT sha FROM items WHERE path=?', (path,)).fetchall():
            _drop_version(db, root, path, sha)
        db.execute('DELETE FROM pending WHERE path=?', (path,))


class _NativeGraph(ImmutableNodeStore):
    """已有节点库继续负责 pin 和入边；只在原事务确认回收后同步清除段映射。"""

    def import_legacy(self, parts, raw, now):
        """保留原库的代次租约；后台碰到活跃旧写者时立即让出切片。"""
        from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_generation_guard

        try:
            with runtime_db_generation_guard(self.path, blocking=False, create_intent=False):
                with _directory(self.root, self.parts):
                    identity = _regular_identity(self.path, require_owner=True)
                    _verify_sidefiles(self.path, transient_unlinked=True)
                    uri = self.path.absolute().as_uri() + '?mode=rw'
                    with closing(open_budgeted_sqlite(self.path, uri, uri=True, timeout=0)) as conn, conn:
                        if identity is None or _regular_identity(self.path, require_owner=True) != identity:
                            raise OSError('COMPACT_EVIDENCE_OLD_DB_CHANGED：旧节点库已换代，下片重验')
                        conn.execute(f'PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
                        conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
                        if len(parts) > 3:
                            item = conn.execute('SELECT raw FROM nodes WHERE name=?', (parts[-1],)).fetchone()
                            if item == (raw,):
                                return
                            conn.execute('BEGIN IMMEDIATE')
                            self._insert(conn, parts[-1], raw, node_children(raw), now)
                        else:
                            conn.execute("INSERT OR IGNORE INTO files(namespace,name,touched) VALUES('payload',?,?)",
                                         (parts[-1], now))
        except RuntimeDatabaseDeferred as exc:
            if exc.reason in SQLITE_READ_CAPACITY_REASONS:
                raise BlockingIOError(errno.EAGAIN, 'COMPACT_EVIDENCE_OLD_DB_CAPACITY：连接额度暂不足，下片重试') from exc
            raise BlockingIOError(errno.EAGAIN, 'COMPACT_EVIDENCE_OLD_DB_BUSY：旧节点库正在换代，下片重试') from exc

    def _require_node(self, conn, name):
        if conn.execute('SELECT 1 FROM nodes WHERE name=? AND raw IS NOT NULL', (name,)).fetchone():
            return
        for parts in ((*self.parts, name), (*self.parts, name[:2], name)):
            raw = read_evidence(self.root, parts, max_bytes=1024 * 1024)
            if raw is not None:
                _validate(parts, raw)
                self._insert(conn, name, raw, node_children(raw), time.time())
                return
        raise FileNotFoundError('immutable node disappeared before publication')

    def collect(self, *, generation, cutoff, limit):
        with self.batch(), self.connection(write=True) as native:
            if native.execute('SELECT 1 FROM nodes WHERE raw IS NULL LIMIT 1').fetchone():
                return 0, 0, 0
            native.execute('CREATE TEMP TABLE IF NOT EXISTS removed_names(name TEXT, raw BLOB)')
            native.execute('CREATE TEMP TRIGGER IF NOT EXISTS remember_delete AFTER DELETE ON nodes '
                           'BEGIN INSERT INTO removed_names VALUES(OLD.name,OLD.raw); END')
            result = super().collect(generation=generation, cutoff=cutoff, limit=limit)
            kept = 0
            for name, raw in native.execute('SELECT name,raw FROM removed_names'):
                aliases = _node_aliases('/'.join(self.parts), name)
                with _database(self.root, write=True) as db:
                    if _protected(db, self.root, aliases):
                        self._insert(native, name, raw, node_children(raw), max(time.time(), cutoff))
                        kept += 1
                    else:
                        _discard(db, self.root, aliases)
            native.execute('DROP TRIGGER remember_delete')
            native.execute('DROP TABLE removed_names')
            return result[0], result[1] - kept, result[2]

    def erase_object(self, namespace, name, action):
        with self.connection(write=True) as native:
            row = native.execute('SELECT refs FROM files WHERE namespace=? AND name=?', (namespace, name)).fetchone()
            if row != (0,):
                return 0, 0, 0
            if namespace == 'payload':
                path = '/'.join((*self.parts[:2], name))
                with _database(self.root, write=True) as db:
                    if _protected(db, self.root, (path,)):
                        return 0, 0, 0
                    _discard(db, self.root, (path,))
                result = (1, 0, 0)
            else:
                result = action()
            if result[0]:
                native.execute('DELETE FROM files WHERE namespace=? AND name=? AND refs=0', (namespace, name))
            return result


class _SegmentGraph:
    """新线程共用 owner 索引。父边、候选 pin、段寻址及零引用删除在同一写事务串行。"""

    def __init__(self, root, parts):
        self.root, self.parts, self.scope = Path(root), parts, '/'.join(parts)

    def _object(self, kind, name):
        return '/'.join(('archive' if kind == 'copy' else 'evidence', self.parts[1], name))

    def batch(self):
        """与旧节点仓同名同义：本线程接下来的登记只提交一次。"""
        return segment_transaction(self.root)

    def exists(self):
        try:
            with _database(self.root) as db:
                return any(db.execute(query, (self.scope,)).fetchone() for query in (
                    'SELECT 1 FROM graph_state WHERE scope=? LIMIT 1', 'SELECT 1 FROM graph WHERE scope=? LIMIT 1'))
        except FileNotFoundError:
            return False

    def state(self, key):
        try:
            with _database(self.root) as db:
                row = db.execute('SELECT value FROM graph_state WHERE scope=? AND key=?', (self.scope, key)).fetchone()
                return row[0] if row else ''
        except FileNotFoundError:
            return ''

    def set_state(self, key, value):
        with _database(self.root, write=True) as db:
            db.execute('INSERT OR REPLACE INTO graph_state VALUES(?,?,?)', (self.scope, key, value))

    def track_file(self, namespace, name):
        with _database(self.root, write=True) as db:
            _graph_put(db, self.scope, self._object(namespace, name), namespace, time.time())

    def pin(self, checkpoint, generation, references, *, committed=False, objects=(), object_validator=None):
        nodes = {_reference(ref)['ref'] for ref in references if ref is not None}
        with _database(self.root, write=True) as db:
            targets = []
            for name in nodes:
                ref = next(ref for ref in references if ref is not None and ref['ref']['ref'] == name)
                CompactEvidenceIndex(self.root, self.parts)._load(ref)
                targets.append(('node', self.scope + '/' + name))
            for kind, name in objects:
                path = self._object(kind, name)
                object_validator(kind, name)
                targets.append((kind, path))
            for kind, path in targets:
                _graph_put(db, self.scope, path, kind, time.time())
                if db.execute('INSERT OR IGNORE INTO pins VALUES(?,?,?,?,?)',
                              (self.scope, checkpoint, path, generation, int(committed))).rowcount:
                    db.execute('UPDATE graph SET refs=refs+1 WHERE path=?', (path,))
            if committed:
                db.execute('UPDATE pins SET committed=1 WHERE scope=? AND checkpoint=?', (self.scope, checkpoint))
            db.execute("INSERT OR IGNORE INTO graph_state VALUES(?,'sealed_head','')", (self.scope,))

    def has_due(self, generation, cutoff):
        with _database(self.root) as db:
            return (db.execute('SELECT 1 FROM pins WHERE scope=? AND committed=0 AND generation<=? LIMIT 1',
                               (self.scope, generation)).fetchone() is not None
                    or any(db.execute('SELECT 1 FROM graph WHERE scope=? AND kind=? AND refs=0 AND touched<? LIMIT 1',
                                      (self.scope, kind, cutoff)).fetchone() for kind in ('node', 'copy', 'payload')))

    def collect(self, *, generation, cutoff, limit):
        with _database(self.root, write=True) as db:
            if db.execute("SELECT 1 FROM graph WHERE scope=? AND kind='node' AND expanded=0 LIMIT 1",
                          (self.scope,)).fetchone():
                return 0, 0, 0
            rows = db.execute('SELECT checkpoint,path FROM pins WHERE scope=? AND committed=0 AND generation<=? LIMIT ?',
                              (self.scope, generation, limit)).fetchall()
            for checkpoint, path in rows:
                db.execute('DELETE FROM pins WHERE scope=? AND checkpoint=? AND path=?', (self.scope, checkpoint, path))
                db.execute('UPDATE graph SET refs=refs-1 WHERE path=?', (path,))
            candidates = db.execute("SELECT path FROM graph WHERE scope=? AND kind='node' AND refs=0 AND touched<? "
                                    'LIMIT ?', (self.scope, cutoff, limit - len(rows))).fetchall()
        deleted = 0
        for path, in candidates:
            with _database(self.root, write=True) as db:
                aliases = _node_aliases(self.scope, path.rsplit('/', 1)[1])
                if _protected(db, self.root, aliases):
                    db.execute('UPDATE graph SET touched=? WHERE path=?', (max(time.time(), cutoff), path))
                    continue
                if not db.execute('DELETE FROM graph WHERE path=? AND refs=0 AND touched<?', (path, cutoff)).rowcount:
                    continue
                _discard(db, self.root, aliases)
                db.execute('UPDATE graph SET refs=refs-1 WHERE path IN (SELECT child FROM edges WHERE parent=?)', (path,))
                db.execute('DELETE FROM edges WHERE parent=?', (path,))
                deleted += 1
        return len(candidates) + len(rows), deleted, 0

    def garbage_files(self, cutoff, limit):
        with _database(self.root) as db:
            rows = db.execute("SELECT kind,path FROM graph WHERE scope=? AND kind IN ('payload','copy') "
                              'AND refs=0 AND touched<? ORDER BY touched LIMIT ?', (self.scope, cutoff, limit))
            return [(kind, path.rsplit('/', 1)[1]) for kind, path in rows]

    def erase_object(self, namespace, name, action):
        path = self._object(namespace, name)
        with _database(self.root, write=True) as db:
            if db.execute('SELECT refs FROM graph WHERE path=?', (path,)).fetchone() != (0,):
                return 0, 0, 0
            if namespace == 'payload':
                if _protected(db, self.root, (path,)):
                    db.execute('UPDATE graph SET touched=? WHERE path=?', (time.time(), path))
                    return 0, 0, 0
                _discard(db, self.root, (path,))
                result = (1, 0, 0)
            else:
                result = action()
            if result[0]:
                db.execute('DELETE FROM graph WHERE path=? AND refs=0', (path,))
            return result


def evidence_node_store(root, parts):
    native = _NativeGraph(Path(root), parts)
    return native if native.exists() else _SegmentGraph(root, parts)


def _stamp(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)):
        raise OSError('COMPACT_EVIDENCE_UNSAFE_LEAF：保留非普通或多链接文件')
    return json.dumps([info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns])


@contextmanager
def _directory(root, parts):
    if fs._supports_dir_fd():
        fd = fs.open_directory_beneath(root, parts, require_dir_fd=True)
        try:
            yield fd
        finally:
            os.close(fd)
    else:
        yield fs._portable_directory(root, parts, create=False)


def _stat_leaf(parent, name):
    return os.stat(name, dir_fd=parent, follow_symlinks=False) if isinstance(parent, int) else (parent / name).lstat()


def _open_leaf(parent, name):
    flags = os.O_RDONLY | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_BINARY', 0)
    before = _stamp(_stat_leaf(parent, name))
    fd = os.open(name, flags, dir_fd=parent) if isinstance(parent, int) else os.open(parent / name, flags)
    try:
        if _stamp(os.fstat(fd)) != before:
            raise OSError('COMPACT_EVIDENCE_OPEN_RACE：打开期间文件身份改变')
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _locked_source(root, parts, *, staged=False):
    with ExitStack() as stack:
        parent = stack.enter_context(_directory(root, parts[:-1]))
        name = parts[-1]
        try:
            lock = _open_leaf(parent, name + '.lock')
        except FileNotFoundError:
            pass
        else:
            stack.callback(os.close, lock)
            _flock_descriptor(lock, blocking=False)
        stage = '.pack-unlink-' + sha256_hex(name.encode())
        leaf = stage if staged else name
        fd = _open_leaf(parent, leaf)
        handle = stack.enter_context(os.fdopen(fd, 'rb'))
        before = _stamp(os.fstat(fd))
        _flock_descriptor(fd, blocking=False)
        if _stamp(_stat_leaf(parent, leaf)) != before:
            raise OSError('COMPACT_EVIDENCE_SOURCE_CHANGED：保留正在替换的原件')
        yield parent, name, stage, handle, before


def _source_bytes(handle, stamp):
    size = json.loads(stamp)[2]
    if not 0 < size <= _MAX_RECORD_BYTES:
        raise ValueError('COMPACT_EVIDENCE_SOURCE_SIZE：保留超出证据读取上限的原件')
    handle.seek(0)
    raw = handle.read(size + 1)
    if len(raw) != size or _stamp(os.fstat(handle.fileno())) != stamp:
        raise OSError('COMPACT_EVIDENCE_SOURCE_CHANGED：原件读取期间发生变化')
    return raw


def _source_and_stage_absent(root, parts, path):
    stage = '.pack-unlink-' + sha256_hex(parts[-1].encode())
    return not _physical_exists(root, (path, '/'.join((*parts[:-1], stage))))


def _snapshot_source(root, parts, lookup, now):
    path = _relative(parts)
    with ExitStack() as source:
        try:
            parent, name, stage, handle, stamp = source.enter_context(_locked_source(root, parts))
        except FileNotFoundError:
            # 续扫可能仍持有本片刚移走的目录项。只有原件和隔离叶均缺失，
            # 且已发表的段能完整读回时，才消费旧游标而不报错。
            if (_source_and_stage_absent(root, parts, path)
                    and read_packed(root, parts, max_bytes=_MAX_RECORD_BYTES) is not None):
                return None
            raise
        try:
            _stat_leaf(parent, stage)
        except FileNotFoundError:
            pass
        else:
            raise BlockingIOError(errno.EAGAIN, 'COMPACT_EVIDENCE_UNLINK_PENDING：先复核上次改名的原件')
        pending = lookup.execute('SELECT sha FROM pending WHERE path=? AND stamp=?', (path, stamp)).fetchone()
        if pending:
            if parts[-1] != PROOF_NAME:
                return None
            head = _head(lookup, path)
            if head and head[1] == pending[0]:
                return None
        raw = _source_bytes(handle, stamp)
        if _stamp(_stat_leaf(parent, name)) != stamp:
            raise OSError('COMPACT_EVIDENCE_SOURCE_REPLACED：下片重新读取原件')
    return _prepare(root, parts, raw, now, stamp)


@lru_cache(maxsize=1)
def _exclusive_rename_api():
    library = ctypes.CDLL(None, use_errno=True)
    function = getattr(library, 'renameatx_np' if sys.platform == 'darwin' else 'renameat2', None)
    if function is None:
        raise OSError(errno.ENOTSUP, 'COMPACT_EVIDENCE_EXCLUSIVE_RENAME：宿主无法保证无覆盖改名，保留原件')
    function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    function.restype = ctypes.c_int
    return function, 4 if sys.platform == 'darwin' else 1


def _rename_once(parent, src, dst):
    if isinstance(parent, Path):
        if sys.platform != 'win32':
            raise OSError(errno.ENOTSUP, 'COMPACT_EVIDENCE_EXCLUSIVE_RENAME：目录描述符不可用，保留原件')
        os.rename(parent / src, parent / dst)
        return
    function, flag = _exclusive_rename_api()
    if function(parent, os.fsencode(src), parent, os.fsencode(dst), flag):
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number))


def _finish_unlink(root, db, path, sha, saved, unlink_guard=None):
    parts = tuple(path.split('/'))
    _relative(parts)
    if parts[-1] == PROOF_NAME:
        head = _head(db, path)
        try:
            authorized = head and (head[1] == sha or _proof_head_replaces(db, root, path, head, sha))
        except FileNotFoundError as exc:
            raise _ProofConflict() from exc
        if not authorized:
            raise _ProofConflict()
    # 进程可能在改名后退出。已隔离叶始终先按原身份和摘要恢复检查。
    stage = '.pack-unlink-' + sha256_hex(parts[-1].encode())
    staged = _physical_exists(root, ('/'.join((*parts[:-1], stage)),))
    with _locked_source(root, parts, staged=staged) as (parent, name, stage, handle, stamp):
        original = json.loads(saved)
        matches = json.loads(stamp)[:4] == original[:4] if staged else stamp == saved
        if not matches:
            raise OSError('COMPACT_EVIDENCE_SOURCE_CHANGED：冷静期内原件已变，下片重验')
        raw = _source_bytes(handle, stamp)
        if sha256_hex(raw) != sha:
            raise OSError('COMPACT_EVIDENCE_SOURCE_DIGEST_CHANGED：保留原件')
        row = db.execute('SELECT i.volume,i.size,p.packed FROM items i JOIN pending p ON p.path=i.path AND p.sha=i.sha '
                         'WHERE p.path=? AND p.sha=? AND p.stamp=?', (path, sha, saved)).fetchone()
        if row is None:
            return 0
        alias = _attach(db, root, row[0], read_only=True)
        if _raw(db, alias + '.records', root, path, sha, row[1]) != raw:
            raise OSError('COMPACT_EVIDENCE_ARCHIVE_MISMATCH：原件与段不符，保留原件')
        with unlink_permission(unlink_guard, row[2]) as allowed:
            if not allowed:
                if staged:
                    _restore_staged_source(parent, name, stage, handle)
                return None
            if isinstance(parent, Path):
                # Windows 的普通读句柄拒绝重命名，释放自身句柄后用不覆盖改名，再核实已隔离叶。
                handle.close()
            if not staged:
                if _physical_exists(root, ('/'.join((*parts[:-1], stage)),)):
                    raise BlockingIOError('COMPACT_EVIDENCE_STAGING_BUSY：等待上一次删除复核')
                if _stamp(_stat_leaf(parent, name)) != saved:
                    raise OSError('COMPACT_EVIDENCE_SOURCE_REPLACED：删除前身份改变')
                _rename_once(parent, name, stage)
            final = _stat_leaf(parent, stage)
            if (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns) != tuple(original[:4]):
                # 不覆盖并发创建的新文件，意外移走的原件仍保留在原目录中。
                try:
                    _rename_once(parent, stage, name)
                except FileExistsError:
                    pass  # 两个不同 inode 的原件都保留。
                raise OSError('COMPACT_EVIDENCE_RENAME_RACE：保留替换文件，等待重新核实')
            if isinstance(parent, int):
                os.unlink(stage, dir_fd=parent)
            else:
                with os.fdopen(_open_leaf(parent, stage), 'rb') as claimed:
                    _flock_descriptor(claimed.fileno(), blocking=False)
                    if _source_bytes(claimed, _stamp(os.fstat(claimed.fileno()))) != raw:
                        _rename_once(parent, stage, name)
                        raise OSError('COMPACT_EVIDENCE_STAGED_CHANGED：隔离叶不再相同，保留原件')
                os.unlink(parent / stage)
            return 1


def _restore_staged_source(parent, name, stage, handle):
    if isinstance(parent, Path):
        handle.close()
    try:
        _rename_once(parent, stage, name)
    except (FileExistsError, FileNotFoundError, BlockingIOError):
        return  # 原位已有新文件或正被持有，两份都保留到下一片。
    if isinstance(parent, int):
        os.fsync(parent)


def _put_back_stage(root, parts):
    try:
        with _locked_source(root, parts, staged=True) as (parent, name, stage, handle, _):
            _restore_staged_source(parent, name, stage, handle)
    except (FileNotFoundError, BlockingIOError):
        pass


def _unlink_page(root, due, now, end, result, skipped, unlink_guard):
    done, retry, parents = [], [], set()
    # 共享快照覆盖“读段 → 改名 → 再验 inode → unlink”；此间其他事务不能提交覆盖或回收。
    # 每个父目录只刷一次，随后用原 stamp 做 CAS。中途退出会按原 pending 续验隔离叶。
    with _database(root) as lookup:
        lookup.execute('BEGIN')
        for path, sha, stamp in due:
            if time.monotonic() >= end or len(lookup.execute('PRAGMA database_list').fetchall()) >= 7:
                break
            result['visited'] += 1
            parts = tuple(path.split('/'))
            try:
                removed = _finish_unlink(root, lookup, path, sha, stamp, unlink_guard)
                if removed is None:
                    retry.append((now + 30, path, stamp))
                elif removed:
                    done.append((path, sha, stamp))
                    parents.add(parts[:-1])
                    result['unlinked'] += 1
            except _ERRORS as exc:
                skipped(exc)
                if not isinstance(exc, BlockingIOError):
                    _put_back_stage(root, parts)
                stage = '.pack-unlink-' + sha256_hex(parts[-1].encode())
                candidates = (path, '/'.join((*parts[:-1], stage)))
                if isinstance(exc, FileNotFoundError) and not _physical_exists(root, candidates):
                    done.append((path, sha, stamp))
                else:
                    retry.append((now + 30, path, stamp))
    for parent in parents:
        with _directory(root, parent) as opened:
            if isinstance(opened, int):
                os.fsync(opened)
    with _database(root, write=True) as db:
        db.executemany('UPDATE pending SET retry=? WHERE path=? AND stamp=?', retry)
        for path, sha, stamp in done:
            if db.execute('DELETE FROM pending WHERE path=? AND sha=? AND stamp=?', (path, sha, stamp)).rowcount:
                head = _head(db, path)
                if head is not None and head[1] != sha:
                    _drop_version(db, root, path, sha)


def _vacuum_slice(root):
    with _database(root, write=True, timeout=0) as db:
        row = db.execute('SELECT volume FROM vacuum_due WHERE retry<=? ORDER BY retry LIMIT 1', (time.time(),)).fetchone()
        if row:
            volume = _attach(db, root, row[0])
            db.execute(f'PRAGMA {volume}.incremental_vacuum(16)')
            if db.execute(f'PRAGMA {volume}.freelist_count').fetchone()[0]:
                db.execute('UPDATE vacuum_due SET retry=? WHERE volume=?', (time.time() + 1, row[0]))
            else:
                db.execute('DELETE FROM vacuum_due WHERE volume=?', (row[0],))
            db.execute('PRAGMA incremental_vacuum(16)')


def _descend_evidence(parts, name):
    return (
        len(parts) == 1
        or (len(parts) == 2 and name in ('indexes', 'timeline'))
        or (len(parts) == 3 and re.fullmatch('[a-f0-9]{2}', name) is not None)
    )


def _scan_entry(root, stack, remaining):
    return scan_tree_step(root, stack, remaining, page=directory_page, descend=_descend_evidence,
                          include=lambda _parts, name: name.endswith('.json'))


def _due_sources(db, cutoff, now, limit):
    # 被占用或校验失败的一批旧叶不能挡在健康队列前；两路各用自己的复合索引。
    recent = db.execute('SELECT path,sha,stamp FROM pending WHERE retry=0 AND packed<=? ORDER BY packed,path LIMIT ?',
                        (cutoff, limit)).fetchall()
    if len(recent) < limit:
        recent.extend(db.execute('SELECT path,sha,stamp FROM pending WHERE retry>0 AND retry<=? AND packed<=? '
                                 'ORDER BY retry,packed,path LIMIT ?', (now, cutoff, limit - len(recent))))
    return recent


def compact_legacy_compact_evidence_slice(compact_root: Path, *, max_entries: int = 128, max_ms: int = 75,
                                          period: str = 'day', max_bytes: int = 50 * 1024 * 1024,
                                          unlink_grace_seconds: float = 7 * 86400, now: float | None = None,
                                          allow_unlink: bool = True, idle_sweep=None,
                                          unlink_guard: Callable[[float], AbstractContextManager[bool]] | None = None) -> dict:
    """有界复制证据，删除须在精确原件的打包时刻通过宿主最新策略。"""
    root, now = Path(compact_root), time.time() if now is None else now
    cold_segment_bucket(period, now)
    if (type(max_entries) is not int or type(max_ms) is not int or min(max_entries, max_ms) < 0
            or type(max_bytes) is not int or max_bytes < 0 or not math.isfinite(unlink_grace_seconds)
            or unlink_grace_seconds < 0):
        raise ValueError('COMPACT_EVIDENCE_BUDGET_INVALID：配额和冷静期必须是非负有限值')
    end = time.monotonic() + max_ms / 1000
    result = dict(visited=0, packed=0, unlinked=0, skipped=0, complete=False, errors={})
    if not max_entries or not max_ms:
        return result

    def skipped(exc):
        reason = type(exc).__name__
        if isinstance(exc, _ProofConflict):
            reason = 'COMPACT_EVIDENCE_PROOF_CONFLICT'
        elif isinstance(exc, OSError) and exc.errno is not None:
            reason += f'({exc.errno})'
        elif isinstance(exc, sqlite3.Error):
            reason = getattr(exc, 'sqlite_errorname', reason)
        result['errors'][reason] = result['errors'].get(reason, 0) + 1
        result['skipped'] += 1

    scan = IdleStorageScan(root / 'segments' / _INDEX, (unlink_grace_seconds, allow_unlink), sweep=idle_sweep)
    if scan.unchanged(now):
        return {**result, 'complete': True}
    deadline = _SLICE_END.set(end)
    try:
        initialized = False
        try:
            with _database(root) as db:
                initialized = bool(db.execute('PRAGMA user_version').fetchone()[0])
                vacuum = db.execute('SELECT 1 FROM vacuum_due WHERE retry<=? LIMIT 1', (time.time(),)).fetchone()
                has_spill = db.execute('SELECT 1 FROM spill_cleanup WHERE retry<=? LIMIT 1', (time.time(),)).fetchone()
            if vacuum:
                _vacuum_slice(root)
            if has_spill:
                _clean_spans(root, min(max_entries, 8))
        except FileNotFoundError:
            pass
        try:
            with _directory(root, ('evidence',)):
                pass
        except FileNotFoundError:
            result['complete'] = True
            return result
        with _database(root, write=not initialized, timeout=0) as db:
            start = db.execute("SELECT value FROM cursors WHERE key='scan'").fetchone()
            scan.valid &= initialized and not (start and start[0])
            due = _due_sources(db, now - unlink_grace_seconds, now, max(1, max_entries // 2)) if allow_unlink else ()
        if due:
            _unlink_page(root, due, now, end, result, skipped, unlink_guard)
        state = json.loads(start[0]) if start and start[0] else {'frames': [[['evidence'], {}]], 'queued': []}
        frames, queued = state['frames'], state['queued']
        page = []
        size = 0
        # 数据库事务与目录、原件读取分开；限制暂存字节以及两次提交之间的节点数。
        scan_until = end - max_ms / 4000
        with _database(root) as lookup:
            while ((frames or queued) and result['visited'] < max_entries and size < 2 * 1024 * 1024 and len(page) < 64
                   and time.monotonic() < (scan_until if page else end)):
                if queued:
                    parts, cost = tuple(queued.pop()), 1
                else:
                    scan.watch(root.joinpath(*frames[-1][0]))
                    parts, cost = _scan_entry(root, frames, max_entries - result['visited'])
                result['visited'] += cost
                if parts:
                    try:
                        scan.watch(root.joinpath(*parts))
                        record = _snapshot_source(root, parts, lookup, now)
                        if record is not None:
                            page.append(record)
                            size += len(record.raw)
                    except BlockingIOError as exc:
                        if allow_unlink:
                            skipped(exc)
                    except _ERRORS as exc:
                        skipped(exc)
        if page:
            deferred = []
            result['packed'] += _publish_page(root, page, period, max_bytes or DEFAULT_MAX_BYTES,
                                               skipped=skipped, deferred=deferred)
            queued.extend(reversed(deferred))
        saved = json.dumps(state, separators=(',', ':')) if frames or queued else ''
        changed = saved != (start[0] if start else '')
        with _database(root, write=changed, timeout=0) as db:
            current = db.execute("SELECT value FROM cursors WHERE key='scan'").fetchone()
            if current == start:
                if changed:
                    db.execute('INSERT OR REPLACE INTO cursors VALUES(?,?)', ('scan', saved))
                result['complete'] = not frames and not queued and (
                    not allow_unlink or not _due_sources(db, now - unlink_grace_seconds, now, 1))
                if (scan.valid or idle_sweep is not None) and not (due or result['skipped']):
                    if not result['complete']:
                        if idle_sweep is not None and saved:
                            idle_sweep.page(scan, (start[0] or None) if start else None, saved)
                    elif not (db.execute('SELECT 1 FROM vacuum_due LIMIT 1').fetchone()
                              or db.execute('SELECT 1 FROM spill_cleanup LIMIT 1').fetchone()
                              or db.execute('SELECT 1 FROM pending WHERE retry>0 LIMIT 1').fetchone()):
                        first = db.execute('SELECT packed FROM pending WHERE retry=0 ORDER BY packed,path LIMIT 1').fetchone()
                        due_at = first[0] + unlink_grace_seconds if first and allow_unlink else None
                        if not page:
                            scan.remember(due_at if due_at is not None else math.inf)
                        if idle_sweep is not None:
                            idle_sweep.page(scan, (start[0] or None) if start else None, None, due_at)
    except _ERRORS as exc:
        skipped(exc)
    finally:
        _SLICE_END.reset(deadline)
    return result


def _restore(root, parts, raw, previous_sha=None):
    existing = fs.read_bytes_beneath(root, parts, max_bytes=_MAX_RECORD_BYTES)
    if existing is not None:
        if existing == raw:
            return 'unchanged'
        if parts[-1] != PROOF_NAME or sha256_hex(existing) != previous_sha:
            return 'conflicts'
        with _locked_source(root, parts) as (parent, name, _, handle, stamp):
            if _source_bytes(handle, stamp) != existing:
                return 'conflicts'

            def unchanged():
                if _stamp(_stat_leaf(parent, name)) != stamp:
                    raise OSError('COMPACT_EVIDENCE_RESTORE_RACE：旧证明正在替换，稍后重试')

            if isinstance(parent, Path):
                handle.close()
            write_chunks_atomic_beneath(root, parts, (raw,), before_replace=unchanged)
            return 'restored'
    tmp = '.unpack-' + uuid.uuid4().hex
    fd = fs.create_private_file_beneath(root, (*parts[:-1], tmp))
    try:
        with os.fdopen(fd, 'wb') as handle:
            write_frame_chunks(handle, (raw,))
        try:
            if sys.platform == 'win32':
                parent_path = fs._portable_directory(root, parts[:-1], create=False)
                os.rename(parent_path / tmp, parent_path / parts[-1])
            else:
                parent = fs.open_directory_beneath(root, parts[:-1], require_dir_fd=True)
                try:
                    _rename_once(parent, tmp, parts[-1])
                    os.fsync(parent)
                finally:
                    os.close(parent)
        except FileExistsError:
            return 'unchanged' if fs.read_bytes_beneath(root, parts, max_bytes=_MAX_RECORD_BYTES) == raw else 'conflicts'
    finally:
        try:
            fs.unlink_file_beneath(root, (*parts[:-1], tmp))
        except FileNotFoundError:
            pass
    return 'restored'


def _restore_volume(root, name, since_ts, result):
    with _database(root, name) as db:
        db.execute('BEGIN')
        query = 'SELECT original_relpath,sha256,size,rollback_sha FROM records WHERE visible=1'
        params = () if since_ts is None else (since_ts,)
        if params:
            query += ' AND packed_at>=?'
        for path, sha, size, prior in db.execute(query, params):
            try:
                if type(path) is not str or type(sha) is not str:
                    raise ValueError('COMPACT_EVIDENCE_RESTORE_PATH：段内路径或摘要类型有误')
                parts = tuple(path.split('/'))
                _relative(parts)
                if type(size) is not int or not 0 < size <= _MAX_RECORD_BYTES:
                    raise ValueError('COMPACT_EVIDENCE_SIZE_INVALID')
                raw = _raw(db, 'records', root, path, sha, size)
                if _validate(parts, raw) != sha:
                    raise ValueError('COMPACT_EVIDENCE_RESTORE_SEAL_INVALID')
                result[_restore(root, parts, raw, prior)] += 1
            except _ERRORS:
                result['skipped'] += 1


def unpack_segments_to_legacy(compact_root: Path, *, since_ts: float | None = None) -> dict:
    root = Path(compact_root)
    result = dict(restored=0, unchanged=0, conflicts=0, skipped=0)
    if since_ts is not None and not math.isfinite(since_ts):
        raise ValueError('COMPACT_EVIDENCE_SINCE_INVALID：请传入有限的 UTC 时间戳')

    def unpack(name):
        _restore_volume(root, name, since_ts, result)

    def skipped(_name, _error):
        result['skipped'] += 1

    with ExitStack() as stack:
        try:
            parent = stack.enter_context(_directory(root, ('segments',)))
        except FileNotFoundError:
            return result
        scan_segments(parent, lambda name: name == _SPANS or bool(_VOLUME.fullmatch(name)), unpack,
                      on_error=skipped, errors=_ERRORS)
    return result


def next_packed_thread(root, position):
    after = position.get('packed_after', '')
    low = 'evidence/' + (after + '0' if after else '')
    try:
        with _database(root) as db:
            row = db.execute('SELECT path FROM heads WHERE path>=? ORDER BY path LIMIT 1', (low,)).fetchone()
    except FileNotFoundError:
        row = None
    if row is None:
        return None, {}, 0, True
    parts = tuple(row[0].split('/'))
    _relative(parts)
    return parts[1], {'packed_after': parts[1]}, 1, False


def retired_segment_path(root, tid):
    """用路径索引取退休线程的一项；不遍历其他线程或读取整个段。"""
    prefix = _relative(('evidence', tid, 'x.json')).rsplit('/', 1)[0] + '/'
    try:
        with _database(root) as db:
            for tag, table, column, start in (
                    ('item', 'items', 'path', prefix), ('graph', 'graph', 'path', prefix),
                    ('copy', 'graph', 'path', 'archive/' + tid + '/'),
                    ('state', 'graph_state', 'scope', prefix)):
                row = db.execute(f'SELECT {column} FROM {table} WHERE {column}>=? AND {column}<? LIMIT 1',
                                 (start, start[:-1] + '0')).fetchone()
                if row:
                    return tag, row[0]
    except FileNotFoundError:
        pass
    return None


def purge_retired_segment_path(root, tid, candidate):
    tag, path = candidate
    if not path.startswith(('evidence/' + tid + '/', 'archive/' + tid + '/')):
        raise ValueError('COMPACT_EVIDENCE_RETIRE_SCOPE：退休证明与路径不符')
    with _database(root, write=True) as db:
        if tag == 'item':
            if _protected(db, root, (path,)):
                return False
            _discard(db, root, (path,))
        elif tag == 'state':
            db.execute('DELETE FROM graph_state WHERE scope=?', (path,))
        else:
            db.execute('DELETE FROM edges WHERE parent=?', (path,))
            scope = '/'.join(('evidence', tid, 'indexes'))
            if path.startswith('evidence/' + tid + '/timeline/'):
                scope = '/'.join(('evidence', tid, 'timeline'))
            db.execute('DELETE FROM pins WHERE rowid IN (SELECT rowid FROM pins WHERE scope=? AND path=? LIMIT 32)',
                       (scope, path))
            if not db.execute('SELECT 1 FROM pins WHERE scope=? AND path=? LIMIT 1', (scope, path)).fetchone():
                db.execute('DELETE FROM graph WHERE path=?', (path,))
    return True
