"""子代理活动看板的结构化时间判据，供查询与恢复共用。"""

from __future__ import annotations

# 展示与恢复共用同一时窗。
_ACTIVE_WORK_RECENT_SECONDS = 72 * 60 * 60


def is_recent_board_item(item, *, now: float) -> bool:
    progress_age = _float_attr(item, "seconds_since_progress")
    if progress_age > _ACTIVE_WORK_RECENT_SECONDS:
        return False
    updated_at = _float_attr(item, "updated_at")
    return not updated_at or now - updated_at <= _ACTIVE_WORK_RECENT_SECONDS


def _float_attr(item, name: str) -> float:
    try:
        return float(getattr(item, name, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0
