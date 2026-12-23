"""已退役的用量来源维护写通道（model_usage_events 单表同步维护时间索引，无需后台追平）。"""
from __future__ import annotations

from ..user_space.storage_lanes import StorageLaneRequest


def maintain_usage_sources_lane(request: StorageLaneRequest) -> dict:
    if request.legal_hold:
        return {
            "cursor": dict(request.cursor),
            "complete": True,
            "items": 0,
            "bytes": 0,
            "deferred_reason": "legal_hold",
        }
    if request.budget.exhausted():
        return {
            "cursor": dict(request.cursor),
            "complete": False,
            "items": 0,
            "bytes": 0,
            "deferred_reason": "budget",
        }
    return {
        "cursor": {"complete": True},
        "complete": True,
        "items": 0,
        "bytes": 0,
        "errors": [],
    }
