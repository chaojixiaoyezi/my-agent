"""从没用过子代理、协作的人，磁盘上没有它们的索引库；第一次用到时照以前构造时的做法建。"""
from __future__ import annotations

import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_auto_sweep import (
    orphan_supervision_idle,
    supervise_stalled_orphans,
)
from agent_py_agent.agent.agent_core.orchestration_tools import CreateSubagentsTool
from agent_py_agent.agent.collaboration.coordinator import CollaborationCoordinator
from agent_py_agent.agent.collaboration.models import AgentCapability
from agent_py_agent.agent.collaboration.store import CollaborationStore
from agent_py_agent.agent.conversation.agent_activity import persist_creation_root_retirement_intent
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.coordination import (
    creation_root_sidecars_exist,
    subagent_creation_guard,
    subagent_root_creation_guard,
)
from agent_py_agent.agent.subagents.services.persistence import owner_capacity
from agent_py_agent.agent.subagents.services.persistence.run_index import (
    SubagentRunIndex,
    holds_no_runs,
)
from agent_py_agent.agent.subagents.services.persistence.service import SubAgentPersistenceService


def _service(home, workspace_name="subagents"):
    manager = SimpleNamespace(
        workspace=home / "workspace" / workspace_name,
        owner_home_dir=home,
        runtime_db=RuntimeRepository(runtime_db_path(home)),
        creation_guard=lambda **_: None,
    )
    return SubAgentPersistenceService(manager)


@pytest.fixture
def home(tmp_path):
    owner = tmp_path / "owners" / "local" / "main"
    owner.mkdir(parents=True, mode=0o700)
    return owner


def _stores(home):
    names = {".run-index.sqlite3", "capacity.sqlite3", "ledger.json", ".history-index.sqlite3"}
    return sorted(name for _root, _dirs, files in os.walk(home) for name in files if name in names)


def _finish_maintenance(service):
    worker = service._run_index_maintenance_thread
    if worker is not None:
        worker.join(30)


def test_person_without_subagents_has_no_stores_and_reads_are_complete(home, monkeypatch):
    service = _service(home)
    assert service.workspace_has_no_subagents(verify_disk=True) is True
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: opened.append(args) or real(*args, **kwargs))
    current = service.list_current_runs_report(statuses=("RUNNING",), tolerate_pending=True)
    recovery = service.list_recovery_runs_report(tolerate_pending=True)
    assert (current.runs, current.complete, recovery.runs, recovery.complete) == ([], True, [], True)
    assert service.root_run_statuses(["root-1"], limit=10) == []
    assert opened == []
    assert _stores(home) == []


def test_reading_the_index_answers_as_an_empty_one_and_leaves_no_store(home):
    service = _service(home)
    index = service.run_index
    assert index.readiness() == {"complete": True, "pending": 0}
    assert index.pending_record("run-1") is None
    page = index.recovery_page(limit=1, tolerate_pending=True)
    assert (page.run_ids, page.pending_ids, page.after, page.complete) == ((), (), "", True)
    assert service.root_run_statuses(["root-1"], limit=10) == []
    assert _stores(home) == []


def test_the_lock_of_a_task_is_not_a_subagent(home):
    service = _service(home)
    with subagent_root_creation_guard(service.workspace, "task-1"):
        pass
    assert creation_root_sidecars_exist(service.workspace, "task-1")
    assert holds_no_runs(service.workspace)
    assert service.run_index.readiness() == {"complete": True, "pending": 0}
    assert _stores(home) == []
    # 以后第一次派子代理：库里什么都不缺，不用先把目录盘点一遍。
    service.run_index.mark_pending("run-1")
    assert service.run_index.readiness() == {"complete": True, "pending": True}
    _finish_maintenance(service)


def test_a_run_beside_the_lock_or_a_link_in_its_place_is_seen(home, tmp_path):
    workspace = _service(home).workspace
    with subagent_root_creation_guard(workspace, "task-1"):
        (workspace / "run-1").mkdir()
    assert not holds_no_runs(workspace)
    other = _service(home, "others").workspace
    other.mkdir(parents=True, exist_ok=True)
    (other / ".creation-roots").symlink_to(tmp_path)
    assert not holds_no_runs(other)


def test_a_task_that_ends_while_it_is_being_stopped_can_be_closed(home, tmp_path):
    """停止和收尾撞在一起时，这个任务的创建锁已经在盘上；从没派过子代理的人照样收得了尾。"""
    service = _service(home)
    link = SimpleNamespace(task_id="task-1", thread_id="thread-1", run_epoch=1)
    tasks = SimpleNamespace(storage=SimpleNamespace(root=tmp_path))
    with subagent_root_creation_guard(service.workspace, link.task_id):
        persist_creation_root_retirement_intent(service.workspace, tasks, link)
    index = SubagentRunIndex(service.workspace)
    assert index.readiness() == {"complete": True, "pending": False}
    assert index.due_creation_root_retirements(1.0, limit=5) == [("task-1", "thread-1", 1, str(tmp_path.resolve()))]
    assert index.creation_root_has_live_references(link.task_id) is False
    _finish_maintenance(service)


def test_supervision_of_a_person_without_subagents_leaves_no_store(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home")), project)
    assert orphan_supervision_idle(agent) is True
    summary = supervise_stalled_orphans(agent)
    assert set(summary.values()) == {0}
    assert _stores(agent.home_paths.owner_home_dir) == []


def test_first_write_to_the_index_creates_both_stores_ready(home):
    service = _service(home)
    assert _stores(home) == []
    service.run_index.mark_pending("run-1")
    assert service.run_index.readiness() == {"complete": True, "pending": True}
    _finish_maintenance(service)
    assert _stores(home) == [".run-index.sqlite3", "capacity.sqlite3"]
    assert owner_capacity.owner_active_count(service.manager.__class__(**vars(service.manager), persistence=service)) == 1


def test_older_runs_without_an_index_are_opened_at_construction(home):
    run = home / "workspace" / "subagents" / "run-1"
    run.mkdir(parents=True, mode=0o700)
    service = _service(home)
    _finish_maintenance(service)
    assert ".run-index.sqlite3" in _stores(home)
    assert service.workspace_has_no_subagents(verify_disk=True) is False


def test_older_runs_in_another_project_are_counted_from_the_start(home):
    (home / "workspace" / "runtime" / "workspaces" / "old" / "subagents" / "run-1").mkdir(parents=True, mode=0o700)
    service = _service(home)
    _finish_maintenance(service)
    assert "capacity.sqlite3" in _stores(home)


def _project(home, name):
    workspace = home / "workspace" / "runtime" / "workspaces" / name / "subagents"
    manager = SimpleNamespace(workspace=workspace, owner_home_dir=home, runtime_db=RuntimeRepository(runtime_db_path(home)),
                              creation_guard=lambda **_: None)
    return SubAgentPersistenceService(manager)


def _projects(home):
    with sqlite3.connect(home / "workspace" / "runtime" / "services" / "subagent_capacity" / "capacity.sqlite3") as db:
        return {row[0].split("/")[-2]: row[1] for row in db.execute("SELECT path,complete FROM projects")}


def test_lock_files_of_a_project_without_subagents_are_not_an_uncounted_project(home):
    first, second = _project(home, "one"), _project(home, "two")
    for service in (first, second):
        with subagent_creation_guard(service.workspace):
            pass
    first.open_subagent_stores()
    _finish_maintenance(first)
    assert _projects(home) == {"one": 1}
    second.open_subagent_stores()
    _finish_maintenance(second)
    assert _projects(home) == {"one": 1, "two": 1}


def test_threads_that_come_during_the_first_opening_wait_for_the_ledger(home):
    service = _service(home)
    ready, seen = threading.Barrier(9), []

    def use():
        ready.wait(10)
        service.open_subagent_stores()
        seen.append(_projects_of(service.run_index))

    def _projects_of(index):
        with sqlite3.connect(index.capacity_directory / "capacity.sqlite3") as db:
            return [row[0] for row in db.execute("SELECT complete FROM projects")]

    threads = [threading.Thread(target=use) for _ in range(8)]
    for thread in threads:
        thread.start()
    ready.wait(10)
    for thread in threads:
        thread.join(30)
    _finish_maintenance(service)
    assert seen == [[1]] * 8


def test_index_built_by_someone_else_is_seen_by_an_unopened_service(home):
    waiting, other = _service(home), _service(home)
    assert waiting.workspace_has_no_subagents(verify_disk=True) is True
    other.run_index.mark_pending("run-1")
    assert waiting.workspace_has_no_subagents(verify_disk=True) is False
    assert waiting.run_index.pending_record("run-1") is not None


def test_agent_builds_the_stores_with_its_first_subagent(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    agent = SimpleAgent(AgentConfig(model_backend="echo", my_agent_home=str(tmp_path / "home"), max_subagents=20,
                                    access_mode="full-access"), project)
    home = agent.home_paths.owner_home_dir
    assert _stores(home) == []
    created = CreateSubagentsTool(agent).execute({"items": [{"goal": "look"}], "defer_start": True})
    assert created.ok, created.output
    assert {".run-index.sqlite3", "capacity.sqlite3"} <= set(_stores(home))
    assert len(agent.subagents.list_runs()) == 1
    assert owner_capacity.owner_active_count(agent.subagents) == 1


def test_project_without_collaboration_has_no_index_until_the_first_entry(home, monkeypatch):
    root = home / "workspace" / "collaboration"
    store = CollaborationStore(root)
    coordinator = CollaborationCoordinator(store=store, conversation_store=SimpleNamespace())
    assert coordinator.tick(now=1.0) == [] and store.agent_capabilities() == []
    assert _stores(home) == []
    second = CollaborationStore(root)
    second.register_agent(AgentCapability(agent_id="agent-1", role="review"))
    assert _stores(home) == [".history-index.sqlite3"]
    assert [item.agent_id for item in store.agent_capabilities()] == ["agent-1"]


def test_older_collaboration_ledger_is_indexed_at_construction(home):
    root = home / "workspace" / "collaboration"
    (root / "handoff_items").mkdir(parents=True, mode=0o700)
    CollaborationStore(root)
    assert _stores(home) == [".history-index.sqlite3"]
