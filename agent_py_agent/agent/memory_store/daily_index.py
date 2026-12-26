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

from ..common import step_looks
from ..common.bounded_walk import directory_page
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cleanup_calendar import DAY_SECONDS
from ..common.json_io import jsonl_lines
from ..common.nofollow_fs import (
    inspect_file_snapshot_beneath,
    read_bytes_snapshot_beneath,
    read_tail_snapshot_beneath,
)
from ..common.settled_files import settled_answer
from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_ENTRIES
from ..io.readonly_sqlite import readonly_sqlite_connection
from ..local_storage.maintenance import installed_daily_index
from ..local_storage.records import LocalRecordInput
from .daily import (
    DailyMemoryEvent,
    DailyMemoryStoreCorruptError,
    _load_daily_unlocked,
    _validate_daily_chain,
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


# 函数用途: 日记续点和分日摘要同样带校验，损坏的派生数据不能成为删改投影的依据。
def _pack(value):
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return json.dumps([body, hashlib.sha256(body.encode()).hexdigest()], ensure_ascii=False)


# 函数用途: 只解开校验通过的续点或分日摘要。
def _unpack(raw):
    body, digest = json.loads(raw)
    if hashlib.sha256(body.encode()).hexdigest() != digest:
        raise ValueError("日记续点校验不符")
    return json.loads(body)


# 函数用途: 检查长日暂存页的位置，只有当前日期尚未处理的页才保留正文。
def _valid_work(work):
    return work is None or (
        isinstance(work, dict) and isinstance(work["head"], dict)
        and isinstance(work["after"], str) and isinstance(work["pages"], list)
        and all(isinstance(key, str) and len(key) == 64 for key in work["pages"])
    )


# 函数用途: 校验同库保存的核对进度，只重建损坏的续点，不据此处理任何原件。
def _daily_progress(raw, root):
    if raw is None:
        return None
    try:
        state = _unpack(raw)
        if state["root"] != os.fspath(root.absolute()):
            return None
        # 旧进度没有记下读错的日期，也没有核实过的分日摘要。
        if "delta" not in state:
            return None
        cursor = state["backfill"]
        if (type(state["epoch"]) is not int or type(state["started"]) not in (int, float)
                or type(state["delta"]) is not bool or not isinstance(state["deferred"], dict)
                or not all(_shard_day(day) and _valid_work(work) for day, work in state["deferred"].items())
                or state["stamp"] is not None and not isinstance(state["stamp"], list)
                or state["prune"] is not None and not isinstance(state["prune"], str)
                or cursor is not None and (
                    not isinstance(cursor["page"], dict) or type(cursor["last"]) is not bool
                    or not _valid_work(cursor["work"]) or not isinstance(cursor["days"], list)
                    or not all(_shard_day(day) for day in cursor["days"]))):
            raise ValueError("日记续点的日期或页位置无效")
        return state
    # keep: 派生进度损坏从第一页恢复，原始日记与已提交的投影都保留。
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError) as exc:
        _LOGGER.warning("DAILY_INDEX_PROGRESS_INVALID path=%s error=%s，重新核对日记", root, exc)
        return None


# 函数用途: 这个检索库上一次整轮核对日记的结论。没记过日记答 None，还没走完或之后改过投影答空。
def _finished_round(database: Path, daily_dir: Path):
    # 函数用途: 只读一次，不建库、不补触发器。
    def look():
        with readonly_sqlite_connection(database, blocking=False, stable_wal_snapshot=True) as conn:
            installed = installed_daily_index(conn)
        if installed is None or installed[0] is None:
            return None
        progress = _daily_progress(installed[0], daily_dir)
        if (progress is None or progress["epoch"] != installed[1] or progress["deferred"]
                or progress["prune"] is not None or progress["backfill"] is not None):
            return ()
        return progress["stamp"], progress["started"]

    return settled_answer(f"daily.index:{database}", (database, f"{database}-wal"), look)


# LLM: 只给没有新输入的人省掉整套策展用，不写库也不建库。目录换代、投影被改、续点没走完、有读不出的日期、
#   原件在上次整轮核对开始之后动过，都答否，仍由原维护重做。
# 函数用途: 日记和它的检索投影上次已经整轮核对完，之后谁都没有动过。
def daily_index_settled(daily_dir: Path, databases: Iterable[Path]) -> bool:
    names = step_looks.names(daily_dir, limit=STORAGE_LANE_SLICE_ENTRIES)
    if not names:
        return True
    if len(names) > STORAGE_LANE_SLICE_ENTRIES:
        return False
    rounds = [_finished_round(path, daily_dir) for path in databases if step_looks.entry(path) is not None]
    rounds = [item for item in rounds if item is not None]
    if not rounds or not all(rounds):
        return False
    generation, days = _daily_generation(daily_dir), [step_looks.entry(daily_dir / name) for name in names if name.endswith(_SHARD_SUFFIX)]
    if generation is None or any(info is None or not stat.S_ISREG(info.st_mode) for info in days):
        return False
    # 就地改写不换目录代次，元数据时间也退不回去，据此认出手工改过的日记。
    changed = max((max(info.st_mtime, info.st_ctime) for info in days), default=0.0)
    return all(stamp == generation and changed < started for stamp, started in rounds)


# 函数用途: 只列举在途页的摘要，不把全部历史或日记正文装进进度行。
def _page_keys(progress):
    works = list(progress["deferred"].values())
    if progress["backfill"] is not None:
        works.append(progress["backfill"]["work"])
    return {"daily_index_page:" + key for work in works if work for key in work["pages"]}


# 类用途: 暂存已验过链但还没应用的检索页。页与续点一起提交，用完即删，不写新的文件。
class _DailySlice:
    # 函数用途: 记录本片开始时仍在用的页，以便提交时仅回收已消费的页。
    def __init__(self, store, state, delete_limit):
        self.store = store
        self.delete_limit = delete_limit
        self.before = _page_keys(state) if state is not None else None
        self.changes = {}
        self.removed = set()

    # 函数用途: 在原批次连接按主键读一个摘要或一页。
    def read(self, key):
        with self.store._connection() as conn:
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        return row[0] if row is not None else None

    # 函数用途: 只有仍持有同一进度时才落本片的页和续点。投影已提交但这里中断，重看时逐条比对去重。
    def save(self, raw, progress):
        value = _pack(progress)
        if raw == value and not self.changes and not self.removed:
            return
        live = _page_keys(progress)
        with self.store._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT value FROM metadata WHERE key='daily_index_progress'").fetchone()
            if (row[0] if row else None) != raw:
                return
            if self.before is None:
                # 进度丢失时只回收本库遗留的在途页，范围由元数据主键限定。
                conn.execute("DELETE FROM metadata WHERE key>='daily_index_page:' AND key<'daily_index_page;'")
            else:
                self.removed.update(self.before - live)
            conn.executemany("DELETE FROM metadata WHERE key=?", [(key,) for key in self.removed])
            conn.executemany("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",
                             [(key, data) for key, data in self.changes.items()
                              if not key.startswith("daily_index_page:") or key in live])
            self.store.save_daily_index_progress(raw, value)


# 函数用途: 与原读口一样只认物理换行，坏行、非对象、断链都使整天不可用。
def _daily_payloads(data):
    for number, line in enumerate(jsonl_lines(data.decode("utf-8")), start=1):
        if line.strip():
            payload = json.loads(line)
            if not isinstance(payload, dict):
                raise DailyMemoryStoreCorruptError(f"日记第 {number} 行不是对象")
            yield payload


# 函数用途: 只有越过粗时间窗口的文件身份才能跳过读取，刚写的文件仍须核实内容。
def _file_stamp(info):
    if cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns)):
        return list(cache_stat_signature(info))
    return None


# 函数用途: 用完整末行作续点边界。无换行的旧格式仍能整片读，但不从行中续接。
def _tail_anchor(content):
    if not content.endswith(b"\n"):
        return None
    tail = content[content.rfind(b"\n", 0, -1) + 1:]
    return [len(tail), hashlib.sha256(tail).hexdigest()]


# 函数用途: 首次整片摘要之后只合入新增的物理行，旧版改写时仍能复算整个已知前缀。
def _extend_digest(digest, suffix):
    for line in suffix.split(b"\n")[:-1]:
        digest = hashlib.sha256(bytes.fromhex(digest) + line + b"\n").hexdigest()
    return digest


# 函数用途: 无发布回执时不能猜是追加，原子换代也可能同时修改前面的记录。
def _same_prefix(head, content):
    if not head["anchor"] or len(content) < head["size"]:
        return False
    base, size = head["base"], head["size"]
    digest = hashlib.sha256(memoryview(content)[:base]).hexdigest()
    return content[size - 1] == 10 and _extend_digest(digest, content[base:size]) == head["digest"]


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
        published = []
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
                if len(published) < DAILY_INDEX_DAY_PAGE_ROWS:
                    published.append(event)
            except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
                report["failed"] += 1
                _LOGGER.warning("DAILY_EVENT_INDEX_WRITE_FAILED type=%s", type(exc).__name__)
        if published and not report["failed"] and report["indexed"] == len(published):
            try:
                self._note_published(published)
            # keep: 投影已经提交，未记下发布来源时由原变更号触发完整核对。
            except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
                _LOGGER.warning("DAILY_INDEX_PUBLICATION_UNRECORDED path=%s error=%s", self.daily_dir, exc)
        return report

    # 函数用途: 只认放锁后确实写进本库的顺序追加。并发改动、旧事件修订和漏写仍由原变更号唤醒。
    def _note_published(self, events):
        day = events[0].created_at[:10]
        with self.local_store.connection_batch():
            with self.local_store._connection() as conn:
                meta = dict(conn.execute("SELECT key,value FROM metadata WHERE key IN "
                                         "('daily_index_epoch','daily_index_progress')"))
            raw = meta.get("daily_index_progress")
            progress = _daily_progress(raw, self.daily_dir)
            if (progress is None or progress["prune"] is not None or progress["backfill"] is not None
                    or day in progress["deferred"] or meta.get("daily_index_epoch") != str(progress["epoch"] + len(events))):
                return
            batch = _DailySlice(self.local_store, progress, 0)
            head = self._head(day, progress, batch)
            if head is None:
                return
            ids = head["published"]
            if len(ids) + len(events) > DAILY_INDEX_DAY_PAGE_ROWS:
                return
            for event in events:
                if (event.created_at[:10] != day or event.sequence != head["sequence"] + len(ids) + 1
                        or event.previous_event_id != (ids[-1] if ids else head["last"])):
                    return
                ids.append(event.event_id)
            progress["epoch"] += len(events)
            progress["stamp"] = None
            batch.changes["daily_index_head:" + day] = _pack(head)
            batch.save(raw, progress)

    # 函数用途: 两个游标只在首次或每日核对时覆盖历史。目录换代优先检查变更日，投影被外部改动须重核。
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
            row_limit, day_limit = max(1, int(max_rows)), max(1, int(max_shards))
            batch = _DailySlice(self.local_store, progress, row_limit)
            stamp, now = _daily_generation(self.daily_dir), time.time()
            deferred = progress["deferred"] if progress is not None else {}
            if progress is None or (progress["prune"] is None and progress["backfill"] is None):
                delta = (progress is not None and progress["epoch"] == epoch
                         and 0 <= now - progress["started"] < DAY_SECONDS)
                if delta and stamp is not None and progress["stamp"] == stamp:
                    if not deferred:
                        return dict(report, prune_complete=True, backfill_complete=True)
                else:
                    progress = {"root": os.fspath(self.daily_dir.absolute()), "stamp": stamp, "epoch": epoch,
                                "delta": delta, "started": progress["started"] if delta else now, "deferred": deferred,
                                "prune": "", "backfill": {"page": {}, "days": [], "last": False, "work": None}}
            # 只处理上拍留下的日期，坏日不能挤占主游标，也不能在同一拍再次进队重读。
            due = list(deferred)[:day_limit]
            initial_prune = progress["prune"] == ""
            if progress["prune"] is not None:
                progress["prune"] = self._prune_page(progress, row_limit, batch, report)
            if progress["backfill"] is not None:
                progress["backfill"] = self._backfill(progress, day_limit, batch, report)
            for day in due:
                work = deferred.pop(day)
                remaining = self._reconcile_day(day, work, progress, batch, report)
                if remaining:
                    deferred[day] = remaining
            report["prune_complete"] = progress["prune"] is None
            report["backfill_complete"] = progress["backfill"] is None and not deferred
            # 只扣本轮自己提交的写入。并发变化留给下一轮，不能把进行中的长扫描打回首页。
            progress["epoch"] += report["deleted"] + report["refreshed"] + report["backfilled"]
            if initial_prune and not report["checked"] and report["backfilled"] and progress["backfill"] is not None:
                progress["prune"] = ""
            batch.save(raw, progress)
        return report

    # 函数用途: 清理坏身份和整天消失的投影。日期还在时只在补建游标处读一次正文，合并核对日内增删。
    def _prune_page(self, progress, limit, batch, report):
        rows = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, after_source_id=progress["prune"], limit=limit)
        report["checked"] = len(rows)
        present = {}
        after = None
        for row in rows:
            day, event_id = _projection_identity(row["metadata"])
            after = row["source_id"]
            if day and event_id and after == f"{day}:{event_id}":
                if day in progress["deferred"]:
                    continue
                if day not in present:
                    try:
                        present[day] = inspect_file_snapshot_beneath(self.daily_dir, (day + _SHARD_SUFFIX,)) is not None
                    # keep: 无法核实文件是否存在时保留原投影，登记日期交给下次维护重查。
                    except OSError as exc:
                        _LOGGER.warning("DAILY_INDEX_SHARD_UNREADABLE path=%s day=%s error=%s", self.daily_dir, day, exc)
                        progress["deferred"][day] = None
                        report["unreadable"] += 1
                        present[day] = True
                if present[day]:
                    # 已有完整核对且库内没有未知写入时，跳到这一天的编号上界。
                    if progress["delta"]:
                        after = day + ";"
                    continue
                # 整天删除再原样放回时，旧摘要已不能证明投影仍在。
                batch.removed.add("daily_index_head:" + day)
            if self.local_store.delete_record(row["id"]):
                report["deleted"] += 1
        return after if len(rows) == limit else None

    # 函数用途: 读取同一轮已核实的日期摘要，坏摘要只使这一日重新比对。
    def _head(self, day, progress, batch):
        raw = batch.read("daily_index_head:" + day)
        if raw is None or "daily_index_head:" + day in batch.removed:
            return None
        try:
            head = _unpack(raw)
            if (head["started"] == progress["started"] and head["root"] == progress["root"]
                    and type(head["size"]) is int and type(head["sequence"]) is int
                    and type(head["base"]) is int and 0 <= head["base"] <= head["size"] <= DAILY_VISIBILITY_MAX_BYTES
                    and (head["anchor"] is None or (type(head["anchor"][0]) is int
                         and 0 < head["anchor"][0] <= head["size"] and isinstance(head["anchor"][1], str)))
                    and isinstance(head["last"], str) and isinstance(head["digest"], str)
                    and isinstance(head["published"], list) and all(isinstance(key, str) for key in head["published"])):
                return head
        # keep: 摘要损坏按原日记重新核对，不据此删除任何原件。
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
            _LOGGER.warning("DAILY_INDEX_HEAD_INVALID path=%s day=%s error=%s", self.daily_dir, day, exc)
        return None

    # 函数用途: 续页重建的是投影参数，原始事件的校验和解析只在取得整片快照时进行。
    def _work_page(self, work, batch):
        if not work["pages"]:
            return []
        key = work["pages"].pop(0)
        body = batch.read("daily_index_page:" + key)
        if not isinstance(body, str) or hashlib.sha256(body.encode()).hexdigest() != key:
            raise ValueError("待补建页缺失或校验不符")
        return [LocalRecordInput(DAILY_EVENT_SOURCE_TYPE, source_id, title, content, metadata,
                                 record_id=self.local_store.make_record_id(DAILY_EVENT_SOURCE_TYPE, source_id))
                for source_id, title, content, metadata in json.loads(body)]

    # 函数用途: 整片通过校验后才暂存尚未处理的页，只保留检索投影本来就接收的字段。
    def _stage(self, records, work, batch):
        for start in range(0, len(records), DAILY_INDEX_DAY_PAGE_ROWS):
            page = records[start:start + DAILY_INDEX_DAY_PAGE_ROWS]
            body = json.dumps([(r.source_id, r.title, r.content, r.metadata) for r in page], ensure_ascii=False)
            key = hashlib.sha256(body.encode()).hexdigest()
            work["pages"].append(key)
            batch.changes["daily_index_page:" + key] = body

    # 函数用途: 一页按同一编号上界合并原件与投影，缺失的补上、不一致的刷新、多出的删除。
    def _apply_page(self, day, records, work, batch, report):
        after = work["after"]
        rows = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, after_source_id=after,
                                            limit=DAILY_INDEX_DAY_PAGE_ROWS)
        upper = day + ";"
        if len(rows) == DAILY_INDEX_DAY_PAGE_ROWS:
            upper = min(upper, rows[-1]["source_id"])
        if work["pages"]:
            upper = min(upper, records[-1].source_id)
        current = {row["source_id"]: row for row in rows
                   if row["source_id"] <= upper and row["source_id"].startswith(day + ":")}
        expected = {record.source_id for record in records}
        left = batch.delete_limit - report["deleted"]
        boundary = after
        for key in current:
            if key not in expected and "growth_stamp" not in work:
                if left <= 0:
                    upper = boundary
                    break
                left -= 1
            boundary = key
        pending = []
        rest = []
        for record in records:
            if record.source_id > upper:
                rest.append(record)
                continue
            row = current.pop(record.source_id, None)
            if not _row_is_current(row, record):
                pending.append(record)
                report["backfilled" if row is None else "refreshed"] += 1
        for key, row in current.items():
            if key <= upper and "growth_stamp" not in work and self.local_store.delete_record(row["id"]):
                report["deleted"] += 1
        if pending:
            self.local_store.upsert_records(pending)
        if rest:
            pages = work["pages"]
            work["pages"] = []
            self._stage(rest, work, batch)
            work["pages"].extend(pages)
        work["after"] = upper
        return upper < day + ";"

    # 函数用途: 只对同一文件代次续页，替换或暂存损坏只重建这一日。
    def _reconcile_day(self, day, work, progress, batch, report):
        report["shards"] += 1
        try:
            checked = inspect_file_snapshot_beneath(self.daily_dir, (day + _SHARD_SUFFIX,))
            stamp = _file_stamp(checked.stat) if checked is not None else ["absent"]
            head = self._head(day, progress, batch) if work is None else None
            if work is None and head and not head["published"] and stamp is not None and head["stamp"] == stamp:
                return None
            if (work is None and head and head["published"] and head["anchor"] and checked is not None
                    and head["size"] < checked.stat.st_size <= DAILY_VISIBILITY_MAX_BYTES
                    and self._published_tail(day, head, checked.stat.st_size, batch)):
                return None
            if work is not None and stamp is not None and work.get("growth_stamp", work["head"]["stamp"]) == stamp:
                records = self._work_page(work, batch)
            else:
                data = read_bytes_snapshot_beneath(self.daily_dir, (day + _SHARD_SUFFIX,),
                                                   max_bytes=DAILY_VISIBILITY_MAX_BYTES)
                content = data.content if data is not None else b""
                stamp = _file_stamp(data.stat) if data is not None else ["absent"]
                digest = hashlib.sha256(content).hexdigest()
                if work is not None and work["head"]["digest"] == digest:
                    records = self._work_page(work, batch)
                    work["head"]["stamp"] = stamp
                    work.pop("growth_stamp", None)
                elif work is not None and _same_prefix(work["head"], content):
                    # 旧页仍有效。新投影可能已先到，未读到新尾部时不能把它当孤项删掉。
                    work["growth_stamp"] = stamp
                    records = self._work_page(work, batch)
                else:
                    return self._start_day(day, content, stamp, digest, head, progress, batch, report)
        # keep: 这一天未核清，保留原投影和待核日期，其他日期仍可继续前进。
        except (OSError, TypeError, ValueError, KeyError, OverflowError, RecursionError, DailyMemoryStoreCorruptError) as exc:
            _LOGGER.warning("DAILY_INDEX_SHARD_UNREADABLE path=%s day=%s error=%s", self.daily_dir, day, exc)
            report["unreadable"] += 1
            progress["deferred"][day] = None
            return None
        if self._apply_page(day, records, work, batch, report):
            return work
        batch.changes["daily_index_head:" + day] = _pack(work["head"])
        if "growth_stamp" in work:
            progress["deferred"][day] = None
            progress["stamp"] = None
        return None

    # 函数用途: 本机发布前写者已在原锁内核对完整顺序链。只读上次末行及尾部，逐条核实本次提交的身份和投影。
    def _published_tail(self, day, head, size, batch):
        length, previous = head["anchor"]
        snapshot = read_tail_snapshot_beneath(self.daily_dir, (day + _SHARD_SUFFIX,),
                                              max_bytes=size - head["size"] + length)
        if snapshot is None or snapshot.stat.st_size != size:
            return False
        suffix = snapshot.content[length:]
        if not suffix.endswith(b"\n") or hashlib.sha256(snapshot.content[:length]).hexdigest() != previous:
            return False
        events = _validate_daily_chain(_daily_payloads(suffix), head["sequence"], head["last"])
        if [event.event_id for event in events] != head["published"]:
            return False
        records = self._records(day, events)
        rows = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, source_ids=[r.source_id for r in records],
                                            limit=DAILY_INDEX_DAY_PAGE_ROWS)
        current = {row["source_id"]: row for row in rows}
        if not all(_row_is_current(current.get(record.source_id), record) for record in records):
            return False
        head.update(size=size, anchor=_tail_anchor(suffix), stamp=_file_stamp(snapshot.stat), published=[],
                    sequence=events[-1].sequence, last=events[-1].event_id,
                    digest=_extend_digest(head["digest"], suffix))
        batch.changes["daily_index_head:" + day] = _pack(head)
        return True

    # 函数用途: 原子替换可同时改动旧行，先核实已见的字节前缀，再按序号和上一编号只解析新增行。
    def _start_day(self, day, content, stamp, digest, head, progress, batch, report):
        new_head = {"stamp": stamp, "size": len(content), "digest": digest, "published": [],
                    "base": len(content), "anchor": _tail_anchor(content),
                    "started": progress["started"], "root": progress["root"]}
        if head and _same_prefix(head, content):
            events = _validate_daily_chain(_daily_payloads(content[head["size"]:]), head["sequence"], head["last"])
            if (len(events) <= DAILY_INDEX_DAY_PAGE_ROWS
                    and [event.event_id for event in events[:len(head["published"])]] == head["published"]):
                records = self._records(day, events)
                if records:
                    found = self.local_store.record_page(DAILY_EVENT_SOURCE_TYPE, source_ids=[r.source_id for r in records],
                                                         limit=DAILY_INDEX_DAY_PAGE_ROWS)
                    known = {day + ":" + key for key in head["published"]}
                    if any(row["source_id"] not in known for row in found):
                        raise DailyMemoryStoreCorruptError("日记增量与已有事件重号")
                    current = {row["source_id"]: row for row in found}
                    missing = [r for r in records if not _row_is_current(current.get(r.source_id), r)]
                    if missing:
                        self.local_store.upsert_records(missing)
                        report["backfilled"] += len(missing)
                new_head.update(sequence=head["sequence"] + len(events),
                                last=events[-1].event_id if events else head["last"])
                batch.changes["daily_index_head:" + day] = _pack(new_head)
                return None
        events = _validate_daily_chain(_daily_payloads(content), 0, "")
        new_head.update(sequence=len(events), last=events[-1].event_id if events else "")
        records = self._records(day, events)
        work = {"head": new_head, "after": day + ":", "pages": []}
        self._stage(records[DAILY_INDEX_DAY_PAGE_ROWS:], work, batch)
        if self._apply_page(day, records[:DAILY_INDEX_DAY_PAGE_ROWS], work, batch, report):
            return work
        batch.changes["daily_index_head:" + day] = _pack(new_head)
        return None

    # 函数用途: 分片和记录日期必须一致，不允许跨日覆盖另一片的投影。
    def _records(self, day, events):
        if any(event.created_at[:10] != day for event in events):
            raise DailyMemoryStoreCorruptError("日记日期与分片不一致")
        return [daily_event_record(self.local_store, event) for event in sorted(events, key=lambda event: event.event_id)]

    # 函数用途: 目录按原生续点前进，长日只推进一页，未读日独立轮转。
    def _backfill(self, progress, limit, batch, report):
        cursor = progress["backfill"]
        if not cursor["days"] and not cursor["last"]:
            if self.daily_dir.is_symlink() or not self.daily_dir.is_dir():
                return None
            names, cursor["page"], cursor["last"] = directory_page(
                self.daily_dir, (), cursor["page"], STORAGE_LANE_SLICE_ENTRIES, require_dir_fd=False,
            )
            cursor["days"] = sorted(day for name in names if name.endswith(_SHARD_SUFFIX)
                                    and (day := _shard_day(name[:-len(_SHARD_SUFFIX)])))
        for day in cursor["days"][:limit]:
            if day not in progress["deferred"]:
                cursor["work"] = self._reconcile_day(day, cursor["work"], progress, batch, report)
                if cursor["work"] is not None:
                    return cursor
            cursor["days"].pop(0)
            cursor["work"] = None
        return None if cursor["last"] and not cursor["days"] else cursor


__all__ = [
    "DAILY_EVENT_SOURCE_TYPE",
    "DailyEventIndex",
    "daily_event_record",
    "daily_event_text",
    "visible_daily_hits",
]
