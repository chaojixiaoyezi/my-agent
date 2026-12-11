"""回归验证：模型与用户可见指引只给自愈事实或聊天内决策，不让用户去终端/服务器跑命令，且本人授权回执写明卡片送达位置。"""
from __future__ import annotations

import json
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.agent_core.tool_context.reducer import (
    render_tool_result_for_live_prompt,
)
from agent_py_agent.agent.agent_core.tool_loop.natural_user_reply import (
    natural_user_reply_model_params,
)
from agent_py_agent.agent.capability.config import CapabilityConfig
from agent_py_agent.agent.contracts.error_taxonomy import error_contract
from agent_py_agent.agent.conversation.control_commands import parse_conversation_control
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.input_tool_boundary import (
    prepare_input_wait_reply,
    record_input_wait,
)
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts import restart_service
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    execute_gateway_conversation_control,
)
from agent_py_agent.agent.gateway_parts.model_profile_service import (
    render_model_choices,
    render_vector_choices,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.curator_profile import curator_extraction_status_line
from agent_py_agent.agent.settings.model_profiles import (
    ModelProfileError,
    execute_model_profile_operation,
)
from agent_py_agent.agent.tooling.feishu_auth_tool import FeishuAuthTool
from agent_py_agent.agent.tooling.gateway_restart_tool import RestartGatewayTool
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.tooling.user_config_tool import UserConfigTool
from agent_py_agent.agent.tooling.workflows_tool import WorkflowsTool
from agent_py_agent.agent.user_space import feishu_oauth as oauth
from agent_py_agent.agent.user_space.admin_channel_identity import (
    admin_channel_identities_path,
    bind_admin_channel_identity,
    remove_admin_channel_identity,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests._credential_test_helpers import _active
from agent_py_agent.tests._tool_runtime_harness import (
    execute_registry_test_call,
    make_test_protocol_snapshot,
)
from agent_py_agent.tests.test_feishu_user_docs import _tui
from agent_py_agent.tests.test_model_profiles import Host
from agent_py_agent.tests.test_persistent_task_input import _params

SYNTH_ADMIN = "ou_synth_admin"
SYNTH_USER = "ou_synth_user"


def _make_agent(root: Path, *, kind: str = "main", owner_id: str = "main") -> tuple[SimpleAgent, list[tuple[str, dict]]]:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            enable_plugins=False,
            my_agent_home=str(root / "home"),
            my_agent_owner_provider="local" if kind == "main" else "feishu",
            my_agent_owner_kind=kind,
            my_agent_owner_id=owner_id,
            feishu_app_id="synthetic-app",
            feishu_app_secret="Synthetic-App-Secret",
        ),
        root / f"ws-{kind}-{owner_id}",
    )
    agent.config.feishu_session_lock_enabled = False
    sent: list[tuple[str, dict]] = []

    def send_card(target, card, **_kwargs):
        sent.append((target, card))
        return {"message_id": "om_" + uuid.uuid4().hex, "chat_id": "oc_dm_" + target}

    agent.channel_registry.register_adapter(
        "feishu",
        SimpleNamespace(
            app_id="synthetic-app",
            app_secret="Synthetic-App-Secret",
            send_control_card=send_card,
            _get_tenant_access_token=lambda: "Synthetic-Tenant-Token",
        ),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True),
    )
    return agent, sent


def _prepare_caller(root: Path, caller: str) -> tuple[SimpleAgent, list[tuple[str, dict]]]:
    if caller == "feishu_user":
        agent, sent = _make_agent(root, kind="user", owner_id=SYNTH_USER)
        _active(agent, actor_id=SYNTH_USER)
        agent._current_run_params.host_foreground_interactive = True
        return agent, sent
    agent, sent = _make_agent(root, kind="main", owner_id="main")
    if caller in {"tui_admin", "feishu_admin", "background_main"}:
        bind_admin_channel_identity(agent.home_paths.root, "feishu", SYNTH_ADMIN)
    if caller == "feishu_admin":
        _active(agent, actor_id=SYNTH_ADMIN)
        agent._current_run_params.host_foreground_interactive = True
    elif caller == "unbound_feishu_on_main":
        _active(agent, actor_id="ou_unbound")
        agent._current_run_params.host_foreground_interactive = True
    elif caller == "background_main":
        _tui(agent)
        agent._current_run_params.host_foreground_interactive = False
    else:
        _tui(agent)
    return agent, sent


@pytest.mark.parametrize("caller", ["tui_admin", "unbound_feishu_on_main", "background_main", "feishu_user"])
def test_unreadable_admin_binding_gates_setup_text_and_never_names_cli(tmp_path, monkeypatch, caplog, caller):
    config = CapabilityConfig(feishu_oauth_redirect_uri="https://callback.example.invalid/feishu/oauth/callback")
    monkeypatch.setattr(oauth, "deployment_capability_config", lambda _home: config)
    agent, sent = _prepare_caller(tmp_path, caller)
    identities_file = admin_channel_identities_path(agent.home_paths.root)
    identities_file.parent.mkdir(parents=True, exist_ok=True)
    identities_file.write_text("{corrupt-admin-binding", encoding="utf-8")

    with caplog.at_level("WARNING"):
        status = execute_registry_test_call(
            agent.tools, "feishu_auth", {"action": "status"},
            allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
        )
    body = json.loads(status.output)
    if caller == "feishu_user":
        assert status.ok
        assert "admin_binding" not in body
        for text in (status.output, render_tool_result_for_live_prompt(status, {})):
            assert "/admin" not in text
            assert "管理员绑定" not in text
            assert "损坏" not in text
        return

    with caplog.at_level("WARNING"):
        refusal = execute_registry_test_call(
            agent.tools, "feishu_auth", {"action": "authorize"},
            allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
        )
    assert status.ok and not refusal.ok and sent == []
    assert body["required_action"] == "bind_admin_identity"
    for text in (status.output, render_tool_result_for_live_prompt(status, {}),
                 render_tool_result_for_live_prompt(refusal, {})):
        assert "my-agent " not in text
        assert "admin identities list" not in text
        assert "本机前台" not in text
        assert "不会从聊天里改管理员身份" not in text
    if caller == "tui_admin":
        assert body["admin_binding"] == "unreadable"
        expected = (
            "管理员绑定记录已损坏或无法读取：请管理员在与机器人的飞书私聊里重新发送 /admin <管理员密码> 登录，"
            "验证通过后系统会将损坏记录移存保留并替换为新的绑定记录"
        )
        assert expected in body["setup_instructions"]
        assert expected in render_tool_result_for_live_prompt(refusal, {})
    else:
        assert "admin_binding" not in body
        assert body["setup_instructions"] == "飞书授权暂不可用，已通知管理员。"
        assert "飞书授权暂不可用，已通知管理员。" in render_tool_result_for_live_prompt(refusal, {})
        assert "/admin" not in body["setup_instructions"]
        assert "损坏" not in body["setup_instructions"]
    assert any("feishu admin binding unreadable" in rec.getMessage() for rec in caplog.records)


@pytest.mark.parametrize("caller", ["tui_admin", "feishu_admin", "feishu_user"])
def test_unconfigured_oauth_separates_admin_decision_from_ordinary_user_and_has_no_cli(tmp_path, monkeypatch, caller):
    config = CapabilityConfig(feishu_oauth_redirect_uri="")
    monkeypatch.setattr(oauth, "deployment_capability_config", lambda _home: config)
    agent, sent = _prepare_caller(tmp_path, caller)
    agent.config.feishu_app_secret = ""

    status = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "status"},
        allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
    )
    refusal = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "authorize"},
        allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
    )
    assert status.ok and not refusal.ok and sent == []
    body = json.loads(status.output)
    views = (body["setup_instructions"], render_tool_result_for_live_prompt(status, {}),
             render_tool_result_for_live_prompt(refusal, {}))
    for text in views:
        assert "my-agent " not in text
        assert "只能编辑该文件" not in text
    if caller in {"tui_admin", "feishu_admin"}:
        assert "feishu_app_secret" in body["missing_configuration"]
        for text in views:
            assert "请管理员决定是否启用飞书用户授权" in text
            assert "feishu_app_secret" in text
            assert "/restart" in text and "restart_gateway" in text
    else:
        assert "missing_configuration" not in body
        assert "deployment_config_path" not in body
        assert body["setup_instructions"] == "飞书授权尚未开通，请联系管理员。"
        for text in views:
            assert "飞书授权尚未开通，请联系管理员。" in text
            assert "capability_config.yaml" not in text
            assert "feishu_app_secret" not in text


@pytest.mark.parametrize(
    ("caller", "expected_kind", "expected_text", "expected_actor"),
    [
        ("tui_admin", "bound_admin_bot_dm", "已发到已绑定管理员账号与机器人的飞书私聊", SYNTH_ADMIN),
        ("feishu_admin", "current_user_bot_dm", "已发到你和机器人的飞书私聊", SYNTH_ADMIN),
        ("feishu_user", "current_user_bot_dm", "已发到你和机器人的飞书私聊", SYNTH_USER),
    ],
)
def test_feishu_authorize_reports_confirmed_card_delivery_location_without_url(
    tmp_path, monkeypatch, caller, expected_kind, expected_text, expected_actor,
):
    config = CapabilityConfig(feishu_oauth_redirect_uri="https://callback.example.invalid/feishu/oauth/callback")
    monkeypatch.setattr(oauth, "deployment_capability_config", lambda _home: config)
    agent, sent = _prepare_caller(tmp_path, caller)
    run_id = str(agent._current_run_params.run_id)

    outcome = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "authorize"},
        allowed_tools=["feishu_auth"], run_id=run_id, register_with=agent,
    )
    assert outcome.ok, (outcome.error_code, outcome.output)
    assert len(sent) == 1 and sent[0][0] == expected_actor

    result_data = json.loads(outcome.output)
    assert result_data["status"] == "waiting_input"
    assert result_data["delivered_to"] == expected_text
    assert result_data["request_delivery"] == {
        "status": "confirmed",
        "channel": "feishu",
        "target_kind": expected_kind,
        "delivered_to": expected_text,
    }
    envelope_dep = outcome.metadata["handler_details"]["input_dependency"]
    assert envelope_dep["delivered_to"] == expected_text
    assert envelope_dep["request_delivery"] == result_data["request_delivery"]

    params = _params(task_id=run_id, run_id=run_id)
    record_input_wait(agent, params, outcome)
    assert prepare_input_wait_reply(agent, params)
    expression = natural_user_reply_model_params(replace(
        params,
        tool_protocol_snapshot=make_test_protocol_snapshot(run_id=run_id, source_protocol="native"),
    ))
    assert '"status": "confirmed"' in expression.user_prompt
    assert expected_text in expression.user_prompt
    for visible in (outcome.output, render_tool_result_for_live_prompt(outcome, {}), expression.user_prompt):
        for forbidden in ("accounts.feishu.cn", "callback.example.invalid", "code_challenge", "my-agent "):
            assert forbidden not in visible, (caller, forbidden, visible[:600])


def test_gateway_restart_not_hosted_never_tells_user_to_run_cli(tmp_path, monkeypatch):
    monkeypatch.delenv(restart_service.HOSTING_GATEWAY_PID_ENV, raising=False)
    agent, _sent = _make_agent(tmp_path)
    outcome = RestartGatewayTool(agent).execute({"reason": "配置更新"})
    assert (outcome.ok, outcome.error_code) == (False, "GATEWAY_RESTART_NOT_HOSTED")
    hint = error_contract("GATEWAY_RESTART_NOT_HOSTED").recovery_hint
    client_msg = gateway_client_error_message("GATEWAY_RESTART_NOT_HOSTED")
    for text in (outcome.output, hint, client_msg):
        assert "my-agent " not in text
        assert "在终端执行" not in text
    assert "/restart" in hint and "restart_gateway" in hint
    assert client_msg == hint


@pytest.mark.parametrize("surface", ["tui_admin", "feishu_user"])
def test_model_guidance_sites_point_to_in_chat_decisions_on_tui_and_feishu(tmp_path, surface):
    base, _sent = _make_agent(tmp_path)
    base.config.model_backend = ""
    if surface == "tui_admin":
        scope = GatewayControlScope("local-agent", "tui", "tui-c1", resolved_owner=OwnerIdentity.local_main())
    else:
        scope = GatewayControlScope(
            SYNTH_USER, "feishu", "oc_user_dm",
            resolved_owner=OwnerIdentity.provider_user("feishu", SYNTH_USER),
        )
    # 置空 delivery_service 以验证文字回执分支（卡片正文同样内嵌 render_model_choices）。
    base.delivery_service = None
    reply = execute_gateway_conversation_control(
        base, gateway_paths(base), parse_conversation_control("/model"), scope,
    )
    assert reply.ok
    for forbidden in ("my-agent ", "终端", "TUI"):
        assert forbidden not in reply.message, (surface, forbidden, reply.message)
    if surface == "tui_admin":
        assert "私聊新增模型" in reply.message and "开放共享或设为初始模型" in reply.message
    else:
        assert "请联系管理员开放共享模型" in reply.message and "私聊新增模型" in reply.message

    admin_empty = render_model_choices({"profiles": [], "can_share": True})
    user_empty = render_model_choices({"profiles": [], "can_share": False})
    vector_empty = render_vector_choices({"can_change": True, "choices": [], "message": "当前关闭"})
    not_configured = gateway_client_error_message("MODEL_NOT_CONFIGURED")
    curator_off = curator_extraction_status_line({"extraction": "disabled", "disabled_reason": "profile_not_configured"})
    curator_bad = curator_extraction_status_line({"extraction": "disabled", "disabled_reason": "profile_unavailable"})

    host = Host(tmp_path / f"catalog-{surface}")
    first_id, second_id = str(uuid.uuid4()), str(uuid.uuid4())
    execute_model_profile_operation(host, "save_provider", {
        "provider_id": "shared-conn",
        "provider": {"display_name": "SharedConn", "api_base": "https://api.example.invalid/v1", "api_key": "SyntheticKey"},
    })
    for pid, name in ((first_id, "Model-A"), (second_id, "Model-B")):
        execute_model_profile_operation(host, "save_model", {
            "profile_id": pid,
            "profile": {
                "provider_id": "shared-conn",
                "model_name": name,
                "model_backend": "openai_compatible",
                "model_context_window_tokens": 64000,
            },
        })
    with pytest.raises(ModelProfileError) as caught:
        execute_model_profile_operation(host, "save_profile", {
            "profile_id": first_id,
            "editing": True,
            "profile": {
                "model_name": "Model-A2",
                "model_backend": "openai_compatible",
                "api_base": "https://api.example.invalid/v1",
                "api_key": "",
                "model_context_window_tokens": 64000,
            },
        })
    shared_conn_err = str(caught.value)

    for text in (admin_empty, user_empty, vector_empty, not_configured, curator_off, curator_bad, shared_conn_err):
        for forbidden in ("my-agent ", "终端", "TUI"):
            assert forbidden not in text, (forbidden, text)
    assert "embedding" in vector_empty and "/model vector" in vector_empty
    assert "/model" in not_configured and "私人表单" in not_configured
    assert "/settings set memory_curator_model_profile" in curator_off and "普通用户请联系管理员" in curator_off
    assert "私聊新增模型" in shared_conn_err and "在对话中让助手单独更新该模型" in shared_conn_err


@pytest.mark.parametrize("surface", ["tui", "feishu_user", "feishu_group"])
def test_asset_view_long_description_never_sends_im_user_to_tui(tmp_path, surface):
    kind_map = {
        "tui": ("main", "main", GatewayControlScope("local-agent", "tui", "c1", resolved_owner=OwnerIdentity.local_main())),
        "feishu_user": ("user", SYNTH_USER, GatewayControlScope(
            SYNTH_USER, "feishu", "oc_u1", resolved_owner=OwnerIdentity.provider_user("feishu", SYNTH_USER))),
        "feishu_group": ("group", "oc_g1", GatewayControlScope(
            SYNTH_USER, "feishu", "oc_g1", resolved_owner=OwnerIdentity.provider_group("feishu", "oc_g1"))),
    }
    owner_kind, owner_id, scope = kind_map[surface]
    agent, _sent = _make_agent(tmp_path, kind=owner_kind, owner_id=owner_id)
    home = agent.home_paths.owner_home_dir
    long_desc = "详" * 2400
    assert ScriptsTool(home).execute({
        "action": "register",
        "effects": "external",
        "script_id": "long_script",
        "code": "print(1)\n",
        "descriptor": {"name": "长描述脚本", "access_targets": [], "data_sources": [], "credential_refs": [],
                       "io_contract": {"inputs": [], "outputs": ["ok"]}},
        "description": long_desc,
    }).ok
    assert WorkflowsTool(home).execute({
        "action": "save",
        "workflow_id": "long_wf",
        "definition": {
            "descriptor": {"name": "长描述流程", "access_targets": [], "data_sources": [], "credential_refs": [],
                           "io_contract": {}},
            "steps": [{"step_id": "s1", "name": "步骤", "mode": "deterministic_script", "script_id": "long_script"}],
        },
        "description": long_desc,
    }).ok

    for cmd in ("/script long_script", "/workflow long_wf"):
        reply = execute_gateway_conversation_control(
            agent, gateway_paths_from_root(agent.home_paths.root), parse_conversation_control(cmd), scope,
        )
        assert reply.ok
        assert "my-agent " not in reply.message
        if surface == "tui":
            assert long_desc in reply.message
        else:
            assert "共 2400 字，可在对话中让助手发送完整描述" in reply.message
            assert "TUI" not in reply.message and "终端" not in reply.message


@pytest.mark.parametrize("key", ["feishu_app_id", "feishu_user_oauth_enabled"])
def test_deployment_parameter_read_only_guidance_uses_admin_decision_without_cli(tmp_path, key):
    agent, _sent = _make_agent(tmp_path)
    _tui(agent)
    user_yaml = tmp_path / "desktop.yaml"
    user_yaml.write_text('agent_name: "guide-test"\n', encoding="utf-8")
    agent.config.config_path = str(user_yaml)
    direct = UserConfigTool(agent).execute({"action": "set", "key": key, "value": "true"})
    assert not direct.ok
    assert direct.reported_error_code == "PARAMETER_SOURCE_READ_ONLY"
    assert direct.effect_outcome == "not_started"
    denied = execute_registry_test_call(
        agent.tools, "user_config", {"action": "set", "key": key, "value": "true"},
        allowed_tools=["user_config"], run_id=str(agent._current_run_params.run_id), register_with=agent,
    )
    assert not denied.ok
    for view in (direct.output, denied.output, render_tool_result_for_live_prompt(denied, {})):
        assert "my-agent " not in view
        assert "决定是否" in view
        assert "/restart" in view and "restart_gateway" in view


@pytest.mark.parametrize("caller", ["tui_admin", "feishu_user"])
def test_pending_authorize_retry_never_claims_card_was_sent_when_delivery_unconfirmed(
    tmp_path, monkeypatch, caller,
):
    config = CapabilityConfig(feishu_oauth_redirect_uri="https://callback.example.invalid/feishu/oauth/callback")
    monkeypatch.setattr(oauth, "deployment_capability_config", lambda _home: config)
    agent, sent = _prepare_caller(tmp_path, caller)
    run_id = str(agent._current_run_params.run_id)
    attempts = []

    def timeout_send(target, card, **_kwargs):
        attempts.append(target)
        raise TimeoutError("synthetic adapter timeout")

    agent.channel_registry.register_adapter(
        "feishu",
        SimpleNamespace(
            app_id="synthetic-app",
            app_secret="Synthetic-App-Secret",
            send_control_card=timeout_send,
            _get_tenant_access_token=lambda: "Synthetic-Tenant-Token",
        ),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True),
    )

    first = FeishuAuthTool(agent).execute({"action": "authorize"})
    assert not first.ok and first.effect_outcome == "unknown" and len(attempts) == 1

    direct_retry = FeishuAuthTool(agent).execute({"action": "authorize"})
    retry = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "authorize"},
        allowed_tools=["feishu_auth"], run_id=run_id, call_id="call-retry", register_with=agent,
    )
    assert not retry.ok and retry.effect_outcome == "not_started" and len(attempts) == 1
    assert not direct_retry.ok and direct_retry.effect_outcome == "not_started" and len(attempts) == 1
    rendered = render_tool_result_for_live_prompt(retry, {})
    for visible in (retry.output, direct_retry.output, direct_retry.next_action or "", rendered):
        assert "已私发" not in visible, (caller, visible)
    assert "未确认" in retry.output
    assert "revoke" in (direct_retry.next_action or "") and "authorize" in (direct_retry.next_action or "")
    assert sent == []

    assert FeishuAuthTool(agent).execute({"action": "revoke"}).ok
    confirmed_sent = []
    agent.channel_registry.register_adapter(
        "feishu",
        SimpleNamespace(
            app_id="synthetic-app",
            app_secret="Synthetic-App-Secret",
            send_control_card=lambda target, card, **_kw: (
                confirmed_sent.append(target) or {"message_id": "om_ok", "chat_id": f"oc_dm_{target}"}
            ),
            _get_tenant_access_token=lambda: "Synthetic-Tenant-Token",
        ),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True),
    )
    assert FeishuAuthTool(agent).execute({"action": "authorize"}).ok and len(confirmed_sent) == 1
    confirmed_retry = FeishuAuthTool(agent).execute({"action": "authorize"})
    assert not confirmed_retry.ok and confirmed_retry.effect_outcome == "not_started"
    assert confirmed_retry.result_envelope["error_details"]["delivery"]["status"] == "confirmed"
    assert "已私发" in (confirmed_retry.next_action or "")


def test_database_recovery_guidance_covers_tui_and_feishu():
    from agent_py_agent.agent.adapter.manager import (
        _format_gateway_im_error,
        _render_runtime_progress_event,
    )
    from agent_py_agent.cli.chat_parts.tui_worker_paths import _format_gateway_client_failure

    legacy_host_message = (
        "运行时数据库发生无法自动完成抢救的结构性异常，系统已保留原始库与备份文件；"
        "重复重试无法成功，请停止写入并通过 scripts/runtime_db_salvage.py 指定 --source 与 --target 全新路径完成离线抢救后再恢复服务。"
    )
    expected_tui = error_contract("RUNTIME_DB_RECOVERY_REQUIRED").recovery_hint
    for forbidden in ("runtime_db_salvage.py", "--source", "--target"):
        assert forbidden not in expected_tui
    assert "等待宿主恢复" in expected_tui and "勿重放" in expected_tui
    assert gateway_client_error_message("RUNTIME_DB_RECOVERY_REQUIRED") == expected_tui
    assert _format_gateway_client_failure({"error_code": "RUNTIME_DB_RECOVERY_REQUIRED"}) == expected_tui

    im_minimal = _format_gateway_im_error({"error_code": "RUNTIME_DB_RECOVERY_REQUIRED"})
    im_full = _format_gateway_im_error({
        "ok": False,
        "error_code": "RUNTIME_DB_RECOVERY_REQUIRED",
        "user_error": legacy_host_message,
        "error": legacy_host_message,
        "next_action": error_contract("RUNTIME_DB_RECOVERY_REQUIRED").recovery_hint,
    })
    im_progress = _render_runtime_progress_event({
        "retry": {"final": True, "error_code": "RUNTIME_DB_RECOVERY_REQUIRED"},
    })
    for text in (im_minimal, im_full, im_progress):
        for forbidden in ("runtime_db_salvage.py", "scripts/", "runtime.db", "--source", "--target", ".py"):
            assert forbidden not in text, (forbidden, text)
        assert "恢复" in text and "已通知管理员" in text and "稍后重试" in text, text


@pytest.mark.parametrize("caller", ["feishu_user", "unbound_feishu_on_main", "tui_admin", "feishu_admin"])
def test_ordinary_permissions_omit_deployment_keys_while_admins_keep_detail(tmp_path, monkeypatch, caller):
    from agent_py_agent.agent.capability import runtime_config_reload

    monkeypatch.setattr(
        runtime_config_reload,
        "deployment_capability_config",
        lambda _home: CapabilityConfig(
            feishu_oauth_redirect_uri="",
            feishu_cloud_tools_enabled=True,
            feishu_chat_history_enabled=False,
        ),
    )
    monkeypatch.setattr(
        runtime_config_reload,
        "capability_config_for_agent",
        lambda _agent: CapabilityConfig(
            feishu_oauth_redirect_uri="",
            feishu_cloud_tools_enabled=False,
            feishu_chat_history_enabled=True,
        ),
    )
    agent, _sent = _prepare_caller(tmp_path, caller)
    result = FeishuAuthTool(agent).execute({"action": "permissions"})
    via_executor = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "permissions"},
        allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
    )
    assert result.ok and via_executor.ok
    payload = json.loads(result.output)
    rendered = render_tool_result_for_live_prompt(via_executor, {})

    if caller in {"tui_admin", "feishu_admin"}:
        assert payload["feature_switches"]["deployment"]["feishu_cloud_tools_enabled"] is True
        assert payload["feature_switches"]["deployment"]["feishu_chat_history_enabled"] is False
        assert payload["feature_switches"]["owner"]["feishu_cloud_tools_enabled"] is False
        assert any("feishu_oauth_scopes" in note for note in payload["notes"])
    else:
        for text in (result.output, rendered):
            for forbidden_key in (
                "feishu_cloud_tools_enabled",
                "feishu_chat_history_enabled",
                "feishu_user_subscriptions_enabled",
                "feishu_bot_subscriptions_enabled",
                "feishu_oauth_scopes",
                "feishu_user_oauth_enabled",
                "feishu_oauth_redirect_uri",
                "feishu_oauth_callback_listen",
                "feature_switches",
            ):
                assert forbidden_key not in text, (caller, forbidden_key, text[:600])
        availability = payload["capability_availability"]
        assert "管理员已关闭" in availability["飞书消息历史读取"]
        assert "已关闭" in availability["飞书云文档与多维表格读取"]
        assert availability["用户消息订阅触发"] == "已开启"


@pytest.mark.parametrize("bad_recipient", ["oc_synthetic_group", "on_synthetic_union", "ou_"])
def test_oauth_rejects_non_user_open_id_as_admin_recipient(tmp_path, monkeypatch, bad_recipient):
    from agent_py_agent.agent.user_space.admin_password import set_admin_password

    agent, sent = _prepare_caller(tmp_path, "tui_admin")
    remove_admin_channel_identity(agent.home_paths.root, "feishu", SYNTH_ADMIN)
    bind_admin_channel_identity(agent.home_paths.root, "feishu", bad_recipient)
    monkeypatch.setattr(
        oauth,
        "deployment_capability_config",
        lambda _: CapabilityConfig(
            feishu_oauth_redirect_uri="https://callback.example.invalid/feishu/oauth/callback",
        ),
    )

    result = FeishuAuthTool(agent).execute({"action": "authorize"})
    assert not result.ok and not sent
    assert result.effect_outcome == "not_started"
    assert "/admin" in result.output and "私聊" in result.output
    assert "/admin" in (result.next_action or "") and "私聊" in (result.next_action or "")

    via_executor = execute_registry_test_call(
        agent.tools, "feishu_auth", {"action": "authorize"},
        allowed_tools=["feishu_auth"], run_id=str(agent._current_run_params.run_id), register_with=agent,
    )
    assert not via_executor.ok and via_executor.effect_outcome == "not_started" and not sent
    rendered = render_tool_result_for_live_prompt(via_executor, {})
    assert "/admin" in rendered and "私聊" in rendered
    assert not oauth.oauth_path(agent, bad_recipient).exists()

    status = json.loads(FeishuAuthTool(agent).execute({"action": "status"}).output)
    assert status["required_action"] == "bind_admin_identity"
    assert "/admin" in status["setup_instructions"] and "私聊" in status["setup_instructions"]

    # Following the error's instruction (/admin login in a Feishu private chat) replaces the bad row cleanly.
    secret = "Correct-Horse-42"
    set_admin_password(agent.home_paths.root, secret)
    relogin = execute_gateway_conversation_control(
        agent,
        gateway_paths(agent),
        parse_conversation_control(f"/admin {secret}", reject_unknown_slash=True),
        GatewayControlScope(
            SYNTH_ADMIN, "feishu", "oc_admin_p2p",
            metadata={"message_id": "om-rebind", "channel_chat_type": "p2p"},
        ),
    )
    assert relogin.ok
    ok_auth = FeishuAuthTool(agent).execute({"action": "authorize"})
    assert ok_auth.ok and len(sent) == 1 and sent[0][0] == SYNTH_ADMIN




