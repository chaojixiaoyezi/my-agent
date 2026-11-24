"""数据库代次门：连接持 SH 至物理关闭；恢复意图阻止新准入，EX 才证明排空。"""
from __future__ import annotations

import ctypes
import json
import os
import sqlite3
import threading
from contextlib import AbstractContextManager as ContextManager
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from pathlib import Path
from typing import Literal

from ..common import json_io
from ..observability import health_metrics

_EXCLUSIVE = ContextVar("runtime_database_exclusive", default=None)
_CONNECTIONS = threading.local()
_HELD_CONNECTIONS = {}
_HELD_LOCK = threading.Lock()


def _after_fork():
    global _HELD_LOCK
    _HELD_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


class RuntimeDatabaseDeferred(sqlite3.OperationalError):
    """可由原请求/维护入口重试的资源事实，不代表损坏或已静止。"""
    sqlite_errorcode = sqlite3.SQLITE_BUSY
    sqlite_errorname = "SQLITE_BUSY"
    status = "deferred"
    code = "RUNTIME_DB_RECOVERY_DEFERRED"
    error_code = "RUNTIME_DB_RECOVERY_DEFERRED"

    def __init__(self, reason, *, effect_scope="runtime_database", effect_outcome="unknown", retryable=None):
        self.reason = reason
        self.effect_scope = effect_scope
        self.effect_outcome = effect_outcome
        self.retryable = self.status == "deferred" and (
            reason not in {"physical_close_unconfirmed", "generation_lock_unavailable",
                           "connection_generation_conflict", "recovery_intent_requires_original_controller"}
            if retryable is None else retryable
        )
        self.error_code = self.code
        super().__init__(self.code + ": " + reason)


class RuntimeDatabaseRecoveryRequired(RuntimeDatabaseDeferred):
    """自动抢救无法安全完成的数据库恢复需求，须保留备份并离线恢复。"""
    sqlite_errorcode = sqlite3.SQLITE_CORRUPT
    sqlite_errorname = "SQLITE_CORRUPT"
    status = "requires_recovery"
    code = "RUNTIME_DB_RECOVERY_REQUIRED"
    error_code = "RUNTIME_DB_RECOVERY_REQUIRED"


def is_retryable_projection_read(error: BaseException) -> bool:
    """只允许推迟异常明确证明未开始的读阶段。"""
    from ..io.readonly_sqlite import ProjectionReadUnavailableError

    return (
        isinstance(error, (ProjectionReadUnavailableError, RuntimeDatabaseDeferred))
        and error.retryable
        and error.effect_scope == "projection_read"
        and error.effect_outcome == "not_started"
        and classify_sqlite_operational_error(error) != "integrity_review"
    )


def _runtime_sqlite_error_details(error: BaseException) -> dict[str, object]:
    from ..io.readonly_sqlite import ProjectionReadUnavailableError
    from ..io.sqlite_connection import sqlite_error_details

    if isinstance(error, ProjectionReadUnavailableError) and isinstance(error.__cause__, sqlite3.Error):
        error = error.__cause__
    return sqlite_error_details(error)


def _sqlite_operational_classification(
    details: object,
) -> Literal["integrity_review", "bounded_backoff", "uncertain"]:
    if isinstance(details, dict):
        code = details.get("sqlite_primary_code")
        cleanup = details.get("cleanup_error")
        secondary = cleanup.get("sqlite_primary_code") if isinstance(cleanup, dict) else None
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB) or secondary in (
            sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
        ):
            return "integrity_review"
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return "bounded_backoff"
    return "uncertain"


def classify_sqlite_operational_error(
    exc: BaseException,
) -> Literal["integrity_review", "bounded_backoff", "uncertain"]:
    """只根据 SQLite 主结果码分类，恢复报告的 status 由原状态机决定。"""
    if isinstance(exc, RuntimeDatabaseDeferred) and hasattr(exc, "runtime_db_recovery"):
        return _sqlite_operational_classification(exc.runtime_db_recovery.get("error"))
    classification = _sqlite_operational_classification(_runtime_sqlite_error_details(exc))
    cause = exc.__cause__
    if (isinstance(exc, RuntimeDatabaseDeferred) and isinstance(cause, sqlite3.Error)
            and _sqlite_operational_classification(_runtime_sqlite_error_details(cause)) == "integrity_review"):
        return "integrity_review"
    if isinstance(exc, RuntimeDatabaseDeferred) and not exc.retryable and classification == "bounded_backoff":
        return "uncertain"
    return classification


def runtime_db_recovery_error(report: dict) -> RuntimeDatabaseDeferred:
    """按恢复报告状态构造可重试延迟异常或不可自动恢复的结构性异常。"""
    status = str(report.get("status") or "")
    exc_cls = (
        RuntimeDatabaseRecoveryRequired
        if status == "requires_recovery"
        else RuntimeDatabaseDeferred
    )
    err_info = report.get("error")
    err_type = err_info.get("type") if isinstance(err_info, dict) else None
    reason = str(report.get("reason") or err_type or status or "requires_recovery")
    error = exc_cls(reason)
    error.runtime_db_recovery = report
    error.sqlite_operational_classification = classify_sqlite_operational_error(error)
    return error


def _path(path):
    return Path(os.path.abspath(path))


def _intent_path(path):
    return _path(path).with_name(Path(path).name + ".recovery-intent.json")


def runtime_db_recovery_pending(path):
    return os.path.lexists(_intent_path(path))


def runtime_db_exclusive_owned(path):
    active = _EXCLUSIVE.get()
    return bool(active is not None and active[3] and tuple(active[:2]) ==
                (_path(path), (os.getpid(), threading.current_thread())))


def request_runtime_db_recovery(path, *, reason=None):
    """意图跨进程持久保留；失败的 EX 不清除它，也不借 TTL 推断执行体死亡。"""
    intent = _intent_path(path)
    try:
        with json_io.locked_json_path(intent, blocking=False):
            if not os.path.lexists(intent):
                payload = {'schema': 'runtime_db_recovery_intent.v1'}
                if reason is not None:
                    payload['reason'] = reason
                json_io.write_private_json_file_atomic_unlocked(intent, payload)
    except BlockingIOError as error:
        raise RuntimeDatabaseDeferred("recovery_intent_busy") from error


def runtime_db_corruption_recovery_pending(path):
    """只有结构异常签发的意图可被写入口自动消费；显式排空与旧未知意图仍须原控制者完成。"""
    from ..common.nofollow_fs import read_bytes_beneath

    intent = _intent_path(path)
    try:
        raw = read_bytes_beneath(intent.parent, (intent.name,), max_bytes=8192)
        row = json.loads(raw) if raw is not None else None
    except (OSError, ValueError, TypeError):
        return False
    return (isinstance(row, dict) and row.get('schema') == 'runtime_db_recovery_intent.v1'
            and row.get('reason') == 'sqlite_structural_error')


class _WindowsOverlapped(ctypes.Structure):
    """保留 Win32 指针宽度与双 DWORD 偏移；每次锁请求单独归零。"""

    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", ctypes.c_uint32), ("OffsetHigh", ctypes.c_uint32),
                ("hEvent", ctypes.c_void_p)]


def _lock_windows_generation(descriptor, *, exclusive, blocking):
    """原字节区间提供真正的 SH/EX，避免独立连接句柄互相排斥。"""
    if os.name != "nt" or json_io.msvcrt is None or not hasattr(ctypes, "windll"):
        json_io._flock_descriptor(descriptor, blocking=blocking)
        return
    lock_file = ctypes.windll.kernel32.LockFileEx
    lock_file.argtypes = (ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                          ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(_WindowsOverlapped))
    lock_file.restype = ctypes.c_int
    overlapped = _WindowsOverlapped()
    flags = (0x2 if exclusive else 0x0) | (0x0 if blocking else 0x1)
    if not lock_file(json_io.msvcrt.get_osfhandle(descriptor), flags, 0, 1, 0, ctypes.byref(overlapped)):
        error = ctypes.GetLastError()
        if error in {33, 5, 32}:
            raise BlockingIOError(error, "数据库代次锁繁忙")
        raise ctypes.WinError(error)


@contextmanager
def runtime_db_generation_guard(
    path: Path, *, exclusive: bool = False, blocking: bool = False, create_intent: bool = True,
    readonly_parent_fd: int | None = None, readonly_existing: bool = False,
) -> ContextManager[None]:
    """锁侧车永不换 inode；各平台以 SH 保连接、EX 证明恢复前已排空。"""
    path = _path(path)
    owner = (os.getpid(), threading.current_thread())
    active = _EXCLUSIVE.get()
    if not exclusive and runtime_db_exclusive_owned(path):
        # 同一 EX 内的 salvage 子连接仍持有同一 open-file-description，外层退出也不能提前解锁。
        descriptor = os.dup(active[2])
        try:
            yield
        finally:
            os.close(descriptor)
        return
    if exclusive:
        if create_intent:
            request_runtime_db_recovery(path)
        retire_idle_runtime_connections(path)
    elif runtime_db_recovery_pending(path):
        raise RuntimeDatabaseDeferred("recovery_pending")
    lock = path.with_name(path.name + ".generation.lock")
    if json_io.fcntl is None and json_io.msvcrt is None:
        raise RuntimeDatabaseDeferred("generation_lock_unavailable")
    handle = json_io.path_thread_lock(lock)
    descriptor = None
    state, token, completed = None, None, False
    try:
        # 进程内互斥只串行本进程“开锁FD+flock”这一有界临界区；同进程线程同时建连不是代次事实，
        # 须等待而不是报 generation_busy。是否阻塞仍只由下面的 flock 按 blocking 决定。
        handle.lock.acquire()
        try:
            if readonly_existing:
                # 只借已有门。只读路径不创建锁、不修权限，POSIX 从原受信父 FD 打开。
                target = lock if readonly_parent_fd is None else lock.name
                options = {} if readonly_parent_fd is None else {"dir_fd": readonly_parent_fd}
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    descriptor = os.open(target, flags, **options)
                except FileNotFoundError as error:
                    raise RuntimeDatabaseDeferred("generation_lock_changed") from error
                info = os.fstat(descriptor)
                if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o077):
                    raise PermissionError("projection generation lock is not private")
            else:
                descriptor = json_io._open_private_lock_descriptor(lock)
            try:
                if json_io.fcntl is not None:
                    mode = json_io.fcntl.LOCK_EX if exclusive else json_io.fcntl.LOCK_SH
                    json_io.fcntl.flock(descriptor, mode | (0 if blocking else json_io.fcntl.LOCK_NB))
                else:
                    _lock_windows_generation(descriptor, exclusive=exclusive, blocking=blocking)
            except BlockingIOError as error:
                raise RuntimeDatabaseDeferred("generation_busy") from error
        finally:
            handle.lock.release()
        if not json_io._descriptor_matches_lock_path(descriptor, lock, directory_fd=readonly_parent_fd):
            raise RuntimeDatabaseDeferred("generation_lock_changed")
        if exclusive:
            state = [path, owner, descriptor, True]
            token = _EXCLUSIVE.set(state)
        elif runtime_db_recovery_pending(path):
            raise RuntimeDatabaseDeferred("recovery_pending")
        yield
        completed = True
    finally:
        if token is not None:
            state[3] = False
            _EXCLUSIVE.reset(token)
        try:
            if exclusive and completed and create_intent:
                intent = _intent_path(path)
                with json_io.locked_json_path(intent, blocking=False):
                    intent.unlink(missing_ok=True)
        finally:
            if descriptor is not None:
                # 不用 LOCK_UN：fork 或 EX 内子连接仍可能合法持有同一 OFD。
                os.close(descriptor)


def _records():
    if not hasattr(_CONNECTIONS, "by_id"):
        _CONNECTIONS.by_id, _CONNECTIONS.by_path = {}, {}
    return _CONNECTIONS.by_id, _CONNECTIONS.by_path


def guarded_runtime_connect(
    path, connect, *, readonly_parent_fd=None, readonly_reservation=None, generation_present=True,
    admission_wait_seconds=None,
):
    """在打开代次门和物理库前预约，并随原连接关闭证明归还。

    S3-4：普通车道容量不足时在取代次门之前有界等待（默认上限 SQLITE_POOLED_CAPACITY_WAIT_SECONDS）；
    admission_wait_seconds=0 的调用方（如不许等锁的 existing_only 打开）保持立即判定。
    """
    from ..io.sqlite_pool import (
        SQLITE_POOLED_CAPACITY_WAIT_SECONDS,
        reserve_sqlite_connection_waiting,
    )

    readonly = readonly_reservation is not None
    if not generation_present and not readonly:
        raise ValueError("only an existing read-only projection may lack a generation sidecar")
    wait = SQLITE_POOLED_CAPACITY_WAIT_SECONDS if admission_wait_seconds is None else admission_wait_seconds
    capacity = readonly_reservation() if readonly else reserve_sqlite_connection_waiting(_path(path), wait_seconds=wait)
    try:
        guard = (runtime_db_generation_guard(
            path, readonly_parent_fd=readonly_parent_fd, readonly_existing=readonly,
        ) if generation_present else nullcontext())
        guard.__enter__()
    except BaseException:
        capacity.release()
        raise
    try:
        conn = connect()
    except BaseException as error:
        unclosed = getattr(error, 'sqlite_unclosed_factory_connection', None)
        if isinstance(unclosed, sqlite3.Connection):
            try:
                sqlite3.Connection.in_transaction.__get__(unclosed)
            except sqlite3.ProgrammingError:
                pass  # close 在 C 层成功后抛错，允许结束本次 SH 和预约。
            else:
                capacity.opened()
                try:
                    _register_runtime_connection(path, unclosed, guard, capacity, idle=True, readonly=readonly)
                except RuntimeDatabaseDeferred as conflict:
                    error.sqlite_guard_error = conflict
                raise
        try:
            guard.__exit__(None, None, None)
        finally:
            capacity.release()
        raise
    capacity.opened()
    return _register_runtime_connection(path, conn, guard, capacity, readonly=readonly)


def _register_runtime_connection(path, conn, guard, capacity, *, idle=False, readonly=False):
    """工厂成功与初始化关闭失败共用同一物理寿命登记。"""
    by_id, by_path = _records()
    existing = by_id.get(id(conn))
    if existing is not None:
        try:
            guard.__exit__(None, None, None)
        finally:
            capacity.release()
        if existing["path"] != _path(path) or existing["pid"] != os.getpid():
            raise RuntimeDatabaseDeferred("connection_generation_conflict")
        return conn
    record = dict(conn=conn, path=_path(path), guard=guard, pid=os.getpid(),
                  thread=threading.current_thread(), idle=idle, detach=None, capacity=capacity, readonly=readonly,
                  leased_since=None if idle else health_metrics.monotonic())
    by_id[id(conn)] = record
    by_path.setdefault(record["path"], {})[id(conn)] = record
    # 线程退出不是物理关闭证明，未确认的连接及容量保留。
    with _HELD_LOCK:
        _HELD_CONNECTIONS[(record["pid"], id(conn))] = record
    return conn


# LLM: 只看本线程登记、正借出（非 idle）的物理连接；已关闭的连接读 in_transaction 会抛 ProgrammingError，跳过。
# 函数用途: 判断当前线程是否借出着处在事务中的运行库/作用域连接（S3-4：事务内不进入容量等待）。
def thread_holds_runtime_transaction() -> bool:
    by_id, _ = _records()
    for record in tuple(by_id.values()):
        if record["idle"]:
            continue
        try:
            if sqlite3.Connection.in_transaction.__get__(record["conn"]):
                return True
        except sqlite3.ProgrammingError:
            continue
    return False


def offer_runtime_connection_cache(conn) -> bool:
    record = _records()[0].get(id(conn))
    return bool(record is not None and record.get("capacity") is not None and record["capacity"].offer_cache())


def mark_runtime_connection_idle(conn, idle, detach=None):
    record = _records()[0].get(id(conn))
    if record is not None:
        if record["idle"] != idle:
            # S2-8：借出起点供健康快照报最老租期（WAL 回绕被长读者挡住时的诊断）。
            record["leased_since"] = None if idle else health_metrics.monotonic()
        record["idle"] = idle
        if detach is not None:
            record["detach"] = detach


def release_closed_runtime_connection(conn):
    """只由创建线程确认 C 层连接已关闭；close 抛错前未关闭时保留 SH 和强引用。"""
    by_id, by_path = _records()
    record = by_id.get(id(conn))
    if record is None:
        return True
    if record["pid"] != os.getpid() or record["thread"] is not threading.current_thread():
        return False
    try:
        sqlite3.Connection.in_transaction.__get__(conn)
    except sqlite3.ProgrammingError:
        by_id.pop(id(conn))
        group = by_path[record["path"]]
        group.pop(id(conn))
        if not group:
            by_path.pop(record["path"])
        with _HELD_LOCK:
            _HELD_CONNECTIONS.pop((record["pid"], id(conn)), None)
        try:
            record["guard"].__exit__(None, None, None)
        finally:
            capacity = record.get("capacity")
            if capacity is not None:
                capacity.release()
        return True
    return False


def close_runtime_connection(conn):
    try:
        conn.close()
    except BaseException:
        release_closed_runtime_connection(conn)
        raise
    if not release_closed_runtime_connection(conn):
        raise RuntimeDatabaseDeferred("physical_close_unconfirmed")


def record_runtime_corruption(conn):
    record = _records()[0].get(id(conn))
    if (record is not None and not record["readonly"]
            and record["pid"] == os.getpid() and record["thread"] is threading.current_thread()):
        request_runtime_db_recovery(record["path"], reason="sqlite_structural_error")


def retire_idle_runtime_connections(path):
    """只遍历本线程、该库的活连接；True 只表示本地排空，跨进程证明仍须 EX。"""
    group = _records()[1].get(_path(path), {})
    for record in tuple(group.values()):
        if record["pid"] != os.getpid() or record["thread"] is not threading.current_thread() or not record["idle"]:
            continue
        if record["detach"] is not None:
            record["detach"]()
        try:
            close_runtime_connection(record["conn"])
        except Exception:
            pass  # 未确认关闭的记录继续持门，下一次原恢复入口可重试。
    return not group
