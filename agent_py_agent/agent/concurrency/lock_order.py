"""按物理锁身份检查当前线程的完整持有集；生产只计数，不授予业务权限。"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import traceback
import weakref
from bisect import bisect_left
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum

from ..observability.gateway_exec_stall import mark_wait, restore_wait


class LockLevel(IntEnum):
    CONVERSATION = 20
    # 60-TUI L40：owner 级子代理整批预留短事务；先于任何根创建锁（CG）获取，持 CG 时只可尝试。
    OWNER_CAPACITY = 25
    CG_BARRIER = 29
    CG = 30
    T = 40
    M = 50
    L = 60
    TASK_STORE = 70
    JSON_PATH = 80
    SQLITE = 90


class LockOrderViolation(RuntimeError):
    pass


_LOCAL = threading.local()
_STATS_LOCK = threading.Lock()
_STRICT = False
_COUNTS = {"acquisitions": 0, "tries": 0, "uncategorised": 0, "violations": 0, "handler_overruns": 0}
_THREAD_COUNTER_NAMES = ("acquisitions", "tries", "uncategorised")
_THREAD_COUNTERS: list = []
_LAST: dict = {}
_PATH_CATEGORY: ContextVar[tuple | None] = ContextVar("lockdep_path_category", default=None)


# 文件锁与线程锁分别每隔多少次加锁采集一次耗时。
_TIMING_SAMPLE_STRIDE = 16
_TIMING_UPPER_NS = (10_000, 50_000, 100_000, 500_000, 1_000_000, 5_000_000, 10_000_000,
                    50_000_000, 100_000_000, 500_000_000, 1_000_000_000, 5_000_000_000)
_TIMING_SHARDS = tuple((threading.Lock(), {}) for _ in range(8))
_TIMING_LEVELS = frozenset(LockLevel)
# 每个耗时分片最多记录的（锁级别, 类型）键数，超出的新键并入 OTHER。
_MAX_TIMING_KEYS_PER_SHARD_COUNT = 256
# 耗时标签的最大字符数，超长时截断保留尾部。
_MAX_TIMING_LABEL_CHARS = 48
# LLM: 每次取锁都量持锁时长，只有超过分布末两桶下沿（1 s，与分诊“持锁超 1 s”同一口径）才按调用点归因；
#   阈值取既有分布边界，不另设数值。归因行与分布共用分片锁和每片键数上限，只在慢路径写入。
_SLOW_HOLD_NS = _TIMING_UPPER_NS[-2]
_SLOW_HOLD_SHARDS = tuple({} for _ in _TIMING_SHARDS)
# 归因跳过的锁辅助模块：调用点取这些模块之外的第一帧（上下文管理器框架、本模块和通用文件锁封装）。
_PACKAGE_PREFIX = __name__.rpartition(".concurrency.")[0]
_HOLD_SITE_HELPER_MODULES = frozenset({
    "contextlib", __name__, f"{_PACKAGE_PREFIX}.common.json_io", f"{_PACKAGE_PREFIX}.gateway_parts.io",
})


def _lock_level_for_rank(level) -> LockLevel | None:
    """只把合法的 LockLevel 枚举或对应整型值纳入锁序比较，字符串域标签保持无序诊断。"""
    if isinstance(level, LockLevel):
        return level
    if type(level) is int and level in _TIMING_LEVELS:
        return LockLevel(level)
    return None


def _timing_level_label(level) -> str:
    """保留结构化域标签（严禁含原始文件名或路径），仅无有效标签时回退 UNCATEGORISED。"""
    rank = _lock_level_for_rank(level)
    if rank is not None:
        return rank.name
    if isinstance(level, str):
        cleaned = "".join(ch if (ch.isalnum() or ch in "_.:-") else "_" for ch in level.strip())
        if cleaned:
            return cleaned[:_MAX_TIMING_LABEL_CHARS]
    return "UNCATEGORISED"


def _classify_path_domain(path) -> str:
    """把未显式分级的路径锁归入有限的领域标签集，绝不暴露文件名、请求号或用户路径。"""
    from pathlib import Path

    p = path if isinstance(path, Path) else Path(path)
    parts = p.parts
    name = p.name
    if name.endswith((".sqlite3", ".sqlite", ".db")):
        return "DOMAIN:SQLITE_PROJECTION" if "projection_state" in parts else "DOMAIN:SQLITE_RUNTIME"
    if "input_receipts" in parts:
        return "DOMAIN:INPUT_RECEIPT_CURSOR" if ("state" in parts or name == "reconcile_cursor.json") else "DOMAIN:INPUT_RECEIPT"
    if "requests" in parts:
        if "terminal" in parts:
            return "DOMAIN:GW_TERMINAL"
        if "processing" in parts:
            return "DOMAIN:GW_PROCESSING"
        if "inbox" in parts:
            return "DOMAIN:GW_INBOX"
        if "done" in parts or "failed" in parts:
            return "DOMAIN:GW_ARCHIVE"
        if "chunks" in parts:
            return "DOMAIN:GW_CHUNKS"
        return "DOMAIN:GW_REQUESTS"
    if "projection_state" in parts:
        return "DOMAIN:GW_PROJECTION"
    if "control_ops" in parts or "control_operations" in parts:
        return "DOMAIN:GW_CONTROL"
    if "conversations" in parts:
        if name.endswith(".jsonl"):
            return "DOMAIN:CONV_TRANSCRIPT"
        if "threads" in parts or name in {"channel_bindings.json", "user_latest.json"}:
            return "DOMAIN:CONV_THREAD"
        # 任务链接、认领与目标三类目录分列静态标签，慢持锁才能分辨来自哪一类。
        if "tasks" in parts:
            return "DOMAIN:CONV_TASK"
        if "claims" in parts:
            return "DOMAIN:CONV_CLAIM"
        if "goals" in parts:
            return "DOMAIN:CONV_GOAL"
        if "guidance" in parts:
            return "DOMAIN:CONV_GUIDANCE"
        return "DOMAIN:CONV_OTHER"
    if "compact" in parts:
        return "DOMAIN:COMPACT"
    if "subagents" in parts or "runs" in parts:
        return "DOMAIN:SUBAGENT"
    if "scheduler" in parts:
        return "DOMAIN:SCHEDULER"
    if "memory" in parts:
        return "DOMAIN:MEMORY"
    if "archive" in parts:
        return "DOMAIN:ARCHIVE"
    if "gateway" in parts:
        return "DOMAIN:GATEWAY_OTHER"
    return "DOMAIN:JSON_OTHER"


def lock_wait_start(kind: str = "thread") -> int | None:
    """按线程固定频率抽样分布；未命中返回 0，调用方仍记取得时刻，供每次取锁的慢持锁判定。"""
    if kind == "file":
        index = getattr(_LOCAL, "file_sample_index", 0)
        _LOCAL.file_sample_index = (index + 1) % _TIMING_SAMPLE_STRIDE
    else:
        index = getattr(_LOCAL, "thread_sample_index", 0)
        _LOCAL.thread_sample_index = (index + 1) % _TIMING_SAMPLE_STRIDE
    return time.monotonic_ns() if index == 0 else 0


@dataclass
class _TimingDistribution:
    counts: list[int] = field(default_factory=lambda: [0] * (len(_TIMING_UPPER_NS) + 1))
    total_ns: int = 0
    maximum_ns: int = 0

    def observe(self, duration_ns: int) -> None:
        self.counts[bisect_left(_TIMING_UPPER_NS, duration_ns)] += 1
        self.total_ns += duration_ns
        self.maximum_ns = max(self.maximum_ns, duration_ns)

    def merge(self, other: _TimingDistribution) -> None:
        self.counts = [left + right for left, right in zip(self.counts, other.counts, strict=True)]
        self.total_ns += other.total_ns
        self.maximum_ns = max(self.maximum_ns, other.maximum_ns)

    def report(self) -> dict:
        return {"samples": sum(self.counts), "counts": self.counts,
                "total_ns": self.total_ns, "max_ns": self.maximum_ns}


def record_lock_timing(level, kind: str, started_at: int | None, acquired_at: int | None) -> None:
    """记录固定锁层的采样，未取到的闸单列，诊断不参与授权。"""
    if started_at is None or kind not in ("thread", "file"):
        return
    ended_at = time.monotonic_ns()
    # 快路径只做一次比较、不写共享对象；超阈值的持锁才进慢路径按调用点计数。
    if acquired_at is not None and ended_at - acquired_at > _SLOW_HOLD_NS:
        _record_slow_hold(level, kind, ended_at - acquired_at)
    if not started_at:
        return
    label = _timing_level_label(level)
    key = (label, kind)
    guard, rows = _TIMING_SHARDS[threading.get_native_id() % len(_TIMING_SHARDS)]
    with guard:
        distributions = rows.get(key)
        if distributions is None:
            if len(rows) >= _MAX_TIMING_KEYS_PER_SHARD_COUNT:
                key = ("OTHER", kind)
                distributions = rows.get(key)
            if distributions is None:
                distributions = rows[key] = (_TimingDistribution(), _TimingDistribution(), _TimingDistribution())
        wait, hold, failed_wait = distributions
        if acquired_at is None:
            failed_wait.observe(max(0, ended_at - started_at))
        else:
            wait.observe(max(0, acquired_at - started_at))
            hold.observe(max(0, ended_at - acquired_at))


# LLM: 调用点在本线程内用 sys._getframe 取（不遍历其它线程的帧）；只留模块末段、函数名与行号，绝不含文件路径或动态 ID。
#   归因行沿分布同一分片锁写入，每片键数超上限时折叠到 OTHER，标签总基数受静态代码位置约束。
# 函数用途: 把一次超阈值的持锁按 (标签, 种类, 调用点) 计数、累计时长并记最大值。
def _record_slow_hold(level, kind: str, hold_ns: int) -> None:
    key = (_timing_level_label(level), kind, _hold_caller_site())
    shard = threading.get_native_id() % len(_TIMING_SHARDS)
    guard, _rows = _TIMING_SHARDS[shard]
    slow_rows = _SLOW_HOLD_SHARDS[shard]
    with guard:
        entry = slow_rows.get(key)
        if entry is None:
            if len(slow_rows) >= _MAX_TIMING_KEYS_PER_SHARD_COUNT:
                key = ("OTHER", kind, "OTHER")
                entry = slow_rows.get(key)
            if entry is None:
                entry = slow_rows[key] = [0, 0, 0]
        entry[0] += 1
        entry[1] += hold_ns
        entry[2] = max(entry[2], hold_ns)


# 函数用途: 返回锁辅助模块之外第一帧的 “模块末段:函数:行号”；超出标签字符上限时从左侧截去模块字符，函数名与行号保持完整。
def _hold_caller_site() -> str:
    frame = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") in _HOLD_SITE_HELPER_MODULES:
        frame = frame.f_back
    if frame is None:
        return "UNKNOWN"
    module = str(frame.f_globals.get("__name__") or "").rpartition(".")[2]
    site = "".join(ch if (ch.isalnum() or ch in "_.:-") else "_" for ch in f"{module}:{frame.f_code.co_name}")
    suffix = f":{frame.f_lineno or 0}"
    return site[-(_MAX_TIMING_LABEL_CHARS - len(suffix)):] + suffix


def _lock_timing_snapshot() -> dict:
    merged = {}
    slow = {}
    for (guard, rows), slow_rows in zip(_TIMING_SHARDS, _SLOW_HOLD_SHARDS, strict=True):
        with guard:
            for key, distributions in rows.items():
                if key not in merged:
                    merged[key] = (_TimingDistribution(), _TimingDistribution(), _TimingDistribution())
                for target, source in zip(merged[key], distributions, strict=True):
                    target.merge(source)
            for key, (count, total_ns, maximum_ns) in slow_rows.items():
                entry = slow.setdefault(key, [0, 0, 0])
                entry[0] += count
                entry[1] += total_ns
                entry[2] = max(entry[2], maximum_ns)
    return {"sample_stride": _TIMING_SAMPLE_STRIDE, "bucket_upper_ns": _TIMING_UPPER_NS,
            "rows": [{"level": level, "kind": kind, "wait": wait.report(), "hold": hold.report(),
                      "failed_wait": failed_wait.report()}
                     for (level, kind), (wait, hold, failed_wait) in sorted(merged.items())],
            "slow_hold_threshold_ns": _SLOW_HOLD_NS,
            "slow_holds": [{"level": level, "kind": kind, "site": site, "count": count,
                            "total_ns": total_ns, "max_ns": maximum_ns}
                           for (level, kind, site), (count, total_ns, maximum_ns) in sorted(slow.items())]}


@contextmanager
def path_category(path, level):
    """只为这一个物理路径提供分类，不另取锁，也不影响嵌套的其它JSON路径。"""
    token = _PATH_CATEGORY.set((str(path.absolute()), level))
    try:
        yield
    finally:
        _PATH_CATEGORY.reset(token)


def category_for_path(path, category):
    selected = _PATH_CATEGORY.get()
    if category is None and selected is not None and str(path.absolute()) == selected[0]:
        return selected[1]
    if category is not None:
        return category
    return _classify_path_domain(path)


@dataclass
class HeldLock:
    lock_id: int
    level: LockLevel | None
    try_acquire: bool
    stack: tuple[str, ...] = ()
    yielded: list[bool] = field(default_factory=lambda: [False])
    yield_check: object = None


def configure(strict: bool) -> None:
    """严格模式仅由测试显式设置；切换模式不清掉已发生的违反。"""
    global _STRICT
    _STRICT = bool(strict)


def is_strict() -> bool:
    return _STRICT


def note_handler_overrun() -> None:
    with _STATS_LOCK:
        _COUNTS["handler_overruns"] += 1
    if _STRICT:
        raise LockOrderViolation("conversation mailbox handler exceeded its budget")


def reset_for_tests() -> None:
    """仅供反例测试隔离；插件不在用例之间重置累计诊断。"""
    global _LAST
    configure(strict=False)
    _LOCAL.held = []
    _LOCAL.file_sample_index = _LOCAL.thread_sample_index = 0
    for (guard, rows), slow_rows in zip(_TIMING_SHARDS, _SLOW_HOLD_SHARDS, strict=True):
        with guard:
            rows.clear()
            slow_rows.clear()
    with _STATS_LOCK:
        for name in _COUNTS:
            _COUNTS[name] = 0
        for _ref, counters in _THREAD_COUNTERS:
            counters[:] = [0, 0, 0]
        _LAST = {}


def held_locks() -> tuple[HeldLock, ...]:
    return tuple(getattr(_LOCAL, "held", ()))


def _stack() -> tuple[str, ...]:
    # 诊断只保留函数和行号，绝不暴露文件路径、锁路径或局部内容。
    return tuple(f"{frame.name}:{frame.lineno}" for frame in traceback.extract_stack()[:-1])


def _violation(reason: str, level, held: HeldLock | None = None) -> None:
    global _LAST
    rank = _lock_level_for_rank(level)
    detail = {"reason": reason, "level": int(rank) if rank is not None else None,
              "held_level": int(held.level) if held is not None and held.level is not None else None,
              "acquire_stack": _stack(), "held_stack": held.stack if held is not None else ()}
    with _STATS_LOCK:
        _COUNTS["violations"] += 1
        _LAST = detail
    if _STRICT:
        raise LockOrderViolation(str(detail))


def check_order(level, lock_id: int, *, try_acquire: bool) -> None:
    rank = _lock_level_for_rank(level)
    if try_acquire or rank is None:
        return
    entries = held_locks()
    if any(entry.lock_id == lock_id for entry in entries):
        return
    other = max((entry for entry in entries if entry.level is not None),
                key=lambda entry: entry.level, default=None)
    if other is not None and rank <= other.level:
        _violation("blocking_lock_order", rank, other)


def note_acquired(level, lock_id: int, *, try_acquire: bool) -> None:
    rank = _lock_level_for_rank(level)
    check_order(rank, lock_id, try_acquire=try_acquire)
    entries = getattr(_LOCAL, "held", None)
    if entries is None:
        entries = _LOCAL.held = []
    entry = HeldLock(lock_id, rank, try_acquire, _stack() if _STRICT else ())
    if _STRICT:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            if asyncio.current_task() is not None:
                entry.yield_check = loop.call_soon(entry.yielded.__setitem__, 0, True)
    entries.append(entry)
    # 3.14t：每次取锁都抢全局统计锁会形成护送；改为线程自有计数，快照时再汇总。
    counters = getattr(_LOCAL, "counters", None)
    if counters is None:
        counters = _register_thread_counters()
    counters[0] += 1
    counters[1] += int(try_acquire)
    counters[2] += int(rank is None)


def note_released(lock_id: int) -> None:
    entries = getattr(_LOCAL, "held", [])
    for index in range(len(entries) - 1, -1, -1):
        if entries[index].lock_id == lock_id:
            entry = entries.pop(index)
            if entry.yield_check is not None:
                entry.yield_check.cancel()
            if entry.yielded[0]:
                _violation("lock_held_across_await", entry.level, entry)
            return


# LLM: 每线程一份 [acquisitions, tries, uncategorised]，只由本线程递增；登记表持线程弱引用，
#   线程退出后其计数在下次登记或快照时并入 _COUNTS，登记表不随线程流失无界增长。
# 函数用途: 为当前线程登记并返回其取锁计数器。
def _register_thread_counters() -> list[int]:
    counters = _LOCAL.counters = [0, 0, 0]
    with _STATS_LOCK:
        _fold_dead_thread_counters_locked()
        _THREAD_COUNTERS.append((weakref.ref(threading.current_thread()), counters))
    return counters


# 函数用途: 在统计锁内把已退出线程的计数并入总数并移出登记表。
def _fold_dead_thread_counters_locked() -> None:
    alive = []
    for ref, counters in _THREAD_COUNTERS:
        thread = ref()
        if thread is not None and thread.is_alive():
            alive.append((ref, counters))
            continue
        for name, value in zip(_THREAD_COUNTER_NAMES, counters, strict=True):
            _COUNTS[name] += value
    _THREAD_COUNTERS[:] = alive


def lockdep_snapshot() -> dict:
    with _STATS_LOCK:
        _fold_dead_thread_counters_locked()
        totals = dict(_COUNTS)
        for _ref, counters in _THREAD_COUNTERS:
            for name, value in zip(_THREAD_COUNTER_NAMES, counters, strict=True):
                totals[name] += value
        violations = dict(_LAST)
    return {**totals, "last_violations": violations, "timing": _lock_timing_snapshot()}


@contextmanager
def ordered_lock(level, lock_obj, *, blocking=True, deadline_s=None, observed_path=None):
    # 严格模式先检查再等待，避免测试先真的死锁；生产只对成功获取计数。
    try_acquire = not blocking and deadline_s is None
    if _STRICT:
        check_order(level, id(lock_obj), try_acquire=try_acquire)
    started_at = lock_wait_start()
    acquired_at = None
    acquired = tracked = False
    try:
        token = mark_wait("json.thread" if observed_path is not None else "ordered.thread", level, observed_path,
                          context_manager=True)
        try:
            if deadline_s is None:
                acquired = lock_obj.acquire(blocking=blocking)
            else:
                remaining = deadline_s - time.monotonic()
                acquired = remaining > 0 and lock_obj.acquire(timeout=min(remaining, threading.TIMEOUT_MAX))
        finally:
            restore_wait(token)
        if acquired:
            acquired_at = time.monotonic_ns() if started_at is not None else None
            note_acquired(level, id(lock_obj), try_acquire=try_acquire)
            tracked = True
        yield acquired
    finally:
        try:
            if acquired:
                try:
                    if tracked:
                        note_released(id(lock_obj))
                finally:
                    lock_obj.release()
        finally:
            record_lock_timing(level, "thread", started_at, acquired_at)
