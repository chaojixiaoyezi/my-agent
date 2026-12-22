"""首派只认真实 SQL 覆盖；有无当前后台句柄、是否需要等待均不是成功条件。"""
import json
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.gateway_parts.io import gateway_request_deadline_scope
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.services.persistence import service
from agent_py_agent.tests.test_hc65_owner_capacity_migration import (
    _wait_for_maintenance,
    _write_flat_legacy_run,
)


def _create(manager):
    agent = SimpleNamespace(config=SimpleNamespace(enable_subagents=True, max_subagents=1,
                                                    access_mode="workspace-write"),
                            subagents=manager, tools=SimpleNamespace(specs=lambda: []))
    return CreateSubagentsTool(agent).execute({
        "items": [{"goal": "整理合成清单", "role": "worker"}], "defer_start": True})


@pytest.mark.parametrize("existing", (False, True), ids=("empty", "occupied"))
def test_first_create_reads_ordinary_capacity_after_index_finishes(tmp_path, existing):
    manager = SubAgentManager(tmp_path / "subagents", workspace_root=tmp_path, owner_home_dir=str(tmp_path / "home"))
    if existing:
        manager.create_run(goal="已有的合成任务", thought="整理", plan=["读取样本"], role="worker")
    with gateway_request_deadline_scope(5, http=True):
        outcome = _create(manager)
    if existing:
        assert not outcome.ok and outcome.reported_error_code == "SUBAGENT_CAPACITY_EXCEEDED"
    else:
        assert outcome.ok and len(json.loads(outcome.output)["created_run_ids"]) == 1, outcome.output
    assert manager.persistence.run_index.active_counts()[0] == 1


@contextmanager
def cold_project(root, monkeypatch):
    owner = root / "owner"
    project = owner / "workspace" / "runtime" / "workspaces" / "ordinary"
    _write_flat_legacy_run(project, "ordinary-closed", "DONE")
    release = Event()
    backfill = service.SubAgentPersistenceService.backfill_run_index

    # 此项目的项目工位与 owner 工位都可合法补同一索引；在二者进入原回填前安排顺序，不改一项读数。
    def queued(persistence, **kwargs):
        if persistence.workspace == project / "subagents":
            release.wait()
        return backfill(persistence, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(service.SubAgentPersistenceService, "backfill_run_index", queued)
        manager = SubAgentManager(project / "subagents", workspace_root=project, owner_home_dir=str(owner))
        run = manager.persistence._run_index_maintenance_thread
        assert run is not None
        try:
            yield manager, release, run
        finally:
            release.set()
            run.join(10)
            _wait_for_maintenance(manager)
            assert not run.is_alive()


@pytest.fixture
def preparing(tmp_path, monkeypatch):
    with cold_project(tmp_path, monkeypatch) as facts:
        yield facts


def test_no_host_deadline_waits_for_actual_coverage(preparing, monkeypatch):
    manager, release, _ = preparing
    join = service._RunIndexMaintenanceRun.join

    def release_queue(run, timeout=None):
        release.set()  # 只归还后台工位，不置维护完成；真实库存、旧行、SQL 仍要完成。
        join(run, timeout)
        # 安排首派读容量前两份真账均已完成；不以项目完成替代 owner 覆盖。
        _wait_for_maintenance(manager)

    with monkeypatch.context() as patch:
        patch.setattr(service._RunIndexMaintenanceRun, "join", release_queue)
        outcome = _create(manager)
    assert outcome.ok and len(json.loads(outcome.output)["created_run_ids"]) == 1, outcome.output
    assert manager.persistence.run_index.active_counts()[0] == 1


def test_expired_host_deadline_preserves_unavailable(preparing):
    manager, _, run = preparing
    with gateway_request_deadline_scope(0, http=True):
        outcome = _create(manager)
    assert run.is_alive() and not outcome.ok
    assert outcome.reported_error_code == "SUBAGENT_CAPACITY_UNAVAILABLE"
    assert outcome.effect_outcome == "not_started"
