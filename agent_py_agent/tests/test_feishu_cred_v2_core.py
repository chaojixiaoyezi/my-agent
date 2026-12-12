"""Tests for Feishu site-level credential vault v2 core logic:
- Minimal v2 card rendering (no target_url / name / note inputs, save button text, scope=owner)
- Field-specific CredentialFormValidationError diagnostics
- Detached save for stopped/cancelled task (resume_status="task_inactive")
- discover_owner_credentials public metadata and cross-task resolution
- Rejection flow on 401 setting verification_status="rejected"
"""
from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.common.json_io import read_json_object_report, write_json_file_atomic
from agent_py_agent.agent.delivery import ChannelCapabilities
from agent_py_agent.agent.gateway_parts.private_interaction_service import (
    resolve_private_interaction,
)
from agent_py_agent.agent.tooling.task_credential_tool import RequestCredentialsTool
from agent_py_agent.agent.user_space.admin_channel_identity import bind_admin_channel_identity
from agent_py_agent.agent.user_space.task_credential_forms import (
    CREDENTIAL_FORM_ERROR_FIELDS,
    CREDENTIAL_FORM_ERROR_REASONS,
    CredentialFormValidationError,
    credential_submission_values,
)
from agent_py_agent.agent.user_space.task_credential_groups import discover_owner_credentials
from agent_py_agent.agent.user_space.task_credential_storage import CredentialInputError
from agent_py_agent.agent.user_space.task_credentials import (
    CredentialCardOptions,
    credential_card,
    credential_headers,
    credential_origin,
    credential_path,
    request_credential_card,
)
from agent_py_agent.tests._credential_test_helpers import _active, _agent


def _chat_thread(agent):
    return agent.conversation_store.threads.get_or_create({
        "channel": "chat",
        "channel_conversation_id": "conv-cli",
        "channel_user_id": "user-cli",
        "canonical_user_id": "user-cli",
        "owner_id": agent.home_paths.owner_id,
        "owner_home": str(agent.home_paths.owner_home_dir),
    })


def _card_agent(tmp_path, kind, *, local_chat=False):
    agent = _agent(tmp_path, kind=kind)
    agent.config.feishu_session_lock_enabled = False
    if local_chat:
        store = agent.conversation_store
        thread, actor = _chat_thread(agent), None
        root = "task-chat"
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": root, "goal": "本机发卡", "status": "active"})
        claim = store.claims.acquire({"thread_id": thread.thread_id, "task_id": root, "reason": "thread_goal_continue"})
        agent._current_run_params = RunParams(request_id=root, task_id=root, run_id=root,
            task_attributes={"conversation_thread_id": thread.thread_id})
    else:
        thread, actor, claim = _active(agent, actor_id="ou_synthetic")
    bind_admin_channel_identity(agent.home_paths.root, "feishu", "ou_synthetic")
    sent = []

    def send(target, card, **kwargs):
        sent.append(card)
        return {"message_id": "om_" + uuid.uuid4().hex, "chat_id": "oc_private"}

    agent.channel_registry.register_adapter(
        "feishu",
        SimpleNamespace(send_control_card=send),
        capabilities=ChannelCapabilities(control_cards=True, proactive=True),
    )
    return agent, thread, actor, claim, sent


def _user_case(tmp_path, *, kind="user", url="https://example.com/api", authentication="basic", options=None):
    agent, thread, actor, claim, sent = _card_agent(tmp_path, kind)
    reference, _ = request_credential_card(
        agent, url=url, authentication=authentication, options=options
    )
    path = credential_path(agent.home_paths.owner_home_dir, reference)
    row = read_json_object_report(path, context="test").payload
    body = {
        "reference": row["reference"],
        "decision": "submit",
        "message_id": row["message_id"],
        "chat_id": row["chat_id"],
        "fields": {
            "username": "synthetic-user",
            "secret": "Synthetic-API-Secret-123",
        },
    }
    return SimpleNamespace(
        agent=agent,
        thread=thread,
        actor=actor,
        claim=claim,
        reference=reference,
        path=path,
        body=body,
        sent=sent,
        row=row,
    )


def test_personal_owner_defaults_to_owner_scope_and_v2_minimal_card(tmp_path):
    case = _user_case(tmp_path, url="https://api.example.com/v1/items")
    row = case.row
    expected_origin = credential_origin("https://api.example.com/v1/items")
    assert row["access_scope"] == "owner"
    assert row["schema_version"] == "task_credential.v2"
    assert row["ttl_seconds"] == 0
    assert row["origin"] == expected_origin

    # Verify rendered card structure
    assert len(case.sent) == 1
    card = case.sent[0]
    elements = card["elements"]
    assert len(elements) == 3
    div_elem, form_elem, action_elem = elements

    # Explanatory div mentions site target and security notice
    assert f"站点凭据安全填写：{expected_origin}" in div_elem["text"]["content"]
    assert "保存后仅绑定到你的个人账号与该站点" in div_elem["text"]["content"]

    # Form inputs: only username and secret; NO target_url, credential_name, or credential_note
    form_elements = form_elem["elements"]
    field_names = [elem.get("name") for elem in form_elements if elem.get("tag") == "input"]
    assert field_names == ["username", "secret"]
    assert "target_url" not in field_names
    assert "credential_name" not in field_names
    assert "credential_note" not in field_names

    for elem in form_elements:
        if elem.get("tag") == "input":
            assert elem.get("required") is True

    # Submit button
    submit_btn = next(elem for elem in form_elements if elem.get("action_type") == "form_submit")
    assert submit_btn["text"]["content"] == "保存凭据"


def test_personal_owner_replacement_card_button_text(tmp_path):
    case = _user_case(tmp_path, url="https://api.example.com/v1/items")
    # Simulate replacement row
    replacement_row = {**case.row, "replaces_ref": "cred_original_reference"}
    card = credential_card(replacement_row)
    form_elements = card["elements"][1]["elements"]
    submit_btn = next(elem for elem in form_elements if elem.get("action_type") == "form_submit")
    assert submit_btn["text"]["content"] == "更新并保存凭据"


def test_personal_owner_without_url_falls_back_to_task_scope(tmp_path):
    case = _user_case(tmp_path, url="")
    row = case.row
    assert row["access_scope"] == "task"
    assert row["schema_version"] == "task_credential.v1"

    # Card includes target_url and optional metadata fields
    card = case.sent[0]
    form_elements = card["elements"][1]["elements"]
    field_names = [elem.get("name") for elem in form_elements if elem.get("tag") == "input"]
    assert "target_url" in field_names
    assert "credential_name" in field_names
    assert "credential_note" in field_names

    submit_btn = next(elem for elem in form_elements if elem.get("action_type") == "form_submit")
    assert submit_btn["text"]["content"] == "提交"


def test_explicit_owner_scope_without_url_raises_binding_error(tmp_path):
    agent = _agent(tmp_path, kind="user")
    _active(agent)
    bind_admin_channel_identity(agent.home_paths.root, "feishu", "ou_synthetic")
    options = CredentialCardOptions(access_scope="owner")
    with pytest.raises(CredentialInputError) as exc_info:
        request_credential_card(agent, url="", authentication="basic", options=options)
    assert exc_info.value.code == "CREDENTIAL_BINDING_INVALID"


def test_group_owner_cannot_request_owner_scope(tmp_path):
    agent = _agent(tmp_path, kind="group")
    _active(agent)
    bind_admin_channel_identity(agent.home_paths.root, "feishu", "oc_synthetic")
    options = CredentialCardOptions(access_scope="owner")
    with pytest.raises(ValueError, match="群来源不能登记个人站点凭据"):
        request_credential_card(
            agent, url="https://example.com/api", authentication="basic", options=options
        )


def test_field_specific_credential_form_validation_error():
    assert "username" in CREDENTIAL_FORM_ERROR_FIELDS
    assert "secret" in CREDENTIAL_FORM_ERROR_FIELDS
    assert "target_url" in CREDENTIAL_FORM_ERROR_FIELDS
    assert "missing" in CREDENTIAL_FORM_ERROR_REASONS
    assert "empty" in CREDENTIAL_FORM_ERROR_REASONS

    e_user = CredentialFormValidationError("username", "empty")
    assert e_user.field == "username"
    assert e_user.reason == "empty"
    assert e_user.code == "CREDENTIAL_FORM_INVALID"
    assert "账号" in e_user.message
    assert "原卡" in e_user.message

    e_secret = CredentialFormValidationError("secret", "missing")
    assert e_secret.field == "secret"
    assert e_secret.reason == "missing"
    assert "密码" in e_secret.message
    assert "原卡" in e_secret.message

    e_url = CredentialFormValidationError("target_url", "invalid_url")
    assert e_url.field == "target_url"
    assert e_url.reason == "invalid_url"
    assert "目标链接" in e_url.message
    assert "原卡" in e_url.message

    e_newline = CredentialFormValidationError("username", "newline")
    assert "换行符" in e_newline.message
    assert "原卡" in e_newline.message

    e_length = CredentialFormValidationError("username", "too_long")
    assert "长度上限" in e_length.message
    assert "原卡" in e_length.message

    # Test single-argument target_url normalization
    e_default_url = CredentialFormValidationError("target_url")
    assert e_default_url.field == "target_url"
    assert e_default_url.reason == "invalid_url"


def test_credential_submission_values_diagnostics():
    row = {
        "fields": [{"name": "username"}, {"name": "secret"}],
        "target_url": "https://example.com/api",
        "origin": credential_origin("https://example.com/api"),
    }

    # Non-dict fields
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(row, "not_a_dict", credential_origin)
    assert exc.value.field == "fields" and exc.value.reason == "type"

    # Missing username
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(row, {"secret": "s"}, credential_origin)
    assert exc.value.field == "username" and exc.value.reason == "missing"

    # Empty username
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(row, {"username": "   ", "secret": "s"}, credential_origin)
    assert exc.value.field == "username" and exc.value.reason == "empty"

    # Empty secret
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(row, {"username": "user", "secret": ""}, credential_origin)
    assert exc.value.field == "secret" and exc.value.reason == "empty"

    # Newline in field
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(row, {"username": "user\nname", "secret": "s"}, credential_origin)
    assert exc.value.field == "username" and exc.value.reason == "newline"

    # Unexpected keys
    with pytest.raises(CredentialFormValidationError) as exc:
        credential_submission_values(
            row, {"username": "user", "secret": "s", "unknown_key": "val"}, credential_origin
        )
    assert exc.value.field == "fields" and exc.value.reason == "unexpected"

    # Valid submission: strips _credential_submit and ignores None for optional fields
    values, metadata = credential_submission_values(
        row,
        {
            "username": "user1",
            "secret": "secret123",
            "_credential_submit": "click",
            "credential_name": None,
            "credential_note": None,
        },
        credential_origin,
    )
    assert values == {"username": "user1", "secret": "secret123"}
    assert metadata["target_url"] == "https://example.com/api"
    assert metadata["origin"] == credential_origin("https://example.com/api")


def test_detached_save_for_inactive_task_and_replay_idempotency(tmp_path):
    case = _user_case(tmp_path, url="https://example.com/api")
    assert case.row["access_scope"] == "owner"

    # Simulate originating task becoming cancelled / inactive before card submission
    task_id = case.agent._current_run_params.task_id
    case.agent.conversation_store.tasks.update_status(
        {"task_id": task_id, "status": "cancelled"}
    )

    # Submission should succeed via detached path without throwing task-expired error
    result = resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )
    assert result["ok"] is True
    assert result["saved"] is True
    assert result["resume_status"] == "task_inactive"

    # Credential row is persisted in ready state on disk
    saved_row = read_json_object_report(case.path, context="test").payload
    assert saved_row["status"] == "ready"
    assert "ciphertext" in saved_row
    assert saved_row["ready_expires_at"] == 0

    # Duplicate callback replay from Feishu should succeed idempotently
    replay_result = resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )
    assert replay_result["ok"] is True


def test_discover_owner_credentials_and_cross_task_reuse(tmp_path):
    case = _user_case(tmp_path, url="https://example.com/api")
    resolve_result = resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )
    assert resolve_result["ok"] is True

    # 1. Discover owner credentials for the site
    discovery = discover_owner_credentials(
        case.agent, url="https://example.com/api", operation="find"
    )
    assert discovery["status"] == "ok"
    assert discovery["total_count"] >= 1
    credentials = discovery["credentials"]
    match = next((c for c in credentials if c["credential_ref"] == case.reference), None)
    assert match is not None
    assert match["origin"] == credential_origin("https://example.com/api")
    assert match["usable"] is True
    assert match["verification_status"] == "unverified"
    assert discovery["selection_reason"] == "own_selected"
    assert discovery["selected_credential_ref"] == case.reference
    assert "secret" not in match
    assert "ciphertext" not in match

    # 2. Querying a different site should yield no matches
    other_discovery = discover_owner_credentials(
        case.agent, url="https://other.example.com", operation="find"
    )
    assert other_discovery["credentials"] == []
    assert other_discovery["selected_credential_ref"] == ""

    # 3. Simulate another task under the same personal user owner attempting to reuse the credential
    case.agent.conversation_store.claims.finish(
        {"thread_id": case.thread.thread_id, "claim_id": case.claim["claim_id"], "status": "finished"}
    )
    new_task_id = "task-distinct-456"
    _active(case.agent, root_id=new_task_id)

    headers, secrets = credential_headers(
        case.agent, case.reference, "https://example.com/other_endpoint"
    )
    assert headers["Authorization"].startswith("Basic ")
    assert "Synthetic-API-Secret-123" in secrets


def test_owner_credential_rejection_marks_verification_status(tmp_path):
    case = _user_case(tmp_path, url="https://example.com/api")
    assert resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )["ok"]

    # Simulate HTTP 401 response marking verification_status as rejected
    current = read_json_object_report(case.path, context="test").payload
    current["verification_status"] = "rejected"
    write_json_file_atomic(case.path, current)

    discovery = discover_owner_credentials(
        case.agent, url="https://example.com/api", operation="find"
    )
    assert discovery["status"] == "ok"
    match = next(c for c in discovery["credentials"] if c["credential_ref"] == case.reference)
    assert match["usable"] is False
    assert match["verification_status"] == "rejected"
    assert discovery["selection_reason"] == "own_unavailable"
    assert discovery.get("selected_credential_ref") == ""

    # Using rejected credential raises error
    # owner 空间池内无其它可用凭据：结构化“均不可用”错误，含卡片指引。
    with pytest.raises(ValueError, match="本空间该系统凭据均不可用"):
        credential_headers(case.agent, case.reference, "https://example.com/api")


def test_bound_admin_feishu_dm_defaults_to_owner_scope_and_cross_task_reuse(tmp_path):
    case = _user_case(tmp_path, kind="main", url="https://example.com/api")
    row = case.row
    assert row["access_scope"] == "owner"
    assert row["schema_version"] == "task_credential.v2"
    assert row["ttl_seconds"] == 0
    assert row["origin"] == credential_origin("https://example.com/api")

    # Complete credential submission
    resolve_result = resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )
    assert resolve_result["ok"] is True

    # 1. Discover owner credentials for the site
    discovery = discover_owner_credentials(
        case.agent, url="https://example.com/api", operation="find"
    )
    assert discovery["status"] == "ok"
    assert discovery["total_count"] >= 1
    assert discovery["selected_credential_ref"] == case.reference

    # 2. Simulate another task under the bound-admin attempting to reuse the credential
    case.agent.conversation_store.claims.finish(
        {"thread_id": case.thread.thread_id, "claim_id": case.claim["claim_id"], "status": "finished"}
    )
    new_task_id = "task-bound-admin-789"
    _active(case.agent, actor_id="ou_synthetic", root_id=new_task_id)

    headers, secrets = credential_headers(
        case.agent, case.reference, "https://example.com/api/v2"
    )
    assert headers["Authorization"].startswith("Basic ")
    assert "Synthetic-API-Secret-123" in secrets


def test_local_main_chat_channel_defaults_to_owner_scope_with_url(tmp_path):
    # R1：local/main TUI 与飞书私聊同口径，有 URL 即 owner 空间池；无 URL 仍为 task。
    agent = _agent(tmp_path, kind="main")
    agent.config.feishu_session_lock_enabled = False
    store = agent.conversation_store
    thread = _chat_thread(agent)
    scope = SimpleNamespace(
        active=True,
        thread_id=thread.thread_id,
        run_id="task-cli",
        root_task_id="task-cli",
    )
    store.tasks.bind(
        {"thread_id": thread.thread_id, "task_id": "task-cli", "goal": "CLI task", "status": "active"}
    )
    from agent_py_agent.agent.user_space.task_credential_groups import new_credential_access_scope

    assert new_credential_access_scope(agent, scope, url="https://example.com/api") == "owner"
    assert new_credential_access_scope(agent, scope, url="") == "task"


def test_v2_signature_and_schema_version_invariants_and_drift_rejection(tmp_path):
    from agent_py_agent.agent.conversation.tool_approval_scope import tool_approval_scope
    from agent_py_agent.agent.user_space.interaction_refs import verify_interaction_reference
    from agent_py_agent.agent.user_space.task_credential_forms import (
        assert_credential_record_signature,
    )
    from agent_py_agent.agent.user_space.task_credential_replay import (
        assert_credential_callback_identity,
    )
    from agent_py_agent.agent.user_space.task_credentials import _assert_credential_scope

    case = _user_case(tmp_path, url="https://example.com/api")
    row = read_json_object_report(case.path, context="test").payload
    scope = tool_approval_scope(case.agent, str(case.claim["task_id"]))

    claims = verify_interaction_reference(
        case.agent.home_paths.root,
        row["reference"],
        channel="feishu",
        actor_id="ou_synthetic",
        decision="submit",
    )
    assert claims.get("schema_version") == "task_credential.v2"
    assert claims.get("origin") == credential_origin("https://example.com/api")
    assert claims.get("collection_mode") == "username_password"

    # 1. Mismatched origin in record
    mismatched_origin_row = dict(row, origin="https://unrelated.example.com")
    with pytest.raises(ValueError, match="原卡凭据绑定不匹配"):
        assert_credential_callback_identity(mismatched_origin_row, claims, case.body)
    with pytest.raises(ValueError, match="原凭据卡身份无法核验"):
        assert_credential_record_signature(case.agent, mismatched_origin_row)
    with pytest.raises(ValueError, match="凭据不属于此调用或接口"):
        _assert_credential_scope(case.agent, mismatched_origin_row, scope, "https://example.com/api")

    # 2. Mismatched collection_mode in record
    mismatched_mode_row = dict(row, collection_mode="alternative_mode")
    with pytest.raises(ValueError, match="原卡凭据绑定不匹配"):
        assert_credential_callback_identity(mismatched_mode_row, claims, case.body)
    with pytest.raises(ValueError, match="原凭据卡身份无法核验"):
        assert_credential_record_signature(case.agent, mismatched_mode_row)

    # 3. Unknown schema_version in record
    unknown_schema_row = dict(row, schema_version="task_credential.v999")
    with pytest.raises(ValueError, match="原卡凭据绑定不匹配"):
        assert_credential_callback_identity(unknown_schema_row, claims, case.body)
    with pytest.raises(ValueError, match="原凭据卡身份无法核验"):
        assert_credential_record_signature(case.agent, unknown_schema_row)
    with pytest.raises(ValueError, match="凭据不属于此调用或接口"):
        _assert_credential_scope(case.agent, unknown_schema_row, scope, "https://example.com/api")

    # 4. v1 schema with owner access_scope rejected by _assert_credential_scope
    v1_owner_row = dict(row, schema_version="task_credential.v1")
    with pytest.raises(ValueError, match="凭据不属于此调用或接口"):
        _assert_credential_scope(case.agent, v1_owner_row, scope, "https://example.com/api", require_ready=False)

    # 5. discover_owner_credentials skips tampered/unknown records cleanly
    assert resolve_private_interaction(
        case.agent, case.body, channel="feishu", actor_id="ou_synthetic"
    )["ok"]

    tampered_ref = "cred_" + ("f" * 32)
    tampered_path = credential_path(case.agent.home_paths.owner_home_dir, tampered_ref)
    tampered_record = dict(
        row,
        credential_ref=tampered_ref,
        status="ready",
        origin="https://modified.example.com",
    )
    write_json_file_atomic(tampered_path, tampered_record)

    discovery = discover_owner_credentials(
        case.agent, url="https://example.com/api", operation="find"
    )
    assert discovery["status"] == "ok"
    discovered_refs = [c["credential_ref"] for c in discovery["credentials"]]
    assert case.reference in discovered_refs
    assert tampered_ref not in discovered_refs


@pytest.fixture(params=["main", "user"], ids=["local-main-chat", "feishu-user"])
def card_tool(tmp_path, request):
    agent, _, _, _, sent = _card_agent(tmp_path, request.param, local_chat=request.param == "main")
    return RequestCredentialsTool(agent), sent


def _execute_card(agent, **params):
    from agent_py_agent.tests.test_task_credential_discovery import _credential_operation

    result, _ = _credential_operation(agent, params)
    return result


def test_card_schema_refusals_precede_handler_and_name_the_correction(card_tool, caplog):
    tool, sent = card_tool
    marker = "synthetic-invalid-value"
    ref = "cred_" + "a" * 32
    base = {"operation": "request", "access_scope": "owner", "url": "http://127.0.0.1:18421"}
    cases = [
        ({"operation": "find"}, ("$.url", "必填")),
        ({"operation": "find", "url": base["url"], "credential_ref": ref}, ("find", "url", "credential_ref", "status")),
        ({"operation": "update"}, ("$.credential_ref", "必填")),
        ({"operation": "configure", "credential_ref": ref}, ("$.authentication", "必填")),
        ({"operation": "status"}, ("$.credential_ref", "必填")),
        ({"operation": marker}, ("$.operation", "request", "update")),
        ({**base, "expiry_warning_seconds": -1}, ("$.expiry_warning_seconds", "0", "31536000")),
        ({**base, "alias": marker + "!"}, ("$.alias", "64", "小写")),
        ({**base, "collection_mode": marker}, ("$.collection_mode", "username_password")),
    ]
    cases.extend(({**base, "ttl_seconds": ttl}, ("$.ttl_seconds", "0 或 60 到 31536000", "长期", "url",
                                               "access_scope=owner", "省略 ttl_seconds"))
                 for ttl in (-1, 1, 30, 59, 31536001))
    incomplete = []
    for params, expected in cases:
        result = _execute_card(tool.agent, **params)
        assert not result.ok and not result.handler_executed and result.failure_stage == "validation"
        assert result.reported_error_code == "TOOL_INVALID_ARGUMENTS" and result.effect_outcome == "not_started"
        assert marker not in str(result)
        diagnostic = result.output.partition("该工具接受的参数")[0]
        if "anyOf" in diagnostic or not all(fragment in diagnostic for fragment in expected):
            incomplete.append(expected)
    assert marker not in caplog.text and not sent
    assert not incomplete


def test_card_refusals_name_the_field_without_echoing_values(card_tool, caplog):
    tool, sent = card_tool
    base = {"operation": "request", "access_scope": "owner", "url": "http://127.0.0.1:18421"}
    marker = "synthetic-invalid-value"
    login = {"url": base["url"], "body_fields": {"password": "secret"}, "cookies": True}
    for changes, expected in [
        ({"url": "http://example.invalid:" + marker}, ("url", "端口")),
        ({"url": "http://[::1"}, ("url", "地址")),
        ({"url": "http://example.invalid/#" + marker}, ("url", "片段")),
        ({"url": "example.invalid"}, ("url", "http")),
        ({"access_scope": "group"}, ("access_scope", "owner")),
        ({"header_name": "Host"}, ("header_name", "Authorization")),
        ({"fields": []}, ("fields", "8")),
        ({"authentication": "login", "auth_config": {**login, "url": "https://other.invalid"}}, ("auth_config.url", "同源")),
        ({"authentication": "login", "auth_config": {**login, "session_seconds": 86401}}, ("auth_config.session_seconds", "86400")),
        ({"authentication": "signature", "auth_config": {"algorithm": marker}}, ("auth_config.algorithm", "sha256")),
        ({"operation": "status", "credential_ref": marker}, ("credential_ref",)),
        ({"operation": "find", "access_scope": "task"}, ("access_scope", "owner")),
    ]:
        result = _execute_card(tool.agent, **(base | changes))
        assert not result.ok and result.handler_executed and result.reported_error_code == "CREDENTIAL_BINDING_INVALID"
        assert result.metadata["handler_details"]["credential_error"]["stage"] == "execution"
        assert result.effect_outcome == "not_started"
        assert all(fragment in result.output for fragment in expected), (expected, result.output)
        assert marker not in str(result)
    for changes, field, code in [
        ({"url": ""}, "url", "CREDENTIAL_BINDING_INVALID"),
        ({"job_id": marker}, "job_id", "CREDENTIAL_STORAGE_UNAVAILABLE"),
    ]:
        result = _execute_card(tool.agent, **(base | changes))
        assert not result.ok and result.handler_executed and result.reported_error_code == code and result.effect_outcome == "not_started"
        assert result.metadata["handler_details"]["credential_error"]["stage"] == "preflight"
        assert field in result.output and marker not in str(result)
    result = _execute_card(tool.agent, **base, authentication="login")
    assert result.handler_executed and result.reported_error_code == "CREDENTIAL_BINDING_INVALID"
    assert result.effect_outcome == "not_started" and "auth_config.url" in result.output
    assert marker not in caplog.text and not sent


def _submit_card(agent, result, **fields):
    assert result.ok and result.handler_executed
    ref = json.loads(result.output)["credential_ref"]
    path = credential_path(agent.home_paths.owner_home_dir, ref)
    row = read_json_object_report(path, context="test").payload
    body = {key: row[key] for key in ("reference", "message_id", "chat_id")}
    body.update(decision="submit", fields={**fields, "secret": uuid.uuid4().hex})
    assert resolve_private_interaction(agent, body, channel="feishu", actor_id="ou_synthetic")["ok"]
    return ref, row


def test_task_card_explains_non_reusable_scope(card_tool):
    tool, sent = card_tool
    result = _execute_card(tool.agent, operation="request")
    assert result.ok and len(sent) == 1
    card = json.loads(result.output)
    assert card == result.metadata["handler_details"]["credential"] and card["access_scope"] == "task"
    assert all(word in card["scope_notice"] for word in ("本次会话", "监控", "后续任务", "长期", "url"))
    assert card["scope_notice"] in result.output

    # 卡内私填的路径可继续绑定，不能在新卡、模型回执或唤醒中公开。
    target = "https://example.invalid/private-path"
    _, original = _submit_card(tool.agent, result, username="synthetic", target_url=target)
    updated = _execute_card(tool.agent, operation="update", credential_ref=original["credential_ref"])
    _, replacement = _submit_card(tool.agent, updated, username="synthetic")
    assert replacement["access_scope"] == "task" and replacement["target_url"] == target
    assert not replacement.get("public_target_url")
    assert "private-path" not in str(sent[-1]) and "private-path" not in str(updated)


def test_two_admitted_card_calls_have_separate_confirmed_receipts(card_tool):
    tool, sent = card_tool
    agent = tool.agent
    current = agent._current_run_params

    def issue(alias):
        agent._current_run_params = current
        try:
            return tool.execute({"operation": "request", "alias": alias, "__tool_call_id": "call-" + alias,
                                 "url": "http://127.0.0.1:18421", "access_scope": "owner",
                                 "collection_mode": "username_password"})
        finally:
            del agent._current_run_params

    aliases = ("example-a", "example-b")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(issue, aliases))
    assert len(sent) == 2
    ids = set()
    for alias, result in zip(aliases, results, strict=True):
        assert result.ok
        card = json.loads(result.output)
        dependency = result.result_envelope["input_dependency"]
        row = read_json_object_report(credential_path(agent.home_paths.owner_home_dir, card["credential_ref"]),
                                      context="test").payload
        assert row["alias"] == card["alias"] == alias and row["ttl_seconds"] == 0
        assert card["access_scope"] == "owner" and "scope_notice" not in card
        assert card["request_delivery"] == dependency["request_delivery"] == {"status": "confirmed"}
        assert row["delivery_state"] == "confirmed" and row["input_id"] == dependency["input_id"]
        ids.add(row["input_id"])
    assert len(ids) == 2 and ids == set(agent.conversation_store.tasks.load(current.task_id).input_dependency_refs)


def test_update_inherits_owner_target_and_rotates_the_pool_only_on_submit(card_tool):
    from agent_py_agent.agent.user_space.task_credential_groups import select_space_credential

    tool, sent = card_tool
    agent = tool.agent
    url = "https://example.invalid/api"
    alias = "example-service"

    original = _execute_card(agent, operation="request", url=url, access_scope="owner", alias=alias, authentication="basic")
    old, first = _submit_card(agent, original, username="synthetic")
    change = dict(credential_ref=old, authentication="header", header_name="X-API-Key")
    configured = _execute_card(agent, operation="configure", **change)
    assert not configured.ok and "update" in configured.output
    updated = _execute_card(agent, operation="update", **change)
    assert select_space_credential(agent, alias).credential_ref == old
    new, replacement = _submit_card(agent, updated, target_url=url)
    assert new != old and replacement["replaces_ref"] == old and replacement["alias"] == alias
    assert replacement["access_scope"] == "owner" and replacement["schema_version"] == "task_credential.v2"
    assert replacement["target_url"] == url and replacement["origin"] == first["origin"]
    assert replacement["ttl_seconds"] == 0 and "scope_notice" not in updated.output
    assert select_space_credential(agent, alias).credential_ref == new
    assert len(sent) == 2


@pytest.mark.parametrize("explicit_url", [True, False], ids=["explicit-url", "inherited-url"])
def test_renamed_owner_card_retires_old_alias_and_reference(card_tool, explicit_url, monkeypatch):
    from agent_py_agent.agent.user_space.task_credential_material import HostCredentialUse
    from agent_py_agent.tests import test_space_shared_credential_pool as pool

    tool, _ = card_tool
    agent = tool.agent
    url = "https://example.invalid/api"
    original = _execute_card(agent, operation="request", url=url, alias="portal-a", authentication="bearer")
    old, _ = _submit_card(agent, original)
    update = _execute_card(agent, operation="update", credential_ref=old, alias="portal-b",
                           authentication="bearer", **({"url": url} if explicit_url else {}))
    assert update.ok and update.handler_executed
    new = json.loads(update.output)["credential_ref"]
    probe = ('import json, os\n'
             'with open(os.environ["MY_AGENT_CREDENTIAL_FILE"]) as f:\n'
             f'    print({{{old!r}: "retired", {new!r}: "current"}}[json.load(f)["credential_ref"]])\n')
    assert pool._tool(tool, "scripts", {"action": "save", "effects": "read_only", "script_id": "probe", "description": "核对卡片",
                                        "code": probe}).ok

    def run(alias):
        return pool._tool(tool, "scripts", {"action": "run", "script_id": "probe", "credentials": [alias]})

    # 旧卡仍可用时取得租约，在实际启动前提交新卡，覆盖排队期间发生的替换。
    verify = HostCredentialUse.verify_execution_current

    def submit_before_launch(self, **kwargs):
        if kwargs.get("credential_ref") == old:
            _submit_card(agent, update)
        verify(self, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(HostCredentialUse, "verify_execution_current", submit_before_launch)
        queued = run("portal-a")
    entries = {item["credential_ref"]: item for item in pool._ledger(tool)["credentials"]}
    assert new != old and entries[old]["effective_status"] == "revoked" and entries[old]["replaced_by"] == new
    stale = run("portal-a")
    fresh = run("portal-b")
    seen, _ = pool._network(monkeypatch)
    by_ref = pool._tool(tool, "web_fetch", {"url": url, "credential_ref": old})

    assert fresh.ok
    outputs = [result.metadata["handler_details"]["stdout"].strip() for result in (stale, queued, fresh)]
    assert (outputs, len(seen)) == (["", "", "current"], 0)
    for result in (stale, queued):
        assert not result.ok and result.error_code == "CREDENTIAL_INPUT_UNAVAILABLE"
        assert result.effect_outcome == "not_started" and json.loads(result.output)["started"] is False
        assert "portal-a" in result.output and "portal-b" in result.output and "改名" in result.output
    assert not by_ref.ok and by_ref.error_code == "CREDENTIAL_INPUT_UNAVAILABLE"
    assert "portal-b" in by_ref.output


def test_update_refuses_to_change_the_original_target_or_scope(card_tool, caplog):
    tool, sent = card_tool
    url = "https://example.invalid/api"
    original = _execute_card(tool.agent, operation="request", url=url, access_scope="owner")
    assert original.ok
    ref = json.loads(original.output)["credential_ref"]
    marker = "synthetic-invalid-value"
    for changes in ({"url": url + "/" + marker}, {"url": ""}, {"access_scope": "task"}):
        result = _execute_card(tool.agent, operation="update", credential_ref=ref, **changes)
        assert not result.ok and result.handler_executed
        assert result.reported_error_code == "CREDENTIAL_BINDING_INVALID" and result.effect_outcome == "not_started"
        assert all(term in result.output for term in ("url", "access_scope", "request", "保留"))
        assert next(iter(changes)) in result.output.split("与原卡")[0]
        assert marker not in str(result)
    assert marker not in caplog.text and len(sent) == 1
