"""管理员 IM 绑定的只读发布；授权始终来自原 no-follow 配置读取。"""
from __future__ import annotations

import os
import select
import stat
import sys
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import uuid4

from .admin_channel_identity import (
    AdminChannelIdentitySnapshot,
    AdminIdentityStoreError,
    admin_channel_identities_path,
    read_admin_channel_identity_snapshot,
)


def _darwin_local_volume(fd):
    # Darwin 的 fstatvfs 只投影 POSIX flags；用 sys/attr.h 的 ATTR_VOL_MOUNTFLAGS 识别本地挂载。
    import ctypes
    import struct

    flags = ctypes.create_string_buffer(8)
    attrs = struct.pack("=HHIIIII", 5, 0, 0, 0x80004000, 0, 0, 0)
    if ctypes.CDLL(None).fgetattrlist(fd, attrs, flags, len(flags), 0) != 0:
        return False
    size, mount_flags = struct.unpack("=II", flags.raw)
    return size == len(flags) and bool(mount_flags & 0x1000)  # MNT_LOCAL


class _BindingVnodes:
    """先登记实际 inode、再核路径；一次变更使整组见证永久失效，不能用同字节恢复旧票。"""

    def __init__(self, path):
        self._resources = ExitStack()
        self._invalid = False
        try:
            self._queue = select.kqueue()
            self._resources.callback(self._queue.close)
            links = select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE | select.KQ_NOTE_ATTRIB
            contents = links | select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_LINK
            parent = None
            previous_device = None
            for part in (*reversed(path.parents), path):
                flags = os.O_EVTONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                if part != path:
                    flags |= os.O_DIRECTORY
                try:
                    fd = os.open(part, flags)
                except FileNotFoundError:
                    # 缺失也属于授权结果；看住最近的现存父目录，并核实打开与订阅之间没有创建目标。
                    self._subscribe(parent, contents)
                    if os.path.lexists(part):
                        self._invalid = True
                    break
                self._resources.callback(os.close, fd)
                st = os.fstat(fd)
                if st.st_dev != previous_device and not _darwin_local_volume(fd):
                    raise OSError("binding_volume_not_observable")
                previous_device = st.st_dev
                if part == path and not stat.S_ISREG(st.st_mode):
                    raise OSError("binding_source_not_regular")
                self._subscribe(fd, contents if part in (path.parent, path) else links)
                if not os.path.samestat(st, os.stat(part, follow_symlinks=False)):
                    self._invalid = True
                    break
                parent = fd
        except BaseException:
            self.close()
            raise

    def _subscribe(self, fd, flags):
        change = select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=flags)
        self._queue.control([change], 0, 0)

    def dirty(self):
        if self._invalid:
            return True
        try:
            # 只观察 kqueue FD 的就绪位。消费 kevent 会让另一位并行读者漏掉同一次撤权。
            poller = select.poll()
            poller.register(self._queue.fileno(), select.POLLIN)
            return bool(poller.poll(0))
        except (OSError, ValueError):
            return True

    def close(self):
        self._resources.close()


class AdminBindingPublication:
    """本 Gateway 共享一份绑定见证；冷刷新只在后台，热核验只查内核事件队列。"""

    def __init__(self, home_root: str | Path):
        self._root = Path(home_root).absolute()
        self._lock = Lock()
        self._refresh_lock = Lock()
        self._closed = False
        self._frame = None
        self._can_observe = sys.platform == "darwin" and hasattr(select, "kqueue")
        self._observable = self._can_observe

    @property
    def supports_hot_reads(self) -> bool:
        # 仅选择后台核验方式；此标记本身不授予读取任何页的许可。
        return self._observable and not self._closed

    def current(self) -> AdminChannelIdentitySnapshot | None:
        frame = self._frame
        if frame is None or self._lock.locked() or frame[0].dirty():
            return None
        # 后台先摘整帧才关 fd；即使系统复用了旧 fd，也不能据此交付上一代。
        return frame[1] if frame is self._frame and not self._lock.locked() else None

    def _read(self):
        try:
            return read_admin_channel_identity_snapshot(self._root)
        except (AdminIdentityStoreError, OSError, ValueError):
            return None

    def refresh(self) -> AdminChannelIdentitySnapshot | None:
        with self._refresh_lock:
            current = self.current()
            if current is not None:
                return current
            with self._lock:
                if self._closed:
                    return None
                stale, self._frame = self._frame, None
            if stale is not None:
                stale[0].close()
            candidate = None
            if self._can_observe:
                try:
                    candidate = _BindingVnodes(admin_channel_identities_path(self._root))
                except (OSError, ValueError, AttributeError):
                    with self._lock:
                        self._observable = False
            try:
                snapshot = self._read()
                if candidate is not None and snapshot is not None:
                    # 回滚到相同文件字节也是新的一代；不同 Gateway 实例也不能重用上任的私页。
                    snapshot = replace(snapshot, version=f"{uuid4().hex}:{snapshot.version}")
                with self._lock:
                    if self._closed:
                        return None
                    if candidate is None or snapshot is None:
                        return snapshot
                    if candidate.dirty():
                        return None
                    self._observable = True
                    self._frame = (candidate, snapshot)
                    candidate = None
                    return snapshot
            finally:
                if candidate is not None:
                    candidate.close()

    def delivery_check(self, expected_version: str) -> AdminChannelIdentitySnapshot | None:
        """仅在已停泊请求的最终后台授权步骤使用，结果不发布给其它请求。"""
        if self._closed:
            return None
        if self.supports_hot_reads:
            snapshot = self.current()
        else:
            # 原 socket 的这一次发送决策独自重读，不等其它票据的预热，也不把许可放进共享缓存。
            snapshot = self._read()
            if self._closed or self.supports_hot_reads:
                return None
        return snapshot if snapshot is not None and snapshot.version == expected_version else None

    def close(self):
        with self._lock:
            self._closed = True
            frame, self._frame = self._frame, None
        if frame is not None:
            frame[0].close()
