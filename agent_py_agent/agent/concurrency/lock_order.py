"""按物理锁身份检查当前线程的完整持有集；生产只计数，不授予业务权限。"""
from __future__ import annotations

import asyncio
import threading
import traceback
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import IntEnum


class LockLevel(IntEnum):
    CONVERSATION = 20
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
    return selected[1] if category is None and selected is not None and str(path.absolute()) == selected[0] else category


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
    detail = {"reason": reason, "level": int(level) if level is not None else None,
              "held_level": int(held.level) if held is not None and held.level is not None else None,
              "acquire_stack": _stack(), "held_stack": held.stack if held is not None else ()}
    with _STATS_LOCK:
        _COUNTS["violations"] += 1
        _LAST = detail
    if _STRICT:
        raise LockOrderViolation(str(detail))


def check_order(level, lock_id: int, *, try_acquire: bool) -> None:
    if try_acquire or level is None:
        return
    entries = held_locks()
    if any(entry.lock_id == lock_id for entry in entries):
        return
    other = max((entry for entry in entries if entry.level is not None),
                key=lambda entry: entry.level, default=None)
    if other is not None and level <= other.level:
        _violation("blocking_lock_order", level, other)


def note_acquired(level, lock_id: int, *, try_acquire: bool) -> None:
    check_order(level, lock_id, try_acquire=try_acquire)
    entries = getattr(_LOCAL, "held", None)
    if entries is None:
        entries = _LOCAL.held = []
    entry = HeldLock(lock_id, level, try_acquire, _stack() if _STRICT else ())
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
    counters[2] += int(level is None)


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
        return {**totals, "last_violations": dict(_LAST)}


@contextmanager
def ordered_lock(level, lock_obj, *, blocking=True):
    # 严格模式先检查再等待，避免测试先真的死锁；生产只对成功获取计数。
    if _STRICT:
        check_order(level, id(lock_obj), try_acquire=not blocking)
    acquired = lock_obj.acquire(blocking=blocking)
    tracked = False
    try:
        if acquired:
            note_acquired(level, id(lock_obj), try_acquire=not blocking)
            tracked = True
        yield acquired
    finally:
        if acquired:
            try:
                if tracked:
                    note_released(id(lock_obj))
            finally:
                lock_obj.release()
