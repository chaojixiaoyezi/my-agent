"""已由调用者核对 UID 与出生身份的单个运行时。只认路径，不打开被映射的文件。"""

from __future__ import annotations

import ctypes
import errno
import os
import re
from collections.abc import Iterator
from pathlib import Path

from .process_identity import _darwin_proc_pidinfo


# Darwin SDK sys/proc_info.h，64 位 ABI。只解释遍历需要的地址、长度和路径。
class _VnodePath(ctypes.Structure):
    _fields_ = [("stat", ctypes.c_uint64 * 17), ("kind", ctypes.c_int32),
                ("reserved", ctypes.c_uint32 * 3), ("path", ctypes.c_char * 1024)]


class _Region(ctypes.Structure):
    _fields_ = [("reserved", ctypes.c_uint64 * 10), ("address", ctypes.c_uint64),
                ("length", ctypes.c_uint64), ("vnode", _VnodePath)]


class _Descriptor(ctypes.Structure):
    _fields_ = [("fd", ctypes.c_int32), ("kind", ctypes.c_uint32)]


class _OpenPath(ctypes.Structure):
    _fields_ = [("reserved", ctypes.c_uint64 * 3), ("vnode", _VnodePath)]


def _checked_path(vnode: _VnodePath) -> bytes:
    path = vnode.path
    if not path.startswith(b"/") or len(path) >= 1023:
        raise OSError("unverified vnode path")
    return path


def _region_paths(pid: int, query) -> Iterator[bytes]:
    # PROC_PIDREGIONPATHINFO。XNU 末尾返回 EINVAL；首条失败、短读或游标停滞不是空清单。
    cursor = 0
    size = ctypes.sizeof(_Region)
    for _ in range(65536):
        region = _Region()
        ctypes.set_errno(0)
        count = query(pid, 8, cursor, ctypes.byref(region), size)
        if count <= 0 and cursor and ctypes.get_errno() == errno.EINVAL:
            return
        if count != size:
            raise OSError("unverified region")
        if not region.length or region.address < cursor:
            raise ValueError("inventory_gap")
        cursor = region.address + region.length
        if cursor >= 1 << 64:
            raise ValueError("inventory_gap")
        if region.vnode.kind or region.vnode.path:
            yield _checked_path(region.vnode)
    raise ValueError("inventory_gap")


def _open_paths(pid: int, query, fd_query) -> Iterator[bytes]:
    # PROC_PIDLISTFDS。列表可能增长；满缓冲区必须重读，不能丢尾。只取 vnode 项。
    capacity = 64
    while capacity <= 65536:
        entries = (_Descriptor * capacity)()
        size = ctypes.sizeof(entries)
        ctypes.set_errno(0)
        count = query(pid, 1, 0, entries, size)
        if count < 0 or (count == 0 and ctypes.get_errno()):
            raise OSError("unverified descriptors")
        if count > size or count % ctypes.sizeof(_Descriptor):
            raise ValueError("inventory_gap")
        if count < size:
            break
        capacity *= 2
    else:
        raise ValueError("inventory_gap")
    for i in range(count // ctypes.sizeof(_Descriptor)):
        entry = entries[i]
        if entry.kind != 1:  # PROX_FDTYPE_VNODE
            continue
        info = _OpenPath()
        size = ctypes.sizeof(info)
        if entry.fd < 0 or fd_query(pid, entry.fd, 2, ctypes.byref(info), size) != size:
            raise OSError("unverified open vnode")
        yield _checked_path(info.vnode)


def darwin_paths(pid: int, *, descriptors: bool = False) -> Iterator[bytes]:
    query = _darwin_proc_pidinfo()
    if not descriptors:
        yield from _region_paths(pid, query)
        return
    fd_query = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidfdinfo
    fd_query.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
    fd_query.restype = ctypes.c_int
    yield from _open_paths(pid, query, fd_query)


# maps 的前五列仅用于判定记录完整；路径可能带空格，绝不把其它列当路径。
_MAP_ROW = re.compile(
    rb"[0-9a-f]+-[0-9a-f]+ +[r-][w-][x-][ps] +[0-9a-f]+ +[0-9a-f]+:[0-9a-f]+ +[0-9]+(?: ++(.*))?\n"
)


def linux_paths(entry: Path) -> Iterator[bytes]:
    seen = False
    with (entry / "maps").open("rb") as maps:
        for _ in range(65536):
            line = maps.readline(16384)
            if not line:
                if seen:
                    return
                break
            row = _MAP_ROW.fullmatch(line)
            if row is None:
                break
            seen = True
            path = row[1]
            if not path or path.startswith(b"[") and path.endswith(b"]"):
                continue
            if not path.startswith(b"/") or b"\0" in path:
                break
            yield path
    raise ValueError("inventory_gap")


def runtime_prefixes(paths: Iterator[bytes], layout) -> tuple[Path, ...]:
    """流式抛弃无关路径；调用方仅接收去重的发布目录，不保留文件名。"""
    roots = tuple(os.fsencode(root) + b"/" for root in (layout.local_root, layout.releases) if root is not None)
    matches = {}
    for path in paths:
        if not path.startswith(roots):
            continue
        prefix = layout.prefix(Path(os.fsdecode(path)))
        if prefix is not None:
            if path.endswith(b" (deleted)") and prefix == layout.target:
                raise ValueError("inventory_gap")
            matches[prefix] = None
    return tuple(matches)
