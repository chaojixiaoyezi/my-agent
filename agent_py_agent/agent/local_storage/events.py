# LLM: 原事件构造/SQL/JSONL仍唯一；C只替换已持锁固定append叶，不改事件身份或事务次序。
# 模块用途: 持久化原本地事件，支持C在SQL事务内无重复取锁追加和显式有界维护周期。

from __future__ import annotations

"""implements LocalStore audit event persistence and timeline row hydration.

这个文件只管'流水账'。
每次重要写入都会进 SQLite events 表，也会追加到 JSONL 文件，方便程序查也方便人排查。
"""

import json
import os
import sqlite3
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..common.json_io import (
    _tighten_private_file,
    append_private_jsonl_records_unlocked,
    locked_json_path,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import ensure_private_dir
from ..contracts.storage_lane_budget import (
    STORAGE_LANE_SLICE_BYTES,
    STORAGE_LANE_SLICE_ENTRIES,
    Period,
    cold_segment_bucket,
)
from ..memory_archive._storage_dates import _coerce_datetime, _date_key
from .diagnostics import local_store_stage
from .models import LocalStoreEvent, LocalTimelineItem
from .schema_declarations import EVENTS_DB_IDENTITY_KEY as EVENTS_DB_IDENTITY_KEY

# 同日事件流触发轮转的字节上限（64 MiB，沿用分段上限并避免跨层导入会话模块）。
EVENT_JSONL_SAME_DAY_ROTATE_BYTES = STORAGE_LANE_SLICE_BYTES * 8
# 保护首行日期缓存的并发读写，适配 3.14t 无 GIL 线程调度。
_EVENT_FIRST_DAY_CACHE_LOCK = threading.Lock()
# 只保留最近一个文件身份；多 Store 交错时整份替换，避免热路径缓存随历史增长。
_event_first_day_cache: dict[tuple[int, int], str] = {}
# S2-1：封存段 manifest 的结构版本。
EVENT_SEGMENT_MANIFEST_SCHEMA = "local_events_segment_manifest.v1"


# SQLite 事件维护沿同一个单调截止值，临时借用的连接和策略只属于当前工作片。
_LOCAL_CONNECTION_TIMEOUT = ContextVar("local_store_connection_timeout", default=30.0)
_event_maintenance_deadline: ContextVar[float | None] = ContextVar("event_maintenance_deadline", default=None)


@contextmanager
def event_maintenance_slice(deadline: float):
    inherited = _event_maintenance_deadline.get()
    deadline_token = _event_maintenance_deadline.set(deadline if inherited is None else min(inherited, deadline))
    timeout_token = _LOCAL_CONNECTION_TIMEOUT.set(0.0)
    try:
        yield
    finally:
        _LOCAL_CONNECTION_TIMEOUT.reset(timeout_token)
        _event_maintenance_deadline.reset(deadline_token)


def event_maintenance_deadline() -> float | None:
    return _event_maintenance_deadline.get()


def event_maintenance_expired() -> bool:
    deadline = event_maintenance_deadline()
    return deadline is not None and time.monotonic() >= deadline


def event_segments_dir(events_path: Path) -> Path:
    """封存段沿活动文件的配置路径派生，避免另建一份路径权威。"""
    return events_path.parent / f"{events_path.stem}-daily"


def iter_event_jsonl_paths(events_path: Path) -> list[Path]:
    """供显式读取遍历旧段到活动文件；轮转热路径不调用此目录枚举。"""
    try:
        with os.scandir(event_segments_dir(events_path)) as entries:
            paths = sorted(Path(entry.path) for entry in entries
                           if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False))
    except FileNotFoundError:
        paths = []
    if events_path.exists():
        paths.append(events_path)
    return paths


# LLM: S2-1：只读 metadata 一行；缺行或非字符串返回空串，调用方按"无身份"走保守路径（封存段只按龄删除）。
# 函数用途: 读取本库事件身份。
def read_events_db_identity(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (EVENTS_DB_IDENTITY_KEY,)).fetchone()
    value = row[0] if row is not None else ""
    return value if isinstance(value, str) else ""


def event_segment_manifest_path(segment: Path) -> Path:
    """manifest 与封存段同目录同名（.jsonl 换成 .manifest.json），不被 .jsonl 枚举选中。"""
    return segment.with_name(segment.name.removesuffix(".jsonl") + ".manifest.json")


def _event_line_facts(line: bytes) -> tuple[str | None, str]:
    """返回 (日期键, event_id)；坏行或无效时间返回 (None, "")，日期口径仍复用原实现。"""
    try:
        record = json.loads(line)
    except (ValueError, UnicodeError, RecursionError):
        return None, ""
    parsed = _coerce_datetime(record.get("created_at")) if isinstance(record, dict) else None
    if parsed is None:
        return None, ""
    event_id = record.get("event_id")
    return parsed.date().isoformat(), event_id if isinstance(event_id, str) else ""


def _event_line_day(line: bytes) -> str | None:
    """坏行或无效时间不能借归档日期的今日兜底误封存，日期口径仍复用原实现。"""
    return _event_line_facts(line)[0]


def _read_event_tail_line(handle, size, amount, cap, window, *, require_terminal_newline=False):
    """回读有界尾窗，返回最后完整行、读取字节数及严格尾行是否缺换行。"""
    offset = size - amount
    handle.seek(offset)
    buf = handle.read(amount)
    scanned = len(buf)
    end = buf.rfind(b"\n")
    if require_terminal_newline and (end < 0 or end != len(buf) - 1):
        return None, scanned, True
    while True:
        if end >= 0:
            start = buf.rfind(b"\n", 0, end) + 1
            if start > 0 or offset == 0:
                return buf[start:end], scanned, False
        if offset == 0 or scanned >= cap:
            return None, scanned, False
        step = min(window, offset, cap - scanned)
        offset -= step
        handle.seek(offset)
        prefix = handle.read(step)
        if not prefix:
            # 严格模式保留 seek 已到文件起点的既有短读结果。
            line = buf[:end] if require_terminal_newline and offset == 0 else None
            return line, scanned, False
        scanned += len(prefix)
        buf = prefix + buf
        end = end + len(prefix) if end >= 0 else prefix.rfind(b"\n")


def _tail_complete_line(handle, size: int, *, max_scan_bytes: int = 64 * 1024) -> bytes | None:
    """在有界尾部窗口内找最后一个完整行；超过窗口上限仍无完整行返回 None。"""
    cap = min(size, max_scan_bytes)
    if cap <= 0:
        return None
    window = 64 * 1024
    line, _, _ = _read_event_tail_line(handle, size, min(window, cap), cap, window)
    return line


# LLM: S2-1：调用方持原 JSONL 锁、刚 rename 完；只读新封存段的首尾有界窗口（常见 <=64KiB，单行超大时至多读到片预算）。
#   边界不可证时不猜边界（写 boundary_proven=False 保守 manifest，禁止按量删除、仅允许按龄整段扫描），绝不让写入失败。
# 函数用途: 为刚封存的段写同目录小 manifest；没有本库身份时不写。
def write_event_segment_manifest_unlocked(segment: Path, identity: str) -> None:
    if not identity:
        return
    try:
        info = os.stat(segment, follow_symlinks=False)
        with segment.open("rb") as handle:
            first_line = handle.readline(STORAGE_LANE_SLICE_BYTES)
            first_day, first_event_id = (
                _event_line_facts(first_line) if first_line.endswith(b"\n") else (None, "")
            )
            tail_line = _tail_complete_line(
                handle, info.st_size, max_scan_bytes=STORAGE_LANE_SLICE_BYTES,
            )
        last_day, last_event_id = (
            _event_line_facts(tail_line) if tail_line is not None else (None, "")
        )
        if first_day is None or last_day is None or not first_event_id or not last_event_id:
            # 边界超过有界读窗或缺少可验证身份/时间时，不写按量 manifest；该段保守走按龄规则，不误删也不阻塞目录清理。
            return
        write_private_json_file_atomic_unlocked(event_segment_manifest_path(segment), {
            "schema": EVENT_SEGMENT_MANIFEST_SCHEMA, "db_identity": identity, "segment": segment.name,
            "bytes": info.st_size, "mtime_ns": info.st_mtime_ns, "first_event_id": first_event_id,
            "last_event_id": last_event_id, "first_day": first_day, "last_day": last_day,
            "rotated_at": time.time()})
    except OSError:
        return


def _segment_target_path(segment_dir: Path, day: str, number: int) -> Path:
    suffix = f".{number}" if number else ""
    return segment_dir / f"{day}{suffix}.jsonl"


def _next_event_segment_target_unlocked(
    segment_dir: Path, day: str, *, allow_unbounded: bool, respect_deadline: bool = False,
) -> Path | None:
    """不枚举历史目录，分配未占用的同日封存文件名；达到同日字节上限时突破 128 后缀限制。"""
    for number in range(STORAGE_LANE_SLICE_ENTRIES + 1):
        if respect_deadline and event_maintenance_expired():
            return None
        target = _segment_target_path(segment_dir, day, number)
        if not os.path.lexists(target):
            return target
    if not allow_unbounded:
        return None
    # 129 个基础槽位已满时，用指数+二分探测 O(log N) 找空闲数字后缀，避免扫目录或线性探测。
    start = STORAGE_LANE_SLICE_ENTRIES + 1
    first_extra = _segment_target_path(segment_dir, day, start)
    if not os.path.lexists(first_extra):
        return first_extra
    lo = start
    step = 2
    while not (respect_deadline and event_maintenance_expired()):
        probe = lo + step
        if not os.path.lexists(_segment_target_path(segment_dir, day, probe)):
            hi = probe
            break
        lo = probe
        step *= 2
    else:
        return None
    while lo + 1 < hi:
        if respect_deadline and event_maintenance_expired():
            return None
        mid = (lo + hi) // 2
        if os.path.lexists(_segment_target_path(segment_dir, day, mid)):
            lo = mid
        else:
            hi = mid
    return _segment_target_path(segment_dir, day, hi)


def _event_bucket(period: Period, day: str) -> str:
    if period == "day":
        return day
    return cold_segment_bucket(period, datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())


def rotate_event_jsonl_if_due_unlocked(
    events_path: Path, *, period: Period = "day", max_bytes: int | None = None,
    respect_deadline: bool = False, now: float | None = None,
) -> Path | None:
    """持原 JSONL 锁按 UTC 日或周封存，保留原文件名格式和字节偏移。"""
    global _event_first_day_cache
    try:
        info = events_path.stat()
    except FileNotFoundError:
        return None
    size_due = info.st_size >= (max_bytes or EVENT_JSONL_SAME_DAY_ROTATE_BYTES)
    if not size_due and info.st_size < STORAGE_LANE_SLICE_BYTES:
        return None
    identity = (info.st_dev, info.st_ino)
    # 行日期键由 _date_key 生成（数值时间按 UTC），"今天"必须同一口径；混用本地日期会在本地日与
    #   UTC 日不同的时段把同日活动流当作跨日，在 8 MiB 处提前封存。
    today = _date_key(time.time() if now is None else now)
    with _EVENT_FIRST_DAY_CACHE_LOCK:
        first_day = _event_first_day_cache.get(identity)
    today_bucket = _event_bucket(period, today)
    if not size_due and first_day is not None and _event_bucket(period, first_day) == today_bucket:
        return None
    with events_path.open("rb") as handle:
        if not size_due:
            if first_day is None:
                first_line = handle.readline(64 * 1024)
                first_day = _event_line_day(first_line) if first_line.endswith(b"\n") else None
                if first_day is None:
                    return None
                with _EVENT_FIRST_DAY_CACHE_LOCK:
                    _event_first_day_cache = {identity: first_day}
            if _event_bucket(period, first_day) == today_bucket:
                return None
            tail_line = _tail_complete_line(handle, info.st_size)
            last_day = _event_line_day(tail_line) if tail_line is not None else None
            if last_day is None:
                return None
        else:
            tail_line = _tail_complete_line(
                handle, info.st_size, max_scan_bytes=STORAGE_LANE_SLICE_BYTES,
            )
            last_day = _event_line_day(tail_line) if tail_line is not None else None
            if last_day is None:
                # 单行超大或尾部残缺时仍必须按字节上限封存，取同口径的今日以免误过期。
                last_day = today
    if respect_deadline and event_maintenance_expired():
        return None
    segment_dir = event_segments_dir(events_path)
    ensure_private_dir(segment_dir)
    # 文件名仍使用源记录实际末日。旧版和现有按龄证明沿同一日期口径读取。
    target = _next_event_segment_target_unlocked(
        segment_dir, last_day, allow_unbounded=size_due, respect_deadline=respect_deadline,
    )
    if target is None or (respect_deadline and event_maintenance_expired()):
        return None
    # 沿用原追加的权限收紧，避免宽权限旧流被 rename 后跳过这一步。
    _tighten_private_file(events_path)
    os.rename(events_path, target)
    with _EVENT_FIRST_DAY_CACHE_LOCK:
        _event_first_day_cache = {
            key: value for key, value in _event_first_day_cache.items() if key != identity
        }
    return target


def maintain_due_event_rotation(
    events_path: Path, *, config, now: float | None = None, identity="", commit_gate=None,
) -> Path | None:
    """空闲维护沿原追加锁封存已到期或满额的活动段，保留原文件名与事件字节。"""
    if event_maintenance_expired():
        return None
    max_bytes = getattr(config, "cold_segment_max_bytes", None)
    period = getattr(config, "cold_segment_period", "day")
    minimum = min(max_bytes or EVENT_JSONL_SAME_DAY_ROTATE_BYTES, STORAGE_LANE_SLICE_BYTES)

    def eligible():
        try:
            info = events_path.lstat()
        except FileNotFoundError:
            return False
        return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size >= minimum
                and not event_segments_dir(events_path).is_symlink())

    if not eligible() or event_maintenance_expired():
        return None

    def seal():
        with locked_json_path(events_path, blocking=False):
            if event_maintenance_expired() or not eligible():
                return None
            sealed = rotate_event_jsonl_if_due_unlocked(
                events_path, period=period, max_bytes=max_bytes, respect_deadline=True, now=now,
            )
            if sealed is not None:
                write_event_segment_manifest_unlocked(sealed, identity)
            return sealed

    return seal() if commit_gate is None else commit_gate(seal)


# LLM: 默认追加自取锁不变；C内部append固定原events_path/已持原锁，维护仅由显式有界周期调用。
# 类用途: 统一登记事件和推进有限维护批次，不在单条写入时扫描或复制第二审计状态。
class LocalStoreEventMixin:

    # LLM: 由后台/显式维护入口调用，绝不从_record_event热路径调用；每批沿原文件锁串行，C须有当次scope。
    # 函数用途: 在有限批次内推进两万条稳态裁剪，返回真实累计量，不启动线程或自动VACUUM。
    def maintain_events(self, *, max_batches: int = 1, before: float | None = None,
                        dry_run: bool = False) -> dict[str, int | bool]:
        cutoff = time.time() if before is None else before
        result = {"ok": True, "dry_run": bool(dry_run), "selected": 0, "deleted_db": 0, "deleted_jsonl": 0}
        for _ in range(max(0, int(max_batches))):
            batch = self.prune_events_steady_state(before=cutoff, dry_run=dry_run)
            for key in ("selected", "deleted_db", "deleted_jsonl"):
                result[key] += batch[key]
            if dry_run or batch["deleted_db"] == 0:
                break
        return result

    def timeline(
        self,
        *,
        limit: int = 20,
        source_type: str | None = None,
        event_type: str | None = None,
    ) -> list[LocalTimelineItem]:

        if limit <= 0:
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if source_type:
            clauses.append("records.source_type = ?")
            params.append(source_type)
        if event_type:
            clauses.append("events.event_type = ?")
            params.append(event_type)
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    events.event_id,
                    events.event_type,
                    events.record_id,
                    events.payload_json,
                    events.created_at,
                    records.source_type,
                    records.source_id,
                    records.title
                FROM events
                LEFT JOIN records ON records.id = events.record_id
                {where}
                ORDER BY events.created_at DESC, events.seq DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        return [self._timeline_row(row) for row in rows]

    def record_event(
        self,
        event_type: str,
        *,
        record_id: str = "",
        payload: dict[str, Any] | None = None,
    ) -> LocalStoreEvent:
        """追加一条自定义审计事件。"""

        with self._connection() as conn:
            event = self._record_event(conn, event_type, record_id, payload or {})
            with local_store_stage("local_store_commit_ms"):
                conn.commit()
        return event

    # LLM: 事件先落 SQLite、再私有追加 JSONL（0600/0700）；两条通道用同一 event 构造，JSONL 失败不静默。
    # LLM: append_records仅内部同events_path原已持锁叶；默认仍原自取锁追加，SQL INSERT→JSONL→调用方commit顺序不变。
    # 函数用途: 用同一原事件构造登记SQL并追加JSONL，C只替换重复取锁的末叶。
    def _record_events(
        self,
        conn: sqlite3.Connection,
        entries: tuple[tuple[str, str, dict[str, Any]], ...],
        *,
        append_records=None,
    ) -> list[LocalStoreEvent]:
        events: list[LocalStoreEvent] = []
        records: list[dict[str, Any]] = []

        def sql_rows():
            for event_type, record_id, payload, *written_at in entries:
                event = LocalStoreEvent(
                    event_id=str(uuid.uuid4()),
                    event_type=event_type,
                    record_id=record_id,
                    payload=payload,
                    created_at=(*written_at, None)[0] or time.time(),
                )
                payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
                yield (event.event_id, event.event_type, event.record_id, payload_json, event.created_at)
                events.append(event)
                records.append({
                    "event_id": event.event_id,
                    "event_type": event.event_type,
                    "record_id": event.record_id,
                    "payload": event.payload,
                    "created_at": event.created_at,
                })

        with local_store_stage("local_store_event_sql_ms"):
            if entries:
                conn.executemany(
                    """
                    INSERT INTO events(event_id, event_type, record_id, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    sql_rows(),
                )
        # 私有追加：0600/0700，存量宽权限事件流水下次写入即收紧；内容逐字节不变。
        with local_store_stage("local_store_event_jsonl_ms"):
            if append_records is None:
                # 保持 SQL 写事务在先、JSONL 锁在后；封存和追加共用原锁，不能嵌套自取锁。
                with locked_json_path(self.events_path):
                    sealed = rotate_event_jsonl_if_due_unlocked(
                        self.events_path, **getattr(self, "_event_rotation_options", {}),
                    )
                    if sealed is not None:
                        # S2-1：仍在原锁内、追加之前，给刚封存的段写 manifest。
                        write_event_segment_manifest_unlocked(sealed, getattr(self, "_events_db_identity", ""))
                    append_private_jsonl_records_unlocked(self.events_path, records, sort_keys=True)
            else:
                append_records(self.events_path, records, sort_keys=True)
        return events

    def _record_event(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        record_id: str,
        payload: dict[str, Any],
        *,
        append_records=None,
    ) -> LocalStoreEvent:
        return self._record_events(
            conn,
            ((event_type, record_id, payload),),
            append_records=append_records,
        )[0]

    def _timeline_row(self, row: sqlite3.Row) -> LocalTimelineItem:
        payload = json.loads(row["payload_json"] or "{}")
        source_type = row["source_type"] or str(payload.get("source_type", ""))
        source_id = row["source_id"] or str(payload.get("source_id", ""))
        title = row["title"] or str(payload.get("title", ""))
        return LocalTimelineItem(
            event_id=row["event_id"],
            event_type=row["event_type"],
            record_id=row["record_id"],
            source_type=source_type,
            source_id=source_id,
            title=title,
            payload=payload,
            created_at=float(row["created_at"]),
        )
