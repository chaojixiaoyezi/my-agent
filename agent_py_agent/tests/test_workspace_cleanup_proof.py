"""尚未交出的目录只能由创建它的进程和本次运行撤销。"""
from __future__ import annotations

import os
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    activate_run_workspace,
    pending_run_directory,
    remove_unmodified_run_workspace,
)
from agent_py_agent.tests.test_tool_turn_workspace import _question


@contextmanager
def _create(env, family):
    root = env.owner / family / "2026-01-01" / env.task
    request = EnsureRunWorkspaceRequest(
        home=env.owner, template=f"{family}/{{date}}/{{task_name}}", task_name=env.task, user_prompt="整理材料",
        task_id=env.task, request_id=env.task, run_id=env.params.run_id,
        owner_home=str(env.owner), owner_id=env.home.owner_id,
    )
    with pending_run_directory(root, owner=env.owner, task_id=env.task, run_id=env.params.run_id) as birth:
        paths = activate_run_workspace(root, request)

        def cleanup(run=env.params.run_id):
            return remove_unmodified_run_workspace(root, owner_home=env.owner, task_id=env.task, run_id=run, birth=birth)

        yield birth, paths, cleanup


@pytest.mark.parametrize("kind", ["main", "user"])
def test_pending_directory_proof_and_handoff(tmp_path, kind):
    env = _question(tmp_path, kind)
    for family in ("tasks", "runs"):
        with _create(env, family) as (birth, paths, cleanup):
            assert cleanup("different").status == "kept"
            assert remove_unmodified_run_workspace(paths.root, owner_home=env.owner, task_id=env.task,
                                                   run_id=env.task).status == "kept"
            assert birth.pid == os.getpid()
            result = cleanup()
            assert result.status == "removed" and result.files >= 3 and result.directories == 2
            assert not paths.root.exists()
        with _create(env, family) as (birth, paths, cleanup):
            birth.publish()
            assert cleanup().status == "kept"
        assert paths.workspace_json.is_file() and cleanup().status == "kept"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_foreign_or_replaced_directory_stays(tmp_path, kind, monkeypatch):
    env = _question(tmp_path, kind)
    with _create(env, "runs") as (birth, paths, cleanup):
        with monkeypatch.context() as patch:
            patch.setattr(os, "getpid", lambda: birth.pid + 1)
            assert cleanup().status == "kept"
        original = paths.root.with_name("original")
        paths.root.rename(original)
        paths.root.mkdir(mode=0o700)
        assert cleanup().status == "kept"
    assert paths.root.is_dir() and (original / "work/state.json").exists()
    with _create(env, "tasks") as (_, paths, cleanup):
        notes = paths.root / "notes.txt"
        notes.write_text("用户留下的文件")
        assert cleanup().status == "kept"
    assert notes.read_text() == "用户留下的文件" and paths.state_json.exists()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_partial_is_not_untouched(tmp_path, monkeypatch, kind, caplog):
    env = _question(tmp_path, kind)
    with _create(env, "runs") as (_, paths, cleanup):
        removed = []
        unlink = os.unlink

        def interrupt(name, *, dir_fd=None):
            if removed:
                raise PermissionError("第二个文件不能删除")
            unlink(name, dir_fd=dir_fd)
            removed.append(name)

        with monkeypatch.context() as patch:
            patch.setattr(os, "unlink", interrupt)
            result = cleanup()
        assert result.status == "partial" and result.files == 1 and result.directories == 0
        assert result.failed_kind == "file" and paths.root.exists()
        assert len(removed) == 1
        assert not (paths.work_dir / removed[0]).exists()
        assert cleanup().status == "kept"
    assert caplog.text.count("RUN_WORKSPACE_PARTIAL_CLEANUP") == 1
    assert "files=1 directories=0 failed_kind=file" in caplog.text
    assert "第二个文件不能删除" in caplog.text
