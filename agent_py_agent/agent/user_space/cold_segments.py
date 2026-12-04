"""所有者历史冷段、精确定位及已核实的复制续点。原数据写权仍在领域存储。"""
from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..common.nofollow_fs import (
    inspect_file_snapshot_beneath,
    open_directory_beneath,
    open_readonly_file_beneath,
    read_bytes_beneath,
    write_chunks_atomic_beneath,
)
from ..contracts.storage_lane_budget import Period, cold_segment_bucket
from ..io.readonly_sqlite import (
    _projection_directory,
    _regular_identity,
    _verify_sidefiles,
    readonly_sqlite_connection,
)
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..io.sqlite_scope import connect_projection_sqlite, ensure_private_sqlite_birth

if TYPE_CHECKING:
    from .storage_lanes import StorageLaneBudget

CopyStatus = Literal["committed", "complete", "budget_exhausted", "record_too_large", "source_changed", "conflict"]
ReadStatus = Literal["present", "missing", "partial"]
_ROOT = ("data", "cold_segments")
_FAMILY = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
_BUCKET = re.compile(r"(?:day|week)-[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_READY = b"cold-segments-v1\n"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS cursors (
    generation TEXT PRIMARY KEY NOT NULL, watermark TEXT NOT NULL, last_key TEXT
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS locations (
    generation TEXT NOT NULL, order_key TEXT NOT NULL,
    bucket TEXT NOT NULL, segment TEXT NOT NULL, segment_size INTEGER NOT NULL,
    offset INTEGER NOT NULL, length INTEGER NOT NULL, digest TEXT NOT NULL,
    PRIMARY KEY (generation, order_key)
) WITHOUT ROWID;
"""


def _checked_text(name: str, value: str) -> None:
    if type(value) is not str or not value or "\0" in value:
        raise ValueError(f"COLD_INVALID_{name.upper()}: require nonempty text without NUL; not_started")
    value.encode("utf-8", errors="strict")


@dataclass(frozen=True, slots=True)
class ColdRecord:
    order_key: str
    timestamp: float
    payload: bytes

    def __post_init__(self) -> None:
        _checked_text("order_key", self.order_key)
        if type(self.timestamp) not in (float, int) or (
            type(self.timestamp) is float and not math.isfinite(self.timestamp)
        ):
            raise ValueError("COLD_INVALID_TIMESTAMP: use a finite UTC POSIX timestamp; not_started")
        if type(self.payload) is not bytes:
            raise ValueError("COLD_INVALID_PAYLOAD: supply exact source bytes; not_started")


@dataclass(frozen=True, slots=True)
class ColdCursor:
    generation: str
    watermark: str
    last_key: str | None = None

    def __post_init__(self) -> None:
        _checked_text("generation", self.generation)
        _checked_text("watermark", self.watermark)
        if self.last_key is not None:
            _checked_text("last_key", self.last_key)


@dataclass(frozen=True, slots=True)
class ColdCopyResult:
    cursor: ColdCursor
    items: int
    bytes: int
    status: CopyStatus


@dataclass(frozen=True, slots=True)
class ColdReadResult:
    status: ReadStatus
    payload: bytes | None = None
    code: str | None = None


class ColdIndexUnavailable(OSError):
    """索引失去完整性时，禁止将未知分类成未迁移或新建空索引。"""


def _read_cursor(connection: sqlite3.Connection, generation: str) -> ColdCursor | None:
    row = connection.execute(
        "SELECT watermark, last_key FROM cursors WHERE generation=?", (generation,)
    ).fetchone()
    return ColdCursor(generation, *row) if row is not None else None


class ColdSegmentStore:
    """按所有者及存储域隔离索引。每页只发表一个不可变片段。"""

    def __init__(self, owner_root: Path, family: str, *, period: Period, max_segment_bytes: int) -> None:
        if type(family) is not str or not _FAMILY.fullmatch(family):
            raise ValueError("COLD_INVALID_FAMILY: supply a storage family key; not_started")
        if period not in ("day", "week"):
            raise ValueError("COLD_INVALID_PERIOD: use day or week; not_started")
        if type(max_segment_bytes) is not int or max_segment_bytes < 0:
            raise ValueError("COLD_INVALID_SEGMENT_LIMIT: use a nonnegative byte limit; not_started")
        self.owner_root = Path(owner_root).absolute()
        self.period = period
        self.max_segment_bytes = max_segment_bytes
        self._parts = (*_ROOT, family)
        self._index = self.owner_root.joinpath(*self._parts, "index.sqlite3")

    def _ready(self) -> bool:
        marker = read_bytes_beneath(self.owner_root, (*self._parts, "ready"), max_bytes=len(_READY))
        if marker is not None and marker != _READY:
            raise ColdIndexUnavailable("COLD_INDEX_MARKER_INVALID: verify cold index and source before retry")
        return marker == _READY

    @contextmanager
    def _read_index(self) -> Iterator[sqlite3.Connection | None]:
        if not self._ready():
            try:
                index = inspect_file_snapshot_beneath(self.owner_root, (*self._parts, self._index.name))
            except FileNotFoundError:
                index = None
            if index is not None:
                raise ColdIndexUnavailable("COLD_INDEX_MARKER_MISSING: reconcile the existing index and source")
            yield None
            return
        with readonly_sqlite_connection(self._index, blocking=False) as connection:
            yield connection

    @contextmanager
    def _write_index(self) -> Iterator[sqlite3.Connection]:
        # 只创建 owner 下的专用目录。SQLite 重新打开绝对路径前后核验同一私有目录链。
        with _projection_directory(self._index, read_only=True) as (parent_fd, verify):
            ready = self._ready()
            _verify_sidefiles(self._index, transient_unlinked=True)
            identity = _regular_identity(self._index, require_owner=True)
            if identity is None:
                if ready or any(_regular_identity(
                    self._index.with_name(self._index.name + suffix), require_owner=True,
                ) for suffix in ("-wal", "-shm", "-journal")):
                    raise ColdIndexUnavailable("COLD_INDEX_MISSING: preserve source and restore the cold index")
                ensure_private_sqlite_birth(self._index, parent_fd=parent_fd)
                identity = _regular_identity(self._index, require_owner=True)
            if identity is None:
                raise ColdIndexUnavailable("COLD_INDEX_IDENTITY_MISSING: verify the index path before retry")
            verify()
            with closing(connect_projection_sqlite(self._index, timeout=0, budgeted=True)) as connection:
                verify()
                if _regular_identity(self._index, require_owner=True) != identity:
                    raise ColdIndexUnavailable("COLD_INDEX_REPLACED: re-open through the current owner generation")
                _verify_sidefiles(self._index, transient_unlinked=True)
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute(f"PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}")
                if not ready:
                    connection.execute("PRAGMA auto_vacuum=INCREMENTAL")
                    connection.executescript(_SCHEMA)
                    verify()
                    write_chunks_atomic_beneath(self.owner_root, (*self._parts, "ready"), (_READY,))
                connection.execute("BEGIN IMMEDIATE")
                with connection:
                    yield connection
                    verify()
                    if _regular_identity(self._index, require_owner=True) != identity or not self._ready():
                        raise ColdIndexUnavailable("COLD_INDEX_REPLACED: verify the cursor before retry")

    def cursor(self, generation: str) -> ColdCursor | None:
        _checked_text("generation", generation)
        with self._read_index() as connection:
            return _read_cursor(connection, generation) if connection is not None else None

    def copy_page(
        self,
        expected: ColdCursor,
        records: Iterable[ColdRecord],
        *,
        budget: StorageLaneBudget,
        source_is_current: Callable[[], bool],
    ) -> ColdCopyResult:
        """复制从续点后开始的连续源前缀。调用方须冻结水位内的数据，直到本次提交返回。"""
        if type(budget.max_items) is not int or type(budget.max_bytes) is not int:
            raise ValueError("COLD_PAGE_UNBOUNDED: supply item and byte limits in StorageLaneBudget; not_started")
        if budget.exhausted():
            return ColdCopyResult(expected, 0, 0, "budget_exhausted")
        # 复制要求描述符相对的证据核验。无该能力时在任何目标写入前拒绝。
        descriptor = open_directory_beneath(self.owner_root, (), require_dir_fd=True)
        os.close(descriptor)
        # 初始化未完成时仍可重试；已发表的 marker 缺库必须由管理员复核。
        current = self.cursor(expected.generation) if self._ready() else None
        if not self._matches(current, expected):
            return ColdCopyResult(current or expected, 0, 0, "conflict")
        if source_is_current() is not True:
            return ColdCopyResult(expected, 0, 0, "source_changed")
        batch, bucket, status = self._collect(expected, records, budget)
        if not batch:
            return ColdCopyResult(expected, 0, 0, status)
        cursor = ColdCursor(expected.generation, expected.watermark, batch[-1].order_key)
        payloads = [record.payload for record in batch]
        size = sum(map(len, payloads))
        segment_hash = hashlib.sha256()
        locations = []
        offset = 0
        for record in batch:
            segment_hash.update(record.payload)
            locations.append((record.order_key, offset, len(record.payload), hashlib.sha256(record.payload).hexdigest()))
            offset += len(record.payload)
        segment = segment_hash.hexdigest()
        parts = self._segment_parts(bucket, segment)
        if budget.remaining_ms() <= 0:
            return ColdCopyResult(expected, 0, 0, "budget_exhausted")
        if source_is_current() is not True:
            return ColdCopyResult(expected, 0, 0, "source_changed")
        # 名称取完整内容哈希。落败事务只能留下无定位的同内容段，不能写入获胜者的不同正文。
        try:
            write_chunks_atomic_beneath(
                self.owner_root, parts, payloads, before_replace=lambda: self._check_deadline(budget),
            )
        except TimeoutError:
            return ColdCopyResult(expected, 0, 0, "budget_exhausted")
        self._verify_segment(parts, locations, size)
        # 片段目录可能刚创建。先同步各级父节点，再提交指向片段的索引。
        for depth in range(len(parts) - 2, -1, -1):
            descriptor = open_directory_beneath(self.owner_root, parts[:depth])
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        with self._write_index() as connection:
            current = _read_cursor(connection, expected.generation)
            if not self._matches(current, expected):
                return ColdCopyResult(current or expected, 0, 0, "conflict")
            if budget.remaining_ms() <= 0:
                return ColdCopyResult(expected, 0, 0, "budget_exhausted")
            if source_is_current() is not True:
                return ColdCopyResult(expected, 0, 0, "source_changed")
            connection.executemany(
                "INSERT INTO locations VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                ((expected.generation, key, bucket, segment, size, start, length, digest)
                 for key, start, length, digest in locations),
            )
            connection.execute(
                """INSERT INTO cursors (generation, watermark, last_key) VALUES (?, ?, ?)
                   ON CONFLICT(generation) DO UPDATE SET last_key=excluded.last_key""",
                (cursor.generation, cursor.watermark, cursor.last_key),
            )
            if budget.remaining_ms() <= 0:
                connection.rollback()
                return ColdCopyResult(expected, 0, 0, "budget_exhausted")
            if source_is_current() is not True:
                connection.rollback()
                return ColdCopyResult(expected, 0, 0, "source_changed")
        return ColdCopyResult(cursor, len(batch), size, "committed")

    @staticmethod
    def _matches(current: ColdCursor | None, expected: ColdCursor) -> bool:
        return current == expected if current is not None else expected.last_key is None

    @staticmethod
    def _check_deadline(budget: StorageLaneBudget) -> None:
        if budget.remaining_ms() <= 0:
            raise TimeoutError("COLD_PAGE_DEADLINE: publication interrupted; read current cursor before retry")

    def _collect(
        self, expected: ColdCursor, records: Iterable[ColdRecord], budget: StorageLaneBudget,
    ) -> tuple[list[ColdRecord], str, Literal["complete", "budget_exhausted", "record_too_large"]]:
        batch: list[ColdRecord] = []
        size = 0
        last = expected.last_key
        bucket = ""
        stream = iter(records)
        while not budget.exhausted(len(batch), size):
            try:
                record = next(stream)
            except StopIteration:
                return batch, bucket, "complete"
            if not isinstance(record, ColdRecord) or (last is not None and record.order_key <= last):
                raise ValueError("COLD_PAGE_UNORDERED: provide strictly increasing keys after the source cursor")
            nbytes = len(record.payload)
            if budget.max_bytes is not None and size + nbytes > budget.max_bytes:
                return batch, bucket, "budget_exhausted" if batch else "record_too_large"
            if not batch and self.max_segment_bytes and nbytes > self.max_segment_bytes:
                return batch, bucket, "record_too_large"
            record_bucket = cold_segment_bucket(self.period, record.timestamp)
            if batch and (record_bucket != bucket or (
                self.max_segment_bytes and size + nbytes > self.max_segment_bytes
            )):
                break
            batch.append(record)
            bucket = record_bucket
            last = record.order_key
            size += nbytes
        return batch, bucket, "budget_exhausted"

    def _segment_parts(self, bucket: str, digest: str) -> tuple[str, ...]:
        if not isinstance(bucket, str) or not isinstance(digest, str) or (
            not _BUCKET.fullmatch(bucket) or not _DIGEST.fullmatch(digest)
        ):
            raise ValueError("COLD_LOCATOR_INVALID: verify the cold index before using its location")
        return (*self._parts, "segments", bucket, digest[:2], f"{digest}.bin")

    def _verify_segment(self, parts, locations, size: int) -> None:
        with os.fdopen(open_readonly_file_beneath(self.owner_root, parts), "rb") as reader:
            if os.fstat(reader.fileno()).st_size != size:
                raise ColdIndexUnavailable("COLD_SEGMENT_LENGTH_CHANGED: retain source bytes before retry")
            for _key, _offset, length, digest in locations:
                if hashlib.sha256(reader.read(length)).hexdigest() != digest:
                    raise ColdIndexUnavailable("COLD_SEGMENT_COPY_MISMATCH: retain source bytes before retry")

    def read(self, generation: str, order_key: str) -> ColdReadResult:
        """仅按定位索引读取历史正文，定位存在但不可核验时返回 partial。"""
        _checked_text("generation", generation)
        _checked_text("order_key", order_key)
        try:
            with self._read_index() as connection:
                if connection is None:
                    return ColdReadResult("missing")
                location = connection.execute(
                    """SELECT bucket, segment, segment_size, offset, length, digest
                       FROM locations WHERE generation=? AND order_key=?""",
                    (generation, order_key),
                ).fetchone()
            if location is None:
                return ColdReadResult("missing")
            bucket, segment, size, offset, length, digest = location
            parts = self._segment_parts(bucket, segment)
            if any(type(value) is not int for value in (size, offset, length)) or not 0 <= offset <= offset + length <= size:
                return ColdReadResult("partial", code="COLD_LOCATOR_INVALID")
            with os.fdopen(open_readonly_file_beneath(self.owner_root, parts), "rb") as reader:
                if os.fstat(reader.fileno()).st_size != size:
                    return ColdReadResult("partial", code="COLD_SEGMENT_LENGTH_CHANGED")
                reader.seek(offset)
                payload = reader.read(length)
            if len(payload) != length or hashlib.sha256(payload).hexdigest() != digest:
                return ColdReadResult("partial", code="COLD_SEGMENT_COPY_MISMATCH")
        except FileNotFoundError:
            return ColdReadResult("partial", code="COLD_REGISTERED_STORAGE_MISSING")
        except (OSError, ValueError, TypeError, sqlite3.Error) as exc:
            return ColdReadResult("partial", code=f"COLD_READ_{type(exc).__name__}")
        return ColdReadResult("present", payload)
