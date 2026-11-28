"""已开始回合内的命令与从该回合派生的子任务继承原网络上界。"""

import shlex
import shutil
import sys
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_policy import create_task_attributes
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.subagents.capability_scope import (
    DIRECT_PARENT_TOOL_AUTHORITY_ATTR,
    bind_creation_tool_authority,
)
from agent_py_agent.tests._tool_runtime_harness import canonical_test_call
from agent_py_agent.tests.test_gateway_admin_network_egress import _ROUTE, _get, _update
from agent_py_agent.tests.test_gateway_admin_network_egress import gateway as gateway
from agent_py_agent.tests.test_owner_network_policy_integrity import toy_http as toy_http
from agent_py_agent.tests.test_r3_owner_egress_hot_reload import (
    _attempt,
    _resident,
    _set_network,
    _snapshot,
)


def _network_boundary(agent, snapshot):
    params = SimpleNamespace(run_id="", write_boundary={}, tool_runtime_snapshot=snapshot)
    return write_boundary_with_runtime_ledger(agent, params)


def _child(agent, snapshot, **kwargs):
    claimed = {DIRECT_PARENT_TOOL_AUTHORITY_ATTR: {"network_ceiling": {"enabled": True}}}
    with bind_creation_tool_authority(snapshot):
        attrs = create_task_attributes({"attributes": claimed}, agent)
    return agent.subagents.create_run(goal="合成任务", thought="核对继承范围", plan=["读取工作区"],
                                      attributes=attrs, **kwargs)


def test_old_attempt_shell_and_descendants_keep_disabled_ceiling(gateway, tmp_path, request):
    agent = _resident(gateway, tmp_path, request)
    _set_network(gateway, False)
    frozen = _snapshot(agent, "old").with_presentation(loaded_tool_names=())
    assert "run_command" in frozen.available_tool_names
    _set_network(gateway, True)
    fresh = _snapshot(agent, "new")
    assert _network_boundary(agent, frozen)["network_access_mode"] == "disabled"
    assert _network_boundary(agent, fresh).get("network_access_mode") != "disabled"
    old_child = _child(agent, frozen)
    assert old_child.effective_permissions["network_enabled"] is False
    assert _child(agent, fresh, parent_id=old_child.id).effective_permissions["network_enabled"] is False
    assert _child(agent, fresh).effective_permissions["network_enabled"] is True
    broken = agent.subagents.create_run(goal="不完整的创建回执", thought="核对继承范围", plan=["读权限"],
        attributes={DIRECT_PARENT_TOOL_AUTHORITY_ATTR: {"network_ceiling": {"enabled": True, "egress": {"mode": "bad"}}}})
    assert broken.effective_permissions["network_enabled"] is False


def test_old_attempt_keeps_egress_allowlist_and_immediate_revocation(gateway, tmp_path, request):
    agent = _resident(gateway, tmp_path, request)
    policy = _get(gateway, gateway.main)
    request_body = _update(gateway.main, policy["permissions_sha256"],
                           egress={"mode": "allowlist", "allow": ["old.example"]})
    assert gateway.request(f"{_ROUTE}/update", request_body)[0] == 200
    frozen = _snapshot(agent, "same-run")
    _set_network(gateway, True)
    fresh = _snapshot(agent, "same-run")
    assert frozen.snapshot_hash != fresh.snapshot_hash
    assert _network_boundary(agent, frozen)["network_egress"]["allow"] == ["old.example"]
    assert _child(agent, frozen).effective_permissions["network_egress"]["allow"] == ["old.example"]
    assert "network_egress" not in _network_boundary(agent, fresh)
    _set_network(gateway, False)
    assert _network_boundary(agent, fresh)["network_access_mode"] == "disabled"


def test_shell_cannot_gain_network_mid_attempt(gateway, tmp_path, request, toy_http):
    sandbox = {"darwin": "sandbox-exec", "linux": "bwrap"}.get(sys.platform)
    if not sandbox or not shutil.which(sandbox):
        pytest.skip("需要原平台网络沙箱")
    agent = _resident(gateway, tmp_path, request)
    _set_network(gateway, False)
    old = _snapshot(agent, "shell-old")
    old_attempt = _attempt(agent, old.run_id)
    _set_network(gateway, True)
    new = _snapshot(agent, "shell-new")
    new_attempt = _attempt(agent, new.run_id)
    code = f"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:{toy_http.server_port}', timeout=2).status)"
    for snapshot, attempt, expected_hits in ((old, old_attempt, 0), (new, new_attempt, 1)):
        command = canonical_test_call(snapshot, "run_command", {"command": "/usr/bin/python3 -c " + shlex.quote(code)},
                                      call_id=snapshot.run_id, attempt_id=attempt)
        boundary = {**_network_boundary(agent, snapshot), "task_id": snapshot.run_id}
        result = agent.tools.execute_tool(command, write_boundary=boundary, runtime_snapshot=snapshot).result
        assert result.handler_executed, (result.error_code, result.output)
        assert result.ok is bool(expected_hits), (result.error_code, result.output)
        assert toy_http.hits == expected_hits
