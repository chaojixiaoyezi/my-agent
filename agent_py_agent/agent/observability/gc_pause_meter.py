# LLM: gc.callbacks 的 start/stop 在触发回收的线程里成对调用，且同一时刻只有一次回收在进行（解释器的 collecting 标志串行化），
#   所以回调内不取锁：取锁会让“持锁线程分配内存→触发回收→回调再取同一把锁”自锁。读方只对 deque 做一次 tuple 快照。
#   时钟在导入时绑定原函数：回收可能发生在任何代码里，回调不能消费别处替换过的 time.monotonic（测试常用有限序列替身）。
#   自由线程运行时的回收会停下所有线程，所以“某段时间内的停顿”按进程算，与发起线程无关。只计量，不改阈值、不调用 gc.freeze。
#   代别取回调 info 里解释器报告的 generation：3.14 的增量回收报 1、显式 gc.collect() 报 2；3.14t 的自动回收每次都扫全堆，
#   却报 0。所以“慢”按停顿时长和 2 代两条认：慢停顿另存一份最近记录（同为 (起, 止) 二元组），大量小回收挤出
#   最近记录后，较长窗口里的慢停顿仍能被 pause_ms_between 计入。
# 模块用途: 进程级 GC 停顿计量，供模型调用 stages_ms.gc_pause_ms 与诊断快照读取（S7 / L-09）。
"""Process-wide stop-the-world GC pause meter."""
from __future__ import annotations

import gc
from collections import deque
from sys import is_finalizing
from time import monotonic as _monotonic

# 只保留最近这么多次回收的单调起止时刻，足够覆盖一次模型请求的准备窗口；更早的停顿只留在累计和直方图里。
_RECENT_PAUSE_LIMIT_COUNT = 512
# 直方图各档上界（毫秒），超过最后一档计入溢出档；大堆上的全量回收可达数秒，档位延伸到 10 秒。
_PAUSE_BUCKET_BOUNDS_MS = (1.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0, 2500.0, 5000.0, 10000.0)
# 慢停顿下限（毫秒）：达到它的回收另存一份最近记录（2 代回收无论长短也存），不被大量小回收挤出。
_SLOW_PAUSE_MIN_MS = 100.0

_recent: deque[tuple[float, float]] = deque(maxlen=_RECENT_PAUSE_LIMIT_COUNT)
# 慢停顿与 2 代停顿的最近记录，条数上限与 _recent 相同。
_slow_recent: deque[tuple[float, float]] = deque(maxlen=_RECENT_PAUSE_LIMIT_COUNT)
_buckets = [0] * (len(_PAUSE_BUCKET_BOUNDS_MS) + 1)
_state = {"installed": False, "started_at": None, "count": 0, "total_seconds": 0.0, "max_seconds": 0.0}
# 按代累计 [次数, 总秒数, 最大秒数]；键在导入时固定，回调只改列表元素，读方迭代时字典大小不变。
_by_generation: dict[int, list] = {0: [0, 0.0, 0.0], 1: [0, 0.0, 0.0], 2: [0, 0.0, 0.0]}


# LLM: 回调必须极小且不抛异常；没有成对 start 的 stop（安装发生在回收中途）直接忽略。
#   代别不是 0/1/2 的整数时只记总账，不记分代账。
# 函数用途: 记录一次回收的单调起止时刻、累计耗时、所属直方图档与分代累计。
def _on_gc(phase: str, info: dict, *, interpreter_finalizing=is_finalizing) -> None:
    # 解释器清理模块时仍可触发回调，已清除的计量状态不能再读取。
    if interpreter_finalizing():
        return
    now = _monotonic()
    if phase == "start":
        _state["started_at"] = now
        return
    started, _state["started_at"] = _state["started_at"], None
    if started is None or now < started:
        return
    pause = now - started
    entry = (started, now)
    _recent.append(entry)
    _state["count"] += 1
    _state["total_seconds"] += pause
    _state["max_seconds"] = max(_state["max_seconds"], pause)
    millis = pause * 1000.0
    _buckets[next((index for index, bound in enumerate(_PAUSE_BUCKET_BOUNDS_MS) if millis <= bound),
                  len(_PAUSE_BUCKET_BOUNDS_MS))] += 1
    generation = info.get("generation")
    row = _by_generation.get(generation) if type(generation) is int else None
    if row is not None:
        row[0] += 1
        row[1] += pause
        if pause > row[2]:
            row[2] = pause
    if generation == 2 or millis >= _SLOW_PAUSE_MIN_MS:
        _slow_recent.append(entry)


# LLM: 幂等；首次调用之前的停顿不会补记。
# 函数用途: 在本进程登记一次 GC 停顿回调。
def install() -> None:
    if _state["installed"]:
        return
    _state["installed"] = True
    gc.callbacks.append(_on_gc)


# LLM: 按与 [started, finished] 的重叠部分求和；未安装或窗口无效时返回 None（未知，不是零）。
#   自由线程运行时快照可能撞上别的线程的回收回调正在追加，deque 报“迭代中被修改”时同样如实返回未知；
#   不改用 _recent.copy()，它在高频回收下拖慢吞吐。
#   _recent 按发生顺序保存最近的全部回收，所以慢记录里起点不早于 _recent 最早一条的停顿必然已在 _recent 里；
#   只补起点更早（已被挤出 _recent）的慢停顿，同一次回收不会算两遍。
# 函数用途: 返回某段单调时间窗口内整个进程的 GC 停顿毫秒数。
def pause_ms_between(started: float, finished: float) -> float | None:
    if not _state["installed"] or not finished > started > 0.0:
        return None
    try:
        recent = tuple(_recent)
        slow = tuple(_slow_recent)
    except RuntimeError:
        return None
    oldest = recent[0][0] if recent else finished
    evicted = tuple(entry for entry in slow if entry[0] < oldest)
    total = sum(max(0.0, min(end, finished) - max(begin, started))
                for begin, end in evicted + recent if end > started and begin < finished)
    return round(total * 1000.0, 3)


# 函数用途: 返回累计次数、总/最大停顿、直方图和分代累计，供诊断读取。
def snapshot() -> dict:
    bounds = [f"le_{bound:g}ms" for bound in _PAUSE_BUCKET_BOUNDS_MS] + [f"gt_{_PAUSE_BUCKET_BOUNDS_MS[-1]:g}ms"]
    return {"installed": _state["installed"], "count": _state["count"],
            "total_ms": round(_state["total_seconds"] * 1000.0, 3), "max_ms": round(_state["max_seconds"] * 1000.0, 3),
            "buckets": dict(zip(bounds, list(_buckets), strict=True)),
            "by_generation": {f"gen{generation}": {"count": row[0], "total_ms": round(row[1] * 1000.0, 3),
                                                   "max_ms": round(row[2] * 1000.0, 3)}
                              for generation, row in _by_generation.items()}}
