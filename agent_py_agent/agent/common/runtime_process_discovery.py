"""部署时的只读进程围栏。一次 ready 只是排空快照，不代替持续的启动准入或域门。

只检查受管启动器交接的精确实例。不枚举宿主。只有调用者独占、无敏感参数和环境的
直接子进程才可额外交接启动凭据；否则只接受已核实的启动见证和文件来源。
"""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from subprocess import Popen

from .process_identity import _darwin_info, linux_stat_birth
from .runtime_file_paths import darwin_paths, linux_paths, runtime_prefixes
from .runtime_launch_paths import Evidence, RuntimeLayout, consume_arguments

# 部署后等待旧运行时自然退出的最长秒数；未排空时保持旧布局。
STORAGE_FENCE_WAIT_SECONDS = 30
# 旧运行时未退出或清单不可核实时，既有维护通道再次检查的最小间隔。
STORAGE_FENCE_RECHECK_SECONDS = 60

logger = logging.getLogger(__name__)
_ACTIONS = {
    "unattributed": "共享解释器未能归属到版本；保持旧布局，待补齐启动见证后复查。",
    "ready": "当前未发现旧运行时；仍需核验各域的切换条件。",
    "old_runtime_alive": "仍有旧运行时；保持旧布局，等待自然退出后复查。",
    "identity_changed": "进程身份已变化；保持旧布局，稍后重新核验。",
    "visibility_unknown": "进程或发布标记不可读；保持旧布局，待可见后复查。",
    "inventory_gap": "运行时清单或启动来源不完整；保持旧布局，待补齐后复查。",
}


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
    targets: tuple[RuntimeProcess, ...] = ()
    foreign_python: tuple[tuple[int, int], ...] = ()
    unattributed: tuple[tuple[int, int], ...] = ()

    @property
    def foreign_pids(self) -> tuple[int, ...]:
        return tuple(pid for pid, _ in self.foreign_python)

    @property
    def foreign_count(self) -> int:
        return len(self.foreign_python)

    @property
    def next_action(self) -> str:
        note = " not an installed runtime; ignored" if self.foreign_python else ""
        return _ACTIONS[self.status] + note


def classify_runtime_process(
    layout: RuntimeLayout, stamp_ns: int, pid: int, start_ns: int, executable: Path,
    launch_paths: tuple[Path, ...] | None, *, arguments: Evidence | None = None,
    mapped: tuple[Path, ...] = (), opened: tuple[Path, ...] = (),
) -> RuntimeProcess:
    """可信路径和已脱敏的启动线索。任何旧路径优先，目标目录还要核发布戳。"""
    if type(pid) is not int or pid <= 0 or start_ns <= 0 or stamp_ns <= 0:
        raise ValueError("inventory_gap")
    resolved = layout.evidence(executable, "exec_path")
    if resolved.kind == "unrelated":
        return RuntimeProcess(pid, start_ns, None, "unrelated", "")
    match = (arguments or Evidence()).combine(resolved)
    for paths, reason in ((mapped, "mapped_file"), (opened, "open_fd"), (launch_paths or (), "inventory")):
        for path in paths:
            match = match.combine(layout.evidence(path, reason))
    if match.kind == "target" and start_ns < stamp_ns:
        return RuntimeProcess(pid, start_ns, match.folder, "old_runtime", "started_before_release")
    return RuntimeProcess(pid, start_ns, match.folder, match.kind, match.reason)


class _IdentityChanged(Exception):
    pass


class NativeInventory:
    """只收完整的 PID → process_birth 清单；缺省不读任何命令行。

    controlled_children 是可选的额外授权，仅适用于清空环境、参数无敏感值、不会换映像的
    直接子进程。调用者必须独占其生命周期（本次核验完成前不可回收），否则不得传入。
    """

    def __init__(self, managed: Mapping[int, str | int] | None = None, *,
                 controlled_children: Mapping[int, Popen] | None = None):
        if sys.platform not in {"darwin", "linux"}:
            raise ValueError("inventory_gap")
        self._managed = dict(managed or {})
        self._children = {}
        for pid, child in (controlled_children or {}).items():
            self._require_member(pid)
            if type(child) is not Popen or child.pid != pid or child.returncode is not None:
                raise ValueError("inventory_gap")
            self._children[pid] = weakref.ref(child)
        self.uid = os.geteuid()
        if sys.platform == "darwin":
            self._path = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidpath
            self._path.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            self._path.restype = ctypes.c_int
        else:
            self._proc = Path("/proc")
            self._ticks = os.sysconf("SC_CLK_TCK")
            self._epoch = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    def pids(self) -> Iterable[int]:
        return self._managed.keys()

    def _require_member(self, pid: int) -> None:
        if type(pid) is not int or not 0 < pid < 1 << 31 or not self._managed.get(pid):
            raise ValueError("inventory_gap")

    def start_ns(self, pid: int) -> int:
        self._require_member(pid)
        controlled = pid in self._children
        if controlled:
            child = self._children[pid]()
            if child is None or child.pid != pid or child.returncode is not None:
                raise _IdentityChanged
        if sys.platform == "darwin":
            info, error = _darwin_info(pid)
            if info is None or info.prefix[3] != pid or info.prefix[5] != self.uid or not info.start_sec:
                raise OSError(error, "visibility_unknown")
            if controlled and info.prefix[4] != os.getpid():
                raise _IdentityChanged
            if self._managed[pid] != f"{info.start_sec}:{info.start_usec:06d}":
                raise _IdentityChanged
            return info.start_sec * 1_000_000_000 + info.start_usec * 1_000
        path = self._proc / str(pid)
        if path.stat().st_uid != self.uid:
            raise PermissionError
        record = (path / "stat").read_text(errors="replace")
        ticks = linux_stat_birth(record)
        if not ticks or not record.startswith(f"{pid} ("):
            raise ValueError("inventory_gap")
        if type(self._managed[pid]) is not int or self._managed[pid] != ticks:
            raise _IdentityChanged
        if controlled and record.rsplit(")", 1)[1].split()[1] != str(os.getpid()):
            raise _IdentityChanged
        return self._epoch + ticks * 1_000_000_000 // self._ticks

    def executable(self, pid: int) -> Path:
        self._require_member(pid)
        if sys.platform == "darwin":
            buf = ctypes.create_string_buffer(4096)
            if not 0 < self._path(pid, buf, len(buf)) < len(buf):
                raise OSError("visibility_unknown")
            return Path(os.fsdecode(buf.value))
        path = os.readlink(self._proc / str(pid) / "exe")
        if path.endswith(" (deleted)"):
            raise ValueError("inventory_gap")
        return Path(path)

    def file_evidence(self, pid: int, layout: RuntimeLayout) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        self._require_member(pid)
        if sys.platform == "darwin":
            return (runtime_prefixes(darwin_paths(pid), layout),
                    runtime_prefixes(darwin_paths(pid, descriptors=True), layout))
        return runtime_prefixes(linux_paths(self._proc / str(pid)), layout), ()

    def _arguments(self, pid: int, start: int, layout: RuntimeLayout, executable: Path,
                   buffer: bytearray) -> Evidence:
        if pid not in self._children:
            return Evidence()
        if layout.evidence(executable, "exec_path").kind == "unrelated":
            raise ValueError("inventory_gap")
        darwin = sys.platform == "darwin"
        if darwin:
            sysctl = ctypes.CDLL(None).sysctl
            sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                               ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t]
            sysctl.restype = ctypes.c_int
        if not buffer:
            if darwin:
                # <sys/sysctl.h>: CTL_KERN / KERN_ARGMAX
                limit = ctypes.c_int()
                size = ctypes.c_size_t(ctypes.sizeof(limit))
                if (sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(limit), ctypes.byref(size), None, 0)
                        or size.value != ctypes.sizeof(limit)):
                    raise OSError("visibility_unknown")
                capacity = limit.value
            else:
                capacity = os.sysconf("SC_ARG_MAX")
            if not 0 < capacity <= 8 * 1024 * 1024:
                raise ValueError("inventory_gap")
            buffer.extend(bytes(capacity))

        def fill(data: bytearray) -> int:
            # 清单不等于参数读取权。临近读取再核对直接父子关系、出生和映像。
            if self.start_ns(pid) != start or self.executable(pid) != executable:
                raise _IdentityChanged
            if darwin:
                # CTL_KERN / KERN_PROCARGS2。内核也会写入环境区，绝不将整块转成 bytes。
                length = ctypes.c_size_t(len(data))
                if sysctl((ctypes.c_int * 3)(1, 49, pid), 3, ctypes.byref(ctypes.c_char.from_buffer(data)),
                          ctypes.byref(length), None, 0):
                    raise OSError("visibility_unknown")
                return length.value
            size = terminators = 0
            with (self._proc / str(pid) / "cmdline").open("rb", buffering=0) as stream:
                while size < len(data):
                    count = stream.readinto(memoryview(data)[size:size + 4096])
                    if not count:
                        return size
                    terminators += data.count(0, size, size + count)
                    size += count
                    if terminators >= 2:
                        return size
            raise ValueError("inventory_gap")

        try:
            return consume_arguments(layout, buffer, fill, darwin=darwin)
        finally:
            if self.start_ns(pid) != start or self.executable(pid) != executable:
                raise _IdentityChanged


def _inspect(layout, stamp_ns, source, pid, first, launch_paths, buffer):
    executable = source.executable(pid)
    arguments = Evidence()
    if isinstance(source, NativeInventory) and layout.evidence(executable, "exec_path").kind != "unrelated":
        arguments = source._arguments(pid, first, layout, executable, buffer)
    item = classify_runtime_process(layout, stamp_ns, pid, first, executable, None, arguments=arguments)
    if item.kind != "unattributed":
        return item
    # 共享解释器且启动位置未命名时才读额外线索，旧映射不能被新版启动见证遮盖。
    mapped, opened = source.file_evidence(pid, layout) if hasattr(source, "file_evidence") else ((), ())
    paths = launch_paths(pid, first) if launch_paths else None
    return classify_runtime_process(layout, stamp_ns, pid, first, executable, paths, mapped=mapped, opened=opened)


def discover_runtime_processes(
    layout: RuntimeLayout, *,
    launch_paths: Callable[[int, int], tuple[Path, ...] | None] | None = None,
    inventory_factory: Callable[[], NativeInventory] = NativeInventory,
) -> FenceResult:
    """两次读取出生标识夹住路径查询。任何缺口都不产生 ready，且不输出无关进程。"""
    old = []
    targets = []
    foreign = []
    unknown = []
    buffer = bytearray()
    status = "ready"
    try:
        stamp = layout.stamp()
        source = inventory_factory()
        seen = set()
        for pid in source.pids():
            if type(pid) is not int or pid in seen or pid <= 0:
                return FenceResult("inventory_gap", tuple(old))
            seen.add(pid)
            try:
                first = source.start_ns(pid)
                process = _inspect(layout, stamp[2], source, pid, first, launch_paths, buffer)
                if first != source.start_ns(pid):
                    status = "identity_changed"
                    continue
                if process.kind == "old_runtime":
                    old.append(process)
                elif process.kind == "target":
                    targets.append(process)
                elif process.kind == "foreign_python":
                    foreign.append((pid, first))
                elif process.kind == "unattributed":
                    unknown.append((pid, first))
            except _IdentityChanged:
                status = "identity_changed"
            except OSError:
                status = "visibility_unknown"
            except ValueError:
                status = "inventory_gap"
        if not seen or stamp != layout.stamp():
            status = "inventory_gap"
    except (OSError, AttributeError, ctypes.ArgumentError):
        status = "visibility_unknown"
    except (ValueError, OverflowError, TypeError):
        status = "inventory_gap"
    if status == "ready":
        status = "unattributed" if unknown else "old_runtime_alive" if old else "ready"
    return FenceResult(status, tuple(old), targets=tuple(targets), foreign_python=tuple(foreign),
                       unattributed=tuple(unknown))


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
    return replace(result, retry_at=clock() + STORAGE_FENCE_RECHECK_SECONDS)
