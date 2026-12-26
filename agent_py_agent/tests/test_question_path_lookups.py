"""三处现查的路径在深层目录只打开父目录，链接和缺失仍与逐级解析一致。"""
import os

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.memory_routing._context_paths import _resolve_relative_path
from agent_py_agent.agent.tooling.process_session_store import ProcessSessionStore


@pytest.mark.parametrize("n", [4500, 45000])
def test_fresh_paths(tmp_path, monkeypatch, n):
    parent = tmp_path.resolve() / "home/owners/providers/channel/users/example/project"
    parent.mkdir(parents=True)
    for i in range(n):
        (parent / f"note-{i}").touch()
    target = parent / f"note-{n - 1}"
    folder = parent / "jobs"
    folder.mkdir()
    calls = []

    def counted(function):
        def call(*args, **kwargs):
            calls.append(function.__name__)
            return function(*args, **kwargs)
        return call

    with step_looks.one_step():
        with monkeypatch.context() as watch:
            for name in ("lstat", "stat", "open", "close", "readlink"):
                watch.setattr(os, name, counted(getattr(os, name)))
            assert step_looks.step_real_path(target) == target
            assert ProcessSessionStore(folder).root == folder
            assert _resolve_relative_path(parent, target.name, label="source")[0] == target
        print("fresh paths", n, len(calls))
        if policy._F_GETPATH is not None and policy._PROTECTION_FD_SUPPORTED:
            assert len(calls) <= 12
        target.unlink()
        target.symlink_to(tmp_path / "outside")
        assert _resolve_relative_path(parent, target.name, label="source")[0] is None
        other = tmp_path / "elsewhere"
        other.mkdir()
        folder.rmdir()
        folder.symlink_to(other, target_is_directory=True)
        assert ProcessSessionStore(folder).root == other
    with step_looks.one_step():
        assert step_looks.step_real_path(target) == target.resolve()
        with pytest.raises(FileNotFoundError):
            step_looks.step_real_path(target, strict=True)
