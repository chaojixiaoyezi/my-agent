"""在可信目录中只读 SQLite；原生 WAL/SHM 协调可创建辅助文件，不迁移业务数据。"""
from __future__ import annotations

import errno
import os
import sqlite3
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from ..common.json_io import check_io_deadline
from .sqlite_connection import TrackedSQLiteConnection


def _windows_sqlite_platform():
    return os.name == "nt"


def _reject_reparse(info):
    if getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400):
        raise ValueError("readonly SQLite path contains a reparse point")


@contextmanager
def _portable_read_directory(path):
    """复用仓内Windows逐层nofollow检查；复核身份，不冒充POSIX dirfd原子保证或ACL校验。"""
    from ..common.nofollow_fs import _portable_directory

    anchor, parts = Path(path.anchor), path.parent.parts[1:]
    _portable_directory(anchor, parts, create=False)

    def snapshot():
        result = []
        for depth in range(len(parts) + 1):
            directory = anchor.joinpath(*parts[:depth])
            info = directory.lstat()
            _reject_reparse(info)
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                raise ValueError("readonly SQLite parent is not a regular directory")
            result.append((info.st_dev, info.st_ino, info.st_mode))
        return tuple(result)

    expected = snapshot()
    def verify():
        _portable_directory(anchor, parts, create=False)
        if snapshot() != expected:
            raise ValueError("readonly SQLite parent identity changed")
    verify()
    yield None, verify


# LLM: 投影数据库必须在私有、无链接目录内；连接前后核同一普通文件，侧车不能沿链接产生副作用。
# 函数用途: 拒绝链接、硬链接和特殊文件，取得已存在文件身份。
def _regular_file_stat(path: Path, *, require_owner=False, transient_unlinked=False) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _reject_reparse(info)
    if require_owner and not _windows_sqlite_platform() and info.st_uid != os.geteuid():
        raise PermissionError("readonly SQLite file must belong to current identity")
    if transient_unlinked and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
        # 原生 SQLite 会自然退役侧车；无链接观测只能使本轮失效。
        raise BlockingIOError(errno.EAGAIN, "readonly SQLite sidefile unlinked during observation")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"projection requires a single-link regular file: {path}")
    return info


def _regular_identity(path: Path, *, require_owner=False) -> tuple[int, int] | None:
    info = _regular_file_stat(path, require_owner=require_owner)
    return (info.st_dev, info.st_ino) if info is not None else None


def _verify_sidefiles(path: Path, *, transient_unlinked=False) -> None:
    """辅助文件由SQLite原生生命周期管理；每次核实信任，不把inode当代次权威。"""
    for suffix in ("-journal", "-wal", "-shm"):
        _regular_file_stat(path.with_name(path.name + suffix), require_owner=True, transient_unlinked=transient_unlinked)


def _read_wal_generation(path: Path) -> tuple[bool, tuple]:
    """冷页需要精确文件版本；已有 WAL 由原生读事务固定提交快照。"""
    observed = []
    for leaf in (path, *(path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal'))):
        options = {"require_owner": True, "transient_unlinked": leaf != path}
        before = _regular_file_stat(leaf, **options)
        info = _regular_file_stat(leaf, **options) if before is not None else None
        if before is not None and (info is None or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino)):
            raise BlockingIOError(errno.EAGAIN, 'readonly SQLite file changed during observation')
        observed.append(info)
    main, wal, shm, journal = observed
    if main is None:
        raise FileNotFoundError(errno.ENOENT, 'readonly SQLite database is missing')
    if journal is not None or (wal is None) != (shm is None):
        raise BlockingIOError(errno.EAGAIN, 'readonly SQLite WAL or journal coverage unavailable')
    if wal is not None:
        return False, tuple((item.st_dev, item.st_ino) for item in (main, wal, shm))
    return True, (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns)


def _is_cold_wal(path: Path, size: int) -> bool:
    """借 SQLite 已打开的句柄读格式头。POSIX 上另开再关同 inode 会影响其它连接的锁。"""
    from .sqlite_probe import _opened_sqlite_header

    if _windows_sqlite_platform():
        with path.open("rb") as reader:
            header = reader.read(20)
    else:
        header = _opened_sqlite_header(path)
    if not header and size:
        raise BlockingIOError(errno.EAGAIN, "readonly SQLite journal format could not be observed")
    return header[:16] == b"SQLite format 3\x00" and header[18:20] == b"\x02\x02"


# LLM: 构造与复核共用同一信任门；仅以已打开FD收紧当前用户的.my-agent子树，不改普通私有组祖先。
# 函数用途: 拒绝非可信属主和非sticky公共可写祖先，兼容当前用户的私有组目录。
def _ensure_trusted_ancestor(descriptor, current_path: Path, parent_stat, *, read_only=False):
    owner = os.geteuid()
    if parent_stat.st_uid not in {0, owner}:
        raise PermissionError("projection ancestor is not a trusted directory")
    if parent_stat.st_mode & stat.S_ISVTX:
        return parent_stat
    if parent_stat.st_mode & 0o002:
        raise PermissionError("projection ancestor is not a trusted directory")
    if parent_stat.st_mode & 0o020:
        if parent_stat.st_uid == owner and ".my-agent" in current_path.parts:
            if read_only:
                raise PermissionError("projection ancestor requires permission repair")
            os.fchmod(descriptor, parent_stat.st_mode & ~0o077)
            return os.fstat(descriptor)
        if parent_stat.st_uid != owner or parent_stat.st_gid != os.getegid():
            raise PermissionError("projection ancestor is not a trusted directory")
    return parent_stat


# LLM: 逐层dir_fd/no-follow保留父链；按共用信任门收紧.my-agent祖先，投影父目录始终要求本人私有。
# 函数用途: 在SQLite按路径打开之前建立私有父目录，并提供同一目录链的身份复核。
@contextmanager
def _projection_directory(path: Path, *, read_only=False, require_private_directory=True):
    if read_only and _windows_sqlite_platform():
        # Windows没有POSIX uid/mode和dir_fd；不建目录、不改ACL，沿原portable契约拒绝全部reparse。
        with _portable_read_directory(path) as state:
            yield state
        return
    if os.open not in os.supports_dir_fd:
        raise OSError(errno.ENOTSUP, "projection requires descriptor-relative directory access")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    chain = []
    current = Path(path.anchor)
    descriptor = os.open(current, flags)
    chain.append((current, descriptor))
    try:
        for part in path.parent.parts[1:]:
            _ensure_trusted_ancestor(descriptor, current, os.fstat(descriptor), read_only=read_only)
            try:
                child = os.open(part, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if read_only:
                    raise
                try:
                    os.mkdir(part, 0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=descriptor)
            current = current / part
            descriptor = child
            chain.append((current, descriptor))
        parent = _ensure_trusted_ancestor(descriptor, current, os.fstat(descriptor), read_only=read_only)
        if parent.st_uid != os.geteuid():
            raise PermissionError("projection directory must belong to the current identity")
        forbidden = 0o077 if require_private_directory else 0o022
        if parent.st_mode & forbidden:
            if read_only:
                raise ProjectionPermissionRepairRequired("projection directory requires permission repair")
            os.fchmod(descriptor, 0o700)

        # LLM: 复核所有已打开父节点及相同信任门；不以旧路径stat替代持有FD上的权限事实。
        # 函数用途: 在原锁等待后及SQLite连接前后拒绝父链换代，并自愈允许收紧的组写权限。
        def verify():
            for directory, held in chain:
                observed, opened = directory.lstat(), os.fstat(held)
                if (not stat.S_ISDIR(observed.st_mode)
                        or (observed.st_dev, observed.st_ino) != (opened.st_dev, opened.st_ino)):
                    raise ValueError("projection parent identity or trust changed")
                _ensure_trusted_ancestor(held, directory, opened, read_only=read_only)
            if os.fstat(descriptor).st_mode & forbidden:
                raise PermissionError("projection directory is no longer private")

        verify()
        yield descriptor, verify
    finally:
        for _directory, held in reversed(chain):
            os.close(held)


# LLM: 只读门不改权限；把“目录对组/其他用户开放、须属主写端收紧”与一般访问拒绝分开，调用方才能给出可执行的下一步。
# 类用途: 投影父目录权限过宽、需由属主修复为 0700 时抛出的类型化拒绝（仍是 PermissionError）。
class ProjectionPermissionRepairRequired(PermissionError):
    reason = "projection_permission_repair_required"


class _ProjectionSQLiteConnection(TrackedSQLiteConnection):
    def _checkpoint_idle_writes(self):
        # 只读租期只回滚、收游标，绝不能运行写端 checkpoint。
        pass


class ProjectionReadUnavailableError(OSError):
    """现存投影无法只读核实；调用方保留未知，按结构化原因决定是否延期。"""

    error_code = "PROJECTION_READ_UNAVAILABLE"
    effect_scope = "projection_read"

    def __init__(self, message, *, reason="unverified_read", retryable=False, effect_outcome="unknown"):
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable
        self.effect_outcome = effect_outcome


def _read_failure(exc, path, stage):
    from ..runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        classify_sqlite_operational_error,
    )

    reason = "unverified_read"
    retryable = False
    if isinstance(exc, RuntimeDatabaseDeferred):
        reason, retryable = exc.reason, exc.retryable
    elif isinstance(exc, OSError) and exc.errno in {errno.EMFILE, errno.ENFILE}:
        reason, retryable = "fd_open_exhausted", True
    elif isinstance(exc, BlockingIOError):
        reason, retryable = ("projection_generation_changed" if exc.errno == errno.EAGAIN
                             else "projection_read_deadline"), True
    elif isinstance(exc, FileNotFoundError):
        reason = "projection_file_missing"
    elif isinstance(exc, ProjectionPermissionRepairRequired):
        reason = exc.reason
    elif isinstance(exc, PermissionError):
        reason = "projection_path_access_denied"
    elif isinstance(exc, ValueError):
        reason = "projection_path_unverified"
    elif classify_sqlite_operational_error(exc) == "bounded_backoff":
        reason, retryable = "sqlite_read_busy", True
    detail = str(getattr(exc, "strerror", None) or exc)
    detail = detail.replace(str(path), "<database>").replace(str(path.parent), "<directory>")
    detail = " ".join(detail.split())[:160]
    action = ("retry existing projection after backoff" if retryable
              else "retain unknown and inspect projection read diagnostics")
    if reason == ProjectionPermissionRepairRequired.reason:
        action = ("retain unknown; the owner's writer open tightens the directory to 0700 "
                  "(restart the gateway or run a my-agent write command), then read again")
    return ProjectionReadUnavailableError(
        f"PROJECTION_READ_UNAVAILABLE: {reason}: {type(exc).__name__}: {detail}; "
        f"effect_scope=projection_read; effect_outcome={stage}; next_action={action}",
        reason=reason, retryable=retryable, effect_outcome=stage,
    )


@contextmanager
def readonly_sqlite_connection(path: Path, *, blocking: bool = True, deadline: float | None = None,
                               require_private_directory: bool = True, timeout: float = 5.0,
                               stable_wal_snapshot: bool = False):
    from ..runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        classify_sqlite_operational_error,
        guarded_runtime_connect,
        runtime_db_recovery_pending,
    )
    from .sqlite_pool import (
        SQLITE_POOLED_CAPACITY_WAIT_SECONDS,
        check_read_cancelled,
        reserve_readonly_sqlite_connection,
    )
    from .sqlite_scope import scoped_projection_read

    path = Path(path).absolute()
    now = time.monotonic()
    capacity_deadline = now + min(max(0.0, timeout), SQLITE_POOLED_CAPACITY_WAIT_SECONDS) if blocking else now
    if deadline is not None:
        capacity_deadline = min(capacity_deadline, deadline)
    directory_capacity = None
    stage = "not_started"
    caller_error = False
    try:
        check_read_cancelled()
        check_io_deadline(deadline)
        if not _windows_sqlite_platform():
            directory_capacity = reserve_readonly_sqlite_connection(
                path, deadline=capacity_deadline, directory_fds=len(path.parent.parts),
            )
        with _projection_directory(path, read_only=True, require_private_directory=require_private_directory) as (parent_fd, verify):
            if directory_capacity is not None:
                directory_capacity.opened()
            # 主库只由 SQLite 打开、关闭，避免 POSIX 裸 FD 关闭释放同 inode 的 SQLite 锁。
            identity = _regular_identity(path, require_owner=True)
            if identity is None:
                raise FileNotFoundError(errno.ENOENT, "readonly SQLite database is missing")
            generation_path = path.with_name(path.name + ".generation.lock")
            lock_identity = _regular_identity(generation_path, require_owner=True)
            generation_guarded = lock_identity is not None and (parent_fd is not None or os.name == "nt")
            generation = _read_wal_generation(path) if stable_wal_snapshot else None

            def verify_read():
                verify()
                if _regular_identity(path, require_owner=True) != identity:
                    raise BlockingIOError(errno.EAGAIN, "projection identity changed during read")
                # 后到恢复意图只能阻止后续准入，已有 SH 仍证明本次读的代次。
                # 旧库短读后若首次出现侧车，仍沿主库 identity 和 WAL 快照复核。
                if (lock_identity is not None or stage == "not_started") and (
                        _regular_identity(generation_path, require_owner=True) != lock_identity):
                    raise BlockingIOError(errno.EAGAIN, "projection database generation changed")
                if stage == "not_started" and runtime_db_recovery_pending(path):
                    raise RuntimeDatabaseDeferred("recovery_pending")
                _verify_sidefiles(path, transient_unlinked=True)
                if generation is not None and _read_wal_generation(path) != generation:
                    raise BlockingIOError(errno.EAGAIN, "readonly SQLite WAL generation changed")

            native_timeout = max(0.0, timeout) if blocking else 0.0

            def connect():
                check_io_deadline(deadline)
                budget = native_timeout if deadline is None or not blocking else max(0.0, deadline - time.monotonic())
                uri = path.as_uri() + "?mode=ro"
                options = {"cached_statements": 0} if stable_wal_snapshot else {}
                if generation is not None and generation[0]:
                    # 无侧车时先无 SQL 地核实日志格式。冷 WAL 可保留此连接，回滚日志须由 SQLite 原生协调。
                    probe = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=budget,
                                            factory=_ProjectionSQLiteConnection, **options)
                    try:
                        cold_wal = _is_cold_wal(path, generation[1][2])
                        verify_read()
                    except BaseException as error:
                        try:
                            probe.close()
                        except BaseException as cleanup:
                            error.sqlite_cleanup_error = cleanup
                            error.sqlite_unclosed_factory_connection = probe
                        raise
                    if cold_wal:
                        return probe
                    try:
                        probe.close()
                    except BaseException as error:
                        error.sqlite_unclosed_factory_connection = probe
                        raise
                    check_io_deadline(deadline)
                return sqlite3.connect(uri, uri=True, timeout=budget, factory=_ProjectionSQLiteConnection, **options)

            def open_guarded():
                return guarded_runtime_connect(
                    path, connect, readonly_parent_fd=parent_fd, generation_present=generation_guarded,
                    readonly_reservation=lambda: reserve_readonly_sqlite_connection(path, deadline=capacity_deadline),
                )

            verify_read()
            # 未创建代次侧车的旧库仍可短读，前后核验侧车缺失；只缓存已有 SH 证据的普通读。
            cache_generation = ((lock_identity, native_timeout)
                                if generation_guarded and not stable_wal_snapshot and deadline is None else None)
            with scoped_projection_read(path, open_guarded, generation=cache_generation) as db:
                check_read_cancelled()
                verify_read()
                check_io_deadline(deadline)
                stage = "started"
                try:
                    yield db
                except BaseException:
                    caller_error = True
                    raise
                check_read_cancelled()
                check_io_deadline(deadline)
                verify_read()
    except InterruptedError:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        if caller_error or classify_sqlite_operational_error(exc) == "integrity_review":
            raise
        raise _read_failure(exc, path, stage) from exc
    finally:
        if directory_capacity is not None:
            directory_capacity.release()
