"""前台终态经原 Gateway、认证 HTTP、客户端和归档回放。"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply
from agent_py_agent.agent.adapter.manager import _GatewayReplyPollClient
from agent_py_agent.agent.agent_core.models import AgentRunResult
from agent_py_agent.agent.conversation.background_history import background_display_turn_from_row
from agent_py_agent.agent.gateway_parts import audit_service, request_execution
from agent_py_agent.agent.gateway_parts.client_credentials import GatewayClientCredentials
from agent_py_agent.agent.gateway_parts.control_service import (
    GatewayControlScope,
    resolve_gateway_scope_agent,
)
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.owner_retention import (
    lookup_sealed_receipt,
    seal_gateway_receipts_slice,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queued_steer_expiry import (
    _queued_receipt_target_ended,
    queued_steer_expiry_response,
)
from agent_py_agent.agent.gateway_parts.recovery import (
    _terminal_gateway_request_payload,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.gateway_parts.request_audit_records import _outcome_entry
from agent_py_agent.agent.gateway_parts.request_worker import _process_gateway_requests
from agent_py_agent.agent.gateway_parts.response_renderer import (
    OPERATION_VERIFICATION_FAILED,
    read_gateway_terminal_response_file,
)
from agent_py_agent.agent.tooling.operation_verification import public_operation_verification
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.chat_parts.gateway_client import (
    ChatRequestContent,
    NetworkGatewayObserver,
    submit_chat_request,
)
from agent_py_agent.cli.chat_parts.plain_handlers import PlainJobContext, _plain_gateway_handle
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, render_tui_snapshot
from agent_py_agent.cli.chat_parts.tui_markdown import fragments_text
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime
from agent_py_agent.cli.chat_parts.tui_worker_paths import _gateway_outcome
from agent_py_agent.cli.turn_completion import TurnClock
from agent_py_agent.tests.test_s2w2_tui_network_mode import startup_gateway as startup_gateway
from agent_py_agent.tests.test_v13_w4_conversation_steer_stop import _count0_steer, _terminal_target

_MARKER = "[节点:main:after-tools:1:42640f7604a52b2d83765b4ac54a554f]"
_REPLY = "后台代理正在继续处理。"
_WORK = {"foreground_ended": True, "work_pending": True, "wakeable_root": "root-task-test"}
_VERIFICATION = {
    "schema": "operation_verification.v1", "scope": "current_request_only", "status": "failed",
    "operation_count": 1, "omitted_operation_count": 0, "counts": {"unknown": 1},
    "operations": [{
        "tool": "run_command", "effect": "mutating", "verification_status": "unknown",
        "error_code": "INTERNAL_ERROR", "effect_outcome": "unknown", "handler_executed": True,
        "operation_id": "operation-test-internal",
    }],
}


def _client(gateway, *, user="local-agent", channel="chat"):
    return SimpleNamespace(
        config=SimpleNamespace(gateway_auth_token=gateway.token, agent_name="test", gateway_request_timeout=12),
        gateway_request_identity=lambda: {"user_id": user, "channel": channel},
        gateway_request_workspace=dict,
    )


def _observer(gateway, *, user="local-agent", channel="chat"):
    return NetworkGatewayObserver(_client(gateway, user=user, channel=channel),
                                  f"http://127.0.0.1:{gateway.server.server.server_address[1]}")


def _reply_poll(gateway, request_id, *, user="local-agent"):
    port = gateway.server.server.server_address[1]
    client = _GatewayReplyPollClient(port)
    client.credentials = GatewayClientCredentials(gateway.client_home, configured_token=gateway.token)
    return client.poll_response(PendingGatewayReply(request_id, "chat", user, "test-reply"), interval=0)


def _controlled_result(monkeypatch, *, text, work=None, verification=None, **runtime_fields):
    native = [{"role": "assistant", "content": [{"type": "text", "text": text}]}]

    def run(_context, _prompt, conversation, *, observer, park=True):
        yield from ()
        return AgentRunResult(
            prompt="", response=text, backend="echo", used_memories=0,
            turn_end_reason=runtime_fields.get("turn_end_reason", "completed"),
            runtime_status=runtime_fields.get("runtime_status", "ok"),
            runtime_reason=runtime_fields.get("runtime_reason", ""),
            runtime_source=runtime_fields.get("runtime_source", ""),
            operation_verification=verification,
            tool_runtime_evidence={"foreground_work": work} if work is not None else None,
            canonical_native_messages=native,
        ), conversation

    monkeypatch.setattr(request_execution, "_run_gateway_turn_with_conversation_compact_steps", run)
    return native


def test_live_work_pending_ends_plain_and_tui_foreground_and_delivers_to_im(startup_gateway, monkeypatch, capsys):
    gateway = startup_gateway
    _controlled_result(monkeypatch, text=_REPLY, work=dict(_WORK))
    audited = []
    original_log = audit_service.log_gateway_payload

    def observe_audit(agent, payload, **kwargs):
        audited.append((payload.get("status"), kwargs["event_type"]))
        return original_log(agent, payload, **kwargs)

    monkeypatch.setattr(audit_service, "log_gateway_payload", observe_audit)
    job = SimpleNamespace(user="请继续原工作", request_id="plain-pending", inject=[], prompt_files=[], show_prompt=False)
    local = PlainJobContext(job, _client(gateway), SimpleNamespace(no_save=False), gateway.paths, [], str,
                            current_session_id="plain-terminal-session")
    accepted = threading.Event()
    original_submit = NetworkGatewayObserver.submit

    def submit(observer, payload):
        reply = original_submit(observer, payload)
        accepted.set()
        return reply

    monkeypatch.setattr(NetworkGatewayObserver, "submit", submit)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(_plain_gateway_handle, local)
        assert accepted.wait(5)
        assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="terminal-work-pending") == 1
        assert result.result(timeout=15)[0] == _REPLY
    assert job.completion_status == "unfinished"
    assert TurnClock(job.request_id).finish(job.completion_status).status == "unfinished"
    assert "失败" not in capsys.readouterr().out
    path, = gateway.paths.terminal.glob("*.json")
    canonical = json.loads(path.read_bytes())
    response = canonical["terminal_response"]
    assert canonical["status"] == response["status"] == "work_pending"
    assert canonical["turn_phase"] == response["turn_phase"] == "closed"
    assert response["ok"] is False and response["error"] == response["error_code"] == ""
    assert response["foreground_work"] == _WORK
    assert ("work_pending", "gateway_request_completed") in audited

    request_id = path.stem
    status, body = _observer(gateway).request_json("GET", f"/result/{request_id}")
    assert status == 200 and body["status"] == "work_pending" and body["ok"] is False
    assert _reply_poll(gateway, request_id) == _REPLY

    runtime = TuiRuntime("terminal-session")
    runtime.begin_turn(request_id)
    cfg = SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0])
    ctx = SimpleNamespace(job=SimpleNamespace(show_prompt=False), cfg=cfg)
    _, _, summary = _gateway_outcome(ctx, body)
    runtime.complete_turn(request_id, summary)
    view = runtime.store.snapshot()
    assert view.status.phase == "idle"
    assert view.status.completion["status"] == "unfinished"
    assert not view.has_active_work and not summary.error and summary.response_text == _REPLY
    assert not gateway.paths.processing.joinpath(path.name).exists()


def test_live_marker_only_preserves_original_operation_and_native_record(startup_gateway, monkeypatch):
    gateway = startup_gateway
    _controlled_result(monkeypatch, text=_MARKER, verification=_VERIFICATION)
    request_id, _, _ = submit_chat_request(
        gateway.paths, content=ChatRequestContent("请核对原操作", [], [], True, False, None,
                                                  chat_session_id="terminal-operation-session", client_message_id="live-op-failed"),
        agent=_client(gateway),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="terminal-operation-failure") == 1
    path = gateway.paths.terminal / (request_id + ".json")
    canonical = json.loads(path.read_bytes())
    response = canonical["terminal_response"]
    assert canonical["status"] == response["status"] == "failed"
    assert response["error_code"] == OPERATION_VERIFICATION_FAILED
    assert response["effect_outcome"] == "unknown" and response["retryable"] is False
    assert response["operation_verification"] == _VERIFICATION
    assert response["response"] == response["channel_delivery"]["content"] == ""
    thread_id = canonical["conversation_claim"]["thread_id"]
    messages = gateway.host.conversation_store.messages.recent(thread_id, limit=0)
    assert messages[-1].role == "assistant" and messages[-1].content == ""
    assert _MARKER in json.dumps(messages[-1].metadata, ensure_ascii=False)
    status, body = _observer(gateway).request_json("GET", f"/result/{request_id}")
    assert status == 200 and body["ok"] is False and body["error_code"] == OPERATION_VERIFICATION_FAILED
    assert "勿重发整个请求" in _reply_poll(gateway, request_id)


@pytest.mark.parametrize(("text", "work", "verification", "terminal", "runtime"), [
    pytest.param(_REPLY, None, None, ("done", "completed", ""), {}, id="ordinary"),
    pytest.param(_REPLY, _WORK, None, ("work_pending", "unfinished", ""), {}, id="pending-prose"),
    pytest.param("", _WORK, None, ("work_pending", "unfinished", ""), {}, id="pending-empty"),
    pytest.param(_MARKER, _WORK, None, ("work_pending", "unfinished", ""), {}, id="pending-marker"),
    pytest.param(_REPLY, _WORK, _VERIFICATION, ("failed", "failed", OPERATION_VERIFICATION_FAILED), {}, id="operation-prose"),
    pytest.param("", _WORK, _VERIFICATION, ("failed", "failed", OPERATION_VERIFICATION_FAILED), {}, id="operation-empty"),
    pytest.param(_MARKER, _WORK, _VERIFICATION, ("failed", "failed", OPERATION_VERIFICATION_FAILED), {}, id="operation-marker"),
    pytest.param(_MARKER, _WORK, _VERIFICATION, ("failed", "failed", "MODEL_EMPTY_RESPONSE"),
                 {"runtime_status": "error", "runtime_source": "model_provider", "runtime_reason": "MODEL_EMPTY_RESPONSE",
                  "turn_end_reason": "error"}, id="provider-error"),
    pytest.param(_MARKER, _WORK, _VERIFICATION, ("interrupted", "interrupted", "INTERRUPTED"),
                 {"runtime_status": "cancelled", "runtime_reason": "user_stop", "turn_end_reason": "aborted"}, id="stop"),
])
def test_live_and_closed_replay_share_rich_terminal_status(startup_gateway, monkeypatch, text, work, verification, terminal, runtime):
    gateway = startup_gateway
    if runtime.get("runtime_reason") == "MODEL_EMPTY_RESPONSE":
        monkeypatch.setattr(
            gateway.host,
            "config",
            replace(gateway.host.config, provider_transient_turn_resume_max_count=0),
        )
    expected_status, display_status, error_code = terminal
    native = _controlled_result(monkeypatch, text=text, work=work, verification=verification, **runtime)
    session_id = "rich-terminal-session"
    identity = {"user": "terminal-owner", "channel": "feishu"}
    request_id, _, _ = submit_chat_request(
        gateway.paths, agent=_client(gateway, **identity),
        content=ChatRequestContent(
            "请核对本轮状态", [], [], True, False, None,
            chat_session_id=session_id, client_message_id="rich-terminal", rich_transcript=True,
        ),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="rich-terminal") == 1
    observer = _observer(gateway, **identity)
    status, response = observer.request_json("GET", f"/result/{request_id}")
    assert status == 200 and response["status"] == expected_status
    assert response["error_code"] == error_code
    public_text = "" if text == _MARKER else text
    assert response["response"] == response["channel_delivery"]["content"] == public_text
    if expected_status == "work_pending":
        assert response["ok"] is False and response["turn_phase"] == "closed"
        assert response["foreground_work"] == {"foreground_ended": True, "work_pending": True}
    else:
        assert "foreground_work" not in response

    live = TuiRuntime(session_id)
    live.begin_turn(request_id)
    ctx = SimpleNamespace(job=SimpleNamespace(show_prompt=False),
                          cfg=SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0]))
    _, _, summary = _gateway_outcome(ctx, response)
    live.complete_turn(request_id, summary)
    assert live.store.snapshot().status.completion["status"] == display_status

    canonical = json.loads((gateway.paths.terminal / f"{request_id}.json").read_bytes())
    assert canonical["status"] == expected_status
    bucket = gateway.paths.failed if expected_status == "failed" else gateway.paths.done
    assert (bucket / f"{request_id}.json").is_file()
    assert not (gateway.paths.processing / f"{request_id}.json").exists()
    if work is not None:
        assert canonical["terminal_response"]["foreground_work"] == work
    if verification is not None:
        assert canonical["terminal_response"]["operation_verification"] == verification
    thread_id = canonical["conversation_claim"]["thread_id"]
    scope = GatewayControlScope(user_id=identity["user"], channel=identity["channel"], conversation_id=session_id)
    store = resolve_gateway_scope_agent(gateway.host, scope).conversation_store
    final = store.messages.recent(thread_id, limit=0)[-1]
    assert final.role == "assistant" and final.content == public_text
    assert final.metadata["turn_end_reason"] == runtime.get("turn_end_reason", "completed")
    assert final.metadata["canonical_native_messages"]["messages"] == native
    rich = background_display_turn_from_row(final)
    assert rich and rich["gateway_request_id"] == request_id
    persisted_timing, = [row for row in rich["events"] if row["payload"].get("source_kind") == "turn_timing"]
    assert persisted_timing["payload"]["display"]["status"] == display_status

    status, history = observer.request_json("POST", "/client/history", {"conversation_id": session_id, "limit": 2})
    assert status == 200 and history["ok"] is True
    replay_timing, = [row for row in history["display_events"] if row["payload"].get("source_kind") == "turn_timing"]
    assert replay_timing["payload"] == persisted_timing["payload"]
    reopened = TuiRuntime(session_id)
    reopened.publish_recovered_history((), display_events=history["display_events"])
    frame = render_tui_snapshot(reopened.store.snapshot(), TuiRenderContext(width=180))
    lines = [fragments_text(line) for line in frame.transcript_lines]
    label = {"completed": "完成于", "unfinished": "未完成于", "failed": "失败于", "interrupted": "已中断于"}[display_status]
    assert sum(f" · {label} " in line for line in lines) == 1
    public = json.dumps([response, history], ensure_ascii=False)
    for private in (_MARKER, "wakeable_root", _WORK["wakeable_root"], "operation-test-internal", "canonical_native_messages"):
        assert private not in public
    outsider = _observer(gateway, user="other-owner", channel=identity["channel"])
    denied, result = outsider.request_json("GET", f"/result/{request_id}")
    assert denied == 403 and "response" not in result
    status, other_history = outsider.request_json("POST", "/client/history", {"conversation_id": session_id})
    assert status == 200 and not other_history["display_events"]


@pytest.mark.parametrize(("text", "work", "expected_status"), [
    pytest.param("", None, "failed", id="empty"),
    pytest.param(_MARKER, None, "failed", id="marker"),
    pytest.param(_MARKER, {"foreground_ended": True, "work_pending": True}, "failed", id="missing-root"),
    pytest.param("", {**_WORK, "wakeable_root": "  "}, "failed", id="blank-root"),
    pytest.param(_REPLY, {**_WORK, "wakeable_root": False}, "done", id="non-string-root"),
])
def test_live_empty_reply_requires_a_proven_terminal_outcome(startup_gateway, monkeypatch, text, work, expected_status):
    gateway = startup_gateway
    _controlled_result(monkeypatch, text=text, work=work)
    identity = {"user": "terminal-owner", "channel": "feishu"}
    request_id, _, _ = submit_chat_request(
        gateway.paths, agent=_client(gateway, **identity),
        content=ChatRequestContent("请核对本轮状态", [], [], True, False, None, chat_session_id="no-work-proof"),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="no-work-proof") == 1
    status, response = _observer(gateway, **identity).request_json("GET", f"/result/{request_id}")
    assert status == 200 and response["status"] == expected_status
    assert response["response"] == (_REPLY if expected_status == "done" else "")
    assert response["error_code"] == ("USER_REPLY_UNAVAILABLE" if expected_status == "failed" else "")
    assert "foreground_work" not in response


@pytest.mark.parametrize("sealed", [False, True], ids=["hot", "sealed"])
@pytest.mark.parametrize(("shape", "expected", "expected_code"), [
    ("no_evidence", "done", ""),
    ("foreground", "work_pending", ""),
    ("operation", "failed", OPERATION_VERIFICATION_FAILED),
    ("stopped", "interrupted", "INTERRUPTED"),
    ("technical_failure", "failed", "MODEL_EMPTY_RESPONSE"),
])
def test_legacy_http_result_contract_and_canonical_bytes(startup_gateway, monkeypatch, sealed, shape, expected, expected_code):
    monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", False)
    gateway = startup_gateway
    request_id = "legacy-result"
    response = {"id": request_id, "status": "done", "ok": True, "ended_at": 1, "response": _REPLY, "error_code": ""}
    if shape == "foreground":
        response["foreground_work"] = dict(_WORK)
    if shape in {"operation", "stopped", "technical_failure"}:
        text = f"原操作需要核对。\n{_MARKER}\n已有材料继续保留。"
        response.update(response=text, foreground_work=dict(_WORK), channel_delivery={
            "content": text, "operation_verification": public_operation_verification(_VERIFICATION),
        })
    if shape == "stopped":
        response.update(status="interrupted", response="", error_code="INTERRUPTED")
        response["channel_delivery"]["content"] = ""
    if shape == "technical_failure":
        response.update(status="failed", ok=False, error_code="MODEL_EMPTY_RESPONSE")
    record = _terminal_gateway_request_payload(request_id, {"id": request_id, "user_id": "alice", "prompt": "test"}, response)
    terminal = gateway.paths.terminal / (request_id + ".json")
    write_json_file_atomic(terminal, record)
    bucket = gateway.paths.done if response["ok"] else gateway.paths.failed
    write_json_file_atomic(bucket / terminal.name, record)
    write_json_file_atomic(gateway.paths.responses / terminal.name, response)
    mark_gateway_terminal_projection_complete(gateway.paths, request_id, response, settlement_pending=False)
    original = terminal.read_bytes()
    if sealed:
        before = seal_gateway_receipts_slice(gateway.paths, before=100, max_entries=64, max_ms=1000)
        assert before["errors"] == [] and not terminal.exists()
        kept_files.close_connections(gateway.paths.root)
    status, body = _observer(gateway, user="alice").request_json("GET", f"/result/{request_id}")
    assert status == 200
    assert body["status"] == expected and body["error_code"] == expected_code
    if shape == "foreground":
        assert body["ok"] is False and body["turn_phase"] == "closed"
        assert body["error"] == ""
        assert _reply_poll(gateway, request_id, user="alice") == _REPLY
    if shape == "operation":
        assert body["effect_outcome"] == "unknown" and body["retryable"] is False
        assert _MARKER not in body["response"]
        assert "原操作需要核对。" in body["response"] and "已有材料继续保留。" in body["response"]
        assert _MARKER not in json.dumps(body.get("channel_delivery"), ensure_ascii=False)
    assert _outcome_entry(record, 1, "test-owner")["status"] == expected
    assert read_gateway_terminal_response_file(terminal, include_sealed=True) == response
    if sealed:
        assert lookup_sealed_receipt(gateway.paths, f"requests/terminal/{terminal.name}") == original
    else:
        assert terminal.read_bytes() == original


def test_pending_target_allows_queued_input_and_is_closed_for_receipt(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    _terminal_target(paths, "work_pending")
    request = _count0_steer()
    assert queued_steer_expiry_response(paths, request) is None
    target = request["metadata"]["expected_turn_id"]
    receipt = SimpleNamespace(target_turn_id=target, prepared_request=request)
    canonical = {"terminal_response": {"expected_turn_id": target}}
    assert _queued_receipt_target_ended(paths, receipt, canonical)


def test_not_started_operation_verification_keeps_turn_done_with_metadata(startup_gateway, monkeypatch):
    gateway = startup_gateway
    verification = {
        "schema": "operation_verification.v1", "scope": "current_request_only", "status": "not_started",
        "operation_count": 1, "omitted_operation_count": 0, "counts": {"not_started": 1},
        "operations": [{
            "tool": "write_file", "effect": "mutating", "verification_status": "not_started",
            "error_code": "DELEGATED_SCOPE_DENIED", "effect_outcome": "not_started", "handler_executed": False,
            "operation_id": "operation-not-started-info",
        }],
    }
    _controlled_result(monkeypatch, text="受限写入未执行，已如实告知。", verification=verification)
    request_id, _, _ = submit_chat_request(
        gateway.paths, content=ChatRequestContent("检查并告知限制", [], [], True, False, None,
                                                  chat_session_id="not-started-info", client_message_id="ns-ok"),
        agent=_client(gateway),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="not-started-info") == 1
    status, body = _observer(gateway).request_json("GET", f"/result/{request_id}")
    assert status == 200 and body["ok"] is True and body["status"] == "done" and body["error_code"] == ""
    assert body["channel_delivery"]["operation_verification"]["status"] == "not_started"


def test_uncertain_operation_verification_keeps_turn_done_and_surfaces_calm_notices(startup_gateway, monkeypatch, capsys):
    from unittest.mock import MagicMock, patch

    from agent_py_agent.agent.adapter.manager import ChannelManager, _calm_im_turn_notices
    from agent_py_agent.agent.gateway_parts.http_handlers import (
        _archived_result_body,
        _public_result,
        _ResultAccessContext,
    )
    from agent_py_agent.cli.chat_parts import rendering
    from agent_py_agent.cli.chat_parts.tui_worker_paths import _calm_turn_notices

    gateway = startup_gateway
    uncertain_verification = {
        "schema": "operation_verification.v1",
        "scope": "current_request_only",
        "status": "uncertain",
        "operation_count": 365,
        "omitted_operation_count": 363,
        "counts": {
            "succeeded": 363,
            "failed": 0,
            "not_started": 0,
            "unknown": 0,
            "cancelled": 0,
            "incomplete": 0,
            "unverified": 2,
        },
        "operations": [
            {
                "tool": "write_file",
                "effect": "mutating",
                "verification_status": "unverified",
                "error_code": "",
                "effect_outcome": "unknown",
                "handler_executed": True,
                "operation_id": "secret-op-uncertain-1",
                "call_id": "secret-call-uncertain-1",
                "refs": ["/private/tmp/internal-secret/a.txt"],
            },
            {
                "tool": "edit_file",
                "effect": "mutating",
                "verification_status": "unverified",
                "error_code": "",
                "effect_outcome": "unknown",
                "handler_executed": True,
                "operation_id": "secret-op-uncertain-2",
                "call_id": "secret-call-uncertain-2",
                "refs": ["/private/tmp/internal-secret/b.txt"],
            },
        ],
    }
    reply_text = "已完成 363 项变更，其余 2 项请按正文核对。"
    _controlled_result(monkeypatch, text=reply_text, verification=uncertain_verification)
    identity = {"user": "ou_feishu_uncertain", "channel": "feishu"}
    request_id, _, _ = submit_chat_request(
        gateway.paths,
        content=ChatRequestContent(
            "执行长任务批量变更",
            [],
            [],
            True,
            False,
            None,
            chat_session_id="uncertain-calm-session",
            client_message_id="uncertain-calm-msg",
        ),
        agent=_client(gateway, **identity),
    )
    assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="uncertain-calm") == 1

    # 1. Gateway /result stays ok=True, status="done", error_code="", with sanitized operation_verification
    status, body = _observer(gateway, **identity).request_json("GET", f"/result/{request_id}")
    assert status == 200
    assert body["ok"] is True and body["status"] == "done" and body["error_code"] == ""
    assert body["channel_delivery"]["operation_verification"]["status"] == "uncertain"
    assert body["channel_delivery"]["operation_verification"]["operation_count"] == 365
    serialized_http = json.dumps(body, ensure_ascii=False)
    for leaked in ("secret-op-uncertain", "secret-call-uncertain", "/private/tmp/internal-secret"):
        assert leaked not in serialized_http

    # 2. Non-admin /result projection exposes sanitized public_operation_verification when delivery omits it
    non_admin_access = _ResultAccessContext(
        request_id=request_id,
        user_id="ou_feishu_uncertain",
        permission=SimpleNamespace(can_access_all_users=False),
    )
    archived_public = _archived_result_body(
        SimpleNamespace(agent=None),
        non_admin_access,
        {
            "id": request_id,
            "ok": True,
            "status": "done",
            "response": reply_text,
            "operation_verification": uncertain_verification,
        },
    )
    assert archived_public["ok"] is True and archived_public["status"] == "done"
    assert archived_public["operation_verification"]["schema"] == "operation_verification.public.v1"
    assert archived_public["operation_verification"]["status"] == "uncertain"
    archived_serialized = json.dumps(archived_public, ensure_ascii=False)
    for leaked in ("secret-op-uncertain", "secret-call-uncertain", "/private/tmp/internal-secret"):
        assert leaked not in archived_serialized

    # 3. Non-admin Feishu _poll_gateway_once delivers reply + calm warning (never error)
    expected_core = "本轮有 2 项操作副作用未完全确认（其余已照常完成）；如需核对请按正文确认单项，勿整轮重发。"
    manager = ChannelManager(gateway_port=gateway.server.server.server_address[1])
    manager._reply_poll_client.credentials = GatewayClientCredentials(gateway.client_home, configured_token=gateway.token)
    pending = PendingGatewayReply(
        request_id,
        "feishu",
        "ou_feishu_uncertain",
        "om_uncertain",
        conversation_id="oc_uncertain",
    )
    ok_resp = MagicMock()
    ok_resp.status = 200
    ok_resp.read.return_value = json.dumps(archived_public, ensure_ascii=False).encode("utf-8")
    ok_resp.__enter__.return_value = ok_resp
    ok_resp.__exit__.return_value = False
    with patch("agent_py_agent.agent.adapter.manager.open_authenticated_request", return_value=ok_resp):
        delivered = manager._poll_gateway_once(pending, interval=0.0)
    assert delivered is not None and not delivered.startswith("错误")
    assert reply_text in delivered
    assert f"提示：{expected_core}" in delivered

    # 4. TUI renders calm info notice and keeps completion status = completed (not failed)
    runtime = TuiRuntime("tui-uncertain")
    runtime.begin_turn(request_id)
    cfg = SimpleNamespace(state_lock=threading.Lock(), last_token_estimate_ref=[0])
    ctx = SimpleNamespace(job=SimpleNamespace(show_prompt=False), cfg=cfg)
    _, _, summary = _gateway_outcome(ctx, body)
    assert summary.ok is True and summary.error == ""
    assert expected_core in summary.notice
    runtime.complete_turn(request_id, summary)
    snap = runtime.store.snapshot()
    assert snap.status.completion["status"] == "completed"
    assert not any(b.role == "error" for b in snap.stable_blocks)
    assert any(b.kind == "system_message" and expected_core in b.text for b in snap.stable_blocks)

    # 5. Plain CLI prints calm [提示] without failure phrasing
    # 同进程先前测试创建的 TUI 应用可能遗留全局输出 sink；此步只断言 plain CLI 的真实 stdout。
    monkeypatch.setattr(rendering, "_TUI_OUTPUT_SINK", None)
    job = SimpleNamespace(user="请执行", request_id="plain-uncertain", inject=[], prompt_files=[], show_prompt=False)
    plain_ctx = PlainJobContext(
        job,
        _client(gateway, **identity),
        SimpleNamespace(no_save=False),
        gateway.paths,
        [],
        str,
        current_session_id="plain-uncertain-session",
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        orig_submit = NetworkGatewayObserver.submit
        submitted = threading.Event()

        def submit_and_signal(obs, payload):
            reply = orig_submit(obs, payload)
            submitted.set()
            return reply

        monkeypatch.setattr(NetworkGatewayObserver, "submit", submit_and_signal)
        fut = pool.submit(_plain_gateway_handle, plain_ctx)
        assert submitted.wait(5)
        assert _process_gateway_requests(gateway.host, gateway.paths, worker_id="plain-uncertain") == 1
        assert fut.result(timeout=15)[0] == reply_text
    assert plain_ctx.job.completion_status == "completed"
    plain_out = capsys.readouterr().out
    assert f"[提示] {expected_core}" in plain_out

    # 6. Deduplication: skip duplicate warning when prose already contains explicit warning text
    for dedup_text in (
        "部分工具副作用的最终结果暂时无法确认，请按路径核对。",
        "已完成主任务，剩余 1 项操作副作用待确认。",
    ):
        dedup_payload = _public_result(
            {
                "id": "req-dedup",
                "ok": True,
                "status": "done",
                "response": dedup_text,
                "operation_verification": uncertain_verification,
            }
        )
        assert _calm_im_turn_notices(dedup_payload) == []
        assert _calm_turn_notices(dedup_payload) == ""
