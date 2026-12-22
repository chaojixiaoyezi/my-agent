"""每次普通子代理进度发表：同源运行行、汇总与崩溃前后的计数。"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from agent_py_agent.agent.local_storage import LocalStore
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import SubAgentTask
from agent_py_agent.agent.subagents.services.control_plane_projection import (
    sync_subagent_control_plane_projection,
)


def _task():
    return SubAgentTask(id="child-822", root_id="root-822", goal="核对合成巡检", thought="", plan=[],
                        status="RUNNING", progress=0.5, created_at=10, updated_at=12)


def _watch_store(store, monkeypatch, stop=None):
    connect = store._connection
    commits = []

    @contextmanager
    def watched():
        with connect() as db:
            db.set_trace_callback(lambda sql: commits.append(sql) if sql.upper().strip() == "COMMIT" else None)

            class Connection:
                def __getattr__(self, name):
                    return getattr(db, name)

                def commit(self):
                    if stop == "before":
                        raise InterruptedError("synthetic before SQLite COMMIT")
                    db.commit()
                    if stop == "after":
                        raise InterruptedError("synthetic after SQLite COMMIT")

            try:
                yield Connection()
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(store, "_connection", watched)
    return commits


def test_run_and_rollup_one_write_transaction_per_publication(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    task = _task()
    commits = _watch_store(store, monkeypatch)
    for step in range(3):
        task.current_step = f"巡检 {step}"
        sync_subagent_control_plane_projection(store, task)
        tree = store.list_agent_tree(task.root_id)
        assert tree.runs[0].current_step == task.current_step
        assert tree.rollup.running_agents == 1
        assert len(commits) == step + 1


@pytest.mark.parametrize("stop", ["before", "after"])
def test_reopen_on_either_side_of_real_sqlite_commit(tmp_path, monkeypatch, stop):
    path = tmp_path / "local.db"
    store = LocalStore(path)
    task = _task()
    sync_subagent_control_plane_projection(store, task)
    task.status, task.progress, task.updated_at = "DONE", 1.0, 20
    _watch_store(store, monkeypatch, stop)
    with pytest.raises(InterruptedError, match=f"synthetic {stop} SQLite COMMIT"):
        sync_subagent_control_plane_projection(store, task)
    tree = LocalStore(path).list_agent_tree(task.root_id)
    expected = "RUNNING" if stop == "before" else "DONE"
    assert tree.runs[0].status == tree.rollup.status == expected
    assert tree.rollup.updated_at == (12 if stop == "before" else 20)


def test_real_subagent_progress_step_commits_at_most_four_local_transactions(tmp_path, monkeypatch):
    store = LocalStore(tmp_path / "local.db")
    manager = SubAgentManager(tmp_path / "subagents", local_store=store)
    task = manager.create_run(goal="检查三份合成巡检文件", thought="", plan=["逐份核对"])
    task.status = "RUNNING"
    commits = _watch_store(store, monkeypatch)
    for i in range(3):
        task.current_step = f"read_file entry-{i}.txt"
        task.progress = (i + 1) / 4
        previous = len(commits)
        manager.save(task)
        assert store.get_agent_run(task.id).current_step == task.current_step
        assert store.get_task_rollup(task.root_id or task.id).progress == task.progress
        assert len(commits) - previous <= 4
