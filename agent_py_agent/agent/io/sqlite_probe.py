"""普通探针只查元数据；换库只在连接已关闭的边界核对 SQLite 排他锁。"""
from __future__ import annotations

import errno
import os
import sqlite3
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from ..common.json_io import check_io_deadline
from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES
from .sqlite_header import borrowed_sqlite_header as _borrowed_sqlite_header
from .sqlite_header import scan_open_sqlite_header
from .sqlite_pool import open_budgeted_sqlite

# SQLite unix VFS 的固定文件格式边界，不是等待或容量参数。
_SQLITE_SHARED_FIRST, _SQLITE_SHARED_SIZE = 0x40000000 + 2, 510
# 进程级、非持有的 FD 号提示：键为库文件 (st_dev, st_ino)，值只是上次借读成功的描述符号整数；
# 从不 dup/关闭/持有该 FD，也不延长任何 FD 寿命，每次使用前都按 fstat→pread→fstat 重新核验身份。
# S3-2：原为线程本地；线程频繁生灭时新线程的提示必然落空、退回 /dev/fd 全量扫描（负载下约 31.6k 次 fstat/s）。
_HEADER_FD_HINTS: dict[tuple[int, int], int] = {}
_HEADER_FD_HINTS_LOCK = threading.Lock()
# 只记稳定快照前后已核验的冷 WAL 格式，不保留 FD；锁和容量复用库头提示。
_COLD_WAL_HINTS: dict[tuple, None] = {}
# 进程内最多记住的库文件 FD 号提示条数；超出时淘汰最早写入的一条。
_SQLITE_HEADER_FD_HINT_MAX_ENTRIES = 1024
# S3-2b：新连接的库 FD 候选窗口，从连接打开前的最低空闲 FD 号起往后试几个（并发线程同时开 FD 会把它往后挤）。
_SQLITE_HEADER_NEAR_PROBE_COUNT = 8


def _require_no_local_database_handles(db: Path) -> None:
    from ..runtime_db.recovery_guard import ungated_opening_in_progress

    if os.name == "nt":
        return  # Windows replace 自身拒绝仍打开的 SQLite 文件。
    if ungated_opening_in_progress(db):
        raise BlockingIOError("runtime_db_local_reader_attached")
    expected = os.lstat(db)
    # 不打开原库：关闭任一同 inode 的新 FD 会破坏本进程已有 SQLite record lock。
    # “没有本地句柄”是对当前全部 FD 的负证明，恢复/隔离/替换前必须全量扫描，不能用读头的 FD 号提示。
    with os.scandir("/dev/fd") as entries:
        for entry in entries:
            try:
                info = os.fstat(int(entry.name))
            except (OSError, ValueError):
                continue
            if (info.st_dev, info.st_ino) == (expected.st_dev, expected.st_ino):
                raise BlockingIOError("runtime_db_local_reader_attached")


@contextmanager
def sqlite_connections_locked_out(db: Path) -> Iterator[None]:
    """本进程连接已排空后检查非托管执行体；持锁期间不能再开关 SQLite/原库 FD。

    别的线程的新连接在整段期间都被推迟（调用方已持 EX 时由 EX 登记，否则由此门登记）；先登记再查描述符表，
    所以查完之后也不会再冒出一条。
    """
    from ..runtime_db.recovery_guard import ungated_openings_refused

    with ungated_openings_refused(db), _external_connections_locked_out(db):
        yield


@contextmanager
def _external_connections_locked_out(db: Path) -> Iterator[None]:
    """POSIX record lock 随本进程任一同 inode FD 关闭而释放，因此此门只包最后的
    sidecar 摘除与 replace，不包校验/复制。Windows 由原 EX 门和 replace 拒绝打开文件。
    """
    _require_no_local_database_handles(db)
    descriptor = os.open(db, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened, current = os.fstat(descriptor), os.lstat(db)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)):
            raise BlockingIOError("SQLite 文件身份已变化")
        if os.name != "nt":
            import fcntl

            fcntl.lockf(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB,
                        _SQLITE_SHARED_SIZE, _SQLITE_SHARED_FIRST)
        yield
    finally:
        os.close(descriptor)


def sqlite_readonly_probe_uri(db: Path) -> str:
    """保留 SQLite 的锁与 WAL 语义，不用 immutable 绕过并发写者。"""
    from ..runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        runtime_db_exclusive_owned,
        runtime_db_recovery_pending,
    )

    if runtime_db_recovery_pending(db) and not runtime_db_exclusive_owned(db):
        raise RuntimeDatabaseDeferred("recovery_pending")
    return Path(db).absolute().as_uri() + "?mode=ro"


# LLM: S3-2b：SQLite 打开库文件时按 POSIX 拿最低空闲 FD 号，所以新连接的库 FD 通常就是连接前的最低空闲号
#   （其他线程同时开 FD 时往后挪几位）。取号时只开关 /dev/null，不碰任何 SQLite 文件；结果只是候选，借读照样核 inode。
# 函数用途: 返回此刻最低的空闲 FD 号；取不到时返回 None。
def lowest_free_descriptor() -> int | None:
    if os.name == "nt":
        return None
    try:
        descriptor = os.open(os.devnull, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return None
    os.close(descriptor)
    return descriptor


def cold_wal_hint(version: tuple) -> bool:
    with _HEADER_FD_HINTS_LOCK:
        return version in _COLD_WAL_HINTS


def remember_cold_wal(version: tuple) -> None:
    with _HEADER_FD_HINTS_LOCK:
        if version not in _COLD_WAL_HINTS and len(_COLD_WAL_HINTS) >= _SQLITE_HEADER_FD_HINT_MAX_ENTRIES:
            _COLD_WAL_HINTS.pop(next(iter(_COLD_WAL_HINTS)))
        _COLD_WAL_HINTS[version] = None


def _remember_header_fd(identity: tuple[int, int], descriptor: int) -> None:
    with _HEADER_FD_HINTS_LOCK:
        _HEADER_FD_HINTS.pop(identity, None)
        while _HEADER_FD_HINTS and len(_HEADER_FD_HINTS) >= _SQLITE_HEADER_FD_HINT_MAX_ENTRIES:
            _HEADER_FD_HINTS.pop(next(iter(_HEADER_FD_HINTS)))
        _HEADER_FD_HINTS[identity] = descriptor


def _opened_sqlite_header(db: Path, *, near: int | None = None, info: os.stat_result | None = None) -> bytes:
    """仅在调用方持有 SQLite 连接时借读其 FD；不接管、不复制或关闭库描述符。

    先试本进程上次命中的 FD 号（只是整数提示，核验同全量扫描）；再试调用方在打开连接前取得的最低空闲 FD 号
    起的一小段（near，新连接的库 FD 通常落在这里）；都未命中再走原 /dev/fd 全量扫描。
    头内容从不缓存：命中提示也照样借读现盘字节。调用方刚看过这个文件的，把 info 传进来，不再看第二遍。
    """
    expected = os.lstat(db) if info is None else info
    identity = expected.st_dev, expected.st_ino
    if not hasattr(os, "pread"):
        return b""
    with _HEADER_FD_HINTS_LOCK:
        hinted = _HEADER_FD_HINTS.get(identity)
    if hinted is not None:
        header = _borrowed_sqlite_header(hinted, identity)
        if header is not None:
            return header
        with _HEADER_FD_HINTS_LOCK:
            if _HEADER_FD_HINTS.get(identity) == hinted:
                del _HEADER_FD_HINTS[identity]
    if near is not None:
        for descriptor in range(near, near + _SQLITE_HEADER_NEAR_PROBE_COUNT):
            header = _borrowed_sqlite_header(descriptor, identity)
            if header is not None:
                _remember_header_fd(identity, descriptor)
                return header
    descriptor, header = scan_open_sqlite_header(identity)
    if descriptor is not None:
        _remember_header_fd(identity, descriptor)
    return header


# 宿主与常见工具给 SQLite 主库用的后缀。-wal 和 -journal 上没有 SQLite 记录锁，照普通文件读即可。
_DATABASE_NAME_SUFFIXES = (".db", ".sqlite3", ".sqlite")


# LLM: 读文件和文本搜索在宿主进程里打开模型指名的路径，那可能正是本进程连着的库：普通描述符一关，它的全部记录锁就没了，别的
#   进程随后可以截短 -shm。这里只让 SQLite 自己打开、关闭，借它的描述符看库头。名字不像库的不做任何 IO。
# 函数用途: 判断一个已解析的路径是不是 SQLite 主库或它的 -shm；库正被换代或额度用尽时抛 BlockingIOError。
def is_sqlite_file(path: Path) -> bool:
    from ..runtime_db.recovery_guard import RuntimeDatabaseDeferred

    main = path.with_name(path.name.removesuffix("-shm"))
    if not main.name.endswith(_DATABASE_NAME_SUFFIXES):
        return False
    near = lowest_free_descriptor()
    try:
        with closing(open_budgeted_sqlite(main, main.absolute().as_uri() + "?mode=ro", uri=True, timeout=0)):
            return _opened_sqlite_header(main, near=near)[:16] == b"SQLite format 3\x00"
    except RuntimeDatabaseDeferred as error:
        raise BlockingIOError(errno.EAGAIN, "SQLite 数据库正忙，请稍后重试", str(path)) from error
    # absent: SQLite 打不开它（没有权限、是目录、-shm 旁没有主库）：没有连接会在上面，由调用方按普通文件报原因
    except sqlite3.OperationalError:
        return False


# LLM: 给要原样取走库文件的调用方（插件目录导入）：同样只由 SQLite 打开、关闭，借它的描述符读。observed 是调用方沿已验证的父目录
#   核过的文件，SQLite 打开的若不是它就借不到；长度不符即读取期间变了。
# 函数用途: 原样读出 is_sqlite_file 认出的一个主库文件。
def read_sqlite_file(path: Path, observed: os.stat_result) -> bytes:
    try:
        with closing(open_budgeted_sqlite(path, sqlite_readonly_probe_uri(path), uri=True, timeout=0)):
            _, content = scan_open_sqlite_header((observed.st_dev, observed.st_ino), size=observed.st_size)
    except sqlite3.OperationalError as error:
        raise BlockingIOError(errno.EAGAIN, "SQLite 数据库正忙，请稍后重试", str(path)) from error
    if len(content) != observed.st_size:
        raise BlockingIOError(errno.EAGAIN, "SQLite 数据库在读取期间变了，请稍后重试", str(path))
    return content


def require_plain_sqlite_files(db: Path, *, beneath: Path | None = None) -> None:
    """仅用 lstat 拒绝链接及非普通库文件，避免原始 fd 关闭释放 SQLite 锁。"""
    db = Path(db)
    if beneath is not None:
        root = Path(beneath).absolute()
        parts = db.absolute().relative_to(root).parts
        if not parts or ".." in parts or ".." in root.parts:
            raise ValueError("SQLite 库必须位于指定根目录内")
        parent = root
        for part in ("", *parts[:-1]):
            parent = parent / part
            if not stat.S_ISDIR(os.lstat(parent).st_mode):
                raise ValueError("拒绝链接或非目录 SQLite 父路径")
    for suffix in ("", *SQLITE_SIDECAR_SUFFIXES):
        try:
            info = os.lstat(Path(str(db) + suffix))
        except FileNotFoundError:
            if not suffix:
                raise
            continue
        if suffix and stat.S_ISREG(info.st_mode) and info.st_nlink == 0:
            # 并发提交正删除旁车（DELETE 日志模式每次提交删 -journal）：lstat 查到名字后、取属性前
            # 已被 unlink 的 inode 报 st_nlink=0。它不是链接，与"已不存在"同一事实，按缺失处理。
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("拒绝链接或非普通单链接 SQLite 文件")


def probe_file_signature(path: Path) -> tuple[Any, ...]:
    """单文件签名: (mtime_ns, size, inode);不存在/不可读用显式占位(本身也是可比状态)。"""
    try:
        status = path.stat()
    except OSError:
        return ("missing",)
    return (status.st_mtime_ns, status.st_size, status.st_ino)


@contextmanager
def quiescent_sqlite_probe(
    owner_home: Path, primary: Path, *, deadline: float | None = None, legacy: Path | None = None,
) -> Iterator[sqlite3.Connection | None]:
    """短时只读打开准确 SQLite 权威库。读取前后权威变化时放弃静止证明。"""
    db_path = primary
    if legacy is not None and not primary.exists() and not primary.is_symlink():
        db_path = legacy
    if owner_home.is_symlink() or db_path.is_symlink() or db_path.parent.is_symlink() or not db_path.is_file():
        yield None
        return
    wal, shm = Path(f"{db_path}-wal"), Path(f"{db_path}-shm")
    has_wal = wal.exists()
    if wal.is_symlink() or shm.is_symlink() or (has_wal and (not wal.is_file() or not shm.is_file())):
        yield None
        return
    paths = (primary, db_path, wal)
    before = tuple(probe_file_signature(path) for path in paths)
    if db_path != primary and before[0] != ("missing",):
        yield None
        return
    address = sqlite_readonly_probe_uri(db_path)
    timeout = 0.05 if deadline is None else min(0.05, max(0.0, deadline - time.monotonic()))
    if not has_wal and not shm.exists():
        # 兼容冷 WAL 零旁文件合同：只借 SQLite 已管理的 FD 读头，DELETE 库仍保留正常读锁。
        near = lowest_free_descriptor()
        with closing(open_budgeted_sqlite(db_path, address, uri=True, timeout=timeout)):
            cold_wal = _opened_sqlite_header(db_path, near=near)[18:20] == b"\x02\x02"
        if cold_wal and not wal.exists() and not shm.exists():
            address += "&immutable=1"
    check_io_deadline(deadline)
    if deadline is not None:
        timeout = min(timeout, max(0.0, deadline - time.monotonic()))
    with closing(open_budgeted_sqlite(db_path, address, uri=True, timeout=timeout)) as conn:
        if deadline is not None:
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 100)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        yield conn
        if before != tuple(probe_file_signature(path) for path in paths):
            raise sqlite3.DatabaseError("runtime authority changed during quiescent probe")
