"""存储通道的共用预算与轮次计量。"""

from datetime import UTC, datetime, timedelta
from typing import Literal

from ..settings.defaults import (
    DEFAULT_RETENTION_SCAN_SLICE_BYTES,
    DEFAULT_RETENTION_SCAN_SLICE_ENTRIES,
    DEFAULT_RETENTION_SCAN_SLICE_MS,
)

# 每个存储通道单拍最多检查的候选条数。
STORAGE_LANE_SLICE_ENTRIES = DEFAULT_RETENTION_SCAN_SLICE_ENTRIES
# 每个存储通道单拍最多读取的字节数。
STORAGE_LANE_SLICE_BYTES = DEFAULT_RETENTION_SCAN_SLICE_BYTES
# 每个存储通道单拍墙钟预算毫秒数。
STORAGE_LANE_SLICE_MS = DEFAULT_RETENTION_SCAN_SLICE_MS
# 单个通道回执最多携带的错误条数。
STORAGE_LANE_RECEIPT_MAX_ERRORS_COUNT = 16


def lane_cycle_generation(cursor: dict, *, wrapped: bool = False) -> int:
    """从原游标读取非负整数轮次，跨轮边界时递增。"""
    generation = cursor.get("cycle_generation", 0)
    return (generation if type(generation) is int and generation >= 0 else 0) + int(wrapped)


Period = Literal["day", "week"]


def cold_segment_bucket(period: Period, timestamp: float) -> str:
    """返回日历分桶键，按 UTC 日或以周一为首日的 UTC 周。"""
    if period not in ("day", "week"):
        raise ValueError("COLD_INVALID_PERIOD: use day or week; not_started")
    if type(timestamp) not in (float, int):
        raise ValueError("COLD_INVALID_TIMESTAMP: use a finite UTC POSIX timestamp; not_started")
    try:
        date = datetime.fromtimestamp(timestamp, UTC).date()
        if period == "week":
            date -= timedelta(days=date.weekday())
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("COLD_INVALID_TIMESTAMP: use a representable UTC POSIX timestamp; not_started") from exc
    return f"{period}-{date.isoformat()}"
