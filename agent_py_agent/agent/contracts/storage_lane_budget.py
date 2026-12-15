"""存储通道的共用预算与轮次计量。"""

from ..common.agent_time import Period as Period
from ..common.agent_time import StreamPeriod as StreamPeriod
from ..common.agent_time import cold_segment_bucket as cold_segment_bucket
from ..common.agent_time import stream_segment_bucket as stream_segment_bucket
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
