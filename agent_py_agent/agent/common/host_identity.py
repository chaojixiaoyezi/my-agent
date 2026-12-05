"""从操作系统读取稳定宿主来源，原始标识只供调用方构造进程域摘要。"""

import ctypes
import os
import socket
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

MACHINE_ID_PATHS = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))


def current_hostname() -> str:
    try:
        return socket.gethostname()
    except OSError:
        return ""


# Gateway 可先于容量模块加载。旧预约须能用最早观察到的名字核对，后续改名只作为当前别名。
process_start_hostname = current_hostname()


def _refresh_child_hostname() -> None:
    global process_start_hostname
    process_start_hostname = current_hostname()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_refresh_child_hostname)


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


def macos_platform_uuid(wait_seconds: int) -> str:
    """直接查询 libc。零 timespec 表示无限等待，只允许有界探测。"""
    if wait_seconds <= 0:
        return ""
    try:
        gethostuuid = ctypes.CDLL(None).gethostuuid
    except (OSError, AttributeError):
        return ""
    gethostuuid.argtypes = [ctypes.c_char_p, ctypes.POINTER(_Timespec)]
    gethostuuid.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(16)
    if gethostuuid(buffer, ctypes.byref(_Timespec(wait_seconds, 0))) != 0:
        return ""
    return str(uuid.UUID(bytes=buffer.raw[:16])).upper()


def stable_host_source(platform: str = sys.platform, *, machine_id_paths: tuple[Path, ...] = MACHINE_ID_PATHS,
                       read_macos_uuid: Callable[[], str]) -> str:
    for path in machine_id_paths:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return read_macos_uuid() if platform == "darwin" else ""
