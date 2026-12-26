"""深层目录的现查，链接和缺失仍与逐级解析一致。"""
import json
import os

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.memory_routing._context_paths import _resolve_relative_path
from agent_py_agent.agent.prompting_parts import thread_persona as persona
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


@pytest.mark.parametrize("n", [4500, 45000])
def test_snapshot_and_owner_file_lookups(tmp_path, monkeypatch, n):
    root = tmp_path.resolve() / "home"
    main = root / "owners/local/main"
    remote = root / "owners/providers/feishu/users/reader"
    for owner in (main, remote):
        (owner / "workspace").mkdir(parents=True)
        (owner / "workspace/note").touch()
    directory = main / "persona/thread_prefix"
    directory.mkdir(parents=True)
    record = dict(schema_version=1, epoch={}, sections=dict(agents="", soul="", user="old", diagnostics=""))
    body = json.dumps(record)
    for i in range(n):
        (directory / f"{i}.json").write_text(body)
    snapshot = directory / f"{n - 1}.json"
    calls = []

    def counted(fn):
        def call(*args, **kwargs):
            calls.append(fn.__name__)
            return fn(*args, **kwargs)
        return call

    def measure(action):
        calls.clear()
        with monkeypatch.context() as watch:
            for name in ("lstat", "stat", "fstat", "readlink", "open", "close"):
                watch.setattr(os, name, counted(getattr(os, name)))
            action()
        return len(calls)

    def read_and_invalidate():
        assert persona._read_snapshot_cached(snapshot)["sections"]["user"] == "old"
        persona._invalidate_snapshot_cache(snapshot)

    lookups = measure(read_and_invalidate)
    snapshot.write_text(body.replace("old", "new"))
    assert persona._read_snapshot_cached(snapshot)["sections"]["user"] == "new"
    snapshot.unlink()
    snapshot.symlink_to(directory / "0.json")
    with pytest.raises(ValueError, match="PERSONA_PREFIX_SYMLINK"):
        persona._read_snapshot_cached(snapshot)
    costs = []
    for owner, other in ((main, remote), (remote, main)):
        rules = policy.PathAccessPolicy.from_values(mode="normal", agent_home_root=root, owner_scope_root=owner)
        path = owner / "workspace/note"
        with step_looks.one_step():
            costs.append(measure(lambda: rules.check(path)))
            assert rules.check(path).allowed
            path.unlink()
            assert rules.check(path).allowed
            path.symlink_to(other / "workspace/note")
            assert not rules.check(path).allowed
            path.unlink()
            path.parent.rmdir()
            path.parent.symlink_to(other / "workspace")
            assert not rules.check(path).allowed
            path.parent.unlink()
            path.parent.mkdir()
            path.touch()
            assert rules.check(path).allowed
            if policy._F_GETPATH is not None and policy._PROTECTION_FD_SUPPORTED:
                # 句柄上的文件刚查完，原父目录被移走。同一次检查必须认出新路径已通到另一户。
                original = os.stat
                moved = owner / "previous"

                def switch_after_leaf(name, **options):
                    info = original(name, **options)
                    if name == path.name and options.get("dir_fd") is not None and not moved.exists():
                        path.parent.rename(moved)
                        path.parent.symlink_to(other / "workspace")
                    return info

                with monkeypatch.context() as watch:
                    watch.setattr(os, "stat", switch_after_leaf)
                    assert not rules.check(path).allowed
                path.parent.unlink()
                moved.rename(path.parent)
    print("snapshot and policy", n, lookups, costs)
    if policy._F_GETPATH is not None and policy._PROTECTION_FD_SUPPORTED:
        assert lookups <= 12
        assert max(costs) <= 5
