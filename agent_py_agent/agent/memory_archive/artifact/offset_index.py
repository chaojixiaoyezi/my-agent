# LLM: 1.7 read_artifact 字节偏移索引。60-TUI 实测超过 16MiB 驻留上限的工具输出索引每次读取都整文件预筛/解码（400MB 级），
#   读取 p99 以秒计。这里为每个大索引文件维护紧凑表：行号 -> 行起始偏移（array Q），以及按摘要高 8 位分 256 桶、
#   桶内有序的打包项 (32 位引用摘要 << 32 | 行号)（array Q）；400MB/98 万行约 50MB，构建时只有单桶排序的瞬时开销：
#   - 只在后台单飞全量构建；构建完成前查询返回 None，调用方沿原整读路径（结果与语义不变）。
#   - 追加只从尾部增量解析新行；文件被替换（inode 变）、截断（变短）、同长改写（mtime 变而长度未增）一律丢弃并后台重建。
#   - 已封存段（固定大小）各存 SHA-256：命中行所在段每次读取都核摘要，另按轮转每次多核一个封存段，篡改即丢弃重建。
#   - 摘要碰撞由读出整行后逐字段精确比对过滤；行解码沿原宽容策略（坏行跳过），资源类解码错误让该文件退回原路径。
#   - 只认 LF 行界；出现裸 CR 的非规范文件不建索引（原通用换行合同只在原路径里保留）。
# 模块用途: 为大工具输出索引提供有界内存、可验证的按引用定位。
from __future__ import annotations

import bisect
import hashlib
import json
import logging
import os
import threading
from array import array
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# 封存段大小字节数：命中核验每次最多读这么大的段。
ARTIFACT_OFFSET_SEGMENT_BYTES = 4 * 1024 * 1024
# 同步尾部增量最多解析的新字节数；更大的增长交给后台重建，读取沿原路径。
ARTIFACT_OFFSET_TAIL_MAX_BYTES = 8 * 1024 * 1024
# 进程内最多同时保留的大索引文件偏移表个数。
ARTIFACT_OFFSET_MAX_ENTRIES = 8
# 尾部增量登记累计超过这么多条就并入有序数组。
ARTIFACT_OFFSET_TAIL_MERGE_ENTRIES = 50_000
_LOGGER = logging.getLogger(__name__)


class _Unindexable(Exception):
    pass


# 打包项按 32 位摘要的高 8 位分桶的桶数。
_BUCKET_COUNT = 256
# 打包项低 32 位存行号；单文件最多能登记的行号上限（也是取行号的掩码）。
_ROW_NUMBER_MAX_ROWS = 0xFFFFFFFF


# 函数用途: 计算字面引用的 32 位摘要（碰撞由读出整行后精确比对过滤）。
def _ref_hash(value: str) -> int:
    return int.from_bytes(hashlib.blake2b(value.encode("utf-8", "surrogatepass"), digest_size=4).digest(), "big")


# 函数用途: 新建空的分桶数组。
def _empty_buckets() -> list[array]:
    return [array("Q") for _ in range(_BUCKET_COUNT)]


@dataclass
class _OffsetTable:
    identity: tuple[int, int]
    size: int
    mtime_ns: int
    rows: array = field(default_factory=lambda: array("Q"))
    buckets: list[array] = field(default_factory=_empty_buckets)
    pending: array = field(default_factory=lambda: array("Q"))
    segments: list[bytes] = field(default_factory=list)
    partial_digest: bytes = b""
    verify_cursor: int = 0


# 类用途: 管理多个大索引文件的偏移表（LRU 有界），提供查询、增量与后台重建。
class ArtifactOffsetIndexes:
    def __init__(self, fields: tuple[str, ...], decode: Callable[[str], Any]) -> None:
        self.fields = fields
        self.decode = decode
        self._lock = threading.Lock()
        self._tables: OrderedDict[tuple, _OffsetTable] = OrderedDict()
        self._building: set[tuple] = set()
        self._unindexable: dict[tuple, tuple] = {}

    # LLM: handle 是调用方已安全打开的同一 FD；open_again 只给后台重建用，按同一认证根重新安全打开。
    #   返回 (行元组, {ref: 行列表}) 或 None（表未就绪/已失效，调用方走原路径）。
    # 函数用途: 按字面引用查找候选行。
    def lookup(self, key: tuple, handle, literal_ref: str, open_again: Callable[[], Any]):
        info = os.fstat(handle.fileno())
        identity = (info.st_dev, info.st_ino)
        with self._lock:
            if self._unindexable.get(key) == (identity, info.st_size, info.st_mtime_ns):
                return None
            table = self._tables.get(key)
            if table is not None:
                self._tables.move_to_end(key)
        if table is None or table.identity != identity or info.st_size < table.size or (
                info.st_size == table.size and info.st_mtime_ns != table.mtime_ns):
            self._drop(key)
            self._schedule_build(key, open_again)
            return None
        try:
            with self._lock:
                if info.st_size > table.size:
                    if info.st_size - table.size > ARTIFACT_OFFSET_TAIL_MAX_BYTES:
                        raise _Unindexable("tail too large")
                    self._extend(table, handle, info.st_size)
                table.mtime_ns = info.st_mtime_ns
                rows = self._read_hits(table, handle, literal_ref)
                self._verify_next_segment(table, handle)
        except (_Unindexable, OSError, ValueError, RecursionError) as exc:
            _LOGGER.debug("artifact offset index invalidated error=%s", type(exc).__name__)
            self._drop(key)
            self._schedule_build(key, open_again)
            return None
        return tuple(rows), ({literal_ref: list(rows)} if rows else {})

    # 函数用途: 丢弃一个文件的偏移表。
    def _drop(self, key: tuple) -> None:
        with self._lock:
            self._tables.pop(key, None)

    # 函数用途: 单飞启动后台全量构建。
    def _schedule_build(self, key: tuple, open_again: Callable[[], Any]) -> None:
        with self._lock:
            if key in self._building:
                return
            self._building.add(key)
        thread = threading.Thread(target=self._build, args=(key, open_again), name="artifact-offset-index", daemon=True)
        thread.start()

    # 函数用途: 后台全量构建一个文件的偏移表并发布。
    def _build(self, key: tuple, open_again: Callable[[], Any]) -> None:
        try:
            with open_again() as handle:
                info = os.fstat(handle.fileno())
                table = _OffsetTable((info.st_dev, info.st_ino), 0, info.st_mtime_ns)
                try:
                    self._extend(table, handle, info.st_size, sort=True)
                except (_Unindexable, ValueError, RecursionError):
                    with self._lock:
                        self._unindexable[key] = ((info.st_dev, info.st_ino), info.st_size, info.st_mtime_ns)
                    return
                after = os.fstat(handle.fileno())
                if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
                        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns):
                    return
            with self._lock:
                self._tables[key] = table
                self._tables.move_to_end(key)
                while len(self._tables) > ARTIFACT_OFFSET_MAX_ENTRIES:
                    self._tables.popitem(last=False)
        except OSError as exc:
            _LOGGER.debug("artifact offset index build failed error=%s", type(exc).__name__)
        finally:
            with self._lock:
                self._building.discard(key)

    # LLM: 从 table.size 读到 end：只处理以 LF 结尾的完整行；未完成的末行留到下次。全量构建结束时把尾部字典并入有序数组。
    # 函数用途: 增量解析新行并更新偏移与段摘要。
    def _extend(self, table: _OffsetTable, handle, end: int, *, sort: bool = False) -> None:
        start = table.size
        if start:
            # 追加前先核验末尾部分段未被改写，避免把改写吸收进新的部分段摘要。
            sealed_end = len(table.segments) * ARTIFACT_OFFSET_SEGMENT_BYTES
            if hashlib.sha256(_read_range(handle, sealed_end, start - sealed_end)).digest() != table.partial_digest:
                raise _Unindexable("partial segment digest mismatch")
        handle.seek(start)
        position, carry = start, b""
        while position < end:
            chunk = handle.read(min(1024 * 1024, end - position))
            if not chunk:
                break
            position += len(chunk)
            data = carry + chunk
            line_start = start
            cut = data.rfind(b"\n")
            if cut < 0:
                carry = data
                continue
            complete, carry = data[:cut + 1], data[cut + 1:]
            for raw in complete.split(b"\n")[:-1]:
                self._index_line(table, raw, line_start)
                line_start += len(raw) + 1
            start = line_start
        covered = start
        self._seal(table, handle, covered)
        table.size = covered
        if sort or len(table.pending) > ARTIFACT_OFFSET_TAIL_MERGE_ENTRIES:
            touched = set(range(_BUCKET_COUNT)) if sort else {item >> 56 for item in table.pending}
            for item in table.pending:
                table.buckets[item >> 56].append(item)
            table.pending = array("Q")
            for index in touched:
                table.buckets[index] = array("Q", sorted(table.buckets[index]))

    # 函数用途: 解析一行并登记其各字面字段的偏移。
    def _index_line(self, table: _OffsetTable, raw: bytes, offset: int) -> None:
        body = raw[:-1] if raw.endswith(b"\r") else raw
        if b"\r" in body:
            raise _Unindexable("bare CR")
        text = body.decode("utf-8")  # 与原读取器同为严格 UTF-8；失败让该文件退回原路径
        if not text.strip():
            return
        row = self.decode(text)
        if not isinstance(row, dict):
            return
        number = len(table.rows)
        if number > _ROW_NUMBER_MAX_ROWS:
            raise _Unindexable("too many rows")
        table.rows.append(offset)
        for value in {str(row.get(name, "") or "") for name in self.fields} - {""}:
            table.pending.append((_ref_hash(value) << 32) | number)

    # LLM: 封存 [已封存末尾, covered) 中满整段的部分，余下不足一段的部分只记摘要（每次增量重算，≤ 一段）。
    # 函数用途: 更新段摘要。
    def _seal(self, table: _OffsetTable, handle, covered: int) -> None:
        sealed_end = len(table.segments) * ARTIFACT_OFFSET_SEGMENT_BYTES
        while sealed_end + ARTIFACT_OFFSET_SEGMENT_BYTES <= covered:
            table.segments.append(hashlib.sha256(_read_range(handle, sealed_end, ARTIFACT_OFFSET_SEGMENT_BYTES)).digest())
            sealed_end += ARTIFACT_OFFSET_SEGMENT_BYTES
        table.partial_digest = hashlib.sha256(_read_range(handle, sealed_end, covered - sealed_end)).digest()

    # 函数用途: 读出命中行（核验所在段摘要）并精确过滤碰撞。
    def _read_hits(self, table: _OffsetTable, handle, literal_ref: str) -> list[dict]:
        digest = _ref_hash(literal_ref)
        bucket = table.buckets[digest >> 24]
        low, high = digest << 32, (digest << 32) | _ROW_NUMBER_MAX_ROWS
        left, right = bisect.bisect_left(bucket, low), bisect.bisect_right(bucket, high)
        numbers = {item & _ROW_NUMBER_MAX_ROWS for item in bucket[left:right]}
        numbers.update(item & _ROW_NUMBER_MAX_ROWS for item in table.pending if low <= item <= high)
        offsets = sorted(table.rows[number] for number in numbers)
        verified: set[int] = set()
        rows = []
        for offset in offsets:
            raw = self._verified_line(table, handle, offset, verified)
            row = self.decode(raw.decode("utf-8").removesuffix("\r"))
            if isinstance(row, dict) and any(str(row.get(name, "") or "") == literal_ref for name in self.fields):
                rows.append(row)
        return rows

    # 函数用途: 核验覆盖某行的所有段后返回该行字节。
    def _verified_line(self, table: _OffsetTable, handle, offset: int, verified: set[int]) -> bytes:
        first = offset // ARTIFACT_OFFSET_SEGMENT_BYTES
        index, buffer, start = first, b"", first * ARTIFACT_OFFSET_SEGMENT_BYTES
        while True:
            buffer += self._verified_segment(table, handle, index, verified)
            cut = buffer.find(b"\n", offset - start)
            if cut >= 0:
                return buffer[offset - start:cut]
            index += 1
            if index * ARTIFACT_OFFSET_SEGMENT_BYTES >= table.size:
                raise _Unindexable("row crosses covered end")

    # 函数用途: 读出一个段并核验摘要（封存段或末尾部分段）。
    def _verified_segment(self, table: _OffsetTable, handle, index: int, verified: set[int]) -> bytes:
        start = index * ARTIFACT_OFFSET_SEGMENT_BYTES
        sealed = index < len(table.segments)
        length = ARTIFACT_OFFSET_SEGMENT_BYTES if sealed else table.size - start
        data = _read_range(handle, start, length)
        if index not in verified:
            expected = table.segments[index] if sealed else table.partial_digest
            if hashlib.sha256(data).digest() != expected:
                raise _Unindexable("segment digest mismatch")
            verified.add(index)
        return data

    # 函数用途: 轮转核验一个封存段，使整个文件随读取次数逐步得到全面核验。
    def _verify_next_segment(self, table: _OffsetTable, handle) -> None:
        if not table.segments:
            return
        index = table.verify_cursor % len(table.segments)
        table.verify_cursor += 1
        self._verified_segment(table, handle, index, set())

    # 函数用途: 测试/诊断用：等待某文件后台构建结束并返回是否已就绪。
    def ready(self, key: tuple) -> bool:
        with self._lock:
            return key in self._tables and key not in self._building


# 函数用途: 从同一 FD 精确读出一段字节。
def _read_range(handle, start: int, length: int) -> bytes:
    if length <= 0:
        return b""
    handle.seek(start)
    data = handle.read(length)
    if len(data) != length:
        raise _Unindexable("short read")
    return data


# 函数用途: 便于 JSON 宽容解码复用（坏行返回 None）。
def tolerant_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None
