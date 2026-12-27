"""接管旧任务只认当前所有者原链接，已发表后丢失的目录仍服从网关原有严格选择。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import task_promotion
from agent_py_agent.agent.gateway_parts.request_context import _gateway_workspace_task
from agent_py_agent.tests.test_tool_turn_workspace import _question


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize(("family", "exists"), [
    ("tasks", True), ("tasks", False), ("runs", False), ("audits", True), ("audits", False),
])
def test_exact_old_workspace(tmp_path, kind, family, exists):
    env = _question(tmp_path, kind)
    audit = family == "audits"
    path = env.owner / family / ("original" if audit else "2024-02-03/original")
    if exists:
        path.mkdir(parents=True)
        (path / "original.txt").write_text("留在原处")
    env.store.tasks.bind({"thread_id": env.thread, "task_id": env.task, "task_path": str(path), "status": "active",
                          "goal": "继续执行", "work_kind": "audit" if audit else "task"})
    env.attrs["conversation_task_id"] = env.task
    if not exists and not audit:
        errors = []
        assert _gateway_workspace_task(env.store, env.store.threads.require(env.thread), None, errors) is None
        assert errors
    env.attrs["run_workspace"] = {"task_root": str(path), "work_dir": str(path / "work"),
                                  "output_dir": str(path / "output")}
    promoted = task_promotion.promote_work_tool(env.agent, env.params)
    assert promoted.status == "active" and Path(promoted.task_path) == path
    assert json.loads((path / "work/state.json").read_bytes())["task_id"] == env.task
    assert task_promotion.promote_work_tool(env.agent, env.params) is True
    if exists:
        assert (path / "original.txt").read_text() == "留在原处"
    assert env.store.tasks.load(env.task).task_path == str(path)
    assert env.store.threads.require(env.thread).active_task_ids == (env.task,)


@pytest.mark.parametrize("kind", ["main", "user"])
def test_old_task_goes_on_after_the_data_folder_moved(tmp_path, kind):
    """磁盘满了把数据目录搬走、原处留链接，是正常的运维做法。搬家前没做完的任务记着原来的写法，照样接着用。"""
    from agent_py_agent.agent.conversation.store_tasks import update_task_link_file

    disk = tmp_path.resolve() / "new-disk"
    disk.mkdir()
    env = _question(disk, kind)
    before = tmp_path.resolve() / "old-place"
    before.symlink_to(disk, target_is_directory=True)
    path = env.owner / "runs/2024-02-03/original"
    path.mkdir(parents=True)
    (path / "original.txt").write_text("留在原处")
    env.store.tasks.bind({"thread_id": env.thread, "task_id": env.task, "task_path": str(path), "status": "active",
                          "goal": "继续执行"})
    saved = str(before / path.relative_to(disk))
    update_task_link_file(env.store.storage.task_path(env.task), lambda link: {**link, "task_path": saved})
    env.attrs["conversation_task_id"] = env.task
    promoted = task_promotion.promote_work_tool(env.agent, env.params)
    assert promoted is not None and promoted.status == "active"
    assert Path(env.attrs["run_workspace"]["task_root"]) == path
    assert json.loads((path / "work/state.json").read_bytes())["task_id"] == env.task
    assert task_promotion.promote_work_tool(env.agent, env.params)
    assert (path / "original.txt").read_text() == "留在原处"
