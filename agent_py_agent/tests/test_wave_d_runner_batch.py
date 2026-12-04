"""并发 runner 的确定性交错回归。"""
from concurrent.futures import as_completed
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.params import (
    DispatchExecutionPlan,
    RunnerBatchContext,
)
from agent_py_agent.agent.agent_core.orchestration.dispatch.runner_batches import run_runner_batch
from agent_py_agent.agent.agent_core.runner import dispatch, gate
from agent_py_agent.agent.backends.bounded_call import BoundedCallExitUnconfirmedError
from agent_py_agent.agent.runtime_db.execution_mode import ExecutionMode
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.runner_start import reserve_runner_start


def test_concurrent_batch_preserves_unconfirmed_attempt_and_records_healthy_sibling(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "runs", execution_mode=ExecutionMode.LOCAL_UNMANAGED.value)
    unconfirmed = manager.create_run(goal="退出尚未确认")
    healthy = manager.create_run(goal="正常返回结果")
    attempts = {task.id: reserve_runner_start(manager, task.id) for task in (unconfirmed, healthy)}
    started = Barrier(2, timeout=10)
    first_future_collected = Event()
    original = BoundedCallExitUnconfirmedError("batch-provider-call", "worker_exit_unconfirmed")

    def run_worker(params):
        manager.lifecycle.prepare_runner_attempt(params.run_id, expected_attempt_id=params.expected_attempt_id)
        if params.admission.on_admitted is not None:
            params.admission.on_admitted()
        started.wait()
        if params.run_id == unconfirmed.id:
            raise original
        assert first_future_collected.wait(10)
        return manager.runner_result.record_runner_result(RecordRunnerResultParams(
            run_id=params.run_id, dry_run=False, ok=True, message="正常完成",
            attempt_id=params.expected_attempt_id, status="DONE", turn_end_reason="completed",
        ))

    def observe_first_collection(futures):
        completed = as_completed(futures, timeout=15)
        first = next(completed)
        assert first.exception() is original
        # 让健康工作项只在首个异常 Future 已被处理后落盘。
        yield first
        first_future_collected.set()
        yield from completed

    monkeypatch.setattr(dispatch, "_run_subagent_worker", run_worker)
    monkeypatch.setattr(gate, "as_completed", observe_first_collection)
    agent = SimpleNamespace(
        config=SimpleNamespace(runner_timeout_seconds="off", runner_concurrency=2, runner_start_rate=0),
        root=tmp_path,
        local_store=None,
        subagents=manager,
        _handle_failure_introspection=lambda *_args: None,
    )
    batch = RunnerBatchContext(
        pending_runner_jobs=[(task.id, manager.load(task.id), "") for task in (unconfirmed, healthy)],
        runner_concurrency=0,
        runner_timeout_seconds=0,
        effective_runner_instruction="",
        max_cards=0,
        probe=False,
        records=[],
        execution_plan=DispatchExecutionPlan.from_parts(mutate_state=True, start_runners=True, max_runners=2),
        expected_attempt_ids=attempts,
    )

    with pytest.raises(BoundedCallExitUnconfirmedError) as caught:
        run_runner_batch(agent, batch)

    assert caught.value is original
    current = manager.load(unconfirmed.id)
    assert current.status == "RUNNING"
    assert current.runner_active_attempt_id == attempts[unconfirmed.id]
    assert current.runner_attempts == unconfirmed.runner_attempts
    assert manager.load(healthy.id).status == "DONE"
    assert [record.run_id for record in batch.records] == [healthy.id]
    record = batch.records[0]
    assert record.ok and record.applied and record.after_status == "DONE"
    assert any(Path(path).is_file() for path in record.evidence_paths)
