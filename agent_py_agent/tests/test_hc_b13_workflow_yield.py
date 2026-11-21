"""Verify the original coordinator Future and nested workflow's execution slot."""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.common.cancellation import (
    CancellationToken,
    ToolCancelled,
    bind_cancellation_token,
)
from agent_py_agent.agent.concurrency import work_item_pool
from agent_py_agent.agent.workflows import batching
from agent_py_agent.agent.workflows.engine import WorkflowEngine
from agent_py_agent.agent.workflows.step_retry import wait_for_workflow_completion


def _workflow(name, *steps):
    descriptor = AssetDescriptor(
        id=name, kind="workflow", name=name, owner_id="local_owner",
        metadata={"execution_mode": "dag"},
    )
    return WorkflowDefinition(descriptor, steps)


def test_recursive_subworkflows_reach_leaves_when_coordinator_pool_is_saturated(tmp_path, monkeypatch):
    pool = work_item_pool.WorkItemPool("workflow-nested-test", max_threads=1)
    monkeypatch.setattr(batching, "TOOL_WAIT_POOL", pool)
    monkeypatch.setattr(batching, "_WORKFLOW_DISPATCH", batching._WorkflowDispatchPool())
    monkeypatch.setattr(batching, "_configured_host_parallel", 1)
    seen, coordinators = [], []

    def analyze(*_):
        seen.append(current_thread().name)
        return {"processed": True}

    engine = WorkflowEngine(tmp_path, analysis_handler=analyze)
    store = WorkflowStore(tmp_path)
    store.save_workflow(_workflow("grandchild", WorkflowStepSpec("probe", "leaf", "llm_skill_analysis")))
    store.save_workflow(_workflow("child", WorkflowStepSpec(
        "child_call", "child call", "subworkflow", subworkflow_ref="workflow:grandchild",
    )))
    store.save_workflow(_workflow("parent", WorkflowStepSpec(
        "parent_call", "parent call", "subworkflow", subworkflow_ref="workflow:child",
    )))
    prepare = pool.prepare

    def record_prepare(fn, **kwargs):
        def observe():
            coordinators.append(current_thread().name)
            fn()

        return prepare(observe, **kwargs)

    monkeypatch.setattr(pool, "prepare", record_prepare)

    def run_parent():
        with batching.bind_workflow_deadline(batching.monotonic() + 120):
            return engine.run_workflow("parent")

    with ThreadPoolExecutor(max_workers=1) as caller:
        parent = caller.submit(run_parent).result(125)

    child = engine.store.load_run(parent.steps[0].subworkflow_run_id)
    grandchild = engine.store.load_run(child.steps[0].subworkflow_run_id)
    assert (parent.status, child.status, grandchild.status) == ("succeeded",) * 3
    assert child.parent_workflow_run_id == parent.workflow_run_id
    assert grandchild.parent_workflow_run_id == child.workflow_run_id
    assert len(coordinators) == 2
    assert any(name.endswith("-overflow") for name in coordinators)
    metrics = pool.capacity_snapshot()
    assert metrics["overflow_started"] == metrics["overflow_high_water"] == 1
    assert len(seen) == 1 and seen[0].startswith("workflow-execution")


@pytest.mark.parametrize("stop", ["token", "deadline"])
def test_coordinator_exit_proof_cannot_precede_original_physical_cleanup(tmp_path, monkeypatch, stop):
    pool = work_item_pool.WorkItemPool("workflow-exit-test", max_threads=1)
    monkeypatch.setattr(batching, "TOOL_WAIT_POOL", pool)
    body_returned, cleanup_entered, release_cleanup = Event(), Event(), Event()
    calls, settlements = [], []
    settled = Event()

    def call():
        calls.append("original child attempt")
        body_returned.set()
        return "original child result"

    reset = work_item_pool._run_item_local_resets

    def hold_physical_exit():
        reset()
        if body_returned.is_set() and current_thread().name.startswith("workflow-exit-test"):
            cleanup_entered.set()
            assert release_cleanup.wait(20)

    monkeypatch.setattr(work_item_pool, "_run_item_local_resets", hold_physical_exit)
    run = SimpleNamespace(workflow_run_id="original-run")
    handles = []
    prepare = pool.prepare

    def capture_handle(*args, **kwargs):
        worker = prepare(*args, **kwargs)
        handles.append(worker)
        return worker

    monkeypatch.setattr(pool, "prepare", capture_handle)
    future = batching.submit_workflow_step(SimpleNamespace(owner_home=tmp_path), run, call, coordinator=True)
    original_worker, = handles
    ready = Event()
    parked = work_item_pool.ParkedFutureGroup((future,), worker_for=lambda item: item._tool_wait_worker)
    parked.notify_when_ready(ready.set)

    def observe(completed):
        settlements.append((completed.result(), original_worker.done()))
        settled.set()

    future.add_done_callback(observe)
    token = CancellationToken()
    try:
        assert cleanup_entered.wait(10)
        assert not future.done() and not original_worker.done()
        assert not parked.ready() and not parked.exited() and not ready.is_set()
        assert future._tool_wait_worker is original_worker
        if stop == "token":
            token.cancel("cancel original run")
            with bind_cancellation_token(token), pytest.raises(ToolCancelled):
                batching.wait_for_workflow_work((future,))
        else:
            with batching.bind_workflow_deadline(batching.monotonic()), pytest.raises(ToolCancelled):
                batching.wait_for_workflow_work((future,))
        assert not future.cancel()
        assert not settlements
    finally:
        release_cleanup.set()

    assert future.result(10) == "original child result" and original_worker.done()
    assert calls == ["original child attempt"]
    assert settled.wait(5) and ready.wait(5) and parked.exited()
    assert settlements == [("original child result", True)]


def test_plain_cancelled_future_is_visible_to_workflow_completion_at_zero_timeout():
    rejected, pending = Future(), Future()
    assert rejected.cancel()
    assert wait_for_workflow_completion((rejected, pending), timeout=0) == {rejected}
    assert not pending.done()
