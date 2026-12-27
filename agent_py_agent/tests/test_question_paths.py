"""同一步只问一次目录身份。执行、换步和自己改名后仍按磁盘裁决。"""
import os
import subprocess
import sys
from collections import Counter
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core._tool_loop_service import _conversation_visible_write_roots
from agent_py_agent.agent.capability.agents_source_files import AgentsContractError, read_source_bytes, source_descriptor
from agent_py_agent.agent.common import step_looks as looks
from agent_py_agent.agent.common.home_paths import canonical_task_root
from agent_py_agent.agent.conversation.workspace_paths import validated_durable_work_path
from agent_py_agent.agent.io.sqlite_scope import release_idle_scope_connections
from agent_py_agent.agent.runtime_db.recovery_guard import sqlite_wakeup
from agent_py_agent.agent.tooling.workspace_scopes import authoritative_workspace_scopes

pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要真实目录句柄和符号链接")


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_qpath"])
def owner(tmp_path, request):
    home = tmp_path.resolve() / "owners" / request.param
    (home / "runs/day/key").mkdir(parents=True)
    return home


def _views(owner, target):
    policy = SimpleNamespace(resource_scopes=SimpleNamespace(mode="from_arguments", parameter_names=["path"]))
    scopes = authoritative_workspace_scopes(workspace_root=owner, write_boundary={}, policy=policy, arguments={"path": str(target)})
    visible = _conversation_visible_write_roots({"allowed_write_roots": [str(target)]}, str(owner / "tasks"))
    return scopes, visible


@pytest.mark.parametrize("n", [1000, 10000])
def test_one_look_per_level(owner, monkeypatch, n):
    task = owner / "runs/day/key"
    calls, original = Counter(), os.lstat

    def count(path, **options):
        calls[str(path)] += 1
        return original(path, **options)

    monkeypatch.setattr(os, "lstat", count)
    with sqlite_wakeup():
        for _ in range(n):
            assert looks.step_real_path(owner, strict=True) == owner
            assert _views(owner, task) == ((f"workspace:{task}",), [str(task)])
            assert len(tuple(looks.path_chain(task))) == len(task.parts)
    assert calls == Counter(map(str, (*task.parents, task, owner / "tasks")))


@pytest.mark.parametrize("boundary", ["step", "tool", "write"])
def test_repointed_parent(owner, boundary):
    task, other = owner / "runs/day/key", owner.parents[1] / "elsewhere"
    other.mkdir()
    (task / "file").write_bytes(b"mine")
    (other / "file").write_bytes(b"other")
    with sqlite_wakeup():
        assert _views(owner, task) == ((f"workspace:{task}",), [str(task)])
        assert read_source_bytes(task / "file")[0] == b"mine"
        assert canonical_task_root(owner, task) == (owner / "runs", task)
        assert validated_durable_work_path(owner, task, "task") == task
        if boundary == "tool":
            release_idle_scope_connections()
        subprocess.run([sys.executable, "-I", "-c",
                        "import os,sys; p,t=sys.argv[1:]; os.rename(p,p+'.old'); os.symlink(t,p)", task, other], check=True)
        with pytest.raises(AgentsContractError):
            with source_descriptor(task / "file", writable=True):
                pytest.fail("不能写入换链后的文件")
        assert canonical_task_root(owner, task) is None
        with pytest.raises(ValueError, match="outside"):
            validated_durable_work_path(owner, task, "task")
        if boundary == "write":
            looks.forget_file(task)
        if boundary != "step":
            assert _views(owner, task) == ((f"workspace:{other}",), [str(other)])
    with sqlite_wakeup():
        assert _views(owner, task) == ((f"workspace:{other}",), [str(other)])
        with pytest.raises(AgentsContractError):
            read_source_bytes(task / "file")
        assert (other / "file").read_bytes() == b"other"
