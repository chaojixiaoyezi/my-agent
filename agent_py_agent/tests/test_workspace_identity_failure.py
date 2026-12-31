"""无法读取的首次约定不能被新配置覆盖。"""
import errno
import json
from dataclasses import replace

import pytest

from agent_py_agent.agent.user_space import run_workspace as workspace
from agent_py_agent.tests.test_artifact_locator_flush import _OWNERS


@pytest.mark.parametrize("owner", _OWNERS)
@pytest.mark.parametrize("broken", [1, 2, b"", b"{", b"\xff", b"[]", b"{}"])
def test_cannot_read_frozen_contract(tmp_path, monkeypatch, owner, broken):
    home = tmp_path / "owners" / owner
    root = home / "runs/2026-12-26/first"
    request = workspace.EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="first", user_prompt="记录",
        request_id="request", task_id="task", run_id="run", owner_id=owner, owner_home=str(home),
        delivery_contract={"output_dir": "before"},
    )
    saved = workspace.activate_run_workspace(root, request)
    identity = saved.workspace_json
    original = identity.read_bytes()
    changed = replace(request, delivery_contract={"output_dir": "after"})
    read = workspace.read_private_text

    reads = 0
    refuse = isinstance(broken, int)

    def denied(path, *args, **kwargs):
        nonlocal reads
        if path == identity:
            reads += 1
            if reads == broken:
                raise PermissionError(errno.EACCES, "permission denied", str(path))
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        if refuse:
            patch.setattr(workspace, "read_private_text", denied)
        else:
            identity.write_bytes(broken)
        before = identity.stat()
        with pytest.raises(PermissionError if refuse else ValueError) as exc:
            workspace.activate_run_workspace(root, changed)
        assert str(identity) in str(exc.value)
        if refuse:
            assert exc.value.errno == errno.EACCES
        elif broken not in (b"[]", b"{}"):
            assert isinstance(exc.value.__cause__, (UnicodeError, json.JSONDecodeError))
    assert identity.stat().st_ino == before.st_ino
    assert identity.read_bytes() == (original if refuse else broken)
    if not refuse:
        identity.write_bytes(original)
    assert workspace.activate_run_workspace(root, changed).delivery_contract == request.delivery_contract
