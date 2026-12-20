"""在可信目录中只读 SQLite；原生 WAL/SHM 协调可创建辅助文件，不迁移业务数据。"""
from __future__ import annotations

import errno
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from ..common.directory_lock import FILE_LOCK_RETRY_INTERVAL_SECONDS
from ..common.json_io import check_io_deadline
from ..common.nofollow_fs import directory_real_path as _directory_real_path
from .projection_read_error import ProjectionReadUnavailableError as ProjectionReadUnavailableError
from .sqlite_connection import TrackedSQLiteConnection, sqlite_error_details
from .sqlite_lease import SQLiteConnectionLease

_OPEN_BY_DIR_FD = os.open in os.supports_dir_fd
_STAT_BY_DIR_FD = os.stat in os.supports_dir_fd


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
        if path.name.endswith("-journal"):
            # S3-8c：回滚日志库每次提交都删 -journal，读者观测到时已无链接是常态（60 会话门里约每 5 分钟一次）：
            #   按已不存在处理，不使本轮失效。无链接文件不可能经链接产生副作用；侧车身份本就不作代次权威（S3-8a）。
            return None
        # WAL/SHM 只在最后一个连接关闭时退役，少见；无链接观测仍只使本轮失效（可重试），不授权这次读。
        raise BlockingIOError(errno.EAGAIN, "readonly SQLite sidefile unlinked during observation")
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"projection requires a single-link regular file: {path}")
    return info


def _regular_identity(path: Path, *, require_owner=False) -> tuple[int, int] | None:
    info = _regular_file_stat(path, require_owner=require_owner)
    return (info.st_dev, info.st_ino) if info is not None else None


def _generation_identity(path: Path) -> tuple[int, int] | None:
    info = _regular_file_stat(path, require_owner=True)
    if info is None:
        return None
    if not _windows_sqlite_platform() and info.st_mode & 0o077:
        raise PermissionError("projection generation lock is not private")
    return info.st_dev, info.st_ino


def _verify_sidefiles(path: Path, *, transient_unlinked=False, require_wal_coverage=False) -> tuple[bool, bool]:
    """辅助文件由SQLite原生生命周期管理；每次核实信任，不把inode当代次权威。"""
    wal = None
    shm = None
    any_sidefile = False
    for suffix in ("-journal", "-wal", "-shm"):
        info = _regular_file_stat(path.with_name(path.name + suffix), require_owner=True, transient_unlinked=transient_unlinked)
        if info is not None:
            any_sidefile = True
        if suffix == "-wal":
            wal = info
        elif suffix == "-shm":
            shm = info
            if require_wal_coverage and wal is not None and info is None:
                raise _WalCoverageUnavailable(errno.EAGAIN, "readonly SQLite WAL coverage unavailable")
    return any_sidefile, (wal is not None and shm is None)


class _WalCoverageUnavailable(BlockingIOError):
    """WAL 和 SHM 缺少一项，无法取得只读快照。"""


def wal_coverage_unavailable(error):
    """只识别缺旁件本身或投影直接包装的同一原因；一般锁忙和清理失败不触发停服。"""
    cause = error.__cause__ if type(error) is ProjectionReadUnavailableError else error
    return (type(cause) is _WalCoverageUnavailable
            and getattr(error, "sqlite_cleanup_error", None) is None
            and getattr(cause, "sqlite_cleanup_error", None) is None)


# LLM: S3-8a：提交一致性交给 SQLite 原生读事务（调用方 BEGIN 后首读即固定 SHARED 锁或 WAL 快照），换库只认主库
#   (dev, ino) 与 .generation.lock 身份（库内 epoch 随 S8-2 引入）。-journal、-wal/-shm 的出现与消失都是正常生命周期：
#   普通提交改 size/mtime、写者持 RESERVED 时存在 -journal，都不再算代次变化。唯一需要精确文件版本的是没有任何侧车的
#   冷 WAL：那时 immutable 连接绕过锁直接读主库，前后版本必须一致。活 WAL 缺 SHM 时原生只读连接会新建 SHM，
#   也不能降级为 immutable，仍判本轮失效。
# 函数用途: 返回 (是否没有任何侧车, 主库精确版本)；精确版本只在保留冷 WAL 的 immutable 连接时用于前后比对。
def _read_wal_generation(path: Path) -> tuple[bool, tuple]:
    observed = []
    for leaf in (path, *(path.with_name(path.name + suffix) for suffix in ('-wal', '-shm', '-journal'))):
        options = {"require_owner": True, "transient_unlinked": leaf != path}
        before = _regular_file_stat(leaf, **options)
        info = _regular_file_stat(leaf, **options) if before is not None else None
        # S3-8c：-journal 在两次观测之间被删除或重建是回滚日志库提交的正常生命周期，按第二次观测的现状计入；
        #   主库与 WAL/SHM 身份变化仍使本轮失效（可重试）。
        if (not leaf.name.endswith("-journal") and before is not None
                and (info is None or (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino))):
            raise BlockingIOError(errno.EAGAIN, 'readonly SQLite file changed during observation')
        observed.append(info)
    main, wal, shm, journal = observed
    if main is None:
        raise FileNotFoundError(errno.ENOENT, 'readonly SQLite database is missing')
    if wal is not None and shm is None:
        raise _WalCoverageUnavailable(errno.EAGAIN, 'readonly SQLite WAL coverage unavailable')
    cold = wal is None and shm is None and journal is None
    return cold, (main.st_dev, main.st_ino, main.st_size, main.st_mtime_ns, main.st_ctime_ns)


def _is_cold_wal(path: Path, size: int, *, near: int | None = None) -> bool:
    """借 SQLite 已打开的句柄读格式头。POSIX 上另开再关同 inode 会影响其它连接的锁。"""
    from .sqlite_probe import _opened_sqlite_header

    if _windows_sqlite_platform():
        with path.open("rb") as reader:
            header = reader.read(20)
    else:
        header = _opened_sqlite_header(path, near=near)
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


# LLM: S4-4/V2-W7：持有上一级FD且 os.stat 支持 dir_fd 时，只相对它做一次单分量 no-follow 观测；根级或平台不支持时
#   退回绝对路径 lstat（逐级从根重走，O(深度)分量）。两种观测都不跟随该级自身的符号链接，结论一致。
# 函数用途: 观测投影父链某一级当前名字所指的目录项。
def _chain_level_stat(directory: Path, parent_fd: int | None) -> os.stat_result:
    if parent_fd is None or not _STAT_BY_DIR_FD:
        return directory.lstat()
    return os.stat(directory.name, dir_fd=parent_fd, follow_symlinks=False)


# LLM: 观测必须仍是目录，且 (dev, ino, 文件类型, 属主) 与该级FD打开时的 fstat 全同；任何一项不同都按父链换代处理，不自愈。
# 函数用途: 判断父链某一级当前名字是否仍指向本链已持有的那个目录。
def _same_chain_level(observed: os.stat_result, opened: os.stat_result) -> bool:
    return stat.S_ISDIR(observed.st_mode) and (
        (observed.st_dev, observed.st_ino, stat.S_IFMT(observed.st_mode), observed.st_uid)
        == (opened.st_dev, opened.st_ino, stat.S_IFMT(opened.st_mode), opened.st_uid))


# LLM: 逐层dir_fd/no-follow保留父链；按共用信任门收紧.my-agent祖先，投影父目录始终要求本人私有。
# 函数用途: 在SQLite按路径打开之前建立私有父目录，并提供同一目录链的身份复核。
@contextmanager
def _projection_directory(
    path: Path,
    *,
    read_only=False,
    require_private_directory=True,
    chain_out: list[tuple[Path, int, int]] | None = None,
):
    if read_only and _windows_sqlite_platform():
        # Windows没有POSIX uid/mode和dir_fd；不建目录、不改ACL，沿原portable契约拒绝全部reparse。
        with _portable_read_directory(path) as state:
            yield state
        return
    if not _OPEN_BY_DIR_FD:
        raise OSError(errno.ENOTSUP, "projection requires descriptor-relative directory access")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    chain = []
    # 与 chain 逐级对齐：各级FD打开后的 fstat（经信任门），verify 以其 (dev, ino, 类型, 属主) 为该级身份。
    opened_stats = []
    current = Path(path.anchor)
    descriptor = os.open(current, flags)
    chain.append((current, descriptor))
    try:
        for part in path.parent.parts[1:]:
            opened_stats.append(_ensure_trusted_ancestor(descriptor, current, os.fstat(descriptor), read_only=read_only))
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
        opened_stats.append(parent)
        if parent.st_uid != os.geteuid():
            raise PermissionError("projection directory must belong to the current identity")
        forbidden = 0o077 if require_private_directory else 0o022
        if parent.st_mode & forbidden:
            if read_only:
                raise ProjectionPermissionRepairRequired("projection directory requires permission repair")
            os.fchmod(descriptor, 0o700)
        if chain_out is not None:
            chain_out.extend((directory, item.st_dev, item.st_ino) for (directory, _), item in zip(chain, opened_stats))

        # LLM: 复核所有已打开父节点及相同信任门。S4-4/V2-W7：每级只做一次单分量观测——名字相对本链已持有的上一级FD
        #   no-follow fstatat（根按绝对路径），与该级打开时 fstat 的 (dev, ino, 类型, 属主) 比对，整链 O(深度)。持有FD期间
        #   inode 不会被复用，身份相同即同一 inode，信任门因此直接用这次观测的当前权限事实（不是旧路径 stat，也不再逐级
        #   fstat）。从根逐级归纳等价于从根重走：祖先被 rename 或换成 symlink 都在该级失配；不能退化为只 fstat 持有FD（C16）。
        # 函数用途: 在原锁等待后及SQLite连接前后拒绝父链换代，并自愈允许收紧的组写权限。
        def verify():
            parent_fd, trusted = None, None
            for (directory, held), opened in zip(chain, opened_stats):
                observed = _chain_level_stat(directory, parent_fd)
                if not _same_chain_level(observed, opened):
                    raise ValueError("projection parent identity or trust changed")
                trusted = _ensure_trusted_ancestor(held, directory, observed, read_only=read_only)
                parent_fd = held
            if trusted.st_mode & forbidden:
                raise PermissionError("projection directory is no longer private")

        if _directory_real_path(descriptor) != os.fsencode(str(path.parent)):
            verify()
        yield descriptor, verify
    finally:
        for _directory, held in reversed(chain):
            os.close(held)


# LLM: 只读门不改权限；把“目录对组/其他用户开放、须属主写端收紧”与一般访问拒绝分开，调用方才能给出可执行的下一步。
# 类用途: 投影父目录权限过宽、需由属主修复为 0700 时抛出的类型化拒绝（仍是 PermissionError）。
class ProjectionPermissionRepairRequired(PermissionError):
    reason = "projection_permission_repair_required"


@dataclass(frozen=True)
class _ProjectionReadBinding:
    db_fd: int
    guard_fd: int
    db_identity: tuple[int, int]
    lock_identity: tuple[int, int]
    parent_identity: tuple[int, int]
    ancestors: tuple[tuple[Path, int, int], ...]
    real_path: bytes
    uid: int
    require_private_directory: bool
    stable_wal_snapshot: bool


class _ProjectionSQLiteConnection(TrackedSQLiteConnection):
    """只读投影连接：租期归还只回滚、收游标（跟踪连接归还从不 checkpoint，S2-8）。"""

    _verified_cold_wal = False
    _projection_binding: _ProjectionReadBinding | None = None


def _locate_opened_db_fd(identity: tuple[int, int], *, after_fd: int) -> int | None:
    from .sqlite_header import borrowed_sqlite_header, scan_open_sqlite_header
    from .sqlite_probe import _SQLITE_HEADER_NEAR_PROBE_COUNT

    for descriptor in range(after_fd + 1, after_fd + 1 + _SQLITE_HEADER_NEAR_PROBE_COUNT):
        if borrowed_sqlite_header(descriptor, identity, size=0) is not None:
            return descriptor
    descriptor, _ = scan_open_sqlite_header(identity, size=0)
    return descriptor


def _reused_binding_decision(
    path: Path,
    conn: sqlite3.Connection,
    *,
    blocking: bool,
    deadline: float | None,
) -> str:
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred, runtime_db_recovery_pending

    if not isinstance(conn, _ProjectionSQLiteConnection) or conn._projection_binding is None:
        return "cold"
    binding = conn._projection_binding
    uid = os.geteuid()
    if uid != binding.uid:
        return "stale"
    db_stat = os.fstat(binding.db_fd)
    if (not stat.S_ISREG(db_stat.st_mode) or db_stat.st_nlink != 1 or db_stat.st_uid != uid
            or (db_stat.st_dev, db_stat.st_ino) != binding.db_identity):
        return "stale"
    guard_stat = os.fstat(binding.guard_fd)
    if (not stat.S_ISREG(guard_stat.st_mode) or guard_stat.st_nlink != 1 or guard_stat.st_uid != uid
            or (guard_stat.st_mode & 0o077) or (guard_stat.st_dev, guard_stat.st_ino) != binding.lock_identity):
        return "stale"
    if _directory_real_path(binding.db_fd) != binding.real_path:
        return "stale"
    parent_stat = path.parent.lstat()
    _reject_reparse(parent_stat)
    forbidden = 0o077 if binding.require_private_directory else 0o022
    if (not stat.S_ISDIR(parent_stat.st_mode)
            or (parent_stat.st_dev, parent_stat.st_ino) != binding.parent_identity
            or parent_stat.st_uid != uid or (parent_stat.st_mode & forbidden)):
        return "stale"
    if _regular_identity(path, require_owner=True) != binding.db_identity:
        return "stale"
    generation_path = path.with_name(path.name + ".generation.lock")
    if _generation_identity(generation_path) != binding.lock_identity:
        return "stale"
    if runtime_db_recovery_pending(path):
        raise RuntimeDatabaseDeferred("recovery_pending")
    wait_wal = blocking and deadline is not None
    any_sidefile, incomplete_wal = _verify_sidefiles(
        path,
        transient_unlinked=True,
        require_wal_coverage=binding.stable_wal_snapshot and not wait_wal,
    )
    if binding.stable_wal_snapshot and (incomplete_wal or not any_sidefile):
        return "stale"
    return "reuse"


def _verify_reused_after_read(path: Path, binding: _ProjectionReadBinding) -> None:
    uid = os.geteuid()
    if uid != binding.uid:
        raise PermissionError("projection directory must belong to the current identity")
    if _directory_real_path(binding.db_fd) != binding.real_path:
        for directory, exp_dev, exp_ino in binding.ancestors:
            observed = directory.lstat()
            _reject_reparse(observed)
            if not stat.S_ISDIR(observed.st_mode) or (observed.st_dev, observed.st_ino) != (exp_dev, exp_ino):
                raise ValueError("projection parent identity or trust changed")
            _ensure_trusted_ancestor(None, directory, observed, read_only=True)
    parent_stat = path.parent.lstat()
    _reject_reparse(parent_stat)
    if not stat.S_ISDIR(parent_stat.st_mode) or (parent_stat.st_dev, parent_stat.st_ino) != binding.parent_identity:
        raise ValueError("projection parent identity or trust changed")
    if parent_stat.st_uid != uid:
        raise PermissionError("projection directory must belong to the current identity")
    forbidden = 0o077 if binding.require_private_directory else 0o022
    if parent_stat.st_mode & forbidden:
        raise PermissionError("projection directory is no longer private")
    db_stat = os.fstat(binding.db_fd)
    if (_regular_identity(path, require_owner=True) != binding.db_identity
            or not stat.S_ISREG(db_stat.st_mode) or db_stat.st_nlink != 1 or db_stat.st_uid != uid
            or (db_stat.st_dev, db_stat.st_ino) != binding.db_identity):
        raise BlockingIOError(errno.EAGAIN, "projection identity changed during read")
    generation_path = path.with_name(path.name + ".generation.lock")
    guard_stat = os.fstat(binding.guard_fd)
    if (_generation_identity(generation_path) != binding.lock_identity
            or not stat.S_ISREG(guard_stat.st_mode) or guard_stat.st_nlink != 1
            or (guard_stat.st_dev, guard_stat.st_ino) != binding.lock_identity):
        raise BlockingIOError(errno.EAGAIN, "projection database generation changed")
    if guard_stat.st_uid != uid or (guard_stat.st_mode & 0o077):
        raise PermissionError("projection generation lock is not private")
    _verify_sidefiles(path, transient_unlinked=True, require_wal_coverage=binding.stable_wal_snapshot)


def projection_read_failure(exc, path, stage, *, deadline_interrupted=False):
    from ..runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        classify_sqlite_operational_error,
    )

    reason = "unverified_read"
    retryable = False
    details = sqlite_error_details(exc)
    code = details.get("sqlite_errorcode")
    name = details.get("sqlite_errorname")
    operation = "open" if stage == "not_started" else "query"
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
    elif deadline_interrupted and code == sqlite3.SQLITE_INTERRUPT and details.get("category") != "structural":
        reason, retryable = "projection_read_deadline", True
    elif code == sqlite3.SQLITE_READONLY_ROLLBACK and details.get("category") != "structural":
        reason, retryable = "sqlite_hot_journal", True
    elif classify_sqlite_operational_error(exc) == "bounded_backoff":
        reason, retryable = "sqlite_read_busy", True
    detail = str(getattr(exc, "strerror", None) or exc)
    detail = detail.replace(str(path), "<database>").replace(str(path.parent), "<directory>")
    detail = " ".join(detail.split())[:160]
    action = ("retry existing projection after backoff" if retryable
              else "retain unknown and inspect projection read diagnostics")
    if reason == "sqlite_hot_journal":
        action = "retry after the projection writer recovers the SQLite rollback journal"
    if reason == ProjectionPermissionRepairRequired.reason:
        action = ("retain unknown; restart the gateway to repair the default directory, or place a configured "
                  "database in a dedicated directory with mode 0700, then read again")
    return ProjectionReadUnavailableError(
        f"PROJECTION_READ_UNAVAILABLE: {reason}: {type(exc).__name__}: {detail}; "
        f"database={path.name}; operation={operation}; sqlite_errorcode={code}; sqlite_errorname={name}; "
        f"effect_scope=projection_read; effect_outcome={stage}; next_action={action}",
        reason=reason, retryable=retryable, effect_outcome=stage,
        database=path.name, operation=operation, sqlite_errorcode=code, sqlite_errorname=name,
    )


@contextmanager
def _deadline_progress_guard(db, deadline, *, native_timeout, reused, interrupted_out):
    """连接寿命与借用预算分离；按当前调用的等待上限和剩余预算设置，归还时恢复原值。"""
    if deadline is None and not reused:
        yield
        return
    check_io_deadline(deadline)
    previous_ms = int(native_timeout * 1000)
    if reused:
        # 物理连接的首次等待预算可能比当前请求更短（甚至零等待），不能沿用为新请求的预算。
        with closing(db.execute("PRAGMA busy_timeout")) as cursor:
            previous_ms = cursor.fetchone()[0]
    effective = native_timeout if deadline is None else min(native_timeout, deadline - time.monotonic())
    effective_ms = max(0, int(effective * 1000))
    adjusted = effective_ms != previous_ms
    if adjusted:
        db.execute(f"PRAGMA busy_timeout={effective_ms:d}").close()

    def interrupt_on_deadline():
        if time.monotonic() >= deadline:
            interrupted_out[0] = True
            return 1
        return 0

    try:
        if deadline is not None:
            db.set_progress_handler(interrupt_on_deadline, 64)
        check_io_deadline(deadline)
        yield
    finally:
        # 租期层会记录 SQLite 错误并退役该连接，清理不能覆盖调用方的首因。
        if deadline is not None:
            with suppress(sqlite3.Error):
                db.set_progress_handler(None, 0)
        if adjusted:
            with suppress(sqlite3.Error):
                db.execute(f"PRAGMA busy_timeout={previous_ms:d}").close()


@contextmanager
def readonly_sqlite_connection(path: Path, *, blocking: bool = True, deadline: float | None = None,
                               require_private_directory: bool = True, timeout: float = 5.0,
                               stable_wal_snapshot: bool = False, readonly_shm: bool = False):
    from ..runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        classify_sqlite_operational_error,
        guarded_runtime_connect,
        retire_local_idle_runtime_connections,
        runtime_connection_guard_fd,
        runtime_db_recovery_pending,
    )
    from .sqlite_pool import (
        SQLITE_POOLED_CAPACITY_WAIT_SECONDS,
        check_read_cancelled,
        reserve_readonly_sqlite_connection,
    )
    from .sqlite_scope import borrow_reused_projection_read, scoped_projection_read

    path = Path(path).absolute()
    now = time.monotonic()
    native_timeout = max(0.0, timeout) if blocking else 0.0
    capacity_deadline = now + min(native_timeout, SQLITE_POOLED_CAPACITY_WAIT_SECONDS) if blocking else now
    if deadline is not None:
        capacity_deadline = min(capacity_deadline, deadline)
    mode_key = (require_private_directory, stable_wal_snapshot)
    directory_capacity = None
    stage = "not_started"
    caller_error = False
    deadline_interrupted = [False]
    try:
        check_read_cancelled()
        check_io_deadline(deadline)
        if not _windows_sqlite_platform() and not readonly_shm:
            with borrow_reused_projection_read(
                path,
                generation=mode_key,
                verify_before=lambda conn: _reused_binding_decision(
                    path, conn, blocking=blocking, deadline=deadline,
                ),
            ) as reused_db:
                if reused_db is not None:
                    physical_conn = reused_db._target if isinstance(reused_db, SQLiteConnectionLease) else reused_db
                    binding = physical_conn._projection_binding
                    with _deadline_progress_guard(
                        reused_db, deadline, native_timeout=native_timeout, reused=True,
                        interrupted_out=deadline_interrupted,
                    ):
                        stage = "started"
                        try:
                            yield reused_db
                        except BaseException as exc:
                            code = sqlite_error_details(exc).get("sqlite_errorcode")
                            caller_error = not (
                                (deadline_interrupted[0] and code == sqlite3.SQLITE_INTERRUPT)
                                or (code == sqlite3.SQLITE_READONLY_ROLLBACK and physical_conn._lease_error is exc)
                            )
                            raise
                    check_read_cancelled()
                    check_io_deadline(deadline)
                    _verify_reused_after_read(path, binding)
                    return
        if not _windows_sqlite_platform():
            directory_capacity = reserve_readonly_sqlite_connection(
                path, deadline=capacity_deadline, directory_fds=len(path.parent.parts),
            )
        chain_ancestors: list[tuple[Path, int, int]] = []
        with _projection_directory(
            path,
            read_only=True,
            require_private_directory=require_private_directory,
            chain_out=chain_ancestors,
        ) as (parent_fd, verify):
            if directory_capacity is not None:
                directory_capacity.opened()
            # 主库只由 SQLite 打开、关闭，避免 POSIX 裸 FD 关闭释放同 inode 的 SQLite 锁。
            identity = _regular_identity(path, require_owner=True)
            if identity is None:
                raise FileNotFoundError(errno.ENOENT, "readonly SQLite database is missing")
            generation_path = path.with_name(path.name + ".generation.lock")
            lock_identity = _generation_identity(generation_path)
            generation_guarded = lock_identity is not None and (parent_fd is not None or os.name == "nt")
            # S3-8a：只有保留了冷 WAL 的 immutable 连接才记下精确版本做前后比对。
            immutable_version = []

            def verify_read():
                verify()
                if _regular_identity(path, require_owner=True) != identity:
                    raise BlockingIOError(errno.EAGAIN, "projection identity changed during read")
                # 后到恢复意图只能阻止后续准入，已有 SH 仍证明本次读的代次。
                # 旧库短读后若首次出现侧车，仍沿主库 identity 和 WAL 快照复核。
                if (lock_identity is not None or stage == "not_started") and (
                        _generation_identity(generation_path) != lock_identity):
                    raise BlockingIOError(errno.EAGAIN, "projection database generation changed")
                if stage == "not_started" and runtime_db_recovery_pending(path):
                    raise RuntimeDatabaseDeferred("recovery_pending")
                _verify_sidefiles(path, transient_unlinked=True, require_wal_coverage=generation is not None)
                if immutable_version and _read_wal_generation(path) != (True, immutable_version[0]):
                    raise BlockingIOError(errno.EAGAIN, "readonly SQLite cold snapshot changed")

            generation = None
            if stable_wal_snapshot:
                while True:
                    try:
                        generation = _read_wal_generation(path)
                        break
                    except _WalCoverageUnavailable:
                        # EXCLUSIVE 写者可能短暂只留下 WAL。等原生覆盖恢复，不绕过 WAL 去读主库。
                        if not blocking or deadline is None:
                            raise
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise
                        check_read_cancelled()
                        time.sleep(min(remaining, FILE_LOCK_RETRY_INTERVAL_SECONDS))
                        check_read_cancelled()
                        check_io_deadline(deadline)
                        verify_read()

            connect_verified = False

            def connect():
                nonlocal connect_verified
                check_io_deadline(deadline)
                uri = path.as_uri() + "?mode=ro"
                if readonly_shm:
                    # 仅离线盘点选入。mode=ro 仍可能重建或刷新 -shm，连空 WAL 也一样。
                    # Unix VFS 的 readonly_shm 保留原生 WAL 可见性与锁；无法只读时不降级重开。
                    if generation is None:
                        raise ValueError("readonly SHM requires a stable WAL snapshot")
                    if not generation[0]:
                        if os.name != "posix" or sqlite3.sqlite_version_info < (3, 22, 0):
                            raise OSError(errno.ENOTSUP, "readonly SHM unavailable")
                        wal = _regular_file_stat(path.with_name(path.name + "-wal"), require_owner=True)
                        shm = _regular_file_stat(path.with_name(path.name + "-shm"), require_owner=True)
                        if (wal is None) != (shm is None):
                            raise _WalCoverageUnavailable(errno.EAGAIN, "incomplete WAL pair")
                        uri += "&vfs=unix&readonly_shm=1"
                options = {"cached_statements": 0} if stable_wal_snapshot else {}
                if generation is not None and generation[0]:
                    # 无侧车时先无 SQL 地核实日志格式。冷 WAL 可保留此连接，回滚日志须由 SQLite 原生协调。
                    from .sqlite_probe import (
                        cold_wal_hint,
                        lowest_free_descriptor,
                        remember_cold_wal,
                    )

                    # 只复用同一 dev/inode/size/mtime/ctime 的冷 WAL 正证据，仍逐次核实侧车与完整代次。
                    known_wal = cold_wal_hint(generation[1])
                    near = None if known_wal else lowest_free_descriptor()
                    probe = sqlite3.connect(uri + "&immutable=1", uri=True, timeout=native_timeout,
                                            factory=_ProjectionSQLiteConnection, **options)
                    try:
                        cold_wal = known_wal or _is_cold_wal(path, generation[1][2], near=near)
                        if cold_wal:
                            immutable_version.append(generation[1])
                        verify_read()
                        if cold_wal and not known_wal:
                            remember_cold_wal(generation[1])
                    except BaseException as error:
                        try:
                            probe.close()
                        except BaseException as cleanup:
                            error.sqlite_cleanup_error = cleanup
                            error.sqlite_unclosed_factory_connection = probe
                        raise
                    if cold_wal:
                        probe._verified_cold_wal = True
                        connect_verified = True
                        return probe
                    try:
                        probe.close()
                    except BaseException as error:
                        error.sqlite_unclosed_factory_connection = probe
                        raise
                    check_io_deadline(deadline)
                return sqlite3.connect(uri, uri=True, timeout=native_timeout, factory=_ProjectionSQLiteConnection, **options)

            opened_new = False
            cacheable = (
                generation_guarded
                and not readonly_shm
                and not (generation is not None and generation[0])
            )

            def open_guarded():
                nonlocal opened_new
                opened_new = True
                conn = guarded_runtime_connect(
                    path, connect, readonly_parent_fd=parent_fd, generation_present=generation_guarded,
                    readonly_reservation=lambda: reserve_readonly_sqlite_connection(path, deadline=capacity_deadline),
                    readonly_deadline=deadline,
                )
                if cacheable and not _windows_sqlite_platform() and chain_ancestors:
                    guard_fd = runtime_connection_guard_fd(conn)
                    db_fd = _locate_opened_db_fd(identity, after_fd=guard_fd) if guard_fd is not None else None
                    real_path = _directory_real_path(db_fd) if db_fd is not None else None
                    if guard_fd is not None and db_fd is not None and real_path is not None:
                        conn._projection_binding = _ProjectionReadBinding(
                            db_fd=db_fd,
                            guard_fd=guard_fd,
                            db_identity=identity,
                            lock_identity=lock_identity,
                            parent_identity=(chain_ancestors[-1][1], chain_ancestors[-1][2]),
                            ancestors=tuple(chain_ancestors),
                            real_path=real_path,
                            uid=os.geteuid(),
                            require_private_directory=require_private_directory,
                            stable_wal_snapshot=stable_wal_snapshot,
                        )
                return conn

            verify_read()
            # 新开连接先预约并核实整条目录链；未持代次共享锁或没有侧车时的稳定快照仍走短连接，绝不缓存 immutable 探针。
            cache_generation = mode_key if cacheable else None
            with scoped_projection_read(path, open_guarded, generation=cache_generation) as db:
                check_read_cancelled()
                if opened_new and not connect_verified:
                    verify_read()
                check_io_deadline(deadline)
                with _deadline_progress_guard(
                    db, deadline, native_timeout=native_timeout, reused=not opened_new,
                    interrupted_out=deadline_interrupted,
                ):
                    stage = "started"
                    try:
                        yield db
                    except BaseException as exc:
                        # 只转换本连接的预算中断或热日志；调用方自身的异常保持原样。
                        code = getattr(exc, "sqlite_errorcode", None) if isinstance(exc, sqlite3.Error) else None
                        physical = getattr(db, "_target", db)
                        caller_error = not (
                            (deadline_interrupted[0] and code == sqlite3.SQLITE_INTERRUPT)
                            or (code == sqlite3.SQLITE_READONLY_ROLLBACK and getattr(physical, "_lease_error", None) is exc)
                        )
                        raise
                check_read_cancelled()
                check_io_deadline(deadline)
                verify_read()
    except InterruptedError:
        raise
    except (OSError, ValueError, sqlite3.Error) as exc:
        if stage == "not_started" and isinstance(exc, RuntimeDatabaseDeferred) and exc.reason == "recovery_pending":
            # 覆盖准入复核和新开连接取代次门两处拒绝。闲置读连接仍持 SH，不能留到 scope 退出。
            retire_local_idle_runtime_connections(path)
        if caller_error or classify_sqlite_operational_error(exc) == "integrity_review":
            raise
        raise projection_read_failure(exc, path, stage, deadline_interrupted=deadline_interrupted[0]) from exc
    finally:
        if directory_capacity is not None:
            directory_capacity.release()
