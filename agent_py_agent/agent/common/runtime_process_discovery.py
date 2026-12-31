"""部署时的只读进程围栏。一次 ready 只是排空快照，不代替持续的启动准入或域门。

同 UID 盘点只比对出生身份与已发布的脱敏归属，不据此读取进程路径、文件或命令行。
显式交接的私有清单仍可查文件来源，只有调用者独占的无敏感值直接子进程才能额外查启动位置。
HostInventory（R11）盘点整个同 UID 宿主：受管解释器才读启动参数，解析到参数末尾即清零，
不读环境、不保留或记录参数值；扫描中途退出的进程跳过。
"""

from __future__ import annotations

import ctypes
import errno
import logging
import os
import re
import stat
import sys
import time
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from subprocess import Popen
from typing import NamedTuple

from .process_identity import _darwin_info, _darwin_members, linux_stat_birth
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


class _LinuxClock(NamedTuple):
    epoch_ns: int
    sampled_boot_ns: int


def _linux_clock() -> _LinuxClock:
    wall = time.time_ns()
    boot = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    return _LinuxClock(wall - boot, boot)


try:
    _LINUX_ANCHOR = _linux_clock() if sys.platform == "linux" else None
except (AttributeError, OSError, OverflowError, ValueError):
    # 导入不依赖时钟可用；真正盘点时仍须读到新样本，否则按原路径拒绝。
    _LINUX_ANCHOR = None


def _linux_projection() -> tuple[_LinuxClock, int]:
    global _LINUX_ANCHOR
    kept = _LINUX_ANCHOR
    fresh = _linux_clock()
    if kept is not _LINUX_ANCHOR:
        raise ValueError("inventory_gap")
    # 两次读钟不原子，微小差异不改变出生身份。整秒起切换基准，不给身份比较加容差。
    if kept is None or abs(fresh.epoch_ns - kept.epoch_ns) >= 1_000_000_000:
        _LINUX_ANCHOR = kept = fresh
    # 判版用两种投影中较早的出生时间；等价于只把判版门槛往后移，不动身份。
    return kept, max(0, kept.epoch_ns - fresh.epoch_ns)


@dataclass(frozen=True)
class RuntimeProcess:
    pid: int
    start_ns: int
    runtime_path: Path | None
    kind: str
    reason: str
    # 校准值只随内存快照比较，跳钟后即使墙钟数值重合也不把两次观测视为同代。
    _clock: _LinuxClock = field(default=_LinuxClock(0, 0), repr=False, kw_only=True)


@dataclass(frozen=True, repr=False)
class PublishedImage:
    """可信提供方对本次布局发布的 process_birth 和 layout.evidence(..., "exec_path")。"""

    birth: str | int
    image: Evidence

    def checked(self, layout: RuntimeLayout) -> Evidence:
        # 只认已归一的映像标签，不接收任意路径、参数推断或自报的豁免理由。
        item = self.image
        if type(item) is not Evidence:
            raise ValueError("inventory_gap")
        if item.kind in {"unattributed", "unrelated"} and item.folder is None and item.reason == "":
            return item
        if item.reason == "exec_path":
            if item.kind == "target" and item.folder == Path(layout.target.name):
                return item
            if item.kind == "old_runtime" and (
                item.folder is None or any(item.folder == Path(p.name) for p in layout.known)
            ):
                return item
        raise ValueError("inventory_gap")


@dataclass(frozen=True)
class FenceResult:
    status: str
    old: tuple[RuntimeProcess, ...] = ()
    retry_at: float | None = None
    targets: tuple[RuntimeProcess, ...] = ()
    foreign_python: tuple[tuple[int, int], ...] = ()
    unattributed: tuple[tuple[int, int], ...] = ()
    # 没能认清的进程号。只告诉管理员是谁在挡，不参与放行判断。
    unclear: tuple[int, ...] = ()

    @property
    def waiting_for(self) -> tuple[int, ...]:
        return (*self.unclear, *(pid for pid, _ in self.unattributed), *(item.pid for item in self.old))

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
    resolved = layout.evidence(executable, "exec_path")
    return _classify_image(layout, stamp_ns, pid, start_ns, resolved, launch_paths,
                           arguments=arguments, mapped=mapped, opened=opened)


def _classify_image(
    layout: RuntimeLayout, stamp_ns: int, pid: int, start_ns: int, resolved: Evidence,
    launch_paths: tuple[Path, ...] | None, *, arguments: Evidence | None = None,
    mapped: tuple[Path, ...] = (), opened: tuple[Path, ...] = (),
) -> RuntimeProcess:
    if type(pid) is not int or pid <= 0 or start_ns <= 0 or stamp_ns <= 0:
        raise ValueError("inventory_gap")
    if resolved.kind == "unrelated":
        return RuntimeProcess(pid, start_ns, None, "unrelated", "")
    match = (arguments or Evidence()).combine(resolved)
    if (resolved.kind == "target" and resolved.reason == "exec_path"
            and match.kind == "target" and match.reason == "argv_path"
            and match.folder == resolved.folder):
        match = resolved
    for paths, reason in ((mapped, "mapped_file"), (opened, "open_fd"), (launch_paths or (), "inventory")):
        for path in paths:
            match = match.combine(layout.evidence(path, reason))
    if match.kind == "target" and start_ns < stamp_ns:
        return RuntimeProcess(pid, start_ns, match.folder, "old_runtime", "started_before_release")
    return RuntimeProcess(pid, start_ns, match.folder, match.kind, match.reason)


class _IdentityChanged(Exception):
    pass


class _Gone(Exception):
    """宿主盘点中进程已退出：它不再是运行时，跳过而不是让整次扫描不可见。"""


class _NotRuntime(Exception):
    """可执行路径不可读、但内核进程名明显不是 Python 或 my-agent：不是运行时，跳过。"""


# 运行时进程的内核短名均为解释器名（实测 python3.14t）；不可读路径时只有像解释器或 my-agent 才继续阻断。
_RUNTIME_PROCESS_NAME = re.compile(r"(?i)python[0-9.]*[td]?|my-agent.*")


def _python_entry(argv: list[bytes]) -> tuple[bytes, bytes]:
    """解释器这一行的入口，返回（脚本，模块）。命令串、交互方式和标准输入没有可核对的入口。"""
    args = iter(argv[1:])
    for arg in args:
        if arg == b"--":
            return next(args, b""), b""
        if not arg.startswith(b"-"):
            return arg, b""
        if arg == b"--check-hash-based-pycs" or re.fullmatch(rb"-[^cmWX-]*[WX]", arg):
            next(args, None)
        elif module := re.match(rb"-[^cmWX-]*m(.*)", arg, re.DOTALL):
            return b"", module[1] or next(args, b"")
        elif arg == b"-" or re.match(rb"-[^cmWX-]*c", arg):
            break
    return b"", b""


class _BirthInventory:
    """盘点对象来自系统，不来自发布表。此层没有读取映像、参数和映射文件的接口。"""

    _proc = Path("/proc")
    _clock: _LinuxClock | None = None

    def __init__(self, managed: Mapping[int, str | int]):
        if sys.platform not in {"darwin", "linux"}:
            raise ValueError("inventory_gap")
        self._managed = dict(managed)
        self._children = {}
        self.uid = os.geteuid()
        if sys.platform == "linux":
            self._ticks = os.sysconf("SC_CLK_TCK")
            self._clock, self._stamp_delay_ns = _linux_projection()
            self._epoch = self._clock.epoch_ns

    def pids(self) -> Iterable[int]:
        if sys.platform == "darwin":
            # sys/proc_info.h: PROC_UID_ONLY。满缓冲区、短读等不完整的结果不能用于放行。
            members, complete = _darwin_members(4, self.uid)
            if not complete:
                raise OSError("visibility_unknown")
            return members
        members = []
        with os.scandir(self._proc) as entries:
            for entry in entries:
                name = entry.name
                if not name.isascii() or not name.isdigit():
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except (FileNotFoundError, ProcessLookupError):
                    if name.startswith("0"):
                        raise
                    continue
                if name.startswith("0") or not stat.S_ISDIR(info.st_mode):
                    raise ValueError("inventory_gap")
                if info.st_uid == self.uid:
                    members.append(int(name))
        return members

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
            if (info is None or info.prefix[3] != pid or info.prefix[5] != self.uid
                    or not info.start_sec or info.start_usec >= 1_000_000):
                raise OSError(error, "visibility_unknown")
            if controlled and info.prefix[4] != os.getpid():
                raise _IdentityChanged
            if self._managed[pid] != f"{info.start_sec}:{info.start_usec:06d}":
                raise _IdentityChanged
            return info.start_sec * 1_000_000_000 + info.start_usec * 1_000
        path = self._proc / str(pid)
        info = path.stat(follow_symlinks=False)
        if info.st_uid != self.uid or not stat.S_ISDIR(info.st_mode):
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


class NativeInventory(_BirthInventory):
    """仅供显式交接的私有进程。受信启动方持有精确的 PID → process_birth 清单。

    controlled_children 是可选的额外授权，仅适用于清空环境、参数无敏感值、不会换映像的
    直接子进程。调用者必须独占其生命周期（本次核验完成前不可回收），否则不得传入。
    """

    def __init__(self, managed: Mapping[int, str | int] | None = None, *,
                 controlled_children: Mapping[int, Popen] | None = None):
        super().__init__(managed or {})
        for pid, child in (controlled_children or {}).items():
            self._require_member(pid)
            if type(child) is not Popen or child.pid != pid or child.returncode is not None:
                raise ValueError("inventory_gap")
            self._children[pid] = weakref.ref(child)
        if sys.platform == "darwin":
            self._path = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True).proc_pidpath
            self._path.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            self._path.restype = ctypes.c_int

    def pids(self) -> Iterable[int]:
        return self._managed.keys()

    def executable(self, pid: int) -> Path:
        self._require_member(pid)
        if sys.platform == "darwin":
            buf = ctypes.create_string_buffer(4096)
            if not 0 < self._path(pid, buf, len(buf)) < len(buf):
                raise OSError("visibility_unknown")
            return Path(os.fsdecode(buf.value))
        # 系统升级换掉程序文件后，还没重启的进程带着这个后缀。按原来的位置归属：安装目录以外的与我们无关，旧版目录里的仍是旧版。
        return Path(os.readlink(self._proc / str(pid) / "exe").removesuffix(" (deleted)"))

    def file_evidence(self, pid: int, layout: RuntimeLayout) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        self._require_member(pid)
        if sys.platform == "darwin":
            return (runtime_prefixes(darwin_paths(pid), layout),
                    runtime_prefixes(darwin_paths(pid, descriptors=True), layout))
        return runtime_prefixes(linux_paths(self._proc / str(pid)), layout), ()

    def _may_read_arguments(self, pid: int) -> bool:
        return pid in self._children

    def _arguments(self, pid: int, start: int, layout: RuntimeLayout, executable: Path,
                   buffer: bytearray) -> Evidence:
        if not self._may_read_arguments(pid):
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


class HostInventory(NativeInventory):
    """R11：不依赖启动方名单，盘点整个同 UID 宿主。

    每个 PID 先读出生、再读解析后的可执行文件；不是受管解释器即 unrelated，不再读取。
    受管解释器才读启动参数（KERN_PROCARGS2 解析到参数末尾并清零；Linux 只读 cmdline），
    从不读环境，结果、日志和异常只含 PID、出生、分类、原因和版本目录名。
    Linux 上另看一眼入口：只借用本安装 Python 的外部程序不算我们的进程，更新也不停它。
    共享主机上的测试必须用 pids 只传自己的子进程。
    """

    def __init__(self):
        super().__init__({})

    def pids(self) -> Iterable[int]:
        return _BirthInventory.pids(self)

    def _require_member(self, pid: int) -> None:
        if type(pid) is not int or not 0 < pid < 1 << 31:
            raise ValueError("inventory_gap")

    def _may_read_arguments(self, pid: int) -> bool:
        return True

    def start_ns(self, pid: int) -> int:
        self._require_member(pid)
        if sys.platform == "darwin":
            info, error = _darwin_info(pid)
            if info is None and error == errno.ESRCH:
                raise _Gone
            if (info is None or info.prefix[3] != pid or info.prefix[5] != self.uid
                    or not info.start_sec or info.start_usec >= 1_000_000):
                raise OSError(error, "visibility_unknown")
            return info.start_sec * 1_000_000_000 + info.start_usec * 1_000
        path = self._proc / str(pid)
        try:
            info = path.stat(follow_symlinks=False)
            record = (path / "stat").read_text(errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            raise _Gone from None
        if info.st_uid != self.uid or not stat.S_ISDIR(info.st_mode):
            raise PermissionError
        ticks = linux_stat_birth(record)
        if not ticks or not record.startswith(f"{pid} ("):
            raise ValueError("inventory_gap")
        # comm 可含右括号；组长退出时其他线程可能仍在运行。
        tail = record.rsplit(")", 1)[1]
        if tail.startswith((" Z ", " X ")):
            # 出生值已核到第 22 字段。只认位置明确且第 20 字段 num_threads 为 0/1 的记录。
            fields = tail.split()
            if fields[17] in ("0", "1") and tail.startswith(" " + " ".join(fields[:20])):
                raise _Gone
        return self._epoch + ticks * 1_000_000_000 // self._ticks

    def _gone_or_raise(self, pid: int) -> None:
        # 读失败时先确认进程是否已退出；已退出抛 _Gone，否则由调用者重抛原错误。
        self.start_ns(pid)

    def _process_names(self, pid: int) -> tuple[str, ...] | None:
        # 只取内核记录的短进程名，不读命令行；取不到时返回 None，由调用者继续阻断。
        if sys.platform == "darwin":
            info, _ = _darwin_info(pid)
            if info is None:
                return None
            return tuple(bytes(raw).split(b"\0", 1)[0].decode("utf-8", "replace") for raw in (info.comm, info.name))
        try:
            return ((self._proc / str(pid) / "comm").read_text(errors="replace").strip(),)
        except OSError:
            return None

    # LLM: 只认得准的：整行参数不提我们的包，也不指向安装目录和数据目录里的文件，入口是外面的脚本或别的模块。
    #   没有可核对的入口（多进程工人的 -c）看上级是不是这样的外部程序。其余一律照旧算我们的，继续拦住。
    #   与安装器 _belongs_to_installation 同一方向；参数只在这里比较，不进结果、日志和异常。
    # 函数用途: 这个进程是不是只借用本安装自带 Python 的外部程序，例如宿主上的另一个服务。
    def borrowed(self, pid: int, layout: RuntimeLayout) -> bool:
        if sys.platform != "linux" or pid == os.getpid():
            return False
        owned = layout.local_root, (layout.local_root / "data").resolve()
        process = pid
        while process > 1:
            entry = self._proc / str(process)
            try:
                argv = (entry / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                parent = int((entry / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()[1])
                files = [path.resolve() if path.is_file() else None
                         for path in (entry / "cwd" / os.fsdecode(arg) for arg in argv)]
                if any(b"agent_py_agent" in arg for arg in argv[1:]) or any(
                        file.is_relative_to(root) for file in files[1:] if file for root in owned):
                    return False
                script, module = _python_entry(argv)
                if module or script and files[argv.index(script, 1)]:
                    return True
                if layout.evidence(self.executable(parent), "exec_path").kind == "unrelated":
                    return False
            except (OSError, ValueError, IndexError, _Gone, _NotRuntime):  # keep: 看不清就不放行，仍按我们的进程处理
                return False
            process = parent
        return False

    def executable(self, pid: int) -> Path:
        try:
            return super().executable(pid)
        except (OSError, ValueError):
            self._gone_or_raise(pid)
            names = self._process_names(pid)
            if names and any(names) and not any(_RUNTIME_PROCESS_NAME.fullmatch(name) for name in names if name):
                raise _NotRuntime from None
            raise

    def file_evidence(self, pid: int, layout: RuntimeLayout) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        try:
            return super().file_evidence(pid, layout)
        except OSError:
            self._gone_or_raise(pid)
            raise

    def _arguments(self, pid: int, start: int, layout: RuntimeLayout, executable: Path,
                   buffer: bytearray) -> Evidence:
        try:
            return super()._arguments(pid, start, layout, executable, buffer)
        except OSError:
            self._gone_or_raise(pid)
            raise


def _inspect(layout, stamp_ns, source, pid, first, launch_paths, buffer):
    executable = source.executable(pid)
    arguments = Evidence()
    if (isinstance(source, HostInventory) and layout.evidence(executable, "exec_path").kind != "unrelated"
            and source.borrowed(pid, layout)):
        return RuntimeProcess(pid, first, None, "foreign_python", "")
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
    published_images: Mapping[int, PublishedImage] | None = None,
    pids: set[int] | frozenset[int] | None = None,
    inventory_factory: Callable[[], NativeInventory] | None = None,
) -> FenceResult:
    """已发布的映像表默认核对整个同 UID 清单，缺项阻断，不把登记项当成全集。

    pids 只收窄核验范围，不授权读取参数。显式私有工厂与公开表互斥；范围受限时
    ready 只对该范围有效。没交接任一来源时不查宿主，不能得出 ready。
    """
    old = []
    targets = []
    foreign = []
    unknown = []
    unclear = []
    buffer = bytearray()
    status = "ready"
    try:
        stamp = layout.stamp()
        images = None
        if inventory_factory is not None:
            if published_images is not None:
                raise ValueError("inventory_gap")
            source = inventory_factory()
        elif published_images:
            images = dict(published_images)
            if any(type(pid) is not int or not 0 < pid < 1 << 31 or type(item) is not PublishedImage
                   or type(item.birth) not in (str, int)
                   for pid, item in images.items()):
                raise ValueError("inventory_gap")
            source = _BirthInventory({pid: item.birth for pid, item in images.items()})
        else:
            raise ValueError("inventory_gap")
        release_ns = stamp[2]
        calibration = source._clock if isinstance(source, _BirthInventory) else None
        if calibration is not None:
            if release_ns <= 0:
                raise ValueError("inventory_gap")
            release_ns += source._stamp_delay_ns
        if pids is None:
            scope = source.pids()
        else:
            if type(pids) not in (set, frozenset):
                raise ValueError("inventory_gap")
            scope = frozenset(pids)
            if images is None and not scope.issubset(source.pids()):
                raise ValueError("inventory_gap")
        seen = set()
        for pid in scope:
            if type(pid) is not int or pid in seen or not 0 < pid < 1 << 31:
                return FenceResult("inventory_gap", tuple(old))
            seen.add(pid)
            try:
                first = source.start_ns(pid)
                if images is None:
                    process = _inspect(layout, release_ns, source, pid, first, launch_paths, buffer)
                else:
                    image = images[pid].checked(layout)
                    paths = launch_paths(pid, first) if image.kind == "unattributed" and launch_paths else None
                    process = _classify_image(layout, release_ns, pid, first, image, paths)
                if first != source.start_ns(pid):
                    status = "identity_changed"
                    continue
                if calibration is not None and process.kind in {"old_runtime", "target"}:
                    process = replace(process, _clock=calibration)
                if process.kind == "old_runtime":
                    old.append(process)
                elif process.kind == "target":
                    targets.append(process)
                elif process.kind == "foreign_python":
                    foreign.append((pid, first))
                elif process.kind == "unattributed":
                    unknown.append((pid, first))
            except (_Gone, _NotRuntime):
                continue
            except _IdentityChanged:
                status = "identity_changed"
                unclear.append(pid)
            except OSError:
                status = "visibility_unknown"
                unclear.append(pid)
            except ValueError:
                status = "inventory_gap"
                unclear.append(pid)
        # 全量清单连调用者都不可见时，可能处于残缺的 PID 视图。
        whole_host = pids is None and (images is not None or isinstance(source, HostInventory))
        if not seen or (whole_host and os.getpid() not in seen) or stamp != layout.stamp():
            status = "inventory_gap"
        elif calibration is not None and calibration is not _LINUX_ANCHOR:
            status = "identity_changed"
    except (OSError, AttributeError, ctypes.ArgumentError):
        status = "visibility_unknown"
    except (ValueError, OverflowError, TypeError, LookupError):
        status = "inventory_gap"
    if status == "ready":
        status = "unattributed" if unknown else "old_runtime_alive" if old else "ready"
    return FenceResult(status, tuple(old), targets=tuple(targets), foreign_python=tuple(foreign),
                       unattributed=tuple(unknown), unclear=tuple(unclear))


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
