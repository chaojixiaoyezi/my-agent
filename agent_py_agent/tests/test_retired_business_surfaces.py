"""仅用合成配置和原集合事务验证退役边界。"""
import json
from dataclasses import fields
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.command_catalog import COMMAND_INDEX
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.plugin_host.action_specs import action_spec
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.settings.config import AgentConfig, load_config
from agent_py_agent.agent.tooling.action_policy import get_snapshot
from agent_py_agent.agent.tooling.admin_controls_tool import AdminControlsTool
from agent_py_agent.agent.tooling.registry_auth import normalize_tool_grants
from agent_py_agent.agent.tooling.versioned_input_decoder import RETIRED_BUSINESS_TOOLS
from agent_py_agent.agent.user_space.owner_policy import OwnerServiceStore
from agent_py_agent.tests.test_schedule_control import _agent


@pytest.mark.parametrize("name", ("space", "team"))
def test_retired_slash_is_consumed_without_exposing_a_command(name):
    parsed = parse_conversation_control(f"/{name.upper()} call {{}}")
    assert parsed is not None
    assert parsed.kind == name
    assert parsed.operation == "removed"
    assert name not in COMMAND_INDEX


@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/ou_fixture"))
def test_request_history_reads_an_old_space_snapshot_without_changing_it(owner):
    from agent_py_agent.agent.gateway_parts.request_space import (
        REQUEST_SPACE_KEY,
        read_legacy_request_space,
    )

    snapshot = {"owner_id": owner, "actor_id": "fixture-user", "thread_id": "fixture-thread",
                "space_id": "fixture-space", "revision": 3, "source": "thread"}
    route = {"space_id": "fixture-space", "target_agent_id": "fixture-agent", "mode": "delegated"}
    request = {REQUEST_SPACE_KEY: snapshot, "host_im_dispatch.v1": route}
    read = read_legacy_request_space(request, owner_id=owner, thread_id="fixture-thread", actor_id="fixture-user")
    assert read == snapshot and read is not snapshot
    assert request["host_im_dispatch.v1"] == route
    with pytest.raises(ValueError):
        read_legacy_request_space(request, owner_id="other", thread_id="fixture-thread", actor_id="fixture-user")


@pytest.mark.parametrize("name", ("space", "team"))
@pytest.mark.parametrize("channel", ("chat", "feishu"))
def test_gateway_returns_a_clear_retirement_reply(name, channel):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.control_service import (
        GatewayControlScope,
        execute_gateway_conversation_control,
    )
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    identity = (OwnerIdentity.local_main() if channel == "chat"
                else OwnerIdentity.provider_user("feishu", "ou_fixture"))
    scope = GatewayControlScope("ou_fixture", channel, "fixture-chat", resolved_owner=identity)
    command = parse_conversation_control(f"/{name} status")
    result = execute_gateway_conversation_control(SimpleNamespace(), None, command, scope)

    assert not result.ok and result.error_code == "COMMAND_REMOVED"
    assert f"/{name} 已移除" in result.message
    assert result.details["side_effect_state"] == "not_started"


@pytest.mark.parametrize("name", ("space", "team"))
def test_cli_retired_command_prints_removed_instead_of_argparse_error(name, tmp_path, capsys):
    from agent_py_agent.cli.parser import main

    config = tmp_path / "config.yaml"
    config.write_text("model_backend: echo\n", encoding="utf-8")
    assert main(["--config", str(config), name, "list", "--all"]) == 2
    captured = capsys.readouterr()
    assert f"my-agent {name} 已移除" in captured.err
    assert "invalid choice" not in captured.err and "usage:" not in captured.err


@pytest.mark.parametrize("recovery", (False, True), ids=("queued", "resumed_turn"))
@pytest.mark.parametrize("owner", ("local/main", "providers/feishu/users/ou_fixture"))
def test_request_with_retired_space_reports_not_started_unless_it_had_started(owner, recovery):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts import request_execution
    from agent_py_agent.agent.gateway_parts.request_binding import _ACTIVE_TURN_RECOVERY_SCHEMA
    from agent_py_agent.agent.gateway_parts.request_space import (
        REQUEST_SPACE_KEY,
        RetiredRequestSpaceError,
    )

    request = {"id": "req-space", "prompt": "继续", REQUEST_SPACE_KEY: {
        "owner_id": owner, "actor_id": "fixture-user", "thread_id": "fixture-thread",
        "space_id": "fixture-space", "revision": 3, "source": "thread"}}
    if recovery:
        request["active_turn_recovery"] = {"schema_version": _ACTIVE_TURN_RECOVERY_SCHEMA, "request_id": "req-space"}
    context = SimpleNamespace(request=request, request_id="req-space")
    with pytest.raises(RetiredRequestSpaceError) as refused:
        request_execution._run_gateway_ask_with_model(context)
    response = {}
    agent = SimpleNamespace(config=SimpleNamespace())
    request_execution._apply_gateway_request_failure(agent, {"request": request, "request_id": "req-space"},
                                                     response, refused.value)
    assert response["error_code"] == "REQUEST_SPACE_RETIRED"
    if recovery:
        assert response["effect_outcome"] == "unknown" and "原效果未确认" in response["user_error"]
    else:
        assert response["effect_outcome"] == "not_started"
        assert "没有执行" in response["user_error"] and "重新发送" in response["user_error"]


def test_leaf_aliases_are_retired_not_grants():
    retired = ["business_spaces_list", "business_tasks_submit", "business_artifacts_get"]
    assert len(RETIRED_BUSINESS_TOOLS) == 88 and set(retired) <= RETIRED_BUSINESS_TOOLS
    assert normalize_tool_grants([*retired, "business_tasks_submit:submit", "business_other"]) == ["business_other"]


def test_plugin_retired_action_has_specific_guidance():
    with pytest.raises(HostAPIError) as result:
        action_spec("business.spaces.list")
    assert result.value.code == "TOOL_RETIRED" and result.value.status == 410
    assert "普通会话" in str(result.value)
    with pytest.raises(HostAPIError) as result:
        action_spec("other.unknown")
    assert result.value.code == "UNSUPPORTED_ACTION"


def test_orphan_switches_are_not_advertised(tmp_path):
    retired = {"side_questions_enabled", "custom_tools_enabled", "ops_remote_update_enabled",
               "acp_bridge_enabled", "acp_bridge_agents", "web_terminal_enabled", "notify_delivery_enabled"}
    assert not retired.intersection(f.name for f in fields(AgentConfig))
    path = tmp_path / "legacy.yaml"
    original = "".join(key + ": true\n" for key in sorted(retired))
    path.write_text(original)
    config = load_config(path)
    assert not any(hasattr(config, key) for key in retired) and path.read_text() == original


@pytest.mark.parametrize("group,collection,row,key", [
    ("intercept.rules", "policy_command_rules",
     {"rule_id": "fixture", "name": "synthetic", "tool": "fixture", "enabled": True, "priority": 1,
      "decision": "deny", "created_at": 1, "updated_at": 1}, "fixture"),
    ("intercept.tool_config", "policy_tool_config",
     {"tool": "fixture", "default_decision": "ask", "judge_enabled": False}, "fixture"),
    ("intercept.judge", "policy_judge_config",
     {"enabled": False, "timeout_seconds": 1, "max_calls_per_hour": 1}, "default"),
    ("scope_policy.rules", "scope_rules",
     {"rule_id": "r", "kind": "domain_deny", "pattern": "example.invalid", "enabled": True, "priority": 2}, "r"),
    ("scope_policy.task_rules", "scope_task_rules",
     {"rule_id": "r", "task_id": "t", "kind": "domain_deny", "pattern": "example.invalid",
      "enabled": True, "priority": 2}, "r"),
    ("scope_policy.task_scope", "scope_task_scopes",
     {"task_id": "t", "workspace_subpaths": [], "network": "none"}, "t"),
    ("scope_policy.task_constraints", "scope_task_constraints",
     {"task_id": "t", "constraint_id": "c", "kind": "tool_denylist", "tools": ["fixture"]}, "c"),
])
def test_admin_can_inspect_and_retire_only_approved_revision(tmp_path, group, collection, row, key):
    agent = _agent(tmp_path)
    home = agent.home_paths.owner_home_dir
    store = OwnerServiceStore(home, action="fixture")
    tool = AdminControlsTool(agent)
    entry = {**row, "owner_id": store.owner_id}
    store.transaction(collection, lambda data: data.update({key: entry}) or {"ok": True},
                      idempotency_key="fixture", params_digest="fixture")
    params = {"owner_id": store.owner_id, "policy_group": group}
    read = tool.execute({"action": "list_policy_rules", **params})
    assert read.ok, read.output
    view = json.loads(read.output)
    assert view["rules"][0]["rule_id"] == key and view["revision"] == 1
    write = {"action": "remove_policy_rule", "rule_id": key, "idempotency_key": "fixture-remove",
             "expected_revision": 1, **params}
    assert tool.execute(write).error_code == "HUMAN_RESPONSE_REQUIRED"
    assert tool.execute_scoped(write, None).error_code == "HUMAN_RESPONSE_REQUIRED"
    proof = SimpleNamespace(human_approval_check=lambda: None)
    assert tool.execute_scoped(dict(write, expected_revision=0), proof).error_code == "REVISION_CONFLICT"
    assert store.get(collection, key) == entry
    if group == "intercept.rules":
        assert get_snapshot(home, "command")["rules"] == [row]
    result = tool.execute_scoped(write, proof)
    assert result.ok and json.loads(result.output)["revision"] == 2
    assert tool.execute_scoped(write, proof).output == result.output
    assert store.get(collection, key) is None
    if group == "intercept.rules":
        assert not get_snapshot(home, "command")["rules"]


def test_retired_config_non_default_values_warn_without_exposing_contents(tmp_path):
    path = tmp_path / "retired.yaml"
    defaults = dict.fromkeys(("side_questions_enabled", "custom_tools_enabled", "ops_remote_update_enabled",
                              "acp_bridge_enabled", "web_terminal_enabled", "notify_delivery_enabled"), False)
    defaults.update(acp_bridge_agents={}, business_spaces_enabled=True, max_background_agents=8,
                    max_background_agents_per_user=2, background_agent_idle_retire_hours=48)

    def yaml_rows(values):
        return "".join(f"{name}: {json.dumps(value)}\n" for name, value in values.items())

    path.write_text(yaml_rows(defaults))
    assert not any(key in notice for notice in load_config(path).config_warnings for key in defaults)
    overrides = {key: True for key in defaults}
    overrides.update(acp_bridge_agents={"synthetic-hidden": {}}, business_spaces_enabled=False,
                     max_background_agents=5, max_background_agents_per_user=1, background_agent_idle_retire_hours=24)
    original = yaml_rows(overrides)
    path.write_text(original)
    warnings = load_config(path).config_warnings
    assert all(any(notice.startswith(key + ":") and "已退役" in notice for notice in warnings) for key in defaults)
    assert "synthetic-hidden" not in str(warnings) and path.read_text() == original


@pytest.mark.parametrize("action", ("list_policy_rules", "remove_policy_rule"))
def test_policy_authority_change_is_not_a_schema_error(action):
    from agent_py_agent.agent.conversation.business_access import BusinessError
    from agent_py_agent.agent.tooling.action_policy import manage_existing_policy

    params = {"action": action, "owner_id": "local/main", "policy_group": "intercept.rules"}
    if action == "remove_policy_rule":
        params.update(rule_id="fixture", expected_revision=1, idempotency_key="fixture-remove")
    with pytest.raises(BusinessError) as refused:
        manage_existing_policy(SimpleNamespace(owner_id="local/main"), params, authorize=lambda: False)
    assert refused.value.code == "CAPABILITY_DENIED" and refused.value.effect_outcome == "not_started"
