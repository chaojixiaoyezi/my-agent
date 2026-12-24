"""冷段的字节、文件和续扫操作。磁盘格式、提交权威与留存规则由各领域持有。"""

from __future__ import annotations

import os
import stat
import threading
import time
from collections.abc import Callable, Hashable, Iterable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import BinaryIO, Protocol, TypeVar

from ..common.cache_freshness import wal_stat_signature
from ..common.nofollow_fs import NoFollowPathError, _validate_relative_parts
from ..common.nofollow_fs import write_chunks_atomic_beneath as write_chunks_atomic_beneath
from ..observability.segment_io import append_chunks as append_chunks
from ..observability.segment_io import encode_json_frame as encode_json_frame
from ..observability.segment_io import segment_name as segment_name
from ..observability.segment_io import sha256_hex as sha256_hex
from ..observability.segment_io import sync_directory as sync_directory

_Stamp = TypeVar("_Stamp", bound=float | None)


class _DirectoryPage(Protocol):
    def __call__(
        self, root: Path, parts: tuple[str, ...], cursor: dict, limit: int, *, require_dir_fd: bool,
    ) -> tuple[list[str], dict, bool]: ...


def write_frame_chunks(stream: BinaryIO, chunks: Iterable[bytes]) -> None:
    """在已定位的缓冲流中写完一帧，并先于索引事务刷盘。"""
    for chunk in chunks:
        stream.write(chunk)
    stream.flush()
    os.fsync(stream.fileno())


def file_stamp(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


# 函数用途: 一个存储源此刻的代次；写前日志不看变更时间（见 wal_stat_signature），谁只是打开看过它不算变。
def source_stamp(name: str | os.PathLike[str], info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (*wal_stat_signature(info), info.st_nlink) if os.fspath(name).endswith("-wal") else file_stamp(info)


_idle_scans = threading.local()


class IdleStorageScan:
    """只复用本线程单片核完的来源。过大、跨片、争用或出错均继续走原扫描。

    stat 身份（设备、inode、大小、mtime/ctime 纳秒、链接数）只证明“看起来没变”：6.13 前的 ext4 按 jiffy
    粗粒度记时，同一时钟格内的同尺寸改写（如 WAL 重置后覆盖帧）或目录新增可能不改身份，删后复用的 inode
    落在同一格时也一样；APFS 为纳秒粒度。故命中从不延长 1 小时单调复查，到期删除时刻另行失效，误判最多
    把一次需要的扫描推迟到该复查。键与路径都存字符串，按本线程总路径数封顶，最坏只占数 MB。
    """

    max_paths, max_proofs, max_proof_paths, audit_seconds = 4096, 1024, 64, 3600.0

    def __init__(self, index: Path, policy: tuple[Hashable, ...] = (), *, sweep=None):
        policy = tuple(os.fspath(part) if isinstance(part, os.PathLike) else part for part in policy)
        self.key = (os.fspath(Path(index).absolute()), policy)
        self.stamps: dict[str, tuple | None] = {}
        self.valid = True
        self.sweep = sweep
        self.overflow = False
        self.state = vars(_idle_scans)
        self.cache = self.state.setdefault("entries", {})
        self.state.setdefault("paths", 0)

    def unchanged(self, now: float) -> bool:
        previous = self.cache.pop(self.key, None)
        if previous is not None:
            self.state["paths"] -= len(previous[2])
            audit, due, stamps = previous
            try:
                if (time.monotonic() < audit and now < due
                        and all(self._stamp(path) == stamp for path, stamp in stamps)):
                    self._store(previous)
                    if self.sweep is not None:
                        self.stamps = dict(stamps)
                        self.sweep.page(self, None, None, due if due != float("inf") else None)
                    return True
            except OSError:
                pass
        for suffix in ("", "-wal", "-journal"):
            self.watch(self.key[0] + suffix)
        return False

    @staticmethod
    def _stamp(path: str):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise OSError("存储源类型不可复用")
        return source_stamp(path, info)

    def watch(self, path: Path | str, *, parent_tracked=False):
        path = os.fspath(path)
        if self.overflow or (not self.valid and self.sweep is None) or path in self.stamps:
            return
        try:
            stamp = self._stamp(path)
        except OSError:
            self.overflow = True
            self.valid = False
            return
        # 不存在的分片由父目录代次覆盖，避免每拍为每个 owner 重查 256 个空目录。
        if stamp is None and parent_tracked:
            return
        if len(self.stamps) >= self.max_proof_paths:
            self.valid = False
            if self.sweep is None or len(self.stamps) >= self.sweep.max_sources:
                self.overflow = True
                return
        self.stamps[path] = stamp

    def remember(self, due: float = float("inf")):
        if self.valid:
            self._store((time.monotonic() + self.audit_seconds, due, tuple(self.stamps.items())))

    def _store(self, proof) -> None:
        cache, size = self.cache, len(proof[2])
        while cache and (len(cache) >= self.max_proofs or self.state["paths"] + size > self.max_paths):
            oldest = next(iter(cache))
            if cache[oldest][0] > time.monotonic():
                # 满载时不挤掉仍在复查期内的证明：轮转访问超出容量也保住已有命中，过期证明再让位。
                return
            self.state["paths"] -= len(cache.pop(oldest)[2])
        cache[self.key] = proof
        self.state["paths"] += size


def unlink_verified_leaf(
    parent_fd: int,
    name: str,
    expected: tuple[int, int, int, int, int, int],
    *,
    changed: Exception,
    unsynced: Exception | None = None,
) -> None:
    """持有领域锁及删除许可时核对并删除；可选区分已摘除但目录未确认刷盘。"""
    _validate_relative_parts((name,))
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if file_stamp(current) != expected:
        raise changed
    os.unlink(name, dir_fd=parent_fd)
    try:
        os.fsync(parent_fd)
    except OSError as exc:
        if unsynced is None:
            raise
        raise unsynced from exc


def unlink_permission(
    guard: Callable[[_Stamp], AbstractContextManager[bool]] | None,
    packed_at: _Stamp,
) -> AbstractContextManager[bool]:
    """在实际删除期间持有宿主对本次发表时间的冷静期和保全许可。"""
    return nullcontext(True) if guard is None else guard(packed_at)


def scan_tree_step(
    root: Path,
    stack: list[list],
    remaining: int,
    *,
    page: _DirectoryPage,
    descend: Callable[[tuple[str, ...], str], bool],
    include: Callable[[tuple[str, ...], str], bool],
    page_size: int = 16,
) -> tuple[tuple[str, ...] | None, int]:
    """推进已有的分层页游标，返回一个候选和本页实际枚举成本。"""
    frame = stack[-1]
    parts = tuple(frame[0])
    if len(frame) == 2:
        frame.extend(([], False))
    cost = 1
    if not frame[2]:
        try:
            names, cursor, complete = page(root, parts, frame[1], min(page_size, remaining), require_dir_fd=False)
        except (FileNotFoundError, NotADirectoryError, NoFollowPathError, PermissionError):
            stack.pop()
            return None, cost
        frame[1:] = [cursor, list(reversed(names)), complete]
        cost = max(1, cursor.get("last_scanned", 0))
    name = frame[2].pop() if frame[2] else None
    if not frame[2] and frame[3]:
        stack.pop()
    if name is None:
        return None, cost
    if descend(parts, name):
        stack.append([[*parts, name], {}])
        return None, cost
    return ((*parts, name) if include(parts, name) else None), cost


def scan_segments(
    directory: int | Path,
    matches: Callable[[str], bool],
    restore: Callable[[str], None],
    *,
    on_error: Callable[[str, Exception], None],
    errors: tuple[type[Exception], ...],
) -> None:
    """逐段展开自描述内容，单段失败时按领域规则记账并继续。"""
    with os.scandir(directory) as entries:
        for entry in entries:
            if matches(entry.name):
                try:
                    restore(entry.name)
                except errors as exc:
                    on_error(entry.name, exc)


def restore_missing_copy(
    current: bytes | None,
    raw: bytes,
    publish: Callable[[], None],
    *,
    unchanged: str = "unchanged",
) -> str:
    """在原路径锁内保留已有原件，缺失时才调用原子发表者。"""
    if current is not None:
        return unchanged if current == raw else "conflicts"
    publish()
    return "restored"
