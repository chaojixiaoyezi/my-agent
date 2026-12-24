"""S5-1：按 owner 分片的活动请求索引与覆盖前沿。

权威仍是 requests/pending、processing、terminal 下的原 JSON。本索引只回答“哪些请求名可能属于这个 owner”，
状态读路径据此逐个核读本 owner 自己的原文件，不再扫描全机目录、不读别人的正文。表与就绪索引同库
（request-ready.sqlite3），入队的登记与确认复用就绪索引已有的两次写事务，不新增提交。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from contextvars import Context
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..io.bounded_directory import directory_generation
from ..runtime_db.recovery_guard import classify_sqlite_operational_error
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from .io import read_json_snapshot
from .recovery_pending_index import (
    ProjectionReadUnavailableError,
    directory_page,
    private_projection_connection,
    projection_file_stamp,
    projection_key,
)
from .request_owner_binding import frozen_request_owner
from .request_ready_schema import initialize_ready_index
from .request_ready_schema import ready_index_database as _database

_log = logging.getLogger(__name__)
_RETRYABLE = (OSError, ValueError, sqlite3.Error)
_READ_FAILURES = (OSError, ValueError, RuntimeError, sqlite3.Error, ProjectionReadUnavailableError)
ACTIVE_INDEX_READ_FAILURES = _READ_FAILURES
_TABLES = ("active_members", "active_frontiers", "active_intents", "active_coverage")
_FOLDERS = ("pending", "processing")
# B5A：判断一个名字是否还有热文件时的探测顺序。认领（pending→processing）夹在前两次之间必在 processing 看到；
#   重排队（processing→pending）夹在前两次之间必在第三次看到；只有前两次都缺失才走到第三次。
_HOT_PROBE_FOLDERS = ("pending", "processing", "pending")
# 后台重建每步最多转换的未决意图、清理核对的成员、以及触发停页的未登记正文读数（个）；与就绪索引分页一致。
_ACTIVE_INDEX_PAGE_ENTRIES_COUNT = 128
# 重建每步每轮最多翻的目录名字页数（页）；名字遍历不读正文，已是成员的 .json 也不读。
_ACTIVE_INDEX_STEP_DIRECTORY_PAGES_COUNT = 16
# 无热文件、无终态、无未决意图的孤儿成员（写入失败或终态已封存的遗留）保留多久才清理（秒）；远长于写者的锁内窗口。
_ACTIVE_INDEX_ORPHAN_MEMBER_SECONDS = 3600.0
# 读路径可以协助推进一步重建的缺口（索引缺失、本进程启动核对未完成）；前沿缺口与不可读只交后台。
ACTIVE_INDEX_ASSISTABLE_GAPS = frozenset({"STATUS_ACTIVE_INDEX_MISSING", "STATUS_ACTIVE_INDEX_REBUILDING"})
# 状态读撞上写者提交或检查点占锁时，有界阻塞重读一次的等待上限（秒）；无竞争时仍只走一次非阻塞读。
_ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS = 0.2
# 终态摘成员撞上写者提交或后台步占锁时，有界阻塞重试一次的等待上限（秒，B5B）；仍忙才交后台清理并唤醒它。
_ACTIVE_INDEX_FORGET_WAIT_SECONDS = 0.05
# Linux 每个启动核对最多持有一份目录流，进程总配额包含同步协助与后台核对。
_ACTIVE_INDEX_LINUX_SCAN_MAX_COUNT = 16
_LINUX_SCAN_CAPACITY = threading.BoundedSemaphore(_ACTIVE_INDEX_LINUX_SCAN_MAX_COUNT)
# 无调用的未完成目录流由进程内同一个清理计时器退休。
_ACTIVE_INDEX_LINUX_SCAN_IDLE_SECONDS = 30.0
_LINUX_SCAN_LOCK = threading.Lock()
_LINUX_IDLE_SCANS: OrderedDict[str, tuple[_LinuxActiveScan, float]] = OrderedDict()
_LINUX_SCAN_TIMER: threading.Timer | None = None
_STATE_LOCK = threading.Lock()
# 本进程各库的启动核对进度与后台线程；已有库在重启后必须重新核对，读者才认覆盖。
_PASSES: dict[str, _Pass] = {}
_LANES: dict[str, threading.Thread] = {}
_LANES_AGAIN: set[str] = set()


# 类用途: 记录本进程对一个库的启动核对游标（代次、目录序号、目录游标）与成员清理游标。
class _Pass:
    __slots__ = ("generation", "folder", "cookie", "done", "clean_after", "step_lock", "covered",
                 "empty_birth", "birth_checked", "sources")

    def __init__(self) -> None:
        self.generation, self.folder, self.cookie, self.done, self.clean_after = "", 0, "", False, ""
        # B5A：读者只看这一项——本进程已完成启动核对的代次（空串为未完成）。单次赋值发布、读者单次读取，
        #   3.14t 下也不会读到“新代次 + 旧完成标记”的半更新；其余游标只由持步锁的维护方读写。
        self.covered = ""
        self.empty_birth = self.birth_checked = ""
        self.sources = None
        self.step_lock = threading.Lock()


# 类用途: 一次只读快照得到的分片成员名、各分片提交前沿、缺口诊断码（空串表示已覆盖）与索引代次。
@dataclass(frozen=True)
class ActiveShardRead:
    names: tuple[str, ...]
    committed: tuple[int, ...]
    gap: str = ""
    generation: str = ""
    retryable: bool = False
    needs_stable_spool: bool = False


# LLM: 状态只在本进程内有效；键是库路径字面，不同拼写各算一份（只会多核对一轮，不会误判覆盖）。
# 函数用途: 取得（必要时登记）本进程对该库的启动核对状态。
def _pass_state(db_path: Path) -> _Pass:
    with _STATE_LOCK:
        key = str(db_path)
        state = _PASSES.get(key)
        if state is None:
            state = _PASSES[key] = _Pass()
        return state


# LLM: 分片键必须是状态范围匹配的“粗化”：凡 _stop_request_owner_matches(payload, scope) 为真的记录，
#   其分片一定在 status_scope_shards(scope) 之内。冻结 owner 按 owner 三元组；旧记录按状态匹配同口径的用户字段
#   （user_id → canonical_user_id → channel_user_id → metadata.user_id）。正文缺失或 owner 绑定损坏的记录
#   永远匹配不到任何会话，落到不会被状态读取的分片。
# 函数用途: 由请求正文求它所属的 owner 分片键。
def active_request_shard(payload: dict) -> str:
    if not isinstance(payload, dict) or not payload:
        return "unreadable:"
    try:
        owner = frozen_request_owner(payload)
    except DataCorruptionError:
        return "corrupt:"
    if owner is not None:
        return _owner_shard(owner)
    conversation = payload.get("conversation")
    conversation = conversation if isinstance(conversation, dict) else {}
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    user = str(payload.get("user_id") or conversation.get("canonical_user_id")
               or conversation.get("channel_user_id") or metadata.get("user_id") or "").strip()
    return "user:" + user


# LLM: 必须与 frozen_request_owner 的三元组同序同值，写者与读者两边都只经这里拼键。
# 函数用途: owner 身份的分片键（provider、owner_kind、owner_id 三元组）。
def owner_active_shard(owner) -> str:
    return "owner:" + json.dumps([owner.provider, owner.owner_kind, owner.owner_id],
                                 ensure_ascii=False, separators=(",", ":"))


_owner_shard = owner_active_shard


# LLM: 会话范围没有用户编号时旧记录可匹配任意用户，无法分片，返回 None，由调用方按缺口处理（绝不判空闲）。
# 函数用途: 求一个状态会话范围需要读取的分片键：冻结 owner 分片与旧记录用户分片。
def status_scope_shards(scope) -> tuple[str, ...] | None:
    if not scope.user_id:
        return None
    owner = getattr(scope, "resolved_owner", None)
    return ((_owner_shard(owner),) if owner is not None else ()) + ("user:" + scope.user_id,)


# LLM: 只查 sqlite_master，读写连接都可用；表不齐由调用方按缺失处理。
# 函数用途: 列出库里已存在的活动索引表名。
def _present_tables(db: sqlite3.Connection) -> set[str]:
    placeholders = ",".join("?" for _ in _TABLES)
    return {name for name, in db.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})", _TABLES)}


# LLM: 四张表成组出现；缺任何一张（库被删、表被清）都整组重建，覆盖标记归零并换新代次，读者据此回到未覆盖。
# 函数用途: 在调用方已打开的写连接里确保活动索引表存在，返回当前代次。
def _active_schema(db: sqlite3.Connection, *, creating_request: Path | None = None) -> str:
    present = _present_tables(db)
    if len(present) == len(_TABLES):
        row = db.execute("SELECT generation, complete FROM active_coverage WHERE id=1").fetchone()
        if row is not None:
            if creating_request is not None and not row[1]:
                return _certify_empty_birth(db, creating_request, row[0])
            return row[0]
    for name in sorted(present):
        db.execute(f"DROP TABLE {name}")
    db.execute("CREATE TABLE active_members(name TEXT PRIMARY KEY, shard TEXT NOT NULL, added_at REAL NOT NULL)")
    db.execute("CREATE INDEX active_members_shard ON active_members(shard, name)")
    db.execute("""CREATE TABLE active_frontiers(shard TEXT PRIMARY KEY,
                  committed INTEGER NOT NULL, applied INTEGER NOT NULL)""")
    db.execute("""CREATE TABLE active_intents(shard TEXT NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL,
                  PRIMARY KEY(shard, seq))""")
    db.execute("CREATE INDEX active_intents_name ON active_intents(name)")
    db.execute("""CREATE TABLE active_coverage(id INTEGER PRIMARY KEY CHECK(id=1),
                  complete INTEGER NOT NULL, generation TEXT NOT NULL, source_identity TEXT)""")
    generation = uuid.uuid4().hex
    db.execute("INSERT INTO active_coverage(id, complete, generation) VALUES(1, 0, ?)", (generation,))
    if creating_request is not None:
        return _certify_empty_birth(db, creating_request, generation)
    return generation


def _linux_coverage_row(db, *, migrate=False):
    try:
        return db.execute("SELECT complete, generation, source_identity FROM active_coverage WHERE id=1").fetchone()
    except sqlite3.OperationalError as exc:
        if (exc.sqlite_errorcode != sqlite3.SQLITE_ERROR or db.execute(
                "SELECT 1 FROM pragma_table_info('active_coverage') WHERE name='source_identity'").fetchone()):
            raise
        if migrate:
            db.execute("ALTER TABLE active_coverage ADD COLUMN source_identity TEXT")
        # 旧投影仍可提供冷候选，但没有可发布的目录覆盖证明。
        return db.execute("SELECT complete, generation, NULL FROM active_coverage WHERE id=1").fetchone()


def _certify_empty_birth(db, request: Path, generation: str) -> str:
    state = _pass_state(_database(request.parent))
    if state.birth_checked == generation:
        return generation
    state.birth_checked = generation
    # 就绪维护可先建表；只有未登记过任何成员且原目录确实为空时，首个写者才能发表初始覆盖。
    if (db.execute("SELECT 1 FROM active_members LIMIT 1").fetchone() is not None
            or db.execute("SELECT 1 FROM active_intents LIMIT 1").fetchone() is not None):
        return generation
    sources = _empty_hot_spool_at_birth(request.parent.parent)
    if sources is None:
        return generation
    if sys.platform.startswith("linux"):
        generation, _, _ = _bind_linux_source(db, generation, sources)
        state.birth_checked = generation
    db.execute("UPDATE active_coverage SET complete=1 WHERE id=1 AND generation=?", (generation,))
    # 读者只认 SQLite 中可见的同代记录；内存标记不代替写事务提交。
    state.empty_birth = generation
    return generation


def _empty_hot_spool_at_birth(spool: Path):
    """按固定页核实两个热目录在探测期间稳定，且没有待核对的旧件。"""
    folders = tuple(spool / name for name in _FOLDERS)
    try:
        before = tuple(directory_generation(folder) for folder in folders)
        for folder, identity in zip(folders, before, strict=True):
            if identity is None:
                continue
            with os.scandir(folder) as entries:
                for index, entry in enumerate(entries):
                    if index >= _ACTIVE_INDEX_PAGE_ENTRIES_COUNT or entry.name.endswith(".json"):
                        return None
        after = tuple(directory_generation(folder) for folder in folders)
        if after == before:
            return tuple(identity[:2] if identity is not None else None for identity in before)
    except OSError:
        pass
    return None


def active_spool_is_known_empty(inbox: Path) -> bool:
    """以首次索引写入同一份有界证明确认尚无热请求原件。"""
    if kept_files.active_dir(inbox) is not None:
        return (kept_files.count_dir(inbox, "*.json") == 0
                and kept_files.count_dir(inbox.with_name("processing"), "*.json") == 0)
    return _empty_hot_spool_at_birth(inbox.parent) is not None


# LLM: 本模块可能先于就绪索引建库（重建、直接新建 processing 记录），必须先按就绪索引自己的口径建好它的表，
#   否则就绪维护车道的只读快路径会撞上缺表。
# 函数用途: 在新开的写连接上确保就绪索引与活动索引两组表都存在，返回活动索引代次。
def _ensure_schemas(db: sqlite3.Connection) -> str:
    initialize_ready_index(db)
    return _active_schema(db)


# LLM: 必须在调用方的写事务里执行，与该事务的其余登记一同提交或一同回滚。
# 函数用途: 规范提交前沿 +1 并返回新序号（每个分片一行，不存在全局计数器）。
def _next_seq(db: sqlite3.Connection, shard: str) -> int:
    db.execute("INSERT INTO active_frontiers VALUES(?, 0, 0) ON CONFLICT(shard) DO NOTHING", (shard,))
    db.execute("UPDATE active_frontiers SET committed=committed+1 WHERE shard=?", (shard,))
    return db.execute("SELECT committed FROM active_frontiers WHERE shard=?", (shard,)).fetchone()[0]


# LLM: 乱序应用也只推进连续前缀；在删除或新增意图的同一事务里调用。
# 函数用途: 把已应用前沿推进到最早未决意图之前的连续前缀；没有未决意图时等于提交前沿。
def _advance(db: sqlite3.Connection, shard: str) -> None:
    db.execute("""UPDATE active_frontiers SET applied=COALESCE(
        (SELECT MIN(seq) FROM active_intents WHERE shard=?) - 1, committed) WHERE shard=?""", (shard, shard))


# LLM: 成员只增不减（删除只走 _forget_finished 的终态/孤儿证明）；新加入或换分片时推进该分片前沿，
#   读者核读前后比对提交前沿，借此看见核读期间新加入的名字。
# 函数用途: 把请求名并入 owner 分片成员。
def _adopt(db: sqlite3.Connection, name: str, shard: str) -> None:
    row = db.execute("SELECT shard FROM active_members WHERE name=?", (name,)).fetchone()
    if row is not None and row[0] == shard:
        return
    db.execute("""INSERT INTO active_members VALUES(?,?,?)
        ON CONFLICT(name) DO UPDATE SET shard=excluded.shard, added_at=excluded.added_at""",
               (name, shard, time.time()))
    _next_seq(db, shard)
    _advance(db, shard)


# LLM: 必须在 canonical 写入之前、与就绪索引脏登记同一写事务提交；提交失败时原写入不得进行（调用方原样上抛）。
#   意图行即“规范提交前沿已推进、投影尚未应用”的持久证据：写者崩溃或确认失败时它留下来，读者见缺口不判空闲。
#   B5A：票据带登记时的索引代次，确认时据此认出“表已重建、本意图已随旧表消失”。
# 函数用途: 为一次可能让请求名加入 owner 分片的写入登记意图，返回 (分片, 序号, 代次)。
def register_active_intent(db: sqlite3.Connection, path: Path, payload: dict) -> tuple[str, int, str]:
    generation = _active_schema(db, creating_request=path)
    shard = active_request_shard(payload)
    seq = _next_seq(db, shard)
    db.execute("INSERT INTO active_intents VALUES(?,?,?)", (shard, seq, path.name))
    return shard, seq, generation


# LLM: 原写入之后调用；只删本写者自己的意图（别的写者的意图保留），并无条件并入成员（超集安全，读者逐个核原文件）。
#   表若在两次事务之间丢失则按新代次重建，成员照常写入，覆盖由重建决定。B5A：代次变了说明本意图已随旧表消失，
#   新代里同分片同序号可能是别的写者的意图，不能删。目录换代保留的旧意图由核对步骤按原顺序消费。
# 函数用途: 应用一次已登记的写入：删除本意图、并入成员、推进已应用前沿。
def resolve_active_intent(db: sqlite3.Connection, path: Path, intent: tuple[str, int, str], payload: dict) -> None:
    generation = _active_schema(db)
    shard, seq, registered = intent
    if registered == generation:
        db.execute("DELETE FROM active_intents WHERE shard=? AND seq=?", (shard, seq))
    _adopt(db, path.name, active_request_shard(payload))
    _advance(db, shard)


# LLM: 就绪索引每发布一行（含维护车道发现的外部投递）都同事务调用：外部投递在派发方能看见它的同一时刻
#   成为该 owner 的规范成员；派发方看不见之前，它对任何会话都不算已受理。
# 函数用途: 把就绪索引刚发布的请求名并入 owner 分片。
def adopt_active_request(db: sqlite3.Connection, path: Path, payload: dict) -> None:
    adopt_active_requests(db, ((path, payload),))


def adopt_active_requests(db: sqlite3.Connection, requests) -> None:
    # 整批与就绪发表共用一笔事务，表及代次只需核验一次。
    _active_schema(db)
    for path, payload in requests:
        _adopt(db, path.name, active_request_shard(payload))


# LLM: 只拦 requests/processing/*.json 的“新建”写（原文件不存在，调用方持该文件的 JSON 锁）；更新沿既有成员资格，
#   不新增事务。登记失败原样上抛、原写入不进行；确认失败留下意图并唤醒后台重建。
# 函数用途: 为直接新建 processing 记录的写入登记并应用活动索引意图。
@contextmanager
def processing_active_change(path: Path, payload: dict, *, blocking: bool = True, deadline: float | None = None):
    if (path.suffix != ".json" or path.parent.name != "processing" or path.parent.parent.name != "requests"
            or not isinstance(payload, dict) or kept_files.active_ref(path) is not None
            or projection_file_stamp(path) != "missing"):
        yield
        return
    inbox = path.parent.with_name("pending")
    with private_projection_connection(_database(inbox), blocking=blocking, deadline=deadline) as db:
        _ensure_schemas(db)
        intent = register_active_intent(db, path, payload)
    yield
    try:
        with private_projection_connection(_database(inbox), blocking=blocking, deadline=deadline) as db:
            resolve_active_intent(db, path, intent, payload)
    except _RETRYABLE:
        _log.debug("Gateway active index confirmation deferred for %s", path.name, exc_info=True)
        wake_active_index(inbox)


# LLM: 在写事务内调用；删除前复核热文件都不在、无未决意图，且（终态在 或 成员已超孤儿时限）。
#   写者的意图先于 canonical 写入提交，所以“无未决意图”保证没有已登记写者正要重新建出这个名字。
#   B5A：热文件按 pending→processing→pending 探测；登记没成功的重排队搬运夹在前两次之间也不会被当成已结束。
# 函数用途: 已结束请求移出 owner 成员，返回是否删除。
def _forget_finished(db: sqlite3.Connection, inbox: Path, name: str, *, now: float) -> bool:
    row = db.execute("SELECT added_at FROM active_members WHERE name=?", (name,)).fetchone()
    if row is None:
        return False
    if any(projection_file_stamp(inbox.parent / folder / name) != "missing" for folder in _HOT_PROBE_FOLDERS):
        return False
    finished = projection_file_stamp(inbox.parent / "terminal" / name) != "missing"
    if not finished and now - float(row[0]) < _ACTIVE_INDEX_ORPHAN_MEMBER_SECONDS:
        return False
    return bool(db.execute("""DELETE FROM active_members WHERE name=?
        AND NOT EXISTS (SELECT 1 FROM active_intents WHERE name=?)""", (name, name)).rowcount)


# LLM: 尽力而为：库不存在就不建库；非阻塞取写锁，忙或出错留给后台清理。B5A：留给后台时立即唤醒它——没有常驻的
#   周期清理，已结束成员若一直无人清理，会把该 owner 的分片撑过读上限而让状态永远未知。
#   B5B：非阻塞一次撞上忙（别的写者提交、后台一步占锁）时，按 _ACTIVE_INDEX_FORGET_WAIT_SECONDS 的绝对截止阻塞重试
#   一次，仍忙或出错才交后台并唤醒——普通提交冲突不再每次起一条后台线程或重排一轮全表清理。调用方都不持有本库的锁。
# 函数用途: 终态提交移除热文件后，把已结束请求从 owner 成员里摘掉，保持读路径 O(在途条目)。
def forget_finished_active_request(inbox: Path, name: str) -> None:
    if kept_files.active_dir(inbox) is not None:
        return
    db_path = _database(inbox)
    try:
        if projection_file_stamp(db_path) == "missing":
            return
        try:
            _forget_finished_once(db_path, inbox, name, deadline=None)
        except BlockingIOError:
            _forget_finished_once(db_path, inbox, name,
                                  deadline=time.monotonic() + _ACTIVE_INDEX_FORGET_WAIT_SECONDS)
    except _RETRYABLE:
        _log.debug("Gateway active index cleanup deferred for %s", name, exc_info=True)
        wake_active_index_after_failure(inbox)


# 函数用途: 在一次写事务里摘掉一个已结束成员；deadline 为 None 时非阻塞取锁，否则阻塞到该绝对截止。
def _forget_finished_once(db_path: Path, inbox: Path, name: str, *, deadline: float | None) -> None:
    with private_projection_connection(db_path, blocking=deadline is not None, deadline=deadline) as db:
        if len(_present_tables(db)) == len(_TABLES):
            _forget_finished(db, inbox, name, now=time.time())


# LLM: S5-1b：先非阻塞读一次（无竞争时与原路径相同）；只读打开或查询撞上写者提交、检查点占锁而不可读时，按
#   _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS 的绝对截止阻塞重读一次。仍不可读照旧给缺口码，绝不判空闲。
# 函数用途: 读取若干 owner 分片的成员名与提交前沿；未覆盖时给出缺口诊断码。
def _kept_active_frontiers(inbox: Path, shards: tuple[str, ...]) -> tuple[str, tuple[int, ...]]:
    processing = inbox.with_name("processing")
    t_pending = kept_files.change_token(inbox)
    t_processing = kept_files.change_token(processing)
    db_stat = os.stat(kept_files.db_path_for_root(inbox.parents[1], "gateway"))
    gen = f"kept:{db_stat.st_dev}:{db_stat.st_ino}"
    seq = (0 if t_pending is None else t_pending) + (0 if t_processing is None else t_processing)
    return gen, (seq,) * len(shards)


def read_active_shards(inbox: Path, shards: tuple[str, ...], *, limit: int | None = None,
                       include_pending: bool = False, include_cold: bool = False,
                       stop_deadline: float | None = None) -> ActiveShardRead:
    """停止可保留已持久化的旧成员作候选，启动核对前仍保留覆盖缺口。"""
    if kept_files.active_dir(inbox) is not None:
        from .request_ready_index import kept_lookup_snapshot

        try:
            generation, frontiers = _kept_active_frontiers(inbox, shards)
            with kept_lookup_snapshot(inbox.parents[1]) as (db, source):
                if db.execute(source + "SELECT 1 FROM gateway_record_lookup WHERE shard='unreadable:' LIMIT 1").fetchone():
                    return ActiveShardRead((), frontiers, "STATUS_ACTIVE_INDEX_UNREADABLE", generation)
                binds = ",".join("?" for _ in shards)
                sql = source + f"SELECT DISTINCT key FROM gateway_record_lookup WHERE shard IN ({binds}) ORDER BY key"
                rows = (db.execute(sql, shards) if limit is None
                        else db.execute(sql + " LIMIT ?", (*shards, limit + 1)))
                names = tuple(name for name, in rows)
        except _READ_FAILURES:
            return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_UNREADABLE")
        return ActiveShardRead(names, frontiers, "", generation=generation)
    view = _read_active_shards(inbox, shards, limit=limit, deadline=None, include_pending=include_pending,
                               include_cold=include_cold)
    if stop_deadline is None:
        if view.gap != "STATUS_ACTIVE_INDEX_UNREADABLE":
            return view
        return _read_active_shards(inbox, shards, limit=limit, include_pending=include_pending, include_cold=include_cold,
                                   deadline=time.monotonic() + _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS)
    # 首次冻结尚无可用快照，在原预算内等待短争用或写前意图落到单页内。
    generation = view.generation
    while view.retryable and time.monotonic() < stop_deadline:
        view = _read_active_shards(inbox, shards, limit=limit, deadline=stop_deadline, include_pending=include_pending,
                                   include_cold=include_cold)
        if generation and view.generation and generation != view.generation:
            return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_FRONTIER_GAP")
        generation = generation or view.generation
        if view.retryable and (remaining := stop_deadline - time.monotonic()) > 0:
            # 即时拒绝和未结意图均沿原读间隔让出，避免连续扫描。
            time.sleep(min(remaining, _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS))
    return view


# LLM: 一次只读快照内依次核：表齐全、覆盖完成且该代次已被本进程启动核对过、每个分片提交前沿等于已应用前沿，
#   才返回成员名；否则只给缺口码。只读这些分片的索引行，不读任何请求正文。deadline 为 None 时非阻塞，
#   否则阻塞到该绝对截止（锁等待与 SQLite 忙等共用）。
# 函数用途: 按给定截止做一次活动索引分片快照读。
def _read_active_shards(inbox: Path, shards: tuple[str, ...], *, limit: int | None,
                        deadline: float | None, include_pending: bool, include_cold: bool) -> ActiveShardRead:
    placeholders = ",".join("?" for _ in shards)
    db_path = _database(inbox)
    try:
        with private_projection_connection(db_path, blocking=deadline is not None, deadline=deadline,
                                           read_only=True) as db:
            db.execute("BEGIN").close()
            try:
                if len(_present_tables(db)) != len(_TABLES):
                    return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_MISSING")
                linux = sys.platform.startswith("linux")
                if linux:
                    complete, generation, source = _linux_coverage_row(db) or (0, "", None)
                else:
                    complete, generation = db.execute(
                        "SELECT complete, generation FROM active_coverage WHERE id=1").fetchone() or (0, "")
                    source = None
                state = _pass_state(db_path)
                source_matches = not linux or _matches_source(inbox, source)
                cold = not complete or not source_matches or generation not in (state.covered, state.empty_birth)
                if not generation or (cold and not include_cold):
                    return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_REBUILDING")
                frontiers = {shard: (committed, applied) for shard, committed, applied in db.execute(
                    f"SELECT shard, committed, applied FROM active_frontiers WHERE shard IN ({placeholders})", shards)}
                committed = tuple(frontiers.get(shard, (0, 0))[0] for shard in shards)
                pending = any(done != applied for done, applied in frontiers.values())
                if pending and not include_pending:
                    return ActiveShardRead((), committed, "STATUS_ACTIVE_INDEX_FRONTIER_GAP")
                # 先用 (shard, name) 的顺序逐分片限页，再合并为全局前缀。
                members = []
                for shard in dict.fromkeys(shards):
                    rows = (
                        db.execute("SELECT name FROM active_members WHERE shard=? ORDER BY name", (shard,))
                        if limit is None
                        else db.execute(
                            "SELECT name FROM active_members WHERE shard=? ORDER BY name LIMIT ?",
                            (shard, limit + 1),
                        )
                    )
                    members.extend(name for name, in rows)
                ordered = sorted(members)
                names = tuple(ordered if limit is None else ordered[:limit + 1])
                if pending and (limit is None or len(names) <= limit):
                    # 仅停止完整性复核与车道准入读取消费这个超集。意图在给定上限时同样按行数限页。
                    intent_rows = (
                        db.execute(f"SELECT name FROM active_intents WHERE shard IN ({placeholders})", shards)
                        if limit is None
                        else db.execute(
                            f"SELECT name FROM active_intents WHERE shard IN ({placeholders}) LIMIT ?",
                            (*shards, limit + 1),
                        )
                    )
                    intents = [name for name, in intent_rows]
                    if limit is not None and len(intents) > limit:
                        return ActiveShardRead((), committed, "STATUS_ACTIVE_INDEX_FRONTIER_GAP", generation,
                                               retryable=True)
                    merged = sorted(set(names).union(intents))
                    names = tuple(merged if limit is None else merged[:limit + 1])
                if not complete and (not names or not any(committed)):
                    # 代次编号本身不能证明在这个范围已经登记过原件或写前意图。
                    return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_REBUILDING")
                if not cold and linux and not _matches_source(inbox, source):
                    if not include_cold:
                        return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_REBUILDING")
                    cold, source_matches = True, False
            finally:
                db.rollback()
    except _READ_FAILURES as error:
        if _database_missing(error, db_path):
            return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_MISSING")
        retryable = ((isinstance(error, ProjectionReadUnavailableError) and error.retryable)
                     or classify_sqlite_operational_error(error) == "bounded_backoff")
        return ActiveShardRead((), (), "STATUS_ACTIVE_INDEX_UNREADABLE", retryable=retryable)
    # 停止可冻结上一代覆盖内的原成员与写前意图；启动核对实际完成前仍是缺口。
    return ActiveShardRead(names, committed, "STATUS_ACTIVE_INDEX_REBUILDING" if cold else "", generation,
                           needs_stable_spool=not complete or not source_matches)


# LLM: 只有“库不存在”才算缺失（可协助重建）；其余打开失败一律按不可读处理，绝不判空闲。
# 函数用途: 判断只读打开失败是否只是库文件不存在（异常口径同 waiting_history_page，另直接核库路径）。
def _database_missing(error: BaseException, db_path: Path) -> bool:
    return (isinstance(error, FileNotFoundError)
            or getattr(error, "reason", "") == "projection_file_missing"
            or isinstance(error.__cause__, FileNotFoundError)
            or projection_file_stamp(db_path) == "missing")


# LLM: 只读；先非阻塞读，读不到时按 _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS 有界阻塞重读一次（S5-1b）。
#   返回 None 时调用方必须当作前沿已变（不能当作未变）。B5A：连同索引代次一起返回，重建后数值碰巧相等也不算未变。
# 函数用途: 复读索引代次与若干分片的提交前沿（核读原文件之后的比对用）；读不到返回 None。
def read_active_frontiers(inbox: Path, shards: tuple[str, ...]) -> tuple[str, tuple[int, ...]] | None:
    if kept_files.active_dir(inbox) is not None:
        try:
            return _kept_active_frontiers(inbox, shards)
        except _READ_FAILURES:  # keep: unreadable frontier returns None so caller treats active index as changed
            return None
    frontiers = _read_active_frontiers(inbox, shards, deadline=None)
    if frontiers is not None:
        return frontiers
    return _read_active_frontiers(inbox, shards, deadline=time.monotonic() + _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS)


# LLM: deadline 为 None 时非阻塞，否则阻塞到该绝对截止；任何读失败都返回 None。代次与前沿在同一只读快照里读。
# 函数用途: 按给定截止做一次代次与分片提交前沿读。
def _read_active_frontiers(inbox: Path, shards: tuple[str, ...], *,
                           deadline: float | None) -> tuple[str, tuple[int, ...]] | None:
    placeholders = ",".join("?" for _ in shards)
    linux = sys.platform.startswith("linux")
    source_field = "source_identity" if linux else "NULL"
    try:
        with private_projection_connection(_database(inbox), blocking=deadline is not None, deadline=deadline,
                                           read_only=True) as db:
            rows = db.execute(f"""SELECT generation, shard, committed, {source_field} FROM active_coverage
                LEFT JOIN active_frontiers ON shard IN ({placeholders}) WHERE id=1""", shards).fetchall()
            if not rows or (linux and not _matches_source(inbox, rows[0][3])):
                return None
            generation = rows[0][0]
            frontiers = {shard: committed for _, shard, committed, _ in rows}
    except _READ_FAILURES:
        return None
    return generation, tuple(frontiers.get(shard, 0) for shard in shards)


# LLM: 只认能作投影键的 .json 名；锁、分块、临时文件与子目录名一律不是候选。
# 函数用途: 判断目录项名能否作为请求投影键。
def _valid_leaf(name: str) -> bool:
    try:
        projection_key(name)
    except ValueError:
        return False
    return name.endswith(".json")


def _unregistered_members(db, inbox, directory, names, *, verify_existing=False):
    candidates = tuple(name for name in names if _valid_leaf(name))
    members = set()
    if candidates and not verify_existing:
        placeholders = ",".join("?" for _ in candidates)
        members = {name for name, in db.execute(
            f"SELECT name FROM active_members WHERE name IN ({placeholders})", candidates)}
    observed = {}
    for name in candidates:
        if name in members:
            continue
        report = read_json_snapshot(directory / name, context="gateway.active_index.rebuild",
                                    trusted_root=inbox.parent.parent)
        if report.lock_busy or report.transient:
            return None
        if report.load_error is None and not report.payload:
            continue  # 已被移走或删除
        observed[name] = active_request_shard(report.payload if report.load_error is None else {})
    return observed


def _source_identities(inbox):
    identities = [directory_generation(inbox.parent / folder) for folder in _FOLDERS]
    return tuple(identity[:2] if identity is not None else None for identity in identities)


def _source_stamp(sources):
    return json.dumps(sources, separators=(",", ":"))


def _matches_source(inbox, source):
    return source is not None and source == _source_stamp(_source_identities(inbox))


def _bind_linux_source(db, generation, sources):
    """目录换代与覆盖失效同事务发布，使跨进程读者也看到新的索引代次。"""
    complete, _, previous = _linux_coverage_row(db, migrate=True)
    current = _source_stamp(sources)
    if previous == current:
        return generation, False, bool(complete)
    next_generation = uuid.uuid4().hex if previous is not None else generation
    db.execute("""UPDATE active_coverage SET complete=0, generation=?, source_identity=?
                  WHERE id=1 AND generation=?""", (next_generation, current, generation))
    return next_generation, True, False


class _LinuxScanSourceChanged(BlockingIOError):
    """路径与实际打开的目录代次不一致，需要重新打开核对。"""


class _LinuxActiveScan:
    """目录位置绑定当前打开的目录流；原始页在事务确认后才移除。"""

    def __init__(self, inbox):
        self.inbox = inbox
        self.identity = object()
        self.sources = self.generation = None
        self.folder = self.committed_pages = 0
        self.entries = None
        self.pages = deque()

    def close(self):
        entries, self.entries = self.entries, None
        if entries is not None:
            entries.close()

    def reset(self, generation, sources):
        self.close()
        self.pages.clear()
        self.folder = 0
        self.generation, self.sources = generation, sources

    def page(self, index):
        if index < len(self.pages):
            return self.pages[index]
        folder = self.folder
        identity = self.sources[folder]
        if identity is None:
            names = ()
        else:
            if self.entries is None:
                try:
                    fd = open_directory_beneath(self.inbox.parent, (_FOLDERS[folder],), require_dir_fd=True)
                except FileNotFoundError as exc:
                    raise _LinuxScanSourceChanged("Gateway active index source disappeared while opening") from exc
                try:
                    info = os.fstat(fd)
                    if (info.st_dev, info.st_ino) != identity:
                        raise _LinuxScanSourceChanged("Gateway active index source changed before reading its directory")
                    self.entries = os.scandir(fd)
                finally:
                    os.close(fd)
            try:
                names = tuple(entry.name for entry in islice(self.entries, _ACTIVE_INDEX_PAGE_ENTRIES_COUNT))
            except BaseException:
                # scandir 失败前可能已取走部分名字，不能从该目录位置接着读。
                self.reset(None, None)
                raise
        eof = len(names) < _ACTIVE_INDEX_PAGE_ENTRIES_COUNT
        if eof:
            self.close()
            self.folder += 1
        result = (folder, names, eof and self.folder == len(_FOLDERS))
        self.pages.append(result)
        return result

    def read(self, db_path, *, verify_existing):
        observed = {}
        consumed = 0
        with private_projection_connection(db_path, blocking=False, read_only=True) as db:
            for index in range(_ACTIVE_INDEX_STEP_DIRECTORY_PAGES_COUNT):
                folder, names, eof = self.page(index)
                directory = self.inbox.parent / _FOLDERS[folder]
                page_observed = _unregistered_members(db, self.inbox, directory, names, verify_existing=verify_existing)
                if page_observed is None:
                    return consumed, False, observed
                observed.update(page_observed)
                consumed += 1
                if eof or len(observed) >= _ACTIVE_INDEX_PAGE_ENTRIES_COUNT:
                    return consumed, eof, observed
        return consumed, False, observed

    def commit(self, consumed):
        for _ in range(consumed):
            self.pages.popleft()
        self.committed_pages += consumed


def _release_linux_scan(scan):
    try:
        scan.close()
    finally:
        _LINUX_SCAN_CAPACITY.release()


def _schedule_linux_scan_expiry():
    """调用方持缓存锁；只安排最早一批空闲租约的到期检查。"""
    global _LINUX_SCAN_TIMER
    if _LINUX_SCAN_TIMER is None and _LINUX_IDLE_SCANS:
        _, deadline = next(iter(_LINUX_IDLE_SCANS.values()))
        timer = threading.Timer(max(0.0, deadline - time.monotonic()), _expire_linux_scans)
        timer.daemon = True
        timer.start()
        _LINUX_SCAN_TIMER = timer


def _expire_linux_scans():
    global _LINUX_SCAN_TIMER
    expired = []
    with _LINUX_SCAN_LOCK:
        now = time.monotonic()
        _LINUX_SCAN_TIMER = None
        while _LINUX_IDLE_SCANS:
            scan, deadline = next(iter(_LINUX_IDLE_SCANS.values()))
            if deadline > now:
                break
            _LINUX_IDLE_SCANS.popitem(last=False)
            expired.append(scan)
        try:
            _schedule_linux_scan_expiry()
        except RuntimeError:
            # 清理线程无法启动时不留下无人回收的租约。
            expired.extend(scan for scan, _ in _LINUX_IDLE_SCANS.values())
            _LINUX_IDLE_SCANS.clear()
    for scan in expired:
        _release_linux_scan(scan)


@contextmanager
def _borrow_linux_active_scan(inbox):
    """步锁保护使用权；缓存只含空闲流，满额时只能驱逐空闲流。"""
    key = str(_database(inbox))
    evicted = None
    with _LINUX_SCAN_LOCK:
        cached = _LINUX_IDLE_SCANS.pop(key, None)
        if cached is not None and cached[1] > time.monotonic():
            scan = cached[0]
        else:
            if cached is not None:
                evicted = cached[0]
            elif not _LINUX_SCAN_CAPACITY.acquire(blocking=False):
                if not _LINUX_IDLE_SCANS:
                    raise BlockingIOError("Gateway active index directory scan capacity exhausted; retry on next wake")
                _, (evicted, _) = _LINUX_IDLE_SCANS.popitem(last=False)
            scan = _LinuxActiveScan(inbox)
    try:
        if evicted is not None:
            evicted.close()
        yield scan
    finally:
        retained = False
        if scan.generation is not None and (scan.entries is not None or scan.pages or 0 < scan.folder < len(_FOLDERS)):
            with _LINUX_SCAN_LOCK:
                deadline = time.monotonic() + _ACTIVE_INDEX_LINUX_SCAN_IDLE_SECONDS
                _LINUX_IDLE_SCANS[key] = scan, deadline
                try:
                    _schedule_linux_scan_expiry()
                except RuntimeError:
                    _LINUX_IDLE_SCANS.pop(key)
                else:
                    retained = True
        if not retained:
            _release_linux_scan(scan)


def _discard_linux_idle_scan(inbox, frontier):
    key = str(_database(inbox))
    with _LINUX_SCAN_LOCK:
        cached = _LINUX_IDLE_SCANS.get(key)
        if cached is None:
            return
        scan, _ = cached
        if (scan.identity, scan.committed_pages) != frontier:
            return
        _LINUX_IDLE_SCANS.pop(key)
    _release_linux_scan(scan)


def _linux_pending_scan_frontier(inbox):
    with _LINUX_SCAN_LOCK:
        cached = _LINUX_IDLE_SCANS.get(str(_database(inbox)))
        if cached is not None:
            scan, _ = cached
            if scan.pages:
                return scan.identity, scan.committed_pages
    return None


# LLM: 读阶段不持库写锁：按目录游标翻名字页，已是成员的不读正文，未登记的 .json 读正文求分片；锁忙的正文本步不推进
#   游标（下一步重读）。单步最多 _ACTIVE_INDEX_STEP_DIRECTORY_PAGES_COUNT 页，未登记读数到一页即停在页尾。
#   B5A：暂时性读错误（EIO、描述符耗尽等）与锁忙同样处理——不把一份可能有效的原件记成不可读分片而在覆盖完成后漏掉；
#   正文损坏、权限与路径校验失败仍按原样记为不可读。
# 函数用途: 推进本进程启动核对的一段，返回 (新目录序号, 新游标, 是否到尾, {名字: 分片})。
def _scan_unregistered(inbox: Path, db_path: Path, state: _Pass) -> tuple[int, str, bool, dict[str, str]]:
    folder, cookie = state.folder, state.cookie
    observed: dict[str, str] = {}
    with private_projection_connection(db_path, blocking=False, read_only=True) as db:
        for _page in range(_ACTIVE_INDEX_STEP_DIRECTORY_PAGES_COUNT):
            directory = inbox.parent / _FOLDERS[folder]
            try:
                names, next_cookie, eof = directory_page(directory, cookie)
            except FileNotFoundError:
                names, next_cookie, eof = (), "", True
            page_observed = _unregistered_members(db, inbox, directory, names)
            if page_observed is None:
                return folder, cookie, False, observed
            observed.update(page_observed)
            cookie = next_cookie
            if eof:
                if folder + 1 == len(_FOLDERS):
                    return folder, "", True, observed
                folder, cookie = folder + 1, ""
            if len(observed) >= _ACTIVE_INDEX_PAGE_ENTRIES_COUNT:
                break
    return folder, cookie, False, observed


# LLM: 每步有界：至多转一页未决意图为成员（超集安全，无须判断写者是否仍在途）、推进一段启动核对、清理一页已结束成员；
#   写入合成一个非阻塞写事务，代次变化（表被重建）时本步作废、下一步从头核对。覆盖完成按代次 CAS 落库，
#   并只在本进程完成一整轮后才让读者认覆盖。wait=False 时步锁被占直接返回 True。
# 函数用途: 执行一步活动索引重建/修复，返回是否还有剩余工作。
def reconcile_active_slice(inbox: Path, *, wait: bool = False) -> bool:
    if kept_files.active_dir(inbox) is not None:
        return False
    db_path = _database(inbox)
    state = _pass_state(db_path)
    if not state.step_lock.acquire(blocking=wait):
        return True
    leases = ExitStack()
    try:
        scan = leases.enter_context(_borrow_linux_active_scan(inbox)) if sys.platform.startswith("linux") else None
        now = time.time()
        with private_projection_connection(db_path, blocking=False) as db:
            generation = _ensure_schemas(db)
            sources = _source_identities(inbox) if scan is not None else None
            source_rebound = False
            if scan is not None:
                generation, source_rebound, source_complete = _bind_linux_source(db, generation, sources)
            intents = db.execute("SELECT shard, seq, name FROM active_intents ORDER BY shard, seq LIMIT ?",
                                 (_ACTIVE_INDEX_PAGE_ENTRIES_COUNT,)).fetchall()
            cleanup = [name for name, in db.execute(
                "SELECT name FROM active_members WHERE name>? ORDER BY name LIMIT ?",
                (state.clean_after, _ACTIVE_INDEX_PAGE_ENTRIES_COUNT))]
        if source_rebound or state.generation != generation or state.sources != sources:
            state.covered = ""
            if state.sources is not None and state.sources != sources:
                state.empty_birth = ""
            state.generation, state.folder, state.cookie, state.done = generation, 0, "", False
            state.sources = sources
        folder, cookie, consumed = state.folder, state.cookie, 0
        if state.done:
            eof, observed = True, {}
        elif scan is not None:
            if scan.generation != generation or scan.sources != sources:
                scan.reset(generation, sources)
            try:
                # 已绑定且完整的旧目录可复用成员。新目录即使文件同名，也须重新核读归属。
                consumed, eof, observed = scan.read(db_path, verify_existing=not source_complete)
                if _source_identities(inbox) != sources:
                    raise _LinuxScanSourceChanged("Gateway active index source changed while reading")
            except _LinuxScanSourceChanged:
                state.covered = state.empty_birth = ""
                scan.reset(None, None)
                raise
        else:
            folder, cookie, eof, observed = _scan_unregistered(inbox, db_path, state)
        with private_projection_connection(db_path, blocking=False) as db:
            if _active_schema(db) != generation:
                if scan is not None:
                    scan.reset(None, None)
                state.covered = state.empty_birth = ""
                return True
            for shard, seq, name in intents:
                if db.execute("DELETE FROM active_intents WHERE shard=? AND seq=?", (shard, seq)).rowcount:
                    _adopt(db, name, shard)
                    _advance(db, shard)
            for name, shard in observed.items():
                _adopt(db, name, shard)
            for name in cleanup:
                _forget_finished(db, inbox, name, now=now)
            if eof and not state.done:
                if scan is not None and _source_identities(inbox) != sources:
                    state.covered = state.empty_birth = ""
                    scan.reset(None, None)
                    raise _LinuxScanSourceChanged("Gateway active index source changed before publishing coverage")
                db.execute("UPDATE active_coverage SET complete=1 WHERE id=1 AND generation=?", (generation,))
        if scan is not None:
            scan.commit(consumed)
        progressed = bool(intents or observed or cleanup or consumed or (folder, cookie) != (state.folder, state.cookie)
                          or (eof and not state.done))
        state.folder, state.cookie = folder, cookie
        state.done = state.done or eof
        if state.done:
            state.covered = generation
        state.clean_after = cleanup[-1] if len(cleanup) == _ACTIVE_INDEX_PAGE_ENTRIES_COUNT else ""
        more = len(intents) == _ACTIVE_INDEX_PAGE_ENTRIES_COUNT or not state.done or bool(state.clean_after)
        return more and progressed
    finally:
        try:
            leases.close()
        finally:
            state.step_lock.release()


# LLM: 每个库本进程至多一条后台线程；线程在空 Context 中运行、做完即退出，不常驻空转；唤醒只置标记或起线程。
#   出错（库忙、损坏）时线程退出，下一次缺口读再唤醒；读者在此期间一律得到缺口码。B5A：已登记但还没 start 的线程
#   （ident 为 None）同样算占位，并发唤醒只合并；start 失败只撤销自己的登记再上抛。
# 函数用途: 唤醒（必要时启动）该待派发目录对应的活动索引后台分页重建。
def wake_active_index(inbox: Path) -> None:
    if kept_files.active_dir(inbox) is not None:
        return
    key = str(inbox)
    with _STATE_LOCK:
        running = _LANES.get(key)
        if running is not None and (running.ident is None or running.is_alive()):
            _LANES_AGAIN.add(key)
            return
        thread = threading.Thread(target=Context().run, args=(_run_lane, Path(inbox)),
                                  name="gateway-active-index", daemon=True)
        _LANES[key] = thread
    try:
        thread.start()
    except BaseException:
        with _STATE_LOCK:
            if _LANES.get(key) is thread:
                _LANES.pop(key, None)
        raise


# LLM: 只用于清理延期这类收尾路径：起线程失败不能盖住原结果，读者撞上缺口或截断时还会再唤醒。
# 函数用途: 尽力唤醒活动索引后台重建，起线程失败只记调试日志。
def wake_active_index_after_failure(inbox: Path) -> None:
    try:
        wake_active_index(inbox)
    except RuntimeError:
        _log.debug("Gateway active index wake deferred for %s", inbox, exc_info=True)


# LLM: 出错即退出，不重试、不睡眠；退出前在锁内复核是否有新唤醒，避免丢唤醒。
# 函数用途: 后台线程主体：连续执行有界步直到无剩余工作且没有新的唤醒。
def _run_lane(inbox: Path) -> None:
    key = str(inbox)
    linux = sys.platform.startswith("linux")
    retry_frontier = None
    retry_until = 0.0
    while True:
        source_changed = False
        try:
            more = reconcile_active_slice(inbox, wait=True)
        except _READ_FAILURES as error:
            _log.debug("Gateway active index rebuild deferred for %s", inbox, exc_info=True)
            more = False
            source_changed = isinstance(error, _LinuxScanSourceChanged)
        pending = _linux_pending_scan_frontier(inbox) if linux else None
        if pending is not None or source_changed:
            # 只有完成页才重置短争用期限。无页时的目录换代也使用同一个期限。
            now = time.monotonic()
            advanced = (pending is not None and retry_frontier is not None
                        and pending[0] is retry_frontier[0] and pending[1] > retry_frontier[1])
            if not retry_until or advanced:
                retry_until = now + _ACTIVE_INDEX_BUSY_READ_WAIT_SECONDS
            retry_frontier = pending or retry_frontier
            if now < retry_until:
                time.sleep(min(retry_until - now, _ACTIVE_INDEX_FORGET_WAIT_SECONDS))
                continue
            if pending is not None:
                _discard_linux_idle_scan(inbox, pending)
            with _STATE_LOCK:
                if _LANES.get(key) is threading.current_thread():
                    _LANES.pop(key, None)
                    _LANES_AGAIN.discard(key)
            return
        elif more:
            retry_frontier = None
            retry_until = 0.0
            continue
        with _STATE_LOCK:
            if key not in _LANES_AGAIN:
                if _LANES.get(key) is threading.current_thread():
                    _LANES.pop(key, None)
                return
            _LANES_AGAIN.discard(key)
