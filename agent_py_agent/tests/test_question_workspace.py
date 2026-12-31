"""同一次目录声明按拼写去重，重新受理和权限变更不沿用此前的路径。"""
from pathlib import Path

import pytest

from agent_py_agent.agent import path_access_policy as policy
from agent_py_agent.agent.common.step_looks import one_step
from agent_py_agent.agent.gateway_parts.workspace_scope import (
    GatewayWorkspaceScopeError,
    gateway_request_workspace_scope,
    prepare_gateway_workspace_receipt,
    revalidate_gateway_workspace_receipt,
)
from agent_py_agent.tests.test_r2_portal_workspace_receipt import _agent, _ask


@pytest.mark.parametrize("n", [4500, 45000])
def test_roots_resolved_once_per_check(tmp_path, monkeypatch, n):
    agent = _agent(tmp_path, access="full-access")
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project)
    request = _ask(project, *([project, alias] * (n // 2)))
    calls = []
    resolve, real, normalized = Path.resolve, policy.real_path, policy._resolve_root_path

    def counted(function):
        def call(path, *args, **kwargs):
            if Path(path).is_relative_to(tmp_path):
                calls.append(str(path))
            return function(path, *args, **kwargs)
        return call

    with one_step():
        with monkeypatch.context() as watch:
            watch.setattr(Path, "resolve", counted(resolve))
            watch.setattr(policy, "real_path", counted(real))
            watch.setattr(policy, "_resolve_root_path", counted(normalized))
            assert gateway_request_workspace_scope(agent, request) == (str(project), (str(project),))
        print("roots", n, len(calls))
        assert len(calls) < 15
        record = prepare_gateway_workspace_receipt(agent, request)
        agent.config.access_mode = "workspace-only"
        with pytest.raises(GatewayWorkspaceScopeError, match="WorkspaceOnly"):
            revalidate_gateway_workspace_receipt(agent, record)
        agent.config.access_mode = "full-access"
        alias.unlink()
        alias.symlink_to(agent.home_paths.root)
        with pytest.raises(GatewayWorkspaceScopeError):
            revalidate_gateway_workspace_receipt(agent, record, request=request)
        agent.config.my_agent_owner_provider = "feishu"
        with pytest.raises(GatewayWorkspaceScopeError, match="远程"):
            revalidate_gateway_workspace_receipt(agent, record)
