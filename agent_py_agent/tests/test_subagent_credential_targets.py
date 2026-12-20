"""子任务只发现本任务的目标。固定脚本与命令在解析其他卡片或启动前说明缺少的授权。"""
from __future__ import annotations

import json

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_policy import create_run_params
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation.host_actor import task_host_actor
from agent_py_agent.agent.user_space.task_credential_material import HostCredentialUse
from agent_py_agent.agent.user_space.task_credentials import credential_origin
from agent_py_agent.tests.test_monitor_card_handoff import _tui
from agent_py_agent.tests.test_space_shared_credential_pool import (
    _as,
    _create_job,
    _no_secret,
    _scheduled_run,
    _space,
    _submit,
    _tool,
)


def _url(alias):
    return f"https://{alias}.example.test"


def _new_parent(space):
    if space.kind == "main":
        _tui(space)
    else:
        _as(space, space.actor)


def _delegate(agent):
    tools = ["request_credentials", "run_command", "schedule"]
    if "scripts" in agent.tools.tools:
        tools.append("scripts")
    params = create_run_params(agent, {"goal": "检查已保存脚本"}, "检查已保存脚本", tools)
    run = agent.subagents.create_run(params=params)
    run = agent.subagents.lifecycle.prepare_runner_attempt(run.id)
    agent._current_run_params = RunParams(
        task_id=run.root_id, run_id=run.id, attempt_id=run.runner_active_attempt_id,
        context_scope="task_local", task_attributes=run.attributes, host_channel_actor=task_host_actor(agent, run),
    )


def _save(space, alias, reference):
    store = ScriptStore(space.agent.home_paths.owner_home_dir, workspace_root=space.agent.root)
    descriptor = AssetDescriptor.from_dict({
        "id": alias, "kind": "script", "name": "核对目标", "metadata": {"effects": "read_only"},
        "access_targets": [{"target_id": "api", "type": "http", "endpoint": _url(alias) + "/api"}],
        "credential_refs": [{"credential_ref": reference, "alias": alias}],
    })
    store.save_script(descriptor, "print('started')\n")


@pytest.fixture
def delegated(tmp_path, request):
    space = _space(tmp_path, request.param)
    refs = {
        alias: _submit(space, _url(alias), alias=alias, secret=f"Synthetic-unrelated-{alias}-input")
        for alias in ("billing", "catalog", "reports", "inventory")
    }
    _new_parent(space)
    refs["orders"] = _submit(space, _url("orders"), alias="orders", secret="Synthetic-orders-input")
    if space.kind != "group":
        _save(space, "billing", refs["billing"])
        _save(space, "orders", refs["orders"])
    parent = _tool(space, "request_credentials", {"operation": "list"})
    assert parent.ok and len(json.loads(parent.output)["credentials"]) == 5
    _delegate(space.agent)
    return space, refs


def _check_discovery(space, refs):
    listed = _tool(space, "request_credentials", {"operation": "list"})
    assert listed.ok, listed.output
    discovery = json.loads(listed.output)
    assert [item["credential_ref"] for item in discovery["credentials"]] == [refs["orders"]]
    assert discovery["credentials"][0]["alias"] == "orders"
    for alias, reference in refs.items():
        if alias != "orders":
            assert reference not in listed.output and _url(alias) not in listed.output
    assert discovery == listed.metadata["handler_details"]["credential_discovery"]
    found = _tool(space, "request_credentials", {"operation": "find", "url": _url("orders")})
    assert found.ok and json.loads(found.output)["selected_credential_ref"] == refs["orders"]
    other = _tool(space, "request_credentials", {"operation": "find", "url": _url("billing")})
    assert other.ok and json.loads(other.output)["credentials"] == []
    assert not json.loads(other.output)["selected_credential_ref"]
    _no_secret(space, listed.output, found.output, other.output)


@pytest.mark.parametrize("delegated", ["main", "user", "group"], indirect=True)
def test_only_signed_task_card_is_visible_including_ledger_and_find(delegated):
    space, refs = delegated
    space.agent._current_run_params.task_attributes["credential_targets"] = ["billing"]
    _check_discovery(space, refs)
    status = _tool(space, "request_credentials", {"operation": "status", "credential_ref": refs["billing"]})
    assert not status.ok and status.error_code == "CREDENTIAL_NOT_AUTHORIZED"
    assert _url("billing") not in status.output


def _assert_denied(result, target):
    assert not result.ok and result.error_code == "CREDENTIAL_NOT_AUTHORIZED", result.output
    assert result.effect_outcome == "not_started"
    details = result.metadata["handler_details"]
    denial = details["credential_space"]
    assert denial["reason"] == "target_not_granted"
    assert denial["target"] == target and denial["granted_to_task"] is False
    assert denial["authorization_required_from"] == "original_requester"
    assert denial["authorization_channel"] == "original_chat"
    assert target in result.output and "原聊天" in result.output and "原发起人" in result.output
    assert "operation=" not in result.output and "另存为新的" not in result.output


@pytest.mark.parametrize("options", [{}, {"credentials": ["orders"]}])
@pytest.mark.parametrize("delegated", ["main", "user"], indirect=True)
def test_script_binding_wins_before_any_other_target_is_resolved(delegated, monkeypatch, options):
    space, refs = delegated
    calls = []
    resolve = HostCredentialUse.resolve_space_target

    def record(self, target, **kwargs):
        calls.append(target)
        return resolve(self, target, **kwargs)

    monkeypatch.setattr(HostCredentialUse, "resolve_space_target", record)
    result = _tool(space, "scripts", {
        "action": "run", "script_id": "billing", "inputs": {"link": _url("orders")}, **options,
    })
    _assert_denied(result, "billing")
    data = json.loads(result.output)
    assert data["started"] is False and data["credential_space"]["binding_source"] == "script"
    assert calls in ([], ["billing"])
    assert all(ref not in result.output for ref in refs.values())
    _no_secret(space, result.output, result.metadata)


@pytest.mark.parametrize("delegated", ["main", "user"], indirect=True)
def test_automatic_script_resolution_uses_one_granted_binding(delegated):
    space, refs = delegated
    result = _tool(space, "scripts", {"action": "run", "script_id": "orders"})
    assert result.ok, result.output
    data = json.loads(result.output)
    assert data["started"] and data["credential_resolution"]["credential_ref"] == refs["orders"]
    assert data["credential_resolution"]["auto_resolved"] is True
    _no_secret(space, result.output, result.metadata)


@pytest.mark.parametrize("delegated", ["main", "user", "group"], indirect=True)
def test_command_target_and_reference_cannot_use_another_task_card(delegated):
    space, refs = delegated
    for options, target in [
        ({"credential_target": "billing"}, "billing"),
        ({}, credential_origin(_url("billing"))),
    ]:
        result = _tool(space, "run_command", {
            "command": f'echo "${{MY_AGENT_CREDENTIAL_FILE:+present}}" {_url("billing")}', **options,
        })
        _assert_denied(result, target)
        assert '"granted_to_task": false' in result.output
        _no_secret(space, result.output, result.metadata)
    result = _tool(space, "run_command", {"command": "echo started", "credential_ref": refs["billing"]})
    assert not result.ok and result.error_code == "CREDENTIAL_NOT_AUTHORIZED", result.output
    assert result.effect_outcome == "not_started" and "原聊天" in result.output


@pytest.mark.parametrize("kind", ["main", "user", "group"])
def test_active_parent_job_limits_discovery_and_does_not_override_script(tmp_path, kind):
    space = _space(tmp_path, kind)
    refs = {
        alias: _submit(space, _url(alias), alias=alias, secret=f"Synthetic-monitor-{alias}-input")
        for alias in ("orders", "billing", "catalog", "reports", "inventory")
    }
    if kind != "group":
        _save(space, "billing", refs["billing"])
    _new_parent(space)
    other = _create_job(space, ["reports"])
    job = _create_job(space, ["orders"])
    _scheduled_run(space, job)
    _delegate(space.agent)
    _check_discovery(space, refs)
    shown = _tool(space, "schedule", {"action": "get", "job_id": other})
    assert shown.ok and "reports" not in shown.output
    if kind != "group":
        denied = _tool(space, "scripts", {"action": "run", "script_id": "billing"})
        _assert_denied(denied, "billing")
    else:
        denied = _tool(space, "run_command", {"command": "echo started", "credential_target": "billing"})
        _assert_denied(denied, "billing")
    command = _tool(space, "run_command", {"command": 'echo "${MY_AGENT_CREDENTIAL_FILE:+present}"'})
    assert command.ok, command.output
    assert command.metadata["handler_details"]["credential_resolution"]["credential_ref"] == refs["orders"]
