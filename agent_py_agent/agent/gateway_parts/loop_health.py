# LLM: Gateway 循环健康账本，进程内唯一事实源：派发线程的起止、每次 tick 的起止时间与派发数、各后台循环（按 loop id：
#   dispatcher/background-main/scheduler-due/owner-maintenance/orphan-reconcile/heartbeat）被守卫接住的异常次数，
#   以及循环错误打印（cli/gateway_loops._print_gateway_loop_error）本身失败的次数。只记内存、不做 IO，所以磁盘写满时
#   仍能记录并经 /status 直接读出；心跳写入把同一份快照落盘。dispatcher_alive 由已登记、未记退出和原Thread.is_alive()
#   共同判定，不借会复用的ident判活；线程消失未记退出也不误报为活。改动时同步
#   cli/gateway_loops.py、gateway_parts/http_handlers.handle_status 与 tests/test_gateway_dispatcher_resilience.py。
# 模块用途: 让心跳文件和 /status 能直接看出"派发线程还活着吗、上一次 tick 是什么时候"，而不是只看 pending 数。
from __future__ import annotations

import math
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from ..common.log_redaction import redact_sensitive_text
from ..runtime_errors import environment_cause_fields

try:
    import resource
except ImportError:  # Windows
    resource = None

# Gateway派发循环判定在途tick卡死或长期饥饿的默认超时阈值
DISPATCHER_STALL_TIMEOUT_SECONDS = 120.0
# 后台主循环单拍在途超过该秒数即判为卡死（60-TUI 实测曾整段冻结 41 分钟而无人知晓）
BACKGROUND_MAIN_STALL_TIMEOUT_SECONDS = 120.0


# LLM: 生产快照用单调钟及显式在途位，epoch只展示；显式now或旧字典仍按原epoch接口评估，不混用时钟。
#   不改线程alive或退出态，空闲旧时间与worker执行时长不是卡死证据。
# 函数用途: 识别在途tick超时或已有pending却长时间没有tick进展。
def evaluate_dispatcher_stall(snapshot: dict[str, object], *, now: float | None = None,
        stall_timeout_s: float = DISPATCHER_STALL_TIMEOUT_SECONDS, pending_count: int | None = 0) -> dict[str, object]:
    monotonic = now is None and "dispatch_tick_inflight" in snapshot
    if now is None:
        now = time.monotonic() if monotonic else time.time()
    started_key = "dispatch_tick_started_monotonic" if monotonic else "last_dispatch_tick_started_at"
    finished_key = "dispatch_tick_finished_monotonic" if monotonic else "last_dispatch_tick_at"
    started = float(snapshot.get(started_key, 0) or 0)
    finished = float(snapshot.get(finished_key, 0) or 0)
    # 驻留派发管线的在途起点只供判定，不进 /status 与心跳（形状不变）。
    public = {key: value for key, value in snapshot.items()
              if key not in ("dispatch_page_submitted_monotonic", "dispatch_page_read_started_monotonic",
                             "dispatch_claim_started_monotonic")}
    submitted = float(snapshot.get("dispatch_page_submitted_monotonic", 0) or 0) if monotonic else 0.0
    read_started = float(snapshot.get("dispatch_page_read_started_monotonic", 0) or 0) if monotonic else 0.0
    claim_started = float(snapshot.get("dispatch_claim_started_monotonic", 0) or 0) if monotonic else 0.0
    scan_monotonic = float(snapshot.get("last_dispatch_scan_monotonic", 0) or 0) if monotonic else 0.0
    use_scan = monotonic and scan_monotonic > 0 and math.isfinite(scan_monotonic)
    inflight = bool(snapshot["dispatch_tick_inflight"]) if monotonic else started > finished
    reason, age = "", 0.0
    if (snapshot.get("dispatcher_state") == "running" and (started > 0 or use_scan) and stall_timeout_s > 0
            and all(math.isfinite(value) for value in (now, started, finished, stall_timeout_s,
                                                        submitted, read_started, claim_started))):
        if inflight and started > 0 and now - started >= stall_timeout_s:
            reason, age = "tick_wedged", now - started
        elif read_started > 0 and now - read_started >= stall_timeout_s:
            reason, age = "page_read_wedged", now - read_started
        elif claim_started > 0 and now - claim_started >= stall_timeout_s:
            reason, age = "claim_wedged", now - claim_started
        elif pending_count is not None and pending_count > 0:
            # 有真实扫描时只认上次扫描：重投的读页反复慢失败也不能续期。从未扫描时才用当前页固定的提交时刻。
            baseline = scan_monotonic if use_scan else submitted or max(started, finished)
            if now - baseline >= stall_timeout_s:
                reason, age = "pending_starved", now - baseline
    return {**public, "dispatcher_state": "stalled" if reason else snapshot.get("dispatcher_state"),
        "dispatcher_stalled": bool(reason), "dispatcher_stall_reason": reason,
        "dispatcher_stall_age_s": age, "dispatcher_stall_timeout_s": stall_timeout_s}


# LLM: 仿 evaluate_dispatcher_stall 的纯投影：只看后台主循环单拍是否在途超时，不领取诊断、不做 IO；
#   未登记过 tick（单进程测试或循环未启动）一律不判卡死。progress_age 是距最近一次完成（或在途起点）的秒数。
# 函数用途: 由快照算出后台主循环进展年龄与是否卡死，供 /status 与心跳共用。
def evaluate_background_main_stall(snapshot: dict[str, object], *, now: float | None = None,
        stall_timeout_s: float = BACKGROUND_MAIN_STALL_TIMEOUT_SECONDS) -> dict[str, object]:
    now = time.monotonic() if now is None else now
    started = float(snapshot.get("background_main_tick_started_monotonic", 0) or 0)
    finished = float(snapshot.get("background_main_tick_finished_monotonic", 0) or 0)
    inflight = bool(snapshot.get("background_main_tick_inflight"))
    baseline = started if inflight else finished
    age = max(0.0, now - baseline) if baseline > 0 and math.isfinite(now) and math.isfinite(baseline) else 0.0
    state = snapshot.get("background_main_state", "not_started")
    wedged = inflight and started > 0 and stall_timeout_s > 0 and age >= stall_timeout_s
    # 线程没有经过正常停机就不在了：监控、提醒和后台回合都不会再跑，不能继续报“没有卡住”。
    reason = "exited" if state == "exited" else "tick_wedged" if wedged else ""
    return {"background_main_progress_age_s": round(age, 3), "background_main_state": state,
            "background_main_stalled": bool(reason), "background_main_stall_reason": reason,
            "background_main_stall_timeout_s": stall_timeout_s}


class _SegmentStages(dict[str, float]):
    # 顶层映射只放原耗时，旧调用方求和不会重复统计子阶段或把资源计数当成毫秒。
    cursor_steps: dict[str, float] | None = None
    cursor_usage: dict[str, float | int | None] | None = None


_SEGMENT_STAGES: ContextVar[_SegmentStages | None] = ContextVar("gateway_segment_stages", default=None)


# 函数用途: 为一次维护段执行开启分段计时收集，产出本段的阶段累计表（毫秒）。
@contextmanager
def collect_segment_stages() -> Iterator[dict[str, float]]:
    stages = _SegmentStages()
    token = _SEGMENT_STAGES.set(stages)
    try:
        yield stages
    finally:
        _SEGMENT_STAGES.reset(token)


# 函数用途: 把 with 块的耗时累计到当前维护段的某个阶段名下；不在收集作用域内时不做任何记录。
@contextmanager
def segment_stage(name: str) -> Iterator[None]:
    stages = _SEGMENT_STAGES.get()
    if stages is None:
        yield
        return
    started = time.monotonic()
    try:
        yield
    finally:
        stages[name] = stages.get(name, 0.0) + (time.monotonic() - started) * 1000.0


# 函数用途: 把阶段累计表格式化成慢日志字段（name:毫秒,…，保持首次出现顺序）。
def format_segment_stages(stages: dict[str, float]) -> str:
    return ",".join(f"{name}:{round(ms)}" for name, ms in stages.items())


def _cursor_usage() -> dict[str, float | int | None]:
    # 线程时钟和进程计数各自可缺失。RUSAGE_SELF 覆盖同期其他线程，不能据此归因给投影线程。
    try:
        cpu = time.thread_time()
    except (AttributeError, OSError, ValueError):
        cpu = None
    try:
        usage = resource.getrusage(resource.RUSAGE_SELF) if resource is not None else None
    except (OSError, ValueError):
        usage = None
    return {
        "thread_cpu_ms": cpu * 1000.0 if cpu is not None else None,
        "process_majflt": usage.ru_majflt if usage is not None else None,
        "process_nvcsw": usage.ru_nvcsw if usage is not None else None,
        "process_nivcsw": usage.ru_nivcsw if usage is not None else None,
    }


@contextmanager
def terminal_cursor_steps() -> Iterator[Callable[[str], None]]:
    """相邻边界切分同一段墙钟；取锁抛错也把已等待的时间留给 lock，而非 write。"""
    stages = _SEGMENT_STAGES.get()
    if stages is None:
        yield lambda _name: None
        return
    if stages.cursor_steps is None:
        stages.cursor_steps = {}
    parts = stages.cursor_steps
    before = _cursor_usage()
    current, started = "prepare", time.monotonic()

    def step(name: str) -> None:
        nonlocal current, started
        now = time.monotonic()
        parts[current] = parts.get(current, 0.0) + (now - started) * 1000.0
        current, started = name, now

    try:
        yield step
    finally:
        step("")
        totals = stages.cursor_usage or {}
        for name, end in _cursor_usage().items():
            start, previous = before[name], totals.get(name, 0)
            totals[name] = (None if start is None or end is None or previous is None or end < start
                            else previous + (end - start))
        stages.cursor_usage = totals


def format_cursor_diagnostics(stages: dict[str, float]) -> str:
    """仅在原慢段警告中格式化；其他车道即使也有 cursor 阶段，日志也不变。"""
    if not isinstance(stages, _SegmentStages) or not stages.cursor_steps or not stages.cursor_usage:
        return ""
    parts = ",".join(f"cursor.{name}:{round(ms)}" for name, ms in stages.cursor_steps.items())
    counters = " ".join(
        f"cursor_{name}={'unknown' if value is None else round(value, 3)}"
        for name, value in stages.cursor_usage.items()
    )
    return f" cursor_stages={parts} {counters}"


# LLM: 只记类型名、脱敏并截断后的消息、上下文和时间，不存异常对象（避免引用链把线程栈和 agent 留在内存里）；
#   消息先过 redact_sensitive_text；显式 SQLite 原因链还保留原生类型和数值码，不从消息猜测。
# 函数用途: 把一个异常压成可 JSON 序列化、可对外展示的小记录。
def _error_record(context: str, exc: BaseException) -> dict:
    return {
        "context": context,
        "type": type(exc).__name__,
        "message": redact_sensitive_text(str(exc))[:500],
        "at": time.time(),
        **environment_cause_fields(exc),
        **sqlite_cause_fields(exc),
    }


# LLM: 只沿显式 __cause__ 查原生 sqlite3.Error，兼容无数值属性的解释器；不读 __context__，有环即停。
# 函数用途: 为健康摘要和请求错误出口提供相同 SQLite 原因投影，不改变外层错误分类。
def sqlite_cause_fields(exc: BaseException) -> dict[str, object]:
    seen = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, sqlite3.Error):
            fields = {"cause_type": type(current).__name__, "cause_category": "io"}
            code = getattr(current, "sqlite_errorcode", None)
            name = getattr(current, "sqlite_errorname", None)
            if type(code) is int:
                fields["cause_sqlite_errorcode"] = code
            if isinstance(name, str):
                fields["cause_sqlite_errorname"] = name
            return fields
        current = current.__cause__
    return {}


# LLM: 所有写入都在同一把锁内；snapshot 返回带派生字段（dispatcher_alive/dispatcher_state）的扁平副本，键名带
#   dispatcher_/dispatch_/loop_error_ 前缀，可直接并入心跳与 /status 载荷。存活判定保存线程对象用 is_alive()，
#   不用 ident（macOS 上 ident 会立即复用，会把 vanished 误报成 running）。reset 只给测试隔离用。
#   snapshot保原生命周期事实；HTTP/心跳统一用evaluate_dispatcher_stall及本次pending计算stalled，不在只读投影里领取诊断。
# 类用途: Gateway 派发线程与循环错误打印的健康账本，一个进程一份（模块级 loop_health）。
class GatewayLoopHealth:
    # LLM: 锁是普通 Lock（不可重入），锁内方法不得再调带锁的公开方法。
    # 函数用途: 建锁并清零。
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reset_locked()

    # LLM: 只给测试的 autouse 夹具用，生产路径不调用；清零后状态回到 not_started。
    # 函数用途: 清空全部记录（测试隔离用），生产代码不调用。
    def reset(self) -> None:
        with self._lock:
            self._reset_locked()

    # LLM: 初始化全部账本字段；_stall_reported是内部episode闩，不对外投影；monotonic起止与_tick_inflight供snapshot同锁读取。
    # 函数用途: 锁内清零生命周期、双时钟tick、在途标记、诊断闩及错误统计，构造和测试reset共用。
    def _reset_locked(self) -> None:
        self._stall_reported = False
        self._thread: threading.Thread | None = None
        self._started_at = 0.0
        self._exited_at = 0.0
        self._exit_error: dict = {}
        self._tick_started_at = 0.0
        self._tick_finished_at = 0.0
        self._tick_started_monotonic = 0.0
        self._tick_finished_monotonic = 0.0
        self._last_dispatch_scan_monotonic = 0.0
        self._dispatch_page_submitted = 0.0
        self._dispatch_page_read_started = 0.0
        self._dispatch_claim_started = 0.0
        self._tick_inflight = False
        self._dispatch_segment = ""
        self._last_segment_ms = 0.0
        self._max_segment_ms = 0.0
        self._lane_segment_started: dict[str, float] = {}
        self._lane_segment_ms: dict[str, float] = {}
        self._tick_count = 0
        self._last_tick_dispatched = 0
        self._loop_errors: dict[str, int] = {}
        self._last_loop_errors: dict[str, dict] = {}
        self._loop_deferrals: dict[str, int] = {}
        self._scheduler_history_index: dict[str, bool | int] | None = None
        self._print_failures = 0
        self._last_print_failure: dict = {}
        self._bg_tick_started_monotonic = 0.0
        self._bg_tick_finished_monotonic = 0.0
        self._bg_tick_inflight = False
        self._bg_tick_count = 0
        self._bg_thread: threading.Thread | None = None
        self._bg_stopped = False
        self._bg_stall_reported = False

    # LLM: 派发线程自己保存current_thread；清退出与_stall_reported。含monotonic的tick起止及_tick_inflight仍由起止接口维护，登记不冒认完成。
    # 函数用途: 登记当前派发线程与启动墙钟，清除旧退出记录并允许新一轮卡死诊断。
    def mark_started(self) -> None:
        with self._lock:
            self._stall_reported = False
            self._thread = threading.current_thread()
            self._started_at = time.time()
            self._exited_at = 0.0
            self._exit_error = {}

    # LLM: 锁内同时记展示墙钟、超时单调钟与在途位，不加计数；校时不能影响生产卡死判定。
    # 函数用途: 标记一次tick开始，与完成接口配对。
    def mark_tick_started(self) -> None:
        with self._lock:
            self._tick_started_at = time.time()
            self._tick_started_monotonic = time.monotonic()
            self._tick_inflight = True

    # LLM: 同一tick内跨长维护段（恢复、终态补投影、输入对账、孤儿锁清扫）完成一步后只刷新在途单调钟，
    #   保留last_dispatch_tick_started_at墙钟起点不变，避免相邻维护段累计耗时误触发tick_wedged；返回当前是否处于在途tick。
    # 函数用途: 在同一派发tick的相邻维护段之间记录正常单调进展，返回是否在途。
    def note_dispatch_tick_progress(self) -> bool:
        with self._lock:
            if self._tick_inflight:
                self._tick_started_monotonic = time.monotonic()
                return True
            return False

    # LLM: 出错tick也要调用；起止同锁记录单调进展并清在途位，不借墙钟大小判断是否已完成。
    # 函数用途: 一次 tick 结束，记录完成时间、累计次数与本轮派发数。
    def mark_tick_finished(self, dispatched: int) -> None:
        with self._lock:
            self._tick_finished_at = time.time()
            self._tick_finished_monotonic = time.monotonic()
            self._tick_inflight = False
            self._dispatch_segment = ""
            self._tick_count += 1
            self._last_tick_dispatched = int(dispatched)

    def mark_background_main_started(self) -> None:
        """后台主循环线程登记自己；构造和第一拍之前也能看出它在不在。"""
        with self._lock:
            self._bg_thread = threading.current_thread()
            self._bg_stopped = False

    def mark_background_main_stopped(self) -> None:
        """后台主循环随停机正常返回；没有这个登记而线程已不在，就是意外退出。"""
        with self._lock:
            self._bg_stopped = True

    # LLM: 后台主循环每拍前后各调一次；只记单调钟、在途位、拍数与线程（供卡死转储先抓该线程栈）。
    # 函数用途: 标记一次后台主循环 tick 开始。
    def mark_background_main_tick_started(self) -> None:
        with self._lock:
            self._bg_tick_started_monotonic = time.monotonic()
            self._bg_tick_inflight = True
            self._bg_thread = threading.current_thread()

    # 函数用途: 标记一次后台主循环 tick 结束（出错拍也要调），清在途位并计数。
    def mark_background_main_tick_finished(self) -> None:
        with self._lock:
            self._bg_tick_finished_monotonic = time.monotonic()
            self._bg_tick_inflight = False
            self._bg_tick_count += 1

    # LLM: 与 note_dispatcher_stall 同语义的 episode 闩：一次卡死只领取一次诊断，恢复进展后重置。
    # 函数用途: 原子领取一次后台主循环卡死 episode 的诊断责任。
    def note_background_main_stall(self, stalled: bool) -> bool:
        with self._lock:
            first = stalled and not self._bg_stall_reported
            self._bg_stall_reported = stalled
            return first

    # 函数用途: 记录最近一次派发扫描返回的单调时刻，供饥饿检测衡量真实扫描间隔。
    def note_dispatch_scan(self) -> None:
        with self._lock:
            self._last_dispatch_scan_monotonic = time.monotonic()

    def note_dispatch_pipeline(self, page_submitted: float, page_read_started: float, claim_started: float) -> None:
        with self._lock:
            self._dispatch_page_submitted = float(page_submitted)
            self._dispatch_page_read_started = float(page_read_started)
            self._dispatch_claim_started = float(claim_started)

    # 函数用途: 进入维护段时登记当前段名（elapsed_ms 为 None），退出时清除段名并更新本段与最大耗时。
    def note_segment(self, name: str, elapsed_ms: float | None) -> None:
        with self._lock:
            if elapsed_ms is None:
                self._dispatch_segment = str(name or "")
                return
            self._dispatch_segment = ""
            value = float(elapsed_ms)
            if not math.isfinite(value):
                return
            value = max(0.0, value)
            self._last_segment_ms = value
            if value > self._max_segment_ms:
                self._max_segment_ms = value

    # LLM: 维护段搬到车道后与派发 tick 并行，不能再写派发在途段名（tick 结束会清它、各车道会互相覆盖）；按段名分开记在途开始
    #   单调时刻与最近耗时，段名集合固定（五个维护段），不会无界增长。
    # 函数用途: 记录维护车道上某段的起止：开始登记在途时刻（elapsed_ms 为 None），结束清除在途并记最近耗时。
    def note_lane_segment(self, name: str, elapsed_ms: float | None) -> None:
        key = str(name or "")
        with self._lock:
            if elapsed_ms is None:
                self._lane_segment_started[key] = time.monotonic()
                return
            self._lane_segment_started.pop(key, None)
            value = float(elapsed_ms)
            if math.isfinite(value):
                self._lane_segment_ms[key] = max(0.0, value)

    # LLM: 每一次被守卫接住的异常都记（打印限流不影响计数），按 loop id 分开计数，所以 loop_error_counts 是各循环的真实次数；
    #   派发循环（loop="dispatcher"）同时投影成 dispatch_tick_errors/last_dispatch_tick_error 两个对外字段。
    # 函数用途: 记录某个后台循环里一次已被守卫接住的异常（线程继续跑）。
    def note_loop_error(self, loop: str, context: str, exc: BaseException) -> None:
        with self._lock:
            self._loop_errors[loop] = self._loop_errors.get(loop, 0) + 1
            self._last_loop_errors[loop] = _error_record(context, exc)

    # 函数用途: 记录一次预期的非阻塞争用推迟（不计入 loop_error_counts，也不刷屏错误日志）。
    def note_loop_deferral(self, loop: str) -> int:
        with self._lock:
            count = self._loop_deferrals.get(loop, 0) + 1
            self._loop_deferrals[loop] = count
            return count

    # LLM: 由 _print_gateway_loop_error 的 except 调用，本方法自己不做任何 IO，磁盘写满时也必须成功。
    # 函数用途: 记录一次"循环错误打印本身失败"（典型是 stderr 所在磁盘写满）。
    def note_print_failure(self, context: str, exc: BaseException) -> None:
        with self._lock:
            self._print_failures += 1
            self._last_print_failure = _error_record(context, exc)

    # LLM: stage 是退出阶段（构造/运行/关闭），进 exit_error.context；记了退出后 state 一定是 exited，不再看线程。
    # 函数用途: 派发线程退出时留下结构化事实；正常停止传 None，异常逃逸传该异常与退出阶段。
    def mark_exited(self, error: BaseException | None, stage: str = "gateway_request_loop.exit") -> None:
        with self._lock:
            self._exited_at = time.time()
            self._exit_error = {} if error is None else _error_record(stage, error)

    # LLM: 仅记录是否尝试过本轮卡死诊断，不做IO；正常进展后重置，失败也不每拍放大日志故障。
    # 函数用途: 原子领取一次卡死episode的诊断责任。
    def note_dispatcher_stall(self, stalled: bool) -> bool:
        with self._lock:
            first = stalled and not self._stall_reported
            self._stall_reported = stalled
            return first

    def note_scheduler_history_index(self, status: dict[str, bool | int]) -> None:
        with self._lock:
            self._scheduler_history_index = dict(status)

    # LLM: 保留原epoch展示键，新增单调起止及在途位供生产判定；字段同锁取样，dict字段返回副本。
    # 函数用途: 返回可直接并入心跳/状态载荷的扁平快照（副本）。
    def snapshot(self) -> dict:
        with self._lock:
            state = self._state_locked()
            return {
                "dispatcher_alive": state == "running",
                "dispatcher_state": state,
                "dispatcher_thread_ident": self._thread.ident if self._thread is not None else None,
                "dispatcher_started_at": self._started_at,
                "dispatcher_exited_at": self._exited_at,
                "dispatcher_exit_error": dict(self._exit_error),
                "last_dispatch_tick_started_at": self._tick_started_at,
                "last_dispatch_tick_at": self._tick_finished_at,
                "dispatch_tick_started_monotonic": self._tick_started_monotonic,
                "dispatch_tick_finished_monotonic": self._tick_finished_monotonic,
                "last_dispatch_scan_monotonic": self._last_dispatch_scan_monotonic,
                "dispatch_page_submitted_monotonic": self._dispatch_page_submitted,
                "dispatch_page_read_started_monotonic": self._dispatch_page_read_started,
                "dispatch_claim_started_monotonic": self._dispatch_claim_started,
                "dispatch_tick_inflight": self._tick_inflight,
                "dispatch_segment": self._dispatch_segment,
                "last_segment_ms": self._last_segment_ms,
                "max_segment_ms": self._max_segment_ms,
                "maintenance_lane_inflight_ms": {
                    name: max(0.0, (time.monotonic() - started) * 1000.0)
                    for name, started in self._lane_segment_started.items()
                },
                "maintenance_lane_last_ms": dict(self._lane_segment_ms),
                "last_dispatch_tick_dispatched": self._last_tick_dispatched,
                "dispatch_tick_count": self._tick_count,
                "dispatch_tick_errors": self._loop_errors.get("dispatcher", 0),
                "last_dispatch_tick_error": dict(self._last_loop_errors.get("dispatcher", {})),
                "loop_error_counts": dict(self._loop_errors),
                "loop_deferral_counts": dict(self._loop_deferrals),
                **({"scheduler_history_index": dict(self._scheduler_history_index),
                    "history_pending": not self._scheduler_history_index["complete"]}
                   if self._scheduler_history_index is not None else {}),
                "last_loop_errors": {loop: dict(record) for loop, record in self._last_loop_errors.items()},
                "loop_error_print_failures": self._print_failures,
                "last_loop_error_print_failure": dict(self._last_print_failure),
                "background_main_tick_started_monotonic": self._bg_tick_started_monotonic,
                "background_main_tick_finished_monotonic": self._bg_tick_finished_monotonic,
                "background_main_tick_inflight": self._bg_tick_inflight,
                "background_main_tick_count": self._bg_tick_count,
                "background_main_thread_ident": self._bg_thread.ident if self._bg_thread is not None else None,
                "background_main_state": self._background_main_state_locked(),
            }

    def _background_main_state_locked(self) -> str:
        if self._bg_thread is None:
            return "not_started"
        if self._bg_stopped:
            return "stopped"
        return "running" if self._bg_thread.is_alive() else "exited"

    # LLM: 线程存活用保存的 Thread.is_alive()：线程对象不会被复用，ident 会。锁内调用，不能再取锁。
    # 函数用途: 四态：not_started（没登记过）、exited（记了退出）、vanished（登记的线程已不在）、running。
    def _state_locked(self) -> str:
        if self._thread is None:
            return "not_started"
        if self._exited_at > 0:
            return "exited"
        if not self._thread.is_alive():
            return "vanished"
        return "running"


loop_health = GatewayLoopHealth()
