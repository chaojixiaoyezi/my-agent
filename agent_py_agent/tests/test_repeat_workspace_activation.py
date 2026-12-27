"""同一运行的无变化投影与真正激活分开；所有任务和工作区均为本地合成数据。"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import replace

import pytest

from agent_py_agent.agent.user_space.run_workspace import (
    EnsureRunWorkspaceRequest,
    FinishRunWorkspaceRequest,
    activate_run_workspace,
    finish_run_workspace,
)


def _case(tmp_path, owner="local/main"):
    home = tmp_path / "owners" / owner
    root = home / "runs" / "2026-01-01" / "case"
    request = EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="sample", user_prompt="sample",
        task_id="task", request_id="request", run_id="run", owner_id=owner, owner_home=str(home),
    )
    paths = activate_run_workspace(root, request)
    marker = home / "data" / "retention_workspace_pin_revision"
    assert marker.is_file()
    return paths, request, marker


def _stamp(path):
    info = path.stat()
    return info.st_ino, info.st_mtime_ns, path.read_bytes()


@pytest.mark.skipif(os.name != "posix", reason="平台无严格目录 FD 能力时仍沿原耐久写入")
@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
def test_repeat_activation_does_not_republish_identical_running_state(tmp_path, owner):
    paths, request, pin = _case(tmp_path, owner)
    targets = [paths.workspace_json, paths.state_json, pin]
    before = [_stamp(p) for p in targets]
    assert activate_run_workspace(paths.root, request) == paths
    assert [_stamp(p) for p in targets] == before
    assert not paths.timeline_jsonl.exists()


@pytest.mark.parametrize("change", [{"request_id": "next"}, {"run_id": "next"}, {"task_id": "next"}])
def test_different_activation_still_publishes(tmp_path, change):
    paths, request, pin = _case(tmp_path)
    prior = pin.read_bytes()
    resumed = replace(request, **change)
    activate_run_workspace(paths.root, resumed)
    assert pin.read_bytes() != prior
    state = json.loads(paths.state_json.read_bytes())
    assert state["task_id"] == resumed.task_id and state["primary_run_id"] == resumed.run_id
    assert len(paths.timeline_jsonl.read_text().splitlines()) == 2


def test_resume_and_repair_do_not_use_timestamp_only_shortcut(tmp_path):
    paths, request, pin = _case(tmp_path)
    finish_run_workspace(FinishRunWorkspaceRequest(
        root=paths.root, request_id="request", run_id="run", task_id="task",
    ))
    assert json.loads(paths.state_json.read_bytes())["status"] == "DONE"
    prior = pin.read_bytes()
    activate_run_workspace(paths.root, request)
    assert pin.read_bytes() != prior
    state = json.loads(paths.state_json.read_bytes())
    assert state["status"] == "RUNNING" and "finished_at" not in state
    assert state["verification_status"] == ""
    prior = pin.read_bytes()
    state.update(progress=0.5, verification_status="FAILED", artifact_refs=["old"])
    paths.state_json.write_text(json.dumps(state))
    activate_run_workspace(paths.root, request)
    restored = json.loads(paths.state_json.read_bytes())
    assert pin.read_bytes() != prior
    assert restored["progress"] == 0 and restored["verification_status"] == ""
    assert restored["artifact_refs"] == ["old"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX 权限")
@pytest.mark.parametrize("name", ["state_json", "workspace_json"])
def test_repeat_still_tightens_private_file(tmp_path, name):
    paths, request, pin = _case(tmp_path)
    before = pin.read_bytes()
    path = getattr(paths, name)
    path.chmod(0o644)
    activate_run_workspace(paths.root, request)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert pin.read_bytes() != before


@pytest.mark.parametrize("field,value", [("updated_at", False), ("progress", False), ("updated_at", -1)])
def test_invalid_state_values_are_repaired(tmp_path, field, value):
    paths, request, pin = _case(tmp_path)
    before = pin.read_bytes()
    data = json.loads(paths.state_json.read_bytes())
    data[field] = value
    paths.state_json.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    activate_run_workspace(paths.root, request)
    after = json.loads(paths.state_json.read_bytes())
    assert pin.read_bytes() != before
    assert type(after["progress"]) is float and after["progress"] == 0
    assert type(after["updated_at"]) is float and after["updated_at"] > 0
