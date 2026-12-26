# LLM: 原 Store 是 v2/v3/v4 session 唯一权威，锁内先恢复 redo；任务/激活分别冻结，共享和显式保留记录只在原结果落账后消费。
#   便宜检查仅复用已可信读取的目录内容，发布与停止仍在原事务重读，不缓存通知或执行结论。
# 模块用途: 为 launcher、host 和 Gateway 串行管理预留与停止意图，保留原目录、CAS 和 v1 显式句柄权限。
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from contextvars import ContextVar, copy_context
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from itertools import islice
from pathlib import Path
from typing import Literal
from uuid import uuid4

from ..common import step_looks
from ..common.cache_freshness import cache_entry_trustworthy, cache_stat_signature
from ..common.cancellation import raise_if_cancelled
from ..common.directory_lock import locked_private_directory
from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
)
from ..common.nofollow_fs import (
    ManagedFileReadLimitExceeded,
    ensure_private_dir,
    open_directory_beneath,
    read_bytes_beneath,
    unlink_file_beneath,
)
from ..common.step_looks import step_real_path
from ..concurrency.daemon_executor import DurableDaemonThreadPoolExecutor
from ..io.sqlite_pool import open_budgeted_sqlite
from ..path_access_policy import resolve_access_path
from ..runtime_errors import RecoverableRuntimeError, runtime_error_report
from ..settings.defaults import (
    DEFAULT_RETENTION_SCAN_SLICE_BYTES,
    DEFAULT_RETENTION_SCAN_SLICE_ENTRIES,
    resident_owner_capacity,
)
from .process_cleanup_evidence import confirm_cleanup_reference, validate_cleanup_reference
from .process_scope import ProcessAccessScope, ProcessActivationScope, ProcessExecutionScope
from .process_session_commit import (
    _PROCESS_LIST_SCHEMA,
    _REDO_FILE,
    ProcessListProjectionUnavailable,
    ProcessSessionCommitPendingError,
    ProcessSessionCommitReceipt,
    _checked_process_list_path,
    _process_list_path,
    _read_process_list_db,
    _record_digest,
    _validate_redo,
    commit_process_records,
    process_completion_task,
    process_list_publication,
    process_list_scope_key,
    publish_process_list,
    read_completion_task,
    read_pending_completions,
    read_process_list_page,
    read_process_record,
    recover_process_commit,
)
from .process_session_records import (
    MANAGED_PROCESS_SESSION_SCHEMAS,
    PROCESS_TERMINAL_STATUSES,
    RetiredProcessRecord,
    merge_process_record,
    validate_process_record,
    validate_session_id,
)

_STAT_BY_DIR_FD = os.stat in os.supports_dir_fd

try:
    from ..common import cache_capacity
except ImportError:  # R0 尚未合入的独立分片沿当前 main 已登记的容量运行。
    cache_capacity = None


_LOGGER = logging.getLogger(__name__)
# 受管进程会话列表每页允许请求的最大会话数。
PROCESS_SESSION_PAGE_MAX = 100
# 完成核验与分页读取单条受管进程会话记录时的字节上限。
_PROCESS_SESSION_RECORD_MAX_BYTES = 1024 * 1024
# 进程会话列表迁移一次扫描最多可检查的记录数。
_PROCESS_LIST_MIGRATION_MAX_ENTRIES = 2048
# 维护片按小批发表，最后一条读盘跨过切片截止时仍可尝试一次短提交。
_PROCESS_LIST_MAINTENANCE_BATCH_ENTRIES = 16
# 切片到期后，只给已读批次的代次核对和提交预留此时长。
_PROCESS_LIST_COMMIT_GRACE_SECONDS = 0.01


def _process_list_stamp(root: Path) -> str:
    status = root.lstat()
    if not stat.S_ISDIR(status.st_mode):
        raise OSError("managed process list root is not a directory")
    return f"{status.st_dev}:{status.st_ino}:{status.st_mtime_ns}:{status.st_ctime_ns}"


def _process_list_build_path(root: Path) -> Path:
    return _process_list_path(root).with_suffix(".building.sqlite3")


def _checked_list_build(root: Path) -> Path:
    path = _process_list_build_path(root)
    info = path.lstat()
    if (not stat.S_ISDIR(path.parent.lstat().st_mode) or not stat.S_ISREG(info.st_mode)
            or not stat.S_ISDIR(path.parent.parent.lstat().st_mode) or info.st_nlink != 1):
        raise OSError("process list build is not a private regular file")
    return path


@dataclass(frozen=True)
class _ProcessListBuild:
    generation: str
    stamp: str
    discovery_stamp: str
    cursor: str
    after: str
    discovered: bool

    @property
    def discovery_entries(self) -> int | None:
        # 旧构建的 cursor 保存的是目录 cookie，只有新构建才有完整物理条数。
        try:
            cursor = json.loads(self.cursor)
        except (TypeError, ValueError):
            return None
        entries = cursor.get("entries") if isinstance(cursor, dict) else None
        return entries if type(entries) is int and entries >= 0 else None

    # 函数用途: 外部写者没有随正文更新裁剪索引，原清单走完后还需核对名称变化。
    @property
    def needs_review(self) -> bool:
        return self.discovery_entries is not None and json.loads(self.cursor).get("review") is True

    @classmethod
    def read(cls, db: sqlite3.Connection) -> _ProcessListBuild:
        return cls(*db.execute(
            "SELECT generation, stamp, discovery_stamp, cursor, after_name, discovered FROM build"
        ).fetchone())


def _new_list_build(root: Path) -> Path:
    path = _process_list_build_path(root)
    ensure_private_dir(path.parent, canonical_root=root)
    stamp = _process_list_stamp(root)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        with closing(open_budgeted_sqlite(path, timeout=0)) as db, db:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA journal_size_limit=1048576")
            db.execute("BEGIN IMMEDIATE")
            for statement in _PROCESS_LIST_SCHEMA:
                db.execute(statement)
            db.execute("""CREATE TABLE prune_candidates (
                session_id TEXT PRIMARY KEY, kind TEXT NOT NULL, finished REAL NOT NULL, digest TEXT NOT NULL,
                notice TEXT NOT NULL, destination TEXT NOT NULL
            ) WITHOUT ROWID""")
            db.execute("CREATE INDEX prune_order ON prune_candidates(kind,finished,session_id)")
            db.execute("CREATE INDEX prune_archive ON prune_candidates(finished DESC,session_id) WHERE kind='archive'")
            db.execute("CREATE TABLE prune_coverage(generation TEXT PRIMARY KEY, stamp TEXT, complete INTEGER)")
            db.execute("CREATE TABLE checked_names(name TEXT PRIMARY KEY, signature TEXT, facts TEXT) WITHOUT ROWID")
            db.execute("""
                CREATE TABLE build (generation TEXT, stamp TEXT, discovery_stamp TEXT,
                                    cursor TEXT, after_name TEXT, discovered INTEGER)
            """)
            db.execute("CREATE TABLE names (name TEXT PRIMARY KEY, discovery_stamp TEXT) WITHOUT ROWID")
            db.execute("CREATE TABLE mutations (session_id TEXT PRIMARY KEY) WITHOUT ROWID")
            db.execute("INSERT INTO build VALUES (?,?,?,'{}','',0)", (uuid4().hex, stamp, stamp))
            db.execute("INSERT INTO prune_coverage SELECT generation,stamp,0 FROM build")
    except BaseException:
        path.unlink()
        raise
    return path


def _process_list_row(session_id, record):
    if record is None or record.get("activation_scope") is not None:
        return None
    return (session_id, process_list_scope_key(record["access_scope"]),
            int(record["status"] in PROCESS_TERMINAL_STATUSES), -float(record["started_at"]),
            _record_digest(record), process_completion_task(record))


# 函数用途: 只登记可以搬入历史、需要核对消费或等待激活退出证据到期的终态位置。
def _prune_row(record, row):
    if (record is None or not _terminal_outbox_clear(record) or record.get("retain_until_consumed")
            or _completion_pending(record)):
        return None
    target = record.get("completion_target")
    if record.get("activation_scope") is not None:
        if record["stop_requested"] or not _activation_exit_confirmed(record) or record["finished_at"] < 86400.0:
            return None
        kind = "activation"
    else:
        kind = "notice" if target else "archive"
    return (record["session_id"], kind, record["finished_at"], row[4] if row else _record_digest(record),
            record["completion_notice_id"], target["store_root"] if target else "")


# 函数用途: 在原列表库跟随一次写入或搬家更新定位，删除和仍需保留的记录不占候选位置。
def _index_prune_row(db, session_id, candidate):
    if candidate is None:
        db.execute("DELETE FROM prune_candidates WHERE session_id=?", (session_id,))
    else:
        db.execute("INSERT OR REPLACE INTO prune_candidates VALUES(?,?,?,?,?,?)", candidate)


# 函数用途: 列表发表后只接续上一代完整候选。两次提交之间中断或旧版本写入均使代次不再相等。
def _publish_prune_changes(root, prior, changes):
    path, _ = _checked_process_list_path(root)
    with closing(open_budgeted_sqlite(path, timeout=0)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if (not db.execute("SELECT 1 FROM sqlite_master WHERE name='prune_coverage'").fetchone()
                or not db.execute("SELECT 1 FROM prune_coverage WHERE generation=? AND complete=1", (prior,)).fetchone()):
            return False
        for sid, record in changes.items():
            _index_prune_row(db, sid, _prune_row(record, None))
        db.execute("UPDATE prune_coverage SET (generation,stamp)=(SELECT generation,stamp FROM publication)")
        return True


@dataclass
class ProcessPruneSweep:
    """只记录本轮上一次核过的候选位置，不保存消费结论。"""

    local_store: Path | None = None
    after: tuple[str, float, str] | None = None
    complete: bool = False
    failure: bool = False

    # 函数用途: 暂缓的切片保留当前位置，完整结束和异常中止都不再接下一片。
    @property
    def pending(self) -> bool:
        return not self.complete and not self.failure


# 函数用途: 用原列表的发表代次和目录戳验证候选覆盖，旧写者换代或未安装的提交都不能沿用。
def _prune_covered(db, stamp):
    return (db.execute("SELECT 1 FROM sqlite_master WHERE name='prune_coverage'").fetchone()
            and db.execute("SELECT 1 FROM publication JOIN completion_coverage USING(generation) "
                           "JOIN prune_coverage USING(generation,stamp) WHERE stamp=? AND complete=1", (stamp,)).fetchone())


# 函数用途: 普通命令结清即可移走，通知仍待消费时只查收件库，激活证据只按可信结束时间查。
def _prune_page(db, sweep, max_finished, max_age_seconds, now, consumed):
    page = []
    limit = DEFAULT_RETENTION_SCAN_SLICE_ENTRIES + 1
    for kind in ("activation", "archive", "notice"):
        if sweep.after and kind < sweep.after[0] or kind == "notice" and consumed is None:
            continue
        if kind == "activation":
            if max_age_seconds is None or max_age_seconds <= 0 or not math.isfinite(max_age_seconds) or not math.isfinite(now):
                continue
            cutoff = now - max_age_seconds
        else:
            cutoff = math.inf
        if kind == "archive" and max_finished is not None:
            # 数量边界只适用于无通知目标的普通件，保留原先结束时间倒序、同刻文件名正序。
            limit += max_finished
            page.extend(db.execute(
                "SELECT kind,finished,session_id,digest,notice,destination FROM prune_candidates "
                "INDEXED BY prune_archive WHERE kind='archive' ORDER BY finished DESC,session_id LIMIT ?",
                (limit - len(page),),
            ))
        else:
            after = sweep.after[1:] if sweep.after and sweep.after[0] == kind else (0, "")
            page.extend(db.execute(
                "SELECT kind,finished,session_id,digest,notice,destination FROM prune_candidates "
                "WHERE kind=? AND finished<=? AND (finished,session_id)>(?,?) "
                "ORDER BY finished,session_id LIMIT ?", (kind, cutoff, *after, limit - len(page)),
            ))
        if len(page) >= limit:
            break
    return page[:limit - 1], len(page) < limit


# 函数用途: 已有清单只在核过所有健康项后才能用于裁剪，损坏项仍留在构建库等待下轮核对。
def _read_prune_page(root, sweep, max_finished, max_age_seconds, now, consumed):
    stamp = _process_list_stamp(root)
    _raise_if_process_redo_pending(root)
    try:
        with _read_process_list_db(root) as db:
            db.execute("BEGIN")
            if _prune_covered(db, stamp):
                return _prune_page(db, sweep, max_finished, max_age_seconds, now, consumed)
    # absent: 首次接管和老版本留下的目录可能只有尚未发布的构建库。
    except FileNotFoundError:
        pass
    # keep: 已发布的派生库读不出时留痕，仍允许后台核验独立构建库并完成换代。
    except sqlite3.Error as exc:
        _LOGGER.warning("PROCESS_PRUNE_INDEX_UNREADABLE path=%s error=%s", _process_list_path(root), exc)
    try:
        path = _checked_list_build(root)
    # absent: 后台还没开始接管这个目录，前台不能接管完整扫描。
    except FileNotFoundError:
        return None
    with closing(open_budgeted_sqlite(path, f"{path.as_uri()}?mode=ro", uri=True, timeout=0)) as db:
        db.execute("BEGIN")
        if (db.execute("SELECT 1 FROM sqlite_master WHERE name='prune_coverage'").fetchone()
                and db.execute("SELECT 1 FROM build JOIN prune_coverage USING(generation,stamp) WHERE stamp=? AND complete=1",
                               (stamp,)).fetchone()):
            return _prune_page(db, sweep, max_finished, max_age_seconds, now, consumed)
    return None


def _process_records_capacity() -> int:
    # 当前 main 已移除原固定下限，沿用其配置推导值，不重新引入常量或第二份容量登记。
    floor = resident_owner_capacity()
    return cache_capacity.resident_owners(floor) if cache_capacity is not None else floor


# LLM: 进程记录目录投影缓存: 缓存"读到的记录/错误 +
#   目录身份 + 最近一次全量读取时刻",不含任何"无事"结论——调用方每次重新决定要不要通知。
#   命中只凭目录身份 (dev, ino, size, mtime_ns, ctime_ns): 记录的新建/改写/删除全走 root 内 rename/unlink,
#   同一粗时间片可能看不到变化，故加 2 秒保护窗口和 60 秒全量兜底；稳态 flock 不改 mtime。
#   每个 owner 只有一个记录根，条目按根 LRU，上限跟随本进程 owner 池常驻容量(owner_agent_pool_max_agents)：
#   配置内常驻的 owner 互不挤掉；被逐出的根下次全读，只变慢不出错。调用方拿到的永远是 deepcopy。
# 类用途: 保存一代目录中的记录与错误；命中仅提供内容，调用方仍实时决定完成通知。
@dataclass(frozen=True)
class _ProcessRecordsProjection:
    stat_key: tuple[int, int, int, int, int]
    records: tuple[dict[str, object], ...]
    records_complete: bool  # 没有省略已结清正文时，才可直接回答完整历史查询。
    errors: tuple[dict[str, object], ...]
    verified_at: float
    active_records: tuple[dict[str, object], ...]
    pending_records: tuple[dict[str, object], ...]
    activation_records: tuple[dict[str, object], ...]


# 便宜检查下,距最近一次全量读取(事务 + glob + 逐文件读)超过这个秒数就无条件重读一次:
# 防时间戳精度与极端竞态。命中复用不会刷新这个时间。
_PROCESS_RECORDS_PROJECTION_FULL_READ_INTERVAL_SECONDS = 60.0
_PROCESS_RECORDS_PROJECTION_CACHE: OrderedDict[str, _ProcessRecordsProjection] = OrderedDict()
_PROCESS_RECORDS_PROJECTION_LOCK = threading.Lock()
_CachedProcessRecord = dict[str, object] | Literal["settled"]
_ProcessFileEntries = dict[str, tuple[tuple[int, ...], _CachedProcessRecord]]


def process_root_has_sessions(root: Path) -> bool:
    """仅在这一步里看到记录目录不存在时跳过；其他情况交给权威查询。自己刚写的会话记录会让这一眼作废。"""
    return step_looks.kind(root) is not None


# LLM: 逐文件投影通常只存指纹和未结清正文；完整历史扫描暂停期间，原表暂存已核验的历史正文供续扫。
#   多会话持续写入时目录 mtime 常驻 2 秒窗口，目录级投影永不可信，但绝大多数历史终态文件早已不变；
#   指纹一致且该文件 mtime 已离开 2 秒窗口才复用(cache_freshness 唯一实现)，读前冻结可信、读后复核指纹
#   未变才登记；每次完整扫描整体替换该根映射，删除的文件随之消失。记录对象与目录投影共享、只读使用，
#   公开读口仍逐条深拷贝；改写/停止/裁剪事务从不借用，仍逐条新读。根数沿用投影的 LRU 上限。
#   validated_at 是映射里每条记录最近一次逐文件核指纹的最早时刻；待通知读取据此限定免核复用的期限。
# 类用途: 保存一个根上一次完整扫描的逐文件结果及其最早核对时刻，发布后不再修改。
@dataclass(frozen=True)
class _ProcessRecordFiles:
    entries: _ProcessFileEntries
    validated_at: float
    # 完整扫描已见的待通知义务是索引必须覆盖的下界；不能在兜底读后再次漏掉同一条。
    pending: tuple[tuple[str, str], ...] | None = None

    def fresh(self, now: float) -> bool:
        return (self.validated_at > 0 and self.pending is not None
                and 0 <= now - self.validated_at < _PROCESS_RECORDS_PROJECTION_FULL_READ_INTERVAL_SECONDS)


_PROCESS_RECORD_FILES_CACHE: OrderedDict[str, _ProcessRecordFiles] = OrderedDict()


# 无队列的冷读额度（同时在读的读者数）；卡在宿主文件系统的读者占住自己的额度，调用者按墙钟期限退出。
_PROCESS_RECORDS_SCAN_READERS_COUNT = 16
_PROCESS_RECORDS_SCAN_SLOTS = threading.BoundedSemaphore(_PROCESS_RECORDS_SCAN_READERS_COUNT)
# S4-1：读者线程常驻复用、空闲超时退役，不再每次读取新建线程（负载下约占全部线程创建的一半）。
#   额度先于提交取得、在读者收尾时归还，池内工位数等于额度：提交至多等一个刚归还额度的读者回到池里，
#   卡住的读者照旧只占自己的工位。
_PROCESS_RECORDS_SCAN_READERS = DurableDaemonThreadPoolExecutor(
    max_workers=_PROCESS_RECORDS_SCAN_READERS_COUNT, thread_name_prefix="process-session-list")


# 函数用途: 读者内未归类的异常原先随线程退出打到 threading.excepthook；改用池后记一条告警，不让它静默消失。
def _report_reader_escape(future) -> None:
    error = None if future.cancelled() else future.exception()
    if error is not None:
        _LOGGER.warning("PROCESS_LIST_READER_FAILED %s", type(error).__name__, exc_info=error)


class _ProcessRecordsScanBatch:
    def __init__(self) -> None:
        self.followers = 0
        self.done = threading.Event()
        self.result: tuple[list[dict[str, object]], list[dict[str, object]]] | ProcessSessionPage | None = None


_PROCESS_RECORDS_SCAN_BATCHES: dict[tuple, _ProcessRecordsScanBatch] = {}


# 宿主缺失且可证明进程已结清，保留失联原因及未知退出码。
PROCESS_LOST_REASON = "lost"


# 完整目录和待通知候选共用扫描条数上限。
_PROCESS_SESSION_SCAN_MAX_ENTRIES = 100000
# 进程记录默认扫描的基础毫秒额度。
_PROCESS_SESSION_SCAN_BASE_MS = 1000
# 默认全量枚举每见一个目录项追加的毫秒额度，显式预算不受影响。
_PROCESS_SESSION_SCAN_ENTRY_MS = 0.1
# 台账信息使用的默认保留天数，与维护通道 BACKGROUND_JOB_LOG_RETENTION_DAYS 保持一致。
_LOG_RETIREMENT_DEFAULT_DAYS = 7


# LLM: 仅真实目录可命中优化；链接或类型异常交回原Store事务，原锚点正规化和允许/拒绝语义不变。
# 函数用途: 取进程记录目录的身份指纹,供便宜检查判定缓存是否仍绑定当前目录状态。
def _process_dir_stat_key(root: Path) -> tuple[int, int, int, int, int] | None:
    try:
        return _process_directory_signature(root)
    except OSError:  # absent: 这条读口只问是否有可复用的目录依据，缺失或不可读均须回原事务。
        return None


def _process_directory_signature(root: Path) -> tuple[int, int, int, int, int] | None:
    status = root.lstat()
    return cache_stat_signature(status) if stat.S_ISDIR(status.st_mode) else None


# LLM: 每条记录都整份写好再换上去，所以任何一条变了目录时间都会变；两秒内动过的目录说不准，返回空。
# 函数用途: 给“整个目录看过一遍”的结论取依据，目录还是这个样子就不用重读每一条。
def settled_process_folder_stamp(root: Path) -> tuple[int, int, int, int, int] | None:
    key = _process_dir_stat_key(root)
    return key if key is not None and cache_entry_trustworthy(key[3]) else None


# 函数用途: 从同一代列表中取指定会话的活动候选或一页历史，观察者仍须自行核验原记录。
def process_observation_ids(root: Path, scopes: tuple[ProcessAccessScope, ...], limit: int,
                            *, section: Literal["active", "finished"]) -> tuple[str, ...] | None:
    files = _process_record_files(root)
    if files.validated_at and files.pending is None:
        # 已知有坏记录时需要原观察口的逐条错误及归属诊断。
        return None
    keys = {process_list_scope_key(asdict(scope)) for scope in scopes}
    stamp = _process_list_stamp(root)
    selected = set()
    finished = []
    try:
        _raise_if_process_redo_pending(root)
        with _read_process_list_db(root) as db:
            db.execute("BEGIN")
            if not db.execute("SELECT 1 FROM publication JOIN completion_coverage USING(generation) "
                              "WHERE stamp=?", (stamp,)).fetchone():
                return None
            for key in keys:
                if section == "finished":
                    finished.extend(db.execute(
                        "SELECT started_desc,session_id FROM sessions WHERE scope=? AND terminal=1 "
                        "ORDER BY started_desc, session_id LIMIT ?", (key, limit),
                    ))
                    continue
                selected.update(row[0] for row in db.execute(
                    "SELECT session_id FROM sessions WHERE scope=? AND terminal=0 LIMIT ?",
                    (key, limit + 1 - len(selected)),
                ))
                if len(selected) > limit:
                    return None
            # 从待通知表出发，避免按会话反查该会话的全部历史终态。
            pending = db.execute(
                "SELECT c.session_id,s.scope FROM completion_tasks c LEFT JOIN sessions s USING(session_id) "
                "WHERE s.terminal=1 OR s.terminal IS NULL LIMIT ?", (limit + 1,),
            ) if section == "active" else ()
            for position, (sid, scope) in enumerate(pending):
                if scope is None or position >= limit:
                    return None
                if scope in keys:
                    selected.add(sid)
                    if len(selected) > limit:
                        return None
        _raise_if_process_redo_pending(root)
        if stamp == _process_list_stamp(root):
            if section == "finished":
                return tuple(validate_session_id(sid) for _, sid in sorted(finished)[:limit])
            return tuple(sorted(validate_session_id(sid) for sid in selected))
    # absent: 旧目录、构建中或不可核验的投影没有可用名单，交回原只读观察口诊断。
    except (OSError, ProcessSessionRedoPending, ValueError, sqlite3.Error):
        return None
    return None


# 函数用途: 只认整轮核验过且原子换名后未再变化的目录，活跃项仍要读原件。
def _current_process_folder(root: Path, stat_key) -> _ProcessRecordsProjection | None:
    if stat_key is None or not cache_entry_trustworthy(stat_key[3]):
        return None
    key = str(root)
    with _PROCESS_RECORDS_PROJECTION_LOCK:
        entry = _PROCESS_RECORDS_PROJECTION_CACHE.get(key)
        if entry is None or entry.stat_key != stat_key:
            return None
        _PROCESS_RECORDS_PROJECTION_CACHE.move_to_end(key)
        return entry


# 函数用途: 通知和清单直接使用正文，仍按原核验周期重读。
def _lookup_process_records_projection(root: Path) -> _ProcessRecordsProjection | None:
    entry = _current_process_folder(root, _process_directory_signature(root))
    if entry is not None and 0 <= time.time() - entry.verified_at < _PROCESS_RECORDS_PROJECTION_FULL_READ_INTERVAL_SECONDS:
        return entry
    return None


# LLM: 全量读取完成后写缓存: 只有"读取前"与"读取后"目录身份一致(读期间没有写者/恢复落盘)
#   才绑定缓存——否则这份记录可能已经过期,宁可不缓存(下次全读,只慢不错)。
#   MC4-902/1201 返工: "读取时是否可信"由调用方在读取前冻结(read_trusted),本函数只在发布时
#   复核目录身份没变——不再用发布时的目录年龄代替读取时的判断(跨窗口延迟发布时旧结果不得
#   变成可信缓存)。
#   MC4-903 返工: 入缓存前 deepcopy,缓存与调用方拿到的返回值不共享可变对象(防调用方原地修改
#   污染缓存)。
#   私有 loader 可移交读出的对象；缺历史正文的投影只供活跃/通知查询，不能冒充完整列表。
# 函数用途: 把一次完整目录读取的结果绑定到目录身份写入有界缓存(信任判断由调用方读取前冻结)。
def _store_process_records_projection(
    root: Path,
    before: tuple[int, int, int, int, int] | None,
    records: list[dict[str, object]],
    errors: list[dict[str, object]],
    *, take_ownership: bool = False, verified_at: float | None = None, omitted_settled: bool = False,
) -> None:
    after = _process_dir_stat_key(root)
    if before is None or after is None or after != before:
        return
    kept = (record for record in records if _cache_record(record) != "settled")
    stored = tuple(kept) if take_ownership else tuple(deepcopy(record) for record in kept)
    entry = _ProcessRecordsProjection(
        stat_key=after, records=stored, records_complete=not omitted_settled and len(stored) == len(records),
        active_records=tuple(r for r in stored if r["status"] not in PROCESS_TERMINAL_STATUSES),
        pending_records=tuple(r for r in stored if _completion_pending(r)),
        activation_records=tuple(r for r in stored if r.get("activation_scope")),
        errors=tuple(errors) if take_ownership else tuple(deepcopy(error) for error in errors),
        verified_at=time.time() if verified_at is None else verified_at,
    )
    key = str(root)
    with _PROCESS_RECORDS_PROJECTION_LOCK:
        _PROCESS_RECORDS_PROJECTION_CACHE[key] = entry
        _PROCESS_RECORDS_PROJECTION_CACHE.move_to_end(key)
        while len(_PROCESS_RECORDS_PROJECTION_CACHE) > _process_records_capacity():
            _PROCESS_RECORDS_PROJECTION_CACHE.popitem(last=False)


# LLM: 映射发布后只整体替换、从不原地修改，调用方可直接只读引用；未登记的根返回空表且核对时刻为 0(全部按新读处理)。
# 函数用途: 取某根上一次完整扫描登记的逐文件解析结果，并提级 LRU。
def _process_record_files(root: Path) -> _ProcessRecordFiles:
    key = str(root)
    with _PROCESS_RECORDS_PROJECTION_LOCK:
        files = _PROCESS_RECORD_FILES_CACHE.get(key)
        if files is None:
            return _ProcessRecordFiles({}, 0.0)
        _PROCESS_RECORD_FILES_CACHE.move_to_end(key)
        return files


# LLM: 超时只保留已验证的逐文件进度，绝不推进整轮核对时刻或发表目录投影。
# 函数用途: 用本次扫描的逐文件结果整体替换该根映射，按常驻 owner 容量做 LRU 淘汰。
def _store_process_record_files(
    root: Path, files: _ProcessRecordFiles, *, dir_fd: int | None = None,
    hot_snapshot: _ProcessRecordFiles | None = None,
) -> None:
    if dir_fd is not None and not os.path.samestat(os.fstat(dir_fd), root.lstat()):
        raise ProcessSessionScanIncomplete("directory_changed")
    key = str(root)
    with _PROCESS_RECORDS_PROJECTION_LOCK:
        if hot_snapshot is not None:
            published = _PROCESS_RECORD_FILES_CACHE.get(key)
            # 热读晚于完整历史发表时，不得从旧快照复活已降格的正文；也不覆盖期间新发表的续扫进度。
            if published is not hot_snapshot and (published is not None or hot_snapshot.entries):
                return
        _PROCESS_RECORD_FILES_CACHE[key] = files
        _PROCESS_RECORD_FILES_CACHE.move_to_end(key)
        while len(_PROCESS_RECORD_FILES_CACHE) > _process_records_capacity():
            _PROCESS_RECORD_FILES_CACHE.popitem(last=False)


# LLM: 与完成协调查询同一判据：有收件目标且尚未登记通知号。merge_process_record 保证目标不可变、通知号一经写入即保留，
#   所以已结清的文件除非被替换(换 inode)或删除，永远不会重新变成待通知。
# 函数用途: 判断一条记录是否仍欠完成通知。
def _completion_pending(record: dict[str, object]) -> bool:
    target = record.get("completion_target")
    return isinstance(target, dict) and bool(target) and not str(record.get("completion_notice_id") or "").strip()


def _terminal_outbox_clear(record: dict[str, object]) -> bool:
    return record["status"] in PROCESS_TERMINAL_STATUSES and record.get("completion_notification_status") != "pending"


def _cache_record(record: dict[str, object]) -> _CachedProcessRecord:
    # 命令终态、通知结清，都不能证明插件的停止请求已经核销。
    if record.get("activation_scope") and record["stop_requested"]:
        termination = record.get("termination")
        cleanup = termination.get("cleanup") if isinstance(termination, dict) else None
        if not isinstance(cleanup, dict) or cleanup.get("confirmed") is not True:
            return record
    if _terminal_outbox_clear(record) and not _completion_pending(record):
        return "settled"
    return record


# LLM: POSIX 的 inode 与 d_type 来自 readdir，不发系统调用；仅普通文件可按原 inode 免核复用，符号链接等走逐个 lstat 拒绝。
# 函数用途: 取普通文件目录项自带的 inode，供待通知读取识别未被替换的已结清普通文件。
def _listed_inode(entry: os.DirEntry) -> int | None:
    try:
        return entry.inode() if entry.is_file(follow_symlinks=False) else None
    except OSError:
        return None


def _listed_metadata(root: Path, name: str, dir_fd: int | None):
    """只读普通单链接文件的元数据，支持时与本次列表共用目录描述符。"""
    metadata = (os.stat(name, dir_fd=dir_fd, follow_symlinks=False) if dir_fd is not None
                else os.lstat(os.path.join(root, name)))
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
        raise ValueError("process record is not a regular single-link file")
    return metadata


# LLM: 指纹取自不跟随链接的元数据；读前冻结可信，窗口内、读写交错或读失败都只返回不登记。
#   缺失文件与原逐条读取一样返回 None；其余 OSError/校验错误原样上抛，由扫描循环记为该文件的读取错误。
#   inode 只由待通知读取在 60 秒核对期内传入：已结清、可信登记且目录项 inode 未变的文件免 stat 直接复用，
#   待通知、新出现、被替换和读错的文件仍逐个核对；返回值第二项标记本条是否免核复用。
# 函数用途: 按代次复用已校验正文或结清标记；明确请求完整列表时从原文件取回标记对应的正文。
def _read_listed_record(
    root: Path,
    name: str,
    previous: _ProcessFileEntries,
    current: _ProcessFileEntries,
    *, inode: int | None = None, expected_digest: str | None = None, dir_fd: int | None = None,
    omit_settled: bool = False,
) -> tuple[_CachedProcessRecord | None, bool]:
    if expected_digest is not None:
        # SQLite 只提供位置；按原单条通知入口重读并核验身份，不复用上次目录正文。
        record = _read_completion_candidate(root, name[:-len(".json")])
        if record is None or _record_digest(record) != expected_digest:
            raise ProcessListProjectionUnavailable("completion_record_changed")
        return record, False
    cached = previous.get(name)
    if inode is not None and cached is not None and cached[0][1] == inode:
        record = cached[1]
        if record == "settled":
            current[name] = cached
            return record, True
        if not _completion_pending(record):
            current[name] = cached
            return ("settled" if _terminal_outbox_clear(record) else record), True
    try:
        before = _listed_metadata(root, name, dir_fd)
    except FileNotFoundError:
        return None, False
    signature = cache_stat_signature(before)
    trusted = cache_entry_trustworthy(before.st_mtime_ns)
    if trusted and cached is not None and cached[0] == signature:
        record = cached[1]
        if record == "settled":
            if omit_settled:
                current[name] = cached
                return record, False
        else:
            compact = _cache_record(record)
            current[name] = cached if omit_settled or compact is record else (signature, compact)
            return (compact if omit_settled else record), False
    record = read_process_record(root, name[:-len(".json")])
    if record is None:
        return None, False
    value = _cache_record(record)
    if trusted:
        try:
            unchanged = cache_stat_signature(_listed_metadata(root, name, dir_fd)) == signature
        except OSError:
            unchanged = False
        if unchanged:
            current[name] = (signature, value)
    return value if omit_settled else record, False


# LLM: 读取损坏与记录不存在必须区分；异常不能暴露原始命令、环境或记录内容。
# 类用途: 返回一条可信记录或结构化读取错误，供查询层判断能否继续使用该句柄。
@dataclass(frozen=True)
class ProcessSessionLoadReport:
    record: dict[str, object]
    load_error: dict[str, object] | None = None


# LLM: records与load_errors均为调用者独占副本，不能泄漏投影缓存可变对象或把读失败解释成无候选。
# 类用途: 承载候选完成记录及完整读取错误。
@dataclass(frozen=True)
class ProcessSessionListReport:
    records: list[dict[str, object]]
    load_errors: list[dict[str, object]]


@dataclass(frozen=True)
class ProcessStopSelection:
    receipt: ProcessSessionCommitReceipt
    unverified_record_count: int = 0

    def coverage_error(self) -> dict[str, object] | None:
        if not self.unverified_record_count:
            return None
        return {
            "error_code": "PROCESS_SESSION_LIST_INCOMPLETE",
            "coverage": "partial",
            "reason": "unreadable_records",
            "unverified_record_count": self.unverified_record_count,
            "next_action": "核对该 owner 的后台进程登记错误并修复原记录，再使用同一范围重试停止。",
        }


@dataclass(frozen=True)
class ProcessSessionPage:
    records: list[dict[str, object]]
    load_errors: list[dict[str, object]]
    next_cursor: str = ""


# LLM: 过期 v2/v3/v4 写入不得通过生命周期合并绕过 CAS；调用方应重读原句柄而不是启动新进程。
# 类用途: 表示调用者拿着旧记录版本更新，磁盘事实没有被本次请求改动。
class ProcessSessionRevisionConflict(ValueError):
    pass


class ProcessSessionScanIncomplete(RecoverableRuntimeError):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"process_session_scan_budget_exceeded: {reason}")


class ProcessSessionRedoPending(RecoverableRuntimeError):
    """被动读口观察到待恢复的原提交，保留复核所需的提交身份。"""

    stage = "redo_pending"
    error_code = "PROCESS_SESSION_AUTHORITY_UNREADABLE"
    repair_entry_point = "ProcessSessionStore.transaction"

    def __init__(
        self, *, transaction_id: str | None = None, session_ids: tuple[str, ...] = (),
        observation_error_type: str = "",
    ) -> None:
        super().__init__("受管后台进程的提交日志仍待恢复，当前读取未写入任何记录。")
        self.transaction_id = transaction_id
        self.session_ids = session_ids
        self.session_id = session_ids[0] if len(session_ids) == 1 else None
        self.committed = True if transaction_id is not None else "unknown"
        self.committed_effects = ("redo_published",) if self.committed is True else "unknown"
        self.observation_error_type = observation_error_type


def _raise_if_process_redo_pending(root: Path) -> None:
    """仅观察原 redo 日志，用原校验器提取标识，记录安装由写事务处理。"""
    try:
        marker = (root / _REDO_FILE).lstat()
    except FileNotFoundError:
        return
    try:
        content = read_bytes_beneath(root, (_REDO_FILE,), max_bytes=marker.st_size)
        if content is None:
            # 扫描可能与安装交错，即使日志刚被恢复也不能返回本次快照。
            raise FileNotFoundError
        redo = _validate_redo(json.loads(content))
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise ProcessSessionRedoPending(observation_error_type=type(exc).__name__) from exc
    raise ProcessSessionRedoPending(
        transaction_id=redo["transaction_id"],
        session_ids=tuple(entry["record"]["session_id"] for entry in redo["entries"]),
    )


# LLM: Owner-scoped records remain outside the exact owner sandbox; this address must not change with permissions.
# 函数用途: 计算原后台会话权威目录，多用户记录仍放在 owner 沙箱外的同级受保护目录。
def process_session_store_root(workspace_root: str | Path, owner_scope_root: object = "") -> Path:
    workspace = step_real_path(Path(workspace_root).expanduser())
    owner_text = str(owner_scope_root or "").strip()
    if not owner_text:
        return workspace / ".background_jobs" / "process_sessions"
    owner = (workspace if owner_text == str(workspace_root).strip()
             else step_real_path(Path(owner_text).expanduser()))
    digest = hashlib.sha256(str(owner).encode("utf-8")).hexdigest()[:20]
    return owner.parent / ".my-agent-runtime" / "process_sessions" / digest


# LLM: 此对象只在 Store.transaction 的同一目录锁内有效；不另存任务状态，也不重入公共 Store 方法。
# 类用途: 为需要多次检查与持久检查点的启动交接提供锁内读写，退出上下文后不能再次调用。
class ProcessSessionTransaction:
    # LLM: 构造不取锁，只有持目录锁的 Store 可以提供此对象；根目录已经规范化。
    # 函数用途: 绑定本次临界区的目录和有效期。
    def __init__(self, root: Path) -> None:
        self.root = root
        self.active = True
        self.list_changes: dict[str, dict[str, object] | None] = {}
        self.list_directory_known = False
        self.prune_sweep: ProcessPruneSweep | None = None
        # 只读投影专用：置 True 时 list_records 复用代次未变文件的已校验记录(与投影共享的只读对象)；
        # 改写、停止、裁剪等事务保持 False，逐条新读并独占返回值。
        self.reuse_listed_records = False
        # 待通知读取专用：再置 True 时，核对期内已结清且未被替换的文件免 stat 复用。
        self.skip_settled_records = False
        self._list_active_only = False
        # 本次 list_records 是否有记录免核复用；有则结果不能发布为目录投影(全量读口只认逐个核对过的视图)。
        self.listed_unverified = False
        self.listed_omitted_settled = False

    # LLM: 离开目录锁后必须失败，防止把一次临界区对象保存在长寿命缓存里继续写。
    # 函数用途: 检查当前事务是否仍处于持锁上下文。
    def _require_active(self) -> None:
        if not self.active:
            raise RuntimeError("managed process transaction is no longer active")

    # 准入仍在目录锁内逐条现查完整指纹，不能拿目录戳或单独的 inode 当作清理证据。
    def activation_records(self, scope: dict) -> list[dict[str, object]]:
        self._require_active()
        hit = _current_process_folder(self.root, _process_dir_stat_key(self.root))
        if hit is None or hit.errors:
            before = settled_process_folder_stamp(self.root)
            # 目录变化时核对逐文件指纹。待通知读口的免核 inode 不能证明插件已退出。
            listing = ProcessSessionTransaction(self.root)
            listing.reuse_listed_records = True
            listing._list_active_only = True
            records, errors = listing.list_records()
            if errors:
                raise ValueError("插件原资源目录不可读")
            if before is not None:
                _store_process_records_projection(
                    self.root, before, records, errors, omitted_settled=listing.listed_omitted_settled,
                )
        else:
            records = hit.activation_records
        result = []
        previous = _process_record_files(self.root)
        for record in records:
            if record.get("activation_scope") != scope:
                continue
            session_id = record["session_id"]
            try:
                current, _ = _read_listed_record(self.root, f"{session_id}.json", previous.entries, {})
            except (OSError, ValueError, TypeError) as exc:
                raise ValueError("插件原资源目录不可读") from exc
            if not isinstance(current, dict) or current.get("activation_scope") != scope:
                raise ValueError("插件原资源记录已变化")
            if current.get("termination") is not None and not isinstance(current["termination"], dict):
                raise ValueError(f"插件原资源清理凭证格式无效，未准入。请核对 {session_id}.json 的 termination 对象")
            result.append(deepcopy(current))
        return result

    # LLM: 损坏与缺失不合并；这里抛出读取错误，让更高层决定是否能执行副作用。
    # 函数用途: 读取锁内最新记录，用于启动准入、交接和精确终态更新。
    def load(self, session_id: str) -> dict[str, object] | None:
        self._require_active()
        record = read_process_record(self.root, session_id)
        return record if record is not None else read_process_record(self.root / "finished", session_id)

    # LLM: 单条损坏保留错误；调用方需要全范围原子操作时必须拒绝有错误的清单。
    # 函数用途: 在一个一致的目录视图内枚举原 session 文件，记录无效项。
    def list_records(self, *, max_entries: int = _PROCESS_SESSION_SCAN_MAX_ENTRIES, max_ms: float | None = None
                     ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        self._require_active()
        if (type(max_entries) is not int or max_entries < 1
                or (max_ms is not None and (not math.isfinite(max_ms) or max_ms <= 0))):
            raise ValueError("invalid process record scan budget")
        # 默认额度只计本扫描线程自身CPU时间：同进程GIL/IO排队不算扫描工作，不能把高并发误判成目录过大；显式额度仍按墙钟严格。
        clock = time.monotonic if max_ms is not None else time.thread_time
        start = clock()
        deadline = start + (max_ms if max_ms is not None else _PROCESS_SESSION_SCAN_BASE_MS) / 1000
        names: list[tuple[str, int | None]] = []
        scanned_at = time.time()
        skip_settled = self.reuse_listed_records and self.skip_settled_records
        omit_settled = skip_settled or self._list_active_only
        # 默认额度随已见目录项线性增长；显式额度仍固定，超限拒绝整份选择，不返回半份停止/裁剪清单。
        with os.scandir(self.root) as entries:
            for count, entry in enumerate(entries, 1):
                if max_ms is None:
                    deadline = start + (_PROCESS_SESSION_SCAN_BASE_MS + count * _PROCESS_SESSION_SCAN_ENTRY_MS) / 1000
                if count > max_entries or clock() >= deadline:
                    raise ProcessSessionScanIncomplete("entry_limit" if count > max_entries else "deadline")
                if entry.name.startswith("bg-") and entry.name.endswith(".json"):
                    names.append((entry.name, _listed_inode(entry) if skip_settled else None))
        # deadline 保留最终目录项计数的额度，读取阶段不能继续无限延长。
        records, errors = [], []
        previous = _process_record_files(self.root) if self.reuse_listed_records else None
        # 免核复用只在上一轮逐文件核对后的全量兜底期内成立；到期这一轮逐个核对并刷新核对时刻。
        skip_settled = skip_settled and previous is not None and previous.fresh(scanned_at)
        current: _ProcessFileEntries = {}
        reused_unverified = False
        names.sort()
        visited = 0
        dir_fd = open_directory_beneath(self.root, ()) if previous is not None and names and _STAT_BY_DIR_FD else None
        try:
            for name, inode in names:
                if clock() >= deadline:
                    raise ProcessSessionScanIncomplete("deadline")
                visited += 1
                try:
                    if previous is None:
                        record = self.load(Path(name).stem)
                    else:
                        record, unverified = _read_listed_record(
                            self.root, name, previous.entries, current,
                            inode=inode if skip_settled else None, dir_fd=dir_fd, omit_settled=omit_settled,
                        )
                        reused_unverified = reused_unverified or unverified
                    if record == "settled":
                        self.listed_omitted_settled = True
                    elif record is not None:
                        records.append(record)
                except RetiredProcessRecord:
                    continue
                except (OSError, TypeError, ValueError) as exc:
                    report = process_session_error_report(exc, "process_session_store.validate", path=self.root / name)
                    report["coverage"] = "partial"
                    if self.reuse_listed_records:
                        report["read_side_effects"] = "none"
                    errors.append(report)
            if clock() >= deadline:
                raise ProcessSessionScanIncomplete("deadline")
        except ProcessSessionScanIncomplete as exc:
            if exc.reason == "deadline" and previous is not None and visited:
                if not omit_settled:
                    # 只为未完成的完整历史保留本轮已核指纹的正文；正常完成路径直接发表已降格的条目。
                    for record in records:
                        name = f"{record['session_id']}.json"
                        cached = current.get(name)
                        if cached is not None and cached[1] == "settled":
                            current[name] = (cached[0], record)
                # 名称以本次完整枚举为界，绝不累积已删除文件；保留旧表中未及检查的尾部。
                for name, _ in islice(names, visited, None):
                    if name in previous.entries:
                        current[name] = previous.entries[name]
                try:
                    _store_process_record_files(
                        self.root, _ProcessRecordFiles(current, previous.validated_at), dir_fd=dir_fd,
                        hot_snapshot=previous if omit_settled else None,
                    )
                except (OSError, ProcessSessionScanIncomplete):
                    pass  # 进度只作优化，仍向调用者报告原截止原因。
            raise
        else:
            if previous is not None:
                self.listed_unverified = reused_unverified
                validated_at = previous.validated_at if reused_unverified else scanned_at
                pending = None if errors else tuple(
                    (r["session_id"], process_completion_task(r)) for r in records if _completion_pending(r)
                )
                _store_process_record_files(
                    self.root, _ProcessRecordFiles(current, validated_at, pending), dir_fd=dir_fd,
                    hot_snapshot=previous if omit_settled else None,
                )
        finally:
            if dir_fd is not None:
                os.close(dir_fd)
        return records, errors

    # LLM: v1 沿原逐记录锁，v2/v3/v4 共用 revision CAS 和 redo；旧版本原样更新，不能迁移或覆盖坏记录。
    # 函数用途: 原子保存一条完整记录，返回磁盘接受的有效内容和新版本。
    def write(self, record: dict[str, object]) -> dict[str, object]:
        self._require_active()
        incoming = validate_process_record(record)
        # 历史记录已结清，不再接受旧执行体写回；不能把归档误当新预留覆盖原终态。
        session_id = incoming["session_id"]
        if (not (self.root / f"{session_id}.json").exists()
                and (self.root / "finished" / f"{session_id}.json").exists()):
            raise ProcessSessionRevisionConflict("archived process records are read-only")
        existing, effective = self._prepare_managed(incoming)
        return self._commit([(existing, effective)]).records[0]

    # LLM: 提交后失败使当前锁内视图失效；调用方必须退出上下文并通过正常恢复入口重新读取。
    # 函数用途: 安装固定批次，阻止调用者捕获待恢复异常后继续读取半份事务。
    def _commit(
        self, transitions: list[tuple[dict[str, object] | None, dict[str, object]]]
    ) -> ProcessSessionCommitReceipt:
        try:
            receipt = commit_process_records(self.root, transitions)
            self.list_changes.update((record["session_id"], record) for record in receipt.records)
            return receipt
        except ProcessSessionCommitPendingError:
            self.active = False
            raise

    # LLM: 同一句柄版本只能前进一次；命令、实例和任务/激活归属由纯记录合同校验，不允许隐式升 schema。
    # 函数用途: 在磁盘当前版本上准备一次托管记录更新，尚不修改文件。
    def _prepare_managed(
        self, incoming: dict[str, object]
    ) -> tuple[dict[str, object] | None, dict[str, object]]:
        existing = self.load(incoming["session_id"])
        expected = existing.get("revision") if existing else 0
        if incoming["revision"] != expected:
            raise ProcessSessionRevisionConflict("managed process revision conflict")
        effective = merge_process_record(existing, incoming) if existing else dict(incoming)
        return existing, {**effective, "revision": expected + 1}

    # LLM: scope 必须是宿主冻结身份；坏记录拒绝整批，v1/共享激活不参加；终态仅在调用方明确核验全部资源时纳入。
    # 函数用途: 在同一锁内冻结任务资源；管理清理可包含已结束命令的 host，普通任务停止仍只选未终态。
    def request_stop(
        self, scope: ProcessExecutionScope, *, include_terminal: bool = False, session_ids: frozenset[str] | None = None,
    ) -> ProcessSessionCommitReceipt:
        if not isinstance(scope, ProcessExecutionScope):
            raise TypeError("managed execution stop requires exact scope")
        return self._request_stop(scope, include_terminal=include_terminal, session_ids=session_ids).receipt

    def request_stop_with_coverage(
        self, scope: ProcessExecutionScope | ProcessActivationScope, *, include_terminal: bool = False,
        session_ids: frozenset[str] | None = None,
    ) -> ProcessStopSelection:
        """冻结可独立核验归属的记录，同时保留整批覆盖未确认的事实。"""
        if not isinstance(scope, ProcessExecutionScope) and (
            session_ids is not None or not isinstance(scope, ProcessActivationScope)
        ):
            raise TypeError("managed stop requires exact execution or activation scope")
        return self._request_stop(scope, include_terminal=include_terminal, session_ids=session_ids, allow_partial=True)

    def _request_stop(
        self, scope: ProcessExecutionScope | ProcessActivationScope, *, include_terminal: bool = False,
        session_ids: frozenset[str] | None = None, allow_partial: bool = False,
    ) -> ProcessStopSelection:
        if session_ids is None:
            records, errors = self.list_records()
            if errors and not allow_partial:
                raise ValueError("damaged managed process records prevent complete stop selection")
        else:
            records, errors = [], []
            for session_id in sorted(session_ids):
                record = self.load(session_id)
                if record is None:
                    raise FileNotFoundError(f"已冻结的受管进程会话记录缺失：{session_id}")
                records.append(record)
        managed = (record for record in records if record["schema"] in MANAGED_PROCESS_SESSION_SCHEMAS)
        if isinstance(scope, ProcessActivationScope):
            activation_scope = asdict(scope)
            selected = [record for record in managed if record.get("activation_scope") == activation_scope]
        else:
            selected = [
                record for record in managed
                if record.get("activation_scope") is None
                and (include_terminal or record["status"] not in PROCESS_TERMINAL_STATUSES)
                and ProcessExecutionScope(**record["execution_scope"]).matches(scope)
            ]
        transitions = [self._prepare_managed({**record, "stop_requested": True}) for record in selected]
        try:
            receipt = self._commit(transitions) if transitions else ProcessSessionCommitReceipt("", ())
        except ProcessSessionCommitPendingError as exc:
            if not allow_partial:
                raise
            # 只接回本次选择已经发布的 redo，进事务前恢复旧 redo 的错误仍由调用方处理。
            receipt = exc.receipt
        return ProcessStopSelection(receipt, len(errors))

    # LLM: 调用方必须先持久化原操作中的固定引用；原锁先恢复 redo，整批核验后逐条幂等删除，部分失败保留余项供重送。
    # 函数用途: 消费原管理结果已经接管的准确退出证据，不按当前插件或任务重新扫描删除。
    def consume_cleanup(self, references: tuple[dict, ...]) -> None:
        self._require_active()
        selected = []
        seen = set()
        for reference in references:
            validate_cleanup_reference(reference)
            session_id = reference["session_id"]
            if session_id in seen:
                raise ValueError("重复资源清理引用")
            seen.add(session_id)
            record = self.load(session_id)
            if record is not None:
                confirm_cleanup_reference(reference, record)
                selected.append(reference)
        for reference in selected:
            session_id = reference["session_id"]
            with locked_json_path(self.root / f"{session_id}.json"):
                record = self.load(session_id)
                if record is None:
                    continue
                confirm_cleanup_reference(reference, record)
                _append_log_retirement(self.root, record)
                unlink_file_beneath(self.root, (f"{session_id}.json",))
                self.list_changes[session_id] = None
            try:
                unlink_file_beneath(self.root, (f"{session_id}.json.lock",))
            except FileNotFoundError:
                pass  # best-effort: 侧车已被同一消费操作移除时无需重做。

    # LLM: 数量裁剪仍仅含普通终态；TTL额外接纳已确认退出且无停止/保留/通知义务的激活记录。
    #   只按可信finished_at判断超龄，不关闭进程、不替代资源释放或用explicit_stop标记代替消费读口。
    # 函数用途: 在原目录锁内清理数量超额或安全超龄记录，并返回实际删除的句柄。
    def prune_finished(self, max_finished: int | None = None, *, max_age_seconds: float | None = None,
                       now: float | None = None, is_notice_consumed: Callable[[str], bool] | None = None,
                       finished_only: bool = False, session_id: str | None = None) -> list[str]:
        self._require_active()
        if session_id is None:
            records, _errors = ([], []) if finished_only else self.list_records()
        else:
            record = _read_completion_candidate(self.root, session_id)
            records = [record] if record is not None else []
        history = self.root / "finished"
        locations = {record["session_id"]: self.root for record in records}
        # 活跃目录的收尾不反扫历史；只有维护通道显式选择历史时才枚举 finished/。
        if finished_only and history.exists():
            history_records, _history_errors = ProcessSessionTransaction(history).list_records()
            records += history_records
            locations.update((record["session_id"], history) for record in history_records)
        # finished/ 的位置证明通知已在搬家前核验消费；维护不能因缺少跨会话 resolver 永久保留历史。
        consumed = (lambda _notice: True) if finished_only and is_notice_consumed is None else is_notice_consumed
        return self._prune_records(records, locations, max_finished, max_age_seconds, now, consumed)

    # 函数用途: 候选仅供定位，原目录锁内按准确版本核验每条记录，过期或坏的索引不能授权删除。
    def prune_candidates(self, sweep, page, max_finished, max_age_seconds, now, consumed):
        self._require_active()
        self.prune_sweep = sweep
        rows, last_page = page
        records, removed = [], []
        deadline = _PROCESS_COMPLETION_DEADLINE.get()
        for kind, finished, sid, digest, notice, destination in rows:
            if deadline is not None and time.monotonic() >= deadline:
                break
            try:
                if kind == "notice" and destination == str(sweep.local_store) and not consumed(notice):
                    sweep.after = (kind, finished, sid)
                    continue
                record = _read_completion_candidate(self.root, sid)
                if record is None or _record_digest(record) != digest:
                    raise ProcessSessionRevisionConflict("待裁剪的后台命令已经换代")
                if max_finished is None:
                    removed.extend(self._prune_records([record], {sid: self.root}, None, max_age_seconds, now, consumed))
                else:
                    records.append(record)
            # keep: 提交已处理项的列表变化，忙项保留在游标之后交给原调度下一片。
            except (BlockingIOError, TimeoutError) as exc:
                _LOGGER.debug("PROCESS_PRUNE_CANDIDATE_DEFERRED session=%s error=%s", sid, type(exc).__name__)
                break
            # keep: 单条损坏或消费状态不明时保留原件，继续核对后面的健康候选。
            except (OSError, TypeError, ValueError, OverflowError, RecursionError, sqlite3.Error) as exc:
                _LOGGER.warning("PROCESS_PRUNE_RECORD_DEFERRED root=%s session=%s error=%s", self.root, sid, type(exc).__name__)
            sweep.after = (kind, finished, sid)
        else:
            sweep.complete = last_page
        if max_finished is None:
            return removed
        locations = {record["session_id"]: self.root for record in records}
        return self._prune_records(records, locations, max_finished, max_age_seconds, now, consumed)

    # 函数用途: 显式裁剪与日常候选共用原保留、通知消费、退出证明和按版本搬移合同。
    def _prune_records(self, records, locations, max_finished, max_age_seconds, now, consumed):
        finished = [
            record
            for record in records
            if record["status"] in PROCESS_TERMINAL_STATUSES
            and not record.get("retain_until_consumed", False)
            and record.get("activation_scope") is None
            and _completion_obligation_finished(record, consumed)
        ]
        finished.sort(
            key=lambda item: float(item.get("finished_at") or item.get("started_at") or 0),
            reverse=True,
        )
        selected = {record["session_id"]: record for record in finished[max(0, int(max_finished)) :]} if max_finished is not None else {}
        current_now = time.time() if now is None else float(now)
        # 激活退出证据只参加可信 TTL，不按历史数量淘汰；停用中的证据仍由 consume_cleanup 接管。
        activation_candidates = [
            record for record in records
            if record.get("activation_scope") is not None
            and record["status"] in PROCESS_TERMINAL_STATUSES
            and not record.get("stop_requested")
            and not record.get("retain_until_consumed", False)
            and _activation_exit_confirmed(record)
            and _completion_obligation_finished(record, consumed)
        ]
        for record in (*finished, *activation_candidates):
            if _record_ttl_expired(record, max_age_seconds, current_now):
                selected[record["session_id"]] = record
            # 尚需保留的普通历史立即离开活跃目录；共享激活的资源证据继续沿原清理/TTL 边界。
            if (record["session_id"] not in selected and record.get("activation_scope") is None
                    and (max_finished is None or self.prune_sweep is None or self.prune_sweep.complete)
                    and locations[record["session_id"]] == self.root):
                self.archive_session(record)
        removed = [session_id for session_id, record in selected.items()
                   if _unlink_session_if_unchanged(self.root, record, record_root=locations[session_id])]
        self.list_changes.update((session_id, None) for session_id in removed if locations[session_id] == self.root)
        return removed

    def archive_session(self, record: dict[str, object]) -> bool:
        self._require_active()
        if not _archive_session_if_unchanged(self.root, record):
            return False
        self.list_changes[record["session_id"]] = None
        return True

    def publish_list(self, before: str) -> bool:
        """投影已就绪时增量发布，构建中只记录本次事务的变更。"""
        self._require_active()
        published = False
        stamp = None
        try:
            stamp = _process_list_stamp(self.root)
            try:
                prior = process_list_publication(self.root)
            except (OSError, sqlite3.Error):
                prior = None
            if prior is not None and prior[1] == before:
                if self.list_changes or stamp != before:
                    publish_process_list(self.root, stamp, self.list_changes, rebuild=False)
                    published = True
                    if _publish_prune_changes(self.root, prior[0], self.list_changes):
                        return False
                else:
                    return False
            try:
                build = _checked_list_build(self.root)
            except FileNotFoundError:
                return not published and bool(self.list_changes)
            with closing(open_budgeted_sqlite(build, timeout=0)) as db, db:
                state = _ProcessListBuild.read(db)
                if (state.stamp != before or not db.execute(
                        "SELECT 1 FROM prune_coverage WHERE generation=? AND stamp=?", (state.generation, before),
                ).fetchone()):
                    return not published and bool(self.list_changes)
                for session_id, record in self.list_changes.items():
                    db.execute("DELETE FROM checked_names WHERE name=?", (f"{session_id}.json",))
                    # 只有已经发现、仍待读正文的名称，才可能被锁外旧读覆盖。
                    db.execute("""
                        INSERT OR IGNORE INTO mutations
                        SELECT ? WHERE (SELECT discovered FROM build)
                        AND EXISTS (SELECT 1 FROM names WHERE name=?)
                    """, (session_id, f"{session_id}.json"))
                    row = _process_list_row(session_id, record)
                    _index_prune_row(db, session_id, _prune_row(record, row))
                    if row is None:
                        db.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))
                        db.execute("DELETE FROM completion_tasks WHERE session_id=?", (session_id,))
                    else:
                        db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)", row[:5])
                        if row[5]:
                            db.execute("INSERT OR REPLACE INTO completion_tasks VALUES(?,?)", (row[0], row[5]))
                        else:
                            db.execute("DELETE FROM completion_tasks WHERE session_id=?", (row[0],))
                db.execute("UPDATE build SET stamp=?", (stamp,))
                db.execute("UPDATE prune_coverage SET stamp=?", (stamp,))
                entries = state.discovery_entries
                return not published and bool(self.list_changes) and (
                    entries is None or entries <= _PROCESS_LIST_MIGRATION_MAX_ENTRIES
                    or any(record is None for record in self.list_changes.values())
                )
        except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
            # 摘要延迟只影响覆盖，不能把正文提交后失败解释为重派许可。
            _LOGGER.warning("PROCESS_LIST_PUBLICATION_DEFERRED %s", type(exc).__name__)
        finally:
            if self.list_changes and not published:
                self._invalidate_deferred_list(same_stamp=stamp == before)
        return False

    def _invalidate_deferred_list(self, *, same_stamp: bool) -> None:
        key = str(self.root)
        with _PROCESS_RECORDS_PROJECTION_LOCK:
            # 已换代的目录会自然未命中，保留旧完整投影，直至下一次完整读取替换。
            if same_stamp:
                _PROCESS_RECORDS_PROJECTION_CACHE.pop(key, None)
            files = _PROCESS_RECORD_FILES_CACHE.get(key)
            if files is not None:
                _PROCESS_RECORD_FILES_CACHE[key] = replace(files, pending=None)
        if not same_stamp:
            return
        # 粗时钟下旧代次仍可能匹配；仅撤下可安全换代的派生库，保留日志和未完成的构建。
        try:
            target, _ = _checked_process_list_path(self.root)
            if ProcessSessionStore._projection_replace_ready(target):
                unlink_file_beneath(self.root, target.relative_to(self.root).parts)
        except FileNotFoundError:
            pass
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            _LOGGER.warning("PROCESS_LIST_INVALIDATION_DEFERRED %s", type(exc).__name__)


# LLM: pending状态优先保留；规范空目标{}无收件人，有目标必须有回执且消费读口明确证明结清，缺读口即保留。
# 函数用途: 判断历史完成通知义务是否已经结清，支持将目标记录传给跨会话库核验回调。
def _completion_obligation_finished(record: dict[str, object], consumed: Callable[..., bool] | None) -> bool:
    if record.get("completion_notification_status") == "pending":
        return False
    if not record.get("completion_target"):
        return True
    notice = str(record.get("completion_notice_id") or "").strip()
    if not notice or consumed is None:
        return False
    if getattr(consumed, "_accepts_record", False):
        return consumed(notice, record) is True
    return consumed(notice) is True


# LLM: TTL按可信结束时间清理退出、终止及维护确认从未启动的失联记录。
# 函数用途: 对可信完成时间执行保守的历史过期判断。
def _record_ttl_expired(record: dict[str, object], max_age_seconds: float | None, now: float) -> bool:
    finished = record.get("finished_at")
    status = record.get("status")
    if status not in {"exited", "killed"} and not (status == "not_started" and record.get("reason") == PROCESS_LOST_REASON):
        return False
    if type(finished) not in (int, float) or max_age_seconds is None:
        return False
    age = float(max_age_seconds)
    return (math.isfinite(finished) and math.isfinite(age) and math.isfinite(now)
            and float(finished) >= 86400.0 and 0 < age <= now - float(finished))


# LLM: 与 host 已结清的终态形状一致，但不导入 launcher，避免领域循环；停止中的记录没有独立退出证明。
# 函数用途: 判断激活记录是否具备参加 TTL 的退出事实。
def _activation_exit_confirmed(record: dict[str, object]) -> bool:
    if record.get("status") == "not_started":
        return record.get("reason") == PROCESS_LOST_REASON
    return record.get("status") == "exited" or (
        record.get("status") == "killed" and not record.get("stop_requested")
        and bool(record.get("reason")) and record.get("finished_at") is not None
    )


# LLM: 调用方持目录锁；先追加并同步准确日志身份，再允许删除唯一定位记录。这里只记责任，不删除日志。
# 函数用途: 为仍存在的日志追加耐久退役行；同步失败上抛，调用方保留 session。
def _append_log_retirement(root: Path, record: dict[str, object]) -> None:
    output_file = record.get("output_file")
    if not output_file:
        return
    try:
        info = os.lstat(output_file)
    except FileNotFoundError:
        return
    finished = record.get("finished_at")
    finished = time.time() if finished is None else finished
    row = {"schema": "background_log_retirement.v1", "session_id": record["session_id"],
           "output_file": str(output_file), "log_root": str(Path(output_file).parent),
           "dev": info.st_dev, "ino": info.st_ino, "finished_at": finished,
           "retire_after": finished + _LOG_RETIREMENT_DEFAULT_DAYS * 86400}
    try:
        parent = Path(output_file).parent.lstat()
    except FileNotFoundError:
        parent = None
    if (parent is not None and stat.S_ISDIR(parent.st_mode) and parent.st_dev == info.st_dev
            and stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
        # 跨设备号恢复需要独立的目录身份和未变的日志元数据。
        row["remount_proof"] = [parent.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    path = root / ".log_retirement.jsonl"
    try:
        before = path.lstat()
    except FileNotFoundError:
        before = None
    if before is not None and (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1):
        raise OSError("background log retirement ledger is not a regular single-link file")
    append_private_jsonl_records_unlocked(path, [row], sort_keys=True)
    # 现有追加原语关闭时 flush，但不 fsync；重开同一个普通文件同步后才丢 session 定位。
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened, current = os.fstat(descriptor), path.lstat()
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
                or (before is not None and (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino))):
            raise OSError("background log retirement ledger identity changed")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if os.name != "nt":
        descriptor = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


# LLM: 调用者持目录锁；叶锁内比较原记录和两次 nofollow 字节，退役责任耐久后才删除，侧车只随成功删除清理。
# 函数用途: 删除未并发更新的准确 session 及其锁文件，不立即清理日志或其他资源。
def _unlink_session_if_unchanged(root: Path, record: dict[str, object], *, record_root: Path | None = None) -> bool:
    record_root = root if record_root is None else record_root
    session_id = validate_session_id(record["session_id"])
    name = f"{session_id}.json"
    with locked_json_path(record_root / name):
        before = read_bytes_beneath(record_root, (name,))
        if (before is None or read_process_record(record_root, session_id) != record
                or read_bytes_beneath(record_root, (name,)) != before):
            return False
        try:
            _append_log_retirement(root, record)
        except OSError:
            return False
        unlink_file_beneath(record_root, (name,))
    unlink_file_beneath(record_root, (name + ".lock",))
    return True


def _archive_session_if_unchanged(root: Path, record: dict[str, object]) -> bool:
    """原目录事务内核对准确版本后搬家，只清理已释放的叶锁，永久目录锁保持原位。"""
    session_id = validate_session_id(record["session_id"])
    name = f"{session_id}.json"
    with locked_json_path(root / name):
        before = read_bytes_beneath(root, (name,))
        if (before is None or read_process_record(root, session_id) != record
                or read_bytes_beneath(root, (name,)) != before):
            return False
        history = root / "finished"
        ensure_private_dir(history, canonical_root=root)
        if (history / name).exists():
            raise ProcessSessionRevisionConflict("duplicate archived process record")
        os.replace(root / name, history / name)
    unlink_file_beneath(root, (name + ".lock",))
    return True


# LLM: 公共入口共用原目录锁和恢复；v2/v3/v4 原版本更新，v1 不参与按任务控制，共享激活另按完整归属冻结。
def _read_completion_candidate(root: Path, session_id: str) -> dict[str, object] | None:
    name = f"{validate_session_id(session_id)}.json"
    try:
        raw = read_bytes_beneath(root, (name,), max_bytes=_PROCESS_SESSION_RECORD_MAX_BYTES)
    except FileNotFoundError:
        return None
    if raw is None:
        return None
    try:
        return _decode_active_process_record(session_id, raw)
    except RetiredProcessRecord:
        return None


def _decode_active_process_record(session_id: str, raw: bytes) -> dict[str, object]:
    record = validate_process_record(json.loads(raw))
    if record["session_id"] != session_id:
        raise ValueError("managed process filename and record identity differ")
    return record


_PROCESS_COMPLETION_DEADLINE: ContextVar[float | None] = ContextVar(
    "process_completion_deadline", default=None,
)


@contextmanager
def process_completion_deadline(deadline: float):
    token = _PROCESS_COMPLETION_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _PROCESS_COMPLETION_DEADLINE.reset(token)


def _process_completion_wait_check():
    deadline = _PROCESS_COMPLETION_DEADLINE.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise BlockingIOError("PROCESS_COMPLETION_LOCK_DEFERRED")


# 类用途: 提供跨进程的后台会话存取，以及需要持锁多检查点的启动与停止事务。
# LLM: 目录投影仅用于初读内容；实际恢复、通知写回、停止与revision CAS仍读取原Store事务。
class ProcessSessionStore:
    # LLM: 构造只规范路径，不创建目录；缺失目录的纯查询保持无副作用。
    # 函数用途: 绑定一个后台会话权威目录。
    def __init__(self, root: str | Path) -> None:
        self.root = resolve_access_path(Path(root).expanduser())

    # LLM: 文件地址只由已校验句柄生成，不能接受分隔符、相对路径或不匹配正文的别名。
    # 函数用途: 返回 session 的原 JSON 路径。
    def record_path(self, session_id: str) -> Path:
        return self.root / f"{validate_session_id(session_id)}.json"

    # LLM: 原锁及 redo 顺序不变；wait_check 仅影响排队，取得锁后的恢复/提交不能因取消半途丢弃。
    # 函数用途: 获取可选有界等待的原互斥，补齐待恢复提交后开放一次短临界区。
    @contextmanager
    def transaction(self, *, wait_check: Callable[[], None] | None = None) -> Iterator[ProcessSessionTransaction]:
        if wait_check is None and _PROCESS_COMPLETION_DEADLINE.get() is not None:
            wait_check = _process_completion_wait_check
        options = {"wait_check": wait_check} if wait_check is not None else {}
        seed = False
        changed = False
        with locked_private_directory(self.root, lock_name=".process-sessions.lock", **options):
            before = _process_list_stamp(self.root)
            recovered = recover_process_commit(self.root)
            transaction = ProcessSessionTransaction(self.root)
            if recovered is not None:
                transaction.list_changes.update((record["session_id"], record) for record in recovered.records)
            try:
                yield transaction
                if transaction.active and (transaction.list_changes or transaction.list_directory_known):
                    seed = transaction.publish_list(before)
                    changed = bool(transaction.list_changes)
            finally:
                transaction.active = False
        if transaction.prune_sweep is not None:
            # 清理的接管有独立切片，不能在事务退出时顺带触发普通写入的同步建库。
            return
        workspace_only = (changed and self.root.name == "process_sessions"
                          and self.root == process_session_store_root(self.root.parent.parent))
        if seed or (workspace_only and not self.list_projection_current()):
            deadline = time.monotonic() + _PROCESS_SESSION_SCAN_BASE_MS / 1000
            caller_deadline = _PROCESS_COMPLETION_DEADLINE.get()
            if caller_deadline is not None:
                deadline = min(deadline, caller_deadline)
            try:
                self.maintain_list_projection(
                    max_entries=_PROCESS_LIST_MIGRATION_MAX_ENTRIES, deadline=deadline,
                    max_bytes=_PROCESS_LIST_MIGRATION_MAX_ENTRIES * _PROCESS_SESSION_RECORD_MAX_BYTES,
                    wait_check=wait_check, inline="workspace" if workspace_only else "managed",
                )
            except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
                _LOGGER.warning("PROCESS_LIST_PUBLICATION_DEFERRED %s", type(exc).__name__)

    def maintain_list_projection(
        self, *, max_entries: int, deadline: float, wait_check: Callable[[], None] | None = None,
        max_bytes: int = DEFAULT_RETENTION_SCAN_SLICE_BYTES, consumed_bytes: int = 0,
        run_write: Callable | None = None, projection_only: bool = False,
        inline: Literal["workspace", "managed"] | None = None,
    ) -> tuple[Literal["complete", "pending", "blocked", "deferred"], int, int]:
        """在一轮互斥内固定名称全集；正文分批锁外读、锁内核验发表。"""
        def lock(until=deadline):
            def check():
                if wait_check is not None:
                    wait_check()
                if time.monotonic() >= until:
                    raise BlockingIOError("process list build deadline")

            return locked_private_directory(self.root, lock_name=".process-sessions.lock", wait_check=check)

        def commit_lock():
            # 本片到期后不再启动新读；允许已读小批有一次短的代次校验与提交机会。
            return lock(max(deadline, time.monotonic() + _PROCESS_LIST_COMMIT_GRACE_SECONDS))

        remaining = min(max_entries, _PROCESS_LIST_MIGRATION_MAX_ENTRIES)
        visited = read_bytes = 0
        if remaining <= 0 or time.monotonic() >= deadline:
            return "deferred", visited, read_bytes

        def write(operation):
            return operation() if run_write is None else run_write(operation)

        def prepare():
            with lock():
                if projection_only:
                    _raise_if_process_redo_pending(self.root)
                else:
                    before = _process_list_stamp(self.root)
                    recovered = recover_process_commit(self.root)
                    if recovered is not None:
                        transaction = ProcessSessionTransaction(self.root)
                        transaction.list_changes.update((record["session_id"], record) for record in recovered.records)
                        transaction.publish_list(before)
                if self.list_projection_current() and (inline is not None or self._prune_published()):
                    return "complete", None, ()
                build = self._prepare_list_build()
                with closing(open_budgeted_sqlite(build, timeout=0)) as db:
                    state = _ProcessListBuild.read(db)
                    if not state.discovered:
                        state = self._discover_list_names(db, state)
                        entries = state.discovery_entries
                        if inline == "managed" and entries is not None and entries > remaining:
                            return "pending", None, ()
                    elif inline == "managed":
                        # 已发现的库可能已经增删过文件，按当前物理目录重新确认上限。
                        with os.scandir(self.root) as entries:
                            if next(islice(entries, remaining, None), None) is not None:
                                return "pending", None, ()
                    if state.needs_review and not db.execute(
                        "SELECT 1 FROM names WHERE name>? LIMIT 1", (state.after,),
                    ).fetchone():
                        state = self._review_list_names(db, state)
                    query = ("SELECT name,discovery_stamp,signature,facts FROM names LEFT JOIN checked_names USING(name) "
                             "WHERE name>? ORDER BY name LIMIT ?")
                    names = db.execute(query, (state.after, remaining + 1)).fetchall()
                    if not names and state.after:
                        # 未能核实的叶保留在原清单，下一轮维护只重看这些叶。
                        names = db.execute(query, ("", remaining + 1)).fetchall()
                return "pending", state, names

        try:
            result, state, names = write(prepare)
            if state is None:
                return result, visited, read_bytes
            if not names:
                return write(lambda: self._finish_list_build(lock, state, 0, [])), visited, read_bytes

            batch_size = PROCESS_SESSION_PAGE_MAX if inline else _PROCESS_LIST_MAINTENANCE_BATCH_ENTRIES
            limit = min(remaining, len(names))
            result = "deferred"
            for offset in range(0, limit, batch_size):
                indexed = []
                for name, discovery_stamp, verified, facts in names[offset:min(offset + batch_size, limit)]:
                    if time.monotonic() >= deadline:
                        break
                    if discovery_stamp != state.discovery_stamp:
                        # 升级前的旧构建可能留有已经失效的名称。
                        indexed.append((name, None, None, True, None))
                        continue
                    row = None
                    candidate = None
                    signature = None
                    valid = True
                    try:
                        session_id = validate_session_id(name[:-len(".json")])
                        available = max_bytes - consumed_bytes - read_bytes
                        if available <= 0:
                            break
                        if inline is None:
                            # 目录外写后重新列名，只有可信且五项指纹完全相同的叶能沿用上一片的摘要。
                            info = _listed_metadata(self.root, name, None)
                            if cache_entry_trustworthy(info.st_mtime_ns):
                                signature = json.dumps(cache_stat_signature(info))
                                if signature == verified:
                                    row, candidate = json.loads(facts)
                                    indexed.append((name, row, candidate, True, None))
                                    continue
                        raw = read_bytes_beneath(
                            self.root, (name,), max_bytes=min(available, _PROCESS_SESSION_RECORD_MAX_BYTES),
                        )
                        if raw is not None:
                            read_bytes += len(raw)
                            record = _decode_active_process_record(session_id, raw)
                            row = _process_list_row(session_id, record)
                            candidate = _prune_row(record, row)
                    except RetiredProcessRecord:
                        pass
                    except ManagedFileReadLimitExceeded as exc:
                        if exc.observed_bytes <= min(max_bytes, _PROCESS_SESSION_RECORD_MAX_BYTES):
                            break
                        valid = False
                    # keep: 单条不可读时只保留该文件名供下轮复核，余项继续建立索引。
                    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
                        _LOGGER.warning("PROCESS_LIST_RECORD_DEFERRED root=%s name=%s error=%s",
                                        self.root, name, type(exc).__name__)
                        valid = False
                    indexed.append((name, row, candidate, valid, signature))
                if not indexed:
                    break
                visited += len(indexed)
                result = write(lambda: self._finish_list_build(commit_lock, state, len(names) - offset, indexed))
                if result != "pending" or len(indexed) != min(batch_size, limit - offset):
                    break
                state = replace(state, after=indexed[-1][0])
            return result, visited, read_bytes
        except (BlockingIOError, FileNotFoundError, ProcessSessionRedoPending):
            # 竞争者可能已完成换代；截止或目录消失均无需另开事务。
            return ("complete" if self.list_projection_current() else "deferred"), visited, read_bytes

    def _discover_list_names(self, db: sqlite3.Connection, state: _ProcessListBuild) -> _ProcessListBuild:
        """一次持锁枚举名称并提交完整清单，目录项不跨进程重放。"""
        count = 0
        stamp = _process_list_stamp(self.root)

        def candidates(entries):
            nonlocal count
            for entry in entries:
                count += 1
                if entry.name.startswith("bg-") and entry.name.endswith(".json"):
                    yield entry.name, stamp

        with db:
            # 只有尚未完成首次列名的构建才在这里建立新一代。
            db.execute("DELETE FROM names")
            db.execute("DELETE FROM sessions")
            db.execute("DELETE FROM completion_tasks")
            db.execute("DELETE FROM prune_candidates")
            db.execute("DELETE FROM mutations")
            with os.scandir(self.root) as entries:
                db.executemany("INSERT INTO names VALUES (?,?)", candidates(entries))
            if _process_list_stamp(self.root) != stamp:
                raise BlockingIOError("process list discovery directory changed")
            cursor = json.dumps({"entries": count})
            generation = uuid4().hex
            db.execute("UPDATE build SET generation=?,stamp=?,discovery_stamp=?,cursor=?,after_name='',discovered=1",
                       (generation, stamp, stamp, cursor))
            db.execute("UPDATE prune_coverage SET generation=?,stamp=?,complete=0", (generation, stamp))
        return replace(state, generation=generation, stamp=stamp, discovery_stamp=stamp, cursor=cursor,
                       after="", discovered=True)

    # 函数用途: 原名单走到底才合并期间的所有外写，留住已核实的普通文件，补查新增、替换和未核项。
    def _review_list_names(self, db: sqlite3.Connection, state: _ProcessListBuild) -> _ProcessListBuild:
        count = 0

        # 函数用途: 只取目录项自带的普通文件编号，不能确认的叶仍由原读取路径拒绝或核实。
        def candidates(entries):
            nonlocal count
            for entry in entries:
                count += 1
                if entry.name.startswith("bg-") and entry.name.endswith(".json"):
                    inode = _listed_inode(entry)
                    yield entry.name[:-len(".json")], str(inode) if inode is not None else None

        with db:
            db.execute("CREATE TEMP TABLE observed(session_id TEXT PRIMARY KEY, inode TEXT) WITHOUT ROWID")
            with os.scandir(self.root) as entries:
                db.executemany("INSERT INTO observed VALUES(?,?)", candidates(entries))
            if _process_list_stamp(self.root) != state.stamp:
                raise BlockingIOError("process list review directory changed")
            # 最近写入的文件不缓存摘要。最后一次外写后才直接核过的叶，只在这一代目录内保留。
            db.execute("""
                INSERT OR IGNORE INTO names(name,discovery_stamp)
                SELECT o.session_id||'.json', ? FROM observed o
                LEFT JOIN checked_names c ON c.name=o.session_id||'.json'
                WHERE o.inode IS NULL OR (c.signature IS NOT ?
                      AND CAST(json_extract(c.signature,'$[1]') AS TEXT) IS NOT o.inode)
            """, (state.discovery_stamp, json.dumps({"stamp": state.stamp})))
            db.execute("DELETE FROM names WHERE substr(name,1,length(name)-5) NOT IN (SELECT session_id FROM observed)")
            # 消失和待核验的编号不能留下旧的活动、通知或裁剪位置。
            db.execute("DELETE FROM observed WHERE session_id IN (SELECT substr(name,1,length(name)-5) FROM names)")
            db.execute("DELETE FROM sessions WHERE session_id NOT IN (SELECT session_id FROM observed)")
            db.execute("DELETE FROM completion_tasks WHERE session_id NOT IN (SELECT session_id FROM observed)")
            db.execute("DELETE FROM prune_candidates WHERE session_id NOT IN (SELECT session_id FROM observed)")
            db.execute("DELETE FROM checked_names WHERE substr(name,1,length(name)-5) NOT IN (SELECT session_id FROM observed)")
            db.execute("DELETE FROM mutations")
            cursor = json.dumps({"entries": count})
            db.execute("UPDATE build SET cursor=?,after_name=''", (cursor,))
        return replace(state, cursor=cursor, after="")

    def _prepare_list_build(self) -> Path:
        try:
            build = _checked_list_build(self.root)
        except FileNotFoundError:
            return _new_list_build(self.root)
        stamp = _process_list_stamp(self.root)
        try:
            with closing(open_budgeted_sqlite(build, timeout=0)) as db:
                state = _ProcessListBuild.read(db)
                coverage = db.execute("SELECT stamp FROM prune_coverage WHERE generation=?", (state.generation,)).fetchone()
                if coverage is not None:
                    if state.discovered and (state.stamp != stamp or coverage[0] != stamp):
                        # 旧写者只推进 build.stamp。保留原代及尾部续点，覆盖须等补查结束才能签发。
                        cursor = json.dumps({"entries": state.discovery_entries, "review": True})
                        with db:
                            db.execute("UPDATE build SET stamp=?,cursor=?", (stamp, cursor))
                            db.execute("UPDATE prune_coverage SET stamp=?,complete=0", (stamp,))
                    return build
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_ERROR:
                raise
        except (sqlite3.DatabaseError, TypeError):
            pass
        build.unlink()
        return _new_list_build(self.root)

    def _finish_list_build(self, lock, state, count, indexed) -> Literal["complete", "pending", "blocked", "deferred"]:
        with lock():
            _raise_if_process_redo_pending(self.root)
            build = _checked_list_build(self.root)
            stamp = _process_list_stamp(self.root)
            with closing(open_budgeted_sqlite(build, timeout=0)) as db, db:
                current = _ProcessListBuild.read(db)
                if ((current.generation, current.after, current.cursor) != (state.generation, state.after, state.cursor)
                        or current.stamp != stamp
                        or (current.needs_review and state.stamp != stamp)
                        or not db.execute("SELECT 1 FROM build JOIN prune_coverage USING(generation,stamp)").fetchone()):
                    return "deferred"
                covered = len(indexed) == count
                blocked = False
                after = current.after
                for name, row, candidate, valid, signature in indexed:
                    mutated = db.execute("SELECT 1 FROM mutations WHERE session_id=?",
                                         (name[:-len(".json")],)).fetchone()
                    if not valid and mutated is None:
                        after = name
                        continue
                    if signature is not None and mutated is None:
                        db.execute("INSERT OR REPLACE INTO checked_names VALUES(?,?,?)",
                                   (name, signature, json.dumps((row, candidate))))
                    elif current.needs_review and mutated is None:
                        db.execute("INSERT OR REPLACE INTO checked_names VALUES(?,?,NULL)",
                                   (name, json.dumps({"stamp": current.stamp})))
                    if candidate is not None and mutated is None:
                        _index_prune_row(db, name[:-len(".json")], candidate)
                    if row is not None and mutated is None:
                        db.execute("INSERT OR REPLACE INTO sessions VALUES (?,?,?,?,?)", row[:5])
                        if row[5]:
                            db.execute("INSERT OR REPLACE INTO completion_tasks VALUES(?,?)", (row[0], row[5]))
                        else:
                            db.execute("DELETE FROM completion_tasks WHERE session_id=?", (row[0],))
                    db.execute("DELETE FROM names WHERE name=?", (name,))
                    if mutated is not None:
                        db.execute("DELETE FROM mutations WHERE session_id=?", (name[:-len(".json")],))
                    after = name
                if after != current.after:
                    db.execute("UPDATE build SET after_name=?", (after,))
                if covered and current.needs_review:
                    return "pending"
                if covered:
                    db.execute("UPDATE prune_coverage SET complete=1")
                    blocked = db.execute("SELECT 1 FROM names LIMIT 1").fetchone() is not None
                    covered = not blocked
                if covered:
                    db.execute("DELETE FROM checked_names")
                    db.execute("DELETE FROM publication")
                    db.execute("INSERT INTO publication VALUES (?,?)", (state.generation, stamp))
                    db.execute("DELETE FROM completion_coverage")
                    db.execute("INSERT INTO completion_coverage VALUES(?)", (state.generation,))
            if covered:
                target = _process_list_path(self.root)
                try:
                    _checked_process_list_path(self.root)
                except FileNotFoundError:
                    pass
                if not self._projection_replace_ready(target):
                    return "deferred"
                os.replace(build, target)
                # 同一目录原子换代；支持目录描述符的平台同步目录项。
                if _STAT_BY_DIR_FD:
                    descriptor = open_directory_beneath(self.root, tuple(target.parent.relative_to(self.root).parts))
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
            if blocked:
                return "blocked"
            if covered:
                return "complete"
            return "pending" if after != current.after else "deferred"

    @staticmethod
    def _projection_replace_ready(target: Path) -> bool:
        journal = target.with_name(target.name + "-journal")
        try:
            info = journal.lstat()
        except FileNotFoundError:
            return True
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not target.is_file():
            return False
        # SQLite 用旧库自己的回滚日志恢复。不能让旧日志关联新代的同名库。
        try:
            with closing(open_budgeted_sqlite(target, timeout=0)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("SELECT generation FROM publication").fetchone()
        except sqlite3.Error:
            return False
        try:
            journal.lstat()
        except FileNotFoundError:
            return True
        return False

    # LLM: v2/v3/v4 的提交后异常携带固定回执，调用方不能把异常当成记录没有写入。
    # 函数用途: 在互斥与恢复后保存一条记录，保留既有单条写入 API。
    def write(self, record: dict[str, object]) -> dict[str, object]:
        incoming = validate_process_record(record)
        with self.transaction() as transaction:
            return transaction.write(incoming)

    # LLM: 已存在目录的查询会完成待恢复文件安装；损坏 redo 时拒绝整次查询，不返回部分成功。
    # 函数用途: 读取可信记录，区分缺失、坏记录和已提交待恢复。
    def load(self, session_id: str) -> ProcessSessionLoadReport:
        try:
            self.record_path(session_id)
            if not self.root.exists():
                return ProcessSessionLoadReport({})
            with self.transaction() as transaction:
                try:
                    return ProcessSessionLoadReport(transaction.load(session_id) or {})
                except RetiredProcessRecord:
                    return ProcessSessionLoadReport({})
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            return ProcessSessionLoadReport(
                {}, process_session_error_report(exc, "process_session_store.load", path=self.root)
            )

    # LLM: 保持原二元组API和兼容关键字；预算仅约束缓存未命中的扫描，不再切换读取路径。
    # 函数用途: 返回独占的完整记录与错误，调用者修改不会污染冷热缓存。
    def completion_candidate(self, session_id: str) -> dict[str, object] | None:
        """只读活跃根的准确叶；存在 redo 时沿原事务恢复后重读。"""
        try:
            _raise_if_process_redo_pending(self.root)
            record = _read_completion_candidate(self.root, session_id)
            _raise_if_process_redo_pending(self.root)
            return record
        except ProcessSessionRedoPending:
            with self.transaction():
                return _read_completion_candidate(self.root, session_id)

    def list_records(
        self, *, cheap_checks: bool = True, max_entries: int | None = None, max_ms: float | None = None,
        active_only: bool = False,
    ) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        budget = {key: value for key, value in (("max_entries", max_entries), ("max_ms", max_ms)) if value is not None}
        records, errors = self._load_records_projection_cached(scan_budget=budget, active_only=active_only)
        return [deepcopy(record) for record in records], [deepcopy(error) for error in errors]

    def bounded_active_count(self, *, max_entries: int, max_ms: float) -> int | None:
        """不深拷贝命中缓存的全量记录，扫描被截断时拒绝用局部结果给出总数。"""
        records, errors = self._load_records_projection_cached(
            scan_budget={"max_entries": max_entries, "max_ms": max_ms}, active_only=True,
        )
        return None if errors else len(records)

    # 函数用途: 只返回有本任务通知目标的非终态，局部错误随已核实的下限一起交给调用者。
    def active_task_records(self, task_id: str) -> ProcessSessionListReport:
        if not task_id:
            raise ValueError("后台命令计数需要任务编号")
        records, errors = self._load_records_projection_cached(active_only=True, task_id=task_id)
        return ProcessSessionListReport(
            [deepcopy(r) for r in records if not r.get("activation_scope") and process_completion_task(r) == task_id],
            [deepcopy(error) for error in errors],
        )

    # 函数用途: 按任务索引选出仍在运行的候选，逐件按原文件核验，绝不将子集发布成完整列表。
    def _indexed_active_task(self, task_id: str, deadline: float):
        stamp = _process_list_stamp(self.root)
        try:
            with _read_process_list_db(self.root) as db:
                db.execute("BEGIN")
                if not db.execute("SELECT 1 FROM publication JOIN completion_coverage USING(generation) "
                                  "WHERE stamp=?", (stamp,)).fetchone():
                    return None
                rows = db.execute(
                    "SELECT c.session_id,s.digest FROM completion_tasks c LEFT JOIN sessions s USING(session_id) "
                    "WHERE c.task_id=? AND (s.terminal=0 OR s.terminal IS NULL) LIMIT ?",
                    (task_id, _PROCESS_SESSION_SCAN_MAX_ENTRIES + 1),
                ).fetchall()
        # absent: 老目录还没有本代任务索引，沿用原有界活动投影，保留其中的逐条错误。
        except (FileNotFoundError, sqlite3.Error):
            return None
        records, errors = [], []
        for sid, digest in rows:
            if time.monotonic() >= deadline or len(records) + len(errors) >= _PROCESS_SESSION_SCAN_MAX_ENTRIES:
                errors.extend(self._incomplete_list("task_page")[1])
                break
            try:
                record = _read_completion_candidate(self.root, sid)
                if (record is None or _record_digest(record) != digest or process_completion_task(record) != task_id
                        or record["status"] in PROCESS_TERMINAL_STATUSES or record.get("activation_scope")):
                    raise ProcessSessionScanIncomplete("source_changed")
                records.append(record)
            except (OSError, TypeError, ValueError, RecursionError, ProcessSessionScanIncomplete) as exc:
                errors.append(process_session_error_report(exc, "process_session_store.task", path=self.root))
        _raise_if_process_redo_pending(self.root)
        if stamp != _process_list_stamp(self.root):
            errors.extend(self._incomplete_list("source_changed")[1])
        return records, errors

    def list_projection_current(self) -> bool:
        try:
            published = process_list_publication(self.root)
            return published is not None and published[1] == _process_list_stamp(self.root)
        except (OSError, sqlite3.Error):
            return False

    def list_page(self, access_scope: ProcessAccessScope, *, limit: int, cursor: str = "") -> ProcessSessionPage:
        """读取写者投影中的单页，返回独占的原记录及覆盖错误。"""
        if (not access_scope.is_bound() or type(limit) is not int or not 1 <= limit <= PROCESS_SESSION_PAGE_MAX
                or not isinstance(cursor, str) or len(cursor) > 256):
            raise ValueError("invalid process list page scope, cursor or limit")
        scope = process_list_scope_key(asdict(access_scope))
        key = (str(self.root), "page", scope, cursor, limit)
        deadline = time.monotonic() + _PROCESS_SESSION_SCAN_BASE_MS / 1000

        def unavailable(reason):
            return ProcessSessionPage([], self._incomplete_list(reason)[1], cursor)

        result = self._bounded_list_read(
            key,
            lambda: self._read_list_page(access_scope, scope, limit, cursor, deadline),
            deadline,
            unavailable,
        )
        return deepcopy(result)

    def _read_list_page(self, access_scope, scope, limit, cursor, deadline) -> ProcessSessionPage:
        try:
            try:
                stamp = _process_list_stamp(self.root)
            except FileNotFoundError:
                return ProcessSessionPage([], [])
            _raise_if_process_redo_pending(self.root)
            try:
                rows, next_cursor, generation = read_process_list_page(
                    self.root, scope, stamp, cursor, limit, include_generation=True
                )
            except FileNotFoundError as exc:
                raise ProcessSessionScanIncomplete("projection_uninitialized") from exc
            except ProcessListProjectionUnavailable as exc:
                raise ProcessSessionScanIncomplete(exc.reason) from exc
            except sqlite3.Error as exc:
                raise ProcessSessionScanIncomplete(f"projection_{type(exc).__name__}") from exc
            except ValueError as exc:
                if cursor:
                    raise ProcessSessionScanIncomplete("cursor_invalid") from exc
                raise
            records = []
            errors = []
            last_examined = ""
            for session_id, digest in rows:
                # 留少量时间给原目录/redo末检；预算用完只交接已扫描的前缀。
                if time.monotonic() >= deadline - 0.01:
                    errors.extend(self._incomplete_list("deadline")[1])
                    next_cursor = f"{generation}:{last_examined}" if last_examined else cursor
                    break
                last_examined = session_id
                try:
                    name = f"{validate_session_id(session_id)}.json"
                    raw = read_bytes_beneath(
                        self.root, (name,), max_bytes=_PROCESS_SESSION_RECORD_MAX_BYTES,
                        snapshot_retries=int(_STAT_BY_DIR_FD),
                    )
                    record = validate_process_record(json.loads(raw)) if raw is not None else None
                    if (record is None or record.get("activation_scope") is not None
                            or record["session_id"] != session_id
                            or record["access_scope"] != asdict(access_scope)
                            or _record_digest(record) != digest):
                        raise ValueError("process record differs from its writer-published projection")
                    records.append(record)
                except RetiredProcessRecord:
                    continue
                except (OSError, TypeError, ValueError, RecursionError) as exc:
                    errors.append(process_session_error_report(
                        ProcessSessionScanIncomplete(f"page_record_{type(exc).__name__}"),
                        "process_session_store.page", path=self.root,
                    ))
            _raise_if_process_redo_pending(self.root)
            if _process_list_stamp(self.root) != stamp:
                raise ProcessSessionScanIncomplete("directory_changed")
            return ProcessSessionPage(records, errors, next_cursor)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            error = process_session_error_report(exc, "process_session_store.page", path=self.root)
            invalid_cursor = isinstance(exc, ProcessSessionScanIncomplete) and exc.reason.startswith("cursor_")
            return ProcessSessionPage([], [error], "" if invalid_cursor or isinstance(exc, ValueError) else cursor)

    # LLM: 先取完整未过滤快照，再在存储层筛选并只复制命中；空规范目标{}不欠通知，错误不被过滤。
    # 函数用途: 提供完成协调专用查询，避免每tick深拷贝全部历史记录。
    def completion_evidence(self, task_id, limit):
        """核对同一代写者发表的位置和原记录，仅按本任务编号定位。"""
        try:
            _raise_if_process_redo_pending(self.root)
            stamp = _process_list_stamp(self.root)
            rows = read_completion_task(self.root, stamp, task_id, limit)
            if len(rows) > limit:
                return ProcessSessionListReport(*self._incomplete_list('task_page'))
            records = []
            for sid, digest in rows:
                report = self.load(sid)
                if report.load_error:
                    return ProcessSessionListReport([], [report.load_error])
                if _record_digest(report.record) != digest or process_completion_task(report.record) != task_id:
                    return ProcessSessionListReport(*self._incomplete_list('source_changed'))
                records.append(report.record)
            _raise_if_process_redo_pending(self.root)
            if stamp != _process_list_stamp(self.root):
                return ProcessSessionListReport(*self._incomplete_list('source_changed'))
            return ProcessSessionListReport(records, [])
        except (OSError, sqlite3.Error, ProcessListProjectionUnavailable) as exc:
            return ProcessSessionListReport([], [process_session_error_report(exc, 'process_session_store.task')])

    def _indexed_pending_records(self, task_id: str, deadline: float):
        """在原有有界读者内核验本代候选；不把候选子集发布成目录投影。"""
        files = _process_record_files(self.root)
        if not files.fresh(time.time()):
            return None
        try:
            stamp = _process_list_stamp(self.root)
            rows = read_pending_completions(self.root, stamp, task_id, _PROCESS_SESSION_SCAN_MAX_ENTRIES)
            if len(rows) > _PROCESS_SESSION_SCAN_MAX_ENTRIES:
                return None
            indexed = {(sid, task) for sid, _, task in rows}
            if any(pair not in indexed for pair in files.pending if not task_id or pair[1] == task_id):
                return None
            records = []
            # 与目录扫描按完整文件名排序一致，包括句柄互为前缀的情况。
            for sid, digest, task in sorted(rows, key=lambda row: f"{row[0]}.json"):
                if time.monotonic() >= deadline:
                    raise ProcessSessionScanIncomplete("deadline")
                if not digest:
                    return None
                name = f"{validate_session_id(sid)}.json"
                record, _ = _read_listed_record(self.root, name, {}, {}, expected_digest=digest)
                if (record is None or record.get("activation_scope") is not None
                        or not _completion_pending(record) or process_completion_task(record) != task):
                    return None
                records.append(record)
            _raise_if_process_redo_pending(self.root)
            if (stamp == _process_list_stamp(self.root) and files.fresh(time.time())
                    and _process_record_files(self.root) is files):
                return records
        except (OSError, sqlite3.Error, ProcessListProjectionUnavailable, ValueError, TypeError, RecursionError):
            return None
        return None

    def list_pending_completion_records_report(
        self, *, owner_key: str = "", task_id: str = "", cheap_checks: bool = True
    ) -> ProcessSessionListReport:
        owner, task = str(owner_key or "").strip(), str(task_id or "").strip()
        records, errors = self._load_records_projection_cached(pending_only=True, task_id=task)
        matched = []
        for record in records:
            if not _completion_pending(record):
                continue
            target = record["completion_target"]
            if owner and str(target.get("owner_key") or "").strip() != owner:
                continue
            if task and str(target.get("task_id") or "").strip() != task:
                continue
            matched.append(deepcopy(record))
        return ProcessSessionListReport(matched, [deepcopy(error) for error in errors])

    # LLM: 全量投影与按任务的通知候选隔离；候选重验正文与摘要，公开 API 负责复制。
    #   信任在读前冻结，发布时只核目录身份；不因慢读跨过保护窗口而将旧视图变可信。
    #   普通列表和完成候选都只观察原子发表，不获取写锁。同根同模式的并发未命中合并读取。
    #   pending_only 只给完成协调读口：结果里的已结清记录可能是核对期内免 stat 复用的对象，调用方只取待通知记录；
    #   这样的结果不发布为目录投影，目录投影始终来自逐个核对过的扫描。
    # 函数用途: 复用目录内容投影，不缓存通知结论或暴露可变对象给外部。
    def _load_records_projection_cached(self, *, cheap_checks: bool = True, scan_budget: dict | None = None,
                                        pending_only: bool = False, task_id: str = "", active_only: bool = False):
        started = time.monotonic()
        timeout = (scan_budget or {}).get("max_ms", _PROCESS_SESSION_SCAN_BASE_MS)
        if not math.isfinite(timeout) or timeout <= 0:
            exc = ValueError("invalid process record scan budget")
            return [], [process_session_error_report(exc, "process_session_store.list", path=self.root)]
        try:
            hit = _lookup_process_records_projection(self.root)
        except FileNotFoundError:  # absent: 根目录还没有，记录和恢复日志也都不在，不占用后台读者。
            if (time.monotonic() - started) * 1000 >= timeout:
                return self._incomplete_list("deadline")
            return [], []
        except OSError as exc:
            return [], [process_session_error_report(exc, "process_session_store.list", path=self.root)]
        if hit is not None and (pending_only or active_only or hit.records_complete):
            try:
                _raise_if_process_redo_pending(self.root)
            except (OSError, ProcessSessionRedoPending) as exc:
                return [], [process_session_error_report(exc, "process_session_store.list", path=self.root)]
            if (time.monotonic() - started) * 1000 >= timeout:
                return self._incomplete_list("deadline")
            if pending_only:
                return hit.pending_records, hit.errors
            return (hit.active_records if active_only else hit.records), hit.errors
        # 同根、同范围、同预算的冷读取合并。控制线程永远不接手卡住的文件系统读取。
        key = (str(self.root), pending_only, *sorted((scan_budget or {}).items()))
        if task_id:
            key += (task_id,)
        if active_only:
            key += ("active",)
        records, errors = self._bounded_list_read(
            key,
            lambda: self._scan_records_projection(scan_budget=scan_budget, pending_only=pending_only,
                                                  task_id=task_id, active_only=active_only),
            started + timeout / 1000,
            self._incomplete_list,
        )

        # 活跃读口只从本模式的结果取非终态；不原地修改共享结果。
        if active_only:
            records = [r for r in records if r["status"] not in PROCESS_TERMINAL_STATUSES]
        return records, errors

    def _bounded_list_read(self, key, operation, deadline, unavailable):
        with _PROCESS_RECORDS_PROJECTION_LOCK:
            batch = _PROCESS_RECORDS_SCAN_BATCHES.get(key)
            if batch is None:
                if sum(existing[0] == key[0] for existing in _PROCESS_RECORDS_SCAN_BATCHES) >= 2:
                    return unavailable("owner_reader_capacity")
                if not _PROCESS_RECORDS_SCAN_SLOTS.acquire(blocking=False):
                    return unavailable("reader_capacity")
                batch = _PROCESS_RECORDS_SCAN_BATCHES[key] = _ProcessRecordsScanBatch()
                leader = True
            else:
                batch.followers += 1
                leader = False
        if leader:
            def scan():
                try:
                    batch.result = operation()
                except (OSError, RuntimeError, TypeError, ValueError, RecursionError) as exc:
                    batch.result = unavailable(type(exc).__name__)
                finally:
                    with _PROCESS_RECORDS_PROJECTION_LOCK:
                        _PROCESS_RECORDS_SCAN_BATCHES.pop(key, None)
                    _PROCESS_RECORDS_SCAN_SLOTS.release()
                    batch.done.set()

            try:
                # 每次读取在提交方上下文的副本里运行（与 3.14t 上新建线程继承上下文一致，控制面容量类别等随调用方），
                #   读者线程自身的上下文保持为空，前一次读取设置的上下文变量不会留给下一次。
                _PROCESS_RECORDS_SCAN_READERS.submit(copy_context().run, scan).add_done_callback(
                    _report_reader_escape)
            except BaseException as exc:
                # T4-05：池的提交是原子的，抛错即作业不会执行，额度与合并批次在这里归还一次。只有 RuntimeError（起线程
                #   失败、池已关）按读不到返回；其余异常归还后原样上抛，不留下永远不完成的批次（同键读者会一直等到期限）。
                with _PROCESS_RECORDS_PROJECTION_LOCK:
                    _PROCESS_RECORDS_SCAN_BATCHES.pop(key, None)
                _PROCESS_RECORDS_SCAN_SLOTS.release()
                batch.done.set()
                if not isinstance(exc, RuntimeError):
                    raise
                return unavailable(type(exc).__name__)
        while (remaining := deadline - time.monotonic()) > 0:
            raise_if_cancelled()
            if batch.done.wait(min(0.05, remaining)):
                if time.monotonic() < deadline and batch.result is not None:
                    return batch.result
                break
        return unavailable("deadline")

    def _incomplete_list(self, reason: str):
        exc = ProcessSessionScanIncomplete(reason)
        return [], [process_session_error_report(exc, "process_session_store.list", path=self.root)]

    # 列表只观察原子发表的文件，未恢复 redo 时明确返回未知。
    # 函数用途: 按查询模式读取活跃集，只有完整核对的结果才可能发布目录投影。
    def _scan_records_projection(self, *, scan_budget: dict | None = None, pending_only: bool = False,
                                 task_id: str = "", active_only: bool = False):
        started = time.monotonic()
        verified_at = time.time()
        before = _process_dir_stat_key(self.root)
        # MC4-1201: 在读取这一刻冻结"本次读取是否可信"——读取前目录 mtime 已离开 2 秒窗口才允许
        #   把结果写进缓存;发布处只认这个事实,不用发布时的目录年龄(跨窗口延迟发布时旧结果不得
        #   变成可信缓存)。
        read_trusted = before is not None and cache_entry_trustworthy(before[3])
        try:
            if not self.root.exists():
                return [], []
            _raise_if_process_redo_pending(self.root)
            transaction = ProcessSessionTransaction(self.root)
            transaction.reuse_listed_records = True
            transaction.skip_settled_records = pending_only
            transaction._list_active_only = active_only
            budget = dict(scan_budget or {})
            max_ms = budget.pop("max_ms", _PROCESS_SESSION_SCAN_BASE_MS)
            if not math.isfinite(max_ms) or max_ms <= 0:
                raise ValueError("invalid process record scan budget")
            if active_only and task_id:
                selected = self._indexed_active_task(task_id, started + max_ms / 1000)
                if selected is not None:
                    return selected
            if pending_only:
                candidates = self._indexed_pending_records(task_id, started + max_ms / 1000)
                if candidates is not None:
                    return candidates, []
                _raise_if_process_redo_pending(self.root)
                before = _process_dir_stat_key(self.root)
                read_trusted = before is not None and cache_entry_trustworthy(before[3])
            remaining = max_ms - (time.monotonic() - started) * 1000
            if remaining <= 0:
                raise ProcessSessionScanIncomplete("deadline")
            records, errors = transaction.list_records(max_ms=remaining, **budget)
            complete = not transaction.listed_unverified
            _raise_if_process_redo_pending(self.root)
            if not pending_only and before != _process_dir_stat_key(self.root):
                raise ProcessSessionScanIncomplete("directory_changed")
            if (time.monotonic() - started) * 1000 >= max_ms:
                raise ProcessSessionScanIncomplete("deadline")
        except (OSError, TypeError, ValueError, RuntimeError) as exc:
            return [], [process_session_error_report(exc, "process_session_store.list", path=self.root)]
        if read_trusted and complete:
            _store_process_records_projection(
                self.root, before, records, errors, take_ownership=True, verified_at=verified_at,
                omitted_settled=transaction.listed_omitted_settled,
            )
        return records, errors

    # LLM: 与预留和交接共用锁；调用方先关闭旧执行轮准入；include_terminal 只扩展同一精确身份的退出证据。
    # 函数用途: 提交任务停止清单，插件准备收口可一并核验终态 host，信号仍在锁外发送。
    def request_stop(self, scope: ProcessExecutionScope, *, include_terminal: bool = False) -> ProcessSessionCommitReceipt:
        if not self.root.exists():
            return ProcessSessionCommitReceipt("", ())
        with self.transaction() as transaction:
            return transaction.request_stop(scope, include_terminal=include_terminal)

    def request_stop_with_coverage(
        self, scope: ProcessExecutionScope | ProcessActivationScope, *, include_terminal: bool = False,
    ) -> ProcessStopSelection:
        if not self.root.exists():
            return ProcessStopSelection(ProcessSessionCommitReceipt("", ()))
        with self.transaction() as transaction:
            return transaction.request_stop_with_coverage(scope, include_terminal=include_terminal)

    # 函数用途: 老列表仍能服务原分页，只有后台维护会补齐缺失的裁剪位置。
    def _prune_published(self) -> bool:
        with _read_process_list_db(self.root) as db:
            return bool(_prune_covered(db, _process_list_stamp(self.root)))

    # 函数用途: 前台和附接只选已发表的到期位置，接管旧目录的正文扫描由已有后台切片推进。
    def _prune_due(self, sweep, max_finished, max_age_seconds, now, consumed):
        deadline = _PROCESS_COMPLETION_DEADLINE.get()
        try:
            try:
                page = _read_prune_page(self.root, sweep, max_finished, max_age_seconds, now, consumed)
            # keep: 沿原目录事务先安装已提交的正文，待下一片从恢复后的代次重新取候选。
            except ProcessSessionRedoPending:
                with self.transaction() as transaction:
                    transaction.prune_sweep = sweep
                return []
            # keep: 派生构建库损坏交回原维护入口重建，绝不改为同步列出用户目录。
            except sqlite3.DatabaseError as exc:
                _LOGGER.warning("PROCESS_PRUNE_BUILD_UNREADABLE path=%s error=%s", _process_list_build_path(self.root), exc)
                page = None
            if page is None and deadline is not None:
                state, _, _ = self.maintain_list_projection(
                    max_entries=DEFAULT_RETENTION_SCAN_SLICE_ENTRIES, deadline=deadline,
                )
                if state in {"complete", "blocked"}:
                    page = _read_prune_page(self.root, sweep, max_finished, max_age_seconds, now, consumed)
        except sqlite3.Error as exc:
            raise ProcessSessionScanIncomplete(f"prune_projection_{type(exc).__name__}") from exc
        if page is None:
            return []
        if not page[0]:
            sweep.complete = True
            return []
        with self.transaction() as transaction:
            return transaction.prune_candidates(sweep, page, max_finished, max_age_seconds, now, consumed)

    # LLM: 原目录锁先恢复redo；省略数量只做TTL，旧数量调用保持原裁剪，通知未消费无证明时保留。
    # 函数用途: 回收安全的历史终态档案，返回实际删除列表；缺失目录无副作用。
    def prune_finished(self, max_finished: int | None = None, *, max_age_seconds: float | None = 86400.0,
                       now: float | None = None, is_notice_consumed: Callable[[str], bool] | None = None,
                       session_id: str | None = None, due: ProcessPruneSweep | None = None) -> list[str]:
        if self.root.exists():
            if due is not None:
                return self._prune_due(due, max_finished, max_age_seconds, time.time() if now is None else now,
                                       is_notice_consumed)
            with self.transaction() as transaction:
                return transaction.prune_finished(max_finished, max_age_seconds=max_age_seconds, now=now,
                                                  is_notice_consumed=is_notice_consumed, session_id=session_id)
        return []


# LLM: 诊断只公开错误分类、路径与已提交身份，不包含记录正文；调用者可以辨别提交后故障。
# 函数用途: 把存储错误转换为统一回执，避免未知安装状态被表现成没有资源。
def process_session_error_report(
    exc: BaseException, context: str, *, path: Path | None = None
) -> dict[str, object]:
    report = runtime_error_report(exc, context=context)
    if path is not None:
        report["path"] = str(path)
    if isinstance(exc, ProcessSessionRedoPending):
        report.update(
            error_code=exc.error_code,
            stage=exc.stage,
            coverage="partial",
            committed=exc.committed,
            committed_effects=list(exc.committed_effects) if exc.committed is True else "unknown",
            record_installation="unknown",
            read_side_effects="none",
            recovery_required=True,
            session_ids=list(exc.session_ids),
            repair_entry_point=exc.repair_entry_point,
            model_message="等待调度器通过 ProcessSessionStore.transaction 恢复原提交，再刷新会话状态。",
            operator_message="请通过原写事务核对并安装已发布的 redo，再重试只读查询。",
        )
        if exc.transaction_id is not None:
            report["transaction_id"] = exc.transaction_id
        if exc.session_id is not None:
            report["session_id"] = exc.session_id
        if exc.observation_error_type:
            report["observation_error_type"] = exc.observation_error_type
    elif isinstance(exc, ProcessSessionScanIncomplete):
        if exc.reason.startswith("cursor_"):
            action = "用相同访问范围从第一页重新读取，不传旧 cursor。"
        elif exc.reason.startswith("projection_"):
            action = "通过原 session_id 查看单条状态，待原会话写入或后台维护重新发布摘要后刷新列表。"
        elif exc.reason == "deadline":
            action = "用本次返回的 next_cursor 续读；若该字段为空，使用同一访问范围重新读取第一页。"
        else:
            action = "通过已知的会话 ID 查询单条状态，或等原读操作结束后刷新列表。"
        report.update(
            error_code="PROCESS_SESSION_LIST_INCOMPLETE",
            coverage="partial",
            reason=exc.reason,
            read_side_effects="none",
            next_action=action,
        )
    elif isinstance(exc, ProcessSessionCommitPendingError):
        report.update(
            committed=True,
            recovery_required=True,
            transaction_id=exc.receipt.transaction_id,
            session_ids=[record["session_id"] for record in exc.receipt.records],
        )
    return report
