from __future__ import annotations

# LLM: S5-9 / S5-7 共用的内存余量信号：本 Gateway 还能再用多少内存。可用内存取 OS 自己的口径：
#   Linux 取 /proc/meminfo 的 MemAvailable，并与 cgroup v2 每个有限上限层级的 memory.max −（memory.current −
#   inactive_file）取较小者（工作集口径，非活跃文件页可回收）；macOS 按活动监视器口径，hw.memsize 减
#   “App 内存 + 联动 + 压缩”，一次 host_statistics64。本进程足迹只作展示与校准参考：macOS 取 phys_footprint
#   （活动监视器的“内存”列；RSS 会把 3.14t/mimalloc 已 MADV_FREE 的页算进去），Linux 取常驻减共享页。
#   不起子进程；全进程共用一份样本，最多每 MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS 读一次，从不按请求读。
#   读不到或平台不支持时闸门打开（今天的行为），/status 写明原因。准入闸只在 Gateway 进程启动时武装，
#   未武装的进程（CLI、单测）恒开。
# 模块用途: 内存余量采样与新工作内存准入闸（滞回 + 渐进放行），供派发准入与 /status 读取。
import os
import sys
import threading
import time
from collections.abc import Callable

# 两次内存余量采样之间的最短间隔（秒）：全进程共用一份样本，派发扫描与 /status 都不会读得更频繁。
MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS = 1.0
# 暂停新工作准入的余量水位占有效内存的百分比：可用内存低于它时，新开始的工作留在待领队列。
MEMORY_HEADROOM_HOLD_PERCENT = 5.0
# 暂停水位的下限（字节）：小内存宿主上至少保留这么多。
MEMORY_HEADROOM_HOLD_MIN_BYTES = 256 * 1024 * 1024
# 滞回带占有效内存的百分比：可用内存回到“暂停水位 + 带宽”以上才开始放行，防止在水位附近来回翻转。
MEMORY_HEADROOM_HYSTERESIS_PERCENT = 3.0
# 滞回带的下限（字节）。
MEMORY_HEADROOM_HYSTERESIS_MIN_BYTES = 128 * 1024 * 1024
# 暂停水位占有效内存的最大百分比（B5B）：小内存宿主上两个下限不能把暂停水位抬到这一比例以上，否则闸门停下后可能永远放不开。
MEMORY_HEADROOM_HOLD_MAX_PERCENT = 25.0
# 放行水位占有效内存的最大百分比（B5B）：放行水位在小内存宿主上仍须可达，且始终高于暂停水位。
MEMORY_HEADROOM_RELEASE_MAX_PERCENT = 37.5
# 已判定的 held / ramp 遇到采样短暂失败时保持原状态的最长秒数（B5B），从最后一份有效样本算起；超过后照旧按未知打开。
MEMORY_HEADROOM_STALE_HOLD_SECONDS = 3.0
# 恢复后第一个采样周期最多放行的新工作数；之后余量充足的每个周期翻倍，不低于全局在途上限后完全打开。
MEMORY_HEADROOM_RAMP_INITIAL_COUNT = 4
# 读 /proc 与 cgroup 小文件的字节上限（memory.stat 约 1.5 KiB）。
MEMORY_SAMPLE_FILE_MAX_BYTES = 16384

# 被内存闸拦下的新工作写进 admission_wait_reason 的原因码：余量低于暂停水位 / 恢复期本周期额度已用完。
MEMORY_HOLD_REASON = "memory_headroom"
MEMORY_RAMP_REASON = "memory_headroom_ramp"

_DARWIN_LOCK = threading.Lock()
_DARWIN: tuple | None = None
_GATE_LOCK = threading.Lock()
_GATE: MemoryAdmissionGate | None = None


def _unavailable(error: str) -> dict:
    return {
        "available_bytes": None,
        "total_bytes": None,
        "footprint_bytes": None,
        "swapouts": None,
        "source": "",
        "error": error,
    }


def _read_small(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read(MEMORY_SAMPLE_FILE_MAX_BYTES)
    except (OSError, ValueError):
        return None


def _parse_int(text: str | None) -> int | None:
    value = (text or "").strip()
    return int(value) if value.isdigit() else None


def _field_values(text: str, *, scale: int = 1) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            values[parts[0]] = int(parts[1]) * scale
    return values


# LLM: 与容量画像同一口径：只认 cgroup v2 的 “0::” 行，叶在前、根在后；不在 v2 下返回空表（只看宿主）。
# 函数用途: 返回本进程所在 cgroup v2 目录链。
def _cgroup_chain(read: Callable[[str], str | None]) -> list[str]:
    text = read("/proc/self/cgroup") or ""
    relative = next((line.split("::", 1)[1] for line in text.splitlines() if line.startswith("0::")), None)
    if relative is None:
        return []
    parts = [part for part in relative.strip().split("/") if part]
    return ["/".join(["/sys/fs/cgroup", *parts[:depth]]) for depth in range(len(parts), -1, -1)]


# LLM: 读不到 MemAvailable（极老内核或受限容器）时整份样本记不可用，闸门按未知打开；没有有限上限的层级跳过。
#   B5B：有有限上限（memory.max）却读不到用量（memory.current）的层级，容器真实余量未知，整份样本记不可用并写明原因，
#   不再只用宿主余量冒充健康（已判定的 held / ramp 由闸门按有界时效保持）。
# 函数用途: 由 /proc 与 cgroup v2 文件算出 Linux 的可用内存、有效总量与本进程足迹。
def _linux_sample(read: Callable[[str], str | None]) -> dict:
    meminfo = _field_values(read("/proc/meminfo") or "", scale=1024)
    available, total = meminfo.get("MemAvailable"), meminfo.get("MemTotal")
    if available is None or not total:
        return _unavailable("meminfo_unreadable")
    source = "meminfo"
    for directory in _cgroup_chain(read):
        limit = _parse_int(read(f"{directory}/memory.max"))
        if limit is None:
            continue
        current = _parse_int(read(f"{directory}/memory.current"))
        if current is None:
            return _unavailable("cgroup_unreadable")
        inactive = _field_values(read(f"{directory}/memory.stat") or "").get("inactive_file", 0)
        available = min(available, max(0, limit - max(0, current - inactive)))
        total, source = min(total, limit), "meminfo+cgroup"
    statm = (read("/proc/self/statm") or "").split()
    footprint = None
    if len(statm) >= 3 and statm[1].isdigit() and statm[2].isdigit():
        footprint = max(0, int(statm[1]) - int(statm[2])) * os.sysconf("SC_PAGE_SIZE")
    return {
        "available_bytes": available,
        "total_bytes": total,
        "footprint_bytes": footprint,
        "swapouts": None,
        "source": source,
        "error": "",
    }


# LLM: 活动监视器的“已用内存” = App 内存（匿名页 − 可清除页）+ 联动 + 压缩器占用；文件缓存与空闲页都算可用。
# 函数用途: 按活动监视器口径返回 macOS 已用页数。
def _darwin_used_pages(internal: int, purgeable: int, wired: int, compressed: int) -> int:
    return max(0, internal - purgeable) + wired + compressed


# LLM: ctypes 句柄、主机端口（mach_host_self 每调一次多一个用户引用，所以只取一次）、页大小与 hw.memsize 进程内只建一次。
# 函数用途: 返回 macOS 采样用的 (libc, 主机端口, 页字节数, 物理内存字节数, vm_statistics64 结构类型)。
def _darwin_handles() -> tuple:
    global _DARWIN
    with _DARWIN_LOCK:
        if _DARWIN is None:
            import ctypes

            from .capacity_profile import _darwin_sysctl_int

            class _VMStatistics64(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint32) for name in ("free", "active", "inactive", "wired")] + [
                    (name, ctypes.c_uint64) for name in ("zero_fill", "reactivations", "pageins", "pageouts",
                                                         "faults", "cow_faults", "lookups", "hits", "purges")] + [
                    ("purgeable", ctypes.c_uint32), ("speculative", ctypes.c_uint32)] + [
                    (name, ctypes.c_uint64) for name in ("decompressions", "compressions", "swapins", "swapouts")] + [
                    (name, ctypes.c_uint32) for name in ("compressor", "throttled", "external", "internal")] + [
                    ("uncompressed_in_compressor", ctypes.c_uint64)]

            libc = ctypes.CDLL(None, use_errno=True)
            libc.mach_host_self.restype = ctypes.c_uint32
            signature = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
            libc.host_statistics64.argtypes = signature
            libc.task_info.argtypes = signature
            _DARWIN = (libc, int(libc.mach_host_self()), int(os.sysconf("SC_PAGE_SIZE")),
                       int(_darwin_sysctl_int(b"hw.memsize") or 0), _VMStatistics64)
        return _DARWIN


# LLM: task_info(TASK_VM_INFO=22) 的 phys_footprint 在 rev1 起的第 144 字节（38 个 natural_t 之后）；内核给的版本
#   不够新时返回 None，不猜。mach_task_self_ 是全局变量，不增加端口引用。
# 函数用途: 返回本进程的 phys_footprint（字节）。
def _darwin_footprint(libc) -> int | None:
    import ctypes

    buffer = (ctypes.c_uint32 * 128)()
    count = ctypes.c_uint32(128)
    task = ctypes.c_uint32.in_dll(libc, "mach_task_self_").value
    if libc.task_info(task, 22, buffer, ctypes.byref(count)) != 0 or count.value < 38:
        return None
    return int(ctypes.c_uint64.from_buffer(buffer, 144).value)


# 函数用途: 一次 host_statistics64(HOST_VM_INFO64=4) 加一次 task_info，给出 macOS 的可用内存、换出页与本进程足迹。
def _darwin_sample() -> dict:
    import ctypes

    libc, host, page, memsize, stats_type = _darwin_handles()
    stats = stats_type()
    count = ctypes.c_uint32(ctypes.sizeof(stats_type) // 4)
    if not memsize or libc.host_statistics64(host, 4, ctypes.byref(stats), ctypes.byref(count)) != 0:
        return _unavailable("host_statistics64_failed")
    used = _darwin_used_pages(stats.internal, stats.purgeable, stats.wired, stats.compressor) * page
    return {
        "available_bytes": max(0, memsize - used),
        "total_bytes": memsize,
        "footprint_bytes": _darwin_footprint(libc),
        "swapouts": int(stats.swapouts),
        "source": "host_statistics64",
        "error": "",
    }


# LLM: 任何异常都折成“不可用”，调用方据此让闸门按未知打开；不起子进程，不读大文件，也不读 smaps_rollup。
# 函数用途: 读一次本机内存余量样本：available_bytes / total_bytes / footprint_bytes / swapouts / source / error。
def read_memory_sample() -> dict:
    try:
        if sys.platform == "darwin":
            return _darwin_sample()
        if sys.platform.startswith("linux"):
            return _linux_sample(_read_small)
    except Exception as exc:  # noqa: BLE001 - 采样失败只让闸门按未知打开
        return _unavailable(f"reader_error:{type(exc).__name__}")
    return _unavailable("unsupported_platform")


# LLM: 仅按需诊断使用（W2 长稳判定与压测探针），绝不进入 1 Hz 采样或请求热路径；
#   优先读 /proc/self/smaps_rollup 的 Rss/Pss（kB -> 字节），读不到时退回 /proc/self/statm 常驻页估算 rss。
# 函数用途: 由 Linux /proc 文件解析本进程详细内存（rss_bytes / pss_bytes / footprint_bytes）。
def _linux_process_memory_detail(read: Callable[[str], str | None]) -> dict:
    rollup = read("/proc/self/smaps_rollup")
    if rollup:
        fields = _field_values(rollup, scale=1024)
        rss = fields.get("Rss")
        pss = fields.get("Pss")
        if rss is not None or pss is not None:
            return {
                "rss_bytes": rss,
                "pss_bytes": pss,
                "footprint_bytes": None,
                "source": "smaps_rollup",
                "error": "",
            }
    statm = (read("/proc/self/statm") or "").split()
    if len(statm) >= 2 and statm[1].isdigit():
        page_size = int(os.sysconf("SC_PAGE_SIZE"))
        rss = int(statm[1]) * page_size
        footprint = (
            max(0, int(statm[1]) - int(statm[2])) * page_size
            if len(statm) >= 3 and statm[2].isdigit()
            else None
        )
        return {
            "rss_bytes": rss,
            "pss_bytes": None,
            "footprint_bytes": footprint,
            "source": "statm",
            "error": "",
        }
    return {
        "rss_bytes": None,
        "pss_bytes": None,
        "footprint_bytes": None,
        "source": "",
        "error": "process_memory_unreadable",
    }


# LLM: 诊断专用接口（按需调用，不进入 1 Hz 准入采样或热路径）：Linux 读 smaps_rollup（回退 statm），
#   Darwin 只取 phys_footprint，任何异常统一折入 error 字段。
# 函数用途: 按需读取本进程详细内存指标：rss_bytes / pss_bytes / footprint_bytes / source / error。
def read_process_memory_detail() -> dict:
    try:
        if sys.platform.startswith("linux"):
            return _linux_process_memory_detail(_read_small)
        if sys.platform == "darwin":
            libc, _host, _page, _memsize, _stats_type = _darwin_handles()
            footprint = _darwin_footprint(libc)
            if footprint is None:
                return {
                    "rss_bytes": None,
                    "pss_bytes": None,
                    "footprint_bytes": None,
                    "source": "",
                    "error": "task_info_failed",
                }
            return {
                "rss_bytes": None,
                "pss_bytes": None,
                "footprint_bytes": footprint,
                "source": "task_info",
                "error": "",
            }
    except Exception as exc:  # noqa: BLE001 - 按需诊断失败只返回结构化错误，不抛异常
        return {
            "rss_bytes": None,
            "pss_bytes": None,
            "footprint_bytes": None,
            "source": "",
            "error": f"reader_error:{type(exc).__name__}",
        }
    return {
        "rss_bytes": None,
        "pss_bytes": None,
        "footprint_bytes": None,
        "source": "",
        "error": "unsupported_platform",
    }


# LLM: 状态只在采样时推进（最多每 MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS 一次）：
#   open --可用 < 暂停水位--> held --可用 ≥ 放行水位--> ramp --每个充足周期额度翻倍，额度达全局在途上限--> open；
#   ramp 中跌破暂停水位回 held；落在滞回带里额度不扩张、只按周期补满。样本不可用 = unknown，闸门打开
#   （B5B：已判定的 held / ramp 在最后一份有效样本后的有界时效内保持，不在余量最低时整批放行）。
#   只管未来的准入：在途工作不取消、不回收，用量可暂时高于预算（§2.2 规则 5）。admit_new_work 不采样、O(1)，
#   可在 GatewayAdmission 锁内调用：本锁是叶子锁，持有期间不取别的锁。
# 类用途: 新工作内存准入闸，/status 公布 requested / effective / reason。
class MemoryAdmissionGate:
    # 函数用途: 记下全局在途上限（requested）、容量画像的有效内存与采样函数，初始为未采样（打开）。
    def __init__(self, *, requested: int, memory_bytes: int = 0,
                 reader: Callable[[], dict] = read_memory_sample, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._requested = max(1, int(requested))
        self._memory_bytes = max(0, int(memory_bytes))
        self._reader = reader
        self._clock = clock
        self._state = "unknown"
        self._reason = "not_sampled"
        self._sample: dict = {}
        self._sampled_at: float | None = None
        self._next_sample_at = float("-inf")
        self._allowance = 0
        self._left = 0
        self._held_new_work = 0
        self._transitions = {"held": 0, "released": 0}
        self._owner_pressure_evictions = 0
        # B5B：held / ramp 因采样持续失败落到 unknown 后为 True；下一份有效样本先回到 held，再按滞回与渐进放行推进。
        self._resume_held = False

    # LLM: 到期判定与改期在锁内一次完成，并发调用者只有一个去读；读样本在锁外（系统调用不进锁）。
    # 函数用途: 采样间隔已到时读一次样本并推进状态，否则什么都不做。
    def refresh(self) -> None:
        now = self._clock()
        with self._lock:
            if now < self._next_sample_at:
                return
            self._next_sample_at = now + MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS
        try:
            sample = self._reader()
        except Exception as exc:  # noqa: BLE001 - 采样失败只让闸门按未知打开
            sample = _unavailable(f"reader_error:{type(exc).__name__}")
        with self._lock:
            self._advance_locked(sample if isinstance(sample, dict) else _unavailable("reader_error"), now)

    # LLM: 有效内存优先用容量画像（启动时测得，cgroup 已计入）；画像缺席时用样本里的有效总量。
    #   B5B：样本里的有效总量更小（运行中缩小的 cgroup 上限）时取它；两个字节下限之后再按有效内存的最大比例封顶，
    #   1 GiB 以上的宿主结果不变，小内存宿主上暂停水位 < 放行水位且放行水位可达（不会停下后永远放不开）。
    # 函数用途: 返回 (暂停水位, 放行水位) 字节数。
    def _watermarks_locked(self, total: object) -> tuple[int, int]:
        memory = self._memory_bytes or (total if type(total) is int else 0)
        if type(total) is int and 0 < total < memory:
            memory = total
        hold = max(int(memory * MEMORY_HEADROOM_HOLD_PERCENT / 100), MEMORY_HEADROOM_HOLD_MIN_BYTES)
        release = hold + max(int(memory * MEMORY_HEADROOM_HYSTERESIS_PERCENT / 100), MEMORY_HEADROOM_HYSTERESIS_MIN_BYTES)
        if memory > 0:
            hold = min(hold, int(memory * MEMORY_HEADROOM_HOLD_MAX_PERCENT / 100))
            release = min(release, int(memory * MEMORY_HEADROOM_RELEASE_MAX_PERCENT / 100))
        return hold, release

    # LLM: B5B：样本按采样开始时刻排序，比已采纳样本更早开始的迟到样本直接丢弃（锁外读样本可能比采样间隔还慢）。
    #   已判定的 held / ramp 遇到不可用样本时，在最后一份有效样本之后 MEMORY_HEADROOM_STALE_HOLD_SECONDS 内保持原状态与
    #   原样本；超过后照旧落到 unknown（打开），之后第一份有效样本先回到 held，再按滞回带与渐进放行推进。
    # 函数用途: 按一份新样本推进 unknown / open / held / ramp 状态机（调用方持锁）。
    def _advance_locked(self, sample: dict, now: float) -> None:
        if self._sampled_at is not None and now < self._sampled_at:
            return
        available = sample.get("available_bytes")
        if type(available) is not int:
            if self._state in ("held", "ramp"):
                if self._sampled_at is not None and now - self._sampled_at <= MEMORY_HEADROOM_STALE_HOLD_SECONDS:
                    return
                self._resume_held = True
            self._sample, self._sampled_at = sample, now
            self._state, self._reason = "unknown", f"signal_unavailable:{sample.get('error') or 'unknown'}"
            return
        self._sample, self._sampled_at = sample, now
        if self._resume_held:
            self._resume_held = False
            self._state, self._reason, self._left = "held", "memory_headroom_low", 0
        hold, release = self._watermarks_locked(sample.get("total_bytes"))
        if self._state == "held":
            if available >= release:
                self._state, self._reason = "ramp", "memory_headroom_recovering"
                self._allowance = self._left = min(self._requested, MEMORY_HEADROOM_RAMP_INITIAL_COUNT)
                self._transitions["released"] += 1
            return
        if available < hold:
            self._state, self._reason, self._left = "held", "memory_headroom_low", 0
            self._transitions["held"] += 1
            return
        if self._state == "ramp":
            if available >= release:
                if self._allowance >= self._requested:
                    self._state, self._reason = "open", "headroom_ok"
                    return
                self._allowance = min(self._requested, self._allowance * 2)
            self._left = self._allowance
            return
        self._state, self._reason = "open", "headroom_ok"

    # LLM: 只读状态不采样；held 一律拦，ramp 按本周期额度放行，其余（open / unknown）放行。被拦计数供 /status。
    # 函数用途: 判定一条新工作此刻能否开始，返回空串（放行）或原因码。
    def admit_new_work(self) -> str:
        with self._lock:
            if self._state == "held":
                self._held_new_work += 1
                return MEMORY_HOLD_REASON
            if self._state == "ramp":
                if self._left > 0:
                    self._left -= 1
                    return ""
                self._held_new_work += 1
                return MEMORY_RAMP_REASON
            return ""

    # LLM: S5-7 owner 池软闸用：只读最近一份样本、不采样；可用余量低于放行水位（暂停水位 + 滞回带）即算逼近预算，
    #   先于新工作被暂停开始收缩空闲 owner。样本不可用不算压力（不提前逐出）。
    # 函数用途: 判断内存余量是否已逼近新工作的暂停水位。
    def under_memory_pressure(self) -> bool:
        with self._lock:
            available = self._sample.get("available_bytes")
            return type(available) is int and available < self._watermarks_locked(self._sample.get("total_bytes"))[1]

    # 函数用途: 判断内存准入闸当前是否处于暂停（held）或渐进恢复（ramp）状态，不消耗恢复期额度。
    def is_held_or_ramping(self) -> bool:
        with self._lock:
            return self._state in {"held", "ramp"}

    # 函数用途: 累计内存压力下提前逐出的空闲 owner 数，供 /status。
    def note_owner_pressure_evictions(self, count: int) -> None:
        with self._lock:
            self._owner_pressure_evictions += max(0, int(count))

    # LLM: effective = 本周期还允许开始的新工作上限：open / unknown 等于 requested（不另加限制），held 为 0，
    #   ramp 为本周期额度。样本年龄用单调时钟算。
    # 函数用途: 返回闸门快照（状态、requested / effective / reason、余量、水位、足迹与计数）。
    def status(self) -> dict:
        with self._lock:
            sample, state = dict(self._sample), self._state
            hold, release = self._watermarks_locked(sample.get("total_bytes"))
            effective = {"held": 0, "ramp": self._allowance}.get(state, self._requested)
            age = None if self._sampled_at is None else round(max(0.0, self._clock() - self._sampled_at), 3)
            return {"state": state, "requested": self._requested, "effective": effective, "reason": self._reason,
                    "available_bytes": sample.get("available_bytes"), "total_bytes": sample.get("total_bytes"),
                    "memory_bytes": self._memory_bytes or None, "footprint_bytes": sample.get("footprint_bytes"),
                    "source": sample.get("source") or None, "hold_below_bytes": hold, "release_at_bytes": release,
                    "ramp_left": self._left if state == "ramp" else None,
                    "held_new_work_count": self._held_new_work, "transitions": dict(self._transitions),
                    "under_pressure": type(sample.get("available_bytes")) is int and sample["available_bytes"] < release,
                    "owner_pressure_evictions": self._owner_pressure_evictions,
                    "sample_age_seconds": age, "sample_interval_seconds": MEMORY_HEADROOM_SAMPLE_INTERVAL_SECONDS}


# LLM: 只在 Gateway 进程启动时（gateway_process._apply_capacity_auto）调用：有效内存取容量画像（cgroup 已计入），
#   requested 取已归一的全局在途上限（非正整数时取现值 500）。重复调用以新闸替换旧闸。
# 函数用途: 武装本进程的新工作内存准入闸并返回它。
def arm_memory_admission_gate(config: object, *, reader: Callable[[], dict] | None = None) -> MemoryAdmissionGate:
    global _GATE
    from .capacity_profile import capacity_floor, capacity_profile_status

    memory = (((capacity_profile_status() or {}).get("inputs") or {}).get("memory") or {}).get("bytes")
    requested = getattr(config, "gateway_global_inflight_limit", None)
    if type(requested) is not int or requested <= 0:
        requested = int(capacity_floor("gateway_global_inflight_limit"))
    gate = MemoryAdmissionGate(requested=requested, memory_bytes=memory if type(memory) is int else 0,
                               reader=reader or read_memory_sample)
    with _GATE_LOCK:
        _GATE = gate
    return gate


# 函数用途: 返回本进程已武装的内存准入闸；未武装（非 Gateway 进程）返回 None。
def memory_admission_gate() -> MemoryAdmissionGate | None:
    return _GATE


# LLM: 派发扫描每轮调用一次（不是每条请求）：到期才采样，其余只比一次单调时钟；未武装时什么都不做。
# 函数用途: 按需刷新内存余量样本并推进闸门状态。
def refresh_memory_admission_gate() -> None:
    gate = _GATE
    if gate is not None:
        gate.refresh()


# 函数用途: 返回新工作准入用的判定函数；未武装时返回 None（准入不经内存闸，即今天的行为）。
def memory_gate_for_new_work() -> Callable[[], str] | None:
    gate = _GATE
    return None if gate is None else gate.admit_new_work


# LLM: 供后台派发池（W3）与维护追赶节流（W5）查询前台内存余量是否吃紧：先按 1 秒采样间隔按需刷新，
#   再只读闸门状态，绝不调用 admit_new_work() 以免消耗恢复期放行额度；未武装时恒为 False。
# 函数用途: 判断前台内存余量是否偏低（处于暂停/恢复期或已逼近放行水位）。
def foreground_memory_headroom_low() -> bool:
    gate = _GATE
    if gate is None:
        return False
    gate.refresh()
    return gate.is_held_or_ramping() or gate.under_memory_pressure()


# LLM: /status 读：先按同一间隔按需刷新（与派发共用一份样本，最多每秒一次），派发空闲时状态也不陈旧；未武装时说明原因。
# 函数用途: 返回 /status 的 memory_gate 段。
def memory_admission_status() -> dict:
    gate = _GATE
    if gate is None:
        return {"state": "unarmed", "requested": None, "effective": None, "reason": "not_armed"}
    gate.refresh()
    return gate.status()
