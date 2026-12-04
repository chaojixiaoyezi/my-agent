"""工具索引的有界只读投影。原 JSONL 及其当前 FD 仍是事实源。"""
from __future__ import annotations

import bisect
import hashlib
import io
import json
import logging
import os
import re
import sys
import threading
import time
from array import array
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from weakref import ReferenceType, ref

# 产物文件启用偏移索引的大小门槛，较小文件可直接读取。
ARTIFACT_OFFSET_MIN_BYTES = 16 * 1024 * 1024
# 允许构建产物偏移索引的来源文件最大字节数。
ARTIFACT_OFFSET_MAX_SOURCE_BYTES = 512 * 1024 * 1024
# 索引可接受的单行产物记录最大字节数。
ARTIFACT_OFFSET_MAX_LINE_BYTES = 1024 * 1024
# 构建产物偏移索引每次分块读取的最大字节数。
ARTIFACT_OFFSET_SCAN_CHUNK_BYTES = 256 * 1024
# 单张产物偏移索引表可消耗的缓存字节预算。
ARTIFACT_OFFSET_MAX_TABLE_BYTES = 96 * 1024 * 1024
# 产物偏移索引缓存可保留的表及构建预留字节总预算。
ARTIFACT_OFFSET_MAX_CACHE_BYTES = 128 * 1024 * 1024
# 每 worker 的工作集额度包括预发布表的数组预留和单桶排序临时对象。
ARTIFACT_OFFSET_BUILD_RESERVATION_BYTES = 120 * 1024 * 1024
# 构建单张产物索引时内部数组允许分配的字节上限。
_ARTIFACT_OFFSET_BUILD_ARRAY_BYTES = 112 * 1024 * 1024
# 可留在产物索引缓存表或拒绝记录表中的条目数量上限。
ARTIFACT_OFFSET_MAX_ENTRIES = 8
# 正在被索引构建或消费者持有的产物表代次上限。
ARTIFACT_OFFSET_MAX_LIVE_GENERATIONS = 32
# 构建产物偏移索引的后台工作线程数。
ARTIFACT_OFFSET_BUILD_WORKERS = 2
ARTIFACT_OFFSET_MAX_GLOBAL_BYTES = (
    ARTIFACT_OFFSET_MAX_CACHE_BYTES
    + ARTIFACT_OFFSET_BUILD_WORKERS * ARTIFACT_OFFSET_BUILD_RESERVATION_BYTES
)
# 可同时排队或进行中的产物偏移索引构建数上限。
ARTIFACT_OFFSET_BUILD_QUEUE = 8
# 一次产物查询允许核对的候选来源行数。
ARTIFACT_OFFSET_MAX_CANDIDATES = 512
# 一次产物查找可以读取的最大候选数据字节数。
ARTIFACT_OFFSET_MAX_LOOKUP_BYTES = 8 * 1024 * 1024
# 产物追加见证记录可包含的代次衔接条数上限。
ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT = 32
# 产物追加后允许直接扫描而无须等待重建的尾段最大字节数。
ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES = 256 * 1024
# 冷态追踪产物增量追加代次时可保留的关联条数上限。
_ARTIFACT_OFFSET_MAX_COLD_APPEND_LINKS = 4096
_ARTIFACT_OFFSET_UINT32_MAX = (1 << 32) - 1
# 验证产物追加链时最多读取的代次见证文件字节数。
ARTIFACT_OFFSET_APPEND_WITNESS_BYTES = 16 * 1024
ARTIFACT_OFFSET_APPEND_WITNESS_FILE = ".index-append-generation.json"
# 一张产物偏移索引表用于引用哈希查询的分桶数量。
_BUCKET_COUNT = 256
# 从产物引用摘要截取分桶内匹配键的位掩码。
_BUCKET_HASH_MASK = 0xFFFF
# 产物引用分块内可暂存的未封存引用条目数。
_REFERENCE_CHUNK_ITEMS = 65_536
# 索引容量账本为单个产物行偏移与长度估算的字节数。
_ROW_PAYLOAD_BYTES = 8
# 索引容量账本为单条产物引用估算的字节数。
_REFERENCE_PAYLOAD_BYTES = 6
_DIGEST_SIZE = hashlib.sha256().digest_size
_LOGGER = logging.getLogger(__name__)
_RAW_NEWLINE = re.compile(rb"\r\n|\r|\n")


class _Unindexable(Exception):
    pass


class _LookupBudgetExceeded(Exception):
    pass


def _raw_index_rows(handle, end: int):
    """保留通用换行的原字节，以有界尾部和游标同时计算真实读取范围。"""
    consumed = 0
    offset = 0
    pending = b""
    while consumed < end:
        block = handle.read(min(ARTIFACT_OFFSET_SCAN_CHUNK_BYTES, end - consumed))
        if not block:
            raise _Unindexable("short source read")
        consumed += len(block)
        data = pending + block
        limit = len(data) - int(consumed < end and data.endswith(b"\r"))
        start = 0
        for match in _RAW_NEWLINE.finditer(data, 0, limit):
            finish = match.end()
            if finish - start > ARTIFACT_OFFSET_MAX_LINE_BYTES:
                raise _Unindexable("index row exceeds projection byte budget")
            yield offset + start, data[start:finish]
            start = finish
        pending = data[start:]
        offset += start
        if len(pending) > ARTIFACT_OFFSET_MAX_LINE_BYTES:
            raise _Unindexable("index row exceeds projection byte budget")
    if pending:
        yield offset, pending


def _ref_hash(value: str) -> int:
    return int.from_bytes(hashlib.blake2b(value.encode("utf-8", "surrogatepass"), digest_size=4).digest(), "big")


def index_generation(info) -> tuple[int, int, int, int, int]:
    # ctime 使恢复 mtime 的原地写入和仅增长长短的修改均失去旧代次。
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class _ReferenceChunk:
    hashes: array
    numbers: array

    def copy(self) -> _ReferenceChunk:
        return _ReferenceChunk(array("H", self.hashes), array("I", self.numbers))


@dataclass
class _ReferenceBucket:
    # 每个桶保留多个按摘要排序的紧凑块。同一 run 可以有百万条，排序只装一个块。
    chunks: list[_ReferenceChunk] = field(default_factory=list)
    pending: array | None = None

    def add(self, digest: int, number: int) -> None:
        if self.pending is None:
            self.pending = array("Q")
        self.pending.append((digest << 32) | number)
        if len(self.pending) >= _REFERENCE_CHUNK_ITEMS:
            self.seal()

    def seal(self) -> None:
        if not self.pending:
            return
        items = sorted(self.pending)
        self.pending = None
        self.chunks.append(_ReferenceChunk(
            array("H", (item >> 32 for item in items)),
            array("I", (item & 0xFFFFFFFF for item in items)),
        ))

    def copy(self) -> _ReferenceBucket:
        return _ReferenceBucket([chunk.copy() for chunk in self.chunks])

    def contains(self, needle: int) -> bool:
        for chunk in self.chunks:
            position = bisect.bisect_left(chunk.hashes, needle)
            if position < len(chunk.hashes) and chunk.hashes[position] == needle:
                return True
        return False

    def matching_numbers(self, needle: int, first_row: int) -> set[int]:
        numbers: set[int] = set()
        for chunk in self.chunks:
            start = bisect.bisect_left(chunk.hashes, needle)
            end = bisect.bisect_right(chunk.hashes, needle)
            if first_row:
                start = bisect.bisect_left(chunk.numbers, first_row, start, end)
            if len(numbers) + end - start > ARTIFACT_OFFSET_MAX_CANDIDATES:
                raise _LookupBudgetExceeded
            numbers.update(chunk.numbers[start:end])
        return numbers

    def allocated_bytes(self) -> int:
        return (sum(map(sys.getsizeof, (self, self.chunks, self.pending)))
                + sum(sum(map(sys.getsizeof, (chunk, chunk.hashes, chunk.numbers))) for chunk in self.chunks))


@dataclass
class _OffsetTable:
    generation: tuple[int, int, int, int, int]
    rows: array = field(default_factory=lambda: array("I"))
    lengths: array = field(default_factory=lambda: array("I"))
    digests: bytearray = field(default_factory=bytearray)
    buckets: list[_ReferenceBucket] = field(default_factory=lambda: [_ReferenceBucket() for _ in range(_BUCKET_COUNT)])
    cost: int = 0
    aligned_end: bool = True

    def allocated_bytes(self) -> int:
        return (sum(map(sys.getsizeof, (self, self.rows, self.lengths, self.digests, self.buckets)))
                + sum(bucket.allocated_bytes() for bucket in self.buckets))


def append_links(open_witness, before, after, *, deadline=None, wait_for_publish=True):
    """只接受从精确起始代次到目标代次的连续宿主见证。"""
    if before == after:
        return ()
    if open_witness is None or before[:2] != after[:2] or before[2] >= after[2]:
        return None
    # JSONL 先追加，见证再原子替换。若认证 FD 先观察到追加，只等有限的本地发表窗口。
    delays = (0.0, 0.0005, 0.001, 0.002, 0.004, 0.008) if wait_for_publish else (0.0,)
    for delay in delays:
        if deadline is not None and time.monotonic() + delay >= deadline:
            return None
        if delay:
            time.sleep(delay)
        try:
            with open_witness() as witness:
                links = read_append_witness(witness)
        except FileNotFoundError:
            links = []
        except OSError:
            return None
        selected = []
        cursor = before
        for link in links:
            if link[0] == cursor:
                selected.append(link)
                cursor = link[1]
                if cursor == after:
                    return tuple(selected)
        if links and (links[-1][1][:2] != after[:2] or links[-1][1][2] >= after[2]):
            return None
    return None


class _ColdRead:
    """冷扫每隔固定字节获取见证，避免增长期间滚动见证覆盖起始代次。"""

    def __init__(self, handle, version, open_witness):
        self.handle = handle
        self.version = version
        self.open_witness = open_witness
        self.links = []
        self.remaining = ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
        self.start_size = version[2]

    def read(self, size):
        raw = self.handle.read(size)
        self.remaining -= len(raw)
        if self.remaining <= 0:
            self.checkpoint()
            self.remaining = ARTIFACT_OFFSET_SCAN_CHUNK_BYTES
        return raw

    def checkpoint(self):
        current = index_generation(os.fstat(self.handle.fileno()))
        links = append_links(self.open_witness, self.version, current)
        if links is not None:
            if (len(self.links) + len(links) > _ARTIFACT_OFFSET_MAX_COLD_APPEND_LINKS
                    or current[2] - self.start_size > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES):
                raise _Unindexable("cold projection append catch-up budget exceeded")
            self.links.extend(links)
            self.version = current
        return current == self.version



class ArtifactOffsetIndexes:
    def __init__(self, fields: tuple[str, ...], decode: Callable[[str], Any], *,
                 scope_fields: tuple[str, ...] = ()) -> None:
        self.fields = fields
        self.scope_fields = scope_fields
        self.decode = decode
        self._lock = threading.Lock()
        # 发布后从不修改这个字典。读者借用不可变表，不争用发布锁。
        self._tables: dict[tuple, _OffsetTable] = {}
        self._live_tables: dict[int, tuple[ReferenceType[_OffsetTable], int]] = {}
        self._building: set[tuple] = set()
        self._rejected: OrderedDict[tuple, tuple[tuple, str]] = OrderedDict()
        self._bytes = 0
        self._building_bytes = 0
        self._pool = ThreadPoolExecutor(max_workers=ARTIFACT_OFFSET_BUILD_WORKERS,
                                        thread_name_prefix="artifact-offset-index")

    def lookup(self, key: tuple, handle, literal_ref: str, open_again: Callable[[], Any],
               open_witness: Callable[[], Any] | None = None, *, offset: int = 0,
               source_stat: os.stat_result | None = None,
               incomplete: list[bool] | None = None):
        # 调用方提供的观察须来自本 FD；结束时仍独立核验完整代次。
        version = index_generation(source_stat if source_stat is not None else os.fstat(handle.fileno()))
        table = self._tables.get(key)
        if table is None:
            self._schedule(key, version, open_again, open_witness)
            return None
        links = ()
        if table.generation != version:
            links = (append_links(open_witness, table.generation, version)
                     if table.aligned_end and version[2] - table.generation[2]
                     <= ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES else None)
            if links is None or len(links) >= ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT // 2:
                self._schedule(key, version, open_again, open_witness)
            if links is None:
                return None
        try:
            rows = self._read_hits(table, handle, literal_ref, offset)
            if links:
                for start, raw in self._verified_suffix(handle, links):
                    if start >= offset:
                        row = self.decode(raw.decode("utf-8").removesuffix("\n").removesuffix("\r"))
                        if isinstance(row, dict) and literal_ref in self._references(row):
                            rows.append(row)
                            if len(rows) > ARTIFACT_OFFSET_MAX_CANDIDATES:
                                raise _LookupBudgetExceeded
            current = index_generation(os.fstat(handle.fileno()))
            # 读取可在线性化点 version 返回，后续增长必须为已见证追加。
            if current != version and (
                not table.aligned_end or append_links(open_witness, version, current) is None
            ):
                return None
        except _LookupBudgetExceeded:
            if incomplete is not None:
                incomplete.append(True)
            return None
        except _Unindexable:
            # 错误代次不能当成缺失；同一个已认证 FD 的旧读取合同由调用方继续。
            with self._lock:
                if self._tables.get(key) is table:
                    self._discard_table_locked(key)
            self._schedule(key, version, open_again, open_witness)
            return None
        return tuple(rows), ({literal_ref: rows} if rows else {})

    def might_contain(self, key: tuple, literal_ref: str) -> bool | None:
        """只预测查找顺序，调用者必须用当前认证 FD 核实结果。"""
        table = self._tables.get(key)
        if table is None:
            return None
        digest = _ref_hash(literal_ref)
        return table.buckets[digest >> 24].contains(digest & _BUCKET_HASH_MASK)

    def has_generation(self, key: tuple, source_stat: os.stat_result) -> bool:
        table = self._tables.get(key)
        return table is not None and table.generation == index_generation(source_stat)

    def unavailable_reason(self, key: tuple, source_stat: os.stat_result) -> tuple[str, str]:
        version = index_generation(source_stat)
        with self._lock:
            rejected, reason = self._rejected.get(key, (None, ""))
            if rejected == version:
                return "unindexable", reason
            if key in self._building:
                return "initializing", "background projection in progress"
            current = self._tables.get(key)
            if current is not None and current.generation == version:
                return "initializing", "published projection was not verified during this lookup"
            if len(self._building) >= ARTIFACT_OFFSET_BUILD_QUEUE:
                return "saturated", "background projection queue reached its limit"
        return "initializing", "current index generation has not been published"

    def verified_append_rows(self, handle, source_stat, literal_ref, open_witness, *, deadline=None) -> tuple[dict, ...]:
        if open_witness is None:
            return ()
        version = index_generation(source_stat)
        try:
            with open_witness() as witness:
                links = read_append_witness(witness)
            suffix = []
            cursor = version
            for before, after, digest in reversed(links):
                if (after != cursor or version[2] - before[2] + bool(before[2])
                        > ARTIFACT_OFFSET_MAX_DIRECT_TAIL_BYTES):
                    break
                suffix.append((before, after, digest))
                cursor = before
            if not suffix:
                return ()
            if cursor[2]:
                handle.seek(cursor[2] - 1)
                if handle.read(1) != b"\n":
                    return ()
            else:
                handle.seek(0)
            selected = []
            for before, after, digest in reversed(suffix):
                if deadline is not None and time.monotonic() >= deadline:
                    return ()
                raw = handle.read(after[2] - before[2])
                if not raw.endswith(b"\n") or hashlib.sha256(raw).hexdigest() != digest:
                    return ()
                for line in raw.split(b"\n")[:-1]:
                    row = self.decode(line.decode("utf-8").removesuffix("\r"))
                    if isinstance(row, dict) and literal_ref in self._references(row):
                        selected.append(row)
            if append_links(open_witness, version, index_generation(os.fstat(handle.fileno())),
                            deadline=deadline) is None:
                return ()
            return tuple(selected)
        except (OSError, ValueError, RecursionError):
            return ()

    def _discard_table_locked(self, key: tuple) -> None:
        self._tables = {item: entry for item, entry in self._tables.items() if item != key}
        self._reap_tables_locked()

    def _reap_tables_locked(self) -> None:
        # 已逐出的代次仍由活跃读者强引用，额度在最后一个读者离开后才释放。
        for identity, (reference, cost) in tuple(self._live_tables.items()):
            if reference() is None:
                del self._live_tables[identity]
                self._bytes -= cost

    def _schedule(self, key: tuple, version: tuple, open_again: Callable[[], Any],
                  open_witness: Callable[[], Any] | None) -> None:
        with self._lock:
            current = self._tables.get(key)
            if (key in self._building or len(self._building) >= ARTIFACT_OFFSET_BUILD_QUEUE
                    or self._rejected.get(key, (None, ""))[0] == version
                    or (current is not None and current.generation == version)):
                return
            self._building.add(key)
        try:
            self._pool.submit(self._build, key, version, open_again, open_witness)
        except RuntimeError:
            with self._lock:
                self._building.discard(key)

    def _build(self, key: tuple, version: tuple, open_again: Callable[[], Any],
               open_witness: Callable[[], Any] | None) -> None:
        previous = None
        reserved = False
        try:
            with self._lock:
                self._reap_tables_locked()
                proposed = self._building_bytes + ARTIFACT_OFFSET_BUILD_RESERVATION_BYTES
                if self._bytes + proposed > ARTIFACT_OFFSET_MAX_GLOBAL_BYTES:
                    return
                self._building_bytes = proposed
                reserved = True
                previous = self._tables.get(key)
            with open_again() as handle:
                version = index_generation(os.fstat(handle.fileno()))
                table = self._append_projection(handle, version, previous, open_witness)
                certified = version
                if table is None:
                    source = _ColdRead(handle, version, open_witness)
                    table = self._scan(source, version)
                    if not source.checkpoint() or (source.links and not table.aligned_end):
                        return
                    self._extend_table(table, handle, source.links)
                    certified = source.version
            table.cost = table.allocated_bytes()
            if table.cost > ARTIFACT_OFFSET_MAX_TABLE_BYTES:
                raise _Unindexable("allocated projection exceeds per-table byte budget")
            previous = None
            with open_again() as current:
                actual = index_generation(os.fstat(current.fileno()))
                if (not table.aligned_end and actual != certified
                        or append_links(open_witness, certified, actual) is None):
                    return
            with self._lock:
                self._discard_table_locked(key)
                while (len(self._tables) >= ARTIFACT_OFFSET_MAX_ENTRIES
                       or len(self._live_tables) >= ARTIFACT_OFFSET_MAX_LIVE_GENERATIONS
                       or self._bytes + table.cost > ARTIFACT_OFFSET_MAX_CACHE_BYTES):
                    victim = next(iter(self._tables), None)
                    if victim is None:
                        return
                    self._discard_table_locked(victim)
                self._live_tables[id(table)] = (ref(table), table.cost)
                self._bytes += table.cost
                self._tables = {**self._tables, key: table}
                self._rejected.pop(key, None)
        except (_Unindexable, ValueError, RecursionError) as exc:
            reason = str(exc) if isinstance(exc, _Unindexable) else type(exc).__name__
            with self._lock:
                self._rejected[key] = (version, reason)
                self._rejected.move_to_end(key)
                while len(self._rejected) > ARTIFACT_OFFSET_MAX_ENTRIES:
                    self._rejected.popitem(last=False)
            _LOGGER.debug("Artifact projection unavailable: %s", reason)
        except OSError as exc:
            _LOGGER.debug("artifact index projection read failed: %s", type(exc).__name__)
        finally:
            with self._lock:
                if reserved:
                    self._building_bytes -= ARTIFACT_OFFSET_BUILD_RESERVATION_BYTES
                self._building.discard(key)

    def _append_projection(self, handle, version, table, open_witness) -> _OffsetTable | None:
        if (table is None or open_witness is None or not table.aligned_end
                or version[2] > ARTIFACT_OFFSET_MAX_SOURCE_BYTES
                or table.generation[:2] != version[:2] or table.generation[2] >= version[2]):
            return None
        links = append_links(open_witness, table.generation, version)
        if not links or version[2] - table.generation[2] > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES:
            return None
        projected = _OffsetTable(
            table.generation, array("I", table.rows), array("I", table.lengths), bytearray(table.digests),
            [bucket.copy() for bucket in table.buckets], table.cost,
        )
        self._extend_table(projected, handle, links)
        return projected

    @staticmethod
    def _verified_suffix(handle, links):
        if not links:
            return
        handle.seek(links[0][0][2])
        for before, after, digest in links:
            size = after[2] - before[2]
            if not 0 < size <= ARTIFACT_OFFSET_MAX_LINE_BYTES:
                raise _Unindexable("append row exceeds projection byte budget")
            raw = handle.read(size)
            if not raw.endswith(b"\n") or hashlib.sha256(raw).hexdigest() != digest:
                raise _Unindexable("append row digest or boundary mismatch")
            for offset, line in _raw_index_rows(io.BytesIO(raw), size):
                yield before[2] + offset, line

    def _extend_table(self, table, handle, links) -> None:
        if not links:
            return
        # 尾增量成桶后再排序，避免每条 append 在旧排序块内搬移历史数据。
        next_measurement = links[0][0][2] + 512 * 1024
        for offset, raw in self._verified_suffix(handle, links):
            self._index_line(table, raw, offset)
            if offset >= next_measurement:
                if table.allocated_bytes() > _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES:
                    raise _Unindexable("append construction array budget exceeded")
                next_measurement = offset + 512 * 1024
        for bucket in table.buckets:
            bucket.seal()
        table.generation = links[-1][1]

    def _scan(self, handle, version: tuple) -> _OffsetTable:
        end = version[2]
        if end > ARTIFACT_OFFSET_MAX_SOURCE_BYTES:
            raise _Unindexable("source size exceeds projection budget")
        table = _OffsetTable(version)
        next_measurement = 4 * 1024 * 1024
        for offset, raw in _raw_index_rows(handle, end):
            self._index_line(table, raw, offset)
            table.aligned_end = raw.endswith(b"\n")
            cursor = offset + len(raw)
            if cursor >= next_measurement:
                if table.allocated_bytes() > _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES:
                    raise _Unindexable("projection construction array budget exceeded")
                next_measurement = cursor + 4 * 1024 * 1024
        if table.allocated_bytes() > _ARTIFACT_OFFSET_BUILD_ARRAY_BYTES:
            raise _Unindexable("projection construction array budget exceeded")
        for bucket in table.buckets:
            bucket.seal()
        return table

    def _index_line(self, table: _OffsetTable, raw: bytes, offset: int) -> None:
        body = raw.removesuffix(b"\n").removesuffix(b"\r")
        row = self.decode(body.decode("utf-8"))
        if not isinstance(row, dict):
            return
        refs = self._references(row)
        if not refs:
            return
        table.cost += _ROW_PAYLOAD_BYTES + _DIGEST_SIZE + _REFERENCE_PAYLOAD_BYTES * len(refs)
        if table.cost > ARTIFACT_OFFSET_MAX_TABLE_BYTES:
            raise _Unindexable("projection byte budget exceeded")
        number = len(table.rows)
        if not 0 <= offset < offset + len(raw) <= min(ARTIFACT_OFFSET_MAX_SOURCE_BYTES, _ARTIFACT_OFFSET_UINT32_MAX):
            raise _Unindexable("index row exceeds projection offset range")
        table.rows.append(offset)
        table.lengths.append(len(raw))
        table.digests.extend(hashlib.sha256(raw).digest())
        for ref in refs:
            digest = _ref_hash(ref)
            table.buckets[digest >> 24].add(digest & _BUCKET_HASH_MASK, number)

    def _references(self, row: dict) -> set[str]:
        return ({str(row.get(name) or "") for name in self.fields}
                | {str(row.get(name) or "").strip() for name in self.scope_fields}) - {""}

    def _read_hits(self, table: _OffsetTable, handle, literal_ref: str, floor: int) -> list[dict]:
        digest = _ref_hash(literal_ref)
        bucket = table.buckets[digest >> 24]
        first_row = bisect.bisect_left(table.rows, floor) if floor else 0
        numbers = sorted(bucket.matching_numbers(digest & _BUCKET_HASH_MASK, first_row))
        if sum(table.lengths[number] for number in numbers) > ARTIFACT_OFFSET_MAX_LOOKUP_BYTES:
            raise _LookupBudgetExceeded
        rows = []
        # 同一个候选可能登记多个同摘要字段。按行号去重保留原 JSONL 顺序。
        for number in numbers:
            handle.seek(table.rows[number])
            raw = handle.read(table.lengths[number])
            offset = number * _DIGEST_SIZE
            if hashlib.sha256(raw).digest() != table.digests[offset:offset + _DIGEST_SIZE]:
                raise _Unindexable("index row digest mismatch")
            row = self.decode(raw.decode("utf-8").removesuffix("\n").removesuffix("\r"))
            if isinstance(row, dict) and literal_ref in self._references(row):
                rows.append(row)
        return rows

    def ready(self, key: tuple) -> bool:
        with self._lock:
            return key in self._tables and key not in self._building


def read_append_witness(handle) -> list[tuple[tuple, tuple, str]]:
    raw = handle.read(ARTIFACT_OFFSET_APPEND_WITNESS_BYTES + 1)
    if len(raw) > ARTIFACT_OFFSET_APPEND_WITNESS_BYTES:
        return []
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        return []
    if not isinstance(document, list) or len(document) > ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT:
        return []
    links = []
    for link in document:
        if not isinstance(link, list) or len(link) != 3:
            return []
        before, after, digest = link
        if (not all(isinstance(version, list) and len(version) == 5
                    and all(type(value) is int for value in version) for version in (before, after))
                or before[:2] != after[:2] or not 0 <= before[2] < after[2]
                or not isinstance(digest, str) or len(digest) != 64):
            return []
        links.append((tuple(before), tuple(after), digest))
    return links


def tolerant_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None
