"""旧目录只按完整名称确认缺失，下一步重查目录与上级的身份。"""
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.gateway_parts.request_context import (
    _existing_gateway_workspace_path as locate,
)


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/member"])
@pytest.mark.parametrize("size", [1024, 10240])
def test_gone_and_changed_folders(tmp_path, monkeypatch, owner, size):
    day = tmp_path / "owners" / owner / "runs/2026-12-27"
    day.mkdir(parents=True)
    paths = [day / str(i) for i in range(size)]
    seen, walks = [], []
    lstat, resolve = os.lstat, Path.resolve

    def check(path, **options):
        seen.append(path)
        return lstat(path, **options)

    def walk(path, **options):
        walks.append(path)
        return resolve(path, **options)

    with monkeypatch.context() as patch, step_looks.one_step():
        patch.setattr(os, "lstat", check)
        patch.setattr(Path, "resolve", walk)
        assert all(not locate(path) for path in paths)
        print(owner, size, len(walks), len(seen))
        assert not walks and seen == list(map(str, paths))
    first, second = paths[:2]
    first.mkdir()
    second.mkdir()
    with step_looks.one_step():
        assert [locate(p) for p in (first, second)] == [str(first), str(second)]
    first.rmdir()
    with step_looks.one_step():
        assert not locate(first)
    first.symlink_to(second, target_is_directory=True)
    with step_looks.one_step():
        assert not locate(first)
    day.symlink_to(day.rename(day.with_name("original")), target_is_directory=True)
    with step_looks.one_step():
        assert not locate(second)


def test_a_project_moved_behind_a_link_is_still_found(tmp_path):
    """本人把项目搬到别的盘、在原处留下链接，续接照常进得去。断掉的链接和普通文件不是目录。"""
    project, moved = tmp_path / "project", tmp_path / "disk/project"
    moved.mkdir(parents=True)
    project.symlink_to(moved, target_is_directory=True)
    with step_looks.one_step():
        assert locate(project) == str(moved.resolve())
    moved.rmdir()
    with step_looks.one_step():
        assert not locate(project)
    moved.write_text("not a folder")
    with step_looks.one_step():
        assert not locate(project)
