# LLM: 读口冻结canonical布局；写口仅在原消息锁及获胜线程CAS后冷转；达阈值时冷副本缺失/无效显式报损坏，清单不授予覆盖权。
# 模块用途: 提供冷热消息扫描、完整行分页、幂等查找及耐久分卷转换和prepared恢复。
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from json import dumps
from pathlib import Path
from types import TracebackType
from typing import BinaryIO, Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.json_io import complete_jsonl_end
from ..common.nofollow_fs import (
    NoFollowPathError,
    file_descriptor_change_ns,
    file_identity_snapshot,
)
from ..contracts.storage_lane_budget import cold_segment_bucket
from ..io.cursor_cache import CursorCache, note_seen
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError
from . import transcript_generation
from .display_checkpoint import is_display_checkpoint
from .models import MessageLogEntry
from .store_io import ImmutableIndexNodeMissing
from .transcript_position_index import (
    legacy_dedupe_sqlite_paths,
    resolve_transcript_owner_dedupe,
    transcript_derived_paths,
)

logger = logging.getLogger(__name__)

# 活动会话转录中可冷转前缀达到此字节数时触发轮转。
TRANSCRIPT_ROTATE_BYTES = 1024 * 1024
# 活动会话转录中可冷转前缀达到此消息行数时触发轮转。
TRANSCRIPT_ROTATE_ROWS = 128
# 会话转录封存段的目标字节上限，完整消息行不拆分。
_TRANSCRIPT_SEGMENT_BYTES = 1024 * 1024

# 单个 canonical 冷段及完整消息原子记录的既有字节上限；冷热有界读取共用，禁止平行设置。
TRANSCRIPT_MAX_SEGMENT_BYTES = 64 * 1024 * 1024

# 消息去重索引最多缓存的线程文件数量。
_MAX_DEDUPE_INDEX_FILES = 64
# 单个消息文件去重索引最多保留的幂等键数量。
_MAX_DEDUPE_KEYS_PER_FILE = 16384
# 显式null是损坏证据，不可与调用方未提供前缀参数混为一谈。
_TRANSCRIPT_FRONTIER_UNSET = object()
_TRANSCRIPT_MANIFEST_UNSET = object()
# 每代只驻留摘要状态与偏移，不保存原始消息或文件句柄。
_TRANSCRIPT_FRONTIERS = CursorCache(256)
_TRANSCRIPT_FRONTIER_PUBLISH = threading.Lock()
_HOT_APPEND_GENERATIONS = CursorCache(256)
_settled_absent_manifests = CursorCache(256)
_O_BINARY = int(os.__dict__.get("O_BINARY", 0))
_O_NOFOLLOW = int(os.__dict__.get("O_NOFOLLOW", 0))


@contextmanager
def locked_transcript_path(path: Path, *, blocking: bool = True):
    """进程内复用既有按路径互斥锁，不再创建或 flock 磁盘 .lock 旁文件。"""
    from ..common.json_io import _lock_order_entry_points, path_thread_lock

    category_for_path, ordered_lock, _, _ = _lock_order_entry_points()
    handle = path_thread_lock(path)
    level = category_for_path(path, None)
    with ordered_lock(level, handle.lock, blocking=blocking, observed_path=path) as acquired:
        if not acquired:
            raise BlockingIOError("共享消息文件线程锁繁忙")
        yield


@contextmanager
def transcript_write_lock(path: Path, *, blocking: bool = True):
    """获取热正文外层写锁：owner 线程用进程内路径锁（绝不建 .lock 旁文件），非 owner 线程用跨进程文件锁。"""
    resolved = resolve_transcript_owner_dedupe(path)
    if resolved is not None:
        used_owner = ensure_owner_message_dedupe(resolved[0], for_write=True)
        with locked_transcript_path(path, blocking=blocking):
            yield used_owner
        return
    from ..common.json_io import locked_json_path

    with locked_json_path(path, blocking=blocking):
        yield False


@contextmanager
def transcript_write_boundary(path: Path, *, durable: bool = False, blocking: bool = True):
    """热正文三种写（追加、封尾、换档切换）共用的写边界。"""
    resolved = resolve_transcript_owner_dedupe(path)
    if resolved is not None and ensure_owner_message_dedupe(resolved[0], for_write=True):
        from ..user_space import kept_files

        owner_root, _transcript_key = resolved
        with locked_transcript_path(path, blocking=blocking):
            if blocking:
                with kept_files.transaction(owner_root, scope="user", durable=durable) as conn:
                    yield conn
            else:
                with kept_files.transaction(owner_root, scope="user", durable=durable, wait_ms=0) as conn:
                    yield conn
        return
    from ..common.json_io import locked_json_path

    with locked_json_path(path, blocking=blocking):
        yield None


def manifest_absent_in_settled_dir(path: Path) -> bool:
    """父目录已过粗时间窗且指纹未变、此前已确认本会话无 manifest.json 时，跳过对旁文件的重复读取。"""
    key = str(path.with_suffix(".manifest.json"))
    cached = _settled_absent_manifests.get(key)
    if cached is None:
        return False
    try:
        info = path.parent.lstat()
    except FileNotFoundError:  # absent: parent directory removed
        _settled_absent_manifests.put(key, None)
        return False
    current = (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
    if stat.S_ISDIR(info.st_mode) and current == cached:
        return True
    _settled_absent_manifests.put(key, None)
    return False


_unsettled_manifest_dirs: dict[str, float] = {}


def _note_manifest_absent(path: Path) -> None:
    parent = path.parent
    dir_key = str(parent)
    now_mono = time.monotonic()
    retry_at = _unsettled_manifest_dirs.get(dir_key, 0.0)
    if now_mono < retry_at:
        return
    try:
        info = parent.lstat()
    except FileNotFoundError:  # absent: transcript directory not created yet
        return
    if (
        stat.S_ISDIR(info.st_mode)
        and cache_entry_trustworthy(info.st_mtime_ns)
        and cache_entry_trustworthy(info.st_ctime_ns)
    ):
        _unsettled_manifest_dirs.pop(dir_key, None)
        _settled_absent_manifests.put(
            str(path.with_suffix(".manifest.json")),
            (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns),
        )
    else:
        _unsettled_manifest_dirs[dir_key] = now_mono + 0.25


def invalidate_manifest_dir(path: Path) -> None:
    _unsettled_manifest_dirs.pop(str(path.parent), None)
    _settled_absent_manifests.put(str(path.with_suffix(".manifest.json")), None)


def _read_local_manifest_bytes(path: Path) -> bytes | None:
    manifest_path = path.with_suffix(".manifest.json")
    if os.name == "nt":
        try:
            pre = manifest_path.lstat()
        except FileNotFoundError:  # absent: unsegmented transcript has no manifest sidecar
            _note_manifest_absent(path)
            return None
        if not stat.S_ISREG(pre.st_mode) or pre.st_nlink != 1:
            raise NoFollowPathError(f"transcript manifest must be a regular single-link file: {manifest_path}")
    try:
        fd = os.open(manifest_path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    except FileNotFoundError:  # absent: unsegmented transcript has no manifest sidecar
        _note_manifest_absent(path)
        return None
    try:
        if path.parent.is_symlink():
            raise NoFollowPathError(f"transcript parent directory must not be a symlink: {path.parent}")
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise NoFollowPathError(f"transcript manifest must be a regular single-link file: {manifest_path}")
        if info.st_size > 65536:
            raise ValueError("transcript manifest exceeds 65536 byte bound")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536 + 1 - total)
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > 65536:
                raise ValueError("transcript manifest exceeds 65536 byte bound")
            chunks.append(chunk)
    finally:
        os.close(fd)
# 每个热分卷的派生 SQLite 页数换算为最多 64 MiB，超限回到规范 JSONL 核验。
_HOT_INDEX_MAX_BYTES = 64 * 1024 * 1024
# 分块证明只保存固定大小的摘要；原 SHA-256 和行数仍随轮转清单一起封印。
_FRONTIER_CHUNK_BYTES = 4096


# 索引只保存去重地址、原行摘要和已验证热前缀的 SHA-256 状态。原 JSONL 始终是权威。
@dataclass
class _TranscriptDedupeIndex:
    source: tuple
    scanned_offset: int
    prefix: object
    trusted: bool
    key_offsets: OrderedDict
    historical_seen: bytearray


_DEDUPE_INDEX_CACHE: OrderedDict[str, _TranscriptDedupeIndex] = OrderedDict()
_DEDUPE_FILE_LOCKS = WeakValueDictionary()
_DEDUPE_INDEX_LOCK = threading.Lock()


def _dedupe_file_lock(cache_key: str) -> threading.Lock:
    # 活跃调用持有强引用，目录或缓存淘汰不会让两个调用同时操作同一路径。
    with _DEDUPE_INDEX_LOCK:
        lock = _DEDUPE_FILE_LOCKS.get(cache_key)
        if lock is None:
            lock = _DEDUPE_FILE_LOCKS[cache_key] = threading.Lock()
        return lock


def _publish_dedupe_index(cache_key, index):
    with _DEDUPE_INDEX_LOCK:
        _DEDUPE_INDEX_CACHE[cache_key] = index
        while len(_DEDUPE_INDEX_CACHE) > _MAX_DEDUPE_INDEX_FILES:
            _DEDUPE_INDEX_CACHE.popitem(last=False)


def _source_generation(status, changed_ns):
    return (*cache_stat_signature(status), status.st_mode, status.st_nlink, changed_ns)


def _descriptor_generation(handle):
    status = os.fstat(handle.fileno())
    return _source_generation(status, file_descriptor_change_ns(handle.fileno(), status))


def _path_generation(path):
    status, changed = file_identity_snapshot(path)
    return _source_generation(status, changed)


def _generation_anchor(source):
    changed = source[-1]
    if changed is not None:
        signature = source[:5]
        return transcript_generation.observe(signature, transcript_generation.ctime_settled(
            (*signature[:4], changed)))
    return None


def message_source_changed(thread_id: str, message: str, *, invariant: str) -> DataCorruptionError:
    return DataCorruptionError(message, record_family="conversation.messages",
                               invariant=invariant, record_key=f"thread:{thread_id}" if thread_id else "")


# LLM: 超预算不代表canonical损坏；调用方按error_type处理，不能跳行、推进游标或当作空页结束。
# 类用途: 明确区分单行超过本次读取预算与JSON损坏，原文件保持可读。
class MessagePageBudgetExceeded(RecoverableRuntimeError):
    category = "resource_limit"


# 待续读片的条数上限。每条只保存两个清单摘要及一份位置。
_PENDING_READ_MAX_ENTRIES = 256
# 已放弃的读片在后续访问时有界释放，正式消息和消费 ID 的生命周期独立。
_PENDING_READ_TTL_SECONDS = 300


class _PendingReads:
    def __init__(self):
        self.entries = OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self.lock:
            while self.entries:
                first = next(iter(self.entries))
                if self.entries[first][0] + _PENDING_READ_TTL_SECONDS > now:
                    break
                del self.entries[first]
            entry = self.entries.get(key)
            if entry is not None:
                self.entries.move_to_end(key)
                self.entries[key] = (now, entry[1])
                return entry[1]
        return None

    def finish(self, key, previous, state):
        with self.lock:
            entry = self.entries.get(key)
            if (entry[1] if entry is not None else None) is not previous:
                return
            if state is None:
                self.entries.pop(key, None)
            elif entry is not None or len(self.entries) < _PENDING_READ_MAX_ENTRIES:
                # 完成的小文件不占槽；容量满时保留已在验证的旧格式 SHA 上下文。
                self.entries[key] = (time.monotonic(), state)
                self.entries.move_to_end(key)


_pending_reads = _PendingReads()


class MessageReadDeferred(Exception):
    """本片字节/时间未借到，不是损坏或EOF，原消费者可从同一位置续办。"""

    def __init__(self, message="", *, reason=""):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class ColdSegmentObservation:
    parts: tuple[str, ...]
    stat: os.stat_result
    parents: tuple
    changed_ns: int | None
    start: int
    end: int


# LLM: 只检查物理LF与当前描述符长度，不能证明文件未被等长改写；调用方依赖canonical append-only合同。
# 函数用途: 校验字节位置是文件内完整记录边界，不读取或解释整行正文。
def _validate_boundary(handle: BinaryIO, offset: int, size: int) -> None:
    if offset < 0 or offset > size:
        raise DataCorruptionError("message cursor exceeds canonical transcript")
    if offset:
        handle.seek(offset - 1)
        if handle.read(1) != b"\n":
            raise DataCorruptionError("message cursor is not a complete row boundary")


# LLM: 在一次打开的描述符上冻结物理大小，以64KiB块倒扫完整LF；迟到追加留给下一快照，半行不取得覆盖。
# 函数用途: 找到此次扫描可用的最后完整记录位置，内存不随巨大未完成尾行增长。
def complete_message_offset(path: Path) -> int:
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return 0
    with handle:
        return complete_jsonl_end(handle, handle.seek(0, 2))


# LLM: canonical分页和来源扫描共用严格UTF8解析；数值溢出及错误身份归数据损坏，仅来源扫描显式跳Unicode空白。
# 函数用途: 将一条完整原字节消息解析为本线程记录，不修改正文、元数据或持久状态。
def _message_from_line(line: bytes, thread_id: str, *, skip_blank: bool = False) -> MessageLogEntry | None:
    try:
        text = line.decode("utf-8")
        if skip_blank and not text.strip():
            return None
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("message row must be a JSON object")
        entry = MessageLogEntry.from_dict(raw)
    except (ValueError, TypeError, UnicodeError, OverflowError) as exc:
        # 两类拒绝同文案同状态，只用不变量区分：此处是行本身解不开（UTF-8/JSON 对象/消息模式）。
        raise DataCorruptionError("invalid canonical message row", record_family="conversation.messages",
                                  invariant="decodable_message_row", record_key=f"thread:{thread_id}") from exc
    if entry.thread_id != thread_id:
        # 行完好但属于别的线程：线程身份不符。
        raise DataCorruptionError("invalid canonical message row", record_family="conversation.messages",
                                  invariant="row_thread_identity", record_key=f"thread:{thread_id}")
    return entry


# LLM: through只限定同canonical文件的读取范围，不授予摘要覆盖；max_bytes限制物理页与单行，错误由Store包装。
# 函数用途: 读取一页完整消息；页内放不下的下一行留待下页，第一行超限则显式拒绝而不无限空转。
def read_message_page(
    path: Path, thread_id: str, *, after: int, limit: int,
    through: int | None, max_bytes: int | None,
) -> tuple[list[MessageLogEntry], int]:
    if through is not None and (type(through) is not int or through < after):
        raise ValueError("through must be an integer at or after the cursor")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
        raise ValueError("max_bytes must be a positive integer")
    entries: list[MessageLogEntry] = []
    cursor = after
    try:
        handle = TranscriptReader(path)
    except FileNotFoundError:
        if after == 0 and through in (None, 0):
            return [], after
        raise
    with handle:
        size = handle.seek(0, 2)
        _validate_boundary(handle, after, size)
        end = through
        if end is None:
            end = complete_jsonl_end(handle, size) if max_bytes is not None else size
        if end < after:
            raise DataCorruptionError("canonical transcript ends before the message cursor")
        if through is not None:
            _validate_boundary(handle, end, size)
        handle.seek(after)
        while cursor < end and len(entries) < max(1, min(1000, int(limit))):
            remaining = end - cursor if max_bytes is None else min(end - cursor, max_bytes - (cursor - after))
            if remaining == 0:
                break
            line = handle.readline(min(end - cursor, remaining + 1))
            if len(line) > remaining:
                if not entries:
                    raise MessagePageBudgetExceeded("canonical message row exceeds page byte budget")
                break
            if not line.endswith(b"\n"):
                if through is not None or max_bytes is not None or handle.tell() < end:
                    raise DataCorruptionError("canonical transcript truncated during page read")
                break
            entry = _message_from_line(line, thread_id)
            entries.append(entry)
            cursor = handle.tell()
    return entries, cursor


# LLM: 不包装UTF8、JSON及model异常，Unicode空白沿原语义跳过；未终止LF在解码之前拒绝。
# 函数用途: 按去重扫描原合同解析一条完整原始消息行。
def _dedupe_message_from_line(line: bytes) -> MessageLogEntry | None:
    if not line:
        raise DataCorruptionError("canonical transcript truncated during dedupe scan")
    if not line.endswith(b"\n"):
        raise DataCorruptionError("canonical transcript has an incomplete final row")
    text = line.decode("utf-8")
    return MessageLogEntry.from_dict(json.loads(text)) if text.strip() else None


def _dedupe_tail_anchor(handle: BinaryIO, offset: int) -> tuple[int, bytes]:
    """位置索引用尾块快速否定旧水位，完整前缀仍由位置索引自身核验。"""
    start = max(0, offset - 65536)
    handle.seek(start)
    return start, hashlib.blake2b(handle.read(offset - start), digest_size=16).digest()


def _dedupe_index_matches(handle, index: _TranscriptDedupeIndex, source, end: int) -> bool:
    if index.source[:2] != source[:2] or not 0 < index.scanned_offset <= end:
        return False
    if index.trusted and source == index.source:
        # 同代次只核边界与命中行，不重读旧前缀。
        handle.seek(index.scanned_offset - 1)
        return handle.read(1) == b"\n"
    # 未登记的变化须重新证明整个旧前缀。固定块读取，正文不进入缓存。
    handle.seek(0)
    digest = hashlib.sha256()
    remaining = index.scanned_offset
    while remaining:
        block = handle.read(min(65536, remaining))
        if not block:
            return False
        digest.update(block)
        remaining -= len(block)
    return digest.digest() == index.prefix.digest()


def _indexed_dedupe_message(handle: BinaryIO, key: str, address) -> MessageLogEntry | None:
    start, length, digest = address
    handle.seek(start)
    line = handle.read(length)
    if len(line) != length or hashlib.sha256(line).digest() != digest:
        return None
    try:
        entry = _dedupe_message_from_line(line)
    except (DataCorruptionError, ValueError, TypeError, AttributeError, OverflowError):
        return None
    if entry is not None and not is_display_checkpoint(entry) and str(entry.metadata.get("dedupe_key") or "").strip() == key:
        return entry
    return None


# LLM: 与cursor_cache.note_seen使用同一三探针算法；只读位图，不复制整份历史过滤器或修改覆盖事实。
# 函数用途: 查询一个历史键是否可能存在，阳性必须回磁盘核实。
def _dedupe_seen(seen: bytes | bytearray, key: str) -> bool:
    digest = hashlib.blake2b(key.encode("utf-8", "surrogatepass"), digest_size=12).digest()
    indexes = (int.from_bytes(digest[i:i + 4], "little") % (len(seen) * 8) for i in (0, 4, 8))
    return all(seen[index // 8] & (1 << (index % 8)) for index in indexes)


# LLM: 历史阳性只按原字节地址验证，不依据Bloom直接判重；完整消费给定前缀防首匹配掩盖后续坏行，退出恢复扫描位置。
# 函数用途: 找到历史键的首地址，供Bloom阳性验证及重新进入recent使用。
def _historical_dedupe_address(handle: BinaryIO, key: str, end: int) -> tuple[int, int, bytes] | None:
    resume, found = handle.tell(), None
    try:
        handle.seek(0)
        while handle.tell() < end:
            start = handle.tell()
            raw = handle.readline(end - start)
            row = _dedupe_message_from_line(raw)
            if (found is None and row is not None and not is_display_checkpoint(row)
                    and str(row.metadata.get("dedupe_key") or "").strip() == key):
                found = start, len(raw), hashlib.sha256(raw).digest()
        return found
    finally:
        handle.seek(resume)


# LLM: 传入地址已被证明是首出现；旧键重新活跃时可回recent，淘汰进入Bloom，过滤器不删除位。
# 函数用途: 保持最近16384个精确键及首地址，超过阈值不销毁缓存。
def _promote_dedupe_key(offsets: OrderedDict, seen: bytearray, key: str, address: tuple[int, int, bytes]) -> None:
    offsets[key] = address
    offsets.move_to_end(key)
    if len(offsets) > _MAX_DEDUPE_KEYS_PER_FILE:
        old, _address = offsets.popitem(last=False)
        note_seen(seen, old)


# LLM: 历史Bloom阳性先核首地址再入recent；假阳性新键也正常进入，不能把当前重复行覆盖旧首地址。
# 函数用途: 扫描一条键后更新真实recent集合及历史位图。
def _remember_dedupe_key(handle, offsets: OrderedDict, seen: bytearray, key: str, address: tuple[int, int, bytes]) -> None:
    if not key:
        return
    if key in offsets:
        offsets.move_to_end(key)
        return
    if _dedupe_seen(seen, key):
        address = _historical_dedupe_address(handle, key, address[0]) or address
    _promote_dedupe_key(offsets, seen, key, address)


# LLM: 固定EOF前所有新行必须校验，命中也不提前返回；空白入摘要，Bloom只保存被淘汰键，不限制扫描覆盖。
# 函数用途: 单遍增量校验新尾、更新摘要与混合键表，保留首匹配。
def _scan_dedupe_tail(handle: BinaryIO, end: int, key: str, key_offsets: OrderedDict,
                      existing: MessageLogEntry | None, hasher, seen: bytearray) -> MessageLogEntry | None:
    while handle.tell() < end:
        start = handle.tell()
        line = handle.readline(end - start)
        entry = _dedupe_message_from_line(line)
        hasher.update(line)
        if entry is None or is_display_checkpoint(entry):
            continue
        row_key = str(entry.metadata.get("dedupe_key") or "").strip()
        if row_key:
            _remember_dedupe_key(handle, key_offsets, seen, row_key,
                                 (start, len(line), hashlib.sha256(line).digest()))
        if existing is None and row_key == key:
            existing = entry
    return existing


_DEDUPE_SWITCH_META_KEY = "fc120.message_dedupe.switched"
_switched_dedupe_owners: set[str] = set()
_reconciled_dedupe_owners: set[str] = set()
_dedupe_close_hook_registered = False


def _clear_switched_dedupe_owners(root: Path | None) -> None:
    if root is None:
        _switched_dedupe_owners.clear()
        _reconciled_dedupe_owners.clear()
        return
    key = str(Path(root))
    _switched_dedupe_owners.discard(key)
    _reconciled_dedupe_owners.discard(key)


def _register_dedupe_close_hook() -> None:
    global _dedupe_close_hook_registered
    if not _dedupe_close_hook_registered:
        from ..user_space import kept_files

        kept_files.register_close_hook(_clear_switched_dedupe_owners)
        _dedupe_close_hook_registered = True


def is_owner_message_dedupe_marked(owner_root: Path) -> bool:
    _register_dedupe_close_hook()
    key = str(owner_root)
    if key in _switched_dedupe_owners:
        return True
    from ..user_space import kept_files

    db_path = kept_files.db_path_for_root(owner_root, "user")
    if not os.path.exists(db_path):
        return False
    with kept_files._borrow_read_connection(owner_root, "user", writable_hint=False) as conn:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='metadata' LIMIT 1"
        ).fetchone()
        if has_table is None:
            return False
        row = conn.execute(
            "SELECT value FROM metadata WHERE key=?", (_DEDUPE_SWITCH_META_KEY,),
        ).fetchone()
        marked = row is not None and str(row[0]) == "1"
    if marked:
        _switched_dedupe_owners.add(key)
    return marked


def _iter_owner_legacy_dedupe_dbs(owner_root: Path) -> list[tuple[str, Path]]:
    from ..user_space.kept_file_families import _valid_wildcard_value

    message_dirs: list[tuple[str, Path]] = []
    primary = owner_root / "conversations" / "messages"
    if primary.is_dir():
        message_dirs.append(("conversations/messages", primary))
    ws_root = owner_root / "workspace" / "runtime" / "workspaces"
    if ws_root.is_dir():
        try:
            with os.scandir(ws_root) as entries:
                ws_names = sorted(
                    entry.name
                    for entry in entries
                    if _valid_wildcard_value(entry.name) and entry.is_dir(follow_symlinks=False)
                )
        except FileNotFoundError:  # absent: workspaces directory removed concurrently
            ws_names = []
        for ws_name in ws_names:
            candidate = ws_root / ws_name / "conversations" / "messages"
            if candidate.is_dir():
                message_dirs.append((f"workspace/runtime/workspaces/{ws_name}/conversations/messages", candidate))
    found: list[tuple[str, Path]] = []
    for prefix, msg_dir in message_dirs:
        try:
            with os.scandir(msg_dir) as entries:
                names = sorted(
                    entry.name
                    for entry in entries
                    if entry.name.startswith(".")
                    and entry.name.endswith(".jsonl.dedupe.sqlite3")
                    and len(entry.name) > len(".jsonl.dedupe.sqlite3") + 1
                    and entry.is_file(follow_symlinks=False)
                )
        except FileNotFoundError:  # absent: messages directory removed concurrently
            continue
        for name in names:
            hot_name = name[1 : -len(".dedupe.sqlite3")]
            found.append((f"{prefix}/{hot_name}", msg_dir / name))
    return found


def _read_legacy_dedupe_snapshot(db_path: Path) -> dict | None:
    try:
        info = db_path.lstat()
    except FileNotFoundError:  # absent: legacy dedupe db removed concurrently
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None
    uri = db_path.absolute().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            rotations = (
                conn.execute(
                    "SELECT new_identity,old_identity,old_source,new_source,old_token,old_origin,"
                    "new_token,old_layout,new_layout FROM transcript_rotation_lineage"
                ).fetchall()
                if "transcript_rotation_lineage" in tables
                else []
            )
            hot_gen = (
                conn.execute("SELECT token,origin,source,layout FROM hot_generation WHERE id=1").fetchone()
                if "hot_generation" in tables
                else None
            )
            head = (
                conn.execute("SELECT slot,source FROM dedupe_head WHERE id=1").fetchone()
                if "dedupe_head" in tables
                else None
            )
            build = (
                conn.execute("SELECT slot,source,offset FROM dedupe_build WHERE id=1").fetchone()
                if "dedupe_build" in tables
                else None
            )
            frontiers = (
                conn.execute("SELECT slot,identity,offset,lines,chain FROM frontier").fetchall()
                if "frontier" in tables
                else []
            )
            rows = (
                conn.execute("SELECT slot,key,start,size,digest FROM dedupe_rows").fetchall()
                if "dedupe_rows" in tables
                else []
            )
    except sqlite3.DatabaseError as exc:
        logger.warning("TRANSCRIPT_LEGACY_DEDUPE_SKIPPED path=%s error=%s", db_path, exc)
        return {"status": "corrupt", "error": type(exc).__name__}
    return {
        "status": "ok",
        "rotations": rotations,
        "hot_gen": hot_gen,
        "head": head,
        "build": build,
        "frontiers": frontiers,
        "rows": rows,
    }


def _import_legacy_dedupe_into_tx(conn: sqlite3.Connection, transcript_key: str, snap: dict) -> None:
    for rot in snap["rotations"]:
        conn.execute(
            "INSERT OR IGNORE INTO message_dedupe_rotations("
            "transcript_key,new_identity,old_identity,old_source,new_source,"
            "old_token,old_origin,new_token,old_layout,new_layout) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (transcript_key, *rot),
        )
    existing_gen = conn.execute(
        "SELECT 1 FROM message_dedupe_state WHERE transcript_key=? AND kind='hot_gen'",
        (transcript_key,),
    ).fetchone()
    if snap["hot_gen"] is not None and existing_gen is None:
        token, origin, source, layout = snap["hot_gen"]
        conn.execute(
            "INSERT OR REPLACE INTO message_dedupe_state("
            "transcript_key,kind,token,origin_json,source_json,layout) VALUES (?,'hot_gen',?,?,?,?)",
            (transcript_key, token, origin, source, layout),
        )
    existing_head = conn.execute(
        "SELECT 1 FROM message_dedupe_state WHERE transcript_key=? AND kind='head'",
        (transcript_key,),
    ).fetchone()
    if snap["head"] is not None and existing_head is None:
        slot, source = snap["head"]
        conn.execute(
            "INSERT OR REPLACE INTO message_dedupe_state(transcript_key,kind,slot,source_json) "
            "VALUES (?,'head',?,?)",
            (transcript_key, int(slot), source),
        )
        for row_slot, key_blob, start_off, byte_sz, digest_blob in snap["rows"]:
            conn.execute(
                "INSERT OR IGNORE INTO message_dedupe("
                "transcript_key,slot,key_digest,start_offset,byte_size,row_digest) "
                "VALUES (?,?,?,?,?,?)",
                (transcript_key, int(row_slot), bytes(key_blob), int(start_off), int(byte_sz), bytes(digest_blob)),
            )
    if snap["build"] is not None and existing_head is None:
        b_slot, b_source, b_offset = snap["build"]
        conn.execute(
            "INSERT OR IGNORE INTO message_dedupe_state(transcript_key,kind,slot,source_json,offset_bytes) "
            "VALUES (?,'build',?,?,?)",
            (transcript_key, int(b_slot), b_source, int(b_offset)),
        )
    for f_slot, f_ident, f_offset, f_lines, f_chain in snap["frontiers"]:
        conn.execute(
            "INSERT OR IGNORE INTO message_dedupe_state("
            "transcript_key,kind,slot,source_json,offset_bytes,lines,chain) "
            "VALUES (?,?,?,?,?,?,?)",
            (transcript_key, f"frontier:{int(f_slot)}", int(f_slot), f_ident, int(f_offset), int(f_lines), bytes(f_chain)),
        )


def _unlink_legacy_dedupe_db(db_path: Path) -> None:
    hot_name = db_path.name[1 : -len(".dedupe.sqlite3")]
    hot_path = db_path.with_name(hot_name)
    for candidate in (*legacy_dedupe_sqlite_paths(hot_path), db_path.with_name(db_path.name + ".lock")):
        try:
            candidate.unlink()
        except FileNotFoundError:  # absent: legacy dedupe sidecar not present
            pass


def switch_owner_message_dedupe(owner_root: Path, *, crash_hook=None) -> int:
    """单写事务切换 owner 消息去重库：查标记 -> 读旧库 -> 导入 -> 写标记 -> 提交 -> 删旧库。"""
    from ..user_space import kept_files

    _register_dedupe_close_hook()
    owner_root = Path(owner_root)
    key = str(owner_root)
    discovered = _iter_owner_legacy_dedupe_dbs(owner_root)
    snapshots: list[tuple[str, Path, dict | None]] = [
        (tkey, db_file, _read_legacy_dedupe_snapshot(db_file)) for tkey, db_file in discovered
    ]
    already_marked = False
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        row = conn.execute(
            "SELECT value FROM metadata WHERE key=?", (_DEDUPE_SWITCH_META_KEY,),
        ).fetchone()
        if row is not None and str(row[0]) == "1":
            already_marked = True
        else:
            for tkey, _db_file, snap in snapshots:
                if snap is not None and snap.get("status") == "ok":
                    _import_legacy_dedupe_into_tx(conn, tkey, snap)
            if crash_hook is not None:
                crash_hook("after_import")
            conn.execute(
                "INSERT OR REPLACE INTO metadata(key, value) VALUES (?, '1')",
                (_DEDUPE_SWITCH_META_KEY,),
            )
    _switched_dedupe_owners.add(key)
    if already_marked:
        if key not in _reconciled_dedupe_owners:
            _reconcile_owner_message_dedupe(owner_root)
        return 0
    _reconciled_dedupe_owners.add(key)
    if crash_hook is not None:
        crash_hook("before_unlink")
    for _tkey, db_file, snap in snapshots:
        if snap is None or snap.get("status") == "ok":
            _unlink_legacy_dedupe_db(db_file)
    return len(snapshots)


def _reconcile_owner_message_dedupe(owner_root: Path) -> None:
    from ..user_space import kept_files

    key = str(owner_root)
    _reconciled_dedupe_owners.add(key)
    discovered = _iter_owner_legacy_dedupe_dbs(owner_root)
    if not discovered:
        return
    snapshots = [(tkey, db_file, _read_legacy_dedupe_snapshot(db_file)) for tkey, db_file in discovered]
    with kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        for tkey, _db_file, snap in snapshots:
            if snap is not None and snap.get("status") == "ok":
                _import_legacy_dedupe_into_tx(conn, tkey, snap)
    for _tkey, db_file, snap in snapshots:
        if snap is None or snap.get("status") == "ok":
            _unlink_legacy_dedupe_db(db_file)


def ensure_owner_message_dedupe(owner_root: Path, *, for_write: bool = True) -> bool:
    from ..user_space import kept_files

    _register_dedupe_close_hook()
    key = str(owner_root)
    can_write = kept_files.is_writable_process() or kept_files.is_enabled(owner_root, scope="user")
    if key in _switched_dedupe_owners:
        if can_write and key not in _reconciled_dedupe_owners:
            _reconcile_owner_message_dedupe(owner_root)
        return True
    if is_owner_message_dedupe_marked(owner_root):
        if can_write and key not in _reconciled_dedupe_owners:
            _reconcile_owner_message_dedupe(owner_root)
        return True
    if not can_write:
        return False
    if not for_write and not _iter_owner_legacy_dedupe_dbs(owner_root):
        return True
    switch_owner_message_dedupe(owner_root)
    return True


@contextmanager
def owner_message_write_transaction(path: Path, *, durable: bool = False):
    """在首次切换完成后进入 owner runtime.db 写事务，供追加、去重登记和网关历史同事务提交。"""
    resolved = resolve_transcript_owner_dedupe(path)
    if resolved is None:
        yield None
        return
    owner_root, _transcript_key = resolved
    if not ensure_owner_message_dedupe(owner_root, for_write=True):
        yield None
        return
    from ..user_space import kept_files

    with kept_files.transaction(owner_root, scope="user", durable=durable) as conn:
        yield conn


def _active_owner_dedupe_target(path: Path, *, for_write: bool = False) -> tuple[Path, str] | None:
    resolved = resolve_transcript_owner_dedupe(path)
    if resolved is None:
        return None
    if not ensure_owner_message_dedupe(resolved[0], for_write=for_write):
        return None
    return resolved


class _RuntimeDedupeAdapter:
    """兼容直接通过 _hot_dedupe_db 操作旧表名的单测，底层直连 owner runtime.db 对应 transcript_key。"""

    def __init__(self, conn: sqlite3.Connection, transcript_key: str) -> None:
        self._conn = conn
        self._tkey = transcript_key

    def execute(self, sql: str, params: tuple = ()):
        normalized = " ".join(sql.strip().split())
        if normalized.startswith("UPDATE transcript_rotation_lineage SET "):
            suffix = normalized[len("UPDATE transcript_rotation_lineage ") :]
            if " WHERE " in suffix:
                return self._conn.execute(
                    f"UPDATE message_dedupe_rotations {suffix} AND transcript_key=?",
                    (*params, self._tkey),
                )
            return self._conn.execute(
                f"UPDATE message_dedupe_rotations {suffix} WHERE transcript_key=?",
                (*params, self._tkey),
            )
        if "name='frontier'" in normalized and normalized.startswith("SELECT 1 FROM sqlite_"):
            return self._conn.execute(
                "SELECT 1 FROM message_dedupe_state WHERE transcript_key=? AND kind GLOB 'frontier:*' LIMIT 1",
                (self._tkey,),
            )
        if normalized == "SELECT offset FROM frontier WHERE slot=0":
            return self._conn.execute(
                "SELECT offset_bytes FROM message_dedupe_state WHERE transcript_key=? AND kind='frontier:0'",
                (self._tkey,),
            )
        if normalized == "UPDATE frontier SET chain=zeroblob(32) WHERE slot=0":
            return self._conn.execute(
                "UPDATE message_dedupe_state SET chain=zeroblob(32) WHERE transcript_key=? AND kind='frontier:0'",
                (self._tkey,),
            )
        return self._conn.execute(sql, params)


@contextmanager
def _hot_dedupe_db(path: Path, *, create=False, read_only=False):
    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    from ..io.sqlite_probe import require_plain_sqlite_files
    from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth

    if not _plain_hot_source(_path_generation(path)):
        raise OSError("热消息源必须是普通单链接文件")
    target = _active_owner_dedupe_target(path, for_write=not read_only)
    if target is not None:
        from ..user_space import kept_files

        owner_root, tkey = target
        if read_only:
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                yield _RuntimeDedupeAdapter(conn, tkey)
        else:
            with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
                yield _RuntimeDedupeAdapter(conn, tkey)
        return
    db = legacy_dedupe_sqlite_paths(path)[0]
    try:
        require_plain_sqlite_files(db, beneath=path.parent)
    except FileNotFoundError:
        if not create:
            raise
        ensure_private_sqlite_birth(db)
        require_plain_sqlite_files(db, beneath=path.parent)
    with closing(connect_projection_sqlite(db, budgeted=True, read_only=read_only, timeout=0)) as conn, conn:
        if not read_only:
            page_bytes = conn.execute("PRAGMA page_size").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count={_HOT_INDEX_MAX_BYTES // page_bytes}")
            conn.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
        if create:
            # 822真实子代理读文件：已是模式2的消息去重库重复设置，仍多交一笔写事务。
            if conn.execute("PRAGMA auto_vacuum").fetchone()[0] != 2:
                conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("CREATE TABLE IF NOT EXISTS dedupe_head (id INTEGER PRIMARY KEY CHECK(id=1), "
                         "slot INTEGER NOT NULL, source TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS dedupe_build (id INTEGER PRIMARY KEY CHECK(id=1), "
                         "slot INTEGER NOT NULL, source TEXT NOT NULL, offset INTEGER NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS dedupe_rows (slot INTEGER NOT NULL, key BLOB NOT NULL, "
                         "start INTEGER NOT NULL, size INTEGER NOT NULL, digest BLOB NOT NULL, "
                         "PRIMARY KEY(slot,key)) WITHOUT ROWID")
        yield conn


def _plain_hot_source(source):
    return source is not None and stat.S_ISREG(source[5]) and source[6] == 1


def _settled_hot_source(source):
    return (_plain_hot_source(source) and source[-1] is not None
            and all(cache_entry_trustworthy(value) for value in (source[3], source[4], source[-1])))


@dataclass(frozen=True)
class HotReadFence:
    source: tuple
    lineage: str | None = None
    origin: tuple | None = None
    manifest_stamp: tuple | None = None

    @property
    def trusted(self):
        return (self.lineage is not None and self.source[-1] is not None and self.source[-1] % 1_000_000_000 != 0
                or _settled_hot_source(self.source))

    def accepts(self, source, lineage):
        if self.source == source:
            return self.trusted and (lineage is None or self.lineage == lineage)
        return (self.trusted and self.lineage is not None and self.source[:2] == source[:2]
                and self.source[5:7] == source[5:7] and self.source[2] > source[2]
                and (self.lineage == lineage or (lineage is None and self.origin == source)))


def _read_hot_generation_row(path: Path) -> tuple | None:
    target = _active_owner_dedupe_target(path)
    if target is not None:
        from ..user_space import kept_files

        owner_root, tkey = target
        db_path = kept_files.db_path_for_root(owner_root, "user")
        if not os.path.exists(db_path):
            return None
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            return conn.execute(
                "SELECT token,origin_json,source_json,layout FROM message_dedupe_state "
                "WHERE transcript_key=? AND kind='hot_gen'",
                (tkey,),
            ).fetchone()
    with _hot_dedupe_db(path, read_only=True) as conn:
        return conn.execute("SELECT token,origin,source,layout FROM hot_generation WHERE id=1").fetchone()


def _hot_fence_locked(path, handle, layout):
    fence = _metadata_hot_fence(path, handle)
    source = fence.source
    try:
        row = _read_hot_generation_row(path)
        if (row is not None and row[2:] == (dumps(source), dumps(layout))
                and isinstance(row[0], str) and len(row[0]) == 32):
            origin = json.loads(row[1])
            if isinstance(origin, list) and (len(origin) == len(source) or not origin and layout is None):
                return replace(fence, lineage=row[0], origin=tuple(origin))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        pass
    return fence


def _metadata_hot_fence(path, handle):
    source = _descriptor_generation(handle)
    if source[-1] is None:
        raise MessageReadDeferred("hot transcript descriptor change time is unavailable",
                                  reason="source_identity_unavailable")
    if not _plain_hot_source(source):
        raise MessageReadDeferred("hot transcript descriptor is not regular single-link", reason="source_changed")
    try:
        located = _optional_hot_source(path)
    except NoFollowPathError as exc:
        raise MessageReadDeferred("hot transcript path identity could not be verified", reason="source_changed") from exc
    if located != source:
        raise MessageReadDeferred("hot transcript path or descriptor changed", reason="source_changed")
    manifest_stamp = _hot_manifest_stamp(path)
    # 路径快照使用另一个句柄，采样后原句柄仍可能发生等长改写。末次核对使用原句柄的同源时钟。
    final = _descriptor_generation(handle)
    if final[-1] is None:
        raise MessageReadDeferred("hot transcript descriptor change time is unavailable",
                                  reason="source_identity_unavailable")
    if final != source:
        raise MessageReadDeferred("hot transcript descriptor changed after path snapshot", reason="source_changed")
    return HotReadFence(source, manifest_stamp=manifest_stamp)


def _hot_manifest_stamp(path):
    if manifest_absent_in_settled_dir(path):
        return None
    try:
        return cache_stat_signature(path.with_suffix(".manifest.json").lstat())
    except FileNotFoundError:  # absent: unsegmented transcript has no manifest sidecar
        _note_manifest_absent(path)
        return None


def hot_read_fence(path, handle, layout, *, previous=None):
    """正文在锁外读取。热源有变化时才借原消息锁读取已发表追加代次。"""
    observed = _metadata_hot_fence(path, handle)
    if previous is not None and (observed.source, observed.manifest_stamp) == (
            previous.source, previous.manifest_stamp):
        return previous
    key = (os.path.abspath(path), layout)
    registered = _HOT_APPEND_GENERATIONS.get(key)
    if registered is not None and observed.source == registered.source:
        return replace(registered, manifest_stamp=observed.manifest_stamp)
    if _active_owner_dedupe_target(path) is None and not legacy_dedupe_sqlite_paths(path)[0].exists():
        return observed
    try:
        with locked_transcript_path(path, blocking=False):
            return _hot_fence_locked(path, handle, layout)
    except BlockingIOError:  # keep: concurrent writer owns in-process transcript lock; caller falls back to observed fence
        # 例如归档在同一把锁内检查整理进度；此支不碰派生库。
        return observed


def _advance_hot_generation_runtime(conn: sqlite3.Connection, tkey: str, before, after, layout):
    current = conn.execute(
        "SELECT token,origin_json,source_json,layout FROM message_dedupe_state "
        "WHERE transcript_key=? AND kind='hot_gen'",
        (tkey,),
    ).fetchone()
    encoded_layout = dumps(layout)
    if (
        before is not None
        and before[-1] is not None
        and before[-1] % 1_000_000_000
        and after[-1] != before[-1]
        and before[5:7] == after[5:7]
        and current is not None
        and current[2:] == (dumps(before), encoded_layout)
    ):
        token, origin = current[:2]
    else:
        token = uuid4().hex
        if before is None and layout is None:
            origin = dumps(())
        else:
            origin = dumps(before if _settled_hot_source(before) and before[5:7] == after[5:7] else after)
    conn.execute(
        "INSERT OR REPLACE INTO message_dedupe_state("
        "transcript_key,kind,token,origin_json,source_json,layout) VALUES (?,'hot_gen',?,?,?,?)",
        (tkey, token, origin, dumps(after), encoded_layout),
    )
    return HotReadFence(after, token, tuple(json.loads(origin)))


def _rotation_generation_runtime(conn: sqlite3.Connection, tkey: str, source, layout):
    record = conn.execute(
        "SELECT token,origin_json,source_json,layout FROM message_dedupe_state "
        "WHERE transcript_key=? AND kind='hot_gen'",
        (tkey,),
    ).fetchone()
    if record is None or record[2:] != (dumps(source), dumps(layout)) or not _valid_rotation_token(record[0]):
        return None, None
    return record[:2]


def _ensure_hot_generation_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS hot_generation (id INTEGER PRIMARY KEY CHECK(id=1), "
                 "token TEXT NOT NULL, origin TEXT NOT NULL, source TEXT NOT NULL, layout TEXT NOT NULL)")


def _advance_hot_generation(conn, before, after, layout):
    _ensure_hot_generation_table(conn)
    current = conn.execute("SELECT token,origin,source,layout FROM hot_generation WHERE id=1").fetchone()
    encoded_layout = dumps(layout)
    # 已登记末态必须完整吻合。粗时钟文件系统不以同一秒的元数据为跨写入证明。
    if (before is not None and before[-1] is not None and before[-1] % 1_000_000_000
            and after[-1] != before[-1] and before[5:7] == after[5:7]
            and current is not None and current[2:] == (dumps(before), encoded_layout)):
        token, origin = current[:2]
    else:
        token = uuid4().hex
        if before is None and layout is None:
            # 空源首次经规范写口创建，没有旧前缀；转录轮转另有布局代次，不能冒用该证明。
            origin = dumps(())
        else:
            origin = dumps(before if _settled_hot_source(before) and before[5:7] == after[5:7] else after)
    conn.execute("INSERT OR REPLACE INTO hot_generation VALUES (1,?,?,?,?)",
                 (token, origin, dumps(after), encoded_layout))
    return HotReadFence(after, token, tuple(json.loads(origin)))


def _rotation_identity(encoded):
    value = json.loads(encoded)
    if (type(value) is not list or len(value) != 4
            or any(type(number) is not int or number < 0 for number in value[:3])
            or type(value[3]) is not str
            or (len(value[3]) != 64 or any(ch not in '0123456789abcdef' for ch in value[3]))
            and (value[2] != 0 or value[3] != '')
            or dumps(value) != encoded):
        raise ValueError("invalid transcript rotation identity")
    return tuple(value)


def _rotation_source_matches(source, identity):
    return (type(source) is list and len(source) == 8
            and all(type(source[field]) is int for field in range(8))
            and tuple(source[:2]) == identity[:2]
            and source[2] >= 0 and _plain_hot_source(source))


def _valid_rotation_token(token):
    return (isinstance(token, str) and len(token) == 32
            and all(ch in '0123456789abcdef' for ch in token))


def _rotation_generation(conn, source, layout):
    record = conn.execute("SELECT token,origin,source,layout FROM hot_generation WHERE id=1").fetchone()
    if (record is None or record[2:] != (dumps(source), dumps(layout))
            or not _valid_rotation_token(record[0])):
        return None, None
    return record[:2]


def cached_append_rotation_token(path: Path, after_source, manifest) -> str | None:
    layout = manifest.get("rotation_id") if manifest else None
    fence = _HOT_APPEND_GENERATIONS.get((os.path.abspath(path), layout))
    if fence is not None and fence.source == after_source and _valid_rotation_token(fence.lineage):
        return fence.lineage
    return None


def transcript_coverage_generation(path: Path, identity: str, stamp: str) -> tuple[str, str | None] | None:
    """从同一规范快照取得可随覆盖水位持久化的追加代次。"""
    try:
        expected = _rotation_identity(identity)
        source = _path_generation(path)
        manifest_stamp = _hot_manifest_stamp(path)
        manifest = transcript_manifest(path) or {}
        if (not _rotation_source_matches(list(source), expected) or dumps(source[2:5]) != stamp
                or (manifest.get('hot_base', 0), manifest.get('chain_sha256', '')) != expected[2:]):
            return None
        layout = manifest.get('rotation_id')
        cached = _HOT_APPEND_GENERATIONS.get((os.path.abspath(path), layout))
        if cached is not None and cached.source == source:
            token, origin = cached.lineage, list(cached.origin or ())
        else:
            row = _read_hot_generation_row(path)
            if (
                row is not None
                and row[2:] == (dumps(source), dumps(layout))
                and _valid_rotation_token(row[0])
            ):
                token, raw_origin = row[:2]
            else:
                token, raw_origin = None, None
            origin = json.loads(raw_origin) if raw_origin is not None else None
        if (not _valid_rotation_token(token) or _path_generation(path) != source
                or _hot_manifest_stamp(path) != manifest_stamp):
            return None
        origin_stamp = dumps(origin[2:5]) if _rotation_source_matches(origin, expected) else None
        return token, origin_stamp
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError,
            DataCorruptionError, MessageReadDeferred):
        return None


def _record_transcript_rotation_runtime(conn: sqlite3.Connection, tkey: str, old_source, new_source, before, after):
    old_layout = before.get("rotation_id") if before else None
    old_base = before["hot_base"] if before else 0
    old_chain = before["chain_sha256"] if before else ""
    old_identity = dumps((*old_source[:2], old_base, old_chain))
    new_identity = dumps((*new_source[:2], after["hot_base"], after["chain_sha256"]))
    old_token, old_origin = _rotation_generation_runtime(conn, tkey, old_source, old_layout)
    generation = _advance_hot_generation_runtime(conn, tkey, None, new_source, after["rotation_id"])
    conn.execute(
        "INSERT OR IGNORE INTO message_dedupe_rotations("
        "transcript_key,new_identity,old_identity,old_source,new_source,"
        "old_token,old_origin,new_token,old_layout,new_layout) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            tkey,
            new_identity,
            old_identity,
            dumps(old_source),
            dumps(new_source),
            old_token,
            old_origin,
            generation.lineage,
            old_layout,
            after["rotation_id"],
        ),
    )
    return generation


def _walk_transcript_rotations_runtime(
    conn: sqlite3.Connection, tkey: str, old_identity, new_identity, source, layout, old_stamp, old_generation
):
    next_token, next_origin = _rotation_generation_runtime(conn, tkey, source, layout)
    old = _rotation_identity(old_identity)
    current = new_identity
    for _ in range(_DEDUPE_PAGE_ROWS):
        if next_token is None:
            return False
        row = conn.execute(
            "SELECT old_identity,old_source,new_source,old_token,old_origin,new_token,old_layout,new_layout "
            "FROM message_dedupe_rotations WHERE transcript_key=? AND new_identity=?",
            (tkey, current),
        ).fetchone()
        if row is None:
            return False
        previous, before_raw, after_raw, prior_token, origin_raw, token, prior_layout, recorded_layout = row
        before, after = json.loads(before_raw), json.loads(after_raw)
        previous_id, current_id = _rotation_identity(previous), _rotation_identity(current)
        delta = current_id[2] - previous_id[2]
        if (
            recorded_layout != layout
            or token != next_token
            or after_raw != next_origin
            or previous_id[0] != current_id[0]
            or previous_id[1] == current_id[1]
            or not _rotation_source_matches(before, previous_id)
            or not _rotation_source_matches(after, current_id)
            or not 0 < delta <= before[2]
            or before[2] - delta != after[2]
            or not after[2] <= source[2]
            or previous_id[2] < old[2]
        ):
            return False
        if previous == old_identity:
            if old_stamp is None or dumps(before[2:5]) == old_stamp:
                return True
            origin = json.loads(origin_raw) if origin_raw is not None else None
            if not _rotation_source_matches(origin, old):
                return False
            if origin[2] <= before[2] and dumps(origin[2:5]) == old_stamp:
                return True
            covered = json.loads(old_stamp)
            return (
                _valid_rotation_token(old_generation)
                and old_generation == prior_token
                and type(covered) is list
                and len(covered) == 3
                and all(type(value) is int for value in covered)
                and origin[2] <= covered[0] <= before[2]
            )
        current, source, layout = previous, before, prior_layout
        next_token, next_origin = prior_token, origin_raw
    return False


def _record_transcript_rotation(conn, old_source, new_source, before, after):
    old_layout = before.get('rotation_id') if before else None
    old_base = before['hot_base'] if before else 0
    old_chain = before['chain_sha256'] if before else ''
    old_identity = dumps((*old_source[:2], old_base, old_chain))
    new_identity = dumps((*new_source[:2], after['hot_base'], after['chain_sha256']))
    # 上一代的追加证明须在登记新热文件前读取。
    _ensure_hot_generation_table(conn)
    old_token, old_origin = _rotation_generation(conn, old_source, old_layout)
    generation = _advance_hot_generation(conn, None, new_source, after['rotation_id'])
    conn.execute(
        "CREATE TABLE IF NOT EXISTS transcript_rotation_lineage ("
        "new_identity TEXT PRIMARY KEY, old_identity TEXT NOT NULL, "
        "old_source TEXT NOT NULL, new_source TEXT NOT NULL, "
        "old_token TEXT, old_origin TEXT, new_token TEXT NOT NULL, "
        "old_layout TEXT, new_layout TEXT NOT NULL) WITHOUT ROWID"
    )
    conn.execute("INSERT OR IGNORE INTO transcript_rotation_lineage VALUES (?,?,?,?,?,?,?,?,?)",
                 (new_identity, old_identity, dumps(old_source), dumps(new_source),
                  old_token, old_origin, generation.lineage, old_layout, after['rotation_id']))
    return generation


def _walk_transcript_rotations(conn, old_identity, new_identity, source, layout, old_stamp, old_generation):
    next_token, next_origin = _rotation_generation(conn, source, layout)
    old = _rotation_identity(old_identity)
    current = new_identity
    for _ in range(_DEDUPE_PAGE_ROWS):
        if next_token is None:
            return False
        row = conn.execute(
            "SELECT old_identity,old_source,new_source,old_token,old_origin,new_token,old_layout,new_layout "
            "FROM transcript_rotation_lineage WHERE new_identity=?", (current,),
        ).fetchone()
        if row is None:
            return False
        previous, before_raw, after_raw, prior_token, origin_raw, token, prior_layout, recorded_layout = row
        before, after = json.loads(before_raw), json.loads(after_raw)
        previous_id, current_id = _rotation_identity(previous), _rotation_identity(current)
        delta = current_id[2] - previous_id[2]
        if (recorded_layout != layout or token != next_token or after_raw != next_origin
                or previous_id[0] != current_id[0] or previous_id[1] == current_id[1]
                or not _rotation_source_matches(before, previous_id)
                or not _rotation_source_matches(after, current_id)
                or not 0 < delta <= before[2] or before[2] - delta != after[2]
                or not after[2] <= source[2] or previous_id[2] < old[2]):
            return False
        # 严格递减的逻辑偏移也排除了环。
        if previous == old_identity:
            if old_stamp is None or dumps(before[2:5]) == old_stamp:
                return True
            origin = json.loads(origin_raw) if origin_raw is not None else None
            if not _rotation_source_matches(origin, old):
                return False
            if origin[2] <= before[2] and dumps(origin[2:5]) == old_stamp:
                return True
            covered = json.loads(old_stamp)
            return (_valid_rotation_token(old_generation) and old_generation == prior_token
                    and type(covered) is list and len(covered) == 3
                    and all(type(value) is int for value in covered)
                    and origin[2] <= covered[0] <= before[2])
        current, source, layout = previous, before, prior_layout
        next_token, next_origin = prior_token, origin_raw
    return False


def _rotation_cold_chain_matches(reader, old, new):
    # 只复验本次跨过的冷段。旧偏移之前的链摘要来自已覆盖的旧布局。
    chain = bytes.fromhex(old[3]) if old[3] else hashlib.sha256(b'').digest()
    offset = old[2]
    while offset < new[2]:
        reader.seek(offset)
        descriptor, raw = reader._segment()
        if descriptor['start'] != offset or not offset < descriptor['end'] <= new[2]:
            return False
        for line in io.BytesIO(raw):
            chain = hashlib.sha256(chain + line).digest()
        offset = descriptor['end']
    return chain.hex() == new[3]


def is_verified_transcript_rotation_predecessor(
    path: Path, old_identity: str, new_identity: str, *, old_stamp: str | None = None,
    old_generation: str | None = None,
) -> bool:
    """只读检查旧覆盖所指的热文件是否经规范轮转搬入当前布局。"""
    try:
        old, new = _rotation_identity(old_identity), _rotation_identity(new_identity)
        if not 0 < new[2] - old[2] <= _HOT_INDEX_MAX_BYTES:
            return False
        manifest_stamp = _hot_manifest_stamp(path)
        with TranscriptReader(path) as reader:
            manifest = reader.manifest
            if (manifest is None or reader.opened_source[:2] != new[:2]
                    or reader.base != new[2] or manifest['chain_sha256'] != new[3]
                    or manifest.get('hot_identity') != list(new[:2])):
                return False
            target = _active_owner_dedupe_target(path)
            if target is not None:
                from ..user_space import kept_files

                owner_root, tkey = target
                db_path = kept_files.db_path_for_root(owner_root, "user")
                if not os.path.exists(db_path):
                    return False
                with kept_files._borrow_read_connection(owner_root, "user") as conn:
                    if not _walk_transcript_rotations_runtime(
                        conn, tkey, old_identity, new_identity, reader.opened_source,
                        reader.layout_id, old_stamp, old_generation,
                    ):
                        return False
            else:
                with _hot_dedupe_db(path, read_only=True) as conn:
                    conn.execute('BEGIN')
                    if not _walk_transcript_rotations(conn, old_identity, new_identity, reader.opened_source,
                                                      reader.layout_id, old_stamp, old_generation):
                        return False
            return (_rotation_cold_chain_matches(reader, old, new)
                    and manifest_stamp == _hot_manifest_stamp(path)
                    and reader.opened_source == _path_generation(path) == _descriptor_generation(reader.hot))
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, RecursionError,
            DataCorruptionError, MessageReadDeferred):
        return False


def _key_digest(key):
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()


def _projected_dedupe(path, source, key):
    """索引必须完整发表本代。命中地址在 SQLite 连接关闭后回读规范记录。"""
    try:
        target = _active_owner_dedupe_target(path)
        if target is not None:
            from ..user_space import kept_files

            owner_root, tkey = target
            db_path = kept_files.db_path_for_root(owner_root, "user")
            if not os.path.exists(db_path):
                return False, None
            with kept_files._borrow_read_connection(owner_root, "user") as conn:
                row = conn.execute(
                    "SELECT r.key_digest IS NOT NULL,r.start_offset,r.byte_size,r.row_digest "
                    "FROM message_dedupe_state AS h "
                    "LEFT JOIN message_dedupe AS r "
                    "ON r.transcript_key=h.transcript_key AND r.slot=h.slot AND r.key_digest=? "
                    "WHERE h.transcript_key=? AND h.kind='head' AND h.source_json=?",
                    (_key_digest(key), tkey, dumps(source)),
                ).fetchone()
        else:
            with _hot_dedupe_db(path, read_only=True) as conn:
                # 同一条查询既确认已发表代次又定位地址，不能把另一槽位的地址配到本代。
                row = conn.execute(
                    "SELECT r.key IS NOT NULL,r.start,r.size,r.digest FROM dedupe_head AS h "
                    "LEFT JOIN dedupe_rows AS r ON r.slot=h.slot AND r.key=? "
                    "WHERE h.id=1 AND h.source=?", (_key_digest(key), dumps(source)),
                ).fetchone()
        if row is None:
            return False, None
        if not row[0]:
            return True, None
        address = (int(row[1]), int(row[2]), bytes(row[3]))
        if not 0 <= address[0] < address[0] + address[1] <= source[2]:
            return False, None
        return True, address
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return False, None


# 每页最多扫描的规范消息行数，也是单批清除过期索引的行数上限。
_DEDUPE_PAGE_ROWS = 256
# 触发分片让出的累计读取字节数，也是追加后同步核对的字节上限。
_DEDUPE_PAGE_BYTES = 256 * 1024


def _dedupe_address_page(handle, end, key):
    """仅准备已冻结 EOF 内的一页地址。单条完整消息仍受规范记录上限保护。"""
    offset = handle.tell()
    rows, existing = [], None
    for _ in range(_DEDUPE_PAGE_ROWS):
        start = handle.tell()
        if start == end or start - offset >= _DEDUPE_PAGE_BYTES:
            break
        raw = handle.readline(min(end - start, TRANSCRIPT_MAX_SEGMENT_BYTES + 1))
        if len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
            raise DataCorruptionError("canonical transcript row exceeds supported dedupe record size")
        entry = _dedupe_message_from_line(raw)
        if entry is not None and not is_display_checkpoint(entry):
            row_key = str(entry.metadata.get("dedupe_key") or "").strip()
            if row_key:
                rows.append((_key_digest(row_key), start, len(raw), hashlib.sha256(raw).digest()))
            if row_key == key and existing is None:
                existing = entry
    return rows, existing


def _reset_dedupe_slot_runtime(conn: sqlite3.Connection, tkey: str, slot: int) -> bool:
    conn.execute(
        "DELETE FROM message_dedupe WHERE rowid IN ("
        "SELECT rowid FROM message_dedupe WHERE transcript_key=? AND slot=? LIMIT ?)",
        (tkey, slot, _DEDUPE_PAGE_ROWS),
    )
    return conn.execute(
        "SELECT 1 FROM message_dedupe WHERE transcript_key=? AND slot=? LIMIT 1",
        (tkey, slot),
    ).fetchone() is None


def _rebuild_hot_dedupe(path, handle, source, start, end, rows):
    """只在短事务内提交已准备的地址。完整旧槽位一直可见到新槽位发布。"""
    try:
        with locked_transcript_path(path):
            if _optional_hot_source(path) != source or _descriptor_generation(handle) != source:
                return False
            target = _active_owner_dedupe_target(path, for_write=True)
            if target is not None:
                from ..user_space import kept_files

                owner_root, tkey = target
                encoded = dumps(source)
                with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
                    head = conn.execute(
                        "SELECT slot,source_json FROM message_dedupe_state WHERE transcript_key=? AND kind='head'",
                        (tkey,),
                    ).fetchone()
                    if head is not None and head[1] == encoded:
                        return True
                    slot = 1 - int(head[0]) if head else 0
                    build = conn.execute(
                        "SELECT slot,source_json,offset_bytes FROM message_dedupe_state "
                        "WHERE transcript_key=? AND kind='build'",
                        (tkey,),
                    ).fetchone()
                    if build is None or (int(build[0]), build[1]) != (slot, encoded):
                        if not _reset_dedupe_slot_runtime(conn, tkey, slot):
                            return True
                        conn.execute(
                            "INSERT OR REPLACE INTO message_dedupe_state("
                            "transcript_key,kind,slot,source_json,offset_bytes) VALUES (?,'build',?,?,0)",
                            (tkey, slot, encoded),
                        )
                        build = (slot, encoded, 0)
                    if int(build[2]) == start:
                        conn.executemany(
                            "INSERT OR IGNORE INTO message_dedupe("
                            "transcript_key,slot,key_digest,start_offset,byte_size,row_digest) "
                            "VALUES (?,?,?,?,?,?)",
                            [(tkey, slot, *row) for row in rows],
                        )
                        conn.execute(
                            "UPDATE message_dedupe_state SET offset_bytes=? "
                            "WHERE transcript_key=? AND kind='build'",
                            (end, tkey),
                        )
                        if end == source[2]:
                            conn.execute(
                                "INSERT OR REPLACE INTO message_dedupe_state("
                                "transcript_key,kind,slot,source_json) VALUES (?,'head',?,?)",
                                (tkey, slot, encoded),
                            )
                            conn.execute(
                                "DELETE FROM message_dedupe_state WHERE transcript_key=? AND kind='build'",
                                (tkey,),
                            )
                return True
            with _hot_dedupe_db(path, create=True) as conn:
                encoded = dumps(source)
                head = conn.execute("SELECT slot,source FROM dedupe_head WHERE id=1").fetchone()
                if head is not None and head[1] == encoded:
                    return True
                slot = 1 - head[0] if head else 0
                build = conn.execute("SELECT slot,source,offset FROM dedupe_build WHERE id=1").fetchone()
                if build is None or build[:2] != (slot, encoded):
                    if not _reset_dedupe_slot(conn, slot):
                        return True
                    conn.execute("INSERT OR REPLACE INTO dedupe_build VALUES (1,?,?,0)", (slot, encoded))
                    build = (slot, encoded, 0)
                if build[2] == start:
                    conn.executemany("INSERT OR IGNORE INTO dedupe_rows VALUES (?,?,?,?,?)",
                                     [(slot, *row) for row in rows])
                    conn.execute("UPDATE dedupe_build SET offset=? WHERE id=1", (end,))
                    if end == source[2]:
                        conn.execute("INSERT OR REPLACE INTO dedupe_head VALUES (1,?,?)", (slot, encoded))
                        conn.execute("DELETE FROM dedupe_build WHERE id=1")
                        conn.execute("PRAGMA incremental_vacuum(8)")
        return True
    except (OSError, sqlite3.Error, ValueError):
        # 缺索引只影响加速。本遍规范文件扫描仍可在提交时核对来源。
        logger.debug("TRANSCRIPT_DEDUPE_PAGE_DEFERRED thread=%s", path.stem, exc_info=True)
        return True


def _reset_dedupe_slot(conn, slot):
    conn.execute("DELETE FROM dedupe_rows WHERE slot=? AND key IN (SELECT key FROM dedupe_rows "
                 "WHERE slot=? LIMIT ?)", (slot, slot, _DEDUPE_PAGE_ROWS))
    return conn.execute("SELECT 1 FROM dedupe_rows WHERE slot=? LIMIT 1", (slot,)).fetchone() is None


def _advance_hot_dedupe(path, before, after, key, address, layout):
    try:
        target = _active_owner_dedupe_target(path, for_write=True)
        if target is not None:
            from ..user_space import kept_files

            owner_root, tkey = target
            with kept_files.transaction(owner_root, scope="user", durable=False) as conn:
                generation = _advance_hot_generation_runtime(conn, tkey, before, after, layout)
                head = conn.execute(
                    "SELECT slot,source_json FROM message_dedupe_state WHERE transcript_key=? AND kind='head'",
                    (tkey,),
                ).fetchone()
                slot = None
                if not address[0]:
                    opening = 1 - int(head[0]) if head else 0
                    if _reset_dedupe_slot_runtime(conn, tkey, opening):
                        conn.execute(
                            "DELETE FROM message_dedupe_state WHERE transcript_key=? AND kind='build'",
                            (tkey,),
                        )
                        slot = opening
                elif head is not None and head[1] == dumps(before):
                    slot = int(head[0])
                if slot is not None:
                    if key:
                        conn.execute(
                            "INSERT OR IGNORE INTO message_dedupe("
                            "transcript_key,slot,key_digest,start_offset,byte_size,row_digest) "
                            "VALUES (?,?,?,?,?,?)",
                            (tkey, slot, _key_digest(key), *address),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO message_dedupe_state("
                        "transcript_key,kind,slot,source_json) VALUES (?,'head',?,?)",
                        (tkey, slot, dumps(after)),
                    )
            _HOT_APPEND_GENERATIONS.put((os.path.abspath(path), layout), generation)
            return
        with _hot_dedupe_db(path, create=True) as conn:
            generation = _advance_hot_generation(conn, before, after, layout)
            head = conn.execute("SELECT slot,source FROM dedupe_head WHERE id=1").fetchone()
            slot = None
            if not address[0]:
                opening = 1 - head[0] if head else 0
                if _reset_dedupe_slot(conn, opening):
                    conn.execute("DELETE FROM dedupe_build WHERE id=1")
                    slot = opening
            elif head is not None and head[1] == dumps(before):
                slot = head[0]
            if slot is not None:
                if key:
                    conn.execute("INSERT OR IGNORE INTO dedupe_rows VALUES (?,?,?,?,?)",
                                 (slot, _key_digest(key), *address))
                conn.execute("INSERT OR REPLACE INTO dedupe_head VALUES (1,?,?)", (slot, dumps(after)))
        _HOT_APPEND_GENERATIONS.put((os.path.abspath(path), layout), generation)
    except (OSError, sqlite3.Error, ValueError):
        logger.debug("消息已追加，幂等索引等待重建", exc_info=True)


@dataclass(frozen=True)
class PreparedMessageDedupe:
    fence: HotReadFence | None
    manifest_stamp: tuple | None
    manifest: dict | None
    existing: MessageLogEntry | None
    complete: bool = True

    @property
    def source(self):
        return self.fence.source if self.fence is not None else None

    @property
    def verified_layout(self):
        if (self.complete and self.manifest is not None and "hot_frontier" in self.manifest
                and self.manifest.get("hot_identity") == list(self.source[:2])):
            return self.manifest

    def is_current(self, path, manifest):
        return self.source == _optional_hot_source(path) and self.manifest == manifest

    def reconcile(self, path, key):
        """消息锁内只接续规范写口发表的纯追加；未知代次回锁外重新准备。"""
        if self.manifest_stamp != _hot_manifest_stamp(path):
            return None
        source = _optional_hot_source(path)
        if source == self.source:
            return self
        if not self.complete or not _plain_hot_source(source):
            return None
        layout = self.manifest.get("rotation_id") if self.manifest else None
        with _open_hot_transcript(path, path.parent) as handle:
            try:
                current = _hot_fence_locked(path, handle, layout)
                if self.fence is None:
                    extends_prefix = current.trusted and current.origin == ()
                else:
                    extends_prefix = current.accepts(self.fence.source, self.fence.lineage)
                if not extends_prefix or current.manifest_stamp != self.manifest_stamp:
                    return None
                existing = self.existing
                if existing is None:
                    start = self.source[2] if self.source is not None else 0
                    usable, address = _projected_dedupe(path, current.source, key)
                    if usable and address is not None:
                        if address[0] < start or address[1] > _DEDUPE_PAGE_BYTES:
                            return None
                        existing = _indexed_dedupe_message(handle, key, address)
                        usable = existing is not None
                    if not usable:
                        if current.source[2] - start > _DEDUPE_PAGE_BYTES:
                            return None
                        handle.seek(start)
                        _, existing = _dedupe_address_page(handle, current.source[2], key)
                        if handle.tell() != current.source[2]:
                            return None
                latest = _metadata_hot_fence(path, handle)
                if (latest.source, latest.manifest_stamp) == (current.source, current.manifest_stamp):
                    return replace(self, fence=current, existing=existing)
            except MessageReadDeferred:
                return None
        return None


def _optional_hot_source(path):
    try:
        return _path_generation(path)
    except FileNotFoundError:
        return None


def prepare_message_dedupe(path, key):
    """冻结布局。规范行扫描与冷段点查均在消息锁外，提交方重验代次。"""
    try:
        with ExitStack() as snapshot:
            return _prepare_message_dedupe(path, key, snapshot)
    except DataCorruptionError as error:
        if (error.record_family == "conversation.messages" and error.record_key == f"thread:{path.stem}"
                and error.invariant in {"stable_source_during_prefix_verification",
                                        "stable_layout_during_snapshot_open"}):
            return None
        raise


def _prepare_message_dedupe(path, key, snapshot):
    manifest_stamp = _hot_manifest_stamp(path)
    manifest = transcript_manifest(path) if manifest_stamp is not None else None
    with locked_transcript_path(path):
        if _hot_manifest_stamp(path) != manifest_stamp:
            return None
        source = _optional_hot_source(path)
        if source is None:
            if manifest is not None:
                raise FileNotFoundError(path)
            return PreparedMessageDedupe(None, manifest_stamp, None, None)
        if not _plain_hot_source(source):
            raise DataCorruptionError("canonical dedupe source must be a regular single-link file")
        handle = snapshot.enter_context(_open_hot_transcript(path, path.parent))
        try:
            fence = _hot_fence_locked(path, handle, manifest.get("rotation_id") if manifest else None)
        except MessageReadDeferred:
            return None
        if fence.source != source:
            return None
        if source[2]:
            handle.seek(source[2] - 1)
            if handle.read(1) != b"\n":
                # 先交回原 writer 修复半行，再按修复后的真实代次重新选择。
                return PreparedMessageDedupe(fence, manifest_stamp, manifest, None, complete=False)
        with _DEDUPE_INDEX_LOCK:
            index = _DEDUPE_INDEX_CACHE.get(str(path))
            if (index is not None and index.trusted and index.source == source
                    and index.scanned_offset == source[2]):
                address = index.key_offsets.get(key)
                usable = address is not None or not _dedupe_seen(index.historical_seen, key)
            else:
                usable, address = False, None
        if fence.lineage is not None:
            transcript_generation.observe(source[:5], True)
        if not usable and (fence.trusted or _generation_anchor(source) is not None):
            usable, address = _projected_dedupe(path, source, key)
    cold = None
    if manifest is not None:
        with TranscriptReader(path) as reader:
            if (reader.manifest != manifest or reader.opened_source[:2] != source[:2]
                    or reader.opened_source[2] < source[2]):
                return None
            try:
                cold = cold_message_lookup(path, f'dedupe:{key}', reader=reader)
            except (ImmutableIndexNodeMissing, TranscriptColdSegmentMissing):
                logger.warning('TRANSCRIPT_COLD_LAYER_MISSING thread=%s op=dedupe', path.stem)
    row = None
    if address is not None:
        row = _indexed_dedupe_message(handle, key, address)
        usable = row is not None
    if not usable:
        handle.seek(0)
        rebuilding = True
        while handle.tell() < source[2]:
            start = handle.tell()
            try:
                rows, found = _dedupe_address_page(handle, source[2], key)
            except DataCorruptionError:
                if _optional_hot_source(path) != source:
                    return None
                raise
            if row is None:
                row = found
            if rebuilding:
                # 派生索引失去原代 CAS 后停止写页；仍读完已固定的规范前缀，提交时再核追加链。
                rebuilding = _rebuild_hot_dedupe(path, handle, source, start, handle.tell(), rows)
    return PreparedMessageDedupe(fence, manifest_stamp, manifest, cold[0] if cold is not None else row)


def find_message_dedupe(path: Path, key: str) -> MessageLogEntry | None:
    """冷段由已封印索引点查；热段由同一代次的派生索引定位并读回原行。"""
    cache_key = str(path)
    try:
        cold = cold_message_lookup(path, f'dedupe:{key}') if key else None
    except (ImmutableIndexNodeMissing, TranscriptColdSegmentMissing):
        cold = None
        logger.warning('TRANSCRIPT_COLD_LAYER_MISSING thread=%s op=dedupe', path.stem)
    hot = _find_message_dedupe(path, cache_key, key)
    return cold[0] if cold is not None else hot


def _find_message_dedupe(path: Path, cache_key: str, key: str) -> MessageLogEntry | None:
    with _DEDUPE_INDEX_LOCK:
        index = _DEDUPE_INDEX_CACHE.pop(cache_key, None)
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        return None
    with handle:
        source = _descriptor_generation(handle)
        end = source[2]
        trusted = _generation_anchor(source) is not None
        existing, cursor = None, 0
        if key and index is not None and _dedupe_index_matches(handle, index, source, end):
            existing, valid = _cached_dedupe_match(handle, key, index.key_offsets,
                                                   index.historical_seen, index.scanned_offset)
            if valid:
                cursor = index.scanned_offset
        if not cursor:
            index = _TranscriptDedupeIndex(source, 0, hashlib.sha256(), trusted, OrderedDict(), bytearray(65536))
        handle.seek(cursor)
        existing = _scan_dedupe_tail(handle, end, key, index.key_offsets, existing, index.prefix, index.historical_seen)
        if _path_generation(path) != source or _descriptor_generation(handle) != source:
            raise message_source_changed(path.stem, "canonical message source changed during dedupe scan",
                                         invariant="stable_source_during_dedupe")
        if end:
            index.source, index.scanned_offset, index.trusted = source, end, trusted
            _publish_dedupe_index(cache_key, index)
        return existing


def _cached_dedupe_match(handle, key, offsets, seen, cursor):
    address = offsets.get(key)
    if address is None and _dedupe_seen(seen, key):
        address = _historical_dedupe_address(handle, key, cursor)
    if address is None:
        return None, True
    existing = _indexed_dedupe_message(handle, key, address)
    if existing is None:
        return None, False
    _promote_dedupe_key(offsets, seen, key, address)
    return existing, True


def record_direct_message_append(
    path: Path,
    before,
    after,
    raw: bytes,
    entry: MessageLogEntry,
    *,
    manifest=None,
    dedupe_key_checked: str = "",
) -> None:
    """单次 O_APPEND 写入后直接用同一打开句柄的写前/写后 fstat 更新代次与内存索引，不再重开读回文件。"""
    cache_key = str(path)
    with _dedupe_file_lock(cache_key):
        with _DEDUPE_INDEX_LOCK:
            index = _DEDUPE_INDEX_CACHE.pop(cache_key, None)
        transcript_generation.record_append_signatures(
            before[:5] if before is not None else None,
            after[:5] if after is not None else None,
        )
        _record_direct_append_unlocked(
            path, cache_key, index, before, after, raw, entry, manifest, dedupe_key_checked,
        )


def _record_direct_append_unlocked(
    path: Path,
    cache_key: str,
    index,
    before,
    after,
    raw: bytes,
    entry: MessageLogEntry,
    manifest,
    dedupe_key_checked: str,
) -> None:
    start = before[2] if before is not None else 0
    if not start:
        index = _TranscriptDedupeIndex((), 0, hashlib.sha256(), False, OrderedDict(), bytearray(65536))
    elif index is not None and (not index.trusted or index.source != before or index.scanned_offset != start):
        index = None
    if (
        after is None
        or (before is not None and before[:2] != after[:2])
        or after[2] != start + len(raw)
        or not _plain_hot_source(after)
        or after[-1] is None
    ):
        return
    key = entry.metadata.get("dedupe_key") if isinstance(entry.metadata, dict) else None
    if key and not is_display_checkpoint(entry):
        if not isinstance(key, str):
            parsed = _dedupe_message_from_line(raw)
            key = str(parsed.metadata.get("dedupe_key") or "") if parsed is not None else ""
        key = key.strip()
    else:
        key = ""
    row_digest = hashlib.sha256(raw).digest()
    address = (start, len(raw), row_digest)
    if index is not None and key:
        if dedupe_key_checked == key:
            _promote_dedupe_key(index.key_offsets, index.historical_seen, key, address)
        elif key not in index.key_offsets:
            if _dedupe_seen(index.historical_seen, key):
                index = None
            else:
                _promote_dedupe_key(index.key_offsets, index.historical_seen, key, address)
    _advance_hot_dedupe(path, before, after, key, address, manifest.get("rotation_id") if manifest else None)
    if manifest is not None:
        frontier_key = _frontier_key(path, manifest.get("rotation_id"), manifest["hot_frontier"])
        frontier = _TRANSCRIPT_FRONTIERS.get(frontier_key)
        if frontier is not None and frontier.matches is True and frontier.source == before:
            _publish_frontier_progress(frontier_key, replace(frontier, source=after))
    if index is not None:
        index.prefix.update(raw)
        index.source, index.scanned_offset, index.trusted = after, after[2], True
        _publish_dedupe_index(cache_key, index)
    from .message_selection import note_appended_position_row

    note_appended_position_row(before, after, raw, row_digest, entry)


@contextmanager
def published_message_append(path: Path, entry: MessageLogEntry, *, manifest=None, dedupe_key_checked=""):
    """在原消息写锁内提交一条规范记录并递增更新热索引。失败丢弃索引，原账本由下一次读取重建。"""
    cache_key = str(path)
    with _dedupe_file_lock(cache_key):
        with _DEDUPE_INDEX_LOCK:
            index = _DEDUPE_INDEX_CACHE.pop(cache_key, None)
        try:
            before = _path_generation(path)
        except FileNotFoundError:
            before = None
        with transcript_generation.published_append(path):
            yield
        # 未知写入、截断或签名不匹配均切断缓存。写后读回只维护派生状态，
        # 即使读回受外部变化影响，规范追加已经发生，下一次照原账本核验。
        try:
            _record_verified_append(path, cache_key, index, before, entry, manifest, dedupe_key_checked)
        except (OSError, ValueError, TypeError, AttributeError, OverflowError, DataCorruptionError) as exc:
            logger.debug("TRANSCRIPT_DEDUPE_INDEX_UPDATE_DEFERRED thread=%s error_type=%s",
                         path.stem, type(exc).__name__)


def _record_verified_append(path, cache_key, index, before, entry, manifest, dedupe_key_checked):
    start = before[2] if before is not None else 0
    if not start:
        index = _TranscriptDedupeIndex((), 0, hashlib.sha256(), False, OrderedDict(), bytearray(65536))
    elif index is not None and (not index.trusted or index.source != before or index.scanned_offset != start):
        index = None
    key = entry.metadata.get("dedupe_key") if isinstance(entry.metadata, dict) else None
    expected = (dumps(entry.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    with path.open("rb") as handle:
        after = _descriptor_generation(handle)
        if ((before is not None and before[:2] != after[:2]) or after[2] != start + len(expected)
                or not _plain_hot_source(after) or after[-1] is None):
            return
        handle.seek(start)
        raw = handle.read(len(expected))
        if raw != expected:
            return
        if key and not is_display_checkpoint(entry):
            if not isinstance(key, str):
                # 旧调用允许非字符串值；首键必须和规范 JSON 读回的表示一致。
                key = str(_dedupe_message_from_line(raw).metadata.get("dedupe_key") or "")
            key = key.strip()
        else:
            key = ""
        address = (start, len(raw), hashlib.sha256(raw).digest())
        if index is not None and key:
            if dedupe_key_checked == key:
                _promote_dedupe_key(index.key_offsets, index.historical_seen, key, address)
            elif key not in index.key_offsets:
                if _dedupe_seen(index.historical_seen, key):
                    index = None
                else:
                    _promote_dedupe_key(index.key_offsets, index.historical_seen, key, address)
        if _path_generation(path) != after or _descriptor_generation(handle) != after:
            return
    _advance_hot_dedupe(path, before, after, key, address, manifest.get("rotation_id") if manifest else None)
    if manifest is not None:
        frontier_key = _frontier_key(path, manifest.get('rotation_id'), manifest['hot_frontier'])
        frontier = _TRANSCRIPT_FRONTIERS.get(frontier_key)
        if frontier is not None and frontier.matches is True and frontier.source == before:
            # 只有相同文件的已核完整前缀可随原写锁中的单条追加继承，含 Windows 的实际 ChangeTime。
            _publish_frontier_progress(frontier_key, replace(frontier, source=after))
    if index is not None:
        index.prefix.update(raw)
        index.source, index.scanned_offset, index.trusted = after, after[2], True
        _publish_dedupe_index(cache_key, index)



# LLM: 只封印逻辑布局及已提交前缀；设备号不进入代次摘要，读口不写修复。
# 函数用途: 计算可跨启动验证的轮转身份，不把物理挂载身份持久化为授权。
def _transcript_rotation_id(state):
    names = ('schema', 'thread_id', 'generation', 'checkpoint_id', 'hot_base', 'segment_count',
             'cold_message_count', 'index', 'chain_sha256', 'boundary_message_id', 'summary_sha256', 'hot_frontier')
    fields = {name: state.get(name) for name in names}
    proof = fields['hot_frontier']
    if isinstance(proof, dict) and 'chunk_chain_sha256' in proof:
        fields['hot_frontier'] = {k: v for k, v in proof.items() if k != 'chunk_chain_sha256'}
    raw = dumps(fields, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _manifest_chunk_witness(state, *, encode):
    """盘上的 v1 前缀和轮转 ID 保持原格式；可选的定长分块证明绑定到同一清单和原始 SHA。"""
    if not isinstance(state, dict):
        return state
    row = dict(state)
    field = 'hot_frontier'
    if row.get('phase') == 'prepared':
        field = 'old_frontier'
        for side in ('before', 'after'):
            row[side] = _manifest_chunk_witness(row[side], encode=encode)
    proof = row.get(field)
    if not isinstance(proof, dict):
        return row
    proof = dict(proof)
    witness = row.pop('frontier_chunks_v1', None)
    chain = proof.pop('chunk_chain_sha256', None) if encode else (
        witness.get('chain') if isinstance(witness, dict) else None)
    if not isinstance(chain, str) or len(chain) != 64 or any(c not in '0123456789abcdef' for c in chain):
        return row
    bound = dumps([row.get('rotation_id'), proof, chain], sort_keys=True, separators=(',', ':')).encode()
    seal = hashlib.sha256(bound).hexdigest()
    if encode:
        row[field] = proof
        row['frontier_chunks_v1'] = {'chain': chain, 'seal': seal}
    elif witness.get('seal') == seal:
        row[field] = {**proof, 'chunk_chain_sha256': chain}
    return row


# LLM: 只读固定完整行边界，迟到追加不进入摘要；分块读取，不持有全量热正文。
# 函数用途: 计算热文件已提交字节和行边界的内容证据。
def _transcript_frontier(handle, through, *, chunked=True):
    _validate_boundary(handle, through, handle.seek(0, 2))
    handle.seek(0)
    digest, chain, lines, remaining = hashlib.sha256(), b"", 0, through
    while remaining:
        block = handle.read(min(65536, remaining))
        if not block:
            raise DataCorruptionError('canonical hot transcript is truncated')
        digest.update(block)
        lines += block.count(b'\n')
        remaining -= len(block)
        if chunked:
            for at in range(0, len(block), _FRONTIER_CHUNK_BYTES):
                leaf = hashlib.sha256(block[at:at + _FRONTIER_CHUNK_BYTES]).digest()
                chain = hashlib.sha256(chain + leaf).digest()
    proof = {'bytes': through, 'lines': lines, 'sha256': digest.hexdigest()}
    if chunked:
        proof['chunk_chain_sha256'] = hashlib.sha256(chain + digest.digest()).hexdigest()
    return proof


@dataclass(frozen=True)
class _FrontierProgress:
    source: tuple
    offset: int
    lines: int
    digest: object
    matches: bool | None = None
    chain: bytes = b""
    leaf: object = None
    lineage: str | None = None


def _frontier_key(path, generation, proof):
    return (os.path.abspath(path), generation, proof['bytes'], proof['lines'], proof['sha256'],
            proof.get('chunk_chain_sha256'))


def _publish_frontier_progress(key, progress, *, invalidate=None):
    with _TRANSCRIPT_FRONTIER_PUBLISH:
        observed = _TRANSCRIPT_FRONTIERS.get(key)
        if invalidate is not None:
            if observed is not invalidate and observed is not None:
                return
        elif observed is not None:
            same_run = (progress.source == observed.source
                        or progress.lineage is not None and progress.lineage == observed.lineage)
            if same_run and (observed.offset > progress.offset or observed.source[2] > progress.source[2]):
                return
        _TRANSCRIPT_FRONTIERS.put(key, progress)


def _frontier_checkpoint(path, key, handle, fence, slot, *, progress=None, invalidate=None):
    """两个持久水位按规范追加代次和原清单锚点发布，迟到读取无权倒退。"""
    try:
        with locked_transcript_path(path, blocking=False):
            current = _hot_fence_locked(path, handle, key[1])
            if (current.manifest_stamp != fence.manifest_stamp
                    or not current.accepts(fence.source, fence.lineage)):
                return None
            read_only = progress is None and invalidate is None
            target = _active_owner_dedupe_target(path, for_write=not read_only)
            if target is not None:
                from ..user_space import kept_files

                owner_root, tkey = target
                kind = f"frontier:{int(slot)}"
                if read_only:
                    db_path = kept_files.db_path_for_root(owner_root, "user")
                    if not os.path.exists(db_path):
                        return None
                    ctx = kept_files._borrow_read_connection(owner_root, "user")
                else:
                    ctx = kept_files.transaction(owner_root, scope="user", durable=False)
                with ctx as conn:
                    row = conn.execute(
                        "SELECT source_json,offset_bytes,lines,chain FROM message_dedupe_state "
                        "WHERE transcript_key=? AND kind=?",
                        (tkey, kind),
                    ).fetchone()
                    previous = None
                    if row is not None:
                        identity, offset, lines, chain = row[0], int(row[1]), int(row[2]), bytes(row[3])
                        observed = json.loads(identity)
                        if (
                            isinstance(observed, list)
                            and len(observed) == 3
                            and isinstance(observed[0], list)
                            and isinstance(observed[1], list)
                            and len(observed[1]) == len(current.source)
                            and all(type(value) is int for value in observed[1][:-1])
                            and tuple(observed[0]) == key[1:]
                            and 0 < offset < key[2]
                            and offset % _FRONTIER_CHUNK_BYTES == 0
                            and 0 <= lines <= min(offset, key[3])
                            and len(chain) == 32
                            and current.accepts(tuple(observed[1]), observed[2])
                        ):
                            previous = _FrontierProgress(
                                current.source, offset, lines, None, chain=chain, lineage=current.lineage,
                            )
                    if invalidate is not None:
                        if previous is not None and (previous.offset, previous.chain) == (
                            invalidate.offset,
                            invalidate.chain,
                        ):
                            conn.execute(
                                "DELETE FROM message_dedupe_state WHERE transcript_key=? AND kind=?",
                                (tkey, kind),
                            )
                    elif progress is None:
                        return previous
                    elif previous is None or previous.offset < progress.offset:
                        identity = dumps((key[1:], current.source, current.lineage), separators=(",", ":"))
                        conn.execute(
                            "INSERT OR REPLACE INTO message_dedupe_state("
                            "transcript_key,kind,slot,source_json,offset_bytes,lines,chain) "
                            "VALUES (?,?,?,?,?,?,?)",
                            (tkey, kind, int(slot), identity, progress.offset, progress.lines, progress.chain),
                        )
                return None
            with _hot_dedupe_db(path, create=progress is not None, read_only=progress is None and invalidate is None) as conn:
                if progress is not None:
                    conn.execute("CREATE TABLE IF NOT EXISTS frontier (slot INTEGER PRIMARY KEY, identity TEXT NOT NULL, "
                                 "offset INTEGER NOT NULL, lines INTEGER NOT NULL, chain BLOB NOT NULL)")
                row = conn.execute("SELECT identity,offset,lines,chain FROM frontier WHERE slot=?", (slot,)).fetchone()
                previous = None
                if row is not None:
                    identity, offset, lines, chain = row
                    observed = json.loads(identity)
                    if (isinstance(observed, list) and len(observed) == 3
                            and isinstance(observed[0], list) and isinstance(observed[1], list)
                            and len(observed[1]) == len(current.source)
                            and all(type(value) is int for value in observed[1][:-1])
                            and tuple(observed[0]) == key[1:] and type(offset) is int and 0 < offset < key[2]
                            and offset % _FRONTIER_CHUNK_BYTES == 0
                            and type(lines) is int and 0 <= lines <= min(offset, key[3])
                            and isinstance(chain, bytes) and len(chain) == 32
                            and current.accepts(tuple(observed[1]), observed[2])):
                        previous = _FrontierProgress(current.source, offset, lines, None, chain=chain,
                                                     lineage=current.lineage)
                if invalidate is not None:
                    # 只撤下本读片实际采纳的派生状态。
                    if previous is not None and (previous.offset, previous.chain) == (invalidate.offset, invalidate.chain):
                        conn.execute("DELETE FROM frontier WHERE slot=?", (slot,))
                elif progress is None:
                    return previous
                elif previous is None or previous.offset < progress.offset:
                    identity = dumps((key[1:], current.source, current.lineage), separators=(",", ":"))
                    conn.execute("INSERT OR REPLACE INTO frontier VALUES (?,?,?,?,?)",
                                 (slot, identity, progress.offset, progress.lines, progress.chain))
    except (OSError, ValueError, TypeError, sqlite3.Error, MessageReadDeferred):
        # 只读挂载、旧库或锁竞争仍可使用消费轮次持有的原 SHA 上下文。
        pass
    return None


def _verify_transcript_frontier(handle, proof, path, generation, read_budget, *, slot=0,
                                opened_fence=None, writer_locked=False):
    if writer_locked:
        try:
            fence = _hot_fence_locked(path, handle, generation)
        except MessageReadDeferred as exc:
            raise message_source_changed(path.stem, "canonical transcript changed during prefix verification",
                                         invariant="stable_source_during_prefix_verification") from exc
    elif read_budget is None:
        fence = HotReadFence(_descriptor_generation(handle))
    else:
        fence = opened_fence or hot_read_fence(path, handle, generation)
    source = fence.source
    through = proof['bytes']
    if through > source[2]:
        return False
    anchor = _generation_anchor(source)
    key = _frontier_key(path, generation, proof)
    owner = getattr(read_budget, "frontiers", None)
    # 没有消费上下文的旧格式读口仍保留未结束的一次标准 SHA 校验，小文件的已完成证明不能逐出它。
    pending_key = ("legacy-frontier", key)
    keep_legacy = owner is None and read_budget is not None and 'chunk_chain_sha256' not in proof
    previous = _pending_reads.get(pending_key) if keep_legacy else None
    saved = (owner.get(key) if owner is not None else previous) or _TRANSCRIPT_FRONTIERS.get(key)
    if saved is not None and not ((saved.source == source and (read_budget is None or saved.lineage is None))
                                  or fence.accepts(saved.source, saved.lineage)):
        saved = None
    if saved is not None and saved.matches is not None:
        return saved.matches
    chained = 'chunk_chain_sha256' in proof
    # 只有主动的后台读片可保存派生水位；只读快照和无预算读取不产生副作用。
    durable = chained and (fence.trusted or anchor is not None) and owner is not None
    if saved is None and durable:
        saved = _frontier_checkpoint(path, key, handle, fence, slot)
    offset = saved.offset if saved else 0
    lines = saved.lines if saved else 0
    chain = saved.chain if saved else b""
    digest = hashlib.sha256() if saved is None else saved.digest
    if saved is not None and digest is not None:
        digest = digest.copy()
    leaf = saved.leaf.copy() if saved is not None and saved.leaf is not None else hashlib.sha256()
    handle.seek(offset)
    last = b'\n'
    checkpoint = None
    while offset < through:
        wanted = min(65536, through - offset)
        if read_budget is not None:
            if read_budget.exhausted():
                break
            wanted = min(wanted, read_budget.max_bytes - read_budget.size)
        block = handle.read(wanted)
        if read_budget is not None:
            read_budget.charge(size=len(block))
        if len(block) != wanted or not block:
            return False
        if digest is not None:
            digest.update(block)
        last = block[-1:]
        if not chained:
            offset += len(block)
            lines += block.count(b'\n')
            continue
        at = 0
        while at < len(block):
            size = min(_FRONTIER_CHUNK_BYTES - offset % _FRONTIER_CHUNK_BYTES, len(block) - at)
            piece = block[at:at + size]
            leaf.update(piece)
            lines += piece.count(b'\n')
            offset += size
            at += size
            if offset % _FRONTIER_CHUNK_BYTES == 0 or offset == through:
                chain = hashlib.sha256(chain + leaf.digest()).digest()
                leaf = hashlib.sha256()
                if durable and offset < through:
                    checkpoint = (offset, lines, chain)
    if writer_locked:
        try:
            current = _metadata_hot_fence(path, handle)
        except MessageReadDeferred as exc:
            raise message_source_changed(path.stem, "canonical transcript changed during prefix verification",
                                         invariant="stable_source_during_prefix_verification") from exc
        if current.source == fence.source:
            current = replace(current, lineage=fence.lineage)
    elif read_budget is not None:
        current = hot_read_fence(path, handle, generation, previous=fence)
    else:
        current = HotReadFence(_descriptor_generation(handle))
    if (current.manifest_stamp != fence.manifest_stamp
            or current.source != source and not current.accepts(source, fence.lineage)
            or fence.lineage is not None and current.lineage != fence.lineage):
        if read_budget is not None:
            raise MessageReadDeferred("canonical transcript changed during prefix verification")
        raise message_source_changed(path.stem, "canonical transcript changed during prefix verification",
                                     invariant="stable_source_during_prefix_verification")
    matches = None
    if offset == through:
        matches = last == b'\n' and lines == proof['lines']
        if digest is not None:
            matches = matches and digest.hexdigest() == proof['sha256']
        if chained and digest is None:
            sealed = hashlib.sha256(chain + bytes.fromhex(proof['sha256'])).hexdigest()
            matches = matches and sealed == proof['chunk_chain_sha256']
            if not matches:
                # 派生水位失配不能把完整正文判坏；从原 SHA-256 重验后才可报告损坏。
                fresh = _FrontierProgress(source, 0, 0, hashlib.sha256())
                _frontier_checkpoint(path, key, handle, fence, slot, invalidate=saved)
                _publish_frontier_progress(key, fresh, invalidate=saved)
                if owner is not None:
                    owner[key] = fresh
                if read_budget is None:
                    original = _transcript_frontier(handle, through, chunked=False)
                    if _descriptor_generation(handle) != source:
                        raise message_source_changed(path.stem, "canonical transcript changed during prefix verification",
                                                     invariant="stable_source_during_prefix_verification")
                    return original == {k: proof[k] for k in ('bytes', 'lines', 'sha256')}
                raise MessageReadDeferred('message frontier checkpoint requires original SHA-256 verification')
    if (current.trusted or anchor is not None) and (offset or matches is not None):
        progress = _FrontierProgress(current.source, offset, lines, digest, matches, chain, leaf, current.lineage)
        _publish_frontier_progress(key, progress)
        if owner is not None:
            owner[key] = progress
        elif keep_legacy:
            _pending_reads.finish(pending_key, previous, progress if matches is None else None)
        if checkpoint is not None and (matches is None or saved is not None):
            checked_offset, checked_lines, checked_chain = checkpoint
            _frontier_checkpoint(path, key, handle, fence, slot, progress=_FrontierProgress(
                source, checked_offset, checked_lines, None, chain=checked_chain))
    if matches is None:
        raise MessageReadDeferred('message integrity frontier needs another read slice')
    return matches


def _transcript_prefix_matches(handle, state, *, frontier=_TRANSCRIPT_FRONTIER_UNSET,
                               path=None, read_budget=None, opened_fence=None, writer_locked=False):
    proof = frontier
    if proof is _TRANSCRIPT_FRONTIER_UNSET and state is not None:
        proof = state.get('hot_frontier', _TRANSCRIPT_FRONTIER_UNSET)
    if proof is _TRANSCRIPT_FRONTIER_UNSET:
        expected = state.get('hot_identity') if state else None
        stamp = os.fstat(handle.fileno())
        if expected is not None and expected != [stamp.st_dev, stamp.st_ino]:
            raise DataCorruptionError('legacy transcript lacks a portable integrity frontier')
        return True
    if (type(proof) is not dict or type(proof.get('bytes')) is not int or proof['bytes'] < 0
            or type(proof.get('lines')) is not int or proof['lines'] < 0
            or type(proof.get('sha256')) is not str or len(proof['sha256']) != 64
            or any(ch not in '0123456789abcdef' for ch in proof['sha256'])):
        raise DataCorruptionError('canonical transcript frontier is invalid')
    if (set(proof) - {'bytes', 'lines', 'sha256', 'chunk_chain_sha256'} or
            ('chunk_chain_sha256' in proof and (not isinstance(proof['chunk_chain_sha256'], str)
             or len(proof['chunk_chain_sha256']) != 64
             or any(ch not in '0123456789abcdef' for ch in proof['chunk_chain_sha256'])))):
        raise DataCorruptionError('canonical transcript chunk frontier is invalid')
    if path is not None:
        generation = state.get('rotation_id') if state else None
        return _verify_transcript_frontier(handle, proof, path, generation, read_budget,
                                           slot=int(frontier is not _TRANSCRIPT_FRONTIER_UNSET),
                                           opened_fence=opened_fence, writer_locked=writer_locked)
    # 产物来源已交付同次不可变字节快照，沿原同步校验，不缓存普通流。
    try:
        return _transcript_frontier(handle, proof['bytes'], chunked='chunk_chain_sha256' in proof) == proof
    except DataCorruptionError:
        return False


# LLM: 逻辑代次、边界、索引根与前缀摘要共同封印；保留旧字段，不能单独换generation拼接另一代热尾。
# 函数用途: 校验一份清单的结构和内容身份，不读写消息文件。
def _validate_transcript_manifest(state, path):
    if state is None:
        return
    if (type(state) is not dict or state.get('schema') != 'conversation_transcript_segments.v1'
            or type(state.get('thread_id')) is not str or not state['thread_id']
            or Path(state['thread_id']).name != state['thread_id'] or state['thread_id'] != path.stem
            or any(type(state.get(name)) is not int or not 0 <= state[name] < 2 ** 63
                   for name in ('hot_base', 'segment_count', 'cold_message_count'))):
        raise ValueError('invalid transcript manifest')
    if 'hot_frontier' in state or 'rotation_id' in state:
        if 'hot_frontier' not in state or state.get('rotation_id') != _transcript_rotation_id(state):
            raise ValueError('transcript logical generation mismatches')


# LLM: root=None沿原同目录语义；显式受信root时路径必须位于root下，热文件/清单/冷段/索引全部从root逐段no-follow打开，
#   中间目录、叶子链接与硬链接一律拒绝，不能借messages目录链接把读口带出规范存储。
# 函数用途: 返回读取同一转写本成员所用的锚点目录与相对父路径。
def _transcript_base(path: Path, root: Path | None):
    if root is None:
        return path.parent, ()
    return Path(root), path.parent.relative_to(root).parts


# LLM: 受信root分支只开单链接普通文件且整链no-follow；root=None保持原调用方的路径打开语义。
# 函数用途: 打开转写本热文件的只读二进制句柄。
def _open_hot_transcript(path: Path, root: Path | None):
    if root is None:
        return path.open('rb')
    from ..common.nofollow_fs import open_readonly_file_beneath

    return os.fdopen(open_readonly_file_beneath(root, path.relative_to(root).parts), 'rb')


# LLM: 受信root分支从父目录FD取lstat，链接叶子得到链接自身身份，必然与已开FD不符而被拒。
# 函数用途: 观察热文件路径当前指向的(dev, ino)，供同次打开前后核对。
def _hot_transcript_identity(path: Path, root: Path | None):
    if root is None:
        located = path.stat()
    else:
        from ..common.nofollow_fs import open_directory_beneath

        parts = path.relative_to(root).parts
        directory = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
        try:
            located = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        finally:
            os.close(directory)
    return located.st_dev, located.st_ino


# LLM: pending按旧/新已提交前缀选择唯一视图；只在同次打开内比较FD与路径设备号，读口不写修复。
#   显式受信root时清单与prepared热文件都从root逐段no-follow读取；root=None保持原同目录读取。
# 函数用途: 恢复固定大小的消息布局，拒绝不完整或跨线程的清单。
def transcript_manifest(path: Path, *, root: Path | None = None, read_budget=None):
    from ..common.nofollow_fs import read_bytes_beneath

    if root is None:
        if manifest_absent_in_settled_dir(path):
            return None
        raw = _read_local_manifest_bytes(path)
    else:
        base, parts = _transcript_base(path, root)
        manifest_parts = (*parts, path.with_suffix('.manifest.json').name)
        raw = read_bytes_beneath(base, manifest_parts, max_bytes=65536, require_dir_fd=True)
    if raw is None:
        return None
    try:
        state = _manifest_chunk_witness(json.loads(raw), encode=False)
        if state.get('phase') == 'prepared':
            if type(state['after']) is not dict:
                raise ValueError('pending transcript requires a nonempty new layout')
            _validate_transcript_manifest(state['before'], path)
            _validate_transcript_manifest(state['after'], path)
            with _open_hot_transcript(path, root) as handle:
                source = _descriptor_generation(handle)
                if 'old_frontier' in state or 'rotation_id' in state['after']:
                    old = _transcript_prefix_matches(handle, state['before'], frontier=state['old_frontier'],
                                                     path=path, read_budget=read_budget)
                    new = _transcript_prefix_matches(handle, state['after'], path=path, read_budget=read_budget)
                    if old == new:
                        latest_raw = (
                            _read_local_manifest_bytes(path)
                            if root is None
                            else read_bytes_beneath(base, manifest_parts, max_bytes=65536, require_dir_fd=True)
                        )
                        if _descriptor_generation(handle) != source or latest_raw != raw:
                            raise message_source_changed(path.stem, 'pending transcript changed during selection',
                                                         invariant='stable_layout_during_snapshot_open')
                        raise ValueError('pending transcript frontiers do not select a unique generation')
                    state = state['before'] if old else state['after']
                else:
                    identity = list(source[:2])
                    if identity == state['old_identity']:
                        state = state['before']
                    elif identity == state['new_identity']:
                        state = state['after']
                    else:
                        raise ValueError('legacy pending transcript lacks a portable integrity frontier')
                if source[:2] != _hot_transcript_identity(path, root):
                    raise message_source_changed(path.stem, 'pending transcript replaced during selection',
                                                 invariant='stable_layout_during_snapshot_open')
        _validate_transcript_manifest(state, path)
        return state
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DataCorruptionError('canonical transcript segment manifest is invalid') from exc


# LLM: writer必须已持原消息锁；内容校验后更新物理观察，正常读不写；prepared只完成被前缀选中的布局。
# 函数用途: 在后续追加前收口冷热转换并平滑更新设备观察，不覆盖迟到追加。
def recover_transcript_transition(path: Path, *, prepared: PreparedMessageDedupe | None = None):
    from ..common.nofollow_fs import write_text_atomic_beneath

    if manifest_absent_in_settled_dir(path):
        return None
    name = path.with_suffix('.manifest.json').name
    raw = _read_local_manifest_bytes(path)
    if raw is None:
        return
    state = _manifest_chunk_witness(json.loads(raw), encode=False)
    verified = prepared.verified_layout if prepared is not None else None
    if verified is not None and state == verified:
        # 提交方已在锁外验证此前缀，持锁后接续的代次只允许追加。
        return state
    selected = transcript_manifest(path)
    pending = state.get('phase') == 'prepared'
    if selected is None:
        selected = {'schema': 'conversation_transcript_segments.v1', 'thread_id': state['after']['thread_id'],
                    'hot_base': 0, 'segment_count': 0, 'cold_message_count': 0,
                    'index': None, 'chain_sha256': hashlib.sha256(b'').hexdigest()}
    with path.open('rb') as handle:
        if not _transcript_prefix_matches(handle, selected, path=path, writer_locked=True):
            raise DataCorruptionError('canonical hot transcript prefix mismatches')
        stamp = os.fstat(handle.fileno())
        identity = [stamp.st_dev, stamp.st_ino]
        if 'hot_frontier' not in selected:
            end = complete_jsonl_end(handle, handle.seek(0, 2))
            selected['hot_frontier'] = _transcript_frontier(handle, end)
            selected['rotation_id'] = _transcript_rotation_id(selected)
        current = path.stat()
        if identity != [current.st_dev, current.st_ino]:
            raise message_source_changed(path.stem, 'canonical hot transcript replaced during recovery',
                                         invariant='stable_layout_during_recovery')
    selected['hot_identity'] = identity
    if pending or selected != state:
        invalidate_manifest_dir(path)
        write_text_atomic_beneath(path.parent, (name,), dumps(_manifest_chunk_witness(selected, encode=True), sort_keys=True) + '\n')
    return selected


# LLM: 仅原段字节缺失时携带已封印的结束位置；不为损坏、缺热文件或错身份提供跳过信号。
# 类用途: 允许模型选源精确跳过丢失冷段，显式历史仍按DataCorruptionError拒绝。
class TranscriptColdSegmentMissing(DataCorruptionError):
    # LLM: end只来自原已验证段描述符，不来自调用方输入或目录推测。
    # 函数用途: 保存原逻辑段末地址，不创建状态或修复文件。
    def __init__(self, end):
        super().__init__('canonical transcript cold segment is missing')
        self.end = end


# LLM: 句柄冻结同次清单、完整尾界及热FD；冷热物理位置对外统一为从会话开始的虚拟字节坐标。
# 类用途: 为显式历史/分页/来源查询提供可seek的完整会话，不让模型热选源打开冷段。
class TranscriptReader:
    # LLM: 默认冻结完整LF尾界；先核逻辑前缀，同次FD/路径复核防打开竞态，不将持久dev/ino当新布局身份。
    #   可选受信root：热文件、清单、冷段与索引全部从该存储根逐段no-follow读取（拒链接与硬链接）；省略时原路径语义不变。
    # 函数用途: 冻结当前冷热布局及两种尾界，后续轮转不重绑定这个读取快照。
    def __init__(
        self,
        path: Path,
        *,
        complete_only=True,
        root: Path | None = None,
        read_budget=None,
        manifest=_TRANSCRIPT_MANIFEST_UNSET,
        expected_hot_identity: tuple[int, int] | None = None,
    ):
        from .store_io import ImmutableJsonIndex

        self.path, self.root = path, root
        self.read_budget = read_budget
        self.observed_segments: dict[tuple, ColdSegmentObservation] = {}
        self._base, self._parts = _transcript_base(path, root)
        # 省略root时按原单参数形式调用，保持模块级清单读取入口的原调用合同。
        options = {"root": root} if root is not None else {}
        if read_budget is not None:
            options["read_budget"] = read_budget

        def fetch_manifest():
            return transcript_manifest(path, **options)

        for attempt_idx in range(4):
            try:
                self.hot = _open_hot_transcript(path, root)
            except FileNotFoundError:
                # 缺失热文件前仍核一次清单：损坏清单按原合同报 DataCorruptionError，正常缺失原样上抛。
                if not (attempt_idx == 0 and manifest is not _TRANSCRIPT_MANIFEST_UNSET):
                    fetch_manifest()
                raise
            try:
                stamp = os.fstat(self.hot.fileno())
                if attempt_idx == 0 and manifest is not _TRANSCRIPT_MANIFEST_UNSET and (
                    (manifest is not None and manifest.get("hot_identity") == [stamp.st_dev, stamp.st_ino])
                    or (manifest is None and expected_hot_identity == (stamp.st_dev, stamp.st_ino))
                ):
                    self.manifest = manifest
                else:
                    self.manifest = fetch_manifest()
                if (stamp.st_dev, stamp.st_ino) == _hot_transcript_identity(path, root):
                    self.opened_source = _source_generation(stamp, file_descriptor_change_ns(self.hot.fileno(), stamp))
                    self.layout_id = self.manifest.get("rotation_id") if self.manifest else None
                    self.opened_fence = None
                    if read_budget is not None:
                        self.opened_fence = hot_read_fence(path, self.hot, self.layout_id)
                        self.opened_source = self.opened_fence.source
                    if not _transcript_prefix_matches(self.hot, self.manifest, path=path, read_budget=read_budget,
                                                      opened_fence=self.opened_fence):
                        if (_descriptor_generation(self.hot) != self.opened_source
                                or self.opened_source[:2] != _hot_transcript_identity(path, root)
                                or fetch_manifest() != self.manifest):
                            raise message_source_changed(path.stem, 'canonical transcript changed during verification',
                                                         invariant='stable_source_during_prefix_verification')
                        raise DataCorruptionError('canonical hot transcript prefix mismatches')
                    # OPT-O5：有清单时前缀核对要读热文件内容，读后须再核一次路径身份；无清单时它只 fstat 已开句柄、
                    #   不碰路径，再核一次就是与上面同一观测点的重复。
                    if self.manifest is None or (stamp.st_dev, stamp.st_ino) == _hot_transcript_identity(path, root):
                        break
            except BaseException:
                self.hot.close()
                raise
            self.hot.close()
        else:
            raise message_source_changed(path.stem, 'canonical transcript layout changed during snapshot open',
                                         invariant='stable_layout_during_snapshot_open')
        self.base = self.manifest['hot_base'] if self.manifest else 0
        physical_end = self.hot.seek(0, 2) if read_budget is None else self.opened_source[2]
        try:
            if self.opened_fence is not None:
                current = hot_read_fence(path, self.hot, self.layout_id, previous=self.opened_fence)
                if (current.manifest_stamp != self.opened_fence.manifest_stamp
                        or current.source != self.opened_source
                        and not current.accepts(self.opened_source, self.opened_fence.lineage)
                        or self.opened_fence.lineage is not None and current.lineage != self.opened_fence.lineage):
                    raise MessageReadDeferred('message generation changed during bounded snapshot open')
            boundary = physical_end
            if physical_end:
                if read_budget is not None and read_budget.exhausted():
                    raise MessageReadDeferred('message tail check exceeds read budget')
                self.hot.seek(physical_end - 1)
                tail = self.hot.read(1)
                if read_budget is not None:
                    read_budget.charge(size=len(tail))
                    if tail != b'\n':
                        raise MessageReadDeferred('unfinished message tail requires explicit original read')
                elif tail != b'\n':
                    boundary = complete_jsonl_end(self.hot, physical_end)
            self.complete_end = self.base + boundary
        except BaseException:
            self.hot.close()
            raise
        self.end = self.complete_end if complete_only else self.base + physical_end
        self.position, self.cached = 0, None
        self.index = (ImmutableJsonIndex(self._base, (*self._parts, 'archive', self.manifest['thread_id'], 'index'))
                      if self.manifest else None)

    # LLM: 只管理本次句柄，不改变持久布局。
    # 函数用途: 进入只读快照上下文。
    def __enter__(self):
        return self

    # LLM: 失败和提前退出都关闭原热FD，冷块仅在内存中持有。
    # 函数用途: 释放本次快照资源。
    def __exit__(
        self, exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None, traceback: TracebackType | None = None,
    ) -> None:
        self.hot.close()
        self.cached = None

    # LLM: 坐标始终是虚拟字节，不使用字符数或物理热文件偏移。
    # 函数用途: 返回当前逻辑读取位置。
    def tell(self):
        return self.position

    # LLM: seek允许EOF，不能越过冻结尾界；不读取或校验目标行正文。
    # 函数用途: 在完整冷热消息空间内定位。
    def seek(self, offset, whence=0):
        position = offset if whence == 0 else (self.position if whence == 1 else self.end) + offset
        if whence not in (0, 1, 2) or not 0 <= position <= self.end:
            raise DataCorruptionError('message cursor exceeds canonical transcript')
        self.position = position
        return position

    # LLM: 清单封印段边界与SHA；仅段字节不存在时给出可跳过的end，索引或内容损坏不放宽。
    # 函数用途: 按虚拟偏移查找包含该字节的冷段。
    def _segment(self):
        if self.cached is not None and self.cached[0]['start'] <= self.position < self.cached[0]['end']:
            return self.cached
        from ..common.nofollow_fs import read_bytes_beneath

        low, high = 1, self.manifest['segment_count']
        while low <= high:
            sequence = (low + high) // 2
            descriptor = self.index.get(self.manifest['index'], f'segment:{sequence}')
            if not isinstance(descriptor, dict):
                raise DataCorruptionError('canonical transcript segment is missing')
            if self.position < descriptor['start']:
                high = sequence - 1
            elif self.position >= descriptor['end']:
                low = sequence + 1
            else:
                size = descriptor['end'] - descriptor['start']
                if not 0 < size <= TRANSCRIPT_MAX_SEGMENT_BYTES:
                    raise DataCorruptionError('canonical transcript segment exceeds byte budget')
                parts = (*self._parts, 'archive', self.manifest['thread_id'], f'seg-{sequence:020d}.jsonl')
                observation = None
                if self.read_budget is not None:
                    budget = self.read_budget
                    claim = getattr(budget, 'claim_atomic_record', None)
                    if budget.exhausted() or (size > budget.max_bytes - budget.size
                            and (not callable(claim) or not claim())):
                        raise MessageReadDeferred
                    from ..common.nofollow_fs import read_bytes_snapshot_beneath

                    observation = read_bytes_snapshot_beneath(self._base, parts, max_bytes=size,
                                                               require_dir_fd=self.root is not None)
                    raw = observation.content if observation is not None else None
                    budget.charge(size=len(raw) if raw is not None else 0)
                else:
                    raw = read_bytes_beneath(self._base, parts, max_bytes=size, require_dir_fd=self.root is not None)
                if raw is None:
                    raise TranscriptColdSegmentMissing(descriptor['end'])
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != descriptor['sha256']:
                    raise DataCorruptionError('canonical transcript segment digest or length mismatches')
                if observation is not None:
                    self.observed_segments[parts] = ColdSegmentObservation(parts, observation.stat,
                        observation.parents, observation.changed_ns, descriptor['start'], descriptor['end'])
                self.cached = descriptor, raw
                return self.cached
        raise DataCorruptionError('message cursor is outside canonical segments')

    # LLM: 只在冻结尾界内逐段读取；每个冷段先核完整SHA，热段沿保留的同一FD读取，短读不能当EOF。
    # 函数用途: 从虚拟会话中读取明确数量原始字节。
    def read(self, size=-1):
        remaining = self.end - self.position if size < 0 else min(size, self.end - self.position)
        parts = []
        while remaining:
            if self.position >= self.base:
                wanted = remaining
                self.hot.seek(self.position - self.base)
                if self.read_budget is not None and wanted > self.read_budget.max_bytes - self.read_budget.size:
                    raise MessageReadDeferred('message hot read exceeds budget')
                raw = self.hot.read(wanted)
                if self.read_budget is not None:
                    self.read_budget.charge(size=len(raw))
            else:
                descriptor, block = self._segment()
                wanted = min(remaining, descriptor['end'] - self.position)
                begin = self.position - descriptor['start']
                raw = block[begin:begin + wanted]
            if len(raw) != wanted:
                raise DataCorruptionError('canonical transcript truncated during read')
            parts.append(raw)
            self.position += wanted
            remaining -= wanted
        return b''.join(parts)

    # LLM: 冷段只在完整LF边界切分，跨段仍保持同一逻辑记录；字节预算由原分页调用方裁决。
    # 函数用途: 读取一条真实消息行而不是按Unicode分隔符拆分正文。
    def readline(self, size=-1):
        if self.position == self.end or size == 0:
            return b''
        if self.position >= self.base:
            self.hot.seek(self.position - self.base)
            amount = self.end - self.position if size < 0 else min(size, self.end - self.position)
            raw = self.hot.readline(amount)
        else:
            descriptor, block = self._segment()
            begin = self.position - descriptor['start']
            end = block.find(b'\n', begin) + 1
            if not end:
                raise DataCorruptionError('canonical transcript segment ends inside a row')
            if size >= 0:
                end = min(end, begin + size)
            raw = block[begin:end]
        if not raw:
            raise DataCorruptionError('canonical transcript truncated during line read')
        self.position += len(raw)
        return raw


# LLM: 冷索引仅指向本线程不可变冷段原行；必须按实际字节hash读回，不把缓存地址当证据。
# 函数用途: 为精确ID及幂等键恢复冷消息与原虚拟位置。
def cold_message_lookup(path: Path, key: str, *, reader=None, read_budget=None):
    if reader is None:
        if not path.exists() and transcript_manifest(path) is None:
            return None
        with TranscriptReader(path) as frozen:
            return cold_message_lookup(path, key, reader=frozen, read_budget=read_budget)
    manifest = reader.manifest
    if manifest is None:
        return None
    address = (reader.index.get(manifest['index'], key) if read_budget is None
               else reader.index.get(manifest['index'], key, read_budget=read_budget))
    if address is None:
        return None
    if read_budget is not None and address['length'] > read_budget.max_bytes - read_budget.size:
        raise MessageReadDeferred('message row exceeds read budget')
    reader.seek(address['offset'])
    raw = reader.read(address['length'])
    if hashlib.sha256(raw).hexdigest() != address['sha256']:
        raise DataCorruptionError('canonical cold message digest mismatches')
    entry = _message_from_line(raw, manifest['thread_id'])
    actual = f'id:{entry.message_id}' if key.startswith('id:') else f'dedupe:{entry.metadata.get("dedupe_key", "")}'
    if actual != key:
        raise DataCorruptionError('canonical cold message identity mismatches')
    return entry, address


# LLM: 仅原线程CAS成功后、持消息锁调用；覆盖只认冷副本（禁热回退），未达阈值不要求副本；prepared封印前缀和逻辑代次。
# 对非终态、活动索引或未知任务保守pin；终态任务仍须被本次thread摘要精确覆盖，原字节保存在冷段。
# 函数用途: 冷存最长安全前缀，保留首个阻塞行及后续原文；阻塞位置为热文件的零基行号。
def rotate_committed_transcript(
    storage, thread, *, compact_root: str | Path | None = None,
    cold_segment_period: Literal["day", "week"] | None = None, cold_segment_max_bytes: int = 0,
):
    from inspect import signature

    from ..common.nofollow_fs import write_bytes_atomic_beneath, write_text_atomic_beneath
    from .compact_checkpoint import _cold_checkpoint
    from .compact_scope import THREAD_COMPACT_SCOPE, CompactScope
    from .compact_summary_view import _IndexedMessageCoverage, _validated_carried_metadata
    from .message_selection import _validated_positions, message_position_index
    from .store_io import ImmutableJsonIndex

    if cold_segment_period not in (None, 'day', 'week'):
        raise ValueError('TRANSCRIPT_COLD_PERIOD_INVALID: use day or week; not_started')
    if type(cold_segment_max_bytes) is not int or cold_segment_max_bytes < 0:
        raise ValueError('TRANSCRIPT_COLD_LIMIT_INVALID: use a nonnegative byte limit; not_started')
    # 共享阈值可缩小分卷。定点读需先核整段，仍受原读取窗口限制。
    segment_bytes = min(cold_segment_max_bytes or _TRANSCRIPT_SEGMENT_BYTES, _TRANSCRIPT_SEGMENT_BYTES)

    result = {'rotated_rows': 0, 'blocked': None}
    path = storage.message_path(thread.thread_id)
    if not path.exists() or not thread.compact_checkpoint_id:
        return result
    if not manifest_absent_in_settled_dir(path) and _read_local_manifest_bytes(path) is not None:
        with transcript_write_boundary(path, durable=False):
            recover_transcript_transition(path)
    before = transcript_manifest(path)
    base = before['hot_base'] if before else 0
    through = complete_message_offset(path)
    positions = message_position_index(path, through, message_locked=False)
    _validated_positions(positions, thread.thread_id)
    boundary = positions.by_id.get(thread.compacted_through_message_id)
    if boundary is None or base + boundary.address.offset + boundary.address.length != thread.compacted_through_byte_offset:
        return result
    cut = boundary.address.offset
    count = sum(position.address.offset < cut for position in positions.entries)
    if not cut:
        return result
    rotation_due = cut >= TRANSCRIPT_ROTATE_BYTES or count >= TRANSCRIPT_ROTATE_ROWS
    compact_root = storage.resolve_compact_root(compact_root)
    try:
        args = (compact_root, thread.thread_id, thread.compact_checkpoint_id)
        # 只对参数绑定失败走旧接口；读取内部TypeError仍由外层按冷副本无效处理，不重试。
        try:
            signature(_cold_checkpoint).bind(*args, fallback_hot=False)
        except TypeError:
            row = _cold_checkpoint(*args)
        else:
            row = _cold_checkpoint(*args, fallback_hot=False)
        if (row is None or row.get('schema') != 'conversation_compact_checkpoint.v3'
                or CompactScope.from_dict(row['scope']) != THREAD_COMPACT_SCOPE
                or row.get('source_kind') not in {'transcript', 'transcript_and_tool_archive'}
                or row['generation'] != thread.compact_generation
                or row['source_end_message_id'] != thread.compacted_through_message_id
                or row['source_end_byte_offset'] != thread.compacted_through_byte_offset
                or row['summary_sha256'] != hashlib.sha256(thread.summary.encode('utf-8')).hexdigest()):
            raise ValueError('committed cold checkpoint does not match thread head')
        meta = _validated_carried_metadata(row)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        # 小样本不要求冷副本存在；有有效证据时仍扫描并如实报告阻塞。
        if not rotation_due:
            return result
        raise DataCorruptionError('committed cold compact checkpoint is missing or invalid') from exc
    coverage_index = ImmutableJsonIndex(compact_root, ('evidence', thread.thread_id, 'indexes'))
    coverage = _IndexedMessageCoverage(meta['recent_messages'], coverage_index, meta['messages'], meta['message_count'],
                                       thread.compact_checkpoint_id, meta.get('checkpoint_lineage'))
    count, cut = _safe_rotation_prefix(storage, thread, path, cut, coverage, result, cold_segment_period)
    from .transcript_coverage_proof import publish_coverage_proof

    end = boundary.address.offset + boundary.address.length
    if not cut:
        publish_coverage_proof(compact_root, thread, positions, end, 0, positions.identity, coverage)
        return result
    after = dict(before) if before else {
        'schema': 'conversation_transcript_segments.v1', 'thread_id': thread.thread_id,
        'hot_base': 0, 'segment_count': 0, 'cold_message_count': 0,
        'index': None, 'chain_sha256': hashlib.sha256(b'').hexdigest(),
    }
    # 大段冷段复制放在写事务外面，不长时间占写事务。
    index = ImmutableJsonIndex(path.parent, ('archive', thread.thread_id, 'index'), durable_nodes=True)
    with index.write_batch(), path.open('rb') as handle:
        old_source = _descriptor_generation(handle)
        _stage_transcript_segments(
            handle, path, after, index, base, cut, cold_segment_period, segment_bytes,
        )
    after.update({'hot_base': base + cut, 'checkpoint_id': thread.compact_checkpoint_id,
                  'generation': thread.compact_generation, 'boundary_message_id': thread.compacted_through_message_id,
                  'summary_sha256': row['summary_sha256']})
    # 切换时进入与追加、封尾共用的写边界：重核、补抄新追加尾巴、替换热文件、更新清单并记轮转血缘。
    with transcript_write_boundary(path, durable=False) as tx_conn:
        recover_transcript_transition(path)
        if transcript_manifest(path) != before:
            raise message_source_changed(path.stem, 'hot transcript manifest changed during rotation staging',
                                         invariant='stable_rotation_source')
        with path.open('rb') as handle:
            current_source = _descriptor_generation(handle)
            same_or_appended = (
                current_source == old_source
                or (
                    current_source[:2] == old_source[:2]
                    and current_source[2] > old_source[2]
                    and current_source[5:7] == old_source[5:7]
                )
            )
            if not same_or_appended:
                raise message_source_changed(path.stem, 'hot transcript changed during rotation staging',
                                             invariant='stable_rotation_source')
            current_through = complete_jsonl_end(handle, current_source[2])
            old_frontier = _transcript_frontier(handle, current_through)
            handle.seek(cut)
            tail = handle.read()
            old_stat = os.fstat(handle.fileno())
        stage = f'.{path.name}.rotation-{after["segment_count"]}.stage'
        write_bytes_atomic_beneath(path.parent, (stage,), tail)
        new_stat = path.with_name(stage).stat()
        with path.with_name(stage).open('rb') as handle:
            end = complete_jsonl_end(handle, handle.seek(0, 2))
            after['hot_frontier'] = _transcript_frontier(handle, end)
        after['rotation_id'] = _transcript_rotation_id(after)
        after['hot_identity'] = [new_stat.st_dev, new_stat.st_ino]
        pending = {'phase': 'prepared', 'before': before, 'after': after,
                   'old_frontier': old_frontier,
                   'old_identity': [old_stat.st_dev, old_stat.st_ino], 'new_identity': [new_stat.st_dev, new_stat.st_ino]}
        invalidate_manifest_dir(path)
        write_text_atomic_beneath(path.parent, (path.with_suffix('.manifest.json').name,), dumps(_manifest_chunk_witness(pending, encode=True), sort_keys=True) + '\n')
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.replace(stage, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(directory)
        invalidate_manifest_dir(path)
        write_text_atomic_beneath(path.parent, (path.with_suffix('.manifest.json').name,), dumps(_manifest_chunk_witness(after, encode=True), sort_keys=True) + '\n')
        try:
            rotated = _path_generation(path)
            if (_plain_hot_source(current_source) and _plain_hot_source(rotated)
                    and current_source[:2] == (old_stat.st_dev, old_stat.st_ino)
                    and rotated[:3] == (new_stat.st_dev, new_stat.st_ino, len(tail))
                    and current_source[2] == cut + len(tail)):
                if tx_conn is not None:
                    resolved = resolve_transcript_owner_dedupe(path)
                    generation = _record_transcript_rotation_runtime(
                        tx_conn, resolved[1], current_source, rotated, before, after,
                    )
                else:
                    with _hot_dedupe_db(path, create=True) as conn:
                        generation = _record_transcript_rotation(conn, current_source, rotated, before, after)
                _HOT_APPEND_GENERATIONS.put((os.path.abspath(path), after["rotation_id"]), generation)
        except (OSError, sqlite3.Error, ValueError):
            logger.debug("TRANSCRIPT_ROTATION_LINEAGE_DEFERRED thread=%s", path.stem, exc_info=True)
    result['rotated_rows'] = count
    publish_coverage_proof(compact_root, thread, positions, end, cut, (new_stat.st_dev, new_stat.st_ino), coverage)
    return result


# LLM: 安全前缀合同不变：按行序首个阻塞行获胜——任务pin行（无论是否已覆盖）或未覆盖的可选user/assistant行，
#   阻塞行及其后缀留热。首遍按序判pin并止于首个pin行；其前可选行的覆盖只做一次批量求交（共享前缀查索引、
#   同一SQLite作用域），不逐行根到叶；行体只留轻量字段。
# 函数用途: 返回满足大小或日历条件的安全前缀，并在result中记录首个安全阻塞行。
def _safe_rotation_prefix(storage, thread, path, cut, coverage, result, period):
    from bisect import bisect_left

    from ..io.sqlite_scope import sqlite_connection_reuse
    from .models import is_audit_background_transcript_entry

    current_bucket = _transcript_bucket(period, thread.compact_updated_at)
    recent_start = None
    entry_offsets, selectable, task_pins, position = [], [], {}, 0
    with path.open('rb') as handle:
        while handle.tell() < cut:
            offset = handle.tell()
            raw = handle.readline(cut - handle.tell())
            entry = _message_from_line(raw, thread.thread_id, skip_blank=True)
            if entry is None:
                position += 1
                continue
            if _entry_has_task_pin(storage, thread, entry, task_pins):
                task_id = next(str(entry.metadata[name]) for name in
                               ('task_id', 'conversation_task_id', 'background_task_id')
                               if task_pins.get(str(entry.metadata.get(name) or '')))
                result['blocked'] = {'reason_code': 'task_pin', 'position': position, 'task_id': task_id}
                cut = offset
                break
            if current_bucket is not None and recent_start is None:
                bucket = _transcript_bucket(period, entry.created_at)
                if bucket is None or bucket >= current_bucket:
                    recent_start = offset
            entry_offsets.append(offset)
            if entry.role in {'user', 'assistant'} and not is_audit_background_transcript_entry(entry):
                selectable.append((offset, position, entry.message_id))
            position += 1
    with sqlite_connection_reuse():
        covered = coverage & frozenset(item[2] for item in selectable)
    for offset, position, message_id in selectable:
        if message_id not in covered:
            result['blocked'] = {'reason_code': 'uncovered', 'position': position, 'task_id': None}
            cut = offset
            break
    count = bisect_left(entry_offsets, cut)
    if cut >= TRANSCRIPT_ROTATE_BYTES or count >= TRANSCRIPT_ROTATE_ROWS:
        return count, cut
    if current_bucket is None:
        return 0, 0
    # 未达大小门时只转已经结束的周期，遇到当前期、未来或未知时间即保留该行和其后缀。
    aged_cut = cut if recent_start is None else min(cut, recent_start)
    aged_count = bisect_left(entry_offsets, aged_cut)
    return (aged_count, aged_cut) if aged_count else (0, 0)


# LLM: 原TaskLink及当前线程活动索引是任务生命周期事实；缺失/损坏/错线程均保守保留，不靠消息文字猜终态。
# 函数用途: 在一次持锁冷转中按准确任务身份缓存pin判断，终态已覆盖历史不永久阻挡分卷。
def _entry_has_task_pin(storage, thread, entry, pins):
    from .models import THREAD_TASK_LINK_INACTIVE_STATUSES
    from .store_tasks import _read_task_link

    for name in ('task_id', 'conversation_task_id', 'background_task_id'):
        task_id = str(entry.metadata.get(name) or '')
        if not task_id:
            continue
        if task_id not in pins:
            link, error = _read_task_link(storage.task_path(task_id), task_id)
            pins[task_id] = (task_id in thread.active_task_ids or error is not None or link is None
                             or link.thread_id != thread.thread_id
                             or str(link.status).strip().lower() not in THREAD_TASK_LINK_INACTIVE_STATUSES)
        if pins[task_id]:
            return True
    return False


def _transcript_bucket(period, timestamp):
    if period is None or not timestamp:
        return None
    try:
        return cold_segment_bucket(period, timestamp)
    except ValueError:
        # 遗留消息的时间可能超出平台日历范围，原字节与逻辑偏移仍有效。
        return None


def _stage_transcript_segments(handle, path, manifest, index, start, cut, period, max_bytes):
    """按原始偏移连续封存各时间段。迟到消息单独切段，未知时间和空行保留原字节。"""
    handle.seek(0)
    lines, row_keys = [], []
    length, bucket, has_message = 0, None, False
    while handle.tell() < cut:
        raw = handle.readline(min(cut - handle.tell(), TRANSCRIPT_MAX_SEGMENT_BYTES + 1))
        if not raw or len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES or not raw.endswith(b'\n'):
            raise MessagePageBudgetExceeded('canonical message row exceeds cold segment budget or is incomplete')
        entry = _message_from_line(raw, manifest['thread_id'], skip_blank=True)
        next_bucket = bucket if entry is None else _transcript_bucket(period, entry.created_at)
        if lines and (length + len(raw) > max_bytes or has_message and next_bucket != bucket):
            _save_transcript_segment(path, manifest, index, start, b''.join(lines), row_keys=row_keys)
            start += length
            lines, row_keys, length, has_message = [], [], 0, False
        lines.append(raw)
        row_keys.append(_transcript_index_keys(entry))
        length += len(raw)
        if entry is not None:
            bucket, has_message = next_bucket, True
    if lines:
        _save_transcript_segment(path, manifest, index, start, b''.join(lines), row_keys=row_keys)


def _transcript_index_keys(entry):
    if entry is None:
        return ()
    message_key = f'id:{entry.message_id}'
    dedupe = str(entry.metadata.get('dedupe_key') or '').strip()
    if dedupe and not is_display_checkpoint(entry):
        return message_key, f'dedupe:{dedupe}'
    return (message_key,)


# LLM: 原字节先耐久保存，再更新不可变地址根；首ID/首幂等键不能被后来相同身份覆盖，display也保存原样。
# 函数用途: 保存单个完整冷段及精确来源/幂等索引，不发布消息清单。
def _save_transcript_segment(path, manifest, index, start, raw, *, row_keys=None):
    from ..common.nofollow_fs import write_bytes_atomic_beneath

    sequence = manifest['segment_count'] + 1
    thread_id = manifest['thread_id']
    write_bytes_atomic_beneath(path.parent, ('archive', thread_id, f'seg-{sequence:020d}.jsonl'), raw)
    offset, additions = start, []
    if row_keys is None:
        row_keys = (
            _transcript_index_keys(_message_from_line(line, thread_id, skip_blank=True))
            for line in io.BytesIO(raw)
        )
    for line, keys in zip(io.BytesIO(raw), row_keys, strict=True):
        manifest['chain_sha256'] = hashlib.sha256(bytes.fromhex(manifest['chain_sha256']) + line).hexdigest()
        if keys:
            manifest['cold_message_count'] += 1
            address = {'offset': offset, 'length': len(line), 'sha256': hashlib.sha256(line).hexdigest()}
            additions.extend((key, address) for key in keys)
        offset += len(line)
    # 整段一次并入：与逐键“缺才写”同一根，已有身份保留首地址，不为每行复制索引路径。
    root = index.put_absent(manifest['index'], additions)
    descriptor = {'start': start, 'end': start + len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    manifest['index'] = index.put(root, f'segment:{sequence}', descriptor)
    manifest['segment_count'] = sequence
