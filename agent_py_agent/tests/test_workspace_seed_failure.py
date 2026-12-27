"""首次激活的依赖未发表时，按任务查询不能出现运行态。"""
import errno
import json
import os
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import home_runtime_query
from agent_py_agent.agent.user_space import run_workspace as workspace
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    home_paths_with_owner,
    owner_identity_from_owner_id,
    resolve_owner_home,
)
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("refused", ["task.yaml", "state.json"])
def test_refused_publish_before_running(tmp_path, monkeypatch, owner, refused):
    home = tmp_path / "owners" / owner
    request = workspace.EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="first", user_prompt="记录",
        request_id="request", task_id="task", run_id="run", owner_id=owner, owner_home=str(home),
        created_at="2026-12-26T10:00:00+00:00", delivery_contract={"output_dir": "first"},
    )
    root = workspace.run_workspace_paths(request).root
    paths = home_paths_with_owner(home_paths(tmp_path), resolve_owner_home(tmp_path, owner_identity_from_owner_id(owner)))
    publish = json_io._replace_with_retry
    syncs = []
    sync = os.fsync

    def count(fd):
        syncs.append(os.fstat(fd).st_ino)
        sync(fd)

    monkeypatch.setattr(os, "fsync", count)

    def reject(stage, path, **options):
        if path.name == refused:
            raise OSError(errno.ENOSPC, "no space", str(path))
        publish(stage, path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(json_io, "_replace_with_retry", reject)
        with pytest.raises(OSError) as exc:
            workspace.ensure_run_workspace(request)
        assert exc.value.errno == errno.ENOSPC
    assert home_runtime_query.home_task_workspace_payload(paths, "task") is None
    assert not (root / "work/state.json").exists()
    restored = workspace.ensure_run_workspace(replace(request, delivery_contract={"output_dir": "second"}))
    assert restored.root == root
    assert restored.delivery_contract == request.delivery_contract
    assert not restored.timeline_jsonl.exists()
    assert json.loads(restored.workspace_json.read_bytes())["run_id"] == "run"
    assert all(not path.exists() for path in (restored.collab_blackboard_md, restored.collab_messages_jsonl,
                                         restored.collab_findings_jsonl, restored.artifact_manifest_json))
    assert home_runtime_query.home_task_workspace_payload(paths, "task")["status"] == "RUNNING"
    assert syncs.count(restored.work_dir.stat().st_ino) == int(os.name != "nt")


@pytest.mark.parametrize("owner", _OWNERS)
def test_reused_manifest_waits_for_identity(tmp_path, monkeypatch, owner):
    home = tmp_path / "owners" / owner
    first = workspace.EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="first", user_prompt="记录",
        request_id="one", task_id="task", run_id="A", owner_id=owner, owner_home=str(home),
    )
    paths = workspace.ensure_run_workspace(first)
    manifest = paths.artifact_manifest_json
    entries = [{"artifact_id": "before"}]
    # 模拟此前已登记了条目的存量清单，续作不得因拒写提前接管。
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({**workspace._artifact_manifest_payload(first), "artifacts": entries}))
    tracked = (paths.workspace_json, paths.state_json, manifest)
    original = [path.read_bytes() for path in tracked]
    publish = json_io._replace_with_retry

    def reject(stage, path, **options):
        if path == paths.workspace_json:
            raise OSError(errno.ENOSPC, "no space", str(path))
        publish(stage, path, **options)

    second = replace(first, request_id="two", run_id="B")
    with monkeypatch.context() as patch:
        patch.setattr(json_io, "_replace_with_retry", reject)
        with pytest.raises(OSError) as exc:
            workspace.activate_run_workspace(paths.root, second)
        assert exc.value.errno == errno.ENOSPC
    assert [path.read_bytes() for path in tracked] == original
    workspace.activate_run_workspace(paths.root, second)
    current = json.loads(manifest.read_bytes())
    assert (current["run_id"], current["request_id"], current["artifacts"]) == ("B", "two", entries)
