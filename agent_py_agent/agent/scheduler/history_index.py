"""Owner-local、可按字节游标重放的调度历史投影；JSONL仍是原始账本。"""
from __future__ import annotations

import errno
import hashlib
import heapq
import json
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Iterable
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from itertools import islice
from pathlib import Path

from ..common import nofollow_fs, step_looks
from ..common.cache_freshness import cache_stat_signature, wal_stat_signature
from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    check_io_deadline,
    locked_json_path,
    seal_private_jsonl_tail_unlocked,
)
from ..common.nofollow_fs import ensure_private_dir, open_readonly_file_beneath
from ..io.sqlite_connection import sqlite_error_details
from ..io.sqlite_scope import (
    current_sqlite_owner,
    ensure_private_sqlite_birth,
    rebuild_damaged_projection,
    scoped_budgeted_connection,
    sqlite_connection_factory,
)

logger = logging.getLogger(__name__)

# 当前调度账本写事务里待补的历史投影（每项是一次已提交规范追加的派生索引写）；None 表示不延后、原地投影。
_DEFERRED_PROJECTIONS: ContextVar[list | None] = ContextVar("scheduler_history_deferred_projections", default=None)


# LLM: R2：调度账本写事务（quota→资产根→store.json 锁）内只做规范 JSONL 追加，派生 SQLite 投影登记到这里，
#   最外层事务释放全部锁之后再逐项补写；嵌套事务共用最外层清单。补写失败只告警，滞后由后台回填片续上，
#   不改变规范账本已提交的事实。清单只活在一次事务里，不跨事务保留。
# 函数用途: 让调度账本写锁不跨历史索引的 SQLite 写入。
@contextmanager
def deferred_history_projections():
    if _DEFERRED_PROJECTIONS.get() is not None:
        yield
        return
    pending: list = []
    token = _DEFERRED_PROJECTIONS.set(pending)
    try:
        yield
    finally:
        _DEFERRED_PROJECTIONS.reset(token)
        for project in pending:
            try:
                project()
            except Exception:
                logger.warning("SCHEDULER_HISTORY_PROJECTION_DEFERRED canonical=appended stage=flush", exc_info=True)


def _deadline_options(deadline):
    return {} if deadline is None else {"deadline_s": deadline}


def _sqlite_timeout(deadline):
    return 5 if deadline is None else max(0.0, min(5, deadline - time.monotonic()))



# LLM: 文件身份和首尾有界锚点只证明投影来源，不签发调度或投递权限。
# 函数用途: 在不整读历史的情况下取得稳定来源版本，prefix用于复核追加前的已覆盖范围。
class SchedulerHistorySourceChanged(BlockingIOError):
    """本批尚未追加，需等原历史锁或重新核对来源。"""


class _ProofBudgetExceeded(OSError):
    """本轮canonical读取额度不足；保持unknown，不能重新签发一份独立额度。"""


class _ProofReadBudget:
    def __init__(self, maximum, deadline, shared, receipt):
        self.maximum, self.deadline, self.shared, self.receipt = maximum, deadline, shared, receipt
        self.used = 0
        if shared is not None:
            self.deadline = min(deadline, shared.deadline) if deadline is not None else shared.deadline

    def remaining(self):
        if (self.deadline is not None and time.monotonic() >= self.deadline
                or self.shared is not None and self.shared.exhausted()):
            raise _ProofBudgetExceeded("共享调度终态证明预算已耗尽；保留候选并在下一维护片续验。")
        available = self.maximum - self.used
        if self.shared is not None:
            available = min(available, self.shared.max_bytes - self.shared.size)
        return max(0, available)

    def read(self, handle, count):
        if count > self.remaining():
            raise _ProofBudgetExceeded("本轮剩余canonical字节额度不足以完成源快照；保留候选，不扩大预算。")
        raw = handle.read(count)
        self.used += len(raw)
        self.receipt["bytes_read"] = self.used
        if self.shared is not None:
            self.shared.charge(size=len(raw))
        return raw


def _open_history_source(path):
    if (nofollow_fs._supports_dir_fd() and getattr(os, "O_NOFOLLOW", 0)
            and getattr(os, "O_DIRECTORY", 0)):
        return open_readonly_file_beneath(path.parent, (path.name,))
    parts = (path.name,)
    target = nofollow_fs._portable_path(path.parent, parts, create=False)
    parents = nofollow_fs._portable_snapshot_parents(path.parent, parts)
    before, changed = nofollow_fs.file_identity_snapshot(target)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise nofollow_fs.NoFollowPathError("scheduler history must be a regular single-link file")
    descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        opened = os.fstat(descriptor)
        nofollow_fs._portable_snapshot_identity(
            target, before, opened, changed, nofollow_fs.file_descriptor_change_ns(descriptor, opened))
        if parents != nofollow_fs._portable_snapshot_parents(path.parent, parts):
            raise nofollow_fs.NoFollowPathError("scheduler history parent changed during open")
    except BaseException as error:
        nofollow_fs._close_snapshot_fds([descriptor], error)
        raise
    return descriptor


def _snapshot(path, *, prefix=None, read_budget=None):
    try:
        descriptor = _open_history_source(path)
    except FileNotFoundError:
        return {"stamp": [], "head": "", "tail": ""}
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        size = before.st_size if prefix is None else min(prefix, before.st_size)
        head = (handle.read(min(4096, size)) if read_budget is None
                else read_budget.read(handle, min(4096, size)))
        handle.seek(max(0, size - 4096))
        tail = (handle.read(min(4096, size)) if read_budget is None
                else read_budget.read(handle, min(4096, size)))
        after = os.fstat(handle.fileno())
        stamp = [before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns]
        check = [after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns]
        if stamp != check:
            raise BlockingIOError("history changed during snapshot")
        current, _ = nofollow_fs.file_identity_snapshot(path)
        if current.st_ino != before.st_ino or current.st_dev != before.st_dev:
            raise BlockingIOError("history identity changed")
    return {"stamp": stamp, "head": hashlib.sha256(head).hexdigest(), "tail": hashlib.sha256(tail).hexdigest()}


def _verify_exact_source(path, handle, snapshot):
    expected = snapshot["stamp"]
    try:
        current, _ = nofollow_fs.file_identity_snapshot(path)
        observed = os.fstat(handle.fileno()), current
    except OSError as exc:
        raise BlockingIOError(errno.EAGAIN, "scheduler history could not be verified after exact read") from exc
    for info in observed:
        if (info.st_nlink != 1 or [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns] != expected):
            raise BlockingIOError(errno.EAGAIN, "scheduler history changed during exact read")


def history_source_watermark(path: Path) -> tuple[int, ...]:
    """只取规范账本元数据，为已经核验的维护回执检查来源是否变化。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


# LLM: 与索引进度同一快照格式(设备/inode/长度/时间戳 + 开头与末尾4KiB摘要)，只读、不取源锁、不写索引；
#      只给调度拍准入证明记录证明时刻的来源，事务内据此复核"其后只是纯追加"。
# 函数用途: 取得历史来源锚点；来源缺失、读取中变化或不可读时返回None。
def history_source_anchor(path: Path) -> dict | None:
    try:
        snapshot = _snapshot(Path(path))
    except OSError:
        return None
    return snapshot if snapshot["stamp"] else None


# LLM: 与 _extends 同一证明：同设备同inode、只增不减、锚点长度处开头与末尾4KiB摘要逐字节一致；另要求锚点长度处
#      恰为行尾，增量区间[锚点长度,EOF)才能按整行顺扫。只读、不取源锁；读取失败或到期一律视为不可证明。
# 函数用途: 证明当前历史只是在锚点快照之后纯追加。
def history_source_extends(path: Path, anchor, *, deadline=None) -> bool:
    try:
        check_io_deadline(deadline)
        old = anchor["stamp"]
        prefix = _snapshot(Path(path), prefix=old[2])
        if not (len(old) == 5 and prefix["stamp"][:2] == old[:2] and prefix["stamp"][2] >= old[2]
                and prefix["head"] == anchor["head"] and prefix["tail"] == anchor["tail"]):
            return False
        if not old[2]:
            return True
        with os.fdopen(_open_history_source(Path(path)), "rb") as handle:
            handle.seek(old[2] - 1)
            return handle.read(1) == b"\n"
    except (OSError, KeyError, TypeError, IndexError):
        return False


# 本进程刚追加调度历史的owner根，供维护拍只看有变化的owner；超出上限的最早提示丢弃，由维护兜底轮补上。
_HISTORY_CHANGE_HINT_MAX_COUNT = 256
_HISTORY_CHANGE_HINTS: dict[str, None] = {}


def note_history_change(history_path) -> None:
    """纯进程提示：只记owner根字符串，不读写文件；字典单步操作即可，不加锁。"""
    path = Path(os.path.abspath(os.fspath(history_path)))
    if path.parts[-3:] != ("data", "scheduler", "history.jsonl"):
        return
    key = str(path.parents[2])
    _HISTORY_CHANGE_HINTS.pop(key, None)
    _HISTORY_CHANGE_HINTS[key] = None
    while len(_HISTORY_CHANGE_HINTS) > _HISTORY_CHANGE_HINT_MAX_COUNT:
        try:
            _HISTORY_CHANGE_HINTS.pop(next(iter(_HISTORY_CHANGE_HINTS)), None)
        except (StopIteration, RuntimeError):
            break


def take_history_changes() -> list[str]:
    """取走当前全部提示；并发新到的提示留给下一拍。"""
    taken = list(_HISTORY_CHANGE_HINTS)
    for key in taken:
        _HISTORY_CHANGE_HINTS.pop(key, None)
    return taken


# LLM: 索引只有查询和重放进度；原owner/schema解析器仍是行可信度裁决，所有连接均短借用并关闭。
# 类用途: 按run_id点查及job/时间顺序分页，按有界批次重建旧JSONL。
@dataclass(frozen=True)
class SchedulerHistoryCheckpoint:
    """只读投影进度，调度准入仍使用原历史证明。"""

    complete: bool
    cursor: int
    size: int
    generation: int
    rebuilt_at: float = 0.0
    stale: bool = False

    @property
    def status(self) -> dict[str, bool | int]:
        return {"complete": self.complete, "cursor": self.cursor,
                "size": self.size, "generation": self.generation}

    def needs_catch_up(self, slice_bytes: int) -> bool:
        return not self.complete and (self.stale or self.size - self.cursor > slice_bytes)


class SchedulerHistoryIndex:
    # LLM: 只建本owner同目录的投影；SQLite文件私有创建，拒绝链接及非常规文件。
    # 函数用途: 初始化可重建索引，不读取历史正文。
    def __init__(self, source: Path, owner: dict, parser, *, read_only: bool = False, on_indexed=None):
        self.source, self.owner, self.parser = Path(source), dict(owner), parser
        self._on_indexed = on_indexed
        # schema随文件名定版：旧版本仍打开原文件，本版本从不原地ALTER它，回滚后旧写者不会遇到多出的列。
        self.path = self.source.with_suffix(".index.v2.sqlite3")
        self.legacy_path = self.source.with_suffix(".index.sqlite3")
        if not read_only:
            self._install()

    def planning_stamp(self, source_info):
        """同一步的恢复和维护共享索引代次。历史文件本身每次现看，写入、提交后核对不用这里。"""
        if source_info is None or not stat.S_ISREG(source_info.st_mode) or source_info.st_nlink != 1:
            return None
        family = SchedulerHistoryIndex.planning_stamp, self.path
        source = cache_stat_signature(source_info)
        stamp = step_looks.known_record(family, source)
        if stamp is None:
            stamp = self.maintenance_stamp(source_info=source_info)
            if stamp is not None:
                step_looks.remember_record(family, source, stamp)
        return stamp

    def maintenance_stamp(self, *, source_info=None):
        """只复用已完成的维护；规范历史、索引或 SQLite 事务文件变更都重新核实。"""
        stamps = []
        for path in (self.source, self.path, self.path.with_name(self.path.name + '-wal'),
                     self.path.with_name(self.path.name + '-journal')):
            try:
                info = source_info if path == self.source and source_info is not None else path.lstat()
            except FileNotFoundError:
                if path in (self.source, self.path):
                    return None
                stamps.append(None)
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            # 只读连接也会创建或撤掉零字节 WAL，它没有数据库页，不撤销已经完成的维护。
            if path not in (self.source, self.path) and info.st_size == 0:
                stamps.append(None)
            else:
                stamps.append((wal_stat_signature if path.name.endswith("-wal") else cache_stat_signature)(info))
        return tuple(stamps)

    @staticmethod
    def _schema_status(conn):
        # 恢复的文件可能保留最后一个索引，却丢了数据表。目录核验不读历史正文或持久游标。
        tables, marker = conn.execute(
            "SELECT count(*) FILTER (WHERE type='table'), count(*) FILTER (WHERE type='index') "
            "FROM sqlite_master WHERE (type='table' AND name IN "
            "('history_state','history_rows','history_effects','history_line_versions')) "
            "OR (type='index' AND tbl_name='history_rows' AND name='history_job_status_trigger_time')"
        ).fetchone()
        return tables == 4 and marker == 1, 0 < tables < 4

    def _probe(self, *, deadline, schema_only=False):
        """读取可核实的既有续点；构造器只查安装标记，不读历史或解析进度。"""
        from ..io.readonly_sqlite import ProjectionReadUnavailableError, readonly_sqlite_connection

        try:
            if not self.path.lstat().st_size:
                return None
            with readonly_sqlite_connection(
                self.path, deadline=deadline, stable_wal_snapshot=True, require_private_directory=False,
            ) as conn:
                complete, _ = self._schema_status(conn)
                if complete:
                    return True if schema_only else self._state(conn)
        except FileNotFoundError:
            return None
        except ProjectionReadUnavailableError as exc:
            if exc.reason != "projection_file_missing":
                raise
        return None

    def _probe_for_writer(self, *, deadline, schema_only=False):
        # 只读预检不能挡住原写者恢复热日志或补建 WAL 侧车。权限、预算与损坏错误仍原样交给调用者。
        from ..io.readonly_sqlite import ProjectionReadUnavailableError

        for attempt in range(2):
            try:
                return self._probe(deadline=deadline, schema_only=schema_only)
            except ProjectionReadUnavailableError as exc:
                if not exc.retryable or exc.reason not in {"sqlite_hot_journal", "projection_generation_changed"}:
                    raise
                if exc.reason == "sqlite_hot_journal" or attempt:
                    return None
                check_io_deadline(deadline)

    # LLM: 安装只补齐本owner缺失的投影文件和既有schema，不读取、删除或改写规范历史。
    #      完整库构造时只做一次只读目录查询；补建时在原事务内复核，不能沿用缺表前的进度。
    # 函数用途: 用构造器原有流程创建私有SQLite文件及全部表索引。
    def _install(self, *, deadline=None):
        ensure_private_dir(self.source.parent)
        ensure_private_sqlite_birth(self.path)
        try:
            if self._probe_for_writer(deadline=deadline, schema_only=True):
                return
        except sqlite3.DatabaseError as error:
            if sqlite_error_details(error).get("category") != "structural":
                raise
            # 主身份的 Agent 构造时就打开本索引，它写坏了不能让整个网关起不来；JSONL 才是原始账本，备份后从头重放。
            rebuild_damaged_projection(self.path, error, lambda: {"source": _snapshot(self.source)})
            logger.warning("SCHEDULER_HISTORY_INDEX_REBUILT path=%s reason=%s source=%s", self.path, error, self.source)
        with closing(self._connect(**_deadline_options(deadline))) as conn:
            self._install_schema(conn)

    def _install_schema(self, conn):
        """安装与首片回填可共用连接；建表事务仍独立提交，重试时沿原 schema 复核。"""
        with conn:
            if self._schema_status(conn)[0]:
                return
            step_looks.forget_records((SchedulerHistoryIndex.planning_stamp, self.path))
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("BEGIN IMMEDIATE")
            complete, partial = self._schema_status(conn)
            if complete:
                return
            conn.execute("CREATE TABLE IF NOT EXISTS history_state (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            conn.execute("CREATE TABLE IF NOT EXISTS history_rows (generation INTEGER, run_id TEXT, job_id TEXT, "
                         "ended_at REAL, payload TEXT, position INTEGER, line_offset INTEGER, line_length INTEGER, "
                         "status TEXT, trigger TEXT, PRIMARY KEY(generation,run_id))")
            conn.execute("CREATE TABLE IF NOT EXISTS history_effects (generation INTEGER, run_id TEXT, payload TEXT, "
                         "position INTEGER, PRIMARY KEY(generation,run_id))")
            # 同一运行可能留下多条回执；精确匹配线程或领取代次时保留原行顺序。
            conn.execute("CREATE TABLE IF NOT EXISTS history_line_versions (generation INTEGER, run_id TEXT, "
                         "position INTEGER, line_length INTEGER NOT NULL, PRIMARY KEY(generation,run_id,position)) "
                         "WITHOUT ROWID")
            conn.execute("CREATE INDEX IF NOT EXISTS history_job_time ON history_rows(generation,job_id,ended_at DESC,run_id DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS history_time ON history_rows(generation,ended_at DESC,run_id DESC)")
            for name, fields in (
                ("status", "status"), ("trigger", "trigger"), ("status_trigger", "status,trigger"),
            ):
                for prefix, job in (("", ""), ("job_", "job_id,")):
                    conn.execute(f"CREATE INDEX IF NOT EXISTS history_{prefix}{name}_time ON history_rows"
                                 f"(generation,{job}{fields},ended_at DESC,run_id DESC)")

            if partial:
                # 按三张表主键取代次上界，下次有界回填由 _prepare 换代，不沿用残表中的定位。
                generation = max(self._state(conn)["generation"], *(
                    conn.execute(f"SELECT max(generation) FROM {table}").fetchone()[0] or 0
                    for table in ("history_rows", "history_effects", "history_line_versions")
                ))
                self._save(conn, {"generation": generation, "cursor": 0, "owner": self.owner,
                                  "stamp": [], "stale": True, "rebuilding": True})

    # LLM: 只读查询不能建缺库、迁移或修改源；写者由同一history文件锁串行。
    # 函数用途: 打开并由调用者关闭一个原生SQLite连接。
    def _connect(self, *, read_only=False, deadline_s=None):
        from ..io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            if read_only:
                raise
            self._install(deadline=deadline_s)
            logger.warning("SQLITE_SCHEMA_REINSTALLED store=scheduler_history path=%s", self.path)
            info = self.path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("invalid history index file")
        uri = self.path.as_uri() + ("?mode=ro" if read_only else "?mode=rw")
        options = {}
        if read_only and current_sqlite_owner() == self.path.parent:
            # 每次读取都有显式 BEGIN；只读连接归还时由车道回滚，写连接沿用原事务策略。
            options.update(factory=sqlite_connection_factory(), isolation_level=None)
        with close_sqlite_on_error(open_budgeted_sqlite(
            self.path, uri, uri=True, timeout=_sqlite_timeout(deadline_s), **options,
        )) as conn:
            conn.row_factory = sqlite3.Row
            return conn

    def _read_connection(self, deadline):
        """仅在本 owner 车道内复用物理连接；每笔查询重新取事务、源锚点与剩余预算。"""
        def prepare(conn):
            check_io_deadline(deadline)
            conn.execute(f"PRAGMA busy_timeout={int(_sqlite_timeout(deadline) * 1000)}")

        connect = partial(self._connect, read_only=True, **_deadline_options(deadline))
        return scoped_budgeted_connection(self.path, "history_ro", connect, prepare=prepare)

    # LLM: 单行持久进度绑定完整owner，不能把其他owner的索引当本人的结果。
    # 函数用途: 读取投影游标和已覆盖来源版本。
    def _state(self, conn):
        row = conn.execute("SELECT payload FROM history_state WHERE key='progress'").fetchone()
        return json.loads(row[0]) if row else {"generation": 1, "cursor": 0, "owner": self.owner,
                                              "stamp": [], "head": "", "tail": "", "errors": []}

    # LLM: 回放前验证来源；纯追加沿已证明前缀续跑，改写/截断/替换才退代重放，旧代行由维护片有界清除。
    # 函数用途: 识别追加、替换或截断，避免旧投影覆盖新账本。
    def _prepare(self, state, snapshot):
        if state.get("line_index") and self._matches(state, snapshot):
            return state
        if state.get("line_index") and self._extends(state, snapshot):
            # 已索引前缀逐字节锚点未变：只换来源快照，游标、代次与已回填行全部保留。
            # 外部写者(含回滚后的旧版)出现过，完成后重新核对一次旧派生遗留。
            return {**state, **snapshot, "legacy_retired": False}
        # 外部改写、截断、替换或旧格式需要从头有界重放，以免保留中部改写后的旧定位。
        old, new = state.get("stamp"), snapshot["stamp"]
        if not state.get("line_index"):
            reason = "line_index_missing"
        elif state.get("owner") != self.owner:
            reason = "owner_changed"
        elif not old or len(old) != 5 or not new or old[:2] != new[:2]:
            reason = "source_identity_changed"
        elif new[2] < old[2]:
            reason = "source_truncated"
        elif new[2] == old[2] and new[3] == old[3] and new[4] != old[4]:
            reason = "source_ctime_changed"
        else:
            reason = "source_prefix_changed"
        logger.info("SCHEDULER_HISTORY_REBUILD_REQUIRED reason=%s generation=%d cursor=%d",
                    reason, state["generation"] + 1, state["cursor"])
        return {**snapshot, "generation": state["generation"] + 1, "cursor": 0,
                "owner": self.owner, "errors": [], "line_index": True, "rebuilt_at": time.time(),
                "stale": True, "rebuilding": True}

    def _matches(self, state, snapshot):
        return state.get("owner") == self.owner and all(state.get(key) == value for key, value in snapshot.items())

    # LLM: 同设备同inode且长度严格变大，且上次快照末尾4KiB与开头4KiB摘要在原长度处逐字节一致，才认作追加。
    # 函数用途: 证明当前来源只是在已记录长度之后追加，不需要从头重放。
    def _extends(self, state, snapshot):
        old, new = state.get("stamp") or [], snapshot["stamp"]
        if (state.get("owner") != self.owner or len(old) != 5 or len(new) != 5 or old[:2] != new[:2]
                or new[2] <= old[2] or state.get("cursor", 0) > old[2]):
            return False
        prefix = _snapshot(self.source, prefix=old[2])
        return (prefix["stamp"][:2] == new[:2] and prefix["stamp"][2] >= old[2]
                and prefix["head"] == state.get("head") and prefix["tail"] == state.get("tail"))

    def _complete(self, state, snapshot):
        size = snapshot["stamp"][2] if snapshot["stamp"] else 0
        return (state.get("line_index") and self._matches(state, snapshot) and state["cursor"] == size
                and not state.get("pending") and not state.get("skipping"))

    def checkpoint(self, *, deadline=None) -> SchedulerHistoryCheckpoint:
        """只读取来源锚点和持久续点。索引不存在时保持只读，等待维护车道安装。"""
        check_io_deadline(deadline)
        snapshot = _snapshot(self.source)
        stamp = snapshot["stamp"]
        # 创建文件与事务建表之间可以被另一线程读到。
        state = self._probe(deadline=deadline) or {}
        size = stamp[2] if stamp else 0
        if not stamp:
            # 已见过规范历史的仓库仍沿原准入规则等待来源恢复。
            return SchedulerHistoryCheckpoint(not state.get("stamp"), 0, 0, state.get("generation", 0))
        complete = bool(self._complete(state, snapshot))
        same_prefix = complete or (state.get("line_index") and (self._matches(state, snapshot) or self._extends(state, snapshot)))
        return SchedulerHistoryCheckpoint(
            complete, state.get("cursor", 0) if same_prefix else 0, size, state.get("generation", 0),
            rebuilt_at=state.get("rebuilt_at", 0.0),
            stale=bool(not same_prefix or state.get("stale") or state.get("rebuilding")),
        )

    @staticmethod
    def _read_raw_line(handle, position, length, size, *, meter=None, require_newline=False):
        if type(position) is not int or type(length) is not int or not 0 < length <= position <= size:
            raise ValueError("invalid history line location")
        handle.seek(position - length)
        raw = handle.read(length) if meter is None else meter.read(handle, length)
        if len(raw) != length or (not raw.endswith(b"\n") and (require_newline or position != size)):
            raise ValueError("invalid history line boundary")
        return raw

    @classmethod
    def _read_line(cls, handle, position, length, size, *, meter=None, require_newline=False):
        return json.loads(cls._read_raw_line(handle, position, length, size, meter=meter, require_newline=require_newline))

    # LLM: 进度与本批行在同一个SQLite事务提交；失败不能提前消费旧游标。
    # 函数用途: 发布新的已回放位置及来源指纹。
    def _save(self, conn, state):
        step_looks.forget_records((SchedulerHistoryIndex.planning_stamp, self.path))
        conn.execute("INSERT INTO history_state(key,payload) VALUES('progress',?) "
                     "ON CONFLICT(key) DO UPDATE SET payload=excluded.payload", (json.dumps(state, ensure_ascii=False),))

    # LLM: effect保留最后原行，列表保留最后有效行；position让旧批次回填不能倒盖新追加。
    #      v2只存原行字节的SHA-256与定位，不再存原文与解析两份副本(旧版2x+体积)；读取一律按定位回读原行核验。
    # 函数用途: 按原schema和owner规则写入一个历史行的两种查找投影。
    def _put_record(self, conn, state, raw, offset, length, line=None):
        if line is None:  # 本写者追加：原行就是规范序列化(与 append_private_jsonl_records_unlocked 同一写法)。
            line = (json.dumps(raw, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            length = len(line)
        position = offset + length
        run_id = str(raw.get("run_id") or "")
        if run_id:
            conn.execute("INSERT INTO history_effects VALUES(?,?,?,?) ON CONFLICT(generation,run_id) DO UPDATE "
                         "SET payload=excluded.payload,position=excluded.position WHERE excluded.position>=history_effects.position",
                         (state["generation"], run_id, hashlib.sha256(line).hexdigest(), position))
            conn.execute("INSERT OR IGNORE INTO history_line_versions(generation,run_id,position,line_length) "
                         "VALUES (?,?,?,?)", (state["generation"], run_id, position, length))
        run, error = self.parser(raw, terminal=True)
        if error:
            state["errors"] = sorted(set(state["errors"]) | {error})
        elif run is not None:
            ended = float(run.get("ended_at") or run.get("created_at") or 0.0)
            conn.execute("INSERT INTO history_rows(generation,run_id,job_id,ended_at,payload,position,line_offset,"
                         "line_length,status,trigger) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(generation,run_id) DO UPDATE "
                         "SET job_id=excluded.job_id,ended_at=excluded.ended_at,payload=excluded.payload,position=excluded.position,"
                         "line_offset=excluded.line_offset,line_length=excluded.line_length,status=excluded.status,trigger=excluded.trigger "
                         "WHERE excluded.position>=history_rows.position", (state["generation"], str(run["run_id"]),
                         run["job_id"], ended, None, position,
                         offset, length, str(run.get("status") or ""), str(run.get("trigger") or "")))
        return position

    # LLM: 正常追加持同一个源锁；投影行先在未提交事务内写好，原私有JSONL追加是唯一提交点，进度随后提交。
    #      提交点之前的任何失败(链接/锁/快照/投影写入)回滚并原样上抛，规范账本一行未写；之后只剩进度/提交失败，
    #      回滚派生事务并告警，不把已落盘的规范终态报成失败，滞后快照由下一维护片按追加续跑补齐。
    # 函数用途: 把终态追加与可重放进度关联，不让旧数据未回填阻止新run直接点查。
    def append(self, records, *, deadline=None, source_proof=None):
        if not records:
            return
        step_looks.forget_records((SchedulerHistoryIndex.planning_stamp, self.path))
        if source_proof is not None:
            self._append_bounded(records, deadline, source_proof[0])
            return
        options = _deadline_options(deadline)
        if _DEFERRED_PROJECTIONS.get() is not None:
            # 调度账本写锁内：只持源锁追加规范行，投影等账本锁释放后补写。
            with locked_json_path(self.source, **options):
                seal_private_jsonl_tail_unlocked(self.source)
                sealed = _snapshot(self.source)
                append_private_jsonl_records_unlocked(self.source, records)
                self._defer_projection(records, sealed, deadline)
            return
        with locked_json_path(self.source, **options), closing(self._connect(**options)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                seal_private_jsonl_tail_unlocked(self.source)
                before = _snapshot(self.source)
                state, start, position = self._index_appended_rows(conn, records, before)
                append_private_jsonl_records_unlocked(self.source, records)
            except BaseException:
                conn.rollback()
                raise
            try:
                self._save_append(conn, state, start, position)
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
                conn.rollback()
                self._report_deferred_append(records, exc)

    def _append_bounded(self, records, deadline, expected_source):
        # 持源锁提交规范追加后，只尝试更新本批投影；截止后 SQLite 争用时不等待。
        with ExitStack() as locks:
            try:
                locks.enter_context(locked_json_path(self.source, blocking=False))
            except BlockingIOError as exc:
                raise SchedulerHistorySourceChanged("调度历史源锁繁忙，规范记录尚未追加。") from exc
            before = _snapshot(self.source)
            stamp = before["stamp"]
            source = (stamp[3], stamp[2], stamp[1], stamp[0], stamp[4]) if stamp else None
            if source != expected_source:
                raise SchedulerHistorySourceChanged("调度历史源已换代，规范记录尚未追加。")
            seal_private_jsonl_tail_unlocked(self.source)
            sealed = _snapshot(self.source)
            append_private_jsonl_records_unlocked(self.source, records)
            if _DEFERRED_PROJECTIONS.get() is not None:
                self._defer_projection(records, sealed, deadline)
                return
            self._project_appended(records, sealed, deadline)

    # LLM: 记下追加后的源指纹；补写时重新取源锁并核对指纹未变（期间无其它追加/换代），否则放弃本次投影交回填片。
    # 函数用途: 把一次已提交规范追加的投影登记到当前账本写事务，锁释放后补写。
    def _defer_projection(self, records, sealed, deadline):
        appended = _snapshot(self.source)
        _DEFERRED_PROJECTIONS.get().append(partial(self._project_deferred, records, sealed, appended, deadline))

    def _project_deferred(self, records, sealed, appended, deadline):
        try:
            with locked_json_path(self.source, blocking=False):
                if _snapshot(self.source) != appended:
                    raise SchedulerHistorySourceChanged("调度历史源在投影补写前已变化，交后台回填。")
                self._project_appended(records, sealed, deadline)
        except BlockingIOError as exc:
            self._report_deferred_append(records, exc)

    # 函数用途: 在已提交的规范追加之后写本批派生投影；失败只告警，由回填片续上。
    def _project_appended(self, records, sealed, deadline):
        try:
            with closing(self._connect(**_deadline_options(deadline))) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                state, start, position = self._index_appended_rows(conn, records, sealed)
                clean = (self._on_indexed is not None and state.get("legacy_retired") and not state.get("stale")
                         and not state.get("rebuilding") and self._complete(state, sealed)
                         and self._schema_status(conn)[0])
                appended = self._save_append(conn, state, start, position)
            # 索引已经提交且连接已关闭。只有连续追加到末尾、没有旧代待清的结果才交给维护拍。
            if clean and self._complete(state, appended):
                self._on_indexed(tuple(sealed["stamp"]), tuple(state["stamp"]))
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            self._report_deferred_append(records, exc)

    def _index_appended_rows(self, conn, records, before):
        state = self._prepare(self._state(conn), before)
        start = before["stamp"][2] if before["stamp"] else 0
        position = start
        for raw in records:
            position = self._put_record(conn, state, raw, position, None)
        return state, start, position

    def _save_append(self, conn, state, start, position):
        if state["cursor"] == start and not state.get("pending") and not state.get("skipping"):
            state["cursor"] = position
            state.pop("rebuilding", None)
        appended = _snapshot(self.source)
        state.update(appended)
        self._save(conn, state)
        conn.commit()
        return appended

    def _report_deferred_append(self, records, exc):
        logger.warning("SCHEDULER_HISTORY_PROJECTION_DEFERRED canonical=appended rows=%d path=%s error=%s",
                       len(records), self.path, type(exc).__name__)

    # LLM: 仅显式后台维护读取旧正文，每批最多256行/256KiB；部分长行保存有界片段，跨重启继续。
    #      conn由同一维护片复用；每批仍是独立短事务并在批间释放源锁，退代遗留行每批最多清max_rows行。
    # 函数用途: 分批回填历史，原行与游标同事务发布，错误不使游标无进展。
    def backfill(self, *, max_rows=256, max_bytes=262144, conn=None, deadline=None):
        options = _deadline_options(deadline)
        if conn is None:
            with closing(self._connect(**options)) as owned:
                return self.backfill(max_rows=max_rows, max_bytes=max_bytes, conn=owned, deadline=deadline)
        with locked_json_path(self.source, **options), conn:
            if deadline is not None:
                conn.execute(f"PRAGMA busy_timeout={int(_sqlite_timeout(deadline) * 1000)}")
            conn.execute("BEGIN IMMEDIATE")
            snapshot = _snapshot(self.source)
            state = self._prepare(self._state(conn), snapshot)
            size = snapshot["stamp"][2] if snapshot["stamp"] else 0
            used, rows, purged = 0, 0, 0
            if state.get("stale"):
                for table, key in (("history_rows", "generation,run_id"), ("history_effects", "generation,run_id"),
                                   ("history_line_versions", "generation,run_id,position")):
                    purged += conn.execute(f"DELETE FROM {table} WHERE ({key}) IN (SELECT {key} FROM {table} "
                                           "WHERE generation<? LIMIT ?)", (state["generation"], max_rows)).rowcount
                if not purged:
                    state.pop("stale")
            pending = bytes.fromhex(state.pop("pending", ""))
            skipping = state.pop("skipping", False)
            if state["cursor"] < size:
                descriptor = _open_history_source(self.source)
                with os.fdopen(descriptor, "rb") as handle:
                    handle.seek(state["cursor"])
                    while rows < max_rows and used < max_bytes:
                        if used and deadline is not None and time.monotonic() >= deadline:
                            break  # 保留已经读过的正文前缀及未完成行，下一片继续。
                        chunk = handle.readline(min(65536, max_bytes - used))
                        if not chunk:
                            break
                        used += len(chunk)
                        state["cursor"] += len(chunk)
                        if not skipping:
                            pending += chunk
                            if len(pending) > 1048576:
                                skipping, pending = True, b""
                                state["errors"] = sorted(set(state["errors"]) | {"SCHEDULER_HISTORY_ROW_TOO_LARGE"})
                        if chunk.endswith(b"\n") or state["cursor"] >= size:
                            rows += 1
                            if pending.strip() and not skipping:
                                try:
                                    raw = json.loads(pending)
                                except (ValueError, UnicodeError) as exc:
                                    state["errors"] = sorted(set(state["errors"]) | {type(exc).__name__})
                                else:
                                    if isinstance(raw, dict):
                                        length = len(pending)
                                        self._put_record(conn, state, raw, state["cursor"] - length, length, pending)
                                    else:
                                        state["errors"] = sorted(set(state["errors"]) | {"ValueError"})
                            pending, skipping = b"", False
            state["pending"], state["skipping"] = pending.hex(), skipping
            if _snapshot(self.source) != snapshot:
                raise BlockingIOError("history changed during backfill")
            complete = state["cursor"] == size and not pending and not skipping
            if complete:
                state.pop("rebuilding", None)
            self._save(conn, state)
            return {"complete": complete, "rows": rows, "bytes": used, "cursor": state["cursor"], "purged": purged,
                    "size": size, "generation": state["generation"], "rebuilt_at": state.get("rebuilt_at", 0.0),
                    "stale": bool(state.get("stale") or state.get("rebuilding")),
                    "legacy_retired": bool(state.get("legacy_retired"))}

    # LLM: 调度后台拍内的有界维护片：同一连接至少一批、再按预算连续多批，每批独立短事务；字节或墙钟预算任一耗尽即让出，
    #      游标与退代清理进度都在索引库内持久，重启后续跑。完整且核验后才退役旧版派生遗留。零预算即恰好一批。
    # 函数用途: 按调用方片预算推进回填与退代清理，不做整文件扫描。
    def maintain(self, *, max_bytes, deadline, io_deadline=None, checkpoint: SchedulerHistoryCheckpoint | None = None):
        total, result = {"complete": False, "rows": 0, "bytes": 0, "purged": 0, "rounds": 0}, {}
        options = _deadline_options(io_deadline)
        backfill_options = {} if io_deadline is None else {"deadline": io_deadline}
        # 车道已看到欠账时不再抢一次来源锁、开一次空载探针。续点只决定是否预检，
        # 不能授权沿用旧位置；backfill 仍在原锁与事务内重取数据库进度、核实来源。
        install = checkpoint is not None and not checkpoint.generation
        if install:
            ensure_private_dir(self.source.parent)
            ensure_private_sqlite_birth(self.path)
        elif checkpoint is None or checkpoint.complete:
            # 不把残余退代清理当作空载。持原来源门比对完整锚点；换代/追加/旧格式都交还原事务。
            with locked_json_path(self.source, **options):
                state = self._probe_for_writer(deadline=io_deadline)
                if (state and state.get("legacy_retired") and not state.get("stale") and not state.get("rebuilding")
                        and self._complete(state, _snapshot(self.source))):
                    return {**total, "complete": True, "rounds": 1, "cursor": state["cursor"], "size": state["cursor"],
                            "generation": state["generation"], "rebuilt_at": state.get("rebuilt_at", 0.0),
                            "stale": False, "cleanup_pending": False}
        with closing(self._connect(**options)) as conn:
            if install:
                self._install_schema(conn)
            while not total["rounds"] or (total["bytes"] < max_bytes and time.monotonic() < deadline):
                if io_deadline is not None:
                    if time.monotonic() >= io_deadline:
                        break
                    remaining_bytes = max_bytes - total["bytes"]
                    try:
                        result = self.backfill(conn=conn, max_bytes=min(262144, remaining_bytes), **backfill_options)
                    except BlockingIOError:
                        if not total["rounds"] or time.monotonic() < io_deadline:
                            raise
                        break  # 已提交的批次仍是有效续点。
                else:
                    result = self.backfill(conn=conn, **backfill_options)
                total["rounds"] += 1
                for key in ("rows", "bytes", "purged"):
                    total[key] += result[key]
                total.update({key: result[key] for key in
                              ("complete", "cursor", "size", "generation", "rebuilt_at", "stale") if key in result})
                if not result["bytes"] and not result["purged"]:
                    break
            if total["complete"]:
                total["cleanup_pending"] = bool(result["purged"] or not result["legacy_retired"])
                if (not result["purged"] and not result["legacy_retired"]
                        and (io_deadline is None or time.monotonic() < io_deadline)):
                    try:
                        retired = self._retire_legacy(conn, **backfill_options)
                    except BlockingIOError:
                        if io_deadline is None or time.monotonic() < io_deadline:
                            raise
                    else:
                        if retired is not None:
                            total["retired"] = retired
                            total["cleanup_pending"] = False
        return total

    # LLM: 只在v2投影完整且与当前来源快照逐项一致时执行一次；只退役旧版写者会拒绝的原地ALTER派生库
    #      (含其-wal/-shm)及旧派生备份*.bak；旧版仍可写的6列库与规范history.jsonl原样保留。持源锁，旧版连接不在途。
    # 函数用途: 清理旧派生索引遗留，使回滚后的旧版重建可写的索引而不是在多列表上崩溃。
    def _retire_legacy(self, conn, *, deadline=None):
        with locked_json_path(self.source, **_deadline_options(deadline)), conn:
            if deadline is not None:
                conn.execute(f"PRAGMA busy_timeout={int(_sqlite_timeout(deadline) * 1000)}")
            conn.execute("BEGIN IMMEDIATE")
            state = self._state(conn)
            if not self._complete(state, _snapshot(self.source)):
                return None
            if state.get("legacy_retired"):
                return []
            names = []
            if self._legacy_rejects_older_writer(**_deadline_options(deadline)):
                names += [self.legacy_path.name + suffix for suffix in ("", "-wal", "-shm", "-journal")]
            prefix = self.legacy_path.name + "."
            with os.scandir(self.source.parent) as entries:
                for entry in entries:
                    check_io_deadline(deadline)
                    if entry.name.startswith(prefix) and entry.name.endswith(".bak"):
                        names.append(entry.name)
            retired = []
            for name in sorted(names):
                check_io_deadline(deadline)
                try:
                    info = (self.source.parent / name).lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISREG(info.st_mode):
                    nofollow_fs.unlink_file_beneath(self.source.parent, (name,))
                    retired.append(name)
            state["legacy_retired"] = True
            self._save(conn, state)
        if retired:
            logger.info("SCHEDULER_HISTORY_LEGACY_INDEX_RETIRED path=%s files=%s", self.source.parent, retired)
        return retired

    # LLM: 只读打开旧文件看列集合；打不开或无表时视为未知并保留原样。
    # 函数用途: 判断旧派生库是否已被原地加列，旧版6值INSERT会在其上失败。
    def _legacy_rejects_older_writer(self, *, deadline_s=None):
        from ..io.sqlite_pool import open_budgeted_sqlite
        try:
            info = self.legacy_path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return False
            with closing(open_budgeted_sqlite(self.legacy_path, self.legacy_path.as_uri() + "?mode=ro",
                                              uri=True, timeout=_sqlite_timeout(deadline_s))) as legacy:
                columns = {row[1] for row in legacy.execute("PRAGMA table_info(history_rows)")}
        except (OSError, sqlite3.Error):
            return False
        return bool(columns & {"line_offset", "line_length", "status", "trigger"})

    # LLM: 双排序索引覆盖有/无job两种页；B+1只在本页解码，不做SQL临时排序。
    # 函数用途: 构造可被EXPLAIN核验的索引分页语句。
    def page_queries(self, *, job_id, limit, generation=1, since=None, until=None, statuses=(), trigger=""):
        queries = []
        for status in dict.fromkeys(statuses or ("",)):
            sql = "SELECT ended_at,run_id,line_offset,line_length FROM history_rows WHERE generation=?"
            args = [generation]
            for name, value in (("job_id", job_id), ("status", status), ("trigger", trigger)):
                if value:
                    sql += f" AND {name}=?"
                    args.append(value)
            if since is not None:
                sql += " AND ended_at>=?"
                args.append(float(since))
            if until is not None:
                sql += " AND ended_at<=?"
                args.append(float(until))
            sql += " ORDER BY ended_at DESC,run_id DESC LIMIT ?"
            queries.append((sql, (*args, limit + 1)))
        return queries

    @property
    def last_read_coverage(self) -> str:
        """保留既有查询属性；筛选覆盖由当前查询的结构化错误报告。"""
        return ""

    # LLM: 仅校验有界锚点，不同步回填；不完整索引只返回已覆盖结果并披露原因，版本不符不返回旧投影。
    # 函数用途: 在同一SQLite读快照中取当前页或准确run。
    def read(self, *, job_id="", limit=50, run_id=None, statuses=(), since=None, until=None, trigger="", deadline=None,
             classify_read_failure=False):
        try:
            options = _deadline_options(deadline)
            with locked_json_path(self.source, **options), self._read_connection(deadline) as conn:
                check_io_deadline(deadline)
                conn.execute("BEGIN")
                state = self._state(conn)
                snapshot = _snapshot(self.source)
                if not state.get("line_index") or not self._matches(state, snapshot):
                    return [], ["SCHEDULER_HISTORY_INDEX_INCOMPLETE"]
                errors = list(state["errors"])
                size = snapshot["stamp"][2] if snapshot["stamp"] else 0
                if state["cursor"] < size or state.get("pending") or state.get("skipping"):
                    errors.append("SCHEDULER_HISTORY_INDEX_INCOMPLETE")
                if run_id is not None:
                    row = conn.execute("SELECT e.position,v.line_length FROM history_effects AS e "
                                       "LEFT JOIN history_line_versions AS v USING(generation,run_id,position) "
                                       "WHERE e.generation=? AND e.run_id=?", (state["generation"], run_id)).fetchone()
                    if row is None:
                        return [], sorted(set(errors))
                    descriptor = _open_history_source(self.source)
                    with os.fdopen(descriptor, "rb") as handle:
                        raw = self._read_line(handle, row["position"], row["line_length"], size)
                        _verify_exact_source(self.source, handle, snapshot)
                    if not isinstance(raw, dict) or str(raw.get("run_id") or "") != run_id:
                        raise BlockingIOError("history changed during exact query")
                    return [raw], sorted(set(errors))
                statuses = tuple(str(item) for item in (statuses or ()) if item)
                queries = self.page_queries(
                    job_id=job_id,
                    limit=limit,
                    generation=state["generation"],
                    since=since,
                    until=until,
                    statuses=statuses,
                    trigger=str(trigger or ""),
                )
                candidates = heapq.merge(*(conn.execute(sql, args) for sql, args in queries),
                                          key=lambda row: (row["ended_at"] is not None, row["ended_at"], row["run_id"]),
                                          reverse=True)
                candidates = list(islice(candidates, limit + 1))
                if not candidates:
                    return [], sorted(set(errors))
                descriptor = _open_history_source(self.source)
                with os.fdopen(descriptor, "rb") as handle:
                    filtered = []
                    for row in candidates:
                        offset, length = row["line_offset"], row["line_length"]
                        raw = self._read_line(handle, offset + length, length, size)
                        if not isinstance(raw, dict) or str(raw.get("run_id") or "") != row["run_id"]:
                            raise ValueError("history line identity changed")
                        run, error = self.parser(raw, terminal=True)
                        if error or run is None:
                            raise ValueError(error or "history terminal line invalid")
                        filtered.append(run)
                    _verify_exact_source(self.source, handle, snapshot)
                return filtered, sorted(set(errors))
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            errors = ["SCHEDULER_HISTORY_READ_FAILED", type(exc).__name__]
            if classify_read_failure:
                code = getattr(exc, "sqlite_errorcode", None)
                busy = type(code) is int and (code & 0xFF) in {
                    sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN,
                }
                if isinstance(exc, OSError) or busy:
                    errors.append("SCHEDULER_HISTORY_INDEX_PENDING")
            return [], errors

    # LLM: 零字节的历史有两种：这个人还没有过任何一轮，或者原来有、正被清空重写。后一种要等索引重新核对，不能当成没有。
    # 函数用途: 看这个人的索引里是不是从没记过任何一轮。
    def never_indexed(self) -> bool:
        try:
            with self._read_connection(None) as conn:
                return conn.execute("SELECT 1 FROM history_effects LIMIT 1").fetchone() is None
        except (OSError, sqlite3.Error):  # keep: 索引还没建出来就是从没记过；建过但这次读不到，按可能记过处理，调用方会再来
            return not self.path.exists()

    def membership(self, run_ids: Iterable[str], *, deadline=None) -> tuple[frozenset[str], bool]:
        """在同一只读快照内按分片核对 run_id 归属；仅当索引完整且未滞后时返回权威结果。"""
        try:
            targets = tuple(rid for rid in dict.fromkeys(str(item or "") for item in run_ids) if rid)
            options = _deadline_options(deadline)
            with locked_json_path(self.source, **options), self._read_connection(deadline) as conn:
                conn.execute("BEGIN")
                snapshot = _snapshot(self.source)
                state = self._state(conn)
                if (not snapshot["stamp"] or not self._complete(state, snapshot)
                    or {"SCHEDULER_HISTORY_ROW_TOO_LARGE", "UnicodeDecodeError"}.intersection(state["errors"])
                ):
                    return frozenset(), False
                if not targets:
                    return frozenset(), True
                found = self._verified_members(conn, state, snapshot, targets, deadline=deadline)
                return (frozenset(), False) if found is None else (found, True)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return frozenset(), False

    def _empty_tick_prefix(self, state, snapshot, deadline):
        # 尚未见过来源的空投影只能证明空前缀。调用方仍须在原字节/时间预算内核对**全部**原件；
        # 旧水位丢失、换代、截断和坏行不能用本分支宣告无回执。
        return (deadline is not None and snapshot["stamp"] and state.get("owner") == self.owner
                and state.get("generation") == 1 and not state.get("line_index")
                and state.get("stamp") == [] and state.get("cursor") == 0
                and state.get("head") == state.get("tail") == "" and state.get("errors") == []
                and not state.get("pending") and not state.get("skipping"))

    # LLM: 索引未完成时只在本代投影等于或可证明为当前来源前缀时使用；命中逐行回读原文核验，
    #      未覆盖区[起点,EOF)由调用方顺扫补齐，结果与整文件扫描一致而读量随剩余回填量收敛。
    #      deadline 只给调度拍：取源锁/SQLite 与逐行核验沿拍截止，到期返回None，与 membership() 同一取锁方式。
    # 函数用途: 返回已覆盖前缀内的已验证命中集合与未覆盖区起点；不可用时返回None。
    def prefix_membership(self, run_ids: Iterable[str], *, deadline=None) -> tuple[frozenset[str], int] | None:
        try:
            check_io_deadline(deadline)
            targets = tuple(rid for rid in dict.fromkeys(str(item or "") for item in run_ids) if rid)
            options = _deadline_options(deadline)
            with locked_json_path(self.source, **options), self._read_connection(deadline) as conn:
                conn.execute("BEGIN")
                snapshot = _snapshot(self.source)
                state = self._state(conn)
                if self._empty_tick_prefix(state, snapshot, deadline):
                    return frozenset(), 0
                if (not snapshot["stamp"] or not state.get("line_index") or state.get("skipping")
                        or {"SCHEDULER_HISTORY_ROW_TOO_LARGE", "UnicodeDecodeError"}.intersection(state["errors"])
                        or not (self._matches(state, snapshot) or self._extends(state, snapshot))):
                    return None
                start = state["cursor"] - len(bytes.fromhex(state.get("pending") or ""))
                found = (self._verified_members(conn, state, snapshot, targets, deadline=deadline)
                         if targets else frozenset())
                return None if found is None or start < 0 else (found, start)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return None

    # LLM: 与 prefix_membership 同一前缀证明和排除条件(skipping/ROW_TOO_LARGE/UnicodeDecodeError)；已覆盖前缀内
    #      按与 locate_terminals 相同的倒序逐行回读核验取每个运行最新的匹配终态。未覆盖区[起点,EOF)由调用方有界顺扫，
    #      尾段终态比前缀更晚、覆盖前缀结果。只读，不建索引、不回填；任何读取失败或到期都返回None。
    # 函数用途: 索引滞后时返回已覆盖前缀内已证明的终态与未覆盖区起点；前缀不可证明时返回None。
    def prefix_terminals(self, run_ids, matches, *, parser, deadline=None):
        try:
            check_io_deadline(deadline)
            options = _deadline_options(deadline)
            with locked_json_path(self.source, **options), self._read_connection(deadline) as conn:
                conn.execute("BEGIN")
                snapshot = _snapshot(self.source)
                state = self._state(conn)
                if self._empty_tick_prefix(state, snapshot, deadline):
                    return {}, 0
                if (not snapshot["stamp"] or not state.get("line_index") or state.get("skipping")
                        or {"SCHEDULER_HISTORY_ROW_TOO_LARGE", "UnicodeDecodeError"}.intersection(state["errors"])
                        or not (self._matches(state, snapshot) or self._extends(state, snapshot))):
                    return None
                start = state["cursor"] - len(bytes.fromhex(state.get("pending") or ""))
                terminals = self._verified_terminals(conn, state, snapshot, run_ids, matches, parser, deadline)
                return None if terminals is None or start < 0 else (terminals, start)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return None

    # LLM: 每个命中按记录的末字节位置回读原行并比对run_id，最后复核来源身份未变。
    # 函数用途: 在同一只读快照内分片核对run_id命中；任一行不一致返回None。
    def _verified_members(self, conn, state, snapshot, targets, *, deadline=None):
        found: set[str] = set()
        size = snapshot["stamp"][2]
        chunk_size = 500
        descriptor = _open_history_source(self.source)
        with os.fdopen(descriptor, "rb") as handle:
            for offset in range(0, len(targets), chunk_size):
                check_io_deadline(deadline)
                batch = targets[offset : offset + chunk_size]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    "SELECT run_id,position,(SELECT line_length FROM history_line_versions AS v "
                    "WHERE (v.generation,v.run_id,v.position)=(history_effects.generation,"
                    "history_effects.run_id,history_effects.position)) AS line_length "
                    f"FROM history_effects WHERE generation=? AND run_id IN ({placeholders})",
                    (state["generation"], *batch),
                )
                for row in rows:
                    check_io_deadline(deadline)
                    raw = self._read_line(handle, row["position"], row["line_length"], size)
                    if not isinstance(raw, dict) or str(raw.get("run_id") or "") != row["run_id"]:
                        return None
                    found.add(row["run_id"])
            _verify_exact_source(self.source, handle, snapshot)
        return frozenset(found)

    def locate_terminals(self, run_ids, matches, *, parser, deadline=None):
        """定位每个运行最新的匹配终态，保留同一运行的历史回执顺序。"""
        try:
            options = _deadline_options(deadline)
            with locked_json_path(self.source, **options), self._read_connection(deadline) as conn:
                conn.execute("BEGIN")
                state, snapshot = self._state(conn), _snapshot(self.source)
                if (not self._complete(state, snapshot)
                        or {"SCHEDULER_HISTORY_ROW_TOO_LARGE", "UnicodeDecodeError"}.intersection(state["errors"])):
                    return None
                if not snapshot["stamp"]:
                    return {}
                return self._verified_terminals(conn, state, snapshot, run_ids, matches, parser, deadline)
        except BlockingIOError:
            if deadline is not None and time.monotonic() >= deadline:
                return None
            raise
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            return None

    # LLM: 每个运行按 position 倒序回读本代全部行版本，取第一条可解析且匹配的终态即最新匹配终态；任一行身份不一致
    #      返回None，最后复核来源身份未变。供完整索引的 locate_terminals 与前缀证明的 prefix_terminals 共用。
    # 函数用途: 在同一只读快照内定位每个运行最新的匹配终态。
    def _verified_terminals(self, conn, state, snapshot, run_ids, matches, parser, deadline):
        size = snapshot["stamp"][2]
        terminals = {}
        descriptor = _open_history_source(self.source)
        with os.fdopen(descriptor, "rb") as handle:
            for run_id in run_ids:
                check_io_deadline(deadline)
                rows = conn.execute(
                    "SELECT position,line_length FROM history_line_versions "
                    "WHERE generation=? AND run_id=? ORDER BY position DESC",
                    (state["generation"], run_id),
                )
                for row in rows:
                    check_io_deadline(deadline)
                    raw = self._read_line(handle, row["position"], row["line_length"], size)
                    if not isinstance(raw, dict) or str(raw.get("run_id") or "") != run_id:
                        return None
                    terminal, _error = parser(raw, terminal=True)
                    if terminal is not None and matches(terminal):
                        terminals[run_id] = terminal
                        break
            _verify_exact_source(self.source, handle, snapshot)
        return terminals

    def terminal_run_proof(self, run_id, *, thread_id, cutoff, max_bytes=1048576, deadline=None, scan_budget=None):
        """点查仅作定位，按末字节位置重读原行；不创建索引、不回填、不用投影签发删除权。"""
        import math

        unknown = {"status": "unknown", "run_id": run_id, "thread_id": thread_id,
                   "side_effects": "not_started", "bytes_read": 0, "byte_scope": "canonical_source"}
        if (not isinstance(run_id, str) or not run_id.startswith("srun_")
                or type(max_bytes) is not int or max_bytes < 0):
            return {**unknown, "reason": "SCHEDULER_PROOF_ARGUMENT_INVALID"}
        meter = _ProofReadBudget(max_bytes, deadline, scan_budget, unknown)
        try:
            if meter.remaining() <= 0:
                raise _ProofBudgetExceeded("canonical证明读取字节额度为零；保留候选等待下一维护片。")
        except _ProofBudgetExceeded as exc:
            return {**unknown, "reason": "SCHEDULER_PROOF_BUDGET_EXHAUSTED", "message": str(exc)}
        try:
            from ..io.readonly_sqlite import readonly_sqlite_connection
        except ImportError as exc:
            return {**unknown, "reason": "SCHEDULER_PROOF_READONLY_SQLITE_UNAVAILABLE",
                    "error_type": type(exc).__name__, "message": str(exc)}
        try:
            with readonly_sqlite_connection(
                self.path, blocking=False, deadline=meter.deadline, require_private_directory=False,
            ) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                state, snapshot = self._state(conn), _snapshot(self.source, read_budget=meter)
                size = snapshot["stamp"][2] if snapshot["stamp"] else 0
                if not size or not self._complete(state, snapshot):
                    return {**unknown, "reason": "SCHEDULER_HISTORY_INDEX_INCOMPLETE"}
                row = conn.execute("SELECT e.payload,e.position,v.line_length FROM history_effects AS e "
                                   "LEFT JOIN history_line_versions AS v USING(generation,run_id,position) "
                                   "WHERE e.generation=? AND e.run_id=?", (state["generation"], run_id)).fetchone()
                if row is None:
                    return {**unknown, "reason": "SCHEDULER_PROOF_RUN_MISSING"}
                position, length = row["position"], row["line_length"]
                if type(position) is not int or type(length) is not int or not 0 < length <= position <= size:
                    return {**unknown, "reason": "SCHEDULER_PROOF_POSITION_INVALID"}
                # 留出第二次源快照的准确head/tail额度；不得读完行后才发现本片已超支。
                if length > meter.remaining() - 2 * min(4096, size):
                    raise _ProofBudgetExceeded("剩余额度不足以同时重读原行及复核源快照；保留候选。")
                descriptor = _open_history_source(self.source)
                with os.fdopen(descriptor, "rb") as handle:
                    try:
                        line = self._read_raw_line(handle, position, length, size, meter=meter, require_newline=True)
                        payload = json.loads(line)
                    except ValueError:
                        return {**unknown, "reason": "SCHEDULER_PROOF_ROW_BOUNDARY_INVALID"}
                if (hashlib.sha256(line).hexdigest() != row["payload"]
                        or _snapshot(self.source, read_budget=meter) != snapshot):
                    return {**unknown, "reason": "SCHEDULER_PROOF_SOURCE_CHANGED"}
                parsed, error = self.parser(payload, terminal=True)
                if error or parsed is None:
                    return {**unknown, "reason": error or "SCHEDULER_PROOF_SCHEMA_INVALID"}
                ended = parsed.get("ended_at")
                if (parsed.get("run_id") != run_id or parsed.get("thread_id") != thread_id
                        or parsed.get("owner") != self.owner
                        or parsed.get("status") not in {"done", "failed", "cancelled", "skipped"}
                        or parsed.get("delivery_status") not in {"sent", "suppressed", "local_only", "no_channel"}
                        or type(ended) not in (int, float) or not math.isfinite(ended) or not 0 < ended < cutoff
                        or parsed.get("cancel_requested_at") and parsed.get("cancel_cleanup_confirmed") is not True
                        or any(parsed.get(key) for key in ("delivery_pending", "consume_pending", "callback_pending"))):
                    return {**unknown, "reason": "SCHEDULER_PROOF_NOT_SETTLED"}
                return {**unknown, "status": "settled", "run_id": run_id, "thread_id": thread_id,
                        "owner": dict(self.owner), "terminal_status": parsed["status"], "ended_at": ended,
                        "execution_mode": (parsed.get("execution") or {}).get("mode", "followup"),
                        "source_generation": state["generation"], "source_stamp": snapshot["stamp"],
                        "source_position": position, "side_effects": "not_started"}
        except _ProofBudgetExceeded as exc:
            return {**unknown, "reason": "SCHEDULER_PROOF_BUDGET_EXHAUSTED", "message": str(exc)}
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            return {**unknown, "reason": "SCHEDULER_PROOF_READ_FAILED", "error_type": type(exc).__name__,
                    "message": str(exc)}
