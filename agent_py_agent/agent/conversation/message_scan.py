# LLM: 读口冻结canonical布局；写口仅在原消息锁及获胜线程CAS后冷转；达阈值时冷副本缺失/无效显式报损坏，清单不授予覆盖权。
# 模块用途: 提供冷热消息扫描、完整行分页、幂等查找及耐久分卷转换和prepared恢复。
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from json import dumps
from pathlib import Path
from types import TracebackType
from typing import BinaryIO
from weakref import WeakValueDictionary

from ..common.cache_freshness import cache_stat_signature
from ..common.nofollow_fs import file_descriptor_change_ns, file_identity_snapshot
from ..io.cursor_cache import CursorCache, note_seen
from ..runtime_errors import DataCorruptionError, RecoverableRuntimeError
from . import transcript_generation
from .display_checkpoint import is_display_checkpoint
from .models import MessageLogEntry
from .store_io import ImmutableIndexNodeMissing, complete_jsonl_end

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
# 每代只驻留摘要状态与偏移，不保存原始消息或文件句柄。
_TRANSCRIPT_FRONTIERS = CursorCache(256)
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


# 每个待续读片只保存两个清单摘要及一份位置，不保存消息正文或打开的文件。
_PENDING_READ_LIMIT = 256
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
            elif entry is not None or len(self.entries) < _PENDING_READ_LIMIT:
                # 完成的小文件不占槽；容量满时保留已在验证的旧格式 SHA 上下文。
                self.entries[key] = (time.monotonic(), state)
                self.entries.move_to_end(key)


_pending_reads = _PendingReads()


class MessageReadDeferred(Exception):
    """本片字节/时间未借到，不是损坏或EOF，原消费者可从同一位置续办。"""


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


@contextmanager
def _hot_dedupe_db(path: Path, *, create=False, read_only=False):
    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
    from ..io.sqlite_probe import require_plain_sqlite_files
    from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth

    db = path.with_name("." + path.name + ".dedupe.sqlite3")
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
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            conn.execute("CREATE TABLE IF NOT EXISTS head (id INTEGER PRIMARY KEY CHECK(id=1), source TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS first_row (key BLOB PRIMARY KEY, start INTEGER NOT NULL, "
                         "size INTEGER NOT NULL, digest BLOB NOT NULL) WITHOUT ROWID")
        yield conn


def _key_digest(key):
    return hashlib.sha256(key.encode("utf-8", "surrogatepass")).digest()


def _projected_dedupe(path, handle, source, key):
    """代次和已扫描完整尾界一致才可采用否定；阳性必须回读原行。"""
    try:
        with _hot_dedupe_db(path, read_only=True) as conn:
            if conn.execute("SELECT source FROM head WHERE id=1").fetchone() != (dumps(source),):
                return False, None
            address = conn.execute("SELECT start,size,digest FROM first_row WHERE key=?", (_key_digest(key),)).fetchone()
            if address is None:
                return True, None
            if not 0 <= address[0] < address[0] + address[1] <= source[2]:
                return False, None
            row = _indexed_dedupe_message(handle, key, address)
            return row is not None, row
    except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
        return False, None


def _all_dedupe_addresses(handle, end):
    handle.seek(0)
    while handle.tell() < end:
        start = handle.tell()
        raw = handle.readline(end - start)
        entry = _dedupe_message_from_line(raw)
        if entry is not None and not is_display_checkpoint(entry):
            key = str(entry.metadata.get("dedupe_key") or "").strip()
            if key:
                yield _key_digest(key), start, len(raw), hashlib.sha256(raw).digest()


def _rebuild_hot_dedupe(path, handle, index):
    # 旧代只在一次事务中替换；每个热代的不同键至多一条定长地址，不保存正文或冷代历史。
    try:
        with _hot_dedupe_db(path, create=True) as conn:
            conn.execute("DELETE FROM first_row")
            rows = ((_key_digest(key), *address) for key, address in index.key_offsets.items())
            if any(index.historical_seen):
                rows = _all_dedupe_addresses(handle, index.scanned_offset)
            conn.executemany("INSERT OR IGNORE INTO first_row VALUES (?,?,?,?)", rows)
            conn.execute("INSERT OR REPLACE INTO head VALUES (1,?)", (dumps(index.source),))
            conn.execute("PRAGMA incremental_vacuum(8)")
    except (OSError, sqlite3.Error, ValueError):
        logger.debug("消息幂等索引暂不可重建，沿原热账核验", exc_info=True)


def _advance_hot_dedupe(path, before, after, key, address):
    # JSONL 写入先成功；索引事务中断会留下旧代，下次按规范文件重建。
    try:
        with _hot_dedupe_db(path, create=not address[0]) as conn:
            if not address[0]:
                conn.execute("DELETE FROM first_row")
                conn.execute("INSERT OR REPLACE INTO head VALUES (1,?)", (dumps(after),))
            elif conn.execute("UPDATE head SET source=? WHERE id=1 AND source=?",
                              (dumps(after), dumps(before))).rowcount != 1:
                return
            if key:
                conn.execute("INSERT OR IGNORE INTO first_row VALUES (?,?,?,?)", (_key_digest(key), *address))
    except (OSError, sqlite3.Error, ValueError):
        logger.debug("消息已追加，幂等索引等待重建", exc_info=True)


def find_message_dedupe(path: Path, key: str, *, persist=False) -> MessageLogEntry | None:
    """冷段由已封印索引点查；热段由同一代次的派生索引定位并读回原行。"""
    cache_key = str(path)
    with _dedupe_file_lock(cache_key):
        try:
            cold = cold_message_lookup(path, f'dedupe:{key}') if key else None
        except (ImmutableIndexNodeMissing, TranscriptColdSegmentMissing):
            cold = None
            logger.warning('TRANSCRIPT_COLD_LAYER_MISSING thread=%s op=dedupe', path.stem)
        hot = _find_message_dedupe_locked(path, cache_key, key, persist=persist)
        return cold[0] if cold is not None else hot


def _find_message_dedupe_locked(path: Path, cache_key: str, key: str, *, persist=False) -> MessageLogEntry | None:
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
        if persist and key and index is None and trusted:
            usable, existing = _projected_dedupe(path, handle, source, key)
            if usable:
                if _path_generation(path) != source or _descriptor_generation(handle) != source:
                    raise message_source_changed(path.stem, "canonical message source changed during dedupe lookup",
                                                 invariant="stable_source_during_dedupe")
                return existing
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
            if persist and not cursor and trusted:
                _rebuild_hot_dedupe(path, handle, index)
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
                or _generation_anchor(after) is None):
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
            else:
                _remember_dedupe_key(handle, index.key_offsets, index.historical_seen, key, address)
        if _path_generation(path) != after or _descriptor_generation(handle) != after:
            return
    _advance_hot_dedupe(path, before, after, key, address)
    if manifest is not None:
        frontier_key = _frontier_key(path, manifest.get('rotation_id'), manifest['hot_frontier'])
        frontier = _TRANSCRIPT_FRONTIERS.get(frontier_key)
        if frontier is not None and frontier.matches is True and frontier.source == before:
            # 只有相同文件的已核完整前缀可随原写锁中的单条追加继承，含 Windows 的实际 ChangeTime。
            _TRANSCRIPT_FRONTIERS.put(frontier_key, replace(frontier, source=after))
    if index is not None:
        index.prefix.update(raw)
        index.source, index.scanned_offset, index.trusted = after, after[2], True
        _publish_dedupe_index(cache_key, index)


# LLM: 固定LF尾界内严格解析，空白仍计hash；可选地址visitor只生成临时引用，原inode及取消在读取边界检查。
# 函数用途: 不保存全量正文地扫描canonical消息及原行地址，坏行、截断或换文件拒绝整个来源。
def scan_message_snapshot(path: Path, thread_id: str, through: int, visitor, *, address_visitor=None,
                          expected_identity=None, interrupt_check=None) -> str:
    import hashlib

    from .compact_guard import raise_if_compact_interrupted

    raise_if_compact_interrupted(interrupt_check)
    digest = hashlib.sha256()
    try:
        handle = path.open("rb")
    except FileNotFoundError:
        if through == 0:
            return digest.hexdigest()
        raise
    with handle:
        stat = os.fstat(handle.fileno())
        if expected_identity is not None and expected_identity != (stat.st_dev, stat.st_ino):
            raise message_source_changed(thread_id, "canonical message source changed during selection",
                                         invariant="stable_source_during_selection")
        _validate_boundary(handle, through, handle.seek(0, 2))
        handle.seek(0)
        while handle.tell() < through:
            raise_if_compact_interrupted(interrupt_check)
            offset = handle.tell()
            line = handle.readline(through - handle.tell())
            if not line.endswith(b"\n"):
                raise DataCorruptionError("canonical transcript truncated during source scan")
            digest.update(line)
            entry = _message_from_line(line, thread_id, skip_blank=True)
            if entry is not None:
                visitor(entry)
                if address_visitor is not None:
                    address_visitor(entry, offset, len(line), hashlib.sha256(line).digest())
            del entry, line
        raise_if_compact_interrupted(interrupt_check)
    return digest.hexdigest()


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


def _frontier_key(path, generation, proof):
    return (os.path.abspath(path), generation, proof['bytes'], proof['lines'], proof['sha256'],
            proof.get('chunk_chain_sha256'))


def _frontier_checkpoint(path, key, source, slot, *, progress=None):
    """每个热文件只有新旧两个校验水位；绑定布局、原 FD 代次、边界和已核分块摘要。"""
    try:
        with _hot_dedupe_db(path, create=progress is not None, read_only=progress is None) as conn:
            identity = dumps([key[1:], source], separators=(",", ":"))
            if progress is None:
                row = conn.execute("SELECT offset,lines,chain FROM frontier WHERE slot=? AND identity=?",
                                   (slot, identity)).fetchone()
                if row:
                    offset, lines, chain = row
                    if (type(offset) is int and 0 < offset < key[2] and offset % _FRONTIER_CHUNK_BYTES == 0
                            and type(lines) is int and 0 <= lines <= min(offset, key[3])
                            and isinstance(chain, bytes) and len(chain) == 32):
                        return _FrontierProgress(source, offset, lines, None, chain=chain)
            elif not progress.offset:
                conn.execute("DELETE FROM frontier WHERE slot=? AND identity=?", (slot, identity))
            else:
                conn.execute("CREATE TABLE IF NOT EXISTS frontier (slot INTEGER PRIMARY KEY, identity TEXT NOT NULL, "
                             "offset INTEGER NOT NULL, lines INTEGER NOT NULL, chain BLOB NOT NULL)")
                conn.execute("INSERT INTO frontier VALUES (?,?,?,?,?) ON CONFLICT(slot) DO UPDATE SET "
                             "identity=excluded.identity, offset=excluded.offset, lines=excluded.lines, chain=excluded.chain "
                             "WHERE identity<>excluded.identity OR offset<excluded.offset",
                             (slot, identity, progress.offset, progress.lines, progress.chain))
    except (OSError, ValueError, sqlite3.Error):
        # 只读挂载、旧库或锁竞争仍可使用消费轮次持有的原 SHA 上下文。
        pass
    return None


def _verify_transcript_frontier(handle, proof, path, generation, read_budget, *, slot=0):
    source = _descriptor_generation(handle)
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
    if saved is not None and saved.source != source:
        saved = None
    if saved is not None and saved.matches is not None:
        return saved.matches
    chained = 'chunk_chain_sha256' in proof
    # 只有主动的后台读片可保存派生水位；只读快照和无预算读取不产生副作用。
    durable = chained and anchor is not None and owner is not None
    if saved is None and durable:
        saved = _frontier_checkpoint(path, key, source, slot)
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
    if _descriptor_generation(handle) != source:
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
                _frontier_checkpoint(path, key, source, slot, progress=fresh)
                _TRANSCRIPT_FRONTIERS.put(key, fresh)
                if owner is not None:
                    owner[key] = fresh
                if read_budget is None:
                    original = _transcript_frontier(handle, through, chunked=False)
                    if _descriptor_generation(handle) != source:
                        raise message_source_changed(path.stem, "canonical transcript changed during prefix verification",
                                                     invariant="stable_source_during_prefix_verification")
                    return original == {k: proof[k] for k in ('bytes', 'lines', 'sha256')}
                raise MessageReadDeferred('message frontier checkpoint requires original SHA-256 verification')
    if anchor is not None and (offset or matches is not None):
        progress = _FrontierProgress(source, offset, lines, digest, matches, chain, leaf)
        _TRANSCRIPT_FRONTIERS.put(key, progress)
        if owner is not None:
            owner[key] = progress
        elif keep_legacy:
            _pending_reads.finish(pending_key, previous, progress if matches is None else None)
        if checkpoint is not None and (matches is None or saved is not None):
            checked_offset, checked_lines, checked_chain = checkpoint
            _frontier_checkpoint(path, key, source, slot, progress=_FrontierProgress(
                source, checked_offset, checked_lines, None, chain=checked_chain))
    if matches is None:
        raise MessageReadDeferred('message integrity frontier needs another read slice')
    return matches


def _transcript_prefix_matches(handle, state, *, frontier=_TRANSCRIPT_FRONTIER_UNSET,
                               path=None, read_budget=None):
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
                                           slot=int(frontier is not _TRANSCRIPT_FRONTIER_UNSET))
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

    base, parts = _transcript_base(path, root)
    raw = read_bytes_beneath(base, (*parts, path.with_suffix('.manifest.json').name), max_bytes=65536,
                             require_dir_fd=root is not None)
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
                stamp = os.fstat(handle.fileno())
                if 'old_frontier' in state or 'rotation_id' in state['after']:
                    old = _transcript_prefix_matches(handle, state['before'], frontier=state['old_frontier'],
                                                     path=path, read_budget=read_budget)
                    new = _transcript_prefix_matches(handle, state['after'], path=path, read_budget=read_budget)
                    if old == new:
                        raise ValueError('pending transcript frontiers do not select a unique generation')
                    state = state['before'] if old else state['after']
                else:
                    identity = [stamp.st_dev, stamp.st_ino]
                    if identity == state['old_identity']:
                        state = state['before']
                    elif identity == state['new_identity']:
                        state = state['after']
                    else:
                        raise ValueError('legacy pending transcript lacks a portable integrity frontier')
                if (stamp.st_dev, stamp.st_ino) != _hot_transcript_identity(path, root):
                    raise message_source_changed(path.stem, 'pending transcript replaced during selection',
                                                 invariant='stable_layout_during_snapshot_open')
        _validate_transcript_manifest(state, path)
        return state
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise DataCorruptionError('canonical transcript segment manifest is invalid') from exc


# LLM: writer必须已持原消息锁；内容校验后更新物理观察，正常读不写；prepared只完成被前缀选中的布局。
# 函数用途: 在后续追加前收口冷热转换并平滑更新设备观察，不覆盖迟到追加。
def recover_transcript_transition(path: Path):
    from ..common.nofollow_fs import read_bytes_beneath, write_text_atomic_beneath

    name = path.with_suffix('.manifest.json').name
    raw = read_bytes_beneath(path.parent, (name,), max_bytes=65536)
    if raw is None:
        return
    state = _manifest_chunk_witness(json.loads(raw), encode=False)
    selected = transcript_manifest(path)
    pending = state.get('phase') == 'prepared'
    if selected is None:
        selected = {'schema': 'conversation_transcript_segments.v1', 'thread_id': state['after']['thread_id'],
                    'hot_base': 0, 'segment_count': 0, 'cold_message_count': 0,
                    'index': None, 'chain_sha256': hashlib.sha256(b'').hexdigest()}
    with path.open('rb') as handle:
        if not _transcript_prefix_matches(handle, selected, path=path):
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
    def __init__(self, path: Path, *, complete_only=True, root: Path | None = None, read_budget=None):
        from .store_io import ImmutableJsonIndex

        self.path, self.root = path, root
        self.read_budget = read_budget
        self.observed_segments: dict[tuple, ColdSegmentObservation] = {}
        self._base, self._parts = _transcript_base(path, root)
        # 省略root时按原单参数形式调用，保持模块级清单读取入口的原调用合同。
        options = {"root": root} if root is not None else {}
        if read_budget is not None:
            options["read_budget"] = read_budget
        def manifest():
            return transcript_manifest(path, **options)
        for _attempt in range(4):
            self.manifest = manifest()
            self.hot = _open_hot_transcript(path, root)
            try:
                current = manifest()
                stamp = os.fstat(self.hot.fileno())
                if current == self.manifest and (stamp.st_dev, stamp.st_ino) == _hot_transcript_identity(path, root):
                    self.opened_source = _source_generation(stamp, file_descriptor_change_ns(self.hot.fileno(), stamp))
                    if not _transcript_prefix_matches(self.hot, self.manifest, path=path, read_budget=read_budget):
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
        physical_end = self.hot.seek(0, 2)
        try:
            if read_budget is not None and _descriptor_generation(self.hot) != self.opened_source:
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
def rotate_committed_transcript(storage, thread, *, compact_root: str | Path | None = None):
    from inspect import signature

    from ..common.nofollow_fs import write_bytes_atomic_beneath, write_text_atomic_beneath
    from .compact_checkpoint import _cold_checkpoint
    from .compact_scope import THREAD_COMPACT_SCOPE, CompactScope
    from .compact_summary_view import _IndexedMessageCoverage, _validated_carried_metadata
    from .message_selection import _validated_positions, message_position_index
    from .store_io import ImmutableJsonIndex

    result = {'rotated_rows': 0, 'blocked': None}
    path = storage.message_path(thread.thread_id)
    if not path.exists() or not thread.compact_checkpoint_id:
        return result
    recover_transcript_transition(path)
    before = transcript_manifest(path)
    base = before['hot_base'] if before else 0
    through = complete_message_offset(path)
    positions = message_position_index(path, through)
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
    count, cut = _first_rotation_blocker(storage, thread, path, cut, coverage, result)
    from .transcript_coverage_proof import publish_coverage_proof

    end = boundary.address.offset + boundary.address.length
    if not cut or (cut < TRANSCRIPT_ROTATE_BYTES and count < TRANSCRIPT_ROTATE_ROWS):
        publish_coverage_proof(compact_root, thread, positions, end, 0, positions.identity, coverage)
        return result
    after = dict(before) if before else {
        'schema': 'conversation_transcript_segments.v1', 'thread_id': thread.thread_id,
        'hot_base': 0, 'segment_count': 0, 'cold_message_count': 0,
        'index': None, 'chain_sha256': hashlib.sha256(b'').hexdigest(),
    }
    index = ImmutableJsonIndex(path.parent, ('archive', thread.thread_id, 'index'))
    with path.open('rb') as handle:
        old_frontier = _transcript_frontier(handle, through)
        handle.seek(0)
        start, lines, length = base, [], 0
        while handle.tell() < cut:
            raw = handle.readline(cut - handle.tell())
            if len(raw) > TRANSCRIPT_MAX_SEGMENT_BYTES:
                raise MessagePageBudgetExceeded('canonical message row exceeds cold segment budget')
            if lines and length + len(raw) > _TRANSCRIPT_SEGMENT_BYTES:
                _save_transcript_segment(path, after, index, start, b''.join(lines))
                start += length
                lines, length = [], 0
            lines.append(raw)
            length += len(raw)
        if lines:
            _save_transcript_segment(path, after, index, start, b''.join(lines))
        handle.seek(cut)
        tail = handle.read()
    after.update({'hot_base': base + cut, 'checkpoint_id': thread.compact_checkpoint_id,
                  'generation': thread.compact_generation, 'boundary_message_id': thread.compacted_through_message_id,
                  'summary_sha256': row['summary_sha256']})
    stage = f'.{path.name}.rotation-{after["segment_count"]}.stage'
    write_bytes_atomic_beneath(path.parent, (stage,), tail)
    old_stat, new_stat = path.stat(), path.with_name(stage).stat()
    with path.with_name(stage).open('rb') as handle:
        end = complete_jsonl_end(handle, handle.seek(0, 2))
        after['hot_frontier'] = _transcript_frontier(handle, end)
    after['rotation_id'] = _transcript_rotation_id(after)
    after['hot_identity'] = [new_stat.st_dev, new_stat.st_ino]
    pending = {'phase': 'prepared', 'before': before, 'after': after,
               'old_frontier': old_frontier,
               'old_identity': [old_stat.st_dev, old_stat.st_ino], 'new_identity': [new_stat.st_dev, new_stat.st_ino]}
    write_text_atomic_beneath(path.parent, (path.with_suffix('.manifest.json').name,), dumps(_manifest_chunk_witness(pending, encode=True), sort_keys=True) + '\n')
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.replace(stage, path.name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)
    write_text_atomic_beneath(path.parent, (path.with_suffix('.manifest.json').name,), dumps(_manifest_chunk_witness(after, encode=True), sort_keys=True) + '\n')
    result['rotated_rows'] = count
    publish_coverage_proof(compact_root, thread, positions, end, cut, (new_stat.st_dev, new_stat.st_ino), coverage)
    return result


# LLM: 安全前缀合同不变：按行序首个阻塞行获胜——任务pin行（无论是否已覆盖）或未覆盖的可选user/assistant行，
#   阻塞行及其后缀留热。首遍按序判pin并止于首个pin行；其前可选行的覆盖只做一次批量求交（共享前缀查索引、
#   同一SQLite作用域），不逐行根到叶；行体只留轻量字段。
# 函数用途: 返回冷转前缀内的消息行数与安全截断点，并在result中如实记录首个阻塞行。
def _first_rotation_blocker(storage, thread, path, cut, coverage, result):
    from bisect import bisect_left

    from ..io.sqlite_scope import sqlite_connection_reuse
    from .models import is_audit_background_transcript_entry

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
    return bisect_left(entry_offsets, cut), cut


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


# LLM: 原字节先耐久保存，再更新不可变地址根；首ID/首幂等键不能被后来相同身份覆盖，display也保存原样。
# 函数用途: 保存单个完整冷段及精确来源/幂等索引，不发布消息清单。
def _save_transcript_segment(path, manifest, index, start, raw):
    from ..common.nofollow_fs import write_bytes_atomic_beneath

    sequence = manifest['segment_count'] + 1
    thread_id = manifest['thread_id']
    write_bytes_atomic_beneath(path.parent, ('archive', thread_id, f'seg-{sequence:020d}.jsonl'), raw)
    offset, additions = start, []
    import io

    for line in io.BytesIO(raw):
        entry = _message_from_line(line, thread_id, skip_blank=True)
        manifest['chain_sha256'] = hashlib.sha256(bytes.fromhex(manifest['chain_sha256']) + line).hexdigest()
        if entry is not None:
            manifest['cold_message_count'] += 1
            address = {'offset': offset, 'length': len(line), 'sha256': hashlib.sha256(line).hexdigest()}
            additions.append((f'id:{entry.message_id}', address))
            dedupe = str(entry.metadata.get('dedupe_key') or '').strip()
            if dedupe and not is_display_checkpoint(entry):
                additions.append((f'dedupe:{dedupe}', address))
        offset += len(line)
    # 整段一次并入：与逐键“缺才写”同一根，已有身份保留首地址，不为每行复制索引路径。
    root = index.put_absent(manifest['index'], additions)
    descriptor = {'start': start, 'end': start + len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    manifest['index'] = index.put(root, f'segment:{sequence}', descriptor)
    manifest['segment_count'] = sequence
