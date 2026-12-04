"""以原封存事件段名和字节偏移为键，分片复制到迁移目标。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path

from ..common.nofollow_fs import open_readonly_file_beneath
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES, STORAGE_LANE_SLICE_ENTRIES
from ..local_storage.event_segment_proofs import (
    EVENT_SEGMENT_TAIL_WINDOW_BYTES,
    event_segment_snapshot_stamp,
    segment_day,
)
from ..local_storage.events import event_segments_dir
from ..user_space.cold_segments import (
    ColdCursor,
    ColdReadResult,
    ColdRecord,
    ColdSegmentStore,
    Period,
)
from ..user_space.storage_lanes import StorageLaneBudget


@dataclass(frozen=True)
class EventSegmentSource:
    """冻结的事件源引用。字节偏移沿用原文件，即使记录损坏也无需重新解析。"""

    parts: tuple[str, ...]
    stamp: tuple[int, ...]
    parents: tuple[tuple[int, int], ...]
    page_bytes: int

    @property
    def size(self) -> int:
        return self.stamp[4]

    @property
    def generation(self) -> str:
        return hashlib.sha256(repr((self.parts, self.stamp, self.parents, self.page_bytes)).encode()).hexdigest()


def _open_source(owner_root: Path, parts: tuple[str, ...], page_bytes: int):
    parents: list[tuple[int, int]] = []
    descriptor = open_readonly_file_beneath(owner_root, parts, directory_observations=parents)
    try:
        source = EventSegmentSource(
            parts, event_segment_snapshot_stamp(os.fstat(descriptor)), tuple(parents), page_bytes,
        )
        return os.fdopen(descriptor, "rb", buffering=0), source
    except BaseException:
        os.close(descriptor)
        raise


def _key(offset: int) -> str:
    return f"{offset:020d}"


def _resume_offset(source: EventSegmentSource, cursor: ColdCursor) -> int:
    if cursor.watermark != str(source.size):
        raise ValueError("EVENT_SEGMENT_WATERMARK_INVALID: verify the copied generation and index")
    key = cursor.last_key
    if key is None:
        return 0
    if len(key) != 20 or not key.isascii() or not key.isdecimal():
        raise ValueError("EVENT_SEGMENT_CURSOR_INVALID: verify the cold copy cursor")
    offset = int(key)
    if offset >= source.size or offset % source.page_bytes:
        raise ValueError("EVENT_SEGMENT_CURSOR_INVALID: verify the cold copy cursor")
    return min(source.size, offset + source.page_bytes)


@dataclass(frozen=True)
class EventSegmentProgress:
    status: str
    next_offset: int
    copied_bytes: int = 0


class EventSegmentTier:
    """为隔离迁移复制原始字节；原档案和保留策略仍由 LocalStore 管理。"""

    def __init__(self, target_owner_root: Path, *, period: Period, max_segment_bytes: int):
        self.store = ColdSegmentStore(
            target_owner_root, "local_events", period=period, max_segment_bytes=max_segment_bytes,
        )

    def pin(self, owner_root: Path, events_path: Path, name: str) -> EventSegmentSource:
        """采用原轮转目录和文件名规则，只锁定封存段快照。"""
        if segment_day(name) is None:
            raise ValueError("EVENT_SEGMENT_NAME_INVALID: provide a sealed daily filename")
        parts = (event_segments_dir(events_path) / name).relative_to(owner_root).parts
        limit = self.store.max_segment_bytes
        page_bytes = min(limit, EVENT_SEGMENT_TAIL_WINDOW_BYTES) if limit else EVENT_SEGMENT_TAIL_WINDOW_BYTES
        handle, source = _open_source(owner_root, parts, page_bytes)
        with handle:
            return source

    def copy_page(
        self, owner_root: Path, source: EventSegmentSource, *, budget: StorageLaneBudget,
    ) -> EventSegmentProgress:
        """从目标续点复制原始页。调用方须冻结克隆中的写者及保留维护。"""
        source_root = owner_root.resolve()
        target_root = self.store.owner_root.resolve()
        if target_root.is_relative_to(source_root) or source_root.is_relative_to(target_root):
            raise ValueError("EVENT_SEGMENT_TARGET_OVERLAP: supply a separate owner root")
        day = segment_day(source.parts[-1])
        if day is None:
            raise ValueError("EVENT_SEGMENT_NAME_INVALID: provide a sealed daily filename")
        budget = StorageLaneBudget(
            min(STORAGE_LANE_SLICE_ENTRIES, budget.max_items)
            if budget.max_items is not None else STORAGE_LANE_SLICE_ENTRIES,
            min(STORAGE_LANE_SLICE_BYTES, budget.max_bytes)
            if budget.max_bytes is not None else STORAGE_LANE_SLICE_BYTES,
            budget.deadline,
        )
        generation = source.generation
        saved = self.store.cursor(generation)
        expected = saved or ColdCursor(generation, str(source.size))
        offset = _resume_offset(source, expected)
        if offset == source.size:
            return EventSegmentProgress("copied", offset)
        if budget.exhausted() or (budget.max_bytes is not None
                                 and budget.max_bytes < min(source.page_bytes, source.size - offset)):
            return EventSegmentProgress("budget_exhausted", offset)
        try:
            handle, current = _open_source(owner_root, source.parts, source.page_bytes)
        except FileNotFoundError:
            return EventSegmentProgress("source_missing", offset)
        with handle:
            if current != source:
                return EventSegmentProgress("source_changed", offset)

            def source_is_current() -> bool:
                try:
                    current_handle, current_source = _open_source(owner_root, source.parts, source.page_bytes)
                except FileNotFoundError:
                    return False
                with current_handle:
                    return current_source == source

            timestamp = datetime.combine(day, time.min, UTC).timestamp()
            result = self.store.copy_page(
                expected, self._records(handle, source, offset, timestamp, budget),
                budget=budget, source_is_current=source_is_current,
            )
        next_offset = _resume_offset(source, result.cursor)
        status = "copied" if next_offset == source.size else result.status
        return EventSegmentProgress(status, next_offset, result.bytes)

    @staticmethod
    def _records(handle, source: EventSegmentSource, offset: int, timestamp: float, budget: StorageLaneBudget):
        handle.seek(offset)
        items = scanned = 0
        while offset < source.size and not budget.exhausted(items, scanned):
            length = min(source.page_bytes, source.size - offset)
            if budget.max_bytes is not None and scanned + length > budget.max_bytes:
                break
            payload = handle.read(length)
            if len(payload) != length:
                raise OSError("event_segment_short_read")
            yield ColdRecord(_key(offset), timestamp, payload)
            items += 1
            scanned += length
            offset += length

    def read_page(self, source: EventSegmentSource, offset: int) -> ColdReadResult:
        """按原偏移懒读到当前页尾，调用方以已读字节数前进。"""
        if type(offset) is not int or not 0 <= offset < source.size:
            raise ValueError("EVENT_SEGMENT_OFFSET_INVALID: use a byte offset within the sealed file")
        page_start = offset - offset % source.page_bytes
        key = _key(page_start)
        result = self.store.read(source.generation, key)
        if result.status == "missing":
            # 索引续点已经跨过本页时，缺定位属于证据破损。
            try:
                cursor = self.store.cursor(source.generation)
                next_offset = _resume_offset(source, cursor) if cursor is not None else 0
            except (OSError, ValueError, sqlite3.Error) as exc:
                return ColdReadResult("partial", code=f"EVENT_SEGMENT_CURSOR_{type(exc).__name__}")
            if page_start < next_offset:
                return ColdReadResult("partial", code="EVENT_SEGMENT_REGISTERED_PAGE_MISSING")
        if result.status != "present":
            return result
        expected = min(source.page_bytes, source.size - page_start)
        if result.payload is None or len(result.payload) != expected:
            return ColdReadResult("partial", code="EVENT_SEGMENT_PAGE_LENGTH_MISMATCH")
        return ColdReadResult("present", result.payload[offset - page_start:])
