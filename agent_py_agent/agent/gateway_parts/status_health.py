from __future__ import annotations

# LLM: /status 的 health 段（S0-5）。每次读只取轻量事实：池账本、每库连接状态与借出时长、准入/写等待直方图、
#   停泊数与唤醒来源、SSE 数、线程出生数、GC 直方图、维护域进展。按类清点 FD 与 WAL 大小的成本与 FD 数成正比，
#   交给后台 ReadView 每 10 秒最多刷新一次，请求线程从不扫 FD；FD 斜率也在后台按样本序列计算。
#   状态页公开，库路径只给文件名加 8 位摘要，每库明细只列负载最高的前几个。
#   收尾水位来自 S1-3 的 due 账索引与计数；stop 水位来自 S1-4 的停止义务索引与收敛计数。
# 模块用途: 汇总常开的轻量健康观测，供 /status 读取。
import hashlib
import os
import threading
from collections import deque

from ..concurrency.lock_order import _lock_timing_snapshot
from ..io import sqlite_pool
from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES
from ..observability import gc_pause_meter, health_metrics
from .http_lanes import http_lane_status
from .loop_health import loop_health
from .read_views import ReadView
from .stop_convergence import stop_watermark
from .terminal_closeout_due import closeout_watermark

# FD 按类清点与 WAL 大小的刷新间隔（秒）。
HEALTH_SAMPLE_REFRESH_SECONDS = 10.0
# WAL 只列出最大的这么多个库。
HEALTH_WAL_TOP_COUNT = 5
# 每库连接明细只列出负载最高的这么多个库。
HEALTH_SQLITE_TOP_COUNT = 8
# FD 占可用上限达到这个百分比时告警。
FD_ALARM_PERCENT = 70
# FD 斜率最多保留这么多个后台样本（10 秒一个，约 5 分钟）。
HEALTH_FD_TREND_SAMPLE_COUNT = 30
# 至少有这么多个样本且逐个严格上升，才判定 FD 单调上升。
HEALTH_FD_TREND_MIN_COUNT = 6

_VIEW_LOCK = threading.Lock()
_VIEW: ReadView | None = None
# 后台样本序列 (单调时刻, FD 总数)；只在 ReadView 的串行刷新线程里追加。
_FD_SAMPLES: deque[tuple[float, int]] = deque(maxlen=HEALTH_FD_TREND_SAMPLE_COUNT)


def _label(path: object) -> str:
    text = str(path)
    return f"{os.path.basename(text)}#{hashlib.blake2s(text.encode('utf-8'), digest_size=4).hexdigest()}"


# 函数用途: 返回派生用的可用 FD 上限（容量画像的 usable；未初始化时退回软限）。
def usable_fd_limit(soft_limit):
    from ..common.capacity_profile import capacity_profile_status

    profile = capacity_profile_status()
    nofile = (profile or {}).get("inputs", {}).get("nofile", {})
    return nofile.get("usable") or soft_limit


# 函数用途: 记下一次 FD 总数并返回样本窗口内的每分钟斜率与是否单调上升。
def _fd_trend(total) -> dict:
    if total is not None:
        _FD_SAMPLES.append((health_metrics.monotonic(), int(total)))
    samples = list(_FD_SAMPLES)
    if len(samples) < 2 or samples[-1][0] <= samples[0][0]:
        return {"samples": len(samples), "window_seconds": None, "per_minute": None, "rising": False}
    elapsed = samples[-1][0] - samples[0][0]
    rising = len(samples) >= HEALTH_FD_TREND_MIN_COUNT and all(
        later[1] > earlier[1] for earlier, later in zip(samples, samples[1:], strict=False))
    return {"samples": len(samples), "window_seconds": round(elapsed, 3),
            "per_minute": round((samples[-1][1] - samples[0][1]) * 60.0 / elapsed, 2), "rising": rising}


# LLM: 在 ReadView 的后台刷新线程里运行；只读，不回收、不开连接。
# 函数用途: 清点 FD（按类）与斜率、每库连接数（含池外受管连接）与 WAL 大小。
def _sample() -> tuple[dict, str]:
    budget = sqlite_pool.connection_budget_snapshot()
    fds = budget["fds"]
    total, usable = fds.get("total"), usable_fd_limit(fds.get("soft_limit"))
    percent = round(total * 100.0 / usable, 2) if total is not None and usable else None
    by_db = budget["sqlite"]["by_db"]
    wal = []
    for path in by_db:
        try:
            wal.append((os.stat(str(path) + "-wal").st_size, str(path)))
        except OSError:
            continue
    wal.sort(reverse=True)
    busiest = sorted(by_db.items(), key=lambda item: -(item[1]["in_use"] + item[1]["idle"]))
    return {
        "fds": {"total": total, "soft_limit": fds.get("soft_limit"), "usable": usable, "usage_percent": percent,
                "alarm": percent is not None and percent >= FD_ALARM_PERCENT,
                "by_kind": dict(fds.get("by_kind") or {}), "trend": _fd_trend(total)},
        "sqlite_connections": {"total": budget["sqlite"]["total"],
                               "top": {_label(path): counts for path, counts in busiest[:HEALTH_SQLITE_TOP_COUNT]}},
        # 超过回绕截断上限说明 WAL 长时间没能回绕（常见于长读者）；同库最老借出见 sqlite.top 的 oldest_lease_seconds。
        "wal_bytes_top": [{"db": _label(path), "bytes": size, "alarm": size > SQLITE_JOURNAL_SIZE_LIMIT_BYTES}
                          for size, path in wal[:HEALTH_WAL_TOP_COUNT]],
    }, "complete"


def _sample_view() -> ReadView:
    global _VIEW
    with _VIEW_LOCK:
        if _VIEW is None:
            _VIEW = ReadView("status_health", refresh_interval_seconds=HEALTH_SAMPLE_REFRESH_SECONDS)
        return _VIEW


def _gc_summary() -> dict:
    snapshot = gc_pause_meter.snapshot()
    buckets, count = snapshot.get("buckets", {}), snapshot.get("count", 0)
    p99, running = None, 0
    for name, value in buckets.items():
        running += value
        if count and running >= count * 0.99:
            p99 = name
            break
    return {**snapshot, "p99_bucket": p99}


# LLM: ledger_hold 是账本锁内的墙钟时长（每次持锁都记）；ledger_hold_cpu 是同一窗口里本线程的 CPU 时长
#   （S3-11e，按 1/N 次持锁采样，计数约为前者的 1/N），两者都按 reserve / release 分组。
# 函数用途: 汇总每库连接状态：总计、预约加排队最多的前几个库与全局最久借出时长。
def _sqlite_summary() -> dict:
    light = sqlite_pool.sqlite_health_snapshot()
    by_db = light["by_db"]
    totals = {"databases": len(by_db)}
    for key in ("reserved", "in_use", "idle", "closing", "queued"):
        totals[key] = sum(row[key] for row in by_db.values())
    busiest = sorted(by_db.items(), key=lambda item: (-(item[1]["reserved"] + item[1]["queued"] + item[1]["closing"]),
                                                      -item[1]["oldest_lease_seconds"], -item[1]["in_use"]))
    return {
        "totals": totals,
        "oldest_lease_seconds": max((row["oldest_lease_seconds"] for row in by_db.values()), default=0.0),
        "top": {_label(path): row for path, row in busiest[:HEALTH_SQLITE_TOP_COUNT]},
        "ledger": {key: value for key, value in light["ledger"].items() if key != "sqlite_cached_by_db"},
        "admission_wait": health_metrics.SQLITE_WAIT.snapshot(),
        "write_wait": health_metrics.SQLITE_WRITE_WAIT.snapshot(),
        # S5-10：按物理库的最近窗口写等待与写持有，写等待 p95 最高的前几个库。
        "write_wait_by_db": _write_by_db(),
        "writer_guard_by_db": _write_by_db(guard=True),
        "admission": health_metrics.SQLITE_ADMISSION.snapshot(),
        "ledger_hold": health_metrics.SQLITE_LEDGER_HOLD.snapshot(),
        "ledger_hold_cpu": health_metrics.SQLITE_LEDGER_HOLD_CPU.snapshot(),
        "limits": light["limits"],
    }


# LLM: S5-10：读两张窗口直方图各一次（O(库 × 槽 × 桶)，库数有上限），按窗口写等待 p95、再按次数排序取前几个；
#   库名只给文件名加 8 位摘要（other 为超出跟踪上限的合并行）。hold 只在提交点能廉价界定的写路径上有值，否则为 null。
# 函数用途: 返回写等待最重的前几个物理库的最近窗口写等待与写持有分布。
def _write_by_db(*, guard: bool = False) -> dict:
    wait = health_metrics.SQLITE_WRITER_GUARD_WAIT if guard else health_metrics.SQLITE_DB_WRITE_WAIT
    hold = health_metrics.SQLITE_WRITER_GUARD_HOLD if guard else health_metrics.SQLITE_DB_WRITE_HOLD
    waits, holds = wait.snapshot(), hold.snapshot()
    refused = health_metrics.SQLITE_WRITER_GUARD_REFUSED.snapshot() if guard else {}
    paths = waits.keys() | refused.keys()
    def rank(path):
        samples = [rows[path] for rows in (waits, refused) if path in rows]
        return (-max(row["p95_ms"] or 0.0 for row in samples), -sum(row["count"] for row in samples), path)

    top = {}
    for path in sorted(paths, key=rank)[:HEALTH_SQLITE_TOP_COUNT]:
        row = {"wait": waits.get(path), "hold": holds.get(path)}
        if guard:
            row["failed_wait"] = refused.get(path)
        top[path if path == health_metrics.OVERFLOW_LABEL else _label(path)] = row
    return {"window_seconds": wait.window_seconds, "tracked": len(paths), "top": top}


# 函数用途: 返回停泊唤醒来源的计数与占比（变更 / 超时 / 断开 / 虚假）。
def _wake_summary() -> dict:
    wakes = health_metrics.PARKED_WAKES.snapshot()
    total = sum(wakes.values())
    return {"counts": wakes,
            "ratio": {label: round(value / total, 4) for label, value in wakes.items()} if total else {}}


# LLM: S5-5 起 http.lanes 给各车道的排队深度与最近窗口等待分布（读成本 O(车道 × 桶)）。
# 函数用途: 汇总 /status 的 health 段。
def status_health(server) -> dict:
    snapshot, meta = _sample_view().read("process", _sample, wait_first=False)
    sampled = dict(snapshot.data) if snapshot is not None else {}
    deferred = getattr(getattr(server, "server", None), "_deferred", None)
    stream_pool = getattr(server, "business_stream_pool", None)
    lanes = loop_health.snapshot()
    return {
        "sampled": {"state": meta.get("state"), "published_at": meta.get("published_at"),
                    "refresh_seconds": HEALTH_SAMPLE_REFRESH_SECONDS, **sampled},
        "sqlite": _sqlite_summary(),
        "lock_timing": _lock_timing_snapshot(),
        "http": {
            "parked": deferred.parked_count() if deferred is not None else None,
            "parked_wakes": _wake_summary(),
            "parked_notice_hints": health_metrics.PARKED_NOTICE_HINTS.snapshot(),
            "sse_active": stream_pool.active_count if stream_pool is not None else None,
            # S5-5：各车道工作线程、当前排队数、最近窗口排队等待 p50/p95/max 与累计过期/拒绝数。
            "lanes": http_lane_status(getattr(server, "server", None)),
        },
        "runtime": {"threads": health_metrics.thread_snapshot(), "gc": _gc_summary(),
                    "execution": health_metrics.health_provider_snapshot("execution")},
        "maintenance": {"domains": health_metrics.MAINTENANCE.snapshot(),
                        "owner_deferred": health_metrics.MAINTENANCE_OWNER_DEFERRED.snapshot(),
                        "lane_inflight_ms": lanes.get("maintenance_lane_inflight_ms", {}),
                        "lane_last_ms": lanes.get("maintenance_lane_last_ms", {})},
        "closeout": closeout_watermark(),
        "stop": stop_watermark(),
        "caches": health_metrics.health_provider_snapshot("caches"),
        "subprocess_admission": {
            "counts": health_metrics.SUBPROCESS_ADMISSION.snapshot(),
            "wait": health_metrics.SUBPROCESS_ADMISSION_WAIT.snapshot(),
            "details": health_metrics.health_provider_snapshot("subprocess_admission"),
        },
    }
