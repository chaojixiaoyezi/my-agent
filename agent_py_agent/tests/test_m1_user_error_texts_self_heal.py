"""Only recheck pre-send admission; keep model guidance out of both human channels."""
from __future__ import annotations

import ast
import re
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply
from agent_py_agent.agent.adapter.manager import (
    _format_gateway_im_error,
    _render_runtime_progress_event,
)
from agent_py_agent.agent.adapter.protocol import provider_message_reference
from agent_py_agent.agent.agent_core import provider_transient_auto_resume as resume
from agent_py_agent.agent.agent_core import tool_model_generation as main
from agent_py_agent.agent.backends.errors import (
    ModelNotConfiguredError,
    ProviderQueueTimeoutError,
    ProviderRequestRejectedError,
)
from agent_py_agent.agent.contracts.error_taxonomy import ERROR_CONTRACTS, error_contract
from agent_py_agent.agent.conversation import turn_resume_notice
from agent_py_agent.agent.gateway_parts import request_errors as errors
from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
from agent_py_agent.agent.gateway_parts.request_execution import (
    _apply_gateway_request_failure,
    _gateway_user_error,
)
from agent_py_agent.agent.io.projection_read_error import ProjectionReadUnavailableError
from agent_py_agent.agent.runtime_db import operations, recovery_guard
from agent_py_agent.cli.chat_parts.tui_worker_paths import _format_gateway_client_failure
from agent_py_agent.tests.test_model_store_preflight import _fixture

# “继续”只允许作为有限重试结束后的对话选择；不能放行命令、运维指引或额外的重发要求。
_RESUMABLE = {
    "MODEL_RESPONSE_TRUNCATED", "MODEL_TOOL_ARGUMENTS_INVALID", "MODEL_STREAM_INCOMPLETE",
    "MODEL_EMPTY_RESPONSE", "MODEL_RESPONSE_NOT_DECODABLE", "MODEL_RESPONSE_FAILED",
    "MODEL_RESPONSE_INCOMPLETE", "MODEL_SCHEMA_INVALID", "PROVIDER_CONNECTION_FAILED",
    "PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED", "TRANSIENT_ERROR", "PROVIDER_TIMEOUT",
    "PROVIDER_RATE_LIMITED", "PROVIDER_UNAVAILABLE", "PROVIDERTRANSIENTERROR",
    "PROVIDERTIMEOUTERROR", "PROVIDERCONNECTIONERROR", "MODEL_ANSWER_TOO_LONG", "PROVIDER_RESPONSE_TOO_LARGE",
}
_FORBIDDEN = re.compile(r"/[A-Za-z]|继续|运行诊断|管理员|开发者|查看日志|检查网络|服务端说明|选择模型|模型卡")


def test_all_public_error_rows_and_fallbacks_are_plain():
    tree = ast.parse(Path(errors.__file__).read_text(encoding="utf-8"))
    literals = {node.value for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                and re.fullmatch("[A-Z][A-Z0-9_]+", node.value)}
    codes = set(ERROR_CONTRACTS) | literals | {"", "MODEL_FUTURE", "COMPACT_FUTURE", "UNREGISTERED"}
    for code in codes | _RESUMABLE:
        message = errors.gateway_client_error_message(code)
        assert message.strip() and message == errors.gateway_im_error_message(code)
        if code in _RESUMABLE:
            assert "回复“继续”" in message and "直接说想用哪个" in message, code
            message = message.replace("回复“继续”", "", 1)
        elif code == "TURN_RESUME_LIMIT_EXCEEDED":
            assert message == turn_resume_notice.TURN_RESUME_LIMIT_NOTICE
            message = message.replace("发‘继续’", "", 1)
        if "换模型" in message or "换用" in message:
            assert "直接说想用哪个" in message, code
        assert not _FORBIDDEN.search(message), code
    history = errors.GatewayHistoryRepairUnsettledError.user_message
    assert "回复“继续”" in history and not _FORBIDDEN.search(history.replace("回复“继续”", "", 1))
    for text in (turn_resume_notice.PROVIDER_RESUME_LIMIT_NOTICE, turn_resume_notice.TURN_RESUME_LIMIT_NOTICE,
                 turn_resume_notice.turn_resume_limit_notice(backup_turns=0, recorded_in_transcript=1)):
        assert "发‘继续’" in text and not _FORBIDDEN.search(text.replace("发‘继续’", "", 1))
    # 补充消息已排成新回合，不应要求用户再次发送。
    queued = turn_resume_notice.turn_resume_limit_notice(backup_turns=1, recorded_in_transcript=1)
    assert "马上处理" in queued and not _FORBIDDEN.search(queued)


@pytest.mark.parametrize("code", [
    "MODEL_PROFILE_UNAVAILABLE", "MODEL_NOT_CONFIGURED", "CONVERSATION_TASK_BINDING_CONFLICT",
    "ACTIVE_TURN_OUTCOME_UNCERTAIN", "RUNTIME_DB_RECOVERY_REQUIRED", "INPUT_MEDIA_INVALID",
    "AGENTS_WRITE_USER_ONLY", "PLUGIN_CONFIRMATION_REQUIRED", "END_TASK_STATE_CHANGED",
])
def test_fallbacks_share_public_diagnostics_but_never_append_commands_or_internal_details(code):
    payload = dict(error_code=code, copy_command="/model", copy_commands=["/recover"],
                   next_action="查看运行诊断", error="internal-only", request_id="private-request", http_status=503)
    message = errors.gateway_client_error_message(code)
    assert not _FORBIDDEN.search(message)
    expected = f"HTTP 503：{message}（错误码 {code} · 请求 private-request）"
    assert _format_gateway_im_error(payload) == _format_gateway_client_failure(payload) == expected
    if code == "MODEL_PROFILE_UNAVAILABLE":
        assert "直接说想用哪个" in message
    if code == "MODEL_NOT_CONFIGURED":
        assert "尚未配置模型" in message and "换模型" not in message
    if code == "ACTIVE_TURN_OUTCOME_UNCERTAIN":
        assert "不要直接重做" in message


@pytest.mark.parametrize("code", ["LOCAL_MODEL_STORE_BUSY", "MODEL_PREFLIGHT_TIMEOUT"])
def test_spent_deadline_remains_a_nonretryable_model_blocker(code):
    contract = error_contract(code)
    assert contract.code == code and contract.recommended_action == "report_blocker"
    assert not contract.for_effect_outcome("not_started", read_only=True).retryable
    assert "未发送" in contract.recovery_hint and "不" in contract.recovery_hint
    assert "继续" not in contract.recovery_hint and "未发送" in errors.gateway_client_error_message(code)


@pytest.mark.parametrize("code", ["LOCAL_MODEL_STORE_BUSY", "MODEL_PREFLIGHT_TIMEOUT", "RUNTIME_DB_RECOVERY_DEFERRED"])
@pytest.mark.parametrize("owner", ["local/main", "feishu/synthetic"])
def test_slow_preflight_rechecks_original_attempt_then_generates_once(tmp_path, monkeypatch, code, owner):
    store = _fixture(tmp_path, owner, monkeypatch)
    notices, entered = [], []
    invoke = main._invoke_backend_generate

    def notice(text):
        notices.append((text, store.now, store.borrowed, len(store.sent)))

    def observe(backend, prompt, state):
        entered.append((state.call_id, state.params.attempt_id))
        return invoke(backend, prompt, replace(state, retry_sink=SimpleNamespace(write_runtime_wait=notice)))

    def read(kind):
        store.reads.append(kind)
        if store.now >= 3:
            return
        store.now += .25
        if code == "MODEL_PREFLIGHT_TIMEOUT":
            raise ProjectionReadUnavailableError("synthetic", reason="projection_read_deadline",
                                                  effect_outcome="started", retryable=True)
        if code == "RUNTIME_DB_RECOVERY_DEFERRED":
            raise recovery_guard.RuntimeDatabaseDeferred("sqlite_connection_capacity_database",
                                                         effect_outcome="not_started")
        exc = sqlite3.OperationalError("synthetic")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    monkeypatch.setattr(store, "read", read)
    monkeypatch.setattr(main, "_invoke_backend_generate", observe)
    assert store.call().text == "ok"
    assert entered == [("call", "attempt")] and store.sent == [(store.now, 1)]
    assert len(store.reads) == len(store.waits) + 1 and store.waits[:2] == [.025, .05]
    assert max(store.waits) <= 1 and not store.borrowed
    assert len(notices) == 1
    text, when, borrowed, sent = notices[0]
    assert 2 <= when < store.now and not borrowed and not sent
    assert "处理" in text and not _FORBIDDEN.search(text) and code not in text


def test_queue_already_uses_original_call_backoff_without_user_input(monkeypatch):
    waits, entries, sent = [], [], []

    def enter():
        entries.append("same")
        if len(entries) == 1:
            raise ProviderQueueTimeoutError("synthetic admission")
        sent.append("echo")
        return "done"

    monkeypatch.setattr(resume, "wait_interruptibly", waits.append)
    assert resume.run_with_provider_transient_auto_resume(enter) == "done"
    assert entries == ["same", "same"] and sent == ["echo"] and len(waits) == 1 and waits[0] > 0
    assert not _FORBIDDEN.search(errors.gateway_client_error_message("PROVIDER_QUEUE_TIMEOUT"))


@pytest.mark.parametrize("fault", ["unknown", "integrity", "expired", "fenced", "code_only", "not_retryable"])
def test_uncertain_or_terminal_preflight_is_not_retried(fault):
    deferred = recovery_guard.RuntimeDatabaseDeferred
    exc = {
        "unknown": deferred("sqlite_connection_capacity_database"),
        "integrity": recovery_guard.RuntimeDatabaseRecoveryRequired("sqlite_read_busy"),
        "expired": deferred("model_preflight_deadline", effect_outcome="not_started", retryable=False),
        "fenced": deferred("connection_generation_conflict", effect_outcome="not_started"),
        "code_only": RuntimeError("LOCAL_MODEL_STORE_BUSY"),
        "not_retryable": ProjectionReadUnavailableError("synthetic", reason="projection_read_deadline",
                                                        effect_outcome="not_started", retryable=False),
    }[fault]
    if fault == "code_only":
        exc.error_code = "LOCAL_MODEL_STORE_BUSY"
    calls = []

    def read():
        calls.append(1)
        if len(calls) > 1:
            pytest.fail("must not re-enter admission")
        raise exc

    with pytest.raises(type(exc)) as caught:
        operations.verify_model_read(read, operations.time.monotonic() + 1)
    assert caught.value is exc and calls == [1]


def test_admin_fault_logged_without_exception_message_before_user_receipt(caplog):
    error = RuntimeError("synthetic-private-value")
    error.error_code = "CONVERSATION_TASK_BINDING_CONFLICT"
    response = {}
    _apply_gateway_request_failure(SimpleNamespace(), {"request": {}}, response, error)
    assert error.error_code in caplog.text and "synthetic-private-value" not in caplog.text
    assert "已记录" in response["user_error"] and "已通知" not in response["user_error"]
    assert "已记录" not in errors.gateway_client_error_message(error.error_code)


def test_rejection_keeps_typed_facts_without_exposing_provider_text():
    error = ProviderRequestRejectedError("synthetic", status_code=403, details={"rejection_diagnostic": {
        "status_code": 403, "headers": {"x-request-id": "synthetic-id"}, "body_excerpt": "private-provider"}})
    response = {}
    _apply_gateway_request_failure(SimpleNamespace(), {"request": {}}, response, error)
    assert response["http_status"] == 403 and response["rejection_diagnostic"]["headers"]["x-request-id"] == "synthetic-id"
    assert "拒绝" in response["user_error"]
    for render in (_format_gateway_im_error, _format_gateway_client_failure):
        assert render(response) == f'HTTP 403：{response["user_error"]}（错误码 {error.error_code}）'
        assert all(word not in render(response) for word in ("private-provider", "synthetic-id"))


@pytest.mark.parametrize("has_hint", [False, True])
def test_missing_model_records_only_the_fixed_reason_and_preserves_the_private_hint(monkeypatch, caplog, has_hint):
    from agent_py_agent.agent.gateway_parts import request_worker

    request = {"prompt": "private-placeholder"}
    hint = errors.ADMIN_BINDING_HINT if has_hint else ""
    calls = []

    def hint_for_request(_agent, payload):
        calls.append(payload)
        return hint

    monkeypatch.setattr(request_worker, "admin_binding_hint_for_request", hint_for_request)
    agent = SimpleNamespace()
    assert "/admin" not in _gateway_user_error(agent, request, "PROVIDER_CONNECTION_FAILED")
    assert not calls
    error = ModelNotConfiguredError(message="private-placeholder")
    response = {}
    _apply_gateway_request_failure(agent, {"request": request}, response, error)
    assert calls == [request]
    assert response["admin_diagnostic"]["code"] == error.error_code
    assert error.error_code in caplog.text and "private-placeholder" not in caplog.text
    expected = "尚未配置模型，问题已记录，请勿在聊天里发送密钥。" + hint
    assert response["user_error"] == expected
    if has_hint:
        assert "/admin <管理员密码>" in hint and "撤回" in hint
    else:
        assert not _FORBIDDEN.search(expected)
    public = _public_result(response)
    assert "admin_diagnostic" not in public and public["error"] == expected
    assert _format_gateway_im_error(public) == _format_gateway_client_failure(public) == expected
    malformed = dict(public, user_error=expected + "private-placeholder")
    for render in (_format_gateway_im_error, _format_gateway_client_failure):
        assert render(malformed) == errors.gateway_client_error_message(error.error_code)


def test_no_receipt_without_logging_and_no_legacy_maintenance_instructions(monkeypatch):
    code = "RUNTIME_DB_RECOVERY_REQUIRED"
    public = errors.gateway_client_error_message(code)
    hint = error_contract(code).recovery_hint
    assert public != hint and "等待宿主恢复" in hint and "勿重放" in hint
    assert public == "服务没能自动恢复，任务已暂停，请不要重复提交。"
    assert _render_runtime_progress_event({"retry": {"final": True, "error_code": code}}) == public
    for render in (_format_gateway_im_error, _format_gateway_client_failure):
        assert render(dict(error_code=code, user_error="scripts/example.py --source", next_action=hint)) == public
    restart = errors.gateway_client_error_message("GATEWAY_RESTART_NOT_HOSTED")
    assert restart == "当前不能自动重启服务，这次没有重启。"
    assert "/restart" in error_contract("GATEWAY_RESTART_NOT_HOSTED").recovery_hint
    logger = errors.logging.getLogger(errors.__name__)
    monkeypatch.setattr(logger, "hasHandlers", lambda: False)
    error = ModelNotConfiguredError()
    response = {}
    _apply_gateway_request_failure(SimpleNamespace(), {"request": {}}, response, error)
    assert response["admin_diagnostic"]["code"] == error.error_code
    assert "已记录" not in response["user_error"] and "已通知" not in response["user_error"]


def test_public_reference_is_bounded_and_external_receipt_keeps_only_anonymous_reference():
    code = "PROVIDER_RATE_LIMITED"
    request_id = "synthetic-public"
    body = dict(error_code=code, http_status=429, request_id=request_id, id="internal-id",
                next_action="/model", duration_seconds=3.4, attempts=2)
    primary = "HTTP 429：" + errors.gateway_client_error_message(code)
    assert "回复“继续”" in primary and "直接说想用哪个" in primary
    local = f"{primary}（错误码 {code} · 请求 {request_id} · 用时 3.4s · 尝试 2 次）"
    assert _format_gateway_client_failure(body) == _format_gateway_im_error(body) == local
    pending = PendingGatewayReply(request_id, "feishu", "synthetic", "message", conversation_id="private")
    external = _format_gateway_im_error(body, pending=pending)
    assert external == f"{primary}（错误码 {code} · 请求参考 {provider_message_reference(request_id)}）"
    assert request_id not in external and "internal-id" not in external
    invalid = dict(body, http_status=True, duration_seconds=float("inf"), attempts=False, request_id="n" * 150)
    expected = errors.gateway_client_error_message(code) + f"（错误码 {code} · 请求 {'n' * 120}）"
    assert _format_gateway_client_failure(invalid) == _format_gateway_im_error(invalid) == expected
