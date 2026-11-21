"""工具索引的有界只读投影。原 JSONL 及其当前 FD 仍是事实源。"""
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

ARTIFACT_OFFSET_MIN_BYTES = 16 * 1024 * 1024
ARTIFACT_OFFSET_MAX_SOURCE_BYTES = 512 * 1024 * 1024
ARTIFACT_OFFSET_MAX_LINE_BYTES = 1024 * 1024
ARTIFACT_OFFSET_MAX_TABLE_BYTES = 32 * 1024 * 1024
ARTIFACT_OFFSET_MAX_CACHE_BYTES = 64 * 1024 * 1024
ARTIFACT_OFFSET_MAX_ENTRIES = 8
ARTIFACT_OFFSET_BUILD_WORKERS = 2
ARTIFACT_OFFSET_BUILD_QUEUE = 8
ARTIFACT_OFFSET_MAX_CANDIDATES = 512
ARTIFACT_OFFSET_MAX_LOOKUP_BYTES = 8 * 1024 * 1024
ARTIFACT_OFFSET_APPEND_WITNESS_LIMIT = 32
ARTIFACT_OFFSET_APPEND_WITNESS_BYTES = 16 * 1024
ARTIFACT_OFFSET_APPEND_WITNESS_FILE = ".index-append-generation.json"
_BUCKET_COUNT = 256
_ROW_MASK = 0xFFFFFFFF
_DIGEST_SIZE = hashlib.sha256().digest_size
_LOGGER = logging.getLogger(__name__)


class _Unindexable(Exception):
    pass


class _LookupBudgetExceeded(Exception):
    pass


def _ref_hash(value: str) -> int:
    return int.from_bytes(hashlib.blake2b(value.encode("utf-8", "surrogatepass"), digest_size=4).digest(), "big")


def index_generation(info) -> tuple[int, int, int, int, int]:
    # ctime 使恢复 mtime 的原地写入和仅增长长短的修改均失去旧代次。
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass
class _OffsetTable:
    generation: tuple[int, int, int, int, int]
    rows: array = field(default_factory=lambda: array("Q"))
    lengths: array = field(default_factory=lambda: array("I"))
    digests: bytearray = field(default_factory=bytearray)
    buckets: list[array] = field(default_factory=lambda: [array("Q") for _ in range(_BUCKET_COUNT)])
    cost: int = 0
    aligned_end: bool = True


class ArtifactOffsetIndexes:
    def __init__(self, fields: tuple[str, ...], decode: Callable[[str], Any], *,
                 scope_fields: tuple[str, ...] = ()) -> None:
        self.fields = fields
        self.scope_fields = scope_fields
        self.decode = decode
        self._lock = threading.Lock()
        self._tables: OrderedDict[tuple, _OffsetTable] = OrderedDict()
        self._building: set[tuple] = set()
        self._rejected: OrderedDict[tuple, tuple] = OrderedDict()
        self._bytes = 0
        self._pool = ThreadPoolExecutor(max_workers=ARTIFACT_OFFSET_BUILD_WORKERS,
                                        thread_name_prefix="artifact-offset-index")

    def lookup(self, key: tuple, handle, literal_ref: str, open_again: Callable[[], Any],
               open_witness: Callable[[], Any] | None = None, *, offset: int = 0):
        version = index_generation(os.fstat(handle.fileno()))
        with self._lock:
            previous = self._tables.get(key)
            table = previous
            if table is not None and table.generation == version:
                self._tables.move_to_end(key)
            else:
                table = None
        if table is None:
            self._schedule(key, version, open_again, open_witness, previous)
            return None
        try:
            rows = self._read_hits(table, handle, literal_ref, offset)
            if index_generation(os.fstat(handle.fileno())) != version:
                return None
        except _LookupBudgetExceeded:
            return None
        except _Unindexable:
            # 错误代次不能当成缺失；同一个已认证 FD 的旧读取合同由调用方继续。
            with self._lock:
                if self._tables.get(key) is table:
                    self._bytes -= self._tables.pop(key).cost
            self._schedule(key, version, open_again, open_witness, None)
            return None
        return tuple(rows), ({literal_ref: rows} if rows else {})

    def _schedule(self, key: tuple, version: tuple, open_again: Callable[[], Any],
                  open_witness: Callable[[], Any] | None, previous: _OffsetTable | None) -> None:
        with self._lock:
            if (key in self._building or len(self._building) >= ARTIFACT_OFFSET_BUILD_QUEUE
                    or self._rejected.get(key) == version):
                return
            self._building.add(key)
        try:
            self._pool.submit(self._build, key, version, open_again, open_witness, previous)
        except RuntimeError:
            with self._lock:
                self._building.discard(key)

    def _build(self, key: tuple, version: tuple, open_again: Callable[[], Any],
               open_witness: Callable[[], Any] | None, previous: _OffsetTable | None) -> None:
        try:
            with open_again() as handle:
                if index_generation(os.fstat(handle.fileno())) != version:
                    return
                table = self._append_projection(handle, version, previous, open_witness)
                if table is None:
                    handle.seek(0)
                    table = self._scan(handle, version)
                if index_generation(os.fstat(handle.fileno())) != version:
                    return
            with open_again() as current:
                if index_generation(os.fstat(current.fileno())) != version:
                    return
            with self._lock:
                previous = self._tables.pop(key, None)
                if previous is not None:
                    self._bytes -= previous.cost
                while self._tables and (len(self._tables) >= ARTIFACT_OFFSET_MAX_ENTRIES
                                        or self._bytes + table.cost > ARTIFACT_OFFSET_MAX_CACHE_BYTES):
                    self._bytes -= self._tables.popitem(last=False)[1].cost
                self._tables[key] = table
                self._bytes += table.cost
                self._rejected.pop(key, None)
        except (_Unindexable, ValueError, RecursionError) as exc:
            with self._lock:
                self._rejected[key] = version
                self._rejected.move_to_end(key)
                while len(self._rejected) > ARTIFACT_OFFSET_MAX_ENTRIES:
                    self._rejected.popitem(last=False)
            _LOGGER.debug("artifact index projection rejected: %s", type(exc).__name__)
        except OSError as exc:
            _LOGGER.debug("artifact index projection read failed: %s", type(exc).__name__)
        finally:
            with self._lock:
                self._building.discard(key)

    def _append_projection(self, handle, version, table, open_witness) -> _OffsetTable | None:
        if (table is None or open_witness is None or not table.aligned_end
                or version[2] > ARTIFACT_OFFSET_MAX_SOURCE_BYTES
                or table.generation[:2] != version[:2] or table.generation[2] >= version[2]):
            return None
        try:
            with open_witness() as witness:
                links = read_append_witness(witness)
        except OSError:
            return None
        suffix = []
        cursor = table.generation
        for before, after, digest in links:
            if before == cursor:
                suffix.append((after, digest))
                cursor = after
        if not suffix or cursor != version:
            return None
        projected = _OffsetTable(
            version, array("Q", table.rows), array("I", table.lengths), bytearray(table.digests),
            [array("Q", bucket) for bucket in table.buckets], table.cost,
        )
        offset = table.generation[2]
        handle.seek(offset)
        for after, digest in suffix:
            size = after[2] - offset
            if not 0 < size <= ARTIFACT_OFFSET_MAX_LINE_BYTES:
                return None
            raw = handle.read(size)
            if hashlib.sha256(raw).hexdigest() != digest or not raw.endswith(b"\n"):
                return None
            self._index_line(projected, raw, offset, sorted_buckets=True)
            offset = after[2]
        return projected

    def _scan(self, handle, version: tuple) -> _OffsetTable:
        end = version[2]
        if end > ARTIFACT_OFFSET_MAX_SOURCE_BYTES:
            raise _Unindexable("source size exceeds projection budget")
        table = _OffsetTable(version)
        cursor = 0
        while cursor < end:
            raw = handle.readline(min(end - cursor, ARTIFACT_OFFSET_MAX_LINE_BYTES + 1))
            if not raw or len(raw) > ARTIFACT_OFFSET_MAX_LINE_BYTES:
                raise _Unindexable("short source read or index row exceeds projection budget")
            self._index_line(table, raw, cursor)
            table.aligned_end = raw.endswith(b"\n")
            cursor += len(raw)
        for index, bucket in enumerate(table.buckets):
            table.buckets[index] = array("Q", sorted(bucket))
        return table

    def _index_line(self, table: _OffsetTable, raw: bytes, offset: int, *, sorted_buckets: bool = False) -> None:
        body = raw.removesuffix(b"\n").removesuffix(b"\r")
        if b"\r" in body:
            raise _Unindexable("legacy bare CR")
        row = self.decode(body.decode("utf-8"))
        if not isinstance(row, dict):
            return
        refs = self._references(row)
        if not refs:
            return
        table.cost += 12 + _DIGEST_SIZE + 8 * len(refs)
        if table.cost > ARTIFACT_OFFSET_MAX_TABLE_BYTES:
            raise _Unindexable("projection byte budget exceeded")
        number = len(table.rows)
        table.rows.append(offset)
        table.lengths.append(len(raw))
        table.digests.extend(hashlib.sha256(raw).digest())
        for ref in refs:
            digest = _ref_hash(ref)
            bucket = table.buckets[digest >> 24]
            item = (digest << 32) | number
            if sorted_buckets:
                bisect.insort(bucket, item)
            else:
                bucket.append(item)

    def _references(self, row: dict) -> set[str]:
        return ({str(row.get(name) or "") for name in self.fields}
                | {str(row.get(name) or "").strip() for name in self.scope_fields}) - {""}

    def _read_hits(self, table: _OffsetTable, handle, literal_ref: str, floor: int) -> list[dict]:
        digest = _ref_hash(literal_ref)
        bucket = table.buckets[digest >> 24]
        low = digest << 32
        start = bisect.bisect_left(bucket, low)
        end = bisect.bisect_right(bucket, low | _ROW_MASK)
        if end - start > ARTIFACT_OFFSET_MAX_CANDIDATES:
            raise _LookupBudgetExceeded
        numbers = sorted({item & _ROW_MASK for item in bucket[start:end]
                          if table.rows[item & _ROW_MASK] >= floor})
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
