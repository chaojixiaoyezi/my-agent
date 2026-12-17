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

# 每块数据盘的导回预算，按估算需求的百分之几取整后再加保留量。
STORAGE_EXPORT_CAPACITY_PERCENT = 120
# 导回期间每块数据盘至少额外保留的可用字节。
STORAGE_EXPORT_RESERVE_BYTES = 64 * 1024 * 1024
# 导回期间每块数据盘至少额外保留的可建文件数。
STORAGE_EXPORT_RESERVE_FILES = 1_000
# 每块盘的日志、清单、回执及临时元数据固定估算，不含逐户换库所需的整库副本。
STORAGE_EXPORT_AUXILIARY_BYTES = 1024 * 1024
# 每块盘为日志、回执和暂件估算的额外文件数。
STORAGE_EXPORT_AUXILIARY_FILES = 16
