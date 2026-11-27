"""60-TUI 2026-11-27 审计 10b 回归：/metrics 的 claimed_total 不能因重排后的再次领取超过 enqueued_total。

原状：queue_service.claim_request 每次领取都让 agent_gateway_requests_claimed_total +1，而退避延期/恢复/车道让路的
重排不经入队计数，同一请求每次重领都会多算（实测 claimed 89 > enqueued 70，w39 单请求领取 47 次）。
现在首次领取(lease_epoch<=1)计 claimed、再次领取计 agent_gateway_requests_reclaimed_total，指标名不变。
"""

from __future__ import annotations

import re
import time

import pytest

from agent_py_agent.agent.gateway_parts.queue_service import claim_request
from agent_py_agent.agent.gateway_parts.recovery import (
    ProviderTransientResume,
    requeue_provider_transient_processing,
)
from agent_py_agent.agent.observability import concurrency_metrics
from agent_py_agent.agent.observability.metrics import (
    default_registry,
    reset_default_registry_for_test,
)
from agent_py_agent.tests.test_hc65_terminal_replay_and_request_episodes import _claim


@pytest.fixture(autouse=True)
def _fresh_metrics():
    reset_default_registry_for_test()
    concurrency_metrics.reset_concurrency_metrics_for_test()
    yield
    reset_default_registry_for_test()
    concurrency_metrics.reset_concurrency_metrics_for_test()


def _value(name: str) -> float:
    match = re.search(rf"^{name} ([0-9.e+-]+)$", default_registry().render(), re.MULTILINE)
    return float(match.group(1)) if match else 0.0


def test_reclaim_is_counted_separately() -> None:
    concurrency_metrics.gateway_request_enqueued()
    concurrency_metrics.gateway_request_claimed()
    concurrency_metrics.gateway_request_claimed(reclaim=True)
    assert _value("agent_gateway_requests_claimed_total") == 1
    assert _value("agent_gateway_requests_reclaimed_total") == 1
    assert _value("agent_gateway_requests_enqueued_total") == 1


def test_requeued_request_reclaim_keeps_claimed_within_enqueued(tmp_path) -> None:
    _, paths, first = _claim(tmp_path)
    assert first.lease_epoch == 1
    assert _value("agent_gateway_requests_claimed_total") == 1
    for _ in range(3):  # 退避延期重排 + 重领，复现同一请求被反复领取
        current = claim_request(paths, paths.inbox / first.path.name) if _ else first
        assert requeue_provider_transient_processing(paths, current.path, current.request_id, ProviderTransientResume(
            0, "PROVIDER_RETRY_BLOCKED", not_before_at=time.time(),
            expected_execution_attempt_id=current.execution_attempt_id, expected_lease_epoch=current.lease_epoch,
            admission_deferred=True,
        ))
    again = claim_request(paths, paths.inbox / first.path.name)
    assert again is not None and again.lease_epoch == 4
    assert _value("agent_gateway_requests_claimed_total") == 1
    assert _value("agent_gateway_requests_reclaimed_total") == 3
    assert _value("agent_gateway_requests_claimed_total") <= _value("agent_gateway_requests_enqueued_total")
