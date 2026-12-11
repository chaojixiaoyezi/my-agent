"""工作流业务工具的显示名和操作账本身份可独立核验。"""

import json

import pytest

from agent_py_agent.agent.contracts.tool_operation_reference import ToolOperationReference
from agent_py_agent.agent.gateway_parts import business_api
from agent_py_agent.agent.runtime_db.managed_operation_store import ManagedOperationStore
from agent_py_agent.agent.workflows.run_store import WorkflowRunStore
from agent_py_agent.tests.test_acceptance_workflow_native_ports import (  # noqa: F401
    flow,
    host,
    local_run,
)


def _enable_business_tool(agent, *, allowed_action=None):
    from agent_py_agent.agent.gateway_parts.business_host_ports import wire_business_host_ports

    wire_business_host_ports(agent)
    agent.business_operation_store = agent.tools.operation_store
    business_api.register_business_tools(agent)
    agent._current_run_params.allowed_tools.append("business_space")
    if allowed_action is not None:
        agent._current_run_params.allowed_tools.append(f"business_space:{allowed_action}")
    assert isinstance(agent.tools.operation_store, ManagedOperationStore)


def _space_definition(tool_name="business_space", *, action="spaces.create"):
    return flow("m35-space-create", [{
        "step_id": "create",
        "name": "create",
        "mode": "tool_call",
        "tool_spec": {
            "tool_name": tool_name,
            "arguments": {
                **({"action": action} if action is not None else {}),
                "request_id": "m35-create-request",
                "idempotency_key": "m35-create-idempotency",
                "params": {"name": "M35 workspace"},
            },
        },
    }])


@pytest.mark.parametrize("tool_name,action", [
    ("business_space", "spaces.create"),
    ("business_spaces_create", None),
])
def test_space_create_binds_original_operation(host, tool_name, action):  # noqa: F811
    _enable_business_tool(host)
    result, run = local_run(host, _space_definition(tool_name, action=action))

    assert result.ok and run.status == "succeeded", run.to_dict()
    facts = run.steps[0].escalation_result
    assert "tool_operation_binding" in facts, facts
    binding = facts["tool_operation_binding"]
    receipt = facts["tool_receipt"]
    ref = ToolOperationReference.from_dict(binding["operation_reference"])
    assert ref == ToolOperationReference.from_dict(receipt["operation_reference"])
    assert ref == ToolOperationReference(
        display_name="business_space", domain="business_space", action="spaces.create",
        storage_namespace="business_spaces_create", operation_id=binding["operation_id"], args_hash=binding["args_hash"],
    )
    assert binding["tool_name"] == ref.storage_tool_name
    assert receipt["tool_name"] == ref.display_name
    frozen = WorkflowRunStore(host.home_paths.owner_home_dir).load_workflow_snapshot(run.workflow_run_id)
    assert frozen["steps"][0]["tool_spec"]["tool_name"] == tool_name


@pytest.mark.parametrize("tool_name,action", [
    ("business_space", "spaces.create"),
    ("business_spaces_create", None),
    ("business_spaces_create", "spaces.list"),
])
def test_legacy_decode_keeps_action_authorization(host, monkeypatch, tool_name, action):  # noqa: F811
    _enable_business_tool(host, allowed_action="spaces.list")
    writes = []
    original = business_api.execute_business

    def count_write(request, *args, **kwargs):
        if request.get("action") == "spaces.create":
            writes.append(request)
        return original(request, *args, **kwargs)

    monkeypatch.setattr(business_api, "execute_business", count_write)
    result, run = local_run(host, _space_definition(tool_name, action=action))
    assert not result.ok and run.status == "failed"
    assert run.steps[0].escalation_result["effect_outcome"] == "not_started"
    assert writes == []




