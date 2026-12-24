"""验证真实的维护停滞仍会按压力退避间隔等待重试。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.user_space import owner_maintenance as maintenance


def _marker(receipt, now, *, pending=("usage_sources",)):
    lane_report = {key: value for key, value in receipt.items() if key != "cursor"}
    storage = {"schema_generation": 1, "partial": True, "continuation_pending": True,
               "pending_kinds": list(pending), "lane_reports": {"usage_sources": lane_report},
               "cursors": {"usage_sources": receipt["cursor"]}, "errors": []}
    marker = {"schema_generation": 1, "maintenance_partial": True, "storage_maintenance": storage,
              "last_attempt_at": now, "last_daily_cleanup_at": now}
    maintenance._record_partial_progress(None, marker, {}, now)
    maintenance._record_partial_progress(None, marker, dict(marker), now)
    return marker


@pytest.mark.parametrize("pending,reason", [
    (("usage_sources",), "source_index_partial"),
    (("usage_sources", "local_events"), "source_recheck_paced"),
])
def test_a_real_stall_still_waits_for_the_pressure_interval(pending, reason):
    now = 1000.0
    receipt = {"cursor": {}, "complete": False, "items": 0, "bytes": 0, "errors": [], "deferred_reason": reason}
    marker = _marker(receipt, now, pending=pending)
    assert marker["maintenance_partial_stalled"] is True
    assert maintenance._partial_retry_at(marker, now) == now + 300
