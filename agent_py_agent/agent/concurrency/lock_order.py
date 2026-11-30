"""按物理锁身份检查当前线程的完整持有集；生产只计数，不授予业务权限。"""
from __future__ import annotations

import asyncio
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
_MAX_TIMING_KEYS_PER_SHARD = 256
_MAX_TIMING_LABEL_CHARS = 48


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
        if "tasks" in parts or "claims" in parts or "goals" in parts:
            return "DOMAIN:CONV_TASK"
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
    """按线程固定频率抽样，只在样本命中时读取单调时钟。"""
    if kind == "file":
        index = getattr(_LOCAL, "file_sample_index", 0)
        _LOCAL.file_sample_index = (index + 1) % _TIMING_SAMPLE_STRIDE
    else:
        index = getattr(_LOCAL, "thread_sample_index", 0)
        _LOCAL.thread_sample_index = (index + 1) % _TIMING_SAMPLE_STRIDE
    return time.monotonic_ns() if index == 0 else None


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
    label = _timing_level_label(level)
    key = (label, kind)
    guard, rows = _TIMING_SHARDS[threading.get_native_id() % len(_TIMING_SHARDS)]
    with guard:
        distributions = rows.get(key)
        if distributions is None:
            if len(rows) >= _MAX_TIMING_KEYS_PER_SHARD:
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


def _lock_timing_snapshot() -> dict:
    merged = {}
    for guard, rows in _TIMING_SHARDS:
        with guard:
            for key, distributions in rows.items():
                if key not in merged:
                    merged[key] = (_TimingDistribution(), _TimingDistribution(), _TimingDistribution())
                for target, source in zip(merged[key], distributions, strict=True):
                    target.merge(source)
    return {"sample_stride": _TIMING_SAMPLE_STRIDE, "bucket_upper_ns": _TIMING_UPPER_NS,
            "rows": [{"level": level, "kind": kind, "wait": wait.report(), "hold": hold.report(),
                      "failed_wait": failed_wait.report()}
                     for (level, kind), (wait, hold, failed_wait) in sorted(merged.items())]}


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
    for guard, rows in _TIMING_SHARDS:
        with guard:
            rows.clear()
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
