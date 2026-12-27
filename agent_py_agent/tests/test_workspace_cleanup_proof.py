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
    run_workspace_paths,
)
from agent_py_agent.tests.test_tool_turn_workspace import _question


@contextmanager
def _create(env, family, *, activate=False):
    root = env.owner / family / "2026-01-01" / env.task
    request = EnsureRunWorkspaceRequest(
        home=env.owner, template=f"{family}/2026-01-01/{env.task}", task_name=env.task, user_prompt="整理材料",
        task_id=env.task, request_id=env.task, run_id=env.params.run_id,
        owner_home=str(env.owner), owner_id=env.home.owner_id,
    )
    paths = run_workspace_paths(request)
    assert paths.root == root
    with pending_run_directory(root, owner=env.owner, task_id=env.task, run_id=env.params.run_id) as birth:
        if activate:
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
            assert result.status == "removed" and result.files == 0 and result.directories == 2
            assert not paths.root.exists()
        with _create(env, family) as (birth, paths, cleanup):
            birth.publish()
            assert cleanup().status == "kept"
        assert paths.work_dir.is_dir() and cleanup().status == "kept"


@pytest.mark.parametrize("kind", ["main", "user"])
def test_foreign_or_replaced_directory_stays(tmp_path, kind, monkeypatch):
    env = _question(tmp_path, kind)
    with _create(env, "runs", activate=True) as (birth, paths, cleanup):
        with monkeypatch.context() as patch:
            patch.setattr(os, "getpid", lambda: birth.pid + 1)
            assert cleanup().status == "kept"
        original = paths.root.with_name("original")
        paths.root.rename(original)
        paths.root.mkdir(mode=0o700)
        assert cleanup().status == "kept"
    assert paths.root.is_dir() and (original / "work/state.json").exists()
    with _create(env, "tasks", activate=True) as (_, paths, cleanup):
        notes = paths.root / "notes.txt"
        notes.write_text("用户留下的文件")
        assert cleanup().status == "kept"
    assert notes.read_text() == "用户留下的文件" and paths.state_json.exists()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_partial_is_not_untouched(tmp_path, monkeypatch, kind, caplog):
    env = _question(tmp_path, kind)
    with _create(env, "runs") as (_, paths, cleanup):
        removed = []
        rmdir = os.rmdir

        def interrupt(name, *, dir_fd=None):
            if removed:
                raise PermissionError("父目录不能删除")
            rmdir(name, dir_fd=dir_fd)
            removed.append(name)

        with monkeypatch.context() as patch:
            patch.setattr(os, "rmdir", interrupt)
            result = cleanup()
        assert result.status == "partial" and result.files == 0 and result.directories == 1
        assert result.failed_kind == "directory" and paths.root.exists()
        assert removed == ["work"] and not paths.work_dir.exists()
        assert cleanup().status == "kept"
    assert caplog.text.count("RUN_WORKSPACE_PARTIAL_CLEANUP") == 1
    assert "files=0 directories=1 failed_kind=directory" in caplog.text
    assert "父目录不能删除" in caplog.text


@pytest.mark.parametrize("kind", ["main", "user"])
def test_replaced_identical_seed_stays(tmp_path, kind):
    env = _question(tmp_path, kind)
    with _create(env, "runs", activate=True) as (_, paths, cleanup):
        copied = paths.workspace_json.with_suffix(".other")
        copied.write_bytes(paths.workspace_json.read_bytes())
        copied.replace(paths.workspace_json)
        assert cleanup().status == "kept"
        assert paths.workspace_json.is_file() and paths.state_json.is_file()


@pytest.mark.parametrize("kind", ["main", "user"])
def test_replaced_empty_subdirectory_stays(tmp_path, kind):
    env = _question(tmp_path, kind)
    with _create(env, "runs") as (_, paths, cleanup):
        original = paths.root.parent / "retained"
        paths.work_dir.rename(original)
        paths.work_dir.mkdir(mode=0o700)
        assert cleanup().status == "kept"
    assert original.is_dir() and paths.work_dir.is_dir()


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_first_date_uses_owner_and_rejects_redirects(tmp_path, monkeypatch, kind, size):
    from agent_py_agent.agent.user_space import run_workspace

    env = _question(tmp_path, kind, size)
    date_root = env.owner / "runs" / "2025-05-06"
    root = date_root / env.task
    checks = []
    resolve = run_workspace.resolve_access_path

    def record(value):
        checks.append(value)
        return resolve(value)

    monkeypatch.setattr(run_workspace, "resolve_access_path", record)
    with pending_run_directory(root, owner=env.owner, task_id=env.task, run_id=env.task):
        assert (root / "work").is_dir()
        if os.name != "nt":
            assert checks == []
    assert not root.exists()
    date_root.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    date_root.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises((ValueError, OSError)), pending_run_directory(
        root, owner=env.owner, task_id=env.task, run_id=env.task,
    ):
        pytest.fail("不能在替换后的目录创建")
    assert not list(elsewhere.iterdir())
