"""有界目录遍历与结构化覆盖度。"""
from __future__ import annotations

import base64
import ctypes
import os
import stat
import sys
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from threading import RLock

from . import nofollow_fs
from .nofollow_fs import open_directory_beneath


@dataclass(frozen=True)
class BoundedWalkResult:
    paths: tuple[Path, ...]
    truncated: bool
    coverage: dict[str, object]


# LLM: 调用方提供包含规则，返回路径与覆盖事实；默认不跟随符号链接。
# 函数用途: 在预算内枚举目录，明确区分完整结果与部分观察。
def bounded_walk(
    root: Path, *, include: Callable[[os.DirEntry[str]], bool],
    exclude_dir_names: frozenset[str] = frozenset({".git", "__pycache__"}),
    max_depth: int = 8, max_entries: int = 20000, max_dirs: int = 4000,
    deadline_seconds: float = 2.0, follow_symlinks: bool = False,
    exclude_relative_paths: frozenset[str] = frozenset(),
) -> BoundedWalkResult:
    base = Path(root)
    started = time.monotonic()
    paths: list[Path] = []
    coverage: dict[str, object] = {
        "visited_entries": 0, "visited_dirs": 0, "pruned_dirs": 0,
        "elapsed_ms": 0.0, "stop_reason": "complete", "error_count": 0,
    }
    entries = dirs = pruned = errors = 0
    depth_limited = False
    stop_reason = "complete"
    pending = [(base, 0)] if base.is_dir() and (follow_symlinks or not base.is_symlink()) else []
    seen: set[tuple[int, int]] = set()
    while pending:
        directory, depth = pending.pop()
        if time.monotonic() - started >= max(0.0, deadline_seconds):
            stop_reason = "deadline"
            break
        if dirs >= max(0, max_dirs):
            stop_reason = "max_dirs"
            break
        if entries >= max(0, max_entries):
            stop_reason = "max_entries"
            break
        try:
            if follow_symlinks:
                stat = directory.stat()
                identity = (stat.st_dev, stat.st_ino)
                if identity in seen:
                    pruned += 1
                    continue
                seen.add(identity)
            # 不先 list(scandir)：高扇出单目录也受 entry/deadline 预算约束。
            with os.scandir(directory) as iterator:
                dirs += 1
                children: list[tuple[Path, int]] = []
                while True:
                    if time.monotonic() - started >= max(0.0, deadline_seconds):
                        stop_reason = "deadline"
                        break
                    if entries >= max(0, max_entries):
                        stop_reason = "max_entries"
                        break
                    entry = next(iterator, None)
                    if entry is None:
                        break
                    entries += 1
                    if not follow_symlinks and entry.is_symlink():
                        continue
                    is_dir = entry.is_dir(follow_symlinks=follow_symlinks)
                    path = Path(entry.path)
                    if is_dir and (entry.name in exclude_dir_names or
                                   path.relative_to(base).as_posix() in exclude_relative_paths):
                        pruned += 1
                        continue
                    if include(entry):
                        paths.append(path)
                    if is_dir:
                        if depth >= max(0, max_depth):
                            depth_limited = True
                            pruned += 1
                        else:
                            children.append((path, depth + 1))
                pending.extend(reversed(children))
        except OSError:
            # 目录自然消失或不可读只提供部分观察，不能把缺口说成完整扫描。
            errors += 1
        if stop_reason != "complete":
            break
    if stop_reason == "complete" and depth_limited:
        stop_reason = "max_depth"
    coverage.update(visited_entries=entries, visited_dirs=dirs, pruned_dirs=pruned,
                    elapsed_ms=(time.monotonic() - started) * 1000,
                    stop_reason=stop_reason, error_count=errors)
    return BoundedWalkResult(tuple(paths), stop_reason != "complete" or bool(errors), coverage)


# 原生目录分页每次读取的缓冲字节上限。
DIRECTORY_BUFFER_BYTES = 32768
_DIRENT_READER: list = []


# LLM: 安全读取或设置目录FD的内核偏移，不支持目录seek时回退到0且不抛异常。
# 函数用途: 为大目录跨缓存淘汰恢复提供有界内核目录块定位。
def _safe_dir_lseek(fd, pos, whence):
    try:
        return max(0, int(os.lseek(fd, pos, whence)))
    except OSError:
        return 0


# LLM: 只读POSIX目录流的公开dirent64布局，不访问CPython对象内存；未消费缓冲可持久化，避免冷恢复重放。
# 类用途: 在64位Linux/macOS上提供等同scandir的惰性名称枚举及准确逐项偏移。
class _DirectoryStream:
    def __init__(self, descriptor):
        self.descriptor = descriptor
        self.pending = b''
        self.operation = _dirent_reader()
        self.buffer = ctypes.create_string_buffer(DIRECTORY_BUFFER_BYTES)

    def __enter__(self):
        return self

    def __exit__(self, exc_type=None, exc=None, traceback=None):
        return False

    def __iter__(self):
        return self

    def checkpoint(self):
        return {'pending': base64.b64encode(self.pending).decode('ascii'),
                'offset': _safe_dir_lseek(self.descriptor, 0, os.SEEK_CUR)}

    def restore(self, pending):
        self.pending = base64.b64decode(pending, validate=True)

    def __next__(self):
        while True:
            if not self.pending:
                args = [self.descriptor, self.buffer, len(self.buffer)]
                if sys.platform == 'darwin':
                    base = ctypes.c_longlong()
                    args.append(ctypes.byref(base))
                count = self.operation(*args)
                if count < 0:
                    error = ctypes.get_errno()
                    raise OSError(error, os.strerror(error))
                if not count:
                    raise StopIteration
                self.pending = ctypes.string_at(self.buffer, count)
            # 仅解析已复制且有界的字节串，不解引用dirent或CPython对象内存。
            name_offset = 21 if sys.platform == 'darwin' else 19
            type_offset = 20 if sys.platform == 'darwin' else 18
            record_length = int.from_bytes(self.pending[16:18], sys.byteorder)
            if not name_offset < record_length <= len(self.pending):
                raise OSError('invalid directory record')
            record, self.pending = self.pending[:record_length], self.pending[record_length:]
            raw = record[name_offset:]
            if b'\x00' not in raw:
                raise OSError('unterminated directory name')
            name = os.fsdecode(raw.split(b'\x00', 1)[0])
            if name in ('.', '..'):
                continue
            return _DirectoryEntry(name, record[type_offset], self.descriptor)


# LLM: 每次新建CDLL都会重建函数指针类，成本与读一个小目录相当；进程内只绑定一次libc目录读取入口。
# 函数用途: 返回已设好参数类型的getdirentries/getdents64函数。
def _dirent_reader():
    if not _DIRENT_READER:
        operation = getattr(ctypes.CDLL(None, use_errno=True),
                            '__getdirentries64' if sys.platform == 'darwin' else 'getdents64')
        argument_types = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t]
        if sys.platform == 'darwin':
            argument_types.append(ctypes.POINTER(ctypes.c_longlong))
        operation.argtypes = argument_types
        operation.restype = ctypes.c_ssize_t
        _DIRENT_READER.append(operation)
    return _DIRENT_READER[0]


# LLM: d_type未知时才做nofollow stat；不持有新FD，不跟随符号链接。
# 类用途: 为排序准备暴露目录项名称和目录判定。
@dataclass
class _DirectoryEntry:
    name: str
    kind: int
    descriptor: int

    def is_dir(self, *, follow_symlinks=False):
        if follow_symlinks or self.kind == 0:
            return stat.S_ISDIR(os.stat(self.name, dir_fd=self.descriptor, follow_symlinks=follow_symlinks).st_mode)
        return self.kind == 4


# LLM: 仅已知64位dirent64平台使用逐项内核续点；其它平台保留scandir的有界块重放协议。
# 函数用途: 打开真实惰性目录枚举器，不在预算门外做列表化。
def checkpoint_scandir(descriptor):
    if ctypes.sizeof(ctypes.c_void_p) == 8 and sys.platform in ('darwin', 'linux'):
        try:
            return _DirectoryStream(descriptor)
        except AttributeError:
            pass
    return os.scandir(descriptor)


_SCAN_STREAMS: OrderedDict = OrderedDict()
_SCAN_LOCK = RLock()


def _native_directory_supported():
    return os.name != 'nt' and bool(getattr(os, 'O_NOFOLLOW', 0) and getattr(os, 'O_DIRECTORY', 0))


def _usable_entry_name(name):
    return (type(name) is str and name not in {'', '.', '..'}
            and all(value not in name for value in ('/', '\\', '\x00')))


def directory_page(root: Path, parts: tuple, cursor: dict, limit: int, *,
                   require_dir_fd: bool = True, native_directory_supported=_native_directory_supported,
                   scandir=checkpoint_scandir, open_directory=open_directory_beneath,
                   portable_page=None) -> tuple[list[str], dict, bool]:
    """使用原生目录续点，或在有界的可移植枚举流上恢复进度。"""
    if portable_page is None:
        portable_page = _portable_page

    if limit <= 0:
        return [], cursor, False
    # 严格描述符打开不可用（含缺 dir_fd 的 POSIX）且调用方允许时，统一走可移植分页，续点格式不变。
    if not require_dir_fd and not (native_directory_supported() and nofollow_fs._supports_dir_fd()):
        from .nofollow_fs import (
            NoFollowPathError,
            _portable_directory,
            _validate_relative_parts,
        )

        _validate_relative_parts(parts, allow_empty=True)

        try:
            directory = _portable_directory(root, parts, create=False)
            info = directory.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return [], {}, True
        identity = [info.st_dev, info.st_ino]
        state = deepcopy(cursor) if cursor.get('directory_identity') == identity else {}
        key = (os.getpid(), str(root), parts, *identity)
        result = portable_page(key, os.scandir(directory), state, identity, limit)
        latest = _portable_directory(root, parts, create=False).lstat()
        if (latest.st_dev, latest.st_ino) != tuple(identity):
            with _SCAN_LOCK:
                cached = _SCAN_STREAMS.pop(key, None)
                if cached is not None:
                    cached[0].close()
            raise NoFollowPathError('directory changed during portable enumeration')
        return result
    try:
        descriptor = open_directory(root, parts, require_dir_fd=True)
    except (FileNotFoundError, NotADirectoryError):
        return [], {}, True
    try:
        info = os.fstat(descriptor)
        identity = [info.st_dev, info.st_ino]
        state = deepcopy(cursor) if cursor.get("directory_identity") == identity else {}
        offset = state.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError("invalid_directory_offset")
        os.lseek(descriptor, offset, os.SEEK_SET)
        names, scanned, complete = [], 0, False
        entries = scandir(descriptor)
        if not callable(getattr(entries, "checkpoint", None)):
            return portable_page((os.getpid(), str(root), parts, *identity), entries, state, identity, limit)
        # 续点要放入16KiB维护回执；每次原生块限制4KiB，跨进程不重放前缀。
        entries.buffer = ctypes.create_string_buffer(4096)
        with entries:
            if state.get("pending"):
                entries.restore(state["pending"])
            for _ in range(limit):
                try:
                    entry = next(entries)
                except StopIteration:
                    complete = True
                    break
                scanned += 1
                if _usable_entry_name(entry.name):
                    names.append(entry.name)
            saved = entries.checkpoint()
        return names, {"directory_identity": identity, "last_scanned": scanned, **saved}, complete
    finally:
        os.close(descriptor)


def _portable_page(key, opened, state, identity, limit, *, pressure_redue_seconds=300):
    """Keep admitted streams through a scan so replay can finish under pressure."""

    target = state.get("visited", 0)
    if type(target) is not int or target < 0:
        opened.close()
        raise ValueError("invalid_directory_replay")
    with _SCAN_LOCK:
        cached = _SCAN_STREAMS.pop(key, None)
        now = time.monotonic()
        if cached is None or cached[1] != target:
            if cached is not None:
                cached[0].close()
            if len(_SCAN_STREAMS) >= 32:
                oldest_key = next(iter(_SCAN_STREAMS))
                oldest = _SCAN_STREAMS[oldest_key]
                if now - oldest[3] < pressure_redue_seconds:
                    opened.close()
                    return [], {**state, "directory_identity": identity, "last_scanned": 0}, False
                _SCAN_STREAMS.pop(oldest_key)
                oldest[0].close()
            cached = [opened, target, target, now]
        else:
            opened.close()
        names, scanned, complete = [], 0, False
        try:
            for _ in range(limit):
                try:
                    entry = next(cached[0])
                except StopIteration:
                    complete = True
                    break
                scanned += 1
                if cached[2]:
                    cached[2] -= 1
                    continue
                cached[1] += 1
                if _usable_entry_name(entry.name):
                    names.append(entry.name)
        except BaseException:
            cached[0].close()
            raise
        if complete:
            cached[0].close()
        else:
            cached[3] = now
            _SCAN_STREAMS[key] = cached
        return names, {"directory_identity": identity, "offset": 0, "visited": cached[1],
                       "last_scanned": scanned}, complete
