"""子任务只发现本任务的目标。固定脚本与命令在解析其他卡片或启动前说明缺少的授权。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.create_policy import create_run_params
from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.conversation.host_actor import task_host_actor
from agent_py_agent.agent.plugin_runtime import PluginProxyTool
from agent_py_agent.agent.tooling.host_output_redaction import turn_credential_redaction
from agent_py_agent.agent.tooling.models import ToolHandlerOutcome
from agent_py_agent.agent.user_space.task_credential_material import HostCredentialUse
from agent_py_agent.agent.user_space.task_credentials import credential_origin
from agent_py_agent.tests.test_monitor_card_handoff import _tui
from agent_py_agent.tests.test_space_shared_credential_pool import (
    _as,
    _bearer,
    _create_job,
    _network,
    _no_secret,
    _release,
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
    tools = ["request_credentials", "run_command", "schedule", "web_fetch"]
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


def _browser_fill(space, reference, phases):
    # 只模拟安装身份和浏览器端的文档/填表回执，保留真实 fill 分派、会话校验和宿主凭据授权。
    agent = space.agent
    params = agent._current_run_params
    redaction = write_boundary_with_runtime_ledger(agent, params)["_host_output_redaction"]
    use = redaction._credential_use.begin_invocation(redaction)
    installation = SimpleNamespace(manifest=SimpleNamespace(plugin_id="browser-lite", tools=()))
    transport = object()
    client = SimpleNamespace(
        installation=installation, activation_ref=SimpleNamespace(require=lambda: installation),
        is_running=lambda: True, connection=lambda: transport,
    )
    tool = PluginProxyTool(client, "fill", SimpleNamespace(name="fill"), None, transport=transport)
    identity = {"installation_ref": "1" * 64, "package_sha256": "2" * 64, "activation_id": "test", "tool": "fill"}
    tool._verify_browser_lite_consumer = lambda ref: (installation, identity)

    def send(_params, _context, meta):
        phases.append(meta["credential_fill"]["phase"])
        page = {"origin": credential_origin(_url("billing")), "target_id": "entry",
                "document_id": "page", "generation": "one"}
        return ToolHandlerOutcome("fill", True, json.dumps({"result": page}))

    tool._execute_with_meta = send
    try:
        return tool.execute_scoped(
            {"selector": "#field", "credential_ref": reference, "field": "secret"},
            SimpleNamespace(credential_use=use, execution_authority_check=None),
        )
    finally:
        use.disarm()
        turn_credential_redaction(agent, params).close()


@pytest.mark.parametrize("kind", ["main", "user", "group"])
@pytest.mark.parametrize("consumer", ["web_fetch", "fill"])
def test_explicit_card_needs_child_grant_before_sending_or_filling(tmp_path, monkeypatch, kind, consumer):
    space = _space(tmp_path, kind)
    reference = _submit(space, _url("billing"), alias="billing", secret="Synthetic-explicit-foreign")
    _new_parent(space)
    sent, accepted = _network(monkeypatch)
    accepted[_bearer(space.secrets[0])] = 200
    phases = []

    def invoke():
        if consumer == "fill":
            return _browser_fill(space, reference, phases)
        return _tool(space, "web_fetch", {"url": _url("billing") + "/api", "credential_ref": reference})

    parent = invoke()
    assert parent.ok, parent.output
    assert phases == ["inspect", "apply"] if consumer == "fill" else len(sent) == 1
    phases.clear()
    sent.clear()
    _delegate(space.agent)
    denied = invoke()
    assert not denied.ok and denied.error_code == "CREDENTIAL_NOT_AUTHORIZED", denied.output
    assert denied.effect_outcome == "not_started"
    assert all(word in denied.output for word in ("当前子任务", "授权", "原发起人", "原聊天"))
    action = denied.next_action if consumer == "fill" else denied.metadata.get("next_action", "")
    assert "cred_" not in denied.output and "operation=" not in action
    assert not sent and phases == (["inspect"] if consumer == "fill" else [])
    _no_secret(space, parent.output, denied.output)


@pytest.mark.parametrize("delegated", ["main", "user", "group"], indirect=True)
def test_auto_fetch_propagates_inactive_child_scope_before_anonymous_request(delegated, monkeypatch):
    space, _refs = delegated
    sent, _accepted = _network(monkeypatch)
    monkeypatch.setattr("agent_py_agent.agent.user_space.task_credential_verification.current_consumer_run",
                        lambda agent: ("another-root", {}))
    result = _tool(space, "web_fetch", {"url": _url("orders") + "/api"})
    assert not result.ok and result.error_code == "CREDENTIAL_TASK_NOT_ACTIVE", result.output
    assert "原任务" in result.output and result.effect_outcome == "not_started"
    assert not sent


@pytest.mark.parametrize("delegated", ["main", "user"], indirect=True)
@pytest.mark.parametrize("sites", [[], ["orders", "billing"]])
def test_legacy_script_opaque_binding_reports_only_its_site(delegated, sites):
    space, refs = delegated
    store = ScriptStore(space.agent.home_paths.owner_home_dir, workspace_root=space.agent.root)
    store.save_script(AssetDescriptor.from_dict({
        "id": "legacy", "kind": "script", "name": "旧记录", "metadata": {"effects": "read_only"},
        "access_targets": [{"target_id": site, "type": "http", "endpoint": _url(site)} for site in sites],
        "credential_refs": [{"credential_ref": refs["billing"]}],
    }), "print('started')\n")
    result = _tool(space, "scripts", {"action": "run", "script_id": "legacy"})
    _assert_denied(result, credential_origin(_url("billing")))
    payload = json.loads(result.output)
    assert not payload["started"] and payload["credential_space"]["binding_source"] == "script"
    assert "cred_" not in result.output and "orders" not in result.output
    assert refs["billing"] not in json.dumps(result.metadata["handler_details"])


@pytest.mark.parametrize("delegated", ["main", "user"], indirect=True)
def test_multi_script_refusal_explains_grant_for_each_declared_site(delegated):
    space, refs = delegated
    store = ScriptStore(space.agent.home_paths.owner_home_dir, workspace_root=space.agent.root)
    store.save_script(AssetDescriptor.from_dict({
        "id": "multi", "kind": "script", "name": "联合查询", "metadata": {"effects": "read_only"},
        "credential_refs": [{"credential_ref": refs[site]} for site in ("orders", "billing")],
    }), "print('started')\n")
    for options in ({}, {"credentials": ["inventory"]}):
        result = _tool(space, "scripts", {"action": "run", "script_id": "multi", **options})
        _assert_denied(result, credential_origin(_url("billing")))
        payload = json.loads(result.output)
        assert not payload["started"] and payload["credential_space"]["binding_source"] == "script"
        assert payload["credential_space"]["targets"] == [
            {"target": credential_origin(_url("orders")), "granted_to_task": True},
            {"target": credential_origin(_url("billing")), "granted_to_task": False},
        ]
        assert "cred_" not in result.output and "inventory" not in result.output
        assert _url("orders") in payload["error_message"] and _url("billing") in payload["error_message"]


@pytest.mark.parametrize("kind", ["main", "user"])
def test_multi_script_distinguishes_bound_aliases_at_one_site(tmp_path, kind):
    space = _space(tmp_path, kind)
    url = _url("shared")
    other = _submit(space, url, alias="billing", secret="Synthetic-billing-other-task")
    _new_parent(space)
    current = _submit(space, url, alias="orders", secret="Synthetic-orders-this-task")
    store = ScriptStore(space.agent.home_paths.owner_home_dir, workspace_root=space.agent.root)
    store.save_script(AssetDescriptor.from_dict({
        "id": "shared", "kind": "script", "name": "同站点两项绑定", "metadata": {"effects": "read_only"},
        "credential_refs": [{"credential_ref": current, "alias": "orders"},
                            {"credential_ref": other, "alias": "billing"}],
    }), "print('started')\n")
    _delegate(space.agent)
    result = _tool(space, "scripts", {"action": "run", "script_id": "shared"})
    _assert_denied(result, "billing")
    payload = json.loads(result.output)
    assert not payload["started"] and "cred_" not in result.output
    assert all(text in payload["error_message"] for text in ("orders", "billing", url))
    assert payload["credential_space"]["targets"] == [
        {"target": "orders", "origin": credential_origin(url), "granted_to_task": True},
        {"target": "billing", "origin": credential_origin(url), "granted_to_task": False},
    ]
    _no_secret(space, result.output, result.metadata)

    # 显式选择脚本声明的一项时，只消费这一项，仍逐项核对任务授权。
    run = {"action": "run", "script_id": "shared"}
    denied = _tool(space, "scripts", {**run, "credentials": ["billing"]})
    _assert_denied(denied, "billing")
    assert "cred_" not in denied.output and json.loads(denied.output)["credential_space"]["binding_source"] == "script"
    allowed = _tool(space, "scripts", {**run, "credentials": ["orders"]})
    assert allowed.ok, allowed.output
    started = json.loads(allowed.output)
    assert started["started"] and started["credential_resolution"]["credential_ref"] == current
    assert other not in allowed.output


@pytest.mark.parametrize("kind", ["main", "user"])
def test_legacy_script_keeps_site_when_successor_is_not_granted(tmp_path, kind):
    space = _space(tmp_path, kind)
    _new_parent(space)
    agent = space.agent
    parent = agent._current_run_params
    url = _url("billing")
    old = _submit(space, url, alias="billing", secret="Synthetic-legacy-first")
    store = ScriptStore(agent.home_paths.owner_home_dir, workspace_root=agent.root)
    store.save_script(AssetDescriptor.from_dict({
        "id": "rotated", "kind": "script", "name": "旧站点", "metadata": {"effects": "read_only"},
        "credential_refs": [{"credential_ref": old}],
    }), "print('started')\n")
    _new_parent(space)
    _submit(space, url, alias="billing", secret="Synthetic-legacy-replacement")
    _release(space)
    agent.conversation_store.claims.acquire({
        "thread_id": parent.task_attributes["conversation_thread_id"], "task_id": parent.task_id,
        "reason": "thread_goal_continue",
    })
    agent._current_run_params = parent
    _delegate(agent)
    result = _tool(space, "scripts", {"action": "run", "script_id": "rotated"})
    _assert_denied(result, credential_origin(url))
    payload = json.loads(result.output)
    assert payload["credential_space"]["binding_source"] == "script"
    assert not payload["started"] and "cred_" not in result.output and url in payload["error_message"]
    _no_secret(space, result.output, result.metadata)


@pytest.mark.parametrize("delegated", ["main", "user"], indirect=True)
def test_legacy_script_keeps_authorized_exact_binding(delegated):
    space, refs = delegated
    store = ScriptStore(space.agent.home_paths.owner_home_dir, workspace_root=space.agent.root)
    store.save_script(AssetDescriptor.from_dict({
        "id": "exact", "kind": "script", "name": "已授权的旧记录", "metadata": {"effects": "read_only"},
        "credential_refs": [{"credential_ref": refs["orders"]}],
    }), "print('started')\n")
    result = _tool(space, "scripts", {"action": "run", "script_id": "exact"})
    assert result.ok, result.output
    payload = json.loads(result.output)
    receipt = payload["credential_execution"]
    assert payload["started"] and receipt["origin"] == credential_origin(_url("orders"))
    assert receipt["credential_ref"] == receipt["effective_credential_ref"] == refs["orders"]
    _no_secret(space, result.output, result.metadata)
