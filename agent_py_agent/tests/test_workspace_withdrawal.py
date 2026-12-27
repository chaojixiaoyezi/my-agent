"""撤销未交出的目录时，既保护并发新增的成果，也不占用后来者的名字。"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import run_workspace
from agent_py_agent.tests.test_tool_turn_workspace import _question
from agent_py_agent.tests.test_workspace_cleanup_proof import _create


@pytest.mark.parametrize("kind", ["main", "user"])
@pytest.mark.parametrize("occupied", [False, True])
def test_late_writer_keeps_entire_folder(tmp_path, kind, occupied, monkeypatch, caplog):
    env = _question(tmp_path, kind)
    with _create(env, "runs") as (_, paths, cleanup):
        move = run_workspace.publish_exclusive
        names = []

        def moved(source, target, *, directory):
            move(source, target, directory=directory)
            assert directory is not None
            if not names:
                candidate = paths.root.with_name(target)
                names.append(candidate)
                assert not paths.root.exists()
                for name in ("run_workspace.json", "state.json", "result.csv"):
                    (candidate / "work" / name).write_text(name)
                if occupied:
                    paths.root.mkdir(mode=0o700)
                    (paths.root / "new").write_text("保留后来者")

        monkeypatch.setattr(run_workspace, "publish_exclusive", moved)
        result = cleanup()
        assert result.directories == result.files == 0
        if occupied:
            assert result.status == "relocated"
            assert (paths.root / "new").read_text() == "保留后来者"
            assert caplog.text.count("RUN_WORKSPACE_RELOCATED") == 1
            assert str(names[0]) in caplog.text
            location = names[0]
        else:
            assert result.status == "kept"
            assert not names[0].exists()
            location = paths.root
        for name in ("run_workspace.json", "state.json", "result.csv"):
            assert (location / "work" / name).read_text() == name


@pytest.mark.parametrize("kind", ["main", "user"])
def test_empty_withdrawal_uses_one_private_rename(tmp_path, kind, monkeypatch):
    env = _question(tmp_path, kind)
    with _create(env, "tasks") as (_, paths, cleanup):
        move = run_workspace.publish_exclusive
        names = []

        def moved(source, target, *, directory):
            assert source == paths.root.name and Path(target).name == target
            assert os.path.samestat(os.fstat(directory), paths.root.parent.stat())
            move(source, target, directory=directory)
            names.append(paths.root.with_name(target))

        monkeypatch.setattr(run_workspace, "publish_exclusive", moved)
        assert cleanup().status == "removed"
        assert len(names) == 1 and not names[0].exists() and not paths.root.exists()
