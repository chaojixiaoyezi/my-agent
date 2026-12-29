# LLM: 有稳定去重键的发布以原dedupe文件冻结信号；POSIX祖先目录共享锁与owner维护排他锁覆盖准备、安装及失败重放。
#   本模块只管理发布安装，不消费唤醒、不运行模型、不扫描另一个队列；查询绝不修账。
# 模块用途: 让唤醒与观察在文件半写后重试同一份内容，避免重发、丢观察或把坏账当空账。
from __future__ import annotations

import errno
import json
import logging
import os
import sqlite3
import threading
import time
import weakref
from contextlib import ExitStack, closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any

from ..common.json_io import (
    append_private_jsonl_records_unlocked,
    locked_json_path,
    seal_private_jsonl_tail_unlocked,
    write_private_json_file_atomic,
    write_private_json_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
)
from ..common.opaque_id import validate_opaque_id
from ..gateway_parts.io import locked_file_transition
from ..io.verified_read_cache import registry_directory_key
from ..path_access_policy import real_path
from ..runtime_db.recovery_guard import sqlite_attempt_busy_timeout
from ..runtime_db.schema import RuntimeWriteFence
from ..runtime_errors import (
    DataCorruptionError,
    RecoverableRuntimeError,
    WakeLocatorSourceUnreadableError,
    compact_error_message,
    runtime_error_report,
)
from ..user_space.home_indexes import is_sqlite_busy
from .models import ObservationEvent, WakeSignal
from .store_io import read_jsonl_report
from .store_layout import ConversationStorage
from .thread_ledger_segments import (
    archive_dir_for,
    read_manifest,
    read_manifest_header,
    recover_pending,
)
from .thread_ready_index import changing
from .wake_poison import WAKE_STATUS_FAILED_PERMANENTLY

_SCHEMA = "wake_dedupe.v2"
# 发布记录字段：准备时观察账最后封存段号，配对观察跨封存段查找的下界。
_SEALED_SEQ_FIELD = "observation_sealed_through_seq"
_TASK_GUARDS = ContextVar("wake_task_responsibility_guards", default=())
_CURRENT_WAKE_ROOT_KEY: ContextVar[str | None] = ContextVar("wake_locator_root_key", default=None)
_LOG = logging.getLogger(__name__)
_KEPT_FILES_MOD = None
_WAKE_LOCATOR_MARK_PREFIX = "wake_task_responsibility:"


def _kept_files():
    global _KEPT_FILES_MOD
    if _KEPT_FILES_MOD is None:
        from ..user_space import kept_files as mod

        _KEPT_FILES_MOD = mod
    return _KEPT_FILES_MOD


class _InProcessRWGuard:
    def __init__(self) -> None:
        self._mu = threading.Lock()
        self._cond = threading.Condition(self._mu)
        self._readers: dict[int, int] = {}
        self._writer: int | None = None
        self._writer_depth = 0

    def acquire(self, *, exclusive: bool, blocking: bool) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer == tid:
                self._writer_depth += 1
                return
            if not exclusive:
                if tid in self._readers:
                    self._readers[tid] += 1
                    return
                if self._writer is not None:
                    if not blocking:
                        raise BlockingIOError(errno.EAGAIN, "wake task index guard busy")
                    while self._writer is not None:
                        self._cond.wait()
                self._readers[tid] = self._readers.get(tid, 0) + 1
                return
            if self._writer is not None or self._readers:
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "wake task index guard busy")
                while self._writer is not None or self._readers:
                    self._cond.wait()
            self._writer = tid
            self._writer_depth = 1

    def release(self, *, exclusive: bool) -> None:
        tid = threading.get_ident()
        with self._cond:
            if self._writer == tid and (exclusive or self._writer_depth > 1):
                self._writer_depth -= 1
                if self._writer_depth <= 0:
                    self._writer = None
                    self._writer_depth = 0
                self._cond.notify_all()
                return
            count = self._readers.get(tid, 0)
            if count <= 1:
                self._readers.pop(tid, None)
            else:
                self._readers[tid] = count - 1
            if not self._readers:
                self._cond.notify_all()


_IN_PROCESS_INDEX_GUARDS: dict[str, _InProcessRWGuard] = {}
_IN_PROCESS_INDEX_GUARDS_LOCK = threading.Lock()
_IN_PROCESS_TASK_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}
_IN_PROCESS_TASK_LOCKS_LOCK = threading.Lock()


def _in_process_index_guard_for(storage: ConversationStorage) -> _InProcessRWGuard:
    key = os.path.abspath(storage.root)
    with _IN_PROCESS_INDEX_GUARDS_LOCK:
        guard = _IN_PROCESS_INDEX_GUARDS.get(key)
        if guard is None:
            guard = _InProcessRWGuard()
            _IN_PROCESS_INDEX_GUARDS[key] = guard
            if len(_IN_PROCESS_INDEX_GUARDS) > 8192:
                for k in list(_IN_PROCESS_INDEX_GUARDS)[:1024]:
                    if k != key:
                        _IN_PROCESS_INDEX_GUARDS.pop(k, None)
        return guard


@contextmanager
def _task_slot_guard(storage: ConversationStorage, thread_id: str, task_id: str, *, blocking: bool):
    if not _will_use_runtime_wake_locator(storage):
        with locked_file_transition(storage.wake_task_lock_path(thread_id, task_id), blocking=blocking):
            yield
        return
    key = (os.path.abspath(storage.root), thread_id, task_id)
    with _IN_PROCESS_TASK_LOCKS_LOCK:
        lock = _IN_PROCESS_TASK_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _IN_PROCESS_TASK_LOCKS[key] = lock
            if len(_IN_PROCESS_TASK_LOCKS) > 16384:
                for old_k, old_lock in list(_IN_PROCESS_TASK_LOCKS.items())[:2048]:
                    if old_k != key and not old_lock.locked():
                        _IN_PROCESS_TASK_LOCKS.pop(old_k, None)
    if not lock.acquire(blocking=blocking):
        raise BlockingIOError(errno.EAGAIN, "wake task responsibility lock busy")
    try:
        yield
    finally:
        lock.release()


def _wake_runtime_owner(storage: ConversationStorage) -> tuple[Path, str] | None:
    from ..user_space.kept_file_families import extract_user_owner_root

    abs_parts = Path(os.path.abspath(storage.root)).parts
    split = extract_user_owner_root(abs_parts)
    if split is None or not split[1]:
        return None
    owner_root, remainder = split
    return owner_root, "/".join(remainder)


def note_wake_change(storage: ConversationStorage) -> None:
    from ..local_storage.owner_read_index import note_pending_projection_dirty

    owner = _wake_runtime_owner(storage)
    if owner is None:
        note_pending_projection_dirty(storage.root, "schedule")
    else:
        _kept_files().after_commit(owner[0], lambda: note_pending_projection_dirty(storage.root, "schedule"), scope="user")


def _wake_locator_mark_name(root_key: str) -> str:
    return f"{_WAKE_LOCATOR_MARK_PREFIX}{root_key}"


def _is_wake_locator_marked(owner_root: Path, root_key: str) -> bool:
    return _kept_files().is_name_marked(owner_root, _wake_locator_mark_name(root_key))


def _will_use_runtime_wake_locator(storage: ConversationStorage) -> bool:
    resolved = _wake_runtime_owner(storage)
    if resolved is None:
        return False
    if _kept_files().is_writable_process():
        return True
    return _is_wake_locator_marked(*resolved)


def _has_legacy_locator_or_wake_files(storage: ConversationStorage) -> bool:
    if os.path.lexists(storage.wake_task_index_path) or os.path.lexists(storage.wake_task_index_lock_path):
        return True
    for sub in ("urgent", "normal", "dedupe", "handled"):
        directory = storage.wake_queue_dir / sub
        if os.path.isdir(directory):
            try:
                with os.scandir(directory) as it:
                    if any(entry.name.endswith(".json") for entry in it):
                        return True
            except FileNotFoundError:  # absent: legacy wake queue subdirectory absent before switch
                continue
    return False


@contextmanager
def _runtime_wake_write_tx(owner_root: Path, *, blocking: bool = True, durable: bool = True):
    wait_ms = None if blocking else 0
    with _kept_files().transaction(owner_root, scope="user", durable=durable, wait_ms=wait_ms) as conn:
        yield conn


@contextmanager
def _runtime_wake_read_conn(owner_root: Path, *, blocking: bool = True):
    kept = _kept_files()
    try:
        with kept._borrow_read_connection(owner_root, "user") as conn, ExitStack() as snapshot:
            if not conn.in_transaction:
                if not blocking:
                    snapshot.enter_context(sqlite_attempt_busy_timeout(conn, 0))
                # 写门会把 BEGIN 换成拿写锁；这里只要一份前后一致的读快照，直接在原连接上开，不等写的人，也不挡他们。
                native = conn._connection if isinstance(conn, RuntimeWriteFence) else conn
                native.execute("BEGIN")
                snapshot.callback(native.rollback)  # 与上面的 BEGIN 配对；不关闭外层写事务。
            yield conn
    except sqlite3.OperationalError as exc:
        if not blocking and is_sqlite_busy(exc):
            raise BlockingIOError(errno.EAGAIN, "wake locator runtime.db is busy") from exc
        raise


def _reset_wake_locator(conn, root_key):
    conn.execute("DELETE FROM wake_locators WHERE root_key=?", (root_key,))
    conn.execute("DELETE FROM wake_root_locators WHERE root_key=?", (root_key,))
    conn.execute("DELETE FROM wake_meta WHERE root_key=?", (root_key,))
    conn.executemany(
        "INSERT INTO wake_meta(root_key, key, value) VALUES (?, ?, ?)",
        ((root_key, "schema", "wake-task-locators.v2"), (root_key, "coverage", "unknown")),
    )


def _project_runtime_locator(storage, conn, root_key):
    _reset_wake_locator(conn, root_key)
    owner_root, _ = _wake_runtime_owner(storage)
    kept = _kept_files()
    with closing(_task_projection_sources(storage)) as sources, _bound_wake_root_key(root_key):
        # 套在外面一笔写事务里时，读者看不到那一笔已经改过的；这时全部由本线程自己看。
        looked = (((source, None) for source in sources) if kept.is_nested_transaction(owner_root)
                  else kept.rows_side_by_side(owner_root, sources, partial(_look_at_sources, storage)))
        faults, first_error = _project_wake_sources(storage, conn, looked)
    if faults:
        _start_root_cursor(conn, root_key=root_key)
    else:
        conn.execute("UPDATE wake_meta SET value='complete' WHERE root_key=? AND key='coverage'", (root_key,))
    return faults, first_error


def _adopt_wake_locator(storage, owner_root, root_key, *, blocking, populate=None):
    kept = _kept_files()
    name = _wake_locator_mark_name(root_key)
    base, guard = storage.wake_task_index_path, storage.wake_task_index_lock_path
    old_index, old_guard = os.path.lexists(base), os.path.lexists(guard)
    if old_index or old_guard:
        kept.look_again(owner_root, name)

    def install(conn, first, older):
        if first and populate is not None:
            populate(conn)
        if old_index or old_guard:
            coverage = conn.execute("SELECT value FROM wake_meta WHERE root_key=? AND key='coverage'",
                                    (root_key,)).fetchone()
            if coverage is not None and coverage[0] == "complete":
                if old_index:
                    older.drop_database(base)
                if old_guard:
                    older.note(guard)

    return kept.adopt_tables(owner_root, name, found=lambda: old_index or old_guard,
                             install=install, for_write=True, wait_ms=None if blocking else 0)


def _ensure_runtime_wake_locator_active(
    storage: ConversationStorage,
    *,
    blocking: bool = True,
) -> tuple[Path, str] | None:
    resolved = _wake_runtime_owner(storage)
    if resolved is None:
        return None
    owner_root, root_key = resolved
    kept = _kept_files()
    if not kept.is_writable_process():
        return resolved if _is_wake_locator_marked(owner_root, root_key) else None
    if not _is_wake_locator_marked(owner_root, root_key) and _has_legacy_locator_or_wake_files(storage):
        for sub in ("urgent", "normal", "dedupe", "handled"):
            kept.active_dir(storage.wake_queue_dir / sub)
    first_error = None

    def populate(conn):
        nonlocal first_error
        faults, first_error = _project_runtime_locator(storage, conn, root_key)
        if faults:
            kept.after_commit(owner_root, lambda: _remember_index_rebuild(storage, faults.values()), scope="user")

    _adopt_wake_locator(storage, owner_root, root_key, blocking=blocking, populate=populate)
    if first_error is not None:
        raise first_error
    return resolved


@dataclass(frozen=True)
class _WakeRootBinding:
    wake_id: str
    roots: frozenset[str]


class _WakeSourceError(WakeLocatorSourceUnreadableError):
    def __init__(self, path: Path, cause: BaseException | str, *, missing: tuple[Path, ...] = ()):
        detail = compact_error_message(cause) if isinstance(cause, BaseException) else cause
        code = f" errno={cause.errno}" if isinstance(cause, OSError) and cause.errno is not None else ""
        msg = f"{self.error_code} record={path.stem}{code}: {detail} (path={path})"
        super().__init__(msg, record_family="conversation.wake_publication",
                         invariant="readable_original", record_key=path.stem)
        # 解析异常用于重建原因链，不是 watchdog 要落盘的字符串 reason。
        self.path, self.missing, self.source_reason = path, missing, cause
        self.root_binding: _WakeRootBinding | None = None


_WakeGeneration = tuple[int, int, int, int, int]
_WakePageCursor = tuple[int, str, str]
_WakeDirectoryGeneration = tuple[int, int, int, int] | None
_WakeExaminedEntry = tuple[int, str, int]
_ROOT_UPGRADE_START: _WakePageCursor = (0, "", "")


@dataclass(frozen=True)
class _WakeSourceFailure:
    source: Path  # 本页处理的原件；path 也可能指向回执关联的信号。
    path: Path
    generation: _WakeGeneration | None
    receipt_generation: _WakeGeneration | None
    error: _WakeSourceError


@dataclass(frozen=True)
class _RootInspection:
    stamps: tuple[_WakeDirectoryGeneration, ...]
    examined: tuple[dict[str, int], ...]


@dataclass(frozen=True)
class _UnknownIndexRebuild:
    index: tuple[int, int]
    failures: tuple[_WakeSourceFailure, ...]
    checkpoint: _WakePageCursor
    following: _WakePageCursor | None  # None 只表示本轮已走完全部页。
    inspection: _RootInspection | None


@dataclass
class _RebuildAnchor:
    record: _UnknownIndexRebuild | None


@dataclass(frozen=True)
class _RootPageAdvance:
    ready: bool
    faults: tuple[_WakeSourceFailure, ...]
    checkpoint: _WakePageCursor
    following: _WakePageCursor | None = None
    error: _WakeSourceError | None = None
    inspection: _RootInspection | None = None
    examined: tuple[_WakeExaminedEntry, ...] = ()

    @property
    def can_observe_roots(self) -> bool:
        return self.ready or (bool(self.faults) and self.inspection is not None and self.following is None)

    def unattributed_fault(self) -> _WakeSourceError | None:
        return next((error for error, binding in _scope_wake_failures(self.faults) if binding is None), None)


# 同根重建沿原索引 EX 串行；弱值随会话根上下文一同释放，不常驻累积历史根。
_UNKNOWN_INDEX_REBUILDS: weakref.WeakValueDictionary[str, _RebuildAnchor] = weakref.WeakValueDictionary()
# 保护上面登记表的进程内锁，只在判定/登记时短暂持有，不包住任何文件锁或重建IO。
_UNKNOWN_INDEX_REBUILDS_LOCK = threading.Lock()


# LLM: 发布先按根到叶对现有祖先目录持SH；任何祖先owner的维护EX均互斥，不靠路径形状猜owner或创建全局锁文件。
# 函数用途: 覆盖完整发布与重放事务，非阻塞锁忙在任何prepared写入前抛错并关闭全部FD。
@contextmanager
def _publication_guard(root: Path, *, blocking: bool):
    if os.name != "posix":
        # 非POSIX保持原发布；维护端本来就要求fcntl，不能在不支持的平台执行删除。
        yield
        return
    import fcntl

    resolved = real_path(root, strict=True)
    with ExitStack() as stack:
        for path in (*reversed(resolved.parents), resolved):
            descriptor = open_directory_beneath(path, (), require_dir_fd=True)
            stack.callback(os.close, descriptor)
            fcntl.flock(descriptor, fcntl.LOCK_SH | (0 if blocking else fcntl.LOCK_NB))
        yield


# LLM: 写者持共享门、显式重建持排他门；锁先于task/dedupe锁，查询不创建或获取此文件。
# 函数用途: 防止重建覆盖并行发布产生的定位引用，保留非阻塞拒绝语义。
@contextmanager
def _task_index_guard(storage: ConversationStorage, *, exclusive: bool, blocking: bool = True):
    if _will_use_runtime_wake_locator(storage):
        guard = _in_process_index_guard_for(storage)
        guard.acquire(exclusive=exclusive, blocking=blocking)
        try:
            yield
        finally:
            guard.release(exclusive=exclusive)
        return
    # 只读打开（initialize=False）的根可能还没有wake_queue/；两个平台分支开锁前都按0700私有补建，已有目录不动。
    ensure_private_dir(storage.wake_queue_dir)
    if os.name != "posix":
        with locked_file_transition(storage.wake_task_index_lock_path, blocking=blocking):
            yield
        return
    import fcntl

    descriptor = os.open(storage.wake_task_index_lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(descriptor, mode | (0 if blocking else fcntl.LOCK_NB))
        yield
    finally:
        os.close(descriptor)


# LLM: 只取结构化准确身份，不从dedupe字符串猜任务；没有可验证身份的普通事件不进入任务投影。
# 函数用途: 提取session_task信号的任务归属。
def session_task_identity(signal: WakeSignal) -> tuple[str, str] | None:
    task_id = (signal.metadata or {}).get("session_task_id")
    if (str(signal.reason).strip().lower() == "session_task" and isinstance(task_id, str)
            and task_id.strip() and signal.thread_id):
        return signal.thread_id, task_id
    return None


def _task_index_ready_fast(storage: ConversationStorage) -> bool:
    resolved = _wake_runtime_owner(storage)
    if resolved is not None:
        if _is_wake_locator_marked(*resolved):
            return True
        if _kept_files().is_writable_process():
            return False
    return storage.wake_task_index_path.is_file()


# LLM: owner祖先SH→索引SH→准确task锁→原发布/队列锁；仅同进程同线程同身份可重入，不继承别的执行者的锁。
#   索引不是普通文件时在取任何锁之前懒初始化；本上下文已持同根门（已有索引SH）时再取EX会自锁，故跳过，异根门用另一把锁不受影响。
# 函数用途: 串行化一个任务的检查和发布；锁忙在提交定位或canonical之前拒绝。
@contextmanager
def task_responsibility_guard(storage: ConversationStorage, thread_id: str, task_id: str, *, blocking: bool = True):
    identity = (str(storage.root.resolve()), os.getpid(), threading.get_ident(), thread_id, task_id)
    active = _TASK_GUARDS.get()
    if identity in active:
        yield
        return
    if all(entry[0] != identity[0] for entry in active) and not _task_index_ready_fast(storage):
        try:
            _initialize_task_index(storage, blocking=blocking)
        except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError):
            # 投影修不好不挡canonical：非阻塞忙（BlockingIOError）由下面原门按原语义在提交前拒绝，其它错误交给定位写入按投影丢失处理。
            pass
    with (_publication_guard(storage.root, blocking=blocking),
          _task_index_guard(storage, exclusive=False, blocking=blocking),
          _task_slot_guard(storage, thread_id, task_id, blocking=blocking)):
        token = _TASK_GUARDS.set((*active, identity))
        try:
            yield
        finally:
            _TASK_GUARDS.reset(token)


@contextmanager
def ordinary_wake_responsibility_guard(storage: ConversationStorage, *, blocking: bool):
    """Use the existing non-session-task publication order; no per-monitor lock."""
    with (_publication_guard(storage.root, blocking=blocking),
          _task_index_guard(storage, exclusive=False, blocking=blocking)):
        yield


# LLM: 普通事件保持原owner维护门；session_task额外共用检查者的task门，不把不同事件强行合成一个wake。
# 函数用途: 为原发布及结案路径选择正确的锁边界。
@contextmanager
def signal_responsibility_guard(storage: ConversationStorage, signal: WakeSignal, *, blocking: bool = True):
    identity = session_task_identity(signal)
    if identity is None:
        with ordinary_wake_responsibility_guard(storage, blocking=blocking):
            yield
    else:
        with task_responsibility_guard(storage, *identity, blocking=blocking):
            yield


def _storage_owner_roots(storage: ConversationStorage, resolved_index_path: Path) -> tuple[Path, ...]:
    wake_dir = resolved_index_path.parent
    conv_root = wake_dir.parent
    if storage.compact_root is not None:
        return (wake_dir, conv_root, storage.compact_root.parent.resolve())
    if (len(conv_root.parents) >= 4 and conv_root.parent.parent.name == "workspaces"
            and conv_root.parents[2].name == "runtime" and conv_root.parents[3].name == "workspace"):
        return (wake_dir, conv_root, conv_root.parents[3].parent)
    return (wake_dir, conv_root, conv_root.parent)


def _open_task_index(path: Path, *, writable: bool, blocking: bool):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from ..io.sqlite_scope import sqlite_connection_factory
    mode = "rw" if writable else "ro"
    return open_budgeted_sqlite(
        path,
        path.as_uri() + "?mode=" + mode,
        uri=True,
        timeout=5.0 if blocking else 0,
        factory=sqlite_connection_factory(),
        isolation_level=None,
    )


# LLM: ro/rw均禁止SQLite自动创建；query只读，不建表、不修账、不写journal。阻塞调用（含只读报告）等在途定位写最多5秒，非阻塞立即报忙。
# 函数用途: 打开已存在的派生定位库，调用方负责关闭连接。
def _task_index_connection(storage: ConversationStorage, *, writable: bool = False, blocking: bool = True):
    return _open_task_index(storage.wake_task_index_path.resolve(), writable=writable, blocking=blocking)


@contextmanager
def _scoped_task_index(storage: ConversationStorage, *, writable: bool = False, blocking: bool = True):
    from ..io.sqlite_scope import scoped_budgeted_connection
    path = storage.wake_task_index_path.resolve()
    timeout_ms = 5000 if blocking else 0
    kind = "wake_locator_rw" if writable else "wake_locator_ro"
    with scoped_budgeted_connection(
        path,
        kind,
        lambda: _open_task_index(path, writable=writable, blocking=blocking),
        prepare=lambda conn: conn.execute(f"PRAGMA busy_timeout={timeout_ms}"),
        owner_roots=_storage_owner_roots(storage, path),
    ) as connection:
        yield connection


# LLM: 纯ro只读metadata与表结构，不建表、不修账；缺失、空文件、无效字节或schema不符都返回None，锁忙原样上抛而不当成缺失。
# 函数用途: 返回派生定位库的覆盖标记（complete/unknown），供初始化决定保留、原子新建或从canonical重建。
def has_task_responsibility_index(storage: ConversationStorage) -> bool:
    """只读判断当前会话根的唤醒责任定位表（runtime.db 或旧独立库）是否已存在且可读。"""
    try:
        return _task_index_coverage(storage, blocking=False) is not None
    except (OSError, sqlite3.Error):  # absent: busy or unreadable locator index cannot authorize retention unlink
        return False


def wake_responsibility_source_path(storage: ConversationStorage) -> Path:
    if _will_use_runtime_wake_locator(storage):
        resolved = _wake_runtime_owner(storage)
        if resolved is not None:
            return _kept_files().db_path_for_root(resolved[0], "user")
    return storage.wake_queue_dir


def _task_index_coverage(storage: ConversationStorage, *, blocking: bool = True) -> str | None:
    resolved = _wake_runtime_owner(storage)
    if resolved is not None and _is_wake_locator_marked(*resolved):
        owner_root, root_key = resolved
        try:
            with _runtime_wake_read_conn(owner_root, blocking=blocking) as conn:
                metadata = dict(
                    conn.execute("SELECT key, value FROM wake_meta WHERE root_key=?", (root_key,))
                )
        except sqlite3.DatabaseError as exc:
            if is_sqlite_busy(exc):
                raise
            return None
        coverage = metadata.get("coverage")
        if metadata.get("schema") != "wake-task-locators.v2" or coverage not in {"complete", "unknown"}:
            return None
        if "root_upgrade" in metadata and coverage == "complete":
            return "unknown"
        return coverage
    try:
        with _scoped_task_index(storage, blocking=blocking) as connection:
            metadata = dict(connection.execute("SELECT key, value FROM metadata"))
            locators = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='locators'").fetchone()
    except FileNotFoundError:
        return None
    except sqlite3.DatabaseError as exc:
        if is_sqlite_busy(exc):
            raise
        return None
    coverage = metadata.get("coverage")
    if locators is None or coverage not in {"complete", "unknown"}:
        return None
    if metadata == {"schema": "wake-task-locators.v1", "coverage": "complete"}:
        return "legacy_complete"
    return coverage if metadata == {"schema": "wake-task-locators.v2", "coverage": coverage} else None


# LLM: schema只描述定位字段与覆盖，不复制状态；旧无发布账的canonical在显式重建时标为legacy引用。
# 函数用途: 在新派生库内建立按thread/task寻址的主键。
def _create_root_locators(connection):
    connection.execute("CREATE TABLE root_locators (root TEXT, wake_id TEXT, thread_id TEXT, dedupe_key TEXT, "
                       "PRIMARY KEY(root,wake_id)) WITHOUT ROWID")


def _create_task_index(connection, coverage: str) -> None:
    connection.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute("CREATE TABLE locators (thread_id TEXT NOT NULL, task_id TEXT NOT NULL, "
        "wake_id TEXT NOT NULL, dedupe_key TEXT NOT NULL, urgency TEXT NOT NULL, receipt_required INTEGER NOT NULL, "
        "PRIMARY KEY(thread_id, task_id, wake_id))")
    _create_root_locators(connection)
    connection.executemany("INSERT INTO metadata VALUES (?, ?)", (
        ("schema", "wake-task-locators.v2"), ("coverage", coverage)))


# LLM: 可写初始化（ensure_dirs）入口；索引只是投影，创建或重建的任何错误都不得让ensure_dirs失败，读者保持fail-closed，task门下次懒修复。
# 函数用途: 为空库发布complete覆盖，为旧库或unknown覆盖从canonical升级。
def initialize_task_responsibility_index(storage: ConversationStorage) -> None:
    resolved = _wake_runtime_owner(storage)
    if resolved is not None and _is_wake_locator_marked(*resolved):
        if _task_index_coverage(storage, blocking=True) == "complete":
            return
    try:
        _initialize_task_index(storage, blocking=True)
    except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError):
        return


# LLM: ownerSH→索引EX，与所有发布/确认/重放（索引SH）互斥；complete原样返回；缺失/无效且无旧账时原子发布空complete库。
#   旧账或unknown由阻塞恢复重建；非阻塞发布保留原队列和回执，由后续消费或显式恢复补索引。
#   同一代坏原件才抑制整库重建；临时 I/O 错误由下一次原入口复核。
# 函数用途: 供可写初始化与task门懒修复共用，建立或升级派生定位库，不改任何canonical唤醒或发布记录。
def _initialize_task_index(storage: ConversationStorage, *, blocking: bool) -> None:
    if _will_use_runtime_wake_locator(storage):
        with (_publication_guard(storage.root, blocking=blocking),
              _task_index_guard(storage, exclusive=True, blocking=blocking)):
            resolved = _wake_runtime_owner(storage)
            assert resolved is not None
            owner_root, root_key = resolved
            if not _is_wake_locator_marked(owner_root, root_key):
                if not blocking and _has_legacy_locator_or_wake_files(storage):
                    return
                _ensure_runtime_wake_locator_active(storage, blocking=blocking)
                return
            coverage = _task_index_coverage(storage, blocking=blocking)
            if coverage == "complete":
                return
            if not blocking:
                return
            debt = _unknown_index_rebuild(storage) if coverage == "unknown" else None
            if debt is not None and debt.following is None and _same_failed_sources(debt.failures):
                fault = debt.failures[0].error
                raise _WakeSourceError(fault.path, fault.source_reason, missing=fault.missing) from fault.__cause__
            _rebuild_task_index_locked(storage)
        return
    with (_publication_guard(storage.root, blocking=blocking),
          _task_index_guard(storage, exclusive=True, blocking=blocking)):
        coverage = _task_index_coverage(storage, blocking=blocking)
        if coverage == "complete":
            return
        if coverage == "legacy_complete":
            # 旧 task 索引仍准确；启动只装空的根投影和持久目录游标，历史由后台按页补。
            with _scoped_task_index(storage, writable=True, blocking=blocking) as conn, conn:
                conn.execute('BEGIN IMMEDIATE')
                _create_root_locators(conn)
                _start_root_cursor(conn)
                conn.execute("UPDATE metadata SET value='wake-task-locators.v2' WHERE key='schema'")
            return
        if coverage is None:
            with closing(_wake_source_paths(storage, only_json=blocking)) as paths:
                if next(paths, None) is None:
                    _install_empty_task_index(storage, complete=True, blocking=blocking)
                    return
        if not blocking:
            return
        debt = _unknown_index_rebuild(storage) if coverage == "unknown" else None
        if debt is not None and debt.following is None and _same_failed_sources(debt.failures):
            fault = debt.failures[0].error
            # 复用原始原因，不重抛同一外层异常：实测24次抑制重读时堆栈从8帧增至100帧。
            raise _WakeSourceError(fault.path, fault.source_reason, missing=fault.missing) from fault.__cause__
        _rebuild_task_index_locked(storage)


def _wake_generation(path: Path) -> _WakeGeneration | None:
    kept = _kept_files()
    if kept.active_ref(path) is not None:
        try:
            st = kept.stat(path)
        except FileNotFoundError:  # absent: kept wake record absent cannot suppress recovery for that generation
            return None
        return 0, st.revision, st.st_mtime_ns, st.st_mtime_ns, st.st_size
    try:
        observed = path.lstat()
    # absent: 原件或投影已不存在，不能再抑制该代次的恢复。
    except FileNotFoundError:
        return None
    return observed.st_dev, observed.st_ino, observed.st_mtime_ns, observed.st_ctime_ns, observed.st_size


def attach_root_migration(storage: ConversationStorage) -> _UnknownIndexRebuild | None:
    # 新打开的同根 Store 仍属于当前迁移；没有活着的根上下文则从头核。每次建 Store 都走这里，根解析复用登记键（相对根保留 resolve 原语义）。
    root = str(registry_directory_key(storage.root))
    with _UNKNOWN_INDEX_REBUILDS_LOCK:
        anchor = _UNKNOWN_INDEX_REBUILDS.get(root)
        if anchor is not None:
            storage.__dict__["_wake_index_rebuild"] = anchor
            return anchor.record
    return None


def _locator_store_generation(storage: ConversationStorage) -> _WakeGeneration | None:
    resolved = _wake_runtime_owner(storage)
    if resolved is not None and _is_wake_locator_marked(*resolved):
        db_path = _kept_files().db_path_for_root(resolved[0], "user")
        return _wake_generation(db_path)
    return _wake_generation(storage.wake_task_index_path)


def _unknown_index_rebuild(storage: ConversationStorage) -> _UnknownIndexRebuild | None:
    debt = attach_root_migration(storage)
    observed = _locator_store_generation(storage) if debt is not None else None
    return debt if observed is not None and observed[:2] == debt.index else None


def _remember_index_rebuild(storage: ConversationStorage, failures=(), *,
                            checkpoint: _WakePageCursor = _ROOT_UPGRADE_START,
                            following: _WakePageCursor | None = None,
                            inspection: _RootInspection | None = None) -> None:
    root = str(registry_directory_key(storage.root))
    index = _locator_store_generation(storage) if failures or inspection is not None else None
    with _UNKNOWN_INDEX_REBUILDS_LOCK:
        anchor = _UNKNOWN_INDEX_REBUILDS.get(root)
        if index is None:
            if anchor is not None:
                # 旧 Store 句柄仍活着时也不再留着本次清单。
                anchor.record = None
            storage.__dict__.pop("_wake_index_rebuild", None)
            _UNKNOWN_INDEX_REBUILDS.pop(root, None)
            return
        debt = _UnknownIndexRebuild(index[:2], tuple(failures), checkpoint, following, inspection)
        if anchor is None:
            anchor = _RebuildAnchor(debt)
            _UNKNOWN_INDEX_REBUILDS[root] = anchor
        else:
            anchor.record = debt
        storage.__dict__["_wake_index_rebuild"] = anchor


def _same_failed_sources(failures) -> bool:
    return bool(failures) and all(
        f.generation is not None and _wake_generation(f.path) == f.generation
        and (f.source == f.path or _wake_generation(f.source) == f.receipt_generation)
        and all(_wake_generation(p) is None for p in f.error.missing) for f in failures)


# LLM: _read_record把OS错误包装成DataCorruptionError；必须沿显式cause核实，不能只按外层类型永久节流。
# 函数用途: 将真正的格式/身份坏账与可重试的读取、SQLite失败区分开。
def _invalid_task_index_source(error: BaseException) -> bool:
    while error is not None:
        if isinstance(error, (OSError, sqlite3.Error)):
            return False
        error = error.__cause__
    return True


def _note_failed_source(source: Path, error: _WakeSourceError) -> _WakeSourceFailure:
    generation = _wake_generation(error.path) if _invalid_task_index_source(error) else None
    _LOG.warning("%s", str(error))
    receipt = _wake_generation(source) if generation is not None and source != error.path else None
    return _WakeSourceFailure(source, error.path, generation, receipt, error)


# LLM: 显式可写恢复边界，必须在普通task/index共享门外；complete仅点查metadata，unknown才按ownerSH→indexEX重建。
#   错误原样传播保留cause；节流坏账仍unknown时显式拒绝，不能把恢复未完成当成空责任或成功。
# 函数用途: 供resume/restore/drain一次性恢复投影，不要求重启或操作员重建，不改canonical。
def recover_task_responsibility_index(storage: ConversationStorage, *, blocking: bool = True) -> None:
    root = str(storage.root.resolve())
    if any(entry[0] == root for entry in _TASK_GUARDS.get()):
        raise RuntimeError("wake index recovery must run outside a task guard")
    if _task_index_coverage(storage, blocking=blocking) == "complete":
        return
    _initialize_task_index(storage, blocking=blocking)
    if _task_index_coverage(storage, blocking=blocking) != "complete":
        if not blocking:
            raise BlockingIOError(errno.EAGAIN, "唤醒责任索引待恢复，请使用阻塞恢复后重试")
        raise DataCorruptionError("task wake locator recovery is pending")


def _signal_roots(signal, identity):
    return frozenset(key for key in (signal.root_task_id, signal.source_agent_id, identity[1] if identity else '') if key)


# LLM: 定位先于prepared/canonical提交；崩溃留下孤儿引用会返回unknown，绝不会漏掉已提交责任。
#   锁忙原样上抛，非阻塞争用仍在任何prepared/canonical写前拒绝；其它SQLite错误是投影丢失：删索引让读者报unknown，
#   canonical照常发布，下次task门入口或可写初始化从权威源重建；删不掉则上抛，不能带着缺这条定位的complete覆盖继续。
# 函数用途: 在原task锁内预留可重建位置，不保存状态或冻结内容的副本。
@contextmanager
def _bound_wake_root_key(root_key: str | None):
    token = _CURRENT_WAKE_ROOT_KEY.set(root_key)
    try:
        yield
    finally:
        _CURRENT_WAKE_ROOT_KEY.reset(token)


def _index_signal(conn, signal, receipt_required, *, root_key: str | None = None):
    effective_root_key = _CURRENT_WAKE_ROOT_KEY.get() if root_key is None else root_key
    identity = session_task_identity(signal)
    roots = _signal_roots(signal, identity)
    if effective_root_key is not None:
        if identity is not None:
            conn.execute(
                "INSERT OR REPLACE INTO wake_locators"
                "(root_key, thread_id, task_id, wake_id, dedupe_key, urgency, receipt_required) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (effective_root_key, *identity, signal.wake_signal_id, signal.dedupe_key, signal.urgency, int(receipt_required)),
            )
        conn.executemany(
            "INSERT OR REPLACE INTO wake_root_locators(root_key, root, wake_id, thread_id, dedupe_key) "
            "VALUES (?, ?, ?, ?, ?)",
            ((effective_root_key, key, signal.wake_signal_id, signal.thread_id, signal.dedupe_key) for key in roots),
        )
        return
    if identity is not None:
        conn.execute("INSERT OR REPLACE INTO locators VALUES (?, ?, ?, ?, ?, ?)",
                     (*identity, signal.wake_signal_id, signal.dedupe_key, signal.urgency, int(receipt_required)))
    conn.executemany("INSERT OR REPLACE INTO root_locators VALUES(?,?,?,?)",
                     ((key, signal.wake_signal_id, signal.thread_id, signal.dedupe_key) for key in roots))


class WakeIndexRepairRequired(DataCorruptionError):
    pass


class WakeRootCoveragePending(WakeIndexRepairRequired):
    pass


class WakeRootSourceUnavailable(WakeIndexRepairRequired):
    def __init__(self, error: _WakeSourceError, *, attributed: bool):
        super().__init__(str(error))
        self.reason = error.error_code
        self.attributed = attributed


def _scope_wake_failures(failures):
    # 队列和回执可指向同一个失读位置；只信解冻并核对路径的原回执，不信派生索引。
    by_path = {}
    for fault in failures:
        by_path.setdefault(fault.path, []).append(fault.error)
    for errors in by_path.values():
        bindings = {error.root_binding for error in errors if error.root_binding is not None}
        yield errors[0], next(iter(bindings)) if len(bindings) == 1 else None


def verified_unreadable_wakes(storage, paths):
    """清点只提供回执位置。用原回执复核读不出正文的待办，不替代原件执行。"""
    debt = _unknown_index_rebuild(storage)
    if debt is None or debt.following is not None:
        return {}
    verified = {}
    for fault in debt.failures:
        path = str(fault.path)
        if (path not in paths or fault.source.parent != storage.wake_dedupe_dir
                or not isinstance(fault.error.source_reason, (json.JSONDecodeError, UnicodeDecodeError))
                or fault.generation is None or _wake_generation(fault.path) != fault.generation):
            continue
        record = _read_record(fault.source)
        if (record is None or record.get("phase") != "published" or fault.receipt_generation is None
                or _wake_generation(fault.source) != fault.receipt_generation):
            continue
        _, signal = _frozen_pair(record, record.get("thread_id"), record.get("dedupe_key"))
        if (signal.status != "pending" or not signal.root_task_id
                or storage.wake_signal_path(signal) != fault.path
                or storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key) != fault.source):
            continue
        if path in verified:
            raise DataCorruptionError(f"同一待处理唤醒有多份发布回执，无法确认归属：{path}")
        verified[path] = _signal_roots(signal, session_task_identity(signal)), signal
    return verified


def _root_source_directories(storage):
    return storage.wake_queue_dir / 'urgent', storage.wake_queue_dir / 'normal', storage.wake_dedupe_dir


def _root_index_state(storage):
    resolved = _wake_runtime_owner(storage)
    if resolved is not None and _is_wake_locator_marked(*resolved):
        owner_root, root_key = resolved
        try:
            with _runtime_wake_read_conn(owner_root, blocking=False) as conn:
                metadata = dict(
                    conn.execute("SELECT key, value FROM wake_meta WHERE root_key=?", (root_key,))
                )
        except sqlite3.DatabaseError as exc:
            if is_sqlite_busy(exc):
                raise
            return 'rebuild'
        if metadata.get('schema') == 'wake-task-locators.v2':
            if 'root_upgrade' in metadata:
                return 'paging'
            if metadata.get('coverage') == 'complete':
                return 'complete'
        return 'rebuild'
    if _will_use_runtime_wake_locator(storage):
        return 'rebuild'
    try:
        with _scoped_task_index(storage, blocking=False) as conn:
            metadata = dict(conn.execute('SELECT key,value FROM metadata'))
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                "AND name IN ('root_locators','locators','root_upgrade')")}
    except FileNotFoundError:
        return 'rebuild'
    except sqlite3.DatabaseError as exc:
        if is_sqlite_busy(exc):
            raise
        return 'rebuild'
    if metadata == {'schema': 'wake-task-locators.v1', 'coverage': 'complete'} and 'locators' in tables:
        return 'legacy'
    if metadata.get('schema') == 'wake-task-locators.v2' and {'root_locators', 'locators'} <= tables:
        if 'root_upgrade' in tables:
            return 'paging'
        if metadata.get('coverage') == 'complete':
            return 'complete'
    return 'rebuild'


def settled_monitor_roots_unreferenced(storage, signal, *, should_yield):
    """Read the publisher's exact root keys in one complete, nonblocking read snapshot."""
    # Positive source: _index_signal binds these (root, wake_id) keys for an ordinary monitor.
    # No database, an incomplete upgrade, busy/corrupt index or exhausted page cannot prove absence.
    roots = {key for key in (signal.root_task_id, signal.source_agent_id) if key}
    resolved = _wake_runtime_owner(storage)
    if resolved is not None and _is_wake_locator_marked(*resolved):
        owner_root, root_key = resolved
        try:
            with _runtime_wake_read_conn(owner_root, blocking=False) as conn:
                metadata = dict(
                    conn.execute("SELECT key, value FROM wake_meta WHERE root_key=?", (root_key,))
                )
                if metadata != {"schema": "wake-task-locators.v2", "coverage": "complete"}:
                    return False
                return not should_yield() and all(
                    conn.execute(
                        "SELECT 1 FROM wake_root_locators WHERE root_key=? AND root=? AND wake_id=? LIMIT 1",
                        (root_key, root, signal.wake_signal_id),
                    ).fetchone()
                    is None
                    for root in roots
                )
        # keep: monitor_referenced_or_index_unknown（索引读不了、忙或没升完就证明不了无人引用，原件留着）
        except (OSError, sqlite3.Error, RecoverableRuntimeError):
            return False
    try:
        with _scoped_task_index(storage, blocking=False) as conn:
            conn.set_progress_handler(lambda: int(should_yield()), 128)
            conn.execute("BEGIN")
            if dict(conn.execute("SELECT key,value FROM metadata LIMIT 3")) != {
                    "schema": "wake-task-locators.v2", "coverage": "complete"}:
                return False
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND "
                                                     "name IN ('root_locators','locators','root_upgrade') LIMIT 3")}
            if tables != {"root_locators", "locators"}:
                return False
            keys = list(conn.execute("SELECT name,pk FROM pragma_table_info('root_locators') "
                                     "WHERE pk>0 ORDER BY pk LIMIT 3"))
            if [tuple(row) for row in keys] != [("root", 1), ("wake_id", 2)]:
                return False
            return not should_yield() and all(conn.execute(
                "SELECT 1 FROM root_locators WHERE root=? AND wake_id=? LIMIT 1",
                (root, signal.wake_signal_id)).fetchone() is None for root in roots)
    # keep: monitor_referenced_or_index_unknown（调用方 store_ledger_retention 抛 _Keep，计入 protected）；索引读不了、忙或没升完就证明不了无人引用，原件留着
    except (OSError, sqlite3.Error, RecoverableRuntimeError):
        return False


def _start_root_cursor(conn, *, root_key: str | None = None):
    if root_key is not None:
        conn.execute(
            "INSERT OR REPLACE INTO wake_meta(root_key, key, value) VALUES (?, 'root_upgrade', ?)",
            (root_key, json.dumps(list(_ROOT_UPGRADE_START))),
        )
        return
    conn.execute('CREATE TABLE root_upgrade (part INTEGER, cookie TEXT, generation TEXT)')
    conn.execute("INSERT INTO root_upgrade VALUES(?,?,?)", _ROOT_UPGRADE_START)


def _read_root_cursor(conn, *, root_key: str | None = None) -> _WakePageCursor:
    if root_key is not None:
        row = conn.execute(
            "SELECT value FROM wake_meta WHERE root_key=? AND key='root_upgrade'",
            (root_key,),
        ).fetchone()
        if row is None:
            return _ROOT_UPGRADE_START
        parsed = json.loads(str(row[0]))
        return int(parsed[0]), str(parsed[1]), str(parsed[2])
    return tuple(conn.execute('SELECT part,cookie,generation FROM root_upgrade').fetchone())


def _save_root_cursor(conn, cursor: _WakePageCursor, *, root_key: str | None = None) -> None:
    if root_key is not None:
        conn.execute(
            "INSERT OR REPLACE INTO wake_meta(root_key, key, value) VALUES (?, 'root_upgrade', ?)",
            (root_key, json.dumps(list(cursor))),
        )
        return
    conn.execute('UPDATE root_upgrade SET part=?,cookie=?,generation=?', cursor)


def _install_empty_task_index(storage, *, complete, blocking):
    import tempfile

    from ..io.sqlite_pool import open_budgeted_sqlite

    descriptor, name = tempfile.mkstemp(prefix=".task-responsibility-", suffix=".sqlite3", dir=storage.wake_queue_dir)
    os.close(descriptor)
    temporary = Path(name)
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=5.0 if blocking else 0)) as conn, conn:
            _create_task_index(conn, 'complete' if complete else 'unknown')
            if not complete:
                _start_root_cursor(conn)
        os.replace(temporary, storage.wake_task_index_path)
        if os.name == 'posix':
            descriptor = os.open(storage.wake_queue_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def advance_root_wake_index(storage, limit, *, rebuild=False):
    """维护工位每次只推进一个目录页，完整覆盖随最后一页提交。"""
    page = advance_root_wake_index_report(storage, limit, rebuild=rebuild)
    if page.error is not None:
        raise page.error
    return page.ready


def advance_root_wake_index_report(storage, limit, *, rebuild=False):
    """返回本拍覆盖与原始故障；正常分页尚未完成并不证明无后续唤醒。"""
    if not rebuild and "_wake_index_rebuild" not in storage.__dict__ and _root_index_state(storage) == 'complete':
        return _RootPageAdvance(True, (), _ROOT_UPGRADE_START)
    directories = _root_source_directories(storage)
    if _will_use_runtime_wake_locator(storage):
        resolved = _wake_runtime_owner(storage)
        assert resolved is not None
        owner_root, root_key = resolved
        with _publication_guard(storage.root, blocking=False), _task_index_guard(storage, exclusive=True, blocking=False):
            if not _is_wake_locator_marked(owner_root, root_key):
                for sub in ("urgent", "normal", "dedupe", "handled"):
                    _kept_files().active_dir(storage.wake_queue_dir / sub)
            state = _root_index_state(storage)
            if state == 'complete' and not rebuild:
                _kept_files().after_commit(owner_root, lambda: _remember_index_rebuild(storage), scope="user")
                return _RootPageAdvance(True, (), _ROOT_UPGRADE_START)
            debt = None if state in ('rebuild', 'complete') else _unknown_index_rebuild(storage)
            with _runtime_wake_write_tx(owner_root, blocking=False, durable=True) as conn:
                if state in ('rebuild', 'complete'):
                    _reset_wake_locator(conn, root_key)
                    _start_root_cursor(conn, root_key=root_key)
                page = _advance_root_page(storage, conn, directories, limit, debt, root_key=root_key)
                _adopt_wake_locator(storage, owner_root, root_key, blocking=False)

                def remember_page():
                    if page.inspection is not None:
                        for part, name, inode in page.examined:
                            page.inspection.examined[part][name] = inode
                    _remember_index_rebuild(storage, page.faults, checkpoint=page.checkpoint,
                                            following=page.following, inspection=page.inspection)

                _kept_files().after_commit(owner_root, remember_page, scope="user")
            return page
    with _publication_guard(storage.root, blocking=False), _task_index_guard(storage, exclusive=True, blocking=False):
        state = _root_index_state(storage)
        if state == 'complete' and not rebuild:
            # 另一进程也能完成同根迁移；沿原 EX 释放这边仍挂着的旧清单。
            _remember_index_rebuild(storage)
            return _RootPageAdvance(True, (), _ROOT_UPGRADE_START)
        if state in ('rebuild', 'complete'):
            _install_empty_task_index(storage, complete=False, blocking=False)
        debt = _unknown_index_rebuild(storage)
        with _scoped_task_index(storage, writable=True, blocking=False) as conn, conn:
            conn.execute('BEGIN IMMEDIATE')
            if state == 'legacy':
                _create_root_locators(conn)
                _start_root_cursor(conn)
                conn.execute("UPDATE metadata SET value='wake-task-locators.v2' WHERE key='schema'")
            page = _advance_root_page(storage, conn, directories, limit, debt)
        if page.inspection is not None:
            # 正文与定位提交都成功后才将原件写入已核清单。
            for part, name, inode in page.examined:
                page.inspection.examined[part][name] = inode
        _remember_index_rebuild(storage, page.faults, checkpoint=page.checkpoint,
                                following=page.following, inspection=page.inspection)
        return page


def _wake_dir_generation(directory: Path) -> _WakeDirectoryGeneration:
    from ..io.bounded_directory import directory_generation

    tok = _kept_files().change_token(directory)
    if tok is not None:
        return 0, 0, int(tok), int(tok)
    return directory_generation(directory)


def _advance_root_page(storage, conn, directories, limit, debt, *, root_key: str | None = None):
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_MS
    from ..io.bounded_directory import directory_entry_page

    checkpoint = _read_root_cursor(conn, root_key=root_key)
    if checkpoint[0] < 0:
        # 093 曾把未覆盖的页编码成负数；旧版 v2 实测读崩。无法证明此前页，重走旧格式起点。
        _LOG.warning("WAKE_LOCATOR_LEGACY_CURSOR_RESET path=%s part=%s", storage.wake_task_index_path, checkpoint[0])
        checkpoint, debt = _ROOT_UPGRADE_START, None
        _save_root_cursor(conn, checkpoint, root_key=root_key)

    debt = debt if debt is not None and debt.checkpoint == checkpoint else None
    inspection = debt.inspection if debt is not None else None
    stamps = tuple(_wake_dir_generation(directory) for directory in directories)
    changed = inspection is not None and stamps != inspection.stamps
    if changed and root_key is None:
        return _refresh_root_page(storage, conn, directories, limit, stamps, inspection, debt.failures)
    if changed and debt.failures and debt.following is None:
        # 旧完整清点的错误不再证明新代次；从起点分页，按版本重读变化的记录。
        checkpoint, debt = _ROOT_UPGRADE_START, None
        _save_root_cursor(conn, checkpoint, root_key=root_key)
        inspection = _RootInspection(stamps, inspection.examined)
        changed = False

    position, faults = checkpoint, {}
    if debt is not None and debt.following is not None:
        position = debt.following
        faults = {fault.source: fault for fault in debt.failures}
    elif debt is not None and inspection is not None and _same_failed_sources(debt.failures):
        # 本轮已经完成清点，确证同一坏件时保留证据，不必重读原件。
        return _RootPageAdvance(False, debt.failures, checkpoint, inspection=inspection)
    if inspection is None:
        # 旧进程的 cookie 能继续旧读，但本进程没有此前核实的原件身份。
        if position != _ROOT_UPGRADE_START:
            position = checkpoint = _ROOT_UPGRADE_START
            _save_root_cursor(conn, checkpoint, root_key=root_key)
        inspection = _RootInspection(stamps, tuple({} for _ in directories))

    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    part, cookie, generation = position
    current = stamps[part]
    stamp = str(current)
    directory = directories[part]
    examined = []
    first_error = None
    kept = _kept_files()
    if current is None:
        done, next_cookie = True, ''
    elif kept.active_dir(directory) is not None:
        # 数据库续点是有序键，不因同一目录的另一条记录变化而失效。
        start_after = cookie if root_key is not None or generation == stamp else ''
        batch, after_page, at_end = kept.listing_page(directory, "*.json", after=start_after, limit=limit)
        consumed = 0
        for name in batch:
            if time.monotonic() >= deadline:
                break
            consumed += 1
            path = directory / name
            try:
                rev = kept.stat(path).revision
            except FileNotFoundError:  # absent: kept wake record concurrently removed before page projection
                continue
            if inspection.examined[part].get(name) == rev:
                continue
            if path in faults:
                continue
            with _bound_wake_root_key(root_key):
                failure = _project_wake_source(storage, conn, path, receipt=part == 2)
            if failure is not None:
                faults[path] = failure
                first_error = first_error or failure.error
            else:
                examined.append((part, name, rev))
        done = consumed == len(batch) and at_end
        next_cookie = after_page if consumed == len(batch) else (batch[consumed - 1] if consumed else start_after)
    else:
        page = directory_entry_page(directory, cookie if generation == stamp else '', limit=limit)
        consumed = 0
        for name, inode, _ in page.entries:
            if time.monotonic() >= deadline:
                break
            consumed += 1
            if not name.endswith('.json') or inspection.examined[part].get(name) == inode:
                continue
            path = directory / name
            if path in faults:
                continue
            with _bound_wake_root_key(root_key):
                failure = _project_wake_source(storage, conn, path, receipt=part == 2)
            if failure is not None:
                faults[path] = failure
                first_error = first_error or failure.error
            else:
                examined.append((part, name, inode))
        done = consumed == len(page.entries) and page.done
        next_cookie = '' if done else page.cookie(consumed)
    following = (part + int(done), '' if done else next_cookie, '' if done else stamp)
    # 三个目录代次均未换，每张原生页属于同一个完整目录清点。
    finished = following[0] == len(directories)
    if finished and changed:
        # 到页尾才回头补扫上一轮越过的键；未经过一个稳定代次不能宣告完整。
        _save_root_cursor(conn, _ROOT_UPGRADE_START, root_key=root_key)
        fresh = _RootInspection(stamps, inspection.examined)
        return _RootPageAdvance(False, (), _ROOT_UPGRADE_START, error=first_error, inspection=fresh,
                                examined=tuple(examined))
    return _settle_root_page(conn, checkpoint, following, finished, faults, first_error, inspection, examined, root_key=root_key)


def _kept_root_names(kept, directory, limit):
    after = ""
    while True:
        names, after, done = kept.listing_page(directory, "*.json", after=after, limit=limit)
        yield from names
        if done:
            return


def _root_names(directories, stamps, inspection, limit, previous_faults):
    from ..io.bounded_directory import open_native_directory

    kept = _kept_files()
    examined = tuple({} for _ in directories)
    pending, unchecked, faults = [], 0, {}
    for part, (directory, stamp, previous) in enumerate(zip(directories, stamps, inspection.stamps, strict=True)):
        if stamp is None:
            continue
        # 设备或目录身份换了，原 d_ino 不属于新目录；沿原 native 页的 no-follow 打开。
        checked = inspection.examined[part] if previous is not None and previous[:2] == stamp[:2] else {}
        if kept.active_dir(directory) is not None:
            for name in _kept_root_names(kept, directory, limit):
                path = directory / name
                try:
                    rev = kept.stat(path).revision
                except FileNotFoundError:  # absent: kept wake record concurrently removed during refresh listing
                    continue
                if checked.get(name) == rev:
                    examined[part][name] = rev
                    continue
                unchecked += 1
                if len(pending) < limit:
                    pending.append((part, name, rev))
                if previous_faults and path in previous_faults:
                    faults[path] = previous_faults[path]
            continue
        descriptor = open_native_directory(directory)
        try:
            with os.scandir(descriptor) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith('.json'):
                        continue
                    inode = entry.inode()
                    if checked.get(name) == inode:
                        examined[part][name] = inode
                        continue
                    unchecked += 1
                    if len(pending) < limit:
                        pending.append((part, name, inode))
                    if previous_faults:
                        path = directory / name
                        if path in previous_faults:
                            faults[path] = previous_faults[path]
        finally:
            os.close(descriptor)
    return _RootInspection(stamps, examined), pending, unchecked, faults


def _refresh_root_page(storage, conn, directories, limit, stamps, inspection, prior_faults, *, root_key: str | None = None):
    from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_MS
    from ..scheduler.watchdog import EVIDENCE_LIMIT_COUNT

    previous_faults = {fault.source: fault for fault in prior_faults}
    inspection, pending, unchecked, faults = _root_names(directories, stamps, inspection, limit, previous_faults)
    # 全名清点可超过 75ms；从第一条正文起使用原时限。
    deadline = time.monotonic() + STORAGE_LANE_SLICE_MS / 1000
    remaining = EVIDENCE_LIMIT_COUNT
    examined = []
    first_error = None
    attempted = 0
    for part, name, inode in pending:
        # 回执除自身最多只读一个存在的关联信号；预留两份，避免最后一份做半件。
        cost = 2 if part == 2 else 1
        if cost > remaining or time.monotonic() >= deadline:
            break
        remaining -= cost
        attempted += 1
        path = directories[part] / name
        with _bound_wake_root_key(root_key):
            failure = _project_wake_source(storage, conn, path, receipt=part == 2)
        if failure is not None:
            faults[path] = failure
            first_error = first_error or failure.error
        else:
            faults.pop(path, None)
            examined.append((part, name, inode))
    # 跨进程没有内存清单；写回起点而不是把部分清点当作新旧通用的覆盖证明。
    if faults:
        _save_root_cursor(conn, _ROOT_UPGRADE_START, root_key=root_key)
    return _settle_root_page(conn, _ROOT_UPGRADE_START, _ROOT_UPGRADE_START, attempted == unchecked,
                             faults, first_error, inspection, examined, root_key=root_key)


def _settle_root_page(conn, checkpoint, following, finished, faults, first_error, inspection, examined, *, root_key: str | None = None):
    if faults:
        # 耐久进度停在最早未核实的页；实测重开丢早页坏账时，从后页接力会漏掉恢复后的健康定位。
        if root_key is not None:
            conn.execute(
                "INSERT OR REPLACE INTO wake_meta(root_key, key, value) VALUES (?, 'coverage', 'unknown')",
                (root_key,),
            )
        else:
            conn.execute("UPDATE metadata SET value='unknown' WHERE key='coverage' AND value<>'unknown'")
        return _RootPageAdvance(False, tuple(faults.values()), checkpoint,
                                following=None if finished else following, error=first_error,
                                inspection=inspection, examined=tuple(examined))
    if finished:
        if root_key is not None:
            conn.execute(
                "INSERT OR REPLACE INTO wake_meta(root_key, key, value) VALUES (?, 'coverage', 'complete')",
                (root_key,),
            )
            conn.execute("DELETE FROM wake_meta WHERE root_key=? AND key='root_upgrade'", (root_key,))
        else:
            conn.execute("UPDATE metadata SET value='complete' WHERE key='coverage'")
            conn.execute('DROP TABLE root_upgrade')
        return _RootPageAdvance(True, (), checkpoint)
    _save_root_cursor(conn, following, root_key=root_key)
    return _RootPageAdvance(False, (), following, inspection=inspection, examined=tuple(examined))

def _check_partial_root_coverage(storage, roots, ignore_id):
    # 清点和最终收口不在同一事务；进入原门复核时，旧代次不能证明当前没有待办。
    debt = _unknown_index_rebuild(storage)
    if (debt is None or not debt.failures or debt.inspection is None or debt.following is not None
            or debt.inspection.stamps != tuple(_wake_dir_generation(path) for path in _root_source_directories(storage))):
        raise WakeRootCoveragePending('wake root migration incomplete')
    unattributed = None
    for error, binding in _scope_wake_failures(debt.failures):
        if binding is None:
            unattributed = unattributed or error
        elif binding.wake_id != ignore_id and not binding.roots.isdisjoint(roots):
            raise WakeRootSourceUnavailable(error, attributed=True) from error
    if unattributed is not None:
        raise WakeRootSourceUnavailable(unattributed, attributed=False) from unattributed


def _original_wake_matches_root(storage, error, wake_id, thread_id, key, root):
    # 热索引点查失读先核准确回执；已证是本轮原件，无须重建全户投影。
    record, source = _read_record(storage.wake_dedupe_path(thread_id, key)), error.path
    if record is None or _is_retired_wake_receipt(record):
        return False
    _, frozen = _frozen_pair(record, thread_id, key)
    return (frozen.wake_signal_id == wake_id and source in _signal_install_paths(storage, frozen)
            and root in _signal_roots(frozen, session_task_identity(frozen)))


def _check_root_locator_rows(storage, root, rows, limit, *, scoped: bool) -> bool:
    for index, (wake_id, thread_id, key) in enumerate(rows):
        if index == limit:
            raise WakeIndexRepairRequired('wake root locator page incomplete')
        try:
            signal = _read_existing_identity(storage, wake_id)
        except _WakeSourceError as exc:
            if scoped and key and isinstance(exc.source_reason, OSError):
                try:
                    matches = _original_wake_matches_root(storage, exc, wake_id, thread_id, key, root)
                except (ValueError, TypeError, DataCorruptionError) as receipt_error:
                    raise WakeIndexRepairRequired(
                        f"cannot attribute unreadable wake {wake_id}: "
                        f"publication receipt also failed ({compact_error_message(receipt_error)})"
                    ) from exc
                if matches:
                    _LOG.warning("%s", exc)
                    raise WakeRootSourceUnavailable(exc, attributed=True) from exc
            raise
        if signal is None and str(key or "").startswith("scheduler-run:"):
            try:
                signal = _packed_handled(storage, wake_id)
            except DataCorruptionError as exc:
                raise WakeIndexRepairRequired('wake root locator packed record unreadable') from exc
        if signal is None and key:
            record = _read_record(storage.wake_dedupe_path(thread_id, key))
            if record and _is_retired_wake_receipt(record):
                continue
            if record and record.get('phase') == 'prepared':
                _, signal = _frozen_pair(record, thread_id, key)
        if signal is None or (signal.wake_signal_id, signal.thread_id) != (wake_id, thread_id):
            raise WakeIndexRepairRequired('wake root locator needs repair')
        if signal.status == 'pending':
            return True
    return False


def root_wake_pending(storage, roots, ignore_id, limit, *, scoped=False):
    """每个执行根只需找一条当前或 prepared 唤醒。孤立定位或不完整覆盖保持未知。"""
    resolved = _ensure_runtime_wake_locator_active(storage, blocking=False)
    if resolved is not None:
        owner_root, root_key = resolved
        with _runtime_wake_read_conn(owner_root, blocking=False) as conn:
            metadata = dict(
                conn.execute("SELECT key, value FROM wake_meta WHERE root_key=?", (root_key,))
            )
            has_upgrade = "root_upgrade" in metadata
            clean_meta = {k: v for k, v in metadata.items() if k != "root_upgrade"}
            if clean_meta != {'schema': 'wake-task-locators.v2', 'coverage': 'complete'}:
                if not scoped or clean_meta != {'schema': 'wake-task-locators.v2', 'coverage': 'unknown'}:
                    raise WakeIndexRepairRequired('wake root coverage incomplete')
                _check_partial_root_coverage(storage, roots, ignore_id)
            elif has_upgrade:
                raise WakeIndexRepairRequired('wake root migration incomplete')
            batches = [
                (
                    root,
                    conn.execute(
                        "SELECT wake_id, thread_id, dedupe_key FROM wake_root_locators "
                        "WHERE root_key=? AND root=? AND wake_id<>? LIMIT ?",
                        (root_key, root, ignore_id, limit + 1),
                    ).fetchall(),
                )
                for root in roots
            ]
        for root, rows in batches:
            if _check_root_locator_rows(storage, root, rows, limit, scoped=scoped):
                return True
        return False
    with _scoped_task_index(storage, blocking=False) as conn:
        conn.execute('BEGIN')
        metadata = dict(conn.execute('SELECT key,value FROM metadata'))
        if metadata != {'schema': 'wake-task-locators.v2', 'coverage': 'complete'}:
            if not scoped or metadata != {'schema': 'wake-task-locators.v2', 'coverage': 'unknown'}:
                raise WakeIndexRepairRequired('wake root coverage incomplete')
            _check_partial_root_coverage(storage, roots, ignore_id)
        elif conn.execute("SELECT 1 FROM sqlite_master WHERE name='root_upgrade'").fetchone():
            raise WakeIndexRepairRequired('wake root migration incomplete')
        for root in roots:
            rows = conn.execute('SELECT wake_id,thread_id,dedupe_key FROM root_locators '
                                'WHERE root=? AND wake_id<>? LIMIT ?', (root, ignore_id, limit + 1))
            if _check_root_locator_rows(storage, root, rows, limit, scoped=scoped):
                return True
    return False


def register_task_locator(storage: ConversationStorage, signal: WakeSignal, *, blocking: bool = True) -> None:
    if not (session_task_identity(signal) or signal.root_task_id or signal.source_agent_id):
        return
    resolved = _ensure_runtime_wake_locator_active(storage, blocking=blocking)
    if resolved is not None:
        owner_root, root_key = resolved
        with _runtime_wake_write_tx(owner_root, blocking=blocking, durable=True) as conn:
            _index_signal(conn, signal, bool(signal.dedupe_key), root_key=root_key)
        return
    try:
        with _scoped_task_index(storage, writable=True, blocking=blocking) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _index_signal(connection, signal, bool(signal.dedupe_key))
    except sqlite3.DatabaseError as exc:
        if is_sqlite_busy(exc):
            raise
        storage.wake_task_index_path.unlink(missing_ok=True)


# LLM: 仅无可登记键、或两处 pending 都不存在且精确 DELETE 事务已提交时回 True；零行也是确证不存在。
#   普通结案忽略回值，非阻塞 SQLite 忙仍抛 BlockingIOError；其它不确定情形不删整库、不代表无定位。
# 函数用途: 尽力去除这一代唤醒的定位，并给将要删原件的调用方明确回执。
def _try_remove_task_locator(storage: ConversationStorage, signal: WakeSignal, *, blocking: bool) -> bool:
    identity = session_task_identity(signal)
    if not (identity or signal.root_task_id or signal.source_agent_id):
        return True
    kept = _kept_files()
    for kind in ("urgent", "normal"):
        position = storage.wake_queue_dir / kind / f"{signal.wake_signal_id}.json"
        if kept.active_ref(position) is not None:
            if kept.exists(position):
                return False
            continue
        try:
            if blocking:
                position.stat()
            else:
                position.lstat()  # 清退需要该名字本身缺失，不能只看链接目标。
        except FileNotFoundError:
            continue
        # keep: wake_locator_unconfirmed（非阻塞清退由 require_removed_task_locator 抛出，store_ledger_retention 计入 protected）；待处理位置读不了就不算已不在，定位和原件都留着
        except OSError:
            return False
        else:
            return False
    roots = {signal.root_task_id, signal.source_agent_id, identity[1] if identity else ''} - {''}
    resolved = _ensure_runtime_wake_locator_active(storage, blocking=blocking)
    if resolved is not None:
        owner_root, root_key = resolved
        try:
            with _runtime_wake_write_tx(owner_root, blocking=blocking, durable=True) as conn:
                if identity:
                    conn.execute(
                        "DELETE FROM wake_locators WHERE root_key=? AND thread_id=? AND task_id=? AND wake_id=?",
                        (root_key, *identity, signal.wake_signal_id),
                    )
                for root in roots:
                    conn.execute(
                        "DELETE FROM wake_root_locators WHERE root_key=? AND root=? AND wake_id=?",
                        (root_key, root, signal.wake_signal_id),
                    )
                if not blocking and (
                    (identity and conn.execute(
                        "SELECT 1 FROM wake_locators WHERE root_key=? AND thread_id=? AND task_id=? AND wake_id=?",
                        (root_key, *identity, signal.wake_signal_id)).fetchone())
                    or any(conn.execute(
                        "SELECT 1 FROM wake_root_locators WHERE root_key=? AND root=? AND wake_id=?",
                        (root_key, root, signal.wake_signal_id)).fetchone() for root in roots)
                ):
                    raise WakeLocatorUnconfirmed("本唤醒的定位仍在")
        except BlockingIOError:
            raise
        except (OSError, sqlite3.Error) as exc:
            if not blocking and is_sqlite_busy(exc):
                raise BlockingIOError(errno.EAGAIN, "唤醒定位库忙，保留回执下一片重试") from exc
            return False
        return True
    try:
        with _scoped_task_index(storage, writable=True, blocking=blocking) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if identity:
                connection.execute("DELETE FROM locators WHERE thread_id=? AND task_id=? AND wake_id=?",
                                   (*identity, signal.wake_signal_id))
            for root in roots:
                connection.execute("DELETE FROM root_locators WHERE root=? AND wake_id=?", (root, signal.wake_signal_id))
            # 只在不阻塞的清退路径读回目标主键，同一事务看不到部分完成；普通结案不增加查询。
            if not blocking and (
                (identity and connection.execute(
                    "SELECT 1 FROM locators WHERE thread_id=? AND task_id=? AND wake_id=?",
                    (*identity, signal.wake_signal_id)).fetchone())
                or any(connection.execute("SELECT 1 FROM root_locators WHERE root=? AND wake_id=?",
                                          (root, signal.wake_signal_id)).fetchone() for root in roots)
            ):
                raise WakeLocatorUnconfirmed("本唤醒的定位仍在")
    except (OSError, sqlite3.Error) as exc:
        if not blocking and is_sqlite_busy(exc):
            raise BlockingIOError(errno.EAGAIN, "唤醒定位库忙，保留回执下一片重试") from exc
        # 底层canonical已经结案；后续report会暴露索引缺失/损坏，不把它解释成空责任。
        return False
    return True


def remove_task_locator(storage: ConversationStorage, signal: WakeSignal, *, blocking: bool = True) -> bool | None:
    """原阻塞结案保留 None 和尽力语义；非阻塞调用取得本次事务的明确回执。"""
    confirmed = _try_remove_task_locator(storage, signal, blocking=blocking)
    return None if blocking else confirmed


class WakeLocatorUnconfirmed(OSError):
    """定位没有清除证明；打包沿原可重试错误退回同一页，不推进游标或退休段。"""

    code = "wake_locator_unconfirmed"


def require_removed_task_locator(storage: ConversationStorage, signal: WakeSignal) -> None:
    """在原发布门内，只接受已提交的正面去定位回执；一切未知都必须留下原件。"""
    if remove_task_locator(storage, signal, blocking=False) is not True:
        raise WakeLocatorUnconfirmed("唤醒定位未证实已清除，保留原件重试")


# LLM: 原文件通过原子替换发布，查询可直接读完整快照；不创建锁文件，只有不存在才是空账。
# 函数用途: 严格读取发布或信号记录，损坏、权限或其它读取错误均向调用方报错。
def _read_record(path: Path) -> dict[str, Any] | None:
    kept = _kept_files()
    try:
        raw = kept.read(path) if kept.active_ref(path) is not None else path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise _WakeSourceError(path, exc) from exc
    return _parsed_record(path, raw)


# 函数用途: 把读到的内容变成一条记录；读不懂的报错，说明是哪一份。
def _parsed_record(path: Path, raw: bytes | str) -> dict[str, Any]:
    try:
        payload = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
    except ValueError as exc:
        raise _WakeSourceError(path, exc) from exc
    if not isinstance(payload, dict) or not payload:
        raise _WakeSourceError(path, "wake publication record is invalid")
    return payload


# LLM: 只有结算后的新版调度轮次（scheduled_job_due）的已处理信封与去重记录会打包（user_space/wake_ledger_pack）。
#   调用方先查完全部原位置，都没有才读本户月段里同一相对路径最新打包的版本；读不了与原件坏账同样报错，不当成空账。
#   热路径不进来：发布安装 _install、调度派发 dispatch_wake（排队中的轮次从不打包）和 publish_deduped 只读原件。
#   打包的永远是 retain_handled=False 的已处理代，原件在时 publish_deduped 同样另发新一代，结果不变。
# 函数用途: 原件缺失时读回一份打包账，读不了时显式报错。
def _read_packed_record(path: Path) -> dict[str, Any] | None:
    from ..user_space import read_packed_wake_record

    try:
        data = read_packed_wake_record(path)
        payload = None if data is None else json.loads(data.decode("utf-8"))
    except (OSError, ValueError) as exc:
        raise DataCorruptionError("wake publication record is unreadable") from exc
    if payload is None:
        return None
    if not isinstance(payload, dict) or not payload:
        raise DataCorruptionError("wake publication record is invalid")
    return payload


def _is_retired_wake_receipt(record: dict[str, Any]) -> bool:
    return record.get("schema_version") == "wake_dedupe.v1"


# LLM: ID 必须符合原通用不透明身份合同，读取持久记录不能借路径字段跨出队列。
# 函数用途: 从结构化记录建立信号对象并核对基本身份与状态。
def _signal(payload: dict[str, Any]) -> WakeSignal:
    signal = WakeSignal.from_dict(payload)
    validate_opaque_id(signal.wake_signal_id, kind="wake_signal_id")
    if not signal.thread_id or signal.status not in {"pending", "handled", WAKE_STATUS_FAILED_PERMANENTLY}:
        raise DataCorruptionError("wake publication signal identity is invalid")
    return signal


# LLM: 宿主消费只允许追加 owner_delivery/required_user_action，消费只改变 status/handled_at；发布身份、原事件不可漂移。
# 函数用途: 提取用于对账的信号不可变字段，不把处理时间当发布冲突。
def _stable_signal(signal: WakeSignal) -> dict[str, Any]:
    payload = signal.to_dict()
    payload.pop("status")
    payload.pop("handled_at")
    metadata = dict(payload["metadata"])
    metadata.pop("owner_delivery", None)
    metadata.pop("required_user_action", None)
    payload["metadata"] = metadata
    return payload


# LLM: 先查 pending 再查 handled，再查结案位置，最后查结案归档（quarantine/archive/，超过保留期的结案记录移到这里，
#   只换物理位置、不改发布语义：同键再发布仍返回原结案信号，不新开一代）；消费和结案都先落终态记录后删 pending，
#   不能把交接误当信号丢失。结案记录顶层的 quarantine 键不是 WakeSignal 字段，不参与冻结内容对账。
# 函数用途: 严格读回固定信号，保留合法的已消费或已结案事实并拒绝同 ID 的内容冲突。
def _signal_install_paths(storage: ConversationStorage, frozen: WakeSignal) -> tuple[Path, ...]:
    return (storage.wake_signal_path(frozen), storage.wake_handled_dir / f"{frozen.wake_signal_id}.json",
            storage.wake_quarantine_path(frozen.wake_signal_id),
            storage.wake_quarantine_archive_path(frozen.wake_signal_id))


def _installed_signal(storage: ConversationStorage, frozen: WakeSignal, read=None) -> WakeSignal | None:
    for path in _signal_install_paths(storage, frozen):
        payload = (read or _read_record)(path)
        if payload is None:
            continue
        try:
            existing = _signal(payload)
        except (ValueError, TypeError, DataCorruptionError) as exc:
            raise _WakeSourceError(path, exc) from exc
        if _stable_signal(existing) != _stable_signal(frozen):
            raise _WakeSourceError(path, "wake publication signal conflicts with frozen content")
        return existing
    return None


# 原位置都没有时才用，只给回执读口：调度轮次已处理代的打包件（见 _read_packed_record）；没有返回 None。
def _packed_handled(storage: ConversationStorage, wake_id: str) -> WakeSignal | None:
    payload = _read_packed_record(storage.wake_handled_dir / f"{wake_id}.json")
    return None if payload is None else _signal(payload)


# LLM: 调用方必须已持该观察账原写锁（locked_json_path）；锁内不会有在途追加。发布安装先按写者同一协议封住崩溃残尾，
#   之后的 load_errors 只可能是完整坏行等真实坏账；旧回执迁移只读不封口，残尾照旧报错。
# 函数用途: 从已加锁的原观察账查固定事件，坏账与重复身份按原合同报错。
def _find_observation_unlocked(path: Path, thread_id: str, observation_id: str) -> ObservationEvent | None:
    if not path.exists():
        return None
    report = read_jsonl_report(path, context="conversation.wake_publication.observation")
    if report.load_errors:
        raise DataCorruptionError("wake publication observation ledger is unreadable",
                                  record_family="conversation.observations",
                                  invariant="complete_jsonl_rows_under_writer_lock", record_key=f"thread:{thread_id}")
    matching = [row for row in report.rows if row.get("observation_id") == observation_id]
    if len(matching) > 1:
        raise DataCorruptionError("wake publication observation identity is duplicated",
                                  record_family="conversation.observations",
                                  invariant="unique_observation_id", record_key=f"observation:{observation_id}")
    return ObservationEvent.from_dict(matching[0]) if matching else None


# 封存覆盖不完整时的可恢复错误文本：发布保持 prepared（旧回执保持未迁移），等覆盖恢复后重试。
_ARCHIVE_COVERAGE_INCOMPLETE = "wake publication observation archive coverage is incomplete; publication stays prepared"


# LLM: 只读封存前沿：优先用清单固定首行（O(1)，不碰任何段）；旧格式清单没有首行，就只读解析整份清单取段号，
#   同样不 stat 段、不重建、不取锁。清单原子替换，读到的总是某个完整快照；快照偏旧只会让下界偏小（多查新段），
#   不会漏掉之后才封的段。缺失或读不懂返回 None，由持锁调用方交回完整恢复口（必要时按段重建）。
# 函数用途: 返回观察账封存清单的（最后已完成段号, 是否有未完成封段）。
def _archive_frontier(directory: Path) -> tuple[int, bool] | None:
    header = read_manifest_header(directory)
    if header is not None:
        return header["last_seq"], header["pending"] is not None
    try:
        with os.fdopen(open_readonly_file_beneath(directory, ("manifest.json",)), "rb") as handle:
            manifest = json.load(handle)
        schema, pending = manifest.get("schema"), manifest.get("pending")
        sequences = [entry["seq"] for entry in manifest["segments"]]
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if (schema != "thread_ledger_segments.v1" or any(type(sequence) is not int for sequence in sequences)
            or sequences != list(range(1, len(sequences) + 1))):
        return None
    return len(sequences), pending is not None


# LLM: 调用方必须已持该观察账原写锁。封存段只由写者在同一把锁内整行切出，段内行完整且不可变。
#   after_seq 是发布准备时（观察尚未追加）记下的最后已完成段号：这条观察只可能被封进段号更大的段，所以先用前沿和
#   下界排除准备之前的段，再核覆盖——旧段缺失与本次发布无关，不能卡住新配对；前沿没超过下界就一个历史段都不碰。
#   只要求合格区间（after_seq, 前沿] 的段都在：按段号从新到旧逐段打开，找到即停；合格段缺失、封段未完成或前沿
#   倒退时覆盖不完整：发布保持待定并抛可恢复错误，既不追加第二份，也不把有效的封存行判成坏账。
#   after_seq 为 None（旧回执或旧版本准备的记录）时合格区间是全部段，同样逐段打开、找到即停、缺段即待定可重试。
#   段里含该 ID 却解析不出的行才是真实损坏。
# 函数用途: 在准备之后才封存的观察段里按精确 ID 找回配对观察，供发布重试与旧回执迁移使用。
def _find_sealed_observation_unlocked(ledger: Path, observation_id: str, *,
                                      after_seq: int | None) -> ObservationEvent | None:
    directory = archive_dir_for(ledger)
    if not directory.exists():
        return None
    frontier = _archive_frontier(directory)
    if frontier is None:
        manifest = read_manifest(directory)
        frontier = (manifest["segments"][-1]["seq"] if manifest["segments"] else 0,
                    manifest.get("pending") is not None)
    last, pending = frontier
    lower = 0 if after_seq is None else after_seq
    if pending or last < lower:
        raise RecoverableRuntimeError(_ARCHIVE_COVERAGE_INCOMPLETE)
    needle = observation_id.encode("utf-8")
    for sequence in range(last, lower, -1):
        try:
            handle = os.fdopen(open_readonly_file_beneath(directory, (f"seg-{sequence:06d}.jsonl",)), "rb")
        except FileNotFoundError:
            raise RecoverableRuntimeError(_ARCHIVE_COVERAGE_INCOMPLETE) from None
        matching = []
        with handle:
            for raw in handle:
                if needle not in raw:
                    continue
                try:
                    row = json.loads(raw)
                except ValueError as exc:
                    raise DataCorruptionError("wake publication sealed observation row is unreadable",
                                              record_family="conversation.observations.archive",
                                              invariant="complete_jsonl_rows_in_sealed_segment",
                                              record_key=f"segment:{sequence}") from exc
                if isinstance(row, dict) and row.get("observation_id") == observation_id:
                    matching.append(row)
        if len(matching) > 1:
            raise DataCorruptionError("wake publication observation identity is duplicated",
                                      record_family="conversation.observations.archive",
                                      invariant="unique_observation_id", record_key=f"observation:{observation_id}")
        if matching:
            return ObservationEvent.from_dict(matching[0])
    return None


# LLM: 发布准备时（尚未追加观察）读封存前沿的最后已完成段号；没有 archive 目录即 0。未完成封段不计入：它只含准备前的行，
#   撤回后段号还会被下一次封段复用。清单缺失或读不懂返回 None，之后的重试只能查全部封存段。
#   只作查找下界，不授予任何身份或完整性结论。
# 函数用途: 记下配对观察追加前观察账已封存到的段号。
def _sealed_through_seq(storage: ConversationStorage, thread_id: str) -> int | None:
    directory = archive_dir_for(storage.observation_path(thread_id))
    if not directory.exists():
        return 0
    frontier = _archive_frontier(directory)
    return frontier[0] if frontier is not None else None


# 函数用途: 读出发布记录里的封存段号下界；缺失或非法时返回 None（回退为查全部封存段，结果仍精确）。
def _observation_seq_hint(record: dict[str, Any]) -> int | None:
    value = record.get(_SEALED_SEQ_FIELD)
    return value if type(value) is int and value >= 0 else None


# LLM: 发布记录冻结全部原内容；新请求不能给旧信号补新摘要，链接双方身份须完全一致。
# 函数用途: 校验 v2 发布记录并还原本次固定信号与可选配对观察。
def _frozen_pair(record: dict[str, Any], thread_id: str, key: str) -> tuple[ObservationEvent | None, WakeSignal]:
    if record.get("schema_version") != _SCHEMA or record.get("phase") not in {"prepared", "published"}:
        raise DataCorruptionError("wake publication schema or phase is invalid")
    if record.get("thread_id") != thread_id or record.get("dedupe_key") != key:
        raise DataCorruptionError("wake publication key identity conflicts")
    if not isinstance(record.get("signal"), dict) or type(record.get("retain_handled")) is not bool:
        raise DataCorruptionError("wake publication frozen signal or retention is invalid")
    signal = _signal(record["signal"])
    if (signal.thread_id, signal.dedupe_key, signal.wake_signal_id) != (thread_id, key, record.get("wake_signal_id")):
        raise DataCorruptionError("wake publication signal identity conflicts")
    raw_observation = record.get("observation")
    if raw_observation is None:
        return None, signal
    if not isinstance(raw_observation, dict):
        raise DataCorruptionError("wake publication frozen observation is invalid")
    observation = ObservationEvent.from_dict(raw_observation)
    if not observation.observation_id or (observation.thread_id, observation.observation_id, observation.wake_signal_id) != (
        thread_id, signal.observation_id, signal.wake_signal_id,
    ):
        raise DataCorruptionError("wake publication observation identity conflicts")
    return observation, signal


# LLM: 此记录仍位于原 dedupe 路径，prepared 是发布提交点；只有后续安装完成才可报告投递回执。
# 函数用途: 冻结本次信号和配对观察，生成可恢复的发布记录。
def _prepare(signal: WakeSignal, observation: ObservationEvent | None, retain_handled: bool) -> dict[str, Any]:
    return {
        "schema_version": _SCHEMA, "thread_id": signal.thread_id, "dedupe_key": signal.dedupe_key,
        "wake_signal_id": signal.wake_signal_id, "phase": "prepared", "retain_handled": retain_handled,
        "signal": replace(signal, status="pending", handled_at=0.0).to_dict(),
        "observation": replace(observation, wake_signal_id=signal.wake_signal_id).to_dict() if observation else None,
        "updated_at": signal.created_at,
    }


# LLM: 旧版回执和只读查询按原两个队列、handled、结案位置及结案归档查精确 ID，不全局猜同名或内容。
# 函数用途: 读取一个旧信号身份，缺失与损坏保持不同结果。
def _read_existing_identity(storage: ConversationStorage, identity: str) -> WakeSignal | None:
    validate_opaque_id(identity, kind="wake_signal_id")
    paths = [storage.wake_queue_dir / kind / f"{identity}.json" for kind in ("urgent", "normal", "handled")]
    paths.extend((storage.wake_quarantine_path(identity), storage.wake_quarantine_archive_path(identity)))
    for path in paths:
        payload = _read_record(path)
        if payload is not None:
            signal = _signal(payload)
            if signal.wake_signal_id != identity:
                raise DataCorruptionError("wake receipt signal ID conflicts")
            return signal
    return None


# LLM: 安装只重放原 prepared 内容；已被消费的信号不重建，观察追加在原去重锁下按固定 ID 幂等。
# 函数用途: 补齐信号与观察后再保存 published，任何失败保留原发布供调用方重试。
# LLM: 非阻塞只透传同一原锁；prepared/installed/published顺序不变，paired半提交保原账而非假原子成功。
# 函数用途: C可立即拒绝发布锁忙，后续仍重放原同键内容。
def _install(
    storage: ConversationStorage,
    path: Path,
    record: dict[str, Any],
    *,
    blocking: bool = True,
    obs_db_scope: tuple[Path, str] | None = None,
    obs_conn: sqlite3.Connection | None = None,
) -> tuple[ObservationEvent | None, WakeSignal]:
    observation, frozen = _frozen_pair(record, record["thread_id"], record["dedupe_key"])
    installed = _installed_signal(storage, frozen)
    if installed is None:
        # 唤醒信号属宿主运行数据：私有原子写（0600/0700），存量宽权限信号下次写入即收紧；内容逐字节不变。
        target = storage.wake_signal_path(frozen)
        with changing(target):
            write_private_json_file_atomic(target, frozen.to_dict(), **({} if blocking else {"blocking": False}))
        note_wake_change(storage)
        installed = frozen
    if observation is not None:
        if obs_db_scope is not None:
            from .observation_index import (
                insert_observation_in_tx,
                mark_obs_direct_db_write,
                note_conv_db_mutation,
            )

            observation = insert_observation_in_tx(
                obs_conn, *obs_db_scope, observation, allow_existing_identical=True,
            )
            kept = _kept_files()
            kept.after_commit(obs_db_scope[0], lambda: mark_obs_direct_db_write(*obs_db_scope), scope="user")
            kept.after_commit(obs_db_scope[0], lambda: note_conv_db_mutation(*obs_db_scope), scope="user")
        else:
            # 查找与追加在同一把观察账写锁内完成：兄弟发布者的在途追加不会被读成半行坏账，检查后也不会被别人抢先追加同一行。
            ledger = storage.observation_path(frozen.thread_id)
            ensure_private_dir(ledger.parent)
            with locked_json_path(ledger, **({} if blocking else {"blocking": False})):
                # 与普通追加者同一写者协议：先完成未结束的封段，再封住崩溃残尾（半行0600留档后截回末个LF），然后才核完整行。
                recover_pending(ledger)
                seal_private_jsonl_tail_unlocked(ledger)
                existing = _find_observation_unlocked(ledger, frozen.thread_id, observation.observation_id)
                if existing is None:
                    # 上次安装可能已追加、随后被确认并封存进 archive 段：按准备时的段号下界查新段，找到原行就不再追加第二份。
                    existing = _find_sealed_observation_unlocked(ledger, observation.observation_id,
                                                                 after_seq=_observation_seq_hint(record))
                if existing is None:
                    # 私有追加：0600/0700，存量宽权限观察账本下次写入即收紧；内容逐字节不变。
                    append_private_jsonl_records_unlocked(ledger, [observation.to_dict()], sort_keys=True)
                elif existing.to_dict() != observation.to_dict():
                    raise DataCorruptionError("wake publication observation conflicts with frozen content",
                                              record_family="conversation.observations",
                                              invariant="frozen_observation_content",
                                              record_key=f"observation:{observation.observation_id}")
    write_private_json_file_atomic_unlocked(path, {**record, "phase": "published"})
    return observation, installed


# LLM: owner/index/task锁先于原dedupe锁；定位先于prepared，原冻结/重试/retain_handled语义不变，不合并不同事件。
# 函数用途: 发布或恢复一个有稳定键的信号及观察，返回原内容，不新增后台恢复服务。
# LLM: 非阻塞只透传同一原锁；prepared/installed/published顺序不变，paired半提交保原账而非假原子成功。
# 函数用途: C可立即拒绝发布锁忙，后续仍重放原同键内容。
def publish_deduped(storage: ConversationStorage, signal: WakeSignal, *, observation: ObservationEvent | None = None,
                     retain_handled: bool = False, blocking: bool = True,
                     supersedes: str = "") -> tuple[ObservationEvent | None, WakeSignal]:
    from .observation_index import ensure_storage_obs_db_active
    from .store_observations import _in_process_observation_guard

    if type(retain_handled) is not bool:
        raise ValueError("wake retain_handled must be boolean")
    path = storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key)
    kept = _kept_files()
    with signal_responsibility_guard(storage, signal, blocking=blocking), locked_file_transition(path, blocking=blocking):
        ref = kept.active_ref(path)
        obs_db_scope = ensure_storage_obs_db_active(storage) if (ref is not None and observation is not None) else None
        tx_ctx = (
            _runtime_wake_write_tx(ref.root, blocking=blocking, durable=True)
            if ref is not None and (observation is None or obs_db_scope is not None)
            else ExitStack()
        )
        guard = (_in_process_observation_guard(storage.observation_path(signal.thread_id), blocking=blocking)
                 if obs_db_scope is not None else ExitStack())
        with guard, tx_ctx as conn:
            record = _read_record(path)
            if record is not None and _is_retired_wake_receipt(record):
                # 旧收据保留原键占位，禁止覆盖或重新投递。
                raise DataCorruptionError("wake dedupe key belongs to a retired receipt",
                                          record_family="conversation.wakes", invariant="retired_wake_dedupe_key")
            old_to_retire: WakeSignal | None = None
            if record is not None:
                previous_observation, frozen = _frozen_pair(record, signal.thread_id, signal.dedupe_key)
                if record["retain_handled"] != retain_handled or (previous_observation is None) != (observation is None):
                    raise DataCorruptionError("wake publication retention or pair contract conflicts")
                if record["phase"] == "prepared":
                    register_task_locator(storage, frozen, blocking=blocking)
                    return _install(storage, path, record, blocking=blocking, obs_db_scope=obs_db_scope, obs_conn=conn)
                existing = _installed_signal(storage, frozen)
                if existing is None:
                    raise DataCorruptionError("published wake signal is missing")
                # 调用方显式接替准确的 pending 前驱（其工作已结算、只待原处理者确认）时发布新一代；前驱信号留给原处理者确认。
                superseded = (bool(supersedes) and not retain_handled and existing.status == "pending"
                              and existing.wake_signal_id == supersedes)
                # 已结案的同一事件不能靠再次发布自己复活，只能人工重放。
                if not superseded and (existing.status in {"pending", WAKE_STATUS_FAILED_PERMANENTLY} or retain_handled):
                    if existing.status == "pending":
                        register_task_locator(storage, existing, blocking=blocking)
                    return previous_observation, existing
                old_to_retire = existing
            migration = record.get("migration") if record is not None else None
            record = _prepare(signal, observation, retain_handled)
            if migration is not None:
                record["migration"] = migration
            if observation is not None and obs_db_scope is None:
                record[_SEALED_SEQ_FIELD] = _sealed_through_seq(storage, signal.thread_id)
            _frozen_pair(record, signal.thread_id, signal.dedupe_key)
            if ref is not None and observation is not None and obs_db_scope is None:
                with _runtime_wake_write_tx(ref.root, blocking=blocking, durable=True):
                    if old_to_retire is not None:
                        remove_task_locator(storage, old_to_retire)
                    register_task_locator(storage, signal, blocking=blocking)
                    write_private_json_file_atomic_unlocked(path, record)
                return _install(storage, path, record, blocking=blocking)
            if old_to_retire is not None:
                remove_task_locator(storage, old_to_retire)
            register_task_locator(storage, signal, blocking=blocking)
            write_private_json_file_atomic_unlocked(path, record)
            return _install(storage, path, record, blocking=blocking, obs_db_scope=obs_db_scope, obs_conn=conn)


# LLM: 回执只读原子快照，不取写锁、不迁移或补安装；prepared 不算完整交付，坏账不能退化为空。
# 函数用途: 查询固定键是否已完整发布并处于 pending/handled，供观察界面与诊断使用。
def publication_receipt(storage: ConversationStorage, thread_id: str, key: str) -> str:
    signal = published_signal(storage, thread_id, key)
    return signal.status if signal is not None else ""


def published_signal(storage: ConversationStorage, thread_id: str, key: str, *, packed: bool = True) -> WakeSignal | None:
    """按原去重收据回读已发布的规范信号。packed=False 只读原件，给不会遇到打包账的热路径（调度派发）。"""
    if not thread_id or not key:
        return None
    path = storage.wake_dedupe_path(thread_id, key)
    record = _read_record(path)
    if record is None and packed:
        record = _read_packed_record(path)
    if record is None or _is_retired_wake_receipt(record):
        return None
    _, frozen = _frozen_pair(record, thread_id, key)
    if record["phase"] == "prepared":
        return None
    signal = _installed_signal(storage, frozen)
    if signal is None and packed and frozen.reason == "scheduled_job_due":
        signal = _packed_handled(storage, frozen.wake_signal_id)
        if signal is not None and _stable_signal(signal) != _stable_signal(frozen):
            raise DataCorruptionError("wake publication signal conflicts with frozen content")
    if signal is None and frozen.reason == "scheduled_job_due" and not record["retain_handled"]:
        # A permitted retirement unlinks dedupe before handled. Re-read the exact pair once:
        # both absent is now an ordinary missing receipt, not evidence that anything must be sent.
        # A still-published record needs its own verified body, including a newly published generation.
        latest = _read_record(path)
        if latest is None:
            if _installed_signal(storage, frozen) is None:
                return None
        elif latest.get("phase") == "published":
            _, current = _frozen_pair(latest, thread_id, key)
            signal = _installed_signal(storage, current)
    if signal is None:
        raise DataCorruptionError("published wake signal is missing", record_family="conversation.wakes",
                                  invariant="published_wake_missing", record_key=frozen.wake_signal_id)
    return signal


# LLM: 引用不拥有liveness；必须回读原发布及canonical，prepared算责任，缺失/冲突不能降为空。
# 函数用途: 精确核验一个定位引用并返回仍待处理的责任事实。
def _task_locator_fact(storage, thread_id, task_id, locator):
    wake_id, key, urgency, receipt_required = locator
    phase = "published"
    if receipt_required:
        record = _read_record(storage.wake_dedupe_path(thread_id, key))
        if record is None:
            raise DataCorruptionError("task wake publication is missing")
        if _is_retired_wake_receipt(record):
            return None
        _, frozen = _frozen_pair(record, thread_id, key)
        if frozen.wake_signal_id != wake_id:
            # 上一代结案后同键可以再发布；只允许忽略准确旧ID的已结案引用。
            previous = _read_existing_identity(storage, wake_id)
            if previous is not None and previous.status != "pending":
                return None
            raise DataCorruptionError("task wake locator identity conflicts")
        signal = _installed_signal(storage, frozen)
        if record["phase"] == "prepared" and signal is None:
            signal, phase = frozen, "prepared"
    else:
        signal = _read_existing_identity(storage, wake_id)
    if signal is None:
        raise DataCorruptionError("task wake canonical signal is missing")
    if (session_task_identity(signal) != (thread_id, task_id) or signal.dedupe_key != key
            or signal.urgency != urgency):
        raise DataCorruptionError("task wake locator does not match canonical identity")
    return {"wake_signal_id": wake_id, "phase": phase} if signal.status == "pending" else None


# LLM: 纯ro连接只按主键前缀读取一个task；无glob/全队列/历史代次/修账。覆盖不明仍返回错误，但保留独立正证。
# 函数用途: 查询准确任务仍承担调度的原wake或prepared发布，供持task锁的producer判定。
def task_responsibility_report(storage: ConversationStorage, thread_id: str, task_id: str):
    try:
        resolved = _ensure_runtime_wake_locator_active(storage, blocking=True)
        if resolved is not None:
            owner_root, root_key = resolved
            with _runtime_wake_read_conn(owner_root, blocking=True) as conn:
                raw_meta = dict(
                    conn.execute("SELECT key, value FROM wake_meta WHERE root_key=?", (root_key,))
                )
                has_upgrade = "root_upgrade" in raw_meta
                metadata = {k: v for k, v in raw_meta.items() if k != "root_upgrade"}
                complete = metadata == {"schema": "wake-task-locators.v2", "coverage": "complete"} and not has_upgrade
                if not complete and metadata.get("schema") != "wake-task-locators.v2":
                    raise DataCorruptionError("task wake locator coverage is unknown")
                if not complete and metadata.get("coverage") not in {"unknown", "complete"}:
                    raise DataCorruptionError("task wake locator coverage is unknown")
                locators = conn.execute(
                    "SELECT wake_id, dedupe_key, urgency, receipt_required FROM wake_locators "
                    "WHERE root_key=? AND thread_id=? AND task_id=? ORDER BY wake_id",
                    (root_key, thread_id, task_id),
                ).fetchall()
        else:
            with _scoped_task_index(storage) as connection:
                metadata = dict(connection.execute("SELECT key, value FROM metadata"))
                complete = metadata == {"schema": "wake-task-locators.v2", "coverage": "complete"}
                if not complete and metadata != {"schema": "wake-task-locators.v2", "coverage": "unknown"}:
                    raise DataCorruptionError("task wake locator coverage is unknown")
                locators = connection.execute("SELECT wake_id, dedupe_key, urgency, receipt_required FROM locators "
                    "WHERE thread_id=? AND task_id=? ORDER BY wake_id", (thread_id, task_id)).fetchall()
        debt = None if complete else _unknown_index_rebuild(storage)
        error = None
        if not complete:
            error = (debt.failures[0].error if debt is not None and debt.failures
                     else DataCorruptionError("task wake locator coverage is unknown"))
    except (OSError, ValueError, TypeError, sqlite3.Error, DataCorruptionError) as exc:
        return [], runtime_error_report(exc, context="conversation.wake_task_responsibility.read")
    rows = []
    for locator in locators:
        try:
            fact = _task_locator_fact(storage, thread_id, task_id, locator)
        except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
            error = exc
        else:
            if fact is not None:
                rows.append(fact)
    return rows, (runtime_error_report(error, context="conversation.wake_task_responsibility.read")
                  if error is not None else None)


# 非阻塞初始化只需证明目录为空；实测无 JSON 时，16/128 个发布侧车被全部读了一遍。
def _wake_source_paths(storage: ConversationStorage, *, only_json: bool = True):
    kept = _kept_files()
    for directory in (storage.wake_queue_dir / "urgent", storage.wake_queue_dir / "normal", storage.wake_dedupe_dir):
        if kept.active_dir(directory) is not None:
            pattern = "*.json" if only_json else "*"
            for name in kept.listing(directory, pattern):
                yield directory / name, directory == storage.wake_dedupe_dir
            continue
        try:
            entries = os.scandir(directory)
        # absent: 旧库/尚未发布的目录确实不存在，不是列目录失败。
        except FileNotFoundError:
            continue
        with entries:
            for entry in entries:
                if not only_json or entry.name.endswith(".json"):
                    yield Path(entry.path), directory == storage.wake_dedupe_dir


# LLM: 仅由阻塞恢复调用；目录 I/O 失败不能被通配枚举当成空目录。
def _task_projection_sources(storage: ConversationStorage):
    return _wake_source_paths(storage)


def _projection_source(storage, path, *, receipt, read=None):
    record = (read or _read_record)(path)
    if record is None:
        raise _WakeSourceError(path, "task wake record missing during rebuild")
    try:
        if not receipt:
            signal = _signal(record)
            if path.stem != signal.wake_signal_id:
                raise _WakeSourceError(path, "task wake filename identity conflicts")
        elif _is_retired_wake_receipt(record):
            return None
        else:
            _, frozen = _frozen_pair(record, record.get("thread_id"), record.get("dedupe_key"))
            roots = _signal_roots(frozen, session_task_identity(frozen))
            if not roots:
                return None
            try:
                signal = _installed_signal(storage, frozen, read)
            except _WakeSourceError as exc:
                # 回执证明精确失读位置的全部根；内容冲突不借回执宣称归属。
                if (isinstance(exc.source_reason, OSError)
                        and path == storage.wake_dedupe_path(frozen.thread_id, frozen.dedupe_key)):
                    exc.root_binding = _WakeRootBinding(frozen.wake_signal_id, roots)
                raise
            if signal is None:
                if record["phase"] != "prepared":
                    msg = f"published task wake {frozen.wake_signal_id} is missing during rebuild"
                    raise _WakeSourceError(path, msg, missing=_signal_install_paths(storage, frozen))
                signal = frozen
    except _WakeSourceError:
        raise
    except (OSError, ValueError, TypeError, DataCorruptionError) as exc:
        raise _WakeSourceError(path, exc) from exc
    if signal.status == "pending" and (signal.root_task_id or signal.source_agent_id or session_task_identity(signal)):
        dedupe_path = storage.wake_dedupe_path(signal.thread_id, signal.dedupe_key) if signal.dedupe_key else None
        kept = _kept_files()
        dedupe_exists = bool(
            dedupe_path is not None
            and (kept.exists(dedupe_path) if kept.active_ref(dedupe_path) is not None else dedupe_path.is_file())
        )
        required = receipt or dedupe_exists
        return signal, required
    return None


def _project_wake_source(storage, conn, path, *, receipt):
    try:
        item = _projection_source(storage, path, receipt=receipt)
    except _WakeSourceError as exc:
        return _note_failed_source(path, exc)
    if item is not None:
        _index_signal(conn, *item)
    return None


# 函数用途: 一份回执的信号可能放在哪几个位置；读不懂的不猜，由 _projection_source 给出准确的错误。
def _places_of_receipt(storage, row):
    try:
        record = None if row is None else json.loads(row[0])
        signal = record.get("signal") if isinstance(record, dict) else None
        return _signal_install_paths(storage, WakeSignal.from_dict(signal)) if isinstance(signal, dict) else ()
    except (ValueError, TypeError, KeyError):  # keep: 坏回执没有可猜的位置，下面照样逐份看它、逐份报错
        return ()


# LLM: 用得久的人有五万多份回执；一份一份看，每份要问库三四次。这里一叠只问两次：先取回这一叠原件，再取回它们的信号可能在的位置。
#   要不要登记仍由 _projection_source 判断，和逐份看时是同一段。
# 函数用途: 替写库的线程先看一叠原件各要登记什么，顺序不变；看不懂、看不到的交回 None。
def _look_at_sources(storage, pile):
    kept = _kept_files()
    rows = kept.read_together(path for path, _ in pile)
    rows |= kept.read_together(place for path, receipt in pile if receipt for place in _places_of_receipt(storage, rows.get(path)))

    def read(path):
        if path not in rows:
            return _read_record(path)
        return None if rows[path] is None else _parsed_record(path, rows[path][0])

    def look(path, receipt):
        try:
            return (_projection_source(storage, path, receipt=receipt, read=read),)
        except _WakeSourceError:  # keep: 写库的线程会在自己的事务里重看这一份，真有错在那里登记
            return None

    return [look(path, receipt) for path, receipt in pile]


# LLM: 用得久的人有五万多份回执，绝大多数早已处理完、不用登记；一份一份地看要半分钟，所以先由几个读者同时看。
# 函数用途: 把看过的原件登记进定位表；没有人替它看过的、读者没看懂的，在这里自己看，错误也在这里记。
def _project_wake_sources(storage, conn, looked):
    faults = {}
    first_error = None
    for (path, receipt), seen in looked:
        if seen is not None:
            if seen[0] is not None:
                _index_signal(conn, *seen[0])
            continue
        fault = _project_wake_source(storage, conn, path, receipt=receipt)
        if fault is not None:
            faults[path] = fault
            first_error = first_error or fault.error
    return faults, first_error

# LLM: 调用方已持ownerSH→索引EX；只读当前队列与原发布账，提交可验证的替代库后才原子换入并fsync目录。
# 函数用途: 在已持锁内从canonical重建定位库，供显式重建与初始化升级共用。
def _rebuild_task_index_locked(storage: ConversationStorage) -> None:
    if _will_use_runtime_wake_locator(storage):
        resolved = _wake_runtime_owner(storage)
        assert resolved is not None
        owner_root, root_key = resolved
        for sub in ("urgent", "normal", "dedupe", "handled"):
            _kept_files().active_dir(storage.wake_queue_dir / sub)
        with _runtime_wake_write_tx(owner_root, blocking=True, durable=True) as conn:
            faults, first_error = _project_runtime_locator(storage, conn, root_key)
            _adopt_wake_locator(storage, owner_root, root_key, blocking=True)
            _kept_files().after_commit(owner_root, lambda: _remember_index_rebuild(storage, faults.values()), scope="user")
        if first_error is not None:
            raise first_error
        return
    import tempfile

    from ..io.sqlite_pool import open_budgeted_sqlite

    descriptor, name = tempfile.mkstemp(prefix=".task-responsibility-", suffix=".sqlite3", dir=storage.wake_queue_dir)
    os.close(descriptor)
    temporary = Path(name)
    try:
        with closing(open_budgeted_sqlite(temporary, timeout=5.0)) as connection, connection:
            _create_task_index(connection, "unknown")
        with closing(open_budgeted_sqlite(temporary, timeout=5.0)) as connection, connection:
            # 取消的回溯会保留扫描帧；本次迁移拥有目录游标，退出时直接关闭。
            with closing(_task_projection_sources(storage)) as sources:
                faults, first_error = _project_wake_sources(storage, connection, ((source, None) for source in sources))
            if faults:
                _start_root_cursor(connection)
            else:
                connection.execute("UPDATE metadata SET value='complete' WHERE key='coverage'")
        # 目录读取 EIO 曾使事务回滚后仍替换旧库，已核对的健康定位从 1 变 0。
        os.replace(temporary, storage.wake_task_index_path)
        if os.name == "posix":
            descriptor = os.open(storage.wake_queue_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)
    _remember_index_rebuild(storage, faults.values())
    if first_error is not None:
        raise first_error
