"""目录缺席时不能把创建锁的临时拼写固定一整步。"""
from pathlib import Path

import pytest

from agent_py_agent.agent.common.step_looks import one_step
from agent_py_agent.agent.subagents import coordination


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/creation"])
@pytest.mark.parametrize("missing", ["project", "ancestor", "appeared"])
def test_missing_project_does_not_pin_guard_name(tmp_path, monkeypatch, owner, missing):
    root = tmp_path / owner
    actual = root / "actual"
    alias = root / "entry"
    actual.mkdir(parents=True)
    project = alias if missing == "project" else alias / "project"
    expected = actual if missing == "project" else actual / "project"
    resolve = coordination.resolve_access_path

    def appeared(target: Path):
        value = resolve(target)
        if not alias.exists():
            alias.symlink_to(actual, target_is_directory=True)
        return value

    with one_step():
        with monkeypatch.context() as patch:
            if missing == "appeared":
                patch.setattr(coordination, "resolve_access_path", appeared)
            coordination._guard_path(project)
        if not alias.exists():
            alias.symlink_to(actual, target_is_directory=True)
        if missing != "project":
            assert not expected.exists()
        assert coordination._guard_path(project) == coordination._guard_path(expected)
        expected.mkdir(exist_ok=True)
        assert coordination._root_guard_path(project, "run") == coordination._root_guard_path(expected, "run")


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/creation"])
def test_each_lookup_resolves_missing_parent_without_walking_the_leaf(tmp_path, monkeypatch, owner):
    root = tmp_path / owner
    root.mkdir(parents=True)
    project = root / "pending"
    resolved = []
    resolve = coordination.resolve_access_path

    def observe(path):
        resolved.append(path)
        return resolve(path)

    monkeypatch.setattr(coordination, "resolve_access_path", observe)
    with one_step():
        for count in (1024, 10240):
            resolved.clear()
            for _ in range(count):
                assert coordination._guard_path(project).parent == project
            assert resolved == [project] * count
            resolved.clear()
            for _ in range(count):
                assert not coordination.creation_root_sidecars_exist(project, "run")
            assert resolved == []
        actual = root / "real"
        actual.mkdir()
        project.symlink_to(actual, target_is_directory=True)
        assert coordination._guard_path(project).parent == actual
        guard = coordination._root_guard_path(actual, "run")
        guard.parent.mkdir(parents=True, exist_ok=True)
        guard.touch()
        assert coordination.creation_root_sidecars_exist(project, "run")
