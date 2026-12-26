from __future__ import annotations

"""把已提交的 Daily 经历投影进 owner 本地检索索引，读取时按 Daily 分片核对可见性。"""

# LLM: Daily 分片（memory/daily/YYYY-MM-DD.jsonl）是唯一权威；local.db 的 daily_event 行只是可删可重建的检索投影。
#   写入只在 Curator 四账本事务提交并放锁之后进行；读取时按日期分片核对事件仍在且正文一致，分片被删、改写或读不出时
#   立即隐藏投影行（不报错、不返回旧行）；维护节拍按游标有界清理孤儿行、按日期分片有界补建漏写或整库删除后的投影。
#   只读结构化字段，不解析正文语义。
# 模块用途: Daily 经历检索投影的写入、读取可见性核对与有界对账。

import hashlib
import json
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Iterable
from datetime import date
from pathlib import Path

from ..common.bounded_walk import directory_page
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cleanup_calendar import DAY_SECONDS
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from ..local_storage.records import LocalRecordInput
from .daily import (
    DailyMemoryEvent,
    DailyMemoryStoreCorruptError,
    _load_daily_unlocked,
    daily_memory_path,
)

DAILY_EVENT_SOURCE_TYPE = "daily_event"
# 一次读取核对最多打开的日期分片数：检索一页最多 20 条、翻看窗口最多 41 条，日期数不会更多。
DAILY_VISIBILITY_MAX_SHARD_FILES = 64
# 一次读取核对累计最多读取的 Daily 分片字节数；超出预算的命中按“无法核对”隐藏，不猜可见。
DAILY_VISIBILITY_MAX_BYTES = 16 * 1024 * 1024
# 维护节拍每轮最多核对的投影行数，超出部分下一轮从游标续查。
DAILY_INDEX_PRUNE_SLICE_ROWS = 64
# 维护节拍每轮最多补建的 Daily 日期分片数，超出部分下一轮从日期游标续补。
DAILY_INDEX_BACKFILL_SLICE_FILES = 4
# 核对一天的投影时每页读出的行数，同一维护片共用一次连接。
# measured: 12-22 本机一个账号一天最多 5,416 条，512 行一页是 11 次开库，原来一条开一次。
DAILY_INDEX_DAY_PAGE_ROWS = 512
# 引用只保留这些身份字段，不把引用里可能带的原话片段复制进索引元数据。
_REF_IDENTITY_KEYS = ("message_id", "thread_id", "role", "operation_id", "run_id", "event_id", "tool", "artifact_ref")
_SHARD_SUFFIX = ".jsonl"

_LOGGER = logging.getLogger(__name__)


# 函数用途: 拼出一条 Daily 经历进入检索索引的正文（摘要、决定、下一步）。
def daily_event_text(event: DailyMemoryEvent) -> str:
    return "\n".join(item for item in (event.summary, *event.decisions, *event.next_actions) if item)


# 函数用途: 只保留引用的结构化身份字段。
def _ref_identities(refs: Iterable[object]) -> list[dict[str, str]]:
    result = []
    for ref in refs:
        if isinstance(ref, dict):
            item = {key: ref[key] for key in _REF_IDENTITY_KEYS if isinstance(ref.get(key), str) and ref[key]}
            if item:
                result.append(item)
    return result


# LLM: Daily 的 event_id 只在同一日期分片内唯一（来源身份相同的事件可以出现在不同日期），所以投影行以
#   “日期:event_id”为来源身份；日期取事件实际所在分片（created_at 前 10 位，与 DailyMemoryStore 落盘同一规则）。
#   thread_id 让 around 翻看同会话记录。
# 函数用途: 把一条已提交的 Daily 经历转换成本地检索记录。
def daily_event_record(store: object, event: DailyMemoryEvent) -> LocalRecordInput:
    day = event.created_at[:10]
    source_id = f"{day}:{event.event_id}"
    metadata: dict[str, object] = {
        "event_id": event.event_id,
        "date": day,
        "refs": {
            "message_refs": _ref_identities(event.message_refs),
            "tool_refs": _ref_identities(event.tool_refs),
            "artifact_refs": _ref_identities(event.artifact_refs),
        },
    }
    if event.thread_id:
        metadata["thread_id"] = event.thread_id
    return LocalRecordInput(
        source_type=DAILY_EVENT_SOURCE_TYPE, source_id=source_id, title=event.event_type,
        content=daily_event_text(event), metadata=metadata, visibility="private",
        record_id=store.make_record_id(DAILY_EVENT_SOURCE_TYPE, source_id),
    )


# 函数用途: 判断投影行与这条经历应有的投影是否一致，没有行时为否。
def _row_is_current(row: dict[str, object] | None, record: LocalRecordInput) -> bool:
    return (row is not None and row["title"] == record.title
            and row["content_hash"] == hashlib.sha256(record.content.encode("utf-8")).hexdigest()
            and json.dumps(row["metadata"], sort_keys=True) == json.dumps(record.metadata, sort_keys=True))


# 函数用途: 从投影行元数据取出它声称对应的分片日期与事件编号，任一缺失返回空串。
def _projection_identity(metadata: object) -> tuple[str, str]:
    metadata = metadata if isinstance(metadata, dict) else {}
    event_id = metadata.get("event_id")
    return _shard_day(metadata.get("date")), event_id if isinstance(event_id, str) else ""


# 函数用途: 只接受标准 YYYY-MM-DD 日期，拒绝 fromisoformat 也认的紧凑写法，避免把坏元数据当成“分片已删”。
def _shard_day(value: object) -> str:
    day = value if isinstance(value, str) else ""
    try:
        return day if date.fromisoformat(day).isoformat() == day else ""
    except ValueError:
        return ""


# LLM: 不加锁直读（写入端整文件原子替换），不建目录不建锁文件；目录或分片是符号链接、不是普通文件、超出字节预算、
#   坏行或链断一律当“读不出”返回 None；分片不存在返回空表（事件确已不在）。第二个返回值是计入预算的字节数。
# 函数用途: 读一个日期分片里当前的全部经历，按 event_id 建表。
def _shard_events(daily_dir: Path, day: str, *, max_bytes: int) -> tuple[dict[str, DailyMemoryEvent] | None, int]:
    if not _shard_day(day):
        return None, 0
    try:
        if daily_dir.is_symlink():
            return None, 0
        path = daily_memory_path(daily_dir, day=day)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return {}, 0
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None, 0
        return {event.event_id: event for event in _load_daily_unlocked(path)}, int(info.st_size)
    except (OSError, TypeError, ValueError, OverflowError, RecursionError, DailyMemoryStoreCorruptError):
        return None, 0


# 函数用途: 判断一条检索行是否仍与 Daily 原件里的同一事件一致（类型与正文都要对上）。
def _projection_matches(event: DailyMemoryEvent | None, title: str, content: str) -> bool:
    return event is not None and event.event_type == title and daily_event_text(event) == content


# LLM: 非 daily_event 行原样保留；daily_event 行按日期分组、每个分片只读一次（分片数与总字节都有上限），
#   事件仍在且类型、正文一致才保留。分片读不出、超出预算或拿不到 Daily 目录时隐藏而不是猜可见。
# 函数用途: 过滤掉 Daily 权威已不存在或已改变的检索行，返回仍可展示的命中。
def visible_daily_hits(daily_dir: str | Path | None, hits: list) -> list:
    root = Path(daily_dir) if daily_dir else None
    shards: dict[str, dict[str, DailyMemoryEvent] | None] = {}
    remaining = DAILY_VISIBILITY_MAX_BYTES
    kept = []
    for hit in hits:
        if getattr(hit, "source_type", "") != DAILY_EVENT_SOURCE_TYPE:
            kept.append(hit)
            continue
        day, event_id = _projection_identity(hit.metadata)
        if day not in shards:
            if root is None or not day or len(shards) >= DAILY_VISIBILITY_MAX_SHARD_FILES or remaining <= 0:
                shards[day] = None
            else:
                shards[day], used = _shard_events(root, day, max_bytes=remaining)
                remaining -= used
        events = shards[day]
        event = events.get(event_id) if events is not None and hit.source_id == f"{day}:{event_id}" else None
        if _projection_matches(event, hit.title, hit.content):
            kept.append(hit)
    return kept


# 函数用途: 日记按整片原子替换。刚变化的目录不能证明一次核对覆盖了所有提交。
def _daily_generation(root):
    try:
        info = root.lstat()
    except FileNotFoundError:
        return ["absent"]
    if not stat.S_ISDIR(info.st_mode) or not cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns)):
        return None
    return list(cache_stat_signature(info))


# 函数用途: 校验同库保存的核对进度，只重建损坏的续点，不据此处理任何原件。
def _daily_progress(raw, root):
    if raw is None:
        return None
    try:
        body, digest = json.loads(raw)
        if hashlib.sha256(body.encode()).hexdigest() != digest:
            raise ValueError("续点校验不符")
        state = json.loads(body)
        if state["root"] != os.fspath(root.absolute()):
            return None
        # 旧进度没有记下读错的日期，不能沿用它的完成证明。
        if "deferred" not in state:
            return None
        cursor = state["backfill"]
        if (type(state["epoch"]) is not int or type(state["started"]) not in (int, float)
                or not isinstance(state["deferred"], dict)
                or not all(_shard_day(day) and isinstance(item["after"], str)
                           and (item["prune"] is None or item["prune"].startswith(day + ":"))
                           for day, item in state["deferred"].items())
                or state["stamp"] is not None and not isinstance(state["stamp"], list)
                or state["prune"] is not None and not isinstance(state["prune"], str)
                or cursor is not None and (
                    not isinstance(cursor["page"], dict) or type(cursor["last"]) is not bool
                    or not isinstance(cursor["after"], str) or not isinstance(cursor["days"], list)
                    or not all(_shard_day(day) for day in cursor["days"]))):
            raise ValueError("日记续点的日期或页位置无效")
        return state
    # keep: 派生进度损坏从第一页恢复，原始日记与已提交的投影都保留。
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        _LOGGER.warning("DAILY_INDEX_PROGRESS_INVALID path=%s error=%s，重新核对日记", root, exc)
        return None


# 类用途: 绑定 owner 的本地检索库与 Daily 目录，负责 daily_event 投影的写入与有界对账。
class DailyEventIndex:
    # 函数用途: 绑定唯一本地检索库和 Daily 权威目录；不读文件、不建目录。
    def __init__(self, local_store: object, daily_dir: str | Path) -> None:
        self.local_store = local_store
        self.daily_dir = Path(daily_dir)

    # LLM: 调用方保证 Curator 事务已提交且锁已释放；正文与元数据都没变时跳过写入（不让事件日志空转）。
    #   单条写失败只计数、不中断其余条目，也不回滚已提交的 Daily 事实；执行未结等其它异常照常上抛。
    # 函数用途: 把本轮提交的 Daily 经历写进检索索引，返回写入/跳过/失败计数。
    def index(self, events: Iterable[DailyMemoryEvent]) -> dict[str, int]:
        report = {"indexed": 0, "unchanged": 0, "failed": 0}
        for event in events:
            if not event.event_id:
                continue
            try:
                record = daily_event_record(self.local_store, event)
                if self.local_store.record_matches(record):
                    report["unchanged"] += 1
                    continue
                self.local_store.upsert_record(record)
                report["indexed"] += 1
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                report["failed"] += 1
                _LOGGER.warning("DAILY_EVENT_INDEX_WRITE_FAILED type=%s", type(exc).__name__)
        return report

    # LLM: 两段各自有界：先按 source_id 续页核对一页投影行（分片里事件已不存在的删、正文或元数据变了的重写、
    #   分片读不出的这轮跳过不删），再按日期游标补建几个分片里缺失或不一致的投影（漏写、删库重建都靠这一步自愈）。
    # 函数用途: 有界对账 Daily 原件与检索投影，返回核对、清理、补建计数及两段游标是否各自走完一圈。
    def maintain(
        self,
        *,
        max_rows: int = DAILY_INDEX_PRUNE_SLICE_ROWS,
        max_shards: int = DAILY_INDEX_BACKFILL_SLICE_FILES,
    ) -> dict[str, object]:
        report: dict[str, object] = {"checked": 0, "deleted": 0, "refreshed": 0, "unreadable": 0,
                                     "backfilled": 0, "shards": 0}
        with self.local_store.connection_batch():
            raw, epoch = self.local_store.daily_index_progress()
            progress = _daily_progress(raw, self.daily_dir)
            stamp, now = _daily_generation(self.daily_dir), time.time()
            deferred = progress["deferred"] if progress is not None else {}
            if progress is not None and progress["prune"] is None and progress["backfill"] is None:
                if (stamp is not None and progress["stamp"] == stamp and progress["epoch"] == epoch
                        and 0 <= now - progress["started"] < DAY_SECONDS):
                    if not progress["deferred"]:
                        return dict(report, prune_complete=True, backfill_complete=True)
                else:
                    progress = None
            if progress is None:
                progress = {"root": os.fspath(self.daily_dir.absolute()), "stamp": stamp, "epoch": epoch, "deferred": deferred,
                            "started": now, "prune": "", "backfill": {"page": {}, "days": [], "last": False, "after": ""}}
            row_limit, day_limit = max(1, int(max_rows)), max(1, int(max_shards))
            # 只处理上拍留下的日期，坏日不能挤占主游标，也不能在同一拍再次进队重读。
            due = list(deferred)[:day_limit]
            initial_prune = progress["prune"] == ""
            if progress["prune"] is not None:
                progress["prune"] = self._prune_page(progress["prune"], row_limit, report, deferred)
            if progress["backfill"] is not None:
                progress["backfill"] = self._backfill(progress["backfill"], day_limit, report, deferred)
            for day in due:
                self._resume_day(day, deferred, row_limit, report)
            report["prune_complete"] = progress["prune"] is None and not any(
                item["prune"] is not None for item in deferred.values())
            report["backfill_complete"] = progress["backfill"] is None and not deferred
            # 只扣本轮自己提交的写入。并发变化留给下一轮，不能把进行中的长扫描打回首页。
            progress["epoch"] += report["deleted"] + report["refreshed"] + report["backfilled"]
            if initial_prune and not report["checked"] and report["backfilled"] and progress["backfill"] is not None:
                progress["prune"] = ""
            body = json.dumps(progress)
            value = json.dumps([body, hashlib.sha256(body.encode()).hexdigest()])
            if value != raw:
                self.local_store.save_daily_index_progress(raw, value)
        return report

    # 函数用途: 核对一页 daily_event 投影行，删孤儿、刷新已变化的行。
    def _prune_page(self, after, limit, report, deferred):
        rows = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, after_source_id=after, limit=limit)
        self._check_rows(rows, report, deferred, {})
        return rows[-1]["source_id"] if len(rows) >= limit else None

    # 函数用途: 对主游标或单日续页核对投影，未读的日期只在日内重查。
    def _check_rows(self, rows, report, deferred, shards):
        report["checked"] += len(rows)
        for row in rows:
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            day, event_id = _projection_identity(metadata)
            if not day or not event_id:
                # 元数据坏到无法对应任何 Daily 事件的投影行只是坏派生数据，直接删除。
                if self.local_store.delete_record(row["id"]):
                    report["deleted"] += 1
                continue
            if day in deferred:
                if deferred[day]["prune"] is None:
                    deferred[day]["prune"] = day + ":"
                continue
            if day not in shards:
                shards[day] = _shard_events(self.daily_dir, day, max_bytes=DAILY_VISIBILITY_MAX_BYTES)[0]
            events = shards[day]
            if events is None:
                report["unreadable"] += 1
                deferred[day] = {"after": "", "prune": day + ":"}
                continue
            event = events.get(event_id) if row["source_id"] == f"{day}:{event_id}" else None
            if event is None:
                if self.local_store.delete_record(row["id"]):
                    report["deleted"] += 1
                continue
            record = daily_event_record(self.local_store, event)
            if not _row_is_current(row, record):
                self.local_store.upsert_record(record)
                report["refreshed"] += 1

    # 函数用途: 下一次例行维护只回看未读日期。长日按原页界轮转，永久坏日保留到下拍。
    def _resume_day(self, day, deferred, limit, report):
        cursor = deferred.pop(day)
        events = _shard_events(self.daily_dir, day, max_bytes=DAILY_VISIBILITY_MAX_BYTES)[0]
        report["shards"] += 1
        if events is None:
            report["unreadable"] += 1
            deferred[day] = cursor
            return
        if cursor["prune"] is not None:
            rows = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, after_source_id=cursor["prune"], limit=limit)
            rows = [row for row in rows if row["source_id"].startswith(day + ":")]
            self._check_rows(rows, report, deferred, {day: events})
            cursor["prune"] = rows[-1]["source_id"] if len(rows) == limit else None
        if self._fill_day(day, events, cursor, report) or cursor["prune"] is not None:
            deferred[day] = cursor

    # 函数用途: 一次只取当前分片中这一页事件的投影，不读取相邻日期或后续页。
    def _day_rows(self, day, event_ids):
        page = self.local_store.record_page(
            DAILY_EVENT_SOURCE_TYPE, source_ids=[f"{day}:{item}" for item in event_ids], limit=DAILY_INDEX_DAY_PAGE_ROWS,
        )
        return {row["source_id"]: row for row in page}

    # 函数用途: 主游标和未读日共用一页补建逻辑，已提交的记录不重写。
    def _fill_day(self, day, events, cursor, report):
        keys = sorted(key for key in events if key > cursor["after"])
        selected = keys[:DAILY_INDEX_DAY_PAGE_ROWS]
        if selected:
            current = self._day_rows(day, selected)
            pending = []
            for key in selected:
                record = daily_event_record(self.local_store, events[key])
                if not _row_is_current(current.get(record.source_id), record):
                    pending.append(record)
            if pending:
                self.local_store.upsert_records(pending)
                report["backfilled"] += len(pending)
            cursor["after"] = selected[-1]
        return len(selected) < len(keys)

    # 函数用途: 用原生目录续点和日内事件编号续补，坏分片不阻塞后续日期。
    def _backfill(self, cursor, limit, report, deferred):
        if not cursor["days"] and not cursor["last"]:
            if self.daily_dir.is_symlink() or not self.daily_dir.is_dir():
                return None
            names, cursor["page"], cursor["last"] = directory_page(
                self.daily_dir, (), cursor["page"], STORAGE_LANE_SLICE_ENTRIES, require_dir_fd=False,
            )
            cursor["days"] = sorted(day for name in names if name.endswith(_SHARD_SUFFIX)
                                    and (day := _shard_day(name[:-len(_SHARD_SUFFIX)])))
        for day in cursor["days"][:limit]:
            if day not in deferred:
                events = _shard_events(self.daily_dir, day, max_bytes=DAILY_VISIBILITY_MAX_BYTES)[0]
                report["shards"] += 1
                if events is None:
                    report["unreadable"] += 1
                    deferred[day] = {"after": "", "prune": None}
                elif self._fill_day(day, events, cursor, report):
                    return cursor
            cursor["days"].pop(0)
            cursor["after"] = ""
        return None if cursor["last"] and not cursor["days"] else cursor


__all__ = [
    "DAILY_EVENT_SOURCE_TYPE",
    "DailyEventIndex",
    "daily_event_record",
    "daily_event_text",
    "visible_daily_hits",
]
