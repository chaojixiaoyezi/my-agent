from __future__ import annotations

# LLM: 启动时只测一次宿主容量：有效 CPU（C）、有效内存（M）、提升后的 NOFILE 软限（F），按总方案 §2.2 派生容量值。
#   NOFILE 提升逐级回退，任何失败都不阻断启动，只在 reason 里说明；cgroup 读不到时回退到保守基线并标 cgroup_unreadable。
#   派生值不改写任何配置键；由各阶段按需读取：停止车道（S1-11）、SQLite 上限（S3-6，Gateway 启动时生效）。
#   必须在 select.select 清零（S0-2）之后才能抬高 NOFILE，否则 FD ≥1024 会让 select 抛 ValueError。
# 模块用途: 宿主容量画像与 NOFILE 提升（S0-3），结果供 /status 与启动日志展示。
import math
import os
import sys
import threading

# NOFILE 软限的目标上界：单进程 26 万个 FD 已远超 64C 的设计负载。
NOFILE_TARGET_MAX_COUNT = 262144
# owner 常驻内存 p95 的初值（字节），需在 Linux 扫参后校准。
OWNER_RSS_P95_INITIAL_BYTES = 64 * 1024 * 1024
# Linux cgroup v2 的挂载点。
_CGROUP_ROOT = "/sys/fs/cgroup"

_LOCK = threading.Lock()
_PROFILE: dict | None = None


def _clamp(value: int, low: int, high: int) -> tuple[int, str]:
    """返回 (取值, 约束来源)；上界低于下界时按物理上界截断（至少 1）。"""
    if high < low:
        return max(1, high), "fd_budget"
    if value < low:
        return low, "floor"
    if value > high:
        return high, "ceiling"
    return value, "formula"


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as stream:
            return stream.read(4096).strip()
    except OSError:
        return None


def _cgroup_dirs() -> list[str] | None:
    """当前进程所在 cgroup v2 目录及其祖先（叶在前）；不在 cgroup v2 下返回 None。"""
    text = _read_text("/proc/self/cgroup")
    if text is None:
        return None
    relative = next((line.split("::", 1)[1] for line in text.splitlines() if line.startswith("0::")), None)
    if relative is None:
        return None
    parts = [part for part in relative.split("/") if part]
    return [os.path.join(_CGROUP_ROOT, *parts[:depth]) for depth in range(len(parts), -1, -1)]


def _cgroup_limit(name: str, parse) -> tuple[int | None, str | None]:
    """沿 cgroup 链取最紧的限制；返回 (限制或 None, 失败原因或 None)。非 Linux 不读。"""
    if not sys.platform.startswith("linux"):
        return None, None
    dirs = _cgroup_dirs()
    if dirs is None or not os.path.isdir(dirs[0]):
        return None, "cgroup_unreadable"
    limits = []
    for directory in dirs:
        text = _read_text(os.path.join(directory, name))
        value = parse(text) if text is not None else None
        if value is not None:
            limits.append(value)
    return (min(limits) if limits else None), None


def _parse_cpu_max(text: str) -> int | None:
    quota, _, period = text.partition(" ")
    if quota == "max" or not period:
        return None
    try:
        return max(1, math.ceil(int(quota) / int(period)))
    except (ValueError, ZeroDivisionError):
        return None


def _parse_memory_max(text: str) -> int | None:
    return None if text == "max" else (int(text) if text.isdigit() else None)


# 函数用途: 返回有效 CPU 数及来源（affinity / cgroup / physical）。
def effective_cpu_count() -> tuple[int, str, list[str]]:
    reasons: list[str] = []
    if hasattr(os, "process_cpu_count"):
        count, source = os.process_cpu_count() or 1, "affinity"
    elif hasattr(os, "sched_getaffinity"):
        count, source = len(os.sched_getaffinity(0)) or 1, "affinity"
    else:
        count, source = os.cpu_count() or 1, "physical"
    quota, reason = _cgroup_limit("cpu.max", _parse_cpu_max)
    if reason:
        reasons.append(reason)
    if quota is not None and quota < count:
        count, source = quota, "cgroup"
    return count, source, reasons


# 函数用途: 返回有效内存字节数及来源（physical / cgroup）。
def effective_memory_bytes() -> tuple[int, str, list[str]]:
    reasons: list[str] = []
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        total, reasons = 0, ["physical_memory_unreadable"]
    source = "physical"
    limit, reason = _cgroup_limit("memory.max", _parse_memory_max)
    if reason:
        reasons.append(reason)
    if limit is not None and (total <= 0 or limit < total):
        total, source = limit, "cgroup"
    return total, source, reasons


def _darwin_sysctl_int(name: bytes) -> int | None:
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        value = ctypes.c_int64(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        if libc.sysctlbyname(name, ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
            return None
        # 4 字节的 int 写在小端缓冲的低位，高位保持 0。
        return int(value.value)
    except (OSError, AttributeError, ValueError):
        return None


def _platform_fd_cap() -> int | None:
    if sys.platform == "darwin":
        return _darwin_sysctl_int(b"kern.maxfilesperproc")
    if sys.platform.startswith("linux"):
        text = _read_text("/proc/sys/fs/nr_open")
        return int(text) if text and text.isdigit() else None
    return None


def _somaxconn() -> int | None:
    if sys.platform == "darwin":
        return _darwin_sysctl_int(b"kern.ipc.somaxconn")
    text = _read_text("/proc/sys/net/core/somaxconn")
    return int(text) if text and text.isdigit() else None


# LLM: 目标 = min(硬限, 平台上限, 262,144)；setrlimit 失败时目标减半重试，直到不高于原软限为止；从不降低软限。
# 函数用途: 把 RLIMIT_NOFILE 软限提升到目标值，返回 requested / effective / reason 与尝试记录。
def raise_nofile_soft_limit() -> dict:
    try:
        import resource
    except ImportError:
        return {"requested": None, "effective": None, "hard": None, "reason": "unsupported_platform", "attempts": []}
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    caps = [NOFILE_TARGET_MAX_COUNT]
    if hard != resource.RLIM_INFINITY:
        caps.append(hard)
    platform_cap = _platform_fd_cap()
    if platform_cap:
        caps.append(platform_cap)
    requested = target = min(caps)
    result = {"before": None if soft == resource.RLIM_INFINITY else soft,
              "hard": None if hard == resource.RLIM_INFINITY else hard,
              "platform_cap": platform_cap, "requested": requested, "attempts": []}
    if soft == resource.RLIM_INFINITY or soft >= target:
        return _with_usable({**result, "effective": result["before"] or target, "reason": "already_sufficient"})
    while target > soft:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as exc:
            result["attempts"].append({"target": target, "error": type(exc).__name__})
            target //= 2
            continue
        effective = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
        reason = "raised" if target == requested else "raised_after_step_down"
        return _with_usable({**result, "effective": effective, "reason": reason})
    return _with_usable({**result, "effective": soft, "reason": "setrlimit_refused"})


def _with_usable(result: dict) -> dict:
    """软限可能高于内核的每进程上限（macOS kern.maxfilesperproc）；派生只用两者中较小者。"""
    caps = [value for value in (result.get("effective"), result.get("platform_cap")) if value]
    return {**result, "usable": min(caps) if caps else None}


# LLM: 公式与总方案 §2.2 一致；凡对应现有常数或默认值的，现值作为下限；FD 预算是物理上界，超出时截断并记 fd_budget。
# 函数用途: 由 C、M、F 派生各容量值，返回 {名称: {value, bound}}。
def derive_capacity(cpus: int, memory_bytes: int, nofile: int, *, somaxconn: int | None = None) -> dict:
    cpus, nofile = max(1, int(cpus)), max(1, int(nofile))
    memory_gib = max(0, int(memory_bytes)) // (1024 ** 3)
    derived: dict[str, dict] = {}

    def put(name, value, bound="formula"):
        derived[name] = {"value": int(value), "bound": bound}
        return int(value)

    # S3-6 起 FD 预留真正生效：预留至多占 F 的 1/4，低 NOFILE 宿主上不会把普通连接的 FD 全部划走。
    reserve = put("fd_reserve", *_clamp(nofile // 64, 256, min(4096, nofile // 4)))
    budget = max(1, nofile - reserve)
    process_cap = put("sqlite_process_max", *_clamp(16 * cpus, 128, budget // 8))
    db_cap = put("sqlite_db_max", *_clamp(2 * cpus, 24, max(1, process_cap // 4)))
    put("sqlite_db_cache", max(1, db_cap // 4))
    put("sqlite_process_cache", max(1, process_cap // 2))
    put("http_request_workers", *_clamp(4 * cpus, 32, 512))
    backlog, bound = _clamp(32 * cpus, 128, 4096)
    if somaxconn and somaxconn < backlog:
        backlog, bound = somaxconn, "somaxconn"
    put("http_listen_backlog", backlog, bound)
    put("http_control_lane_workers", *_clamp(cpus // 2, 10, 64))
    put("http_status_lane_workers", *_clamp(cpus // 4, 2, 16))
    put("http_stop_lane_workers", *_clamp(cpus // 4, 2, 16))
    put("http_ready_shards", *_clamp(cpus // 4, 1, 16))
    put("gateway_ready_workers", *_clamp(cpus // 2, 4, 32))
    outstanding = min(budget // 4, 64 * cpus)
    put("http_outstanding_requests", max(256, outstanding),
        "floor" if outstanding < 256 else ("fd_budget" if budget // 4 < 64 * cpus else "formula"))
    put("native_stream_max", *_clamp(min(budget // 8, 16 * memory_gib), 128, 16384))
    put("native_stream_writers", *_clamp(cpus, 8, 64))
    global_inflight = put("global_inflight", *_clamp(16 * cpus, 500, budget // 4))
    put("user_inflight", max(128, global_inflight // 4))
    put("inbox_global_pending", max(128, global_inflight // 2))
    pool = put("owner_pool_max", *_clamp(int(0.15 * memory_bytes) // OWNER_RSS_P95_INITIAL_BYTES, 128, 2048))
    put("owner_construction_slots", *_clamp(cpus // 4, 4, 16))
    put("core_resident_threads", min(pool, cpus))
    return derived


# LLM: 只在 Gateway 进程启动时调用一次；重复调用返回首次结果，不重复 setrlimit。
# 函数用途: 测量宿主容量、提升 NOFILE，并缓存完整画像。
def initialize_capacity_profile() -> dict:
    global _PROFILE
    with _LOCK:
        if _PROFILE is not None:
            return _PROFILE
        cpus, cpu_source, cpu_reasons = effective_cpu_count()
        memory, memory_source, memory_reasons = effective_memory_bytes()
        nofile = raise_nofile_soft_limit()
        fd_budget = nofile.get("usable") or 256
        _PROFILE = {
            "inputs": {
                "cpu": {"value": cpus, "source": cpu_source},
                "memory": {"bytes": memory, "source": memory_source},
                "nofile": nofile,
            },
            "reasons": sorted(set(cpu_reasons + memory_reasons)),
            "derived": derive_capacity(cpus, memory, fd_budget, somaxconn=_somaxconn()),
            "applied": False,
        }
        return _PROFILE


# 函数用途: 返回已测得的容量画像副本；尚未初始化时返回 None（例如非 Gateway 进程）。
def capacity_profile_status() -> dict | None:
    with _LOCK:
        profile = _PROFILE
    if profile is None:
        return None
    return {**profile, "inputs": {key: dict(value) for key, value in profile["inputs"].items()},
            "derived": {key: dict(value) for key, value in profile["derived"].items()}}
