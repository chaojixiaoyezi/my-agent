"""采样本代执行池的 CPU 和工作线程自报的锁等待，不读取别的 Python 线程帧。"""
from __future__ import annotations

import ctypes
import hashlib
import os
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from enum import IntEnum
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from ..common.process_identity import _darwin_proc_pidinfo


class _WorkerLocal(threading.local):
    slot: WorkerSlot | None = None


_local = _WorkerLocal()


class _ProcThreadInfo(ctypes.Structure):
    _fields_ = (("user", ctypes.c_uint64), ("system", ctypes.c_uint64),
                ("scheduling", ctypes.c_int32 * 8), ("name", ctypes.c_char * 64))


@lru_cache(maxsize=1)
def _windows_queries():
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_thread = kernel.OpenThread
    open_thread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_thread.restype = wintypes.HANDLE
    owner = kernel.GetProcessIdOfThread
    owner.argtypes = (wintypes.HANDLE,)
    owner.restype = wintypes.DWORD
    times = kernel.GetThreadTimes
    times.argtypes = (wintypes.HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4)
    times.restype = wintypes.BOOL
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    return wintypes.FILETIME, open_thread, owner, times, close


def _windows_cpu(tid):
    filetime, open_thread, owner, times, close = _windows_queries()
    handle = open_thread(0x0800, False, tid)  # THREAD_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        rows = [filetime() for _ in range(4)]
        if owner(handle) != os.getpid() or not times(handle, *(ctypes.byref(row) for row in rows)):
            return None
        return sum((row.dwHighDateTime << 32) | row.dwLowDateTime for row in rows[2:]) * 100
    finally:
        close(handle)


def thread_cpu_ns(tid: int) -> int | None:
    try:
        if sys.platform == "darwin":
            row = _ProcThreadInfo()
            size = ctypes.sizeof(row)
            count = _darwin_proc_pidinfo()(os.getpid(), 15, tid, ctypes.byref(row), size)
            return row.user + row.system if count == size else None
        if sys.platform == "linux":
            # comm 可含空格与 ')'；fields 从原字段 3 起。
            stat = Path(f"/proc/self/task/{tid}/stat").read_text().rsplit(")", 1)[1].split()
            return (int(stat[11]) + int(stat[12])) * 1_000_000_000 // os.sysconf("SC_CLK_TCK")
        if sys.platform == "win32":
            return _windows_cpu(tid)
    except (OSError, IndexError, ValueError, AttributeError, OverflowError):
        pass
    return None


class WaitSite(NamedTuple):
    kind: str
    level: str
    path: Path | None
    at: float
    site: tuple[str, str, int]


@dataclass(slots=True)
class WorkerSlot:
    native_id: int
    wait: WaitSite | None = None


def mark_wait(kind: str, level: IntEnum | str | None = None, path: Path | None = None, *,
              context_manager: bool = False) -> tuple[WorkerSlot, WaitSite | None] | None:
    """只允许当前工作线程在自己的槽里写，别的线程不取帧、不取 locals。"""
    slot = _local.slot
    if slot is None:
        return None
    # 仅存自己正文之外的静态代码标识与行号；不解析文件、不格式化源码、不保留帧。
    try:
        # contextmanager 的同步调用链为锁生成器 → contextlib.__enter__ → 原 with 所在函数。
        frame = sys._getframe(3 if context_manager else 1)
        site = (frame.f_globals.get("__name__", ""), frame.f_code.co_name, frame.f_lineno)
    except (AttributeError, RuntimeError, PermissionError, ValueError):
        site = ("", "", 0)
    previous = slot.wait
    category = level.name if isinstance(level, IntEnum) else level or "UNCATEGORISED"
    slot.wait = WaitSite(kind, category, path, time.monotonic(), site)
    return slot, previous


def restore_wait(token: tuple[WorkerSlot, WaitSite | None] | None) -> None:
    if token is not None:
        slot, previous = token
        slot.wait = previous


class ExecStallWatch:
    """每个 dispatcher 一份；注册名额上界就是派发池实际 cap，心跳是唯一读者。"""
    def __init__(self, *, cap: int, seconds: float, cpu_cores: float) -> None:
        self.cap = cap
        self.seconds = seconds
        self.cpu_cores = cpu_cores
        self._lock = threading.Lock()
        self._active: dict[threading.Thread, WorkerSlot] = {}
        self._epoch = 0
        self._alerted = False
        self._previous = None
        self._measurement: tuple[int, float, float, float] | None = None
        self._low_since: float | None = None

    @contextmanager
    def worker(self):
        if self.seconds == 0 or _local.slot is not None:
            yield
            return
        thread = threading.current_thread()
        slot = WorkerSlot(threading.get_native_id())
        with self._lock:
            registered = len(self._active) < self.cap
            if registered:
                self._active[thread] = slot
        if not registered:
            # 正式调用方仅包围本执行池的一个 body。外部误接不会增加槽位或改变业务结果。
            yield
            return
        _local.slot = slot
        try:
            yield
        finally:
            _local.slot = None
            with self._lock:
                if len(self._active) == self.cap:
                    self._epoch += 1
                    self._alerted = False
                self._active.pop(thread, None)

    def public_status(self) -> dict:
        """只投影本代满池样本的合计值；线程、路径和等待位置限私有诊断日志。"""
        with self._lock:
            busy, epoch, alerted = len(self._active), self._epoch, self._alerted
            sample = self._measurement
        current = sample if busy == self.cap and sample is not None and sample[0] == epoch else None
        return {"busy": busy, "cap": self.cap, "episode_reported": alerted,
                "cpu_cores": current[2] if current is not None else None,
                "low_cpu_seconds": current[3] if current is not None else None,
                "sample_age_seconds": max(0.0, time.monotonic() - current[1]) if current is not None else None}

    def sample(self, now: float | None = None, read_cpu=thread_cpu_ns) -> dict | None:
        now = time.monotonic() if now is None else now
        with self._lock:
            if self.seconds == 0 or self._alerted or len(self._active) != self.cap:
                return None
            epoch, members = self._epoch, tuple(self._active.values())
        counters = tuple(read_cpu(slot.native_id) for slot in members)
        previous, self._previous = self._previous, None
        if any(value is None or value < 0 for value in counters):
            self._low_since = None
            self._measurement = None
            return None
        self._previous = epoch, now, counters
        if previous is None or previous[0] != epoch:
            self._low_since = None
            return None
        elapsed = now - previous[1]
        deltas = tuple(end - start for end, start in zip(counters, previous[2], strict=True))
        if elapsed <= 0 or min(deltas) < 0:
            self._low_since = None
            self._measurement = None
            return None
        cores = sum(deltas) / (elapsed * 1_000_000_000)
        if cores >= self.cpu_cores:
            self._low_since = None
            self._measurement = (epoch, now, cores, 0.0)
            return None
        if self._low_since is None:
            self._low_since = previous[1]
        self._measurement = (epoch, now, cores, now - self._low_since)
        if now - self._low_since < self.seconds:
            return None
        with self._lock:
            if epoch != self._epoch or self._alerted:
                return None
            self._alerted = True
            rows = tuple((slot.native_id, slot.wait) for slot in members)
        waits = []
        for tid, site in rows:
            info = {"tid": tid, "kind": "body_active_wait_unattributed"}
            if site is not None:
                info.update(kind=site.kind, level=site.level, wait_seconds=max(0.0, now - site.at),
                            owner_code_site=site.site)
                if site.path is not None:
                    info["path_digest"] = hashlib.blake2s(os.fsencode(site.path), digest_size=8).hexdigest()
            waits.append(info)
        return {"event": "gw_exec_low_cpu_saturation", "busy": len(rows), "cap": self.cap, "cpu_cores": cores,
                "low_cpu_seconds": now - self._low_since, "threshold_seconds": self.seconds,
                "threshold_cpu_cores": self.cpu_cores, "workers": waits}
