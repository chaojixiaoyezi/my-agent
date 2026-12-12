from __future__ import annotations

# LLM: 启动时只测一次宿主容量：有效 CPU（C）、有效内存（M）、提升后的 NOFILE 软限（F），按总方案 §2.2 派生容量值。
#   NOFILE 提升逐级回退，任何失败都不阻断启动，只在 reason 里说明；cgroup 读不到时回退到保守基线并标 cgroup_unreadable。
#   派生值不改写显式配置：S5-A 起 §2.2 的键接受 auto（默认），在配置边界（AgentConfig 构造）归一为
#   max(现值, 派生值) 并受物理上限（FD 预算 / somaxconn）截断；显式整数原样生效，只被物理上限截断并记理由。
#   无画像的进程（CLI、单测）auto 取现值。内部常数（状态/停止车道、读就绪分片、gw-ready、构造槽）经 derived_at_least 按需读取。
#   必须在 select.select 清零（S0-2）之后才能抬高 NOFILE，否则 FD ≥1024 会让 select 抛 ValueError。
# 模块用途: 宿主容量画像与 NOFILE 提升（S0-3），结果供 /status 与启动日志展示。
import logging
import math
import os
import sys
import threading
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace

# 一条受管 SQLite 连接约占的 FD 数：库文件、-wal、-shm 与代次锁侧车各一，只用于估算是否接近 FD 上限。
SQLITE_FDS_PER_CONNECTION_COUNT = 4
# NOFILE 软限的目标上界：单进程 26 万个 FD 已远超 64C 的设计负载。
NOFILE_TARGET_MAX_COUNT = 262144
# owner 常驻内存 p95 的初值（字节），需在 Linux 扫参后校准。
OWNER_RSS_P95_INITIAL_BYTES = 64 * 1024 * 1024
# 工具或运行器子进程常驻内存 p95 的初值（字节），用于推导子进程并发上限。
PROCESS_RSS_P95_INITIAL_BYTES = 256 * 1024 * 1024
# 进程内子代理 runner 常驻内存 p95 的初值（字节）：S7 门 100 个活跃 runner 峰值约 4.0 GB 折算，用于推导 runner 在途上限。
RUNNER_RSS_P95_INITIAL_BYTES = 40 * 1024 * 1024
# 子进程并发估算可占有效内存的百分比上限（对应公式 min(C, floor(40% × M / rss_p95))）。
SUBPROCESS_MEMORY_SHARE_PERCENT = 40
# 进程内受限字节缓存总预算占有效内存的百分比。
CACHE_MEMORY_BUDGET_PERCENT = 2
# 进程内受限字节缓存总预算的下限（字节）：小内存宿主或内存不可读时的兜底预算。
CACHE_TOTAL_BUDGET_MIN_BYTES = 64 * 1024 * 1024
# 进程内受限字节缓存总预算的上限（字节）：大内存宿主上封顶 2 GiB。
CACHE_TOTAL_BUDGET_MAX_BYTES = 2 * 1024 * 1024 * 1024
# Linux cgroup v2 的挂载点。
_CGROUP_ROOT = "/sys/fs/cgroup"

_LOCK = threading.Lock()
_PROFILE: dict | None = None
# 置位时本上下文把容量画像当作不存在（auto 取现值）；进程级默认配置缓存靠它不随画像漂移。
_PROFILE_IGNORED: ContextVar[bool] = ContextVar("capacity_profile_ignored", default=False)
# Gateway 服务生命周期托管作用域的嵌套深度（大于 0 表示当前处于 Gateway 托管模式）。
_hosted_depth = 0
# Gateway 服务退出最外层托管作用域时按后进先出顺序执行的有界停机回调列表。
_shutdown_hooks: list[Callable[[], None]] = []
# 最外层托管作用域正在执行停机回调（此时 depth 仍为 1）；进程级池据此不在停机途中新建常驻实例（Q-18）。
_shutdown_running = False

# S5-A：容量键接受的派生取值字面量（配置边界归一为已验证的整数）。
CAPACITY_AUTO = "auto"
# 事件中心每个主题 ring 的派生下限（条）：订阅者之间落后几拍也能回放，溢出只会按持久游标重读。
EVENT_HUB_RING_MIN_COUNT = 64
# 事件中心每个主题 ring 的派生上限（条）：每条约 0.5 KiB，最坏内存约为 主题容量 × ring × 0.5 KiB。
EVENT_HUB_RING_MAX_COUNT = 1024
# 兜底补查周期的派生下限（秒，D-6 取 2–4 s）；也是 S5-3 SSE 完整复核的心跳下限。
EVENT_FALLBACK_POLL_MIN_SECONDS = 2.0
# 兜底补查周期的派生上限（秒）：D-6 允许 2–4 s，但它也是 SSE 心跳与 S5-3 完整复核周期，D-5 要求复核 ≤2 s，故封顶 2 s。
EVENT_FALLBACK_POLL_MAX_SECONDS = 2.0
# 全部 SSE 流与停泊长轮询合计每秒重读持久前沿的预算（次/秒）；消费者越多补查越稀，受 D-5 封顶 2 s。
EVENT_FALLBACK_RECHECKS_PER_SECOND_COUNT = 2048

# §2.2 标注为“键”的条目：配置键 -> (derive_capacity 中的派生名, 现值下限, 物理上限种类)。
#   物理上限只认 FD 预算（每条连接/流/在途请求占 FD）与 somaxconn（内核本就截断积压）；内存不设静态硬顶（§2.2 规则 4）。
#   事件中心两项没有 C/M/F 派生名：由同一配置里其它键的生效值派生（D-6），放在最后按顺序解析。
AUTO_CAPACITY_KEYS: dict[str, tuple[str, int | float, str | None]] = {
    "gateway_http_max_request_workers": ("http_request_workers", 32, None),
    "gateway_http_max_outstanding_requests": ("http_outstanding_requests", 256, "fd_budget"),
    "gateway_http_listen_backlog": ("http_listen_backlog", 128, "somaxconn"),
    "gateway_http_control_lane_workers": ("http_control_lane_workers", 10, None),
    "gateway_native_stream_max": ("native_stream_max", 128, "fd_budget"),
    "gateway_global_inflight_limit": ("global_inflight", 500, "fd_budget"),
    "gateway_user_inflight_limit": ("user_inflight", 128, None),
    "gateway_inbox_global_pending_limit": ("inbox_global_pending", 128, None),
    "owner_agent_pool_max_agents": ("owner_pool_max", 128, None),
    # 60TUI-W1：SQLite 每库普通车道连接上限；现值下限 = sqlite_pool.SQLITE_CONNECTIONS_PER_DB_COUNT，物理上限按连接折算的 FD 预算。
    "sqlite_connections_per_db": ("sqlite_db_max", 24, "sqlite_fd_budget"),
    "gateway_event_hub_ring_events": ("", 0, None),
    "gateway_event_fallback_poll_seconds": ("", 0.0, None),
}
# 记入 /status first_saturated 的物理上界。
_PHYSICAL_REASONS = frozenset({"fd_budget", "somaxconn", "sqlite_fd_budget"})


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
def _subprocess_memory_cap(memory_bytes: int) -> int:
    return max(1, memory_bytes * SUBPROCESS_MEMORY_SHARE_PERCENT // 100 // PROCESS_RSS_P95_INITIAL_BYTES)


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
    # 60TUI-W1：单库上限 = clamp(4×C, 24, 进程上限 ÷ 4)（原 2×C，18C 为 36）。单 owner 高并发时全部回合落在同一组
    #   3～4 个热库（runtime.db、local.db、运行索引、容量库）上，2×C 在进程上限（18C 为 288）远未用满时就把每库准入打满；
    #   封顶进程上限的 1/4 让一个 owner 的热库合计至多用满进程上限。进程上限已按 FD 预算 ÷ 8 截断、每连接约 4 个 FD，
    #   所以单库至多占 FD 预算的 1/8；运维可用 sqlite_connections_per_db 显式覆盖，显式值另受 FD 预算截断。
    db_cap = put("sqlite_db_max", *_clamp(4 * cpus, 24, max(1, process_cap // 4)))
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
    memory_total = max(0, int(memory_bytes))
    if memory_total > 0:
        subprocess_mem_cap = _subprocess_memory_cap(memory_total)
        subprocess_cap = put(
            "subprocess_concurrency",
            min(cpus, subprocess_mem_cap),
            "memory" if subprocess_mem_cap < cpus else "cpu",
        )
        put(
            "cache_total_budget_bytes",
            *_clamp(
                memory_total * CACHE_MEMORY_BUDGET_PERCENT // 100,
                CACHE_TOTAL_BUDGET_MIN_BYTES,
                CACHE_TOTAL_BUDGET_MAX_BYTES,
            ),
        )
        # Q-03③：进程内 runner 在途上限 = min(在途上限, 同一内存份额 / 单 runner 内存估计)，不低于子进程并发；
        #   小内存宿主上不再按 500 起步放 runner。
        runner_mem_cap = max(
            subprocess_cap,
            memory_total * SUBPROCESS_MEMORY_SHARE_PERCENT // 100 // RUNNER_RSS_P95_INITIAL_BYTES,
        )
        put(
            "runner_inflight",
            min(global_inflight, runner_mem_cap),
            "memory" if runner_mem_cap < global_inflight else derived["global_inflight"]["bound"],
        )
    else:
        put("subprocess_concurrency", cpus, "cpu")
        put("cache_total_budget_bytes", CACHE_TOTAL_BUDGET_MIN_BYTES, "floor")
        put("runner_inflight", global_inflight, derived["global_inflight"]["bound"])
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
        somaxconn = _somaxconn()
        _PROFILE = {
            "inputs": {
                "cpu": {"value": cpus, "source": cpu_source},
                "memory": {"bytes": memory, "source": memory_source},
                "nofile": nofile,
                # S5-A：显式积压高于内核上限时据此截断并记理由。
                "somaxconn": {"value": somaxconn},
            },
            "reasons": sorted(set(cpu_reasons + memory_reasons)),
            "derived": derive_capacity(cpus, memory, fd_budget, somaxconn=somaxconn),
            "applied": False,
        }
        return _PROFILE


# 函数用途: 返回已测得的容量画像副本；尚未初始化时返回 None（例如非 Gateway 进程）。
def capacity_profile_status() -> dict | None:
    with _LOCK:
        profile = _PROFILE
    if profile is None:
        return None
    copied = {**profile, "inputs": {key: dict(value) for key, value in profile["inputs"].items()},
              "derived": {key: dict(value) for key, value in profile["derived"].items()}}
    for section in ("keys", "constants"):
        if section in profile:
            copied[section] = {key: dict(value) for key, value in profile[section].items()}
    return copied



# LLM: 只在本上下文内把画像当作不存在；进程级默认配置（default_agent_config 的缓存）在此构造，
#   这样它的 auto 值恒为现值，不随“缓存首次构造时有没有画像”漂移。不改画像本身，可嵌套。
# 函数用途: 在 with 块内让 auto 解析忽略容量画像。
@contextmanager
def capacity_profile_ignored():
    token = _PROFILE_IGNORED.set(True)
    try:
        yield
    finally:
        _PROFILE_IGNORED.reset(token)


# 函数用途: 判断一个原始配置值是不是 auto（去空白、不分大小写；布尔与数字都不是）。
def is_capacity_auto(value: object) -> bool:
    return type(value) is str and value.strip().lower() == CAPACITY_AUTO


# LLM: 现值即 auto 的下限，也是“无画像 / 类级默认”时的取值；只读常量表，不读画像。
# 函数用途: 返回 §2.2 容量键今天的默认值（auto 的下限）。
def capacity_floor(key: str) -> int | float:
    return AUTO_CAPACITY_KEYS[key][1]


def _active_profile() -> dict | None:
    return None if _PROFILE_IGNORED.get() else _PROFILE


# LLM: FD 预算 = usable − fd_reserve，与 derive_capacity 同一口径；somaxconn 读不到时不截断。
# 函数用途: 返回某类物理上限在本画像下的数值，没有画像或该类上限未知时返回 None。
def _physical_cap(kind: str | None, profile: dict | None) -> int | None:
    if kind is None or profile is None:
        return None
    inputs = profile.get("inputs") or {}
    if kind == "somaxconn":
        value = (inputs.get("somaxconn") or {}).get("value")
        return int(value) if type(value) is int and value > 0 else None
    usable = (inputs.get("nofile") or {}).get("usable") or 256
    reserve = ((profile.get("derived") or {}).get("fd_reserve") or {}).get("value") or 0
    budget = max(1, int(usable) - int(reserve))
    if kind == "sqlite_fd_budget":
        # 60TUI-W1：连接数口径的 FD 预算——每条受管 SQLite 连接约占 4 个 FD（库、-wal、-shm、代次锁侧车），
        #   单库连接上限不得超过 FD 预算能容纳的连接数；进程级 SQLite 上限另在账本里同时生效。
        return max(1, budget // SQLITE_FDS_PER_CONNECTION_COUNT)
    return budget


# LLM: 事件中心两项由同一配置中已解析的键派生（D-6）：ring 跟每主题订阅者上限（gateway_user_inflight_limit）同量级，
#   使 owner 主题上每个在途请求各发一条提示也不溢出；补查周期 = (SSE 流上限 + 停泊长轮询容量) ÷ 每秒补查预算，
#   夹到 [EVENT_FALLBACK_POLL_MIN_SECONDS, EVENT_FALLBACK_POLL_MAX_SECONDS]（D-5 让上限为 2 s：补查周期也是 SSE 完整
#   复核周期）。ring 为 0（事件中心关闭）时补查周期取 0，与“事件中心关闭时不生效”一致。
# 函数用途: 返回事件中心两项的 (派生值, 约束来源)；其余键返回画像里的 (派生值, 约束来源) 或 (None, None)。
def _derived_value(key: str, name: str, values: dict, profile: dict) -> tuple[int | float | None, str | None]:
    if key == "gateway_event_hub_ring_events":
        users = values.get("gateway_user_inflight_limit")
        return _clamp(users if type(users) is int else 0, EVENT_HUB_RING_MIN_COUNT, EVENT_HUB_RING_MAX_COUNT)
    if key == "gateway_event_fallback_poll_seconds":
        if not values.get("gateway_event_hub_ring_events"):
            return 0.0, "hub_off"
        consumers = sum(value for value in (values.get("gateway_native_stream_max"),
                                            values.get("gateway_http_max_outstanding_requests"))
                        if type(value) is int and value > 0)
        seconds = consumers / EVENT_FALLBACK_RECHECKS_PER_SECOND_COUNT
        bounded = min(EVENT_FALLBACK_POLL_MAX_SECONDS, max(EVENT_FALLBACK_POLL_MIN_SECONDS, seconds))
        bound = "formula" if bounded == seconds else ("floor" if bounded > seconds else "ceiling")
        return round(bounded, 1), bound
    entry = (profile.get("derived") or {}).get(name) or {}
    value = entry.get("value")
    return (value, entry.get("bound") or "formula") if type(value) is int else (None, None)


# LLM: §2.2 规则：显式整数优先，只被物理上限截断（理由=该上限）；auto = max(现值, 派生值) 再受物理上限截断；
#   无画像时 auto 取现值（no_profile）。0 是显式值，截断只会向下，所以 0 的原义（关闭/跟随/不限）不变。
#   非数值的显式值原样返回，由调用方的严格校验报错。
# 函数用途: 解析单个容量键，返回 (生效值, 来源 auto/explicit, 理由)。
def _resolve_key(key: str, requested: object, values: dict, profile: dict | None) -> tuple[object, str, str]:
    name, floor, cap_kind = AUTO_CAPACITY_KEYS[key]
    cap = _physical_cap(cap_kind, profile)
    if requested != CAPACITY_AUTO:
        if type(requested) in (int, float) and cap is not None and requested > cap:
            return cap, "explicit", cap_kind
        return requested, "explicit", "explicit"
    if profile is None:
        return floor, "auto", "no_profile"
    derived, bound = _derived_value(key, name, values, profile)
    if derived is None:
        return floor, "auto", "not_derived"
    value, reason = (derived, bound) if derived >= floor else (floor, "floor")
    if cap is not None and value > cap:
        value, reason = cap, cap_kind
    return value, "auto", reason


# LLM: 配置边界的唯一 auto 归一点（AgentConfig.__post_init__ 经 validate_central_parameters 调用）：按表序解析并把
#   生效整数写回配置，事件中心两项最后解析以读取其它键的生效值。auto 的停泊容量至少等于请求线程数（原联合约束）；
#   FD 预算把它截到请求线程数以下时，请求线程数也随之截断并记 fd_budget。返回逐键 requested/effective/source/reason。
#   B5A：显式停泊容量本身不小于请求线程数、只是被 FD 预算截到其下时，请求线程数同样随之截断（不在启动时报错）；
#   显式值本身违反联合约束的配置仍交严格校验报错。
#   B5B：replace() 带进来的原解析记录（_capacity_resolution）里，值与原生效值相同的键视为没被改：用原请求值（auto，或被
#   物理上限截断前的显式值）重新解析，与参数中心预览 effective_capacity_value 同一口径。来源、理由与 first_saturated
#   随之保留；被改的键带动的联合截断与事件中心派生照常重算，不再把未改的 auto 键冻在旧值。
# 函数用途: 把配置里的 auto 与显式容量值归一为已截断的整数，返回解析记录。
def resolve_config_capacity(config: object) -> dict[str, dict]:
    profile = _active_profile()
    carried = getattr(config, "_capacity_resolution", None)
    carried = carried if isinstance(carried, dict) else {}
    values: dict[str, object] = {}
    resolution: dict[str, dict] = {}
    for key in AUTO_CAPACITY_KEYS:
        raw = getattr(config, key)
        prior = carried.get(key)
        if (isinstance(prior, dict) and "requested" in prior and type(raw) in (int, float)
                and type(prior.get("effective")) is type(raw) and prior.get("effective") == raw):
            requested = prior["requested"]
        else:
            requested = CAPACITY_AUTO if is_capacity_auto(raw) else raw
        effective, source, reason = _resolve_key(key, requested, values, profile)
        if key == "gateway_http_max_outstanding_requests":
            workers = values.get("gateway_http_max_request_workers")
            if type(workers) is int and type(effective) is int and effective < workers:
                if source == "auto":
                    cap = _physical_cap("fd_budget", profile)
                    effective, reason = (workers, "request_workers") if cap is None or workers <= cap else (cap, "fd_budget")
                fd_capped = source == "auto" or (reason == "fd_budget" and type(requested) is int and requested >= workers)
                if fd_capped and workers > effective:
                    values["gateway_http_max_request_workers"] = effective
                    resolution["gateway_http_max_request_workers"].update(effective=effective, reason="fd_budget")
        values[key] = effective
        resolution[key] = {"requested": requested, "effective": effective, "source": source, "reason": reason}
    for key, value in values.items():
        setattr(config, key, value)
    return resolution


# LLM: 供参数中心预览（_APPLIED_RULES / applied_value_with）：B5A 起在只含容量键的命名空间上干跑同一个
#   resolve_config_capacity（含请求线程数与停泊容量的联合截断、事件中心两项按其它键生效值的派生），与按同一组请求值
#   启动时的结果一致。各键的请求值：视图改过的键（auto，或与解析记录的生效值不同）取视图给的值，其余取解析记录里的
#   原请求（auto 仍按 auto 重解）。不拷贝、不写回原配置（视图对象的 __getattr__ 代理不能安全复制）。
#   配置上缺的键（只带部分字段的替身）与原来一样按现值。
# 函数用途: 返回某个容量键在给定配置（可能是“假设改成新值”的视图）下的生效值。
def effective_capacity_value(config: object, key: str) -> object:
    records = getattr(config, "_capacity_resolution", None)
    records = records if isinstance(records, dict) else {}
    requested = {}
    for name in AUTO_CAPACITY_KEYS:
        raw = getattr(config, name, AUTO_CAPACITY_KEYS[name][1])
        record = records.get(name)
        unchanged = isinstance(record, dict) and not is_capacity_auto(raw) and record.get("effective") == raw
        requested[name] = record.get("requested", raw) if unchanged else raw
    return resolve_config_capacity(SimpleNamespace(**requested))[key]["effective"]


# 函数用途: 返回配置加载时记录的请求值（auto 或显式整数）；没有解析记录时退回当前属性值。
def requested_capacity_value(config: object, key: str) -> object:
    record = (getattr(config, "_capacity_resolution", None) or {}).get(key)
    return record["requested"] if record else getattr(config, key)


# LLM: Gateway 启动时对冻结配置调用一次；把逐键解析记录写进画像（/status capacity_profile.keys），applied 置 True，
#   并给出第一个被物理上限截断的键（§2.2 规则 3）。无画像时什么都不写，返回空。写时整体替换画像字典（读者拿快照）。
# 函数用途: 记录本进程配置里 §2.2 键的 requested/effective/source/reason，并如实标记 applied。
def record_config_capacity(config: object) -> dict[str, dict]:
    global _PROFILE
    resolution = getattr(config, "_capacity_resolution", None) or {}
    keys = {key: dict(resolution[key]) for key in AUTO_CAPACITY_KEYS if key in resolution}
    first = next(({"key": key, "resource": record["reason"]} for key, record in keys.items()
                  if record["reason"] in _PHYSICAL_REASONS), None)
    with _LOCK:
        if _PROFILE is None:
            return {}
        requested = getattr(config, "gateway_subprocess_concurrency", None)
        if requested is not None:
            keys["gateway_subprocess_concurrency"] = _subprocess_gate_resolution(_PROFILE, requested)
        _PROFILE = {**_PROFILE, "keys": keys, "applied": True, "first_saturated": first}
    return keys


def _subprocess_gate_resolution(profile: dict, requested: int) -> dict:
    auto = profile["derived"]["subprocess_concurrency"]
    if not requested:
        return {"requested": 0, "effective": auto["value"], "source": "auto", "reason": auto["bound"]}
    memory = profile["inputs"]["memory"]["bytes"]
    ceiling = _subprocess_memory_cap(memory) if memory > 0 else auto["value"]
    reason = "memory" if memory > 0 else "memory_unknown"
    return {"requested": requested, "effective": min(requested, ceiling), "source": "explicit",
            "reason": reason if requested > ceiling else "explicit"}


def preview_subprocess_gate_capacity(config: object) -> int:
    """预览配置在当前宿主画像下的容量。"""
    profile = _active_profile()
    if profile is None:
        raise ValueError("缺少 Gateway 宿主容量画像")
    return _subprocess_gate_resolution(profile, config.gateway_subprocess_concurrency)["effective"]


def recorded_subprocess_gate() -> tuple[int | None, bool]:
    """返回 Gateway 实际工具闸门容量，以及显式设置是否将它扩到自动容量以上。"""
    profile = _active_profile()
    if profile is None:
        return None, False
    record = (profile.get("keys") or {}).get("gateway_subprocess_concurrency")
    auto = (profile.get("derived") or {}).get("subprocess_concurrency")
    if record is None:
        return (auto["value"] if auto is not None else None), False
    return record["effective"], record["source"] == "explicit" and record["effective"] > auto["value"]


# LLM: 内部常数（无配置键）的同一规则：max(现值, 派生值)；画像缺席或不含该项时取现值。取值时记进画像
#   （/status capacity_profile.constants），记录的就是消费方实际拿到的数，不另算一份。只在构造车道/池时调用，不在热路径。
# 函数用途: 返回派生常数的生效值（现值为下限），并记录到容量画像。
def derived_at_least(name: str, floor: int) -> int:
    global _PROFILE
    profile = _active_profile()
    entry = ((profile or {}).get("derived") or {}).get(name) or {}
    derived = entry.get("value")
    value = max(int(floor), derived) if type(derived) is int else int(floor)
    if profile is not None:
        reason = "floor" if type(derived) is not int or derived <= floor else (entry.get("bound") or "formula")
        with _LOCK:
            if _PROFILE is not None:
                constants = {**(_PROFILE.get("constants") or {}),
                             name: {"effective": value, "floor": int(floor), "reason": reason}}
                _PROFILE = {**_PROFILE, "constants": constants}
    return value


# LLM: 热路径无锁只读：直接读 _active_profile() 与普通字典键，绝不取 _LOCK、不调 derived_at_least。
#   无画像或缺失派生行时返回 floor_bytes，CLI 与单测保持保守下限。
# 函数用途: 按份额比例返回某受限字节缓存的派生预算字节数，夹在 [floor_bytes, max(floor_bytes, ceiling_bytes)] 内。
def derived_cache_budget_bytes(share: float, *, floor_bytes: int, ceiling_bytes: int) -> int:
    floor_value = int(floor_bytes)
    profile = _active_profile()
    if profile is None:
        return floor_value
    entry = (profile.get("derived") or {}).get("cache_total_budget_bytes")
    total = entry.get("value") if isinstance(entry, dict) else None
    if type(total) is not int or total <= 0:
        return floor_value
    ceiling_value = max(floor_value, int(ceiling_bytes))
    budget = int(total * float(share))
    return min(ceiling_value, max(floor_value, budget))


# LLM: 热路径无锁只读：直接读 _active_profile() 与普通字典键，绝不取 _LOCK、不调 derived_at_least。
# 函数用途: 返回容量画像派生的子进程并发上限（无画像或缺失派生行时取 max(1, floor)）。
def derived_subprocess_concurrency(*, floor: int = 1) -> int:
    floor_value = max(1, int(floor))
    profile = _active_profile()
    if profile is None:
        return floor_value
    entry = (profile.get("derived") or {}).get("subprocess_concurrency")
    derived = entry.get("value") if isinstance(entry, dict) else None
    if type(derived) is not int:
        return floor_value
    return max(floor_value, derived)


# LLM: 热路径无锁只读，不取 _LOCK。先取 Gateway 启动时 record_config_capacity 记下的该键生效值（显式配置优先），
#   没有记录时取同名派生值；没有活跃画像（CLI、单测）时返回调用方给的 default。
# 函数用途: 返回某个容量键在本进程的生效整数值，供进程级池或闸门按与配置一致的口径定容量。
def recorded_capacity_value(key: str, *, default: int) -> int:
    profile = _active_profile()
    if profile is None:
        return int(default)
    record = (profile.get("keys") or {}).get(key)
    effective = record.get("effective") if isinstance(record, dict) else None
    if type(effective) is int and effective > 0:
        return effective
    entry = (profile.get("derived") or {}).get(AUTO_CAPACITY_KEYS[key][0])
    derived = entry.get("value") if isinstance(entry, dict) else None
    if type(derived) is int and derived > 0:
        return derived
    return int(default)


# LLM: Q-03③/Q-25：热路径无锁只读，不取 _LOCK。gateway_global_inflight_limit 是启动时记下的显式配置时照用运维的值；
#   auto 时与画像派生的 runner_inflight 取小（/status capacity_profile.derived 可见）。容量画像只在启动时推导，运行中改
#   配置不移动它；没有活跃画像（CLI、单测）时与 recorded_capacity_value 相同。
# 函数用途: 返回本进程子代理 runner 准入闸门的容量。
def runner_inflight_capacity() -> int:
    key = "gateway_global_inflight_limit"
    inflight = recorded_capacity_value(key, default=int(capacity_floor(key)))
    profile = _active_profile()
    if profile is None:
        return inflight
    record = (profile.get("keys") or {}).get(key)
    if isinstance(record, dict) and record.get("source") == "explicit":
        return inflight
    entry = (profile.get("derived") or {}).get("runner_inflight")
    derived = entry.get("value") if isinstance(entry, dict) else None
    return min(inflight, derived) if type(derived) is int and derived > 0 else inflight


# 函数用途: 判断当前进程是否正处于 Gateway 服务托管作用域内（无锁只读）。
def is_gateway_hosted() -> bool:
    return _hosted_depth > 0


# 函数用途: 判断最外层托管作用域是否正在执行停机回调（无锁只读）；回调跑完、深度归零后恢复为 False。
def gateway_shutdown_running() -> bool:
    return _shutdown_running


# LLM: 仅在 _LOCK 内按对象身份去重登记；回调必须有界（不得无限等待后台线程），由最外层托管作用域退出时执行。
# 函数用途: 注册一个在 Gateway 托管生命周期结束时执行的停机回调（按身份去重）。
def register_gateway_shutdown_hook(hook: Callable[[], None]) -> None:
    if not callable(hook):
        raise TypeError("gateway shutdown hook must be callable")
    with _LOCK:
        if not any(existing is hook for existing in _shutdown_hooks):
            _shutdown_hooks.append(hook)


# LLM: 先在 _LOCK 内拷贝快照并倒序，再在锁外逐个执行（LIFO），隔离并记录单条回调异常，避免锁重入或拖垮停机。
# 函数用途: 按后进先出顺序执行所有已登记的 Gateway 停机回调。
def run_gateway_shutdown_hooks() -> None:
    with _LOCK:
        hooks = tuple(reversed(_shutdown_hooks))
    logger = logging.getLogger(__name__)
    for hook in hooks:
        try:
            hook()
        except Exception as exc:  # noqa: BLE001 - 单条停机回调失败不能阻断其余回调与作用域退出
            logger.warning(
                "gateway shutdown hook failed hook=%s error_type=%s",
                getattr(hook, "__name__", type(hook).__name__),
                type(exc).__name__,
            )


# LLM: 计数作用域而非布尔开关：支持进程内嵌套或并发测试 Gateway；仅在最外层（depth == 1）退出时，
#   趁 depth 仍大于 0 执行停机回调，随后在 finally 里减回 0，避免直接调用 _apply_capacity_auto 污染测试。
#   Q-18：执行回调期间置 _shutdown_running，回调跑完、深度减回后撤销，迟到的取池调用据此拿到已停机的池。
# 函数用途: 标记一段 Gateway 服务托管生命周期，并在最外层退出时运行已登记的停机回调。
@contextmanager
def gateway_hosted_scope():
    global _hosted_depth, _shutdown_running
    with _LOCK:
        _hosted_depth += 1
    try:
        yield
    finally:
        run_hooks = False
        with _LOCK:
            if _hosted_depth == 1:
                run_hooks = _shutdown_running = True
            elif _hosted_depth > 1:
                _hosted_depth -= 1
        if run_hooks:
            try:
                run_gateway_shutdown_hooks()
            finally:
                with _LOCK:
                    if _hosted_depth > 0:
                        _hosted_depth -= 1
                    _shutdown_running = False


# 函数用途: 仅限测试清理使用：把 Gateway 托管计数归零、撤销停机进行标记并清空所有停机回调。
def reset_gateway_hosted_for_tests() -> None:
    global _hosted_depth, _shutdown_running
    with _LOCK:
        _hosted_depth = 0
        _shutdown_running = False
        _shutdown_hooks.clear()
