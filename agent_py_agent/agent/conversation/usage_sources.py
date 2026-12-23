"""已退役的用量来源定位小库桩（所有事件与时间窗直接由 runtime.db model_usage_events 单表服务）。"""
from __future__ import annotations

from pathlib import Path


class UsageSourcePaths:
    """保留 owner_maintenance 只读重试时间查询签名，不再维护独立来源库或凭据目录。"""

    @classmethod
    def reset_after_fork(cls) -> None:
        return None

    @classmethod
    def owner_retry_at(cls, owner: Path, current: float) -> float:
        _ = owner
        return current
