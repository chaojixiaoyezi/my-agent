"""在三个真实 runner 入口验证同一 gauge 的开始、结束和拒绝语义。"""

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch import (
    capability_auto_sweep,
    orphan_request,
)
from agent_py_agent.agent.agent_core.orchestration.dispatch import (
    conversation_lifecycle_gate as lifecycle,
)
from agent_py_agent.agent.agent_core.runner import gate, worker
from agent_py_agent.agent.common import capacity_profile
from agent_py_agent.agent.contracts import model_call_ledger
from agent_py_agent.agent.observability import concurrency_metrics
from agent_py_agent.agent.observability.metrics import default_registry
from agent_py_agent.agent.subagents.models import SubAgentRunnerResult
from agent_py_agent.tests.test_gateway_unpromoted_stop import hot as hot


def _value():
    for line in default_registry().render().splitlines():
        if line.startswith("agent_subagent_runners_inflight "):
            return float(line.rsplit(" ", 1)[1])
    return 0.0


def _invoke(agent, task, route, monkeypatch):
    if route == "single":
        return gate.run_single_runner(gate.SingleRunnerParams(
            agent=agent, run_id=task.id, task_timeout=0, instruction="",
            start_runner=True, max_cards=0, probe=True, retry_reason="",
        ))
    if route == "concurrent":
        result, _ = gate.run_concurrent_runners(gate.ConcurrentRunnerParams(
            agent=agent, pending_jobs=[(task.id, task, "")], runner_concurrency=1, runner_timeout_seconds=0,
            instruction="", start_runners=True, max_cards=0, probe=True, expected_attempt_ids={task.id: ""},
        ))[task.id]
        return result

    # 只固定孤儿派工的外围资格。入口依旧按原逻辑呼叫真实 worker。
    monkeypatch.setattr(orphan_request, "capture_child_transport", lambda *_: None)
    monkeypatch.setattr(orphan_request, "background_short_operation", lambda *_: None)
    monkeypatch.setattr(capability_auto_sweep, "supervise_stalled_orphans", lambda *_: {})
    monkeypatch.setattr(capability_auto_sweep, "_runtime_authority_recovery_block", lambda *_: None)
    monkeypatch.setattr(capability_auto_sweep, "_is_stalled_dispatchable_orphan", lambda *_: True)
    monkeypatch.setattr(lifecycle, "conversation_lifecycle_decisions", lambda *_: {})
    return orphan_request.execute_orphan_source(agent, {"source_id": task.id})


@pytest.mark.parametrize("route", ["single", "concurrent", "orphan"])
@pytest.mark.parametrize("closed", [False, True])
def test_gauge_counts_each_admitted_runner_once(hot, monkeypatch, route, closed):
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: False)
    closure = object() if closed else None
    monkeypatch.setattr(model_call_ledger, "model_call_admission_closure", lambda: closure)
    task = hot.agent.subagents.create_run(goal="待派工", role="worker")
    baseline = _value()
    observed = []
    deltas = []
    record_delta = concurrency_metrics.subagent_runner_inflight

    def count(delta):
        deltas.append(delta)
        return record_delta(delta)

    def admitted(params):
        observed.append(_value())
        return SubAgentRunnerResult(params.run_id, False, True, "DONE", "VERIFIED", "")

    monkeypatch.setattr(concurrency_metrics, "subagent_runner_inflight", count)
    monkeypatch.setattr(worker, "_run_admitted_subagent_worker", admitted)
    result = _invoke(hot.agent, task, route, monkeypatch)
    assert (result["ok"] if route == "orphan" else result.ok) is not closed
    assert observed == ([] if closed else [baseline + 1])
    assert deltas == ([] if closed else [1, -1])
    assert _value() == baseline


def test_gauge_returns_to_prior_value_when_execution_raises(hot, monkeypatch):
    monkeypatch.setattr(capacity_profile, "is_gateway_hosted", lambda: False)
    baseline = _value()
    seen = []

    def unavailable(_params):
        seen.append(_value())
        raise OSError("synthetic worker exit")

    monkeypatch.setattr(worker, "_run_admitted_subagent_worker", unavailable)
    params = worker.RunSubagentWorkerParams(hot.agent.config, hot.agent.root, "run", "", True, 0, False, "")
    with pytest.raises(OSError, match="synthetic worker exit"):
        worker._run_subagent_worker(params)
    assert seen == [baseline + 1]
    assert _value() == baseline
