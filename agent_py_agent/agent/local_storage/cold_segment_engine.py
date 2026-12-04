"""冷段的字节、文件和续扫操作。磁盘格式、提交权威与留存规则由各领域持有。"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import BinaryIO, Protocol, TypeVar

from ..common.nofollow_fs import NoFollowPathError, _validate_relative_parts, open_directory_beneath
from ..common.nofollow_fs import write_chunks_atomic_beneath as write_chunks_atomic_beneath

_Stamp = TypeVar("_Stamp", bound=float | None)


class _DirectoryPage(Protocol):
    def __call__(
        self, root: Path, parts: tuple[str, ...], cursor: dict, limit: int, *, require_dir_fd: bool,
    ) -> tuple[list[str], dict, bool]: ...


def segment_name(bucket: str, suffix: str, *, token: str | None = None) -> str:
    """在原分桶下使用随机标识，或保留索引分配的段序号。"""
    return f"{bucket}-{uuid.uuid4().hex if token is None else token}{suffix}"


def sha256_hex(raw: bytes | bytearray | memoryview) -> str:
    return hashlib.sha256(raw).hexdigest()


def encode_json_frame(
    fields: Mapping[str, object],
    *,
    raw: bytes | None = None,
    body_key: str = "raw",
    trailing_fields: Mapping[str, object] | None = None,
    allow_nan: bool = True,
) -> bytes:
    """按原字段顺序生成 ASCII JSONL，正文可嵌入或由调用者紧接段头写入。"""
    frame = dict(fields)
    if raw is not None:
        frame[body_key] = base64.b64encode(raw).decode("ascii")
    if trailing_fields is not None:
        frame.update(trailing_fields)
    return json.dumps(frame, separators=(",", ":"), allow_nan=allow_nan).encode("ascii") + b"\n"


def write_frame_chunks(stream: BinaryIO, chunks: Iterable[bytes]) -> None:
    """在已定位的缓冲流中写完一帧，并先于索引事务刷盘。"""
    for chunk in chunks:
        stream.write(chunk)
    stream.flush()
    os.fsync(stream.fileno())


def append_chunks(fd: int, offset: int, chunks: Iterable[bytes], *, short_write_error: OSError) -> None:
    """写入已核验的偏移，补齐短写。调用者可合并同段的刷盘操作。"""
    os.lseek(fd, offset, os.SEEK_SET)
    for chunk in chunks:
        view = memoryview(chunk)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise short_write_error
            view = view[count:]


def sync_directory(root: Path, parts: tuple[str, ...], *, require_dir_fd: bool = False) -> None:
    descriptor = open_directory_beneath(root, parts, require_dir_fd=require_dir_fd)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def file_stamp(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


def unlink_verified_leaf(
    parent_fd: int,
    name: str,
    expected: tuple[int, int, int, int, int, int],
    *,
    changed: Exception,
) -> None:
    """持有领域锁及删除许可时，核对原件身份后在已核实的父目录内删除。"""
    _validate_relative_parts((name,))
    current = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    if file_stamp(current) != expected:
        raise changed
    os.unlink(name, dir_fd=parent_fd)
    os.fsync(parent_fd)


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
