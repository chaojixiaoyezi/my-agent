"""新工作区在首个真实索引作业收尾之后才读取原容量账，不按“空”猜测。"""
import json
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import service


@pytest.fixture
def preparing(tmp_path, monkeypatch):
    release = Event()
    submit = service._RUN_INDEX_MAINTENANCE_POOL.submit

    def queued(run_context, maintain):
        def after_release():
            release.wait()
            run_context(maintain)
        return submit(after_release)

    monkeypatch.setattr(service, "_RUN_INDEX_MAINTENANCE_POOL", SimpleNamespace(submit=queued))
    manager = SubAgentManager(tmp_path, workspace_root=tmp_path, owner_home_dir=str(tmp_path / "home"))
    run = manager.persistence._run_index_maintenance_thread
    assert run is not None
    try:
        yield manager, release, run
    finally:
        release.set()
        run.join(5)
        assert not run.is_alive()


def _create(manager):
    agent = SimpleNamespace(config=SimpleNamespace(enable_subagents=True, max_subagents=1,
                                                    access_mode="workspace-write"),
                            subagents=manager, tools=SimpleNamespace(specs=lambda: []))
    return CreateSubagentsTool(agent).execute({
        "items": [{"goal": "整理合成清单", "role": "worker"}], "defer_start": True})


@pytest.mark.parametrize("existing", (False, True), ids=("empty", "occupied"))
def test_first_create_reads_ordinary_capacity_after_index_finishes(preparing, monkeypatch, existing):
    manager, release, run = preparing
    if existing:
        manager.create_run(goal="已有的合成任务", thought="整理", plan=["读取样本"], role="worker")
    join = service._RunIndexMaintenanceRun.join
    waits = []

    def observed(self, timeout=None):
        assert self is run and 0 < timeout <= 5
        waits.append(timeout)
        release.set()
        return join(self, timeout)

    with monkeypatch.context() as patch, gateway_request_deadline_scope(5, http=True):
        patch.setattr(service._RunIndexMaintenanceRun, "join", observed)
        outcome = _create(manager)
    if existing:
        assert waits == [], "原同步登记已给出权威占用，不应等待后台"
        assert not outcome.ok and outcome.reported_error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    else:
        assert len(waits) == 1, (outcome.error_code, outcome.output)
        assert outcome.ok and len(json.loads(outcome.output)["created_run_ids"]) == 1, outcome.output
    assert manager.persistence.run_index.active_counts()[0] == 1


@pytest.mark.parametrize("budget", (None, 0), ids=("no_deadline", "expired"))
def test_creation_without_a_remaining_deadline_keeps_unready_result(preparing, budget):
    manager, _, run = preparing
    with (nullcontext() if budget is None else gateway_request_deadline_scope(budget, http=True)):
        outcome = _create(manager)
    assert run.is_alive() and not outcome.ok
    assert outcome.reported_error_code == "SUBAGENT_CAPACITY_UNAVAILABLE"
    assert outcome.effect_outcome == "not_started"
