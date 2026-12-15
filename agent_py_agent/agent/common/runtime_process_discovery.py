"""部署时的只读进程围栏。一次 ready 只是排空快照，不代替持续的启动准入或域门。

解释器可由多个 venv 共享。启动器只能提供已核对出生标识、剔除参数的启动路径；
不读别的进程的命令行或环境。缺少共享解释器的来源证明时不放行。
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import stat
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .process_identity import _darwin_info, _darwin_members, linux_stat_birth

# 部署后等待旧运行时自然退出的最长秒数；未排空时保持旧布局。
STORAGE_FENCE_WAIT_SECONDS = 30
# 旧运行时未退出或清单不可核实时，既有维护通道再次检查的最小间隔。
STORAGE_FENCE_RECHECK_SECONDS = 60

logger = logging.getLogger(__name__)
_ACTIONS = {
    "ready": "当前未发现旧运行时；仍需核验各域的切换条件。",
    "old_runtime_alive": "仍有旧运行时；保持旧布局，等待自然退出后复查。",
    "identity_changed": "进程身份已变化；保持旧布局，稍后重新核验。",
    "visibility_unknown": "进程或发布标记不可读；保持旧布局，待可见后复查。",
    "inventory_gap": "运行时清单或启动来源不完整；保持旧布局，待补齐后复查。",
}


@dataclass(frozen=True)
class RuntimeLayout:
    target: Path
    local_root: Path
    releases: Path | None = None

    def prefix(self, path: Path) -> Path | None:
        """按完整目录段匹配，不对解释器做 resolve，以免抹掉 venv 身份。"""
        if not path.is_absolute() or ".." in path.parts:
            raise ValueError("inventory_gap")
        for base, pattern in ((self.local_root, r"runtime-[A-Za-z0-9][A-Za-z0-9_.+-]*"),
                              (self.releases, r"[A-Za-z0-9][A-Za-z0-9_.+-]*")):
            if base is None or not path.is_relative_to(base):
                continue
            parts = path.relative_to(base).parts
            if not parts or (base == self.local_root and not parts[0].startswith("runtime-")):
                continue
            if not re.fullmatch(pattern, parts[0]):
                raise ValueError("inventory_gap")
            return base / parts[0]
        return None

    def stamp(self):
        if (not self.local_root.is_absolute() or self.releases is not None and not self.releases.is_absolute()
                or self.prefix(self.target) != self.target or self.target.resolve(strict=True) != self.target):
            raise ValueError("inventory_gap")
        info = (self.target / "my-agent-release.json").lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns <= 0:
            raise ValueError("inventory_gap")
        return info.st_dev, info.st_ino, info.st_mtime_ns


@dataclass(frozen=True)
class RuntimeProcess:
    pid: int
    start_ns: int
    runtime_path: Path | None
    kind: str
    reason: str


@dataclass(frozen=True)
class FenceResult:
    status: str
    old: tuple[RuntimeProcess, ...] = ()
    retry_at: float | None = None

    @property
    def next_action(self) -> str:
        return _ACTIONS[self.status]


def classify_runtime_process(
    layout: RuntimeLayout, stamp_ns: int, pid: int, start_ns: int, executable: Path,
    launch_paths: tuple[Path, ...] | None,
) -> RuntimeProcess:
    """launch_paths 只含受管启动器见证的解释器、脚本或模块绝对路径，绝非任意参数。"""
    if pid <= 0 or start_ns <= 0 or stamp_ns <= 0:
        raise ValueError("inventory_gap")
    target = False
    for path in (executable, *(launch_paths or ())):
        prefix = layout.prefix(path)
        if prefix is not None:
            if prefix != layout.target:
                return RuntimeProcess(pid, start_ns, prefix, "old_runtime", "path")
            target = True
    if target:
        if start_ns < stamp_ns:
            return RuntimeProcess(pid, start_ns, layout.target, "old_runtime", "started_before_release")
        return RuntimeProcess(pid, start_ns, layout.target, "target", "current_release")
    if not launch_paths and executable.name.lower().startswith(("python", "pypy", "my-agent")):
        raise ValueError("inventory_gap")
    return RuntimeProcess(pid, start_ns, None, "unrelated", "outside_runtime")


class NativeInventory:
    """只提供当前 UID 的 PID、内核出生标识和可执行路径，无子进程、无信号。"""

    def __init__(self):
        if sys.platform not in {"darwin", "linux"}:
            raise ValueError("inventory_gap")
        self.uid = os.geteuid()
        if sys.platform == "darwin":
            self._path = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidpath
            self._path.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            self._path.restype = ctypes.c_int
        else:
            self._ticks = os.sysconf("SC_CLK_TCK")
            self._epoch = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    def pids(self) -> Iterable[int]:
        if sys.platform == "darwin":
            # PROC_UID_ONLY；底层返回缓冲区满或截断时绝不把半份清单当空闲。
            members, complete = _darwin_members(4, self.uid)
            if not complete or os.getpid() not in members:
                raise ValueError("inventory_gap")
            return members
        with os.scandir("/proc") as entries:
            members = [int(entry.name) for entry in entries if entry.name.isdecimal()
                       and entry.stat(follow_symlinks=False).st_uid == self.uid]
        if os.getpid() not in members:
            raise ValueError("inventory_gap")
        return members

    def start_ns(self, pid: int) -> int:
        if sys.platform == "darwin":
            info, error = _darwin_info(pid)
            if info is None or info.prefix[5] != self.uid or not info.start_sec:
                raise OSError(error, "unverified process identity")
            return info.start_sec * 1_000_000_000 + info.start_usec * 1_000
        path = Path("/proc") / str(pid)
        if path.stat().st_uid != self.uid:
            raise PermissionError
        ticks = linux_stat_birth((path / "stat").read_text(errors="replace"))
        if ticks is None:
            raise ValueError("inventory_gap")
        return self._epoch + ticks * 1_000_000_000 // self._ticks

    def executable(self, pid: int) -> Path:
        if sys.platform == "darwin":
            buf = ctypes.create_string_buffer(4096)
            if not 0 < self._path(pid, buf, len(buf)) < len(buf):
                raise OSError("unverified executable")
            return Path(os.fsdecode(buf.value))
        return Path(os.readlink(f"/proc/{pid}/exe"))


def discover_runtime_processes(
    layout: RuntimeLayout, *,
    launch_paths: Callable[[int, int], tuple[Path, ...] | None] | None = None,
    inventory_factory: Callable[[], NativeInventory] = NativeInventory,
) -> FenceResult:
    """两次读取出生标识夹住路径查询。任何缺口都不产生 ready，且不输出无关进程。"""
    old = []
    status = "ready"
    try:
        stamp = layout.stamp()
        source = inventory_factory()
        seen = set()
        for pid in source.pids():
            if pid in seen or pid <= 0:
                return FenceResult("inventory_gap", tuple(old))
            seen.add(pid)
            try:
                first = source.start_ns(pid)
                executable = source.executable(pid)
                paths = launch_paths(pid, first) if launch_paths else None
                if first != source.start_ns(pid):
                    status = "identity_changed"
                    continue
                process = classify_runtime_process(layout, stamp[2], pid, first, executable, paths)
                if process.kind == "old_runtime":
                    old.append(process)
            except OSError:
                status = "visibility_unknown"
            except ValueError:
                status = "inventory_gap"
        if not seen or stamp != layout.stamp():
            status = "inventory_gap"
    except (OSError, AttributeError):
        status = "visibility_unknown"
    except (ValueError, OverflowError):
        status = "inventory_gap"
    return FenceResult("old_runtime_alive" if old and status == "ready" else status, tuple(old))


def wait_for_storage_fence(
    scan: Callable[[], FenceResult], *, timeout: float = STORAGE_FENCE_WAIT_SECONDS,
    previous: FenceResult | None = None, clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> FenceResult:
    """部署路径首次调用；既有维护通道传回上次结果，届时只检查一次。不启动后台任务。"""
    now = clock()
    if previous is not None and previous.retry_at is not None and now < previous.retry_at:
        return previous
    deadline = now if previous is not None else now + min(STORAGE_FENCE_WAIT_SECONDS, max(0, timeout))
    while True:
        result = scan()
        remaining = deadline - clock()
        if result.status != "old_runtime_alive" or remaining <= 0:
            break
        sleep(min(1.0, remaining))
    if result.status == "ready":
        return result
    known = {(item.pid, item.start_ns) for item in previous.old} if previous else set()
    for item in result.old:
        if (item.pid, item.start_ns) not in known:
            logger.warning("STORAGE_FENCE_OLD_RUNTIME_ALIVE pid=%d path=%s reason=%s",
                           item.pid, item.runtime_path, item.reason)
    return FenceResult(result.status, result.old, clock() + STORAGE_FENCE_RECHECK_SECONDS)
