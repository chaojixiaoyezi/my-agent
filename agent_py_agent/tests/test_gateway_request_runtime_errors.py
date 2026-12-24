from __future__ import annotations

from agent_py_agent.agent.gateway_parts import request_binding, request_context, request_history

"""Gateway request execution should surface bad request files as runtime errors."""

import errno
import io
import json
import re
import urllib.error
from email.message import Message
from pathlib import Path

import pytest

from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error
from agent_py_agent.agent.conversation.native_history import provider_history_messages_from_rows
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_execution
from agent_py_agent.agent.gateway_parts.io import gateway_response_path, read_json_file
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.recovery import (
    recover_gateway_processing_requests_report,
    terminalize_gateway_request_file,
)
from agent_py_agent.agent.gateway_parts.request_execution import (
    _copy_final_lease_fields,
    _handle_gateway_request,
)
from agent_py_agent.agent.gateway_parts.request_worker import (
    _finish_claimed_gateway_request,
    _process_gateway_requests,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.gateway_pending_samples import pending_paths
from agent_py_agent.tests.kept_helpers import kept_exists, put_kept
from agent_py_agent.tests.test_takeover_p1_sidecar_lifecycle import _old_birth


def test_request_rejection_does_not_guess_credentials_or_deny_prior_work():
    from agent_py_agent.agent.backends.errors import (
        ProviderRequestRejectedError,
        provider_configuration_report,
    )
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message

    exc = ProviderRequestRejectedError("HTTP 400", status_code=400)
    for text in (gateway_client_error_message(exc.error_code), provider_configuration_report(exc)):
        assert "请求" in text
        assert "配置" not in text
        assert "均未执行" not in text
        assert "密钥" not in text


@pytest.mark.parametrize("code, explanation", [
    ("SUBAGENT_INPUT_MEDIA_DISABLED", "未开启向子代理转交图片/视频"),
    ("SUBAGENT_INPUT_MEDIA_INVALID", "转交引用无效或无法读取"),
])
def test_media_delegation_rejection_has_safe_actionable_public_error(code, explanation):
    from agent_py_agent.agent.agent_core.orchestration.input_media_refs import (
        SubagentInputMediaError,
    )
    from agent_py_agent.agent.gateway_parts.http_handlers import _public_result
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message
    from agent_py_agent.agent.runtime_errors import fallback_error_code

    error = SubagentInputMediaError(code, {"requested_media_refs": ["f" * 64], "path": "/synthetic/private/input.png"})
    assert fallback_error_code(error) == code
    notice = gateway_client_error_message(code)
    public = _public_result({"ok": False, "status": "failed", "error_code": code,
                             "error": str(error), "user_error": notice})
    assert public["error_code"] == code and public["error"] == notice
    assert explanation in public["error"] and "未创建子代理" in public["error"]
    assert "任务处理失败" not in public["error"] and "去掉" not in public["error"]
    assert "f" * 64 not in public["error"] and "/synthetic/private" not in public["error"]


@pytest.mark.parametrize("status", [400, 401, 422, 0, True, "400", 900])
def test_rejection_projection_exposes_only_typed_http_status(status):
    from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_provider_error_projection

    exc = ProviderRequestRejectedError("private error HTTP 503", details={"key": "private-value"})
    exc.status_code = status
    projection = gateway_provider_error_projection(exc)
    assert projection["error_origin"] == "model_provider"
    assert "private" not in json.dumps(projection)
    if type(status) is int and 100 <= status <= 599:
        assert projection["http_status"] == status
        assert "拒绝" in projection["user_error"] and "HTTP" not in projection["user_error"]
    else:
        assert "http_status" not in projection
        assert "503" not in projection["user_error"]
        assert not re.search(r"HTTP\s+\d", projection["user_error"])


def _make_agent(tmp_path: Path) -> tuple[SimpleAgent, object]:
    cfg = AgentConfig(
        model_backend="echo",
        gateway_workspace="gateway",
        local_store_path="local_store/local.db",
        local_store_files_dir="local_store/files",
        local_store_events_path="local_store/events.jsonl",
    )
    agent = SimpleAgent(cfg, tmp_path)
    paths = gateway_paths(agent)
    for path in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses):
        path.mkdir(parents=True, exist_ok=True)
    return agent, paths


@pytest.mark.parametrize("override", [
    {"response": "已生成的半段正文"},
    {"runtime_status": "ok"},
    {"runtime_reason": "MODEL_RESPONSE_FILTERED"},
    {"turn_end_reason": "completed"},
])
def test_empty_reply_projection_never_guesses_truncation(override):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_model_response_error_projection,
    )

    fields = dict(response="", runtime_status="unfinished", runtime_reason="MODEL_RESPONSE_TRUNCATED")
    assert gateway_model_response_error_projection(SimpleNamespace(**(fields | override))) == {}


@pytest.mark.parametrize("body,status,reason,end", [
    ("", "unfinished", "MODEL_RESPONSE_TRUNCATED", "max-tokens"),
    ("已读取记录，接下来整理。", "error", "MODEL_TOOL_ARGUMENTS_INVALID", "error"),
    ("", "error", "MODEL_TOOL_ARGUMENTS_INVALID", "error"),
])
def test_model_failure_keeps_typed_terminal_and_native_history(tmp_path, monkeypatch, body, status, reason, end):
    from agent_py_agent.agent.agent_core.models import AgentRunResult
    from agent_py_agent.agent.conversation.native_history import provider_history_messages_from_rows

    agent, paths = _make_agent(tmp_path)
    request_id = "gw-empty-truncated"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(json.dumps({
        "id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open", "prompt": "整理这些本地记录",
        "execution_attempt_id": "claimed-truncated-attempt",
        "conversation": {"channel": "chat", "channel_conversation_id": "truncated-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }), encoding="utf-8")
    native = [
        {"role": "assistant", "content": [{"type": "tool_use", "id": "read-1", "name": "read_file", "input": {"path": "notes.md"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "read-1", "content": "已读取的本地记录"}]},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "整理中"}]},
    ]
    calls = []

    def run(*_args, **_kwargs):
        calls.append(1)
        return AgentRunResult(
            prompt="", response=body, backend="echo", used_memories=0, tool_rounds=1,
            runtime_status=status, runtime_reason=reason,
            runtime_source="model_provider", turn_end_reason=end,
            canonical_native_messages=native,
        )

    monkeypatch.setattr(agent, "run", run)
    response = _handle_gateway_request(agent, request_path)
    assert calls == [1], response.get("error")
    assert response["ok"] is False and response["status"] == "failed"
    assert response["error_code"] == reason
    assert response["runtime_status"] == status
    assert response["runtime_source"] == "model_provider"
    assert response["turn_end_reason"] == end
    assert response["response"] == response["channel_delivery"]["content"] == body
    assert response["tool_rounds"] == 1
    assert "已有工具操作和历史保留" in response["user_error"]
    if reason == "MODEL_TOOL_ARGUMENTS_INVALID":
        assert "参数不完整或格式无效" in response["user_error"]
        assert "本次调用未执行" in response["user_error"]
    assert "任务处理失败" not in response["user_error"]
    thread = agent.conversation_store.threads.list()[0]
    rows = agent.conversation_store.messages.recent(thread.thread_id, limit=0)
    assert rows[-1].role == "assistant" and rows[-1].content == body
    assert rows[-1].metadata["turn_end_reason"] == end
    assert list(provider_history_messages_from_rows(rows)) == native
    _finish_claimed_gateway_request(
        paths, request_path, request_id, response, conversation_store=agent.conversation_store,
    )
    assert not kept_exists(request_path)
    assert kept_exists(paths.failed / request_path.name)
    terminal = read_json_file(paths.terminal / request_path.name)
    assert terminal["terminal_response"]["error_code"] == reason


def test_retry_budget_exceeded_projection_surfaces_the_cap(tmp_path, monkeypatch):
    """到总时长上限的失败投影：error_code 是结构化新码，user_error 写明已到上限、本轮已停止。"""
    from agent_py_agent.agent.agent_core.provider_transient_auto_resume import (
        PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
    )
    from agent_py_agent.agent.backends import ProviderTimeoutError

    agent, paths = _make_agent(tmp_path)
    request_id = "gw-budget-exceeded"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(json.dumps({
        "id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open", "prompt": "继续这个长任务",
        "execution_attempt_id": "claimed-budget-attempt",
        "conversation": {"channel": "chat", "channel_conversation_id": "budget-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }), encoding="utf-8")

    def run(*_args, **_kwargs):
        exc = ProviderTimeoutError("模型接口等待首个流式事件超时", stage="first_event")
        exc.error_code = PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
        exc.retry_budget_seconds = 1800.0
        raise exc

    monkeypatch.setattr(agent, "run", run)
    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is False and response["status"] == "failed"
    assert response["error_code"] == PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED
    assert "已到" in response["user_error"] and "总时长上限" in response["user_error"]
    assert "本轮已停止" in response["user_error"]
    assert "任务处理失败" not in response["user_error"]


def test_provider_error_projection_only_reads_typed_fields():
    from agent_py_agent.agent.gateway_parts.request_errors import (
        gateway_model_response_error_projection,
    )

    fields = dict(response="普通正文", runtime_status="error", runtime_reason="MODEL_TOOL_ARGUMENTS_INVALID",
                  runtime_source="model_provider", turn_end_reason="error")
    assert gateway_model_response_error_projection(fields)["error_code"] == "MODEL_TOOL_ARGUMENTS_INVALID"
    assert gateway_model_response_error_projection(fields | {"turn_end_reason": "completed"}) == {}
    assert gateway_model_response_error_projection(fields | {"runtime_source": "tool_loop"}) == {}
    assert gateway_model_response_error_projection(fields | {"runtime_reason": "TOOL_PERMISSION_DENIED"}) == {}
    unknown = gateway_model_response_error_projection(fields | {"runtime_reason": "MODEL_NEW_PROVIDER_ERROR"})
    assert unknown["error_code"] == "MODEL_NEW_PROVIDER_ERROR"
    assert "任务处理失败" not in unknown["user_error"]


def test_untyped_empty_reply_still_has_no_deliverable_response(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.request_errors import UserReplyUnavailableError

    agent, paths = _make_agent(tmp_path)
    request_id = "gw-untyped-empty"
    request = {
        "id": request_id, "kind": "ask", "prompt": "继续整理原资料",
        "conversation": {"channel": "chat", "channel_conversation_id": "empty-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }
    store = agent.conversation_store
    thread = store.threads.get_or_create(request["conversation"])
    conversation = request_context.GatewayConversationContext(thread_id=thread.thread_id)
    context = request_context.GatewayAskRunContext(
        agent=agent, request=request, request_path=paths.processing / f"{request_id}.json",
        response_path=gateway_response_path(paths, request_id), request_id=request_id, on_chunk=None,
    )
    assert request_history.append_gateway_conversation_message(
        agent, request, conversation, request_id=request_id, role="user", content=request["prompt"],
    )
    result = SimpleNamespace(response="", runtime_status="ok", thinking="MODEL_RESPONSE_TRUNCATED")

    with pytest.raises(UserReplyUnavailableError) as caught:
        request_history.persist_gateway_assistant_result(context, conversation, result)
    assert caught.value.error_code == "USER_REPLY_UNAVAILABLE"
    assert result.response == "" and not hasattr(result, "channel_delivery")
    assert not context.response_path.exists()
    assert [(row.role, row.content) for row in store.messages.recent(thread.thread_id)] == [("user", request["prompt"])]


def test_compact_failure_keeps_its_typed_code_and_does_not_claim_data_corruption(monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.backends.errors import ProviderContextWindowError
    from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
    from agent_py_agent.agent.gateway_parts.request_errors import gateway_client_error_message

    def fail(*_args, **_kwargs):
        raise ProviderContextWindowError("source exceeds provider window")

    monkeypatch.setattr(request_context, "prepare_conversation_context", fail)
    from agent_py_agent.agent.conversation.compact_provider_surface import (
        ConversationCompactModelSurface,
    )

    # 来源先于准备加载，F6按真实同源表面冻结空历史；typed provider失败仍必须来自原prepare替身。
    source = SimpleNamespace(messages=())
    monkeypatch.setattr(request_context, "load_conversation_compact_source", lambda *_args, **_kwargs: source)
    inputs = SimpleNamespace(agent=object(), prompt="继续", request_id="r", on_chunk=None,
                             request={}, loaded_tool_names=(),
                             model_surface=ConversationCompactModelSurface(context_scope="conversation"),
                             defer_compact=False)
    with pytest.raises(ConversationCompactError) as caught:
        request_context._load_gateway_compact_context(inputs, object(), object())
    assert caught.value.error_code == "COMPACT_MODEL_CONTEXT_WINDOW_EXCEEDED"
    message = gateway_client_error_message(caught.value.error_code)
    assert "压缩未完成" in message
    assert "仍保留" in message
    assert "无法可靠读取" not in message


@pytest.mark.parametrize("reason", ["operation_outcome_uncertain", "identity_mismatch"])
def test_recovery_uncertainty_has_structured_safe_client_error(monkeypatch, reason):
    from types import SimpleNamespace

    from agent_py_agent.agent.gateway_parts.request_errors import (
        ConversationPersistenceError,
        gateway_client_error_message,
    )

    repo = SimpleNamespace(recover_recorded_active_turn_attempt=lambda **kwargs: {
        "status": "rejected", "reason": reason, "operation_id": "private-operation-id"
    })
    context = SimpleNamespace(
        request={}, request_id="request",
        agent=SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo)),
    )
    monkeypatch.setattr(request_binding, 'gateway_request_is_active_turn_recovery', lambda *args: True)
    monkeypatch.setattr(request_binding, 'gateway_runtime_authority', lambda *args: {
        "task_id": "task", "run_id": "request"
    })
    with pytest.raises(ConversationPersistenceError) as caught:
        request_execution._recover_gateway_active_turn_authority(context, [])
    code = caught.value.error_code
    message = gateway_client_error_message(code)
    assert "private-operation-id" not in message
    assert "任务处理失败" not in message
    if reason == "operation_outcome_uncertain":
        assert code == "ACTIVE_TURN_OUTCOME_UNCERTAIN"
        assert "不要直接重做" in message
    else:
        assert code == "CONVERSATION_PERSISTENCE_UNAVAILABLE"
        assert "会话记录" in message


def test_terminal_and_provider_admission_share_exact_turn_winner(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_id = "gw-terminal-wins-admission"
    attempt_id = "attempt-terminal-wins"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(
        json.dumps(
            {
                "id": request_id,
                "kind": "ask",
                "status": "processing",
                "turn_phase": "open",
                "execution_attempt_id": attempt_id,
            }
        ),
        encoding="utf-8",
    )
    dedupe_key = "thread/terminal-wins"
    entry = agent.conversation_store.guidance.append_once(
        {
            "target_type": "request",
            "target_id": request_id,
            "message": "终态先赢时不能触网",
            "metadata": {
                "dedupe_key": dedupe_key,
                "expected_turn_id": request_id,
            },
        },
        dedupe_key=dedupe_key,
    )
    assert agent.conversation_store.guidance.claim_for_turn(
        entry,
        expected_turn_id=request_id,
        attempt_id=attempt_id,
    )
    guard = request_binding.GatewayActiveTurnTransition(
        request_path,
        request_id,
        attempt_id,
    )

    terminalize_gateway_request_file(
        paths,
        request_path,
        paths.done,
        request_id,
        conversation_store=agent.conversation_store,
        terminal_response={"id": request_id, "ok": True, "status": "done"},
    )

    with pytest.raises(InterruptedError, match="closed"):
        guard(
            "submit",
            lambda: agent.conversation_store.guidance.submissions.mark_submitted(
                request_id,
                [entry],
                attempt_id=attempt_id,
                provider_call_id="provider-after-terminal",
            ),
        )
    receipt = agent.conversation_store.guidance.receipt(dedupe_key)
    assert receipt is not None and receipt.status == "rejected"


def test_provider_admission_winner_stays_unknown_after_terminal(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_id = "gw-provider-wins-admission"
    attempt_id = "attempt-provider-wins"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(
        json.dumps(
            {
                "id": request_id,
                "kind": "ask",
                "status": "processing",
                "turn_phase": "open",
                "execution_attempt_id": attempt_id,
            }
        ),
        encoding="utf-8",
    )
    dedupe_key = "thread/provider-wins"
    entry = agent.conversation_store.guidance.append_once(
        {
            "target_type": "request",
            "target_id": request_id,
            "message": "模型提交先赢时不能自动重排",
            "metadata": {
                "dedupe_key": dedupe_key,
                "expected_turn_id": request_id,
            },
        },
        dedupe_key=dedupe_key,
    )
    assert agent.conversation_store.guidance.claim_for_turn(
        entry,
        expected_turn_id=request_id,
        attempt_id=attempt_id,
    )
    guard = request_binding.GatewayActiveTurnTransition(
        request_path,
        request_id,
        attempt_id,
    )

    submitted = guard(
        "submit",
        lambda: agent.conversation_store.guidance.submissions.mark_submitted(
            request_id,
            [entry],
            attempt_id=attempt_id,
            provider_call_id="provider-before-terminal",
        ),
    )
    terminalize_gateway_request_file(
        paths,
        request_path,
        paths.done,
        request_id,
        conversation_store=agent.conversation_store,
        terminal_response={"id": request_id, "ok": True, "status": "done"},
    )

    assert submitted == (entry.guidance_id,)
    receipt = agent.conversation_store.guidance.receipt(dedupe_key)
    assert receipt is not None and receipt.status == "submitted"


def test_missing_processing_never_creates_empty_terminal_authority(tmp_path: Path) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-missing-processing"
    missing = paths.processing / f"{request_id}.json"

    with pytest.raises(FileNotFoundError, match="canonical terminal"):
        terminalize_gateway_request_file(
            paths,
            missing,
            paths.failed,
            request_id,
            terminal_response={"id": request_id, "ok": False, "status": "failed"},
        )

    assert not (paths.terminal / f"{request_id}.json").exists()


def test_handle_gateway_request_reports_bad_request_json(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.processing / "gw-bad-request.json"
    request_path.write_text("{bad json", encoding="utf-8")

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is False
    assert response["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"
    assert response["request_load_error"]["context"] == "gateway.request_execution.request.read"
    assert "unsupported" not in response["error"].lower()


def test_invalid_client_workspace_fails_before_model_and_transcript(
    tmp_path: Path,
    monkeypatch,
) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.processing / "gw-invalid-workspace.json"
    request_path.write_text(
        json.dumps(
            {
                "id": "gw-invalid-workspace",
                "kind": "ask",
                "prompt": "不得在 daemon cwd 兜底执行",
                "workspace": {
                    "cwd": str(tmp_path / "missing-project"),
                    "roots": [str(tmp_path)],
                },
                "conversation": {
                    "channel": "chat",
                    "channel_conversation_id": "invalid-workspace-session",
                    "channel_user_id": "local-agent",
                    "canonical_user_id": "local-agent",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        agent,
        "run",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("invalid workspace must stop before model execution")
        ),
    )

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is False
    assert response["error_code"] == "GATEWAY_WORKSPACE_INVALID"
    assert "工作目录不可用" in response["user_error"] and "workspace.cwd" not in response["user_error"]
    assert "workspace.cwd 目录不存在或不可访问" in response["error"]
    assert agent.conversation_store.threads.list() == []


def test_handle_gateway_request_ignores_orphan_bad_response_projection(tmp_path: Path) -> None:
    from agent_py_agent.agent.backends import get_backend

    agent, paths = _make_agent(tmp_path)
    # 有 Home 的 Gateway 请求只认模型目录；本例要真实重跑，构造后显式注入离线 echo（未配置作用域只保留注入后端）。
    agent.backend = get_backend("echo", agent.config)
    request_id = "gw-bad-response"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(
        json.dumps({
            "id": request_id, "kind": "ask", "prompt": "should not rerun",
            "status": "processing", "turn_phase": "open", "execution_attempt_id": "claimed-attempt",
        }),
        encoding="utf-8",
    )
    gateway_response_path(paths, request_id).write_text("{bad json", encoding="utf-8")

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is True
    assert "should not rerun" in response["response"]
    assert response.get("error_code") != "GATEWAY_RESPONSE_LOAD_ERROR"


def test_failed_request_preserves_structured_tool_progress_in_terminal_response(
    tmp_path: Path,
    monkeypatch,
) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.processing / "gw-progress-then-fail.json"
    request_path.write_text(
        '{"id":"gw-progress-then-fail","kind":"ask","prompt":"work"}',
        encoding="utf-8",
    )

    def fail_after_progress(context):
        context.on_chunk.write_progress(
            {
                "round": 3,
                "call_index": 0,
                "tool": "run_command",
                "phase": "finished",
                "status": "completed",
            },
            "",
        )
        from agent_py_agent.agent.backends.errors import ProviderRequestRejectedError

        raise ProviderRequestRejectedError("private provider response", status_code=400)

    monkeypatch.setattr(request_execution, "_run_gateway_ask", fail_after_progress)

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is False
    assert response["status"] == "failed"
    assert response["tool_rounds"] == 3
    assert response["http_status"] == 400
    assert response["error_origin"] == "model_provider"
    assert "拒绝" in response["user_error"] and "HTTP" not in response["user_error"]
    assert "private" not in response["user_error"]


def test_failed_request_archive_preserves_typed_terminal_cause(
    tmp_path: Path,
) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-provider-timeout"
    processing_path = paths.processing / f"{request_id}.json"
    processing_path.write_text(
        '{"id":"gw-provider-timeout","kind":"ask","status":"processing"}',
        encoding="utf-8",
    )
    response = {
        "id": request_id,
        "ok": False,
        "status": "failed",
        "error_code": "MODEL_PROVIDER_TIMEOUT",
        "error": "ProviderTimeoutError: stream idle timeout",
        "ended_at": 123.0,
    }

    _finish_claimed_gateway_request(paths, processing_path, request_id, response)

    archived = read_json_file(paths.failed / f"{request_id}.json")
    assert archived["ok"] is False
    assert archived["error_code"] == "MODEL_PROVIDER_TIMEOUT"
    assert archived["error"] == "ProviderTimeoutError: stream idle timeout"


def test_cancelled_request_preserves_structured_tool_progress_in_terminal_response(
    tmp_path: Path,
    monkeypatch,
) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.processing / "gw-progress-then-stop.json"
    put_kept(
        request_path,
        '{"id":"gw-progress-then-stop","kind":"ask","prompt":"work"}',
    )

    def stop_after_progress(_context, on_chunk):
        on_chunk.write_progress(
            {
                "round": 4,
                "call_index": 0,
                "tool": "run_command",
                "phase": "finished",
                "status": "completed",
            },
            "",
        )
        payload = read_json_file(request_path)
        payload["cancel_requested"] = True
        put_kept(request_path, json.dumps(payload))

    monkeypatch.setattr(
        request_execution,
        "_execute_gateway_request_body",
        stop_after_progress,
    )

    response = _handle_gateway_request(agent, request_path)

    assert response["ok"] is True
    assert response["status"] == "interrupted"
    assert response["error_code"] == "INTERRUPTED"
    assert response["tool_rounds"] == 4


@pytest.mark.parametrize("fault", [
    "exact", "ordinary-eintr", "ordinary-io", "prior-runtime", "wrong-transport",
    "wrong-epoch", "wrong-owner", "missing-owner", "wrong-stop", "missing-stop",
])
def test_stop_before_binding_projects_only_the_original_fenced_transport(tmp_path, monkeypatch, fault):
    from agent_py_agent.agent.gateway_parts.request_errors import GatewayStoppedBeforeRuntimeBinding

    agent, paths = _make_agent(tmp_path)
    request_id, transport, stop_id = "gw-fenced", "gateway-attempt-first", "gwctl-msg-stop"
    path = paths.processing / f"{request_id}.json"
    original = {"id": request_id, "kind": "ask", "prompt": "work", "status": "processing",
                "execution_attempt_id": transport, "lease_epoch": 1, "lease_owner": transport}
    if fault == "missing-owner":
        del original["lease_owner"]
    put_kept(path, json.dumps(original))
    writer = request_binding.GatewayTaskBindingWriter(path, request_id, execution_attempt_id=transport)
    authority = {"invocation_run_id": request_id, "task_id": request_id, "run_id": request_id,
                 "agent_run_id": "main-run", "attempt_id": "main-attempt"}
    if fault == "prior-runtime":
        assert writer.bind_runtime_authority(authority)
    persisted = {**read_json_file(path), "tool_stop_fence": stop_id}
    put_kept(path, json.dumps(persisted))

    def try_binding(_context, _on_chunk):
        if fault in {"ordinary-eintr", "ordinary-io"}:
            raise OSError(errno.EINTR if fault == "ordinary-eintr" else errno.EIO, "unrelated system error")
        try:
            writer.bind_runtime_authority(authority)
        except GatewayStoppedBeforeRuntimeBinding as stopped:
            assert (stopped.request_id, stopped.execution_attempt_id, stopped.lease_epoch, stopped.stop_operation_id) == (
                request_id, transport, 1, stop_id,
            )
            current = read_json_file(path)
            if fault == "wrong-transport":
                current["execution_attempt_id"] = "gateway-attempt-successor"
            elif fault == "wrong-epoch":
                current["lease_epoch"] = 2
            elif fault == "wrong-owner":
                current["lease_owner"] = "successor-lease"
            elif fault == "wrong-stop":
                current["tool_stop_fence"] = "gwctl-msg-other"
            elif fault == "missing-stop":
                del current["tool_stop_fence"]
            put_kept(path, json.dumps(current))
            raise

    monkeypatch.setattr(request_execution, "_execute_gateway_request_body", try_binding)
    response = _handle_gateway_request(agent, path)
    if fault == "exact":
        assert (response["ok"], response["status"], response["error_code"]) == (True, "interrupted", "INTERRUPTED")
        assert response["interruption_reason"] == "request_cancelled" and not response.get("user_error")
    else:
        assert response["ok"] is False and response["status"] == "failed"
        assert response["error_code"] != "INTERRUPTED" and "interruption_reason" not in response


def test_process_gateway_requests_preserves_bad_request_diagnostic(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.inbox / "gw-bad-inbox.json"
    put_kept(request_path, "{bad json")

    # 坏件由队列直接封存，未产生计入 worker 的领取。
    assert _process_gateway_requests(agent, paths) == 0

    response = read_json_file(gateway_response_path(paths, "gw-bad-inbox"))
    assert response["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"
    assert response["request_load_error"]["context"] == "gateway.claim.request.recheck"
    terminal = read_json_file(paths.terminal / request_path.name)
    assert terminal["terminal_response"] == response
    assert kept_exists(paths.failed / "gw-bad-inbox.json")
    assert not kept_exists(request_path)
    assert not kept_exists(paths.processing / request_path.name)


def test_standalone_response_never_overrides_unreadable_processing(
    tmp_path: Path,
) -> None:
    agent, paths = _make_agent(tmp_path)
    request_id = "gw-untrusted-standalone-response"
    request_path = paths.inbox / f"{request_id}.json"
    put_kept(request_path, "{bad json")
    put_kept(
        gateway_response_path(paths, request_id),
        json.dumps(
            {
                "id": request_id,
                "ok": True,
                "status": "done",
                "response": "这份孤立结果不能成为权威",
            }
        ),
    )

    # 坏件由队列直接封存，未产生计入 worker 的领取。
    assert _process_gateway_requests(agent, paths) == 0

    response = read_json_file(gateway_response_path(paths, request_id))
    canonical = read_json_file(paths.terminal / f"{request_id}.json")
    assert response["ok"] is False
    assert response["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"
    assert response["request_load_error"]["context"] == "gateway.claim.request.recheck"
    assert canonical["terminal_response"] == response
    assert kept_exists(paths.failed / request_path.name)
    assert not kept_exists(request_path)
    assert not kept_exists(paths.processing / request_path.name)


def test_claimed_request_identity_conflict_fails_without_provider(
    tmp_path: Path,
    monkeypatch,
) -> None:
    agent, paths = _make_agent(tmp_path)
    path_request_id = "gw-path-authority"
    conflicting_id = "gw-payload-conflict"
    request_path = paths.inbox / f"{path_request_id}.json"
    put_kept(
        request_path,
        json.dumps(
            {
                "id": conflicting_id,
                "request_id": conflicting_id,
                "kind": "ask",
                "goal": "这条损坏请求不能进入模型",
            }
        ),
    )

    def fail_if_provider_runs(*_args, **_kwargs):
        raise AssertionError("identity-conflicting request reached provider execution")

    monkeypatch.setattr(
        "agent_py_agent.agent.gateway_parts.request_worker._handle_gateway_request",
        fail_if_provider_runs,
    )

    assert _process_gateway_requests(agent, paths) == 1

    response = read_json_file(gateway_response_path(paths, path_request_id))
    assert response["id"] == path_request_id
    assert response["error_code"] == "GATEWAY_REQUEST_IDENTITY_CONFLICT"
    assert response["request_identity_error"]["payload_id"] == conflicting_id
    assert kept_exists(paths.failed / f"{path_request_id}.json")
    assert not kept_exists(gateway_response_path(paths, conflicting_id))
    assert not kept_exists(paths.terminal / f"{conflicting_id}.json")


def test_pending_request_iteration_keeps_fresh_requests_ahead_of_recovery(tmp_path: Path) -> None:
    _agent, paths = _make_agent(tmp_path)
    (paths.inbox / "normal.json").write_text(
        '{"id": "normal", "priority": "interactive", "created_at": 1}',
        encoding="utf-8",
    )
    (paths.inbox / "recovery.json").write_text(
        '{"id": "recovery", "priority": "recovery", "created_at": 2}',
        encoding="utf-8",
    )

    assert [path.name for path in pending_paths(paths)] == ["normal.json", "recovery.json"]


def test_process_gateway_requests_skips_future_not_before_request(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.inbox / "future.json"
    put_kept(
        request_path,
        '{"id": "future", "kind": "ask", "prompt": "later", "not_before_at": 99999999999}',
    )

    assert _process_gateway_requests(agent, paths) == 0
    assert kept_exists(request_path)
    assert not kept_exists(paths.processing / "future.json")


def test_recover_processing_request_reports_bad_request_json(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_path = paths.processing / "gw-bad-processing.json"
    put_kept(request_path, "{bad json")

    report = recover_gateway_processing_requests_report(paths, startup=True, agent=agent)

    assert report.summary["failed"] == 1
    assert report.load_errors[0]["context"] == "gateway.recovery.processing.read"
    response = read_json_file(gateway_response_path(paths, "gw-bad-processing"))
    assert response["error_code"] == "GATEWAY_REQUEST_LOAD_ERROR"
    assert response["request_load_error"]["context"] == "gateway.recovery.processing.read"
    assert kept_exists(paths.failed / "gw-bad-processing.json")


def test_copy_final_lease_fields_reports_bad_final_request_json(tmp_path: Path) -> None:
    request_path = tmp_path / "gw-final-bad.json"
    request_path.write_text("{bad json", encoding="utf-8")
    response = {"lease_owner": ""}

    _copy_final_lease_fields(response, request_path)

    assert response["final_request_load_error"]["context"] == "gateway.request_execution.final_request.read"


def test_finish_claimed_request_reports_bad_final_request_archive_json(tmp_path: Path) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-final-archive-bad"
    processing_path = paths.processing / f"{request_id}.json"
    processing_path.write_text("{bad json", encoding="utf-8")
    response = {"id": request_id, "ok": True, "status": "done"}

    _finish_claimed_gateway_request(paths, processing_path, request_id, response)

    archived_response = read_json_file(gateway_response_path(paths, request_id))
    assert (
        archived_response["final_request_load_error"]["context"]
        == "gateway.terminalize.request.read"
    )


def test_stale_worker_result_never_materializes_missing_terminal(
    tmp_path: Path,
) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-stale-worker-result"
    processing_path = paths.processing / f"{request_id}.json"
    processing_path.write_text(
        json.dumps(
            {
                "id": request_id,
                "kind": "ask",
                "status": "processing",
                "turn_phase": "open",
                "execution_attempt_id": "new-attempt",
                "lease_epoch": 2,
            }
        ),
        encoding="utf-8",
    )

    _finish_claimed_gateway_request(
        paths,
        processing_path,
        request_id,
        {"id": request_id, "ok": True, "status": "done", "response": "旧答复"},
        expected_execution_attempt_id="old-attempt",
        expected_lease_epoch=1,
    )

    current = read_json_file(processing_path)
    assert current["execution_attempt_id"] == "new-attempt"
    assert not (paths.terminal / f"{request_id}.json").exists()
    assert not gateway_response_path(paths, request_id).exists()


def test_claim_persists_server_request_fingerprint(tmp_path: Path) -> None:
    from agent_py_agent.agent.gateway_parts.io import write_json_file
    from agent_py_agent.agent.gateway_parts.queue_service import claim_request

    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-fingerprint-claim"
    pending = paths.inbox / f"{request_id}.json"
    write_json_file(
        pending,
        {
            "id": request_id,
            "kind": "ask",
            "goal": "same id must preserve this exact request",
            "user_id": "u-1",
            "conversation": {"channel": "chat", "canonical_user_id": "u-1"},
        },
    )

    claim = claim_request(paths, pending)

    assert claim is not None
    claimed = read_json_file(claim.path)
    assert claimed["request_fingerprint_schema"] == "gateway_request_fingerprint.v1"
    assert len(claimed["request_fingerprint"]) == 64


# LLM: Build the real owner store and queue binding before a recovery-affine claim exists.
# 函数用途: 为断电边界测试准备真实请求和会话，测试本身不触网或伪造模型产物。
def _recoverable_claim_fixture(tmp_path):
    agent, paths = _make_agent(tmp_path)
    thread = agent.conversation_store.threads.get_or_create({
        "canonical_user_id": "owner", "channel": "chat",
        "channel_conversation_id": "session", "channel_user_id": "owner",
    })
    request_id = "request-recovery-claim"
    path = paths.processing / f"{request_id}.json"
    request = {
        "id": request_id, "kind": "ask", "prompt": "继续整理资料",
        "status": "processing", "execution_attempt_id": "transport-original",
    }
    path.write_text(json.dumps(request), encoding="utf-8")
    writer = request_binding.GatewayTaskBindingWriter(
        path, request_id, request, "transport-original",
    )
    writer.bind_conversation_claim(thread.thread_id)
    return agent, paths, thread.thread_id, request_id, path, writer


@pytest.mark.parametrize("later", [
    "original", "successor_claim", "successor_attempt", "missing_fence", "goal", "pending_terminal",
    "process_gone", "process_gone_unknown",
])
def test_stopped_terminal_commit_settles_only_original_late_foreground_link(tmp_path, later):
    from dataclasses import replace

    from agent_py_agent.agent.gateway_parts import control_service
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.queue_service import mark_request_stopping_payload

    agent, paths, thread_id, request_id, path, writer = _recoverable_claim_fixture(tmp_path)
    store = agent.conversation_store
    owner_id = agent.home_paths.owner_id
    store.threads.update_atomic(
        thread_id, lambda thread: replace(thread, owner_id=owner_id, owner_home=str(agent.home_paths.owner_home_dir)),
    )
    transport = {"execution_attempt_id": "transport-original", "lease_epoch": 1}
    write_json_file_atomic(path, {**read_json_file(path), **transport, "owner_id": owner_id})
    claim_request = {"thread_id": thread_id, "task_id": f"gateway:{request_id}",
                     "reason": "gateway_foreground_turn", "recover_same_task_only": True}
    original = store.claims.acquire({**claim_request, "gateway_execution_identity": transport})
    assert original is not None
    # 首受理时原前台已取车道，但尚未发布运行绑定和会话链接。
    assert "runtime_authority" not in read_json_file(path)
    assert not store.threads.require(thread_id).active_task_ids

    repo = agent.subagents.runtime_db
    task = repo.create_task(task_id=request_id, owner_id=owner_id, thread_id=thread_id,
                            conversation_task_id=request_id)
    task_run = repo.create_task_run(task_id=task["task_id"])
    run = repo.create_agent_run(task_run_id=task_run["task_run_id"], run_id=request_id, role="main")
    attempt = repo.create_attempt(run["agent_run_id"])
    assert writer.bind_runtime_authority({
        "invocation_run_id": request_id, "task_id": request_id, "run_id": request_id,
        "agent_run_id": run["agent_run_id"], "attempt_id": attempt["attempt_id"],
    })
    task_path = str(agent.home_paths.owner_home_dir / "tasks" / request_id)
    store.tasks.bind({"thread_id": thread_id, "task_id": request_id, "task_path": task_path, "goal": "原前台任务"})
    assert request_binding.persist_gateway_request_task_binding(
        path, request_id, thread_id=thread_id, task_id=request_id, task_path=task_path,
    )
    stop_id = "gwctl-msg-original-stop"
    if later != "missing_fence":
        assert repo.publish_thread_stop([(thread_id, run["agent_run_id"], attempt["attempt_id"])], stop_id)
    stopped = mark_request_stopping_payload(
        {**read_json_file(path), "tool_stop_fence": stop_id}, user_id="owner", now=original["started_at"] + 1,
    )
    process_gone = later.startswith("process_gone")
    if process_gone:
        # 网关停机时这一轮还没收完就退出：原执行轮再也不会提交终态，接手的进程自己结清，不能一直等。
        stopped["lease_process_identity"] = _old_birth(True)[1]
        if later == "process_gone_unknown":
            with repo.transaction() as conn:
                conn.execute("UPDATE agent_attempts SET status='unknown' WHERE attempt_id=?", (attempt["attempt_id"],))
                conn.execute("UPDATE agent_runs SET status='unknown' WHERE agent_run_id=?", (run["agent_run_id"],))
    write_json_file_atomic(path, stopped)
    response = {"id": request_id, "status": "interrupted", "ok": True, "error_code": "INTERRUPTED"}
    if later == "pending_terminal":
        with pytest.raises(BlockingIOError, match="等待原执行轮提交终态"):
            terminalize_gateway_request_file(paths, path, paths.done, request_id, conversation_store=store,
                                             terminal_response=response)
        assert store.tasks.load(request_id).status == "active"
        assert store.claims.load(thread_id)["status"] == "running"
        assert not (paths.terminal / path.name).exists()
    if not process_gone:
        repo.settle_agent_run(agent_run_id=run["agent_run_id"], attempt_id=attempt["attempt_id"], status="cancelled")
    successor = None
    if later == "successor_claim":
        assert store.claims.finish({"thread_id": thread_id, "claim_id": original["claim_id"], "status": "cancelled"})
        successor = store.claims.acquire({
            **claim_request, "gateway_execution_identity": {"execution_attempt_id": "new-transport", "lease_epoch": 2},
        })
        assert successor is not None
    elif later == "successor_attempt":
        successor = repo.create_attempt(run["agent_run_id"])
        assert successor["attempt_id"] != attempt["attempt_id"]
    elif later == "goal":
        goal = store.goals.create({"thread_id": thread_id, "task_id": request_id, "objective": "继续原 Goal"})

    terminalize_gateway_request_file(paths, path, paths.done, request_id, conversation_store=store,
                                     terminal_response=response)
    settled = process_gone or later in {"original", "pending_terminal"}
    if process_gone:
        assert not kept_exists(path) and kept_exists(paths.terminal / path.name)
        assert store.claims.load(thread_id)["status"] == "cancelled"
        assert repo.get_attempt(attempt["attempt_id"])["status"] == ("unknown" if later == "process_gone_unknown" else "cancelled")
    expected_status = "interrupted" if settled else "active"
    assert store.tasks.load(request_id).status == expected_status
    idle, live = control_service._status_view_indexed_tasks(store, store.threads.require(thread_id))
    assert (idle and not live) is settled
    if later == "successor_claim":
        assert store.claims.load(thread_id)["claim_id"] == successor["claim_id"]
        assert store.claims.load(thread_id)["status"] == "running"
    elif later == "successor_attempt":
        assert repo.get_attempt(successor["attempt_id"])["status"] == "running"
    elif later == "goal":
        assert store.goals.load(thread_id) == goal
    if settled:
        archived = paths.terminal / path.name
        terminalize_gateway_request_file(paths, archived, paths.done, request_id, conversation_store=store)
        assert store.tasks.load(request_id).status == "interrupted"


@pytest.mark.parametrize("status", ["done", "failed", "cancelled", "interrupted"])
@pytest.mark.parametrize("moment", ["acquired", "returned", "reclaimed"])
def test_terminal_commit_releases_exact_foreground_recovery_claim(tmp_path, monkeypatch, status, moment):
    from agent_py_agent.agent.conversation import store_claims as store_module
    from agent_py_agent.agent.conversation.run_claim import (
        ConversationRunLaneRequest,
        conversation_run_lane,
    )

    agent, paths, thread_id, request_id, path, _writer = _recoverable_claim_fixture(tmp_path)
    store = agent.conversation_store
    claim_request = {
        "thread_id": thread_id, "task_id": f"gateway:{request_id}",
        "reason": "gateway_foreground_turn", "recover_same_task_only": True,
    }
    if moment == "reclaimed":
        original = {**read_json_file(path), "lease_epoch": 1}
        put_kept(path, json.dumps(original))
        claim_request["gateway_execution_identity"] = {
            "execution_attempt_id": original["execution_attempt_id"], "lease_epoch": original["lease_epoch"],
        }
    if moment == "returned":
        with conversation_run_lane(ConversationRunLaneRequest(
            store=store, thread_id=thread_id, claim_task_id=claim_request["task_id"],
            reason="gateway_foreground_turn", lease_seconds=90, heartbeat_interval_seconds=1,
            interrupt_check=lambda: False, recover_same_task_only=True,
        )) as claim:
            assert claim["task_id"] == claim_request["task_id"]
    else:
        claim = store.claims.acquire(claim_request)
    assert store.claims.load(thread_id)["status"] == "running"
    monkeypatch.setattr(store_module, "process_identity_is_live", lambda _: False)
    assert store.claims.acquire({
        "thread_id": thread_id, "task_id": request_id, "reason": "subagent_runner_finished",
    }) is None
    if moment == "reclaimed":
        successor = {"execution_attempt_id": "transport-recovery", "lease_epoch": original["lease_epoch"] + 1}
        assert store.claims.acquire({**claim_request, "gateway_execution_identity": successor}) is None
        recovered = {**original, **successor, "active_turn_recovery": {
            "schema_version": "gateway_active_turn_recovery.v1", "cause": "gateway_restart",
            "request_id": request_id, "dead_execution_attempt_id": original["execution_attempt_id"],
            "dead_lease_epoch": original["lease_epoch"],
        }}
        put_kept(path, json.dumps(recovered))
        context = request_context.GatewayAskRunContext(agent, recovered, path, path.with_suffix(".response"),
                                                      request_id, None)
        with request_binding.gateway_conversation_execution_lane(context, thread_id) as replacement:
            assert replacement["claim_id"] != claim["claim_id"]
            assert replacement["gateway_execution_identity"] == successor
    target = paths.done if status == "done" else paths.failed
    terminalize_gateway_request_file(
        paths, path, target, request_id, conversation_store=store,
        terminal_response={"id": request_id, "status": status, "ok": status == "done"},
    )
    assert store.claims.load(thread_id)["status"] == (
        {"done": "finished", "interrupted": "cancelled"}.get(status, status)
    )
    assert not kept_exists(path)
    later = store.claims.acquire({
        "thread_id": thread_id, "task_id": "gateway:later-request", "recover_same_task_only": True,
    })
    assert later is not None
    terminalize_gateway_request_file(
        paths, paths.terminal / path.name, target, request_id, conversation_store=store,
    )
    current = store.claims.load(thread_id)
    assert current["claim_id"] == later["claim_id"] and current["status"] == "running"


@pytest.mark.parametrize("busy", [False, True])
def test_only_a_lane_that_must_be_waited_for_marks_the_user_active_at_once(tmp_path, monkeypatch, busy):
    """车道空着就随用户消息一起登记；别人占着要等，先登记一次，让正在做的闲置压缩让位。"""
    from agent_py_agent.agent.conversation.run_claim import ConversationLaneDeferred

    agent, _paths, thread_id, request_id, path, _writer = _recoverable_claim_fixture(tmp_path)
    store = agent.conversation_store
    recorded = []
    original = store.threads.record_user_activity
    monkeypatch.setattr(store.threads, "record_user_activity",
                        lambda *args, **options: (recorded.append(options["request_id"]), original(*args, **options))[1])
    if busy:
        assert store.claims.acquire({"thread_id": thread_id, "task_id": "background:holder", "reason": "test"})
    monkeypatch.setattr(request_binding, "GATEWAY_CLAIM_WAIT_SECONDS", 0.6)
    context = request_context.GatewayAskRunContext(agent, read_json_file(path), path, path.with_suffix(".response"),
                                                   request_id, None)
    if busy:
        with (pytest.raises(ConversationLaneDeferred),
              request_binding.gateway_conversation_execution_lane(context, thread_id)):
            pass
    else:
        with request_binding.gateway_conversation_execution_lane(context, thread_id) as claim:
            assert claim
    metadata = store.threads.require(thread_id).metadata
    assert recorded == ([request_id] if busy else [])
    assert metadata.get("last_user_activity_request_id") == (request_id if busy else None)
    assert metadata.get("user_activity_generation", 0) == int(busy)


def test_recovery_claim_cleanup_failure_is_repaired_without_reexecuting(tmp_path, monkeypatch):
    agent, paths, thread_id, request_id, path, _writer = _recoverable_claim_fixture(tmp_path)
    store = agent.conversation_store
    store.claims.acquire({
        "thread_id": thread_id, "task_id": f"gateway:{request_id}", "recover_same_task_only": True,
    })
    finish = store.claims.finish

    def fail_cleanup(_request):
        raise OSError("test claim cleanup unavailable")

    monkeypatch.setattr(store.claims, "finish", fail_cleanup)
    with pytest.raises(OSError, match="cleanup unavailable"):
        terminalize_gateway_request_file(
            paths, path, paths.failed, request_id, conversation_store=store,
            terminal_response={"id": request_id, "status": "failed", "ok": False},
        )
    assert read_json_file(path)["schema_version"] == "gateway_terminal_request.v1"
    assert store.claims.load(thread_id)["status"] == "running"
    monkeypatch.setattr(store.claims, "finish", finish)
    report = recover_gateway_processing_requests_report(paths, startup=True, agent=agent)
    assert report.summary["archived"] == 1, report
    assert not path.exists()
    assert store.claims.load(thread_id)["status"] == "failed"


@pytest.mark.parametrize("fault", ["write_failure", "thread_rebind", "cancelled"])
def test_recovery_claim_binding_fails_before_acquiring_execution(tmp_path, monkeypatch, fault):
    from agent_py_agent.agent.gateway_parts.request_errors import ConversationPersistenceError

    agent, _paths, thread_id, request_id, path, writer = _recoverable_claim_fixture(tmp_path)
    previous = read_json_file(path)
    if fault == "thread_rebind":
        with pytest.raises(ConversationPersistenceError):
            writer.bind_conversation_claim("another-thread")
    elif fault == "cancelled":
        put_kept(path, json.dumps({**previous, "cancel_requested": True}))
        with pytest.raises(InterruptedError):
            writer.bind_conversation_claim(thread_id)
    else:
        def fail_write(*_args, **_kwargs):
            raise OSError("test binding publication failed")

        monkeypatch.setattr(request_binding, "update_json_file_atomic", fail_write)
        context = request_context.GatewayAskRunContext(
            agent, previous, path, path.with_suffix(".response"), request_id, None,
        )
        with pytest.raises(OSError, match="publication failed"):
            request_binding.gateway_conversation_execution_lane(context, thread_id)
    assert not agent.conversation_store.claims.load(thread_id)
    assert read_json_file(path)["conversation_claim"] == previous["conversation_claim"]


@pytest.mark.parametrize("fault", ["wrong_request", "wrong_thread", "missing_store"])
def test_terminal_claim_cleanup_does_not_release_another_lane(tmp_path, fault):
    agent, paths, thread_id, request_id, path, _writer = _recoverable_claim_fixture(tmp_path)
    store = agent.conversation_store
    original = store.claims.acquire({
        "thread_id": thread_id, "task_id": f"gateway:{request_id}", "recover_same_task_only": True,
    })
    data = read_json_file(path)
    if fault == "wrong_request":
        data["conversation_claim"]["request_id"] = "another-request"
    elif fault == "wrong_thread":
        data["conversation_claim"]["thread_id"] = "another-thread"
    put_kept(path, json.dumps(data))
    args = (paths, path, paths.failed, request_id)
    kwargs = {
        "conversation_store": None if fault == "missing_store" else store,
        "terminal_response": {"id": request_id, "status": "failed", "ok": False},
    }
    if fault == "wrong_thread":
        terminalize_gateway_request_file(*args, **kwargs)
    else:
        from agent_py_agent.agent.runtime_errors import DataCorruptionError

        expected_error = DataCorruptionError if fault == "wrong_request" else RuntimeError
        with pytest.raises(expected_error):
            terminalize_gateway_request_file(*args, **kwargs)
    current = store.claims.load(thread_id)
    assert current["claim_id"] == original["claim_id"] and current["status"] == "running"


def test_terminal_commit_between_claim_binding_and_acquisition_leaves_no_orphan(tmp_path):
    agent, paths, thread_id, request_id, path, _writer = _recoverable_claim_fixture(tmp_path)
    context = request_context.GatewayAskRunContext(
        agent, read_json_file(path), path, paths.responses / path.name, request_id, None,
    )
    lane = request_binding.gateway_conversation_execution_lane(context, thread_id)
    terminalize_gateway_request_file(
        paths, path, paths.failed, request_id, conversation_store=agent.conversation_store,
        terminal_response={"id": request_id, "status": "interrupted", "ok": False},
    )
    with pytest.raises(InterruptedError):
        with lane:
            pytest.fail("已结束请求不能取得执行权")
    assert not agent.conversation_store.claims.load(thread_id)


def test_canonical_terminal_never_retires_different_hot_request(tmp_path: Path) -> None:
    agent, paths = _make_agent(tmp_path)
    request_id = "gw-terminal-hot-conflict"
    processing = paths.processing / f"{request_id}.json"
    original = {
        "id": request_id,
        "kind": "ask",
        "goal": "original request",
        "status": "processing",
    }
    put_kept(processing, json.dumps(original))
    terminalize_gateway_request_file(
        paths,
        processing,
        paths.done,
        request_id,
        terminal_response={
            "id": request_id,
            "ok": True,
            "status": "done",
            "response": "same-looking answer",
        },
    )
    changed = {
        **original,
        "goal": "different owner-visible request",
        "execution_attempt_id": "later-attempt",
        "lease_epoch": 2,
    }
    put_kept(processing, json.dumps(changed))

    report = recover_gateway_processing_requests_report(
        paths,
        startup=True,
        agent=agent,
    )

    assert report.summary["archived"] == 0
    assert report.load_errors
    assert kept_exists(processing)
    canonical = read_json_file(paths.terminal / f"{request_id}.json")
    assert canonical["goal"] == "original request"
    assert canonical["terminal_response"]["response"] == "same-looking answer"


def test_terminalize_rejects_cross_request_path_and_id(tmp_path: Path) -> None:
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    _agent, paths = _make_agent(tmp_path)
    path_a = paths.processing / "request-a.json"
    path_a.write_text(
        json.dumps({"id": "request-a", "kind": "ask", "goal": "A"}),
        encoding="utf-8",
    )

    with pytest.raises(DataCorruptionError):
        terminalize_gateway_request_file(
            paths,
            path_a,
            paths.done,
            "request-b",
            terminal_response={
                "id": "request-b",
                "ok": True,
                "status": "done",
            },
        )

    assert path_a.exists()
    assert not (paths.terminal / "request-a.json").exists()
    assert not (paths.terminal / "request-b.json").exists()


def test_finish_claimed_request_archives_chunk_stream_with_request(tmp_path: Path) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-chunk-archive"
    processing_path = paths.processing / f"{request_id}.json"
    processing_path.write_text(
        '{"id": "gw-chunk-archive", "kind": "ask", "prompt": "hello", "status": "processing"}',
        encoding="utf-8",
    )
    chunk_path = paths.processing / f"{request_id}.chunks.jsonl"
    chunk_path.write_text('{"t": 1, "text": "hello"}\n', encoding="utf-8")

    _finish_claimed_gateway_request(paths, processing_path, request_id, {"id": request_id, "ok": True, "status": "done"})

    archived_chunk_path = paths.done / f"{request_id}.chunks.jsonl"
    archived_response = read_json_file(gateway_response_path(paths, request_id))
    assert kept_exists(archived_chunk_path)
    assert archived_response["chunk_stream_path"] == str(archived_chunk_path)
    assert not chunk_path.exists()


def test_finish_claimed_request_archives_authoritative_interrupted_status(tmp_path: Path) -> None:
    _agent, paths = _make_agent(tmp_path)
    request_id = "gw-interrupted-archive"
    processing_path = paths.processing / f"{request_id}.json"
    processing_path.write_text(
        '{"id": "gw-interrupted-archive", "kind": "ask", "status": "processing"}',
        encoding="utf-8",
    )

    _finish_claimed_gateway_request(
        paths,
        processing_path,
        request_id,
        {"id": request_id, "ok": True, "status": "interrupted", "error_code": "INTERRUPTED"},
    )

    archived_request = read_json_file(paths.done / f"{request_id}.json")
    assert archived_request["status"] == "interrupted"


def _seed_rejection_probe_request(paths, request_id: str) -> Path:
    """rejectdiag2 辅助：写一条 processing 状态的 ask 请求（含会话身份）供失败分支用例消费。"""
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(json.dumps({
        "id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open", "prompt": "测试",
        "execution_attempt_id": f"claimed-{request_id}",
        "conversation": {"channel": "chat", "channel_conversation_id": f"{request_id}-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }), encoding="utf-8")
    return request_path


def _rejection_echo_http_error(secret: str) -> urllib.error.HTTPError:
    """rejectdiag2 辅助：构造带白名单编号头、正文回显密钥的供应商 403。"""
    message = Message()
    message["x-request-id"] = "req-redact-1"
    return urllib.error.HTTPError(
        "https://provider.example.test/v1/messages", 403, "rejected", message,
        io.BytesIO(('{"error": "invalid api key ' + secret + '"}').encode()))


def test_provider_rejection_redacts_credentials_across_response_terminal_and_audit(tmp_path, monkeypatch):
    """rejectdiag2：服务端回显密钥时，回执、落盘的 response、审计索引里都只剩清洗后的占位。"""
    secret = "sk-live-ABC1234567890"
    agent, paths = _make_agent(tmp_path)
    request_id = "gw-redact-echo"
    request_path = _seed_rejection_probe_request(paths, request_id)
    http_error = _rejection_echo_http_error(secret)

    def run(*_args, **_kwargs):
        raise _runtime_http_error(http_error)

    monkeypatch.setattr(agent, "run", run)

    response = _handle_gateway_request(agent, request_path)

    # 1) 回执：诊断、展示提示、内部 error 全部只剩占位；原因码和请求编号仅留在结构化诊断。
    assert response["ok"] is False and response["status"] == "failed"
    assert secret not in json.dumps(response, ensure_ascii=False)
    assert "[REDACTED]" in response["rejection_diagnostic"]["body_excerpt"]
    assert response["rejection_diagnostic"]["cause_code"] == "forbidden_unknown"
    assert "forbidden_unknown" not in response["user_error"] and "拒绝" in response["user_error"]
    assert response["rejection_diagnostic"]["headers"]["x-request-id"] == "req-redact-1"
    assert "req-redact-1" not in response["user_error"]

    _finish_claimed_gateway_request(
        paths, request_path, request_id, response, conversation_store=agent.conversation_store,
    )
    # 2) 落盘 response、终态信封与审计索引：不含原始密钥。
    archived = read_json_file(gateway_response_path(paths, request_id))
    terminal = read_json_file(paths.terminal / request_path.name)
    index = agent.local_store
    audited = index.get_record(index.make_record_id("gateway_request", request_id))
    assert audited.metadata["status"] == "failed"
    assert secret not in json.dumps([archived, terminal], ensure_ascii=False)
    assert secret not in json.dumps([audited.content, audited.metadata], ensure_ascii=False)
    assert secret not in index.events_path.read_text(encoding="utf-8")
    # 3) 模型可见历史：展示用的原因码/请求编号不进模型上下文。
    thread = agent.conversation_store.threads.list()[0]
    rows = agent.conversation_store.messages.recent(thread.thread_id, limit=0)
    history_rendered = json.dumps(list(provider_history_messages_from_rows(rows)), ensure_ascii=False)
    assert "forbidden_unknown" not in history_rendered
    assert "req-redact-1" not in history_rendered


# LLM: rejectdiag3：拒绝诊断的凭据明文不能出现在临时目录任何落盘文件（终态/响应投影/LocalStore
#   审计索引都在 tmp_path 下），用字节级扫描做最强断言。
# 函数用途: 扫描临时目录全部文件，断言给定明文一个都不落盘。
def _assert_secrets_never_persisted(tmp_path, secrets):
    leaked = [
        (str(path), secret)
        for path in tmp_path.rglob("*")
        if path.is_file()
        for secret in secrets
        if secret.encode() in path.read_bytes()
    ]
    assert not leaked, leaked


# LLM: rejectdiag3：拒绝诊断的凭据清洗必须在三个落点同时生效——回执 response、落盘文件（终态/
#   响应投影/LocalStore 审计索引）、展示提示 user_error；构造服务端回显三种凭据形状的拒绝响应，
#   遍历临时目录全部文件字节断言明文不落盘。
# 函数用途: 端到端钉住供应商拒绝凭据不进回执、不进落盘、不进审计索引。
def test_rejection_credentials_never_reach_response_files_or_audit(tmp_path, monkeypatch):
    from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error

    agent, paths = _make_agent(tmp_path)
    request_id = "gw-rejectdiag-credentials"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(json.dumps({
        "id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open",
        "prompt": "继续",
        "execution_attempt_id": "claimed-rejectdiag-attempt",
        "conversation": {"channel": "chat", "channel_conversation_id": "rejectdiag-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }), encoding="utf-8")

    body = json.dumps({
        "error": "invalid api key sk-BODYSECRETVALUE123456",
        "authorization": "Bearer JSONSECRETTOKEN000",
    }).encode()
    message = Message()
    message["x-request-id"] = "sk-HEADERSECRETVALUE123456"
    message["content-type"] = "text/html; x=sk-CONTENTSECRETVALUE12345"
    provider_error = urllib.error.HTTPError(
        "https://provider.example.test/v1/messages", 403, "rejected", message, io.BytesIO(body))

    def run(*_args, **_kwargs):
        raise _runtime_http_error(provider_error)

    monkeypatch.setattr(agent, "run", run)
    response = _handle_gateway_request(agent, request_path)

    secrets = ("BODYSECRETVALUE123456", "JSONSECRETTOKEN000",
               "HEADERSECRETVALUE123456", "CONTENTSECRETVALUE12345")
    rendered = json.dumps(response, ensure_ascii=False)
    for secret in secrets:
        assert secret not in rendered, secret
    assert response["rejection_diagnostic"]["cause_code"] == "forbidden_unknown"
    assert "forbidden_unknown" not in response["user_error"] and "拒绝" in response["user_error"]
    assert "x-request-id" in response["rejection_diagnostic"]["headers"]
    assert "x-request-id=" not in response["user_error"]

    _finish_claimed_gateway_request(
        paths, request_path, request_id, response, conversation_store=agent.conversation_store,
    )
    _assert_secrets_never_persisted(tmp_path, secrets)


# LLM: rejectdiag4：服务端回显 Basic/Token/Digest/Proxy-Authorization 四种授权形状时，凭据不能进回执、user_error、
#   落盘 response、终态信封和审计索引任何一处；沿用 rejectdiag3 的临时目录全字节扫描。
# 函数用途: 端到端钉住各授权方案的凭据都不落盘、不回显。
def test_rejection_any_authorization_scheme_never_persisted(tmp_path, monkeypatch):
    from agent_py_agent.agent.backends.gateway_helpers import _runtime_http_error

    agent, paths = _make_agent(tmp_path)
    request_id = "gw-rejectdiag4-schemes"
    request_path = paths.processing / f"{request_id}.json"
    request_path.write_text(json.dumps({
        "id": request_id, "kind": "ask", "status": "processing", "turn_phase": "open", "prompt": "继续",
        "execution_attempt_id": "claimed-rejectdiag4-attempt",
        "conversation": {"channel": "chat", "channel_conversation_id": "rejectdiag4-session",
                         "channel_user_id": "local-agent", "canonical_user_id": "local-agent"},
    }), encoding="utf-8")
    body = json.dumps({
        "error": "Authorization: Basic dXNlcjpQQVNTV09SRDEyMzQ= rejected",
        "authorization": "Token TOKENSECRETVALUE77",
        "echo": 'Authorization: Digest username="alice", response="DIGESTRESPONSE9f8e7d"',
        "proxy-authorization": "Basic PROXYSECRET0123456789",
    }).encode()
    message = Message()
    message["x-request-id"] = "req-rejectdiag4"
    provider_error = urllib.error.HTTPError(
        "https://provider.example.test/v1/messages", 401, "rejected", message, io.BytesIO(body))

    def run(*_args, **_kwargs):
        raise _runtime_http_error(provider_error)

    monkeypatch.setattr(agent, "run", run)
    response = _handle_gateway_request(agent, request_path)

    secrets = ("dXNlcjpQQVNTV09SRDEyMzQ", "TOKENSECRETVALUE77", "DIGESTRESPONSE9f8e7d", "PROXYSECRET0123456789")
    rendered = json.dumps(response, ensure_ascii=False)
    for secret in secrets:
        assert secret not in rendered, secret
    _finish_claimed_gateway_request(
        paths, request_path, request_id, response, conversation_store=agent.conversation_store,
    )
    _assert_secrets_never_persisted(tmp_path, secrets)
